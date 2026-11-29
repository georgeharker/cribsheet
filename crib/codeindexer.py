"""The code-index pipeline (extract → describe → persist), extracted from Crib.

`CodeIndexer` indexes one source file — or a whole project's source — into the
symbol_index via the warm LSP sessions, depending only on `CodeStore` (the index
state) and `ProjectServices` (the project-layer surface: refs, enumeration,
source-root registration, project resolution). It holds no reference to the Crib god
object. Crib keeps thin delegators so the notes watcher, the resident-cache
`revalidate` hook, and project setup/index call the pipeline unchanged.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import CribLink
from .describe_queue import DescribeQueue
from .errors import CribUserError
from .symbols import fqn_of
from .symbols import key as symbol_key

if TYPE_CHECKING:
    from .genledger import GenLedger
    from .project_services import ProjectServices


def _parts(e: dict) -> tuple[tuple[str, ...], str]:
    """A symbol's identity PARTS — its declared container chain and its leaf name.

    Deliberately NOT in `symbols.py`: that module owns how a symbol is SPELLED, and
    this is the opposite of a spelling. It is a tuple key that never renders, whose
    whole point is that matching a prior entry to a fresh one needs no agreement about
    separators, path namespaces, or which id format a store happens to be written at.

    Unique WITHIN ONE FILE, which is all it is ever used for — `symbol_ref` is the
    file plus a rendering of exactly these parts, so inside a single file the two
    discriminate identically. Present in every entry ever written, back to the oldest
    store shape, which is what lets the description cache hit against a store that is
    half-converted to a new id."""
    return tuple(str(c) for c in (e.get("container") or ())), str(e.get("name") or "")


def _stale_symbols(entries: list[dict], by_parts: dict[tuple, dict]) -> list[dict]:
    """Symbols needing an LLM pass: body changed, OR a facet missing.

    The `not description` / missing-`keywords` arms ARE the redo guarantee: a
    describe that failed (rate-limited, provider down) writes entries with an
    EMPTY description, which stays stale forever — the next sweep retries
    exactly those files while described ones skip free via the content_hash.
    Pinned by test_describe_resilience.py; do not "optimize" the arms away."""
    return [
        e
        for e in entries
        if by_parts.get(_parts(e), {}).get("content_hash") != e["content_hash"]
        or not by_parts.get(_parts(e), {}).get("description")
        # backfill kw facet: key PRESENCE is the "attempted" marker — a
        # rendered `keywords = []` means the pass ran and yielded none
        # (don't retry forever); a missing key means never attempted (legacy)
        or "keywords" not in by_parts.get(_parts(e), {})
    ]


class CodeIndexer:
    def __init__(self, services: ProjectServices) -> None:
        self.services = services
        self.code = services.code  # CodeStore: index state + invariants
        self.paths = services.paths
        self.config = services.config
        # Set by Crib once the event loop exists (start_watchers). When present, the
        # live watch path DEFERS the LLM describe here instead of running it inline;
        # None → always describe inline (CLI/one-shot with no daemon, tests).
        self._describe_q: DescribeQueue | None = None
        # Set by Crib: where describe outcomes are recorded (crib.genledger).
        self._ledger: GenLedger | None = None

    def set_describe_queue(self, q: DescribeQueue) -> None:
        self._describe_q = q

    def set_ledger(self, ledger: GenLedger) -> None:
        self._ledger = ledger

    def _record_describe(
        self,
        proj: str,
        rel: str,
        entries: list[dict],
        stale: list[dict],
        gen_error: str | None,
    ) -> None:
        """Tell the generation ledger how this file's describe went, keyed by the
        file's content hash and the provider, so the startup backlog backs off
        from a file that keeps failing instead of paying for it every start.
        Failure = the call raised, or a changed symbol is still undescribed after
        the mop-up."""
        if self._ledger is None:
            return
        from .genledger import provider_id

        file_hash = str(
            next((e.get("file_hash") for e in entries if e.get("file_hash")), "")
        )
        left = [e for e in stale if not e.get("description")]
        target = f"{proj}:{rel}"
        try:
            if gen_error or left:
                self._ledger.failed(
                    "describe",
                    {target: file_hash},
                    provider_id(self.config.generate, "elaborate"),
                    gen_error
                    or f"{len(left)} of {len(stale)} symbols left undescribed",
                )
            else:
                self._ledger.succeeded("describe", [target])
        except Exception as e:  # noqa: BLE001 — bookkeeping must never fail an index
            print(f"[crib] generation ledger: {e}", file=sys.stderr)

    async def code_index(
        self,
        path: str,
        project: str | None = None,
        cwd: Path | None = None,
        patch_edges: bool = True,
    ) -> dict[str, Any]:
        """Extract a source file's symbols + call graph via the LSP and persist them
        content-addressed under `<project>/symbol_index/`. Idempotent per file: drops
        symbols that vanished from it, records the file's mtime (the staleness gate),
        and — when `patch_edges` (a standalone/incremental reindex) — patches other
        files' `called_by` from this file's fresh outbound calls, so a single-file
        reindex keeps the cross-file call graph consistent. `patch_edges=False` in a
        full-project sweep (the LSP hands each file its edges directly). Off the loop."""
        from .codeindex import find_root

        p = Path(path)
        if not p.is_absolute():
            if cwd:
                p = Path(cwd) / p
            else:
                raise CribUserError(
                    f"code_index needs an ABSOLUTE path (got relative {path!r}) — a "
                    f"relative path resolves against the daemon's cwd, not yours. Pass "
                    f"an absolute path, or cwd=<your working dir>."
                )
        p = p.resolve()
        root = find_root(p)
        rel = str(p.relative_to(root))
        proj = self.services.resolve_project(project, cwd)
        self.services.require_write(proj, "code_index")
        return await asyncio.to_thread(
            self._index_code_file_tracked, root, rel, proj, patch_edges
        )

    def _index_code_file_tracked(
        self,
        root: Path,
        rel: str,
        proj: str,
        patch_edges: bool,
        prior: list[dict] | None = None,
        describe_mode: str = "inline",
    ) -> dict[str, Any]:
        """Tracked entry point for one-file indexing: registers (proj, rel) as
        in-flight for `status`, then runs `_index_code_file`."""
        with self.code.indexing_lock:
            self.code.indexing.setdefault(proj, []).append(rel)
        try:
            return self._index_code_file(
                root, rel, proj, patch_edges, prior, describe_mode
            )
        finally:
            with self.code.indexing_lock:
                files = self.code.indexing.get(proj, [])
                if rel in files:
                    files.remove(rel)
                if not files:
                    self.code.indexing.pop(proj, None)

    def _index_code_file(
        self,
        root: Path,
        rel: str,
        proj: str,
        patch_edges: bool,
        prior: list[dict] | None = None,
        describe_mode: str = "inline",
    ) -> dict[str, Any]:
        """The blocking core of code_index — extract + describe + persist one file. Sync
        so the lazy revalidation path (also sync) can reuse it directly; code_index runs
        it off the event loop via to_thread.

        `prior` is THIS FILE's previously-indexed entries — it DESCRIBES THE SUBJECT
        rather than controlling the innards, which is the distinction the two parameters
        it replaces both failed. A whole-project sweep groups the store by file ONCE and
        hands each call its own slice; `None` means "read just this file's own".

        It replaced `existing`, a by-fqname snapshot of the WHOLE store. Every use of
        that dict was scoped to `rel` anyway, and two of them (the vanished-symbol set
        and `_deletion_allowed`) did the scoping with a full scan PER FILE — so the
        snapshot did not remove the O(files × symbols), it moved it into RAM.

        And it keys on `(container, name)` — the identity PARTS, not a spelling. Those
        are present in every entry ever written, and within one file they are exactly as
        unique as `symbol_ref` (which IS the file plus a rendering of them). So the
        content_hash / description cache cannot MISS because a store is half converted
        to a new id — which is the silent, expensive failure mode (every description
        regenerated by the LLM) that conversion exists to avoid.

        `sweep` went with the schema gate below: per-entry schema stamps make a mixed
        store the ordinary, legible state, so there is nothing left to refuse and no
        property of the whole pass for the leaf to be told about."""
        from .codeindex import (
            FileReadError,
            NoServer,
            SymbolIndex,
            describe_file,
            describe_symbols,
            extract_file,
            server_for,
            match_meta,
        )

        ref_ctx = self.services.ref_edge_ctx(proj, root)
        abs_p = (root / rel).resolve()
        for rname, rroot, _files in ref_ctx:
            # an in-tree ref checkout (e.g. vendor/llmkit) belongs to ITS project,
            # not this one — never index it into the parent (refs supersede the
            # old vendored-code-indexed-as-parent model)
            if (
                rroot is not None
                and rroot != root.resolve()
                and abs_p.is_relative_to(rroot)
            ):
                return {
                    "project": proj,
                    "root": str(root),
                    "file": rel,
                    "symbols": 0,
                    "skipped": f"belongs to ref'd project {rname!r}",
                }
        # likewise a nested `.crib` bounds another project (watcher events for
        # files inside it must not index into the parent). Strictly UNDER root:
        # an ancestor .crib above a rootless project must not skip everything.
        # (confined mode reads no .crib from a checkout: one inside the code
        # under review could hide files from it)
        link = CribLink.find(abs_p.parent) if self.services.paths.root is None else None
        if link is not None and link.root is not None:
            lroot = link.root.resolve()
            if lroot != root.resolve() and lroot.is_relative_to(root.resolve()):
                return {
                    "project": proj,
                    "root": str(root),
                    "file": rel,
                    "symbols": 0,
                    "skipped": f"inside nested project {link.project!r}",
                }
        try:
            entries = extract_file(root, rel, ref_projects=ref_ctx)
        except NoServer as exc:
            return {
                "project": proj,
                "root": str(root),
                "file": rel,
                "symbols": 0,
                "skipped": str(exc),
            }
        except FileReadError as exc:
            # The FILE is unreadable, not the server: skip this one and report it
            # (the sweep collects these into `skipped` and warns once). The warm
            # session is untouched — a single undecodable file used to cold-start
            # the whole language server, over and over.
            return {
                "project": proj,
                "root": str(root),
                "file": rel,
                "symbols": 0,
                "skipped": str(exc),
                "skipped_kind": "unreadable",
            }
        # Semantic facet: LLM one-line descriptions, merged by fqname (§4).
        # content_hash GATE: reuse a cached description when the symbol's body is
        # unchanged; only call the LLM when something is stale/new. BEST-EFFORT: a
        # generation hiccup never loses the structural call graph (facets independent).
        store = SymbolIndex(self.paths.project_dir(proj))
        # No schema gate. It refused a single-file write into a store of another shape,
        # because that would leave the project half in each and nothing downstream could
        # reason about the mix. Per-ENTRY schema stamps make the mix legible instead:
        # each entry declares the shape it was written at, a mixed store is the ordinary
        # state, and the converter's own filter resolves it. Writing one current-shape
        # entry into such a store adds one more converted record, which is progress.
        if prior is None:  # no slice supplied — read this file's
            prior = [e for e in self.code.records(proj) if e.get("file") == rel]
        # Keyed by the identity PARTS, so this lookup never has to know how a symbol is
        # spelled — and therefore cannot miss against a half-converted store.
        by_parts = {_parts(e): e for e in prior}
        old_in_file = set(by_parts)
        # EMPTY EXTRACT: a still-present, non-trivial file that extracts to ZERO
        # symbols is a flaky pass (an init race / short settle: shuck on zsh) or a
        # server that can't load its language's runtime (typescript-language-server
        # with no usable tsserver: every file empty, fast, no error). One slow
        # re-extract settles the first; what is still empty is RECORDED
        # (crib.emptyextract), reported by the sweep, doctor and code_dossier,
        # never silent. Prior records are kept (pruning would delete real symbols
        # on a flaky pass) and flagged as possibly stale. A genuinely-emptied file
        # (no code left) still prunes.
        from . import emptyextract

        if not entries:
            try:
                body = (root / rel).read_text(errors="ignore")
            except OSError:
                body = ""
            codeish = [
                ln
                for ln in body.splitlines()
                if ln.strip() and not ln.lstrip().startswith(("#", "//"))
            ]
            if len(codeish) > 3:
                try:
                    entries = extract_file(root, rel, settle=3.0, ref_projects=ref_ctx)
                except Exception:  # noqa: BLE001 — still empty
                    entries = []
            if not entries and len(codeish) > 3:
                sel = server_for(rel, abspath=(root / rel).resolve())
                emptyextract.record(self.paths.index_dir, proj, rel,
                                    sel[0] if sel else None, len(old_in_file))
                return {
                    "project": proj,
                    "root": str(root),
                    "file": rel,
                    "symbols": len(old_in_file),
                    "skipped": ("empty-extract-kept-prior" if old_in_file
                                else "empty-extract"),
                    "skipped_kind": "empty",
                    "server": sel[0] if sel else None,
                }
        if entries:
            emptyextract.clear(self.paths.index_dir, proj, rel)
        # PARTIAL-extract guard — the empty guard's unguarded cousin. A server
        # answering mid-settle (esp. on the short warm-session settle) can return a
        # partial documentSymbol. Signature of partial: strictly FEWER symbols and
        # NOTHING new — a genuine edit that removes a symbol virtually always also
        # changes another (hash/line churn). One slow re-extract (settle=3.0, now
        # actually honored — it used to be clamped to 0.3s) recovers the full
        # listing, so the *reindex* is right rather than merely non-destructive;
        # `_deletion_allowed` is the hard guarantee behind it.
        fresh = {_parts(e) for e in entries}
        if (
            entries
            and old_in_file
            and len(fresh) < len(old_in_file)
            and not (fresh - old_in_file)
        ):
            try:
                entries = extract_file(root, rel, settle=3.0, ref_projects=ref_ctx)
            except Exception:  # noqa: BLE001 — keep the fast read if the slow one fails
                pass
        stale = _stale_symbols(entries, by_parts)
        gen_error: str | None = None
        # DEFER (the live watch path): persist STRUCTURE now and hand the changed
        # symbols to the backoff queue — the LLM pass is coalesced off the save path
        # so an edit burst spends one focused describe, not one per keystroke-save.
        # Carry a still-valid description forward; BLANK a changed/new one, so
        # `content_hash present + empty description` is the durable "needs describing"
        # signal the startup backlog scan reconciles after a crash (docs § Deferred
        # describe). INLINE (cold onboard / explicit code_index): describe right here.
        # NONE (generation not allowed here, see [generate] mode): the same as
        # DEFER without the queue: structure now, a changed symbol's description
        # left blank as the durable "needs describing" signal.
        if self.config.generate.resolved_mode() == "off":
            describe_mode = "none"  # [generate] mode = "off": never, even when asked
        defer = describe_mode == "defer" and self._describe_q is not None
        if defer or describe_mode == "none":
            for sym in entries:
                ex = by_parts.get(_parts(sym), {})
                if ex.get("content_hash") == sym["content_hash"] and ex.get(
                    "description"
                ):
                    sym["description"] = ex["description"]
                    if "keywords" in ex:  # carry BOTH facets — write() replaces the
                        sym["keywords"] = ex["keywords"]  # whole entry, so an omitted
                else:  # field is a clobber, not a no-op
                    sym["description"] = ""
        else:
            descs: dict[str, Any] = {}
            if stale:
                try:
                    descs = describe_file(self.config.generate, root, rel)
                except Exception as exc:  # noqa: BLE001 — LLM down → structural-only
                    gen_error = str(exc)
            for sym in entries:
                ex = by_parts.get(_parts(sym), {})
                if ex.get("content_hash") == sym["content_hash"] and ex.get(
                    "description"
                ):
                    sym["description"] = ex["description"]  # cached, unchanged body
                    if "keywords" in ex:  # attempted (even if [])
                        sym["keywords"] = ex["keywords"]
                    else:  # keyword-only backfill: NEVER blank the
                        d, kw = match_meta(fqn_of(sym), descs)  # good description if
                        if d:  # the pass failed / missed this symbol
                            sym["keywords"] = kw
                else:
                    desc, kw = match_meta(fqn_of(sym), descs)
                    sym["description"] = desc
                    if desc:  # covered by the pass → its keywords are
                        sym["keywords"] = kw  # authoritative, [] included
            # MOP-UP: symbols the whole-file bulk pass missed (low-yield / partial LLM
            # response) get a focused describe over just their bodies — far higher hit
            # rate on a small set. Best-effort; content_hash gate keeps future runs cheap.
            missed = [
                e for e in stale if not e.get("description") or "keywords" not in e
            ]
            if missed:
                try:
                    mop = describe_symbols(self.config.generate, missed)
                    for e in missed:
                        desc, kw = match_meta(fqn_of(e), mop)
                        if desc:
                            e["description"] = desc
                            e["keywords"] = kw
                except Exception as exc:  # noqa: BLE001 — mop-up is best-effort
                    gen_error = gen_error or str(exc)
            if stale:
                self._record_describe(proj, rel, entries, stale, gen_error)
        # Serialize only the store read-modify-write (NOT the LSP/LLM work above),
        # so a concurrent reindex of another file — watcher vs query vs explicit
        # index — can't interleave writes and corrupt the cross-file call graph
        # (`CodeStore.patch_edges`). Kept off the slow describe path so the loop-thread
        # revalidation never blocks on a worker's LLM call.
        withheld: set[str] = set()
        with self.code.lock(proj):
            store.write_all(entries)
            store.set_source_root(root)  # for query-time revalidation
            # NOT stamped here, even though these entries are the current shape. One
            # file is not the store. The gate above lets a standalone write into an
            # UNSTAMPED store, but stamp 0 means "shape unknown" — not "shape matches"
            # (`schema_stale`) — so passing it proves nothing about the other entries,
            # and stamping on that evidence makes the marker assert a shape the store
            # does not have. Only a full sweep, which rewrites every entry, has seen
            # enough to stamp; it does so once at the end.
            #
            # This is not hypothetical: the watcher wrote single files into three
            # unstamped stores and stamped them, leaving music-llm 1120-of-3798,
            # mcp-companion 57-of-1853 and dotfiles 10-of-95 in the new shape while
            # the marker claimed the whole store. Mixed AND mislabeled is strictly
            # worse than mixed and honest, because the marker is what everything
            # downstream trusts to detect the mix.
            # Drop symbols that vanished from this file (renamed/removed) — but ONLY
            # on evidence that the file actually changed. See `_deletion_allowed`.
            gone = old_in_file - {_parts(e) for e in entries}
            # `store.delete` still takes the store's KEY, so translate the parts back
            # through the prior entry they came from — the one place that has both.
            vanished = {symbol_key(by_parts[p]) for p in gone if p in by_parts}
            if vanished and self._deletion_allowed(prior, entries):
                for fq in vanished:
                    store.delete(fq)
            elif vanished:
                withheld = self._withhold_deletions(store, vanished)
            if patch_edges:
                self.code.patch_edges(store, entries, rel, proj)
        self.services.register_code_root(proj, root)  # live-watch this repo's source
        self.code.bump_epoch(proj)  # invalidate the resident cache
        if defer and stale and (q := self._describe_q) is not None:
            # Structure is durable; schedule the description pass. Bodies ride along
            # so the settle uses the focused describe_symbols over only what changed.
            # KEYED by the reference (that is what `store.read` takes at patch time)
            # while CARRYING the `fqn` (that is what the describe blob labels blocks
            # with, and what `match_meta` reconciles against). Two spellings, two
            # jobs — conflating them is what this whole change is undoing.
            q.enqueue(
                proj,
                root,
                rel,
                {
                    symbol_key(e): {
                        "fqn": fqn_of(e),
                        "name": e["name"],
                        "kind": e.get("kind", ""),
                        "content_hash": e["content_hash"],
                        "_body": e.get("_body", ""),
                    }
                    for e in stale
                },
            )
        out: dict[str, Any] = {
            "project": proj,
            "root": str(root),
            "file": rel,
            "symbols": len(entries),
            "described": sum(1 for e in entries if e["description"]),
            "store": str(store.root),
        }
        if defer and stale:
            out["describe_deferred"] = len(stale)
        if withheld:
            out["deletions_withheld"] = sorted(withheld)
        if gen_error:
            out["descriptions_error"] = gen_error
        return out

    @staticmethod
    def _deletion_allowed(prior: list[dict], entries: list[dict]) -> bool:
        """May this reindex DELETE the symbols that disappeared from this file?

        Only if the file's bytes changed since it was last indexed. The reasoning is
        arithmetic, not heuristic: identical content cannot have lost a symbol, so a
        shrinking extract over an unchanged `file_hash` is an extraction anomaly (a
        server answering mid-settle, a wedged session) — never an edit. Gating on
        that makes wrongful deletion STRUCTURALLY impossible instead of
        timing-dependent; the settle/confirm machinery then only affects how quickly
        a legitimate removal lands, not whether live symbols survive.

        Unknown either way (an index written before `file_hash` existed, or an
        extract that produced no entries to carry one) → allowed, i.e. the older
        confirm-based behavior. We only ever ADD a reason not to delete.

        `prior` is already this file's entries, so there is no `if e["file"] == rel`
        filter here any more — that filter over a store-wide dict was one of the two
        full scans that made this O(store) per file."""
        was = next((e.get("file_hash") for e in prior if e.get("file_hash")), "")
        fresh = next((e.get("file_hash") for e in entries if e.get("file_hash")), "")
        return not (was and fresh and was == fresh)

    @staticmethod
    def _withhold_deletions(store: Any, vanished: set[str]) -> set[str]:
        """Keep the symbols the extract lost and mark them MERGE-DIRTY (blank
        `content_hash`) instead. That is the store's existing "this record can't be
        trusted, rebuild it from the code" marker: `CodeStore.revalidate` and the
        post-pull reconcile both sweep for it, so the file is re-extracted and the
        symbols re-described on the next pass — self-healing, and visible in the
        result as `deletions_withheld` rather than a silent disappearance."""
        marked: set[str] = set()
        for fq in vanished:
            cur = store.read(fq)
            if cur is None or not (cur.get("file") and cur.get("name")):
                continue  # gone, or too broken to rewrite — leave it be
            cur["content_hash"] = ""
            store.write(cur)
            marked.add(fq)
        return marked

    async def _describe_and_patch(
        self, proj: str, root: Path, rel: str, pending: dict[str, dict]
    ) -> dict[str, Any]:
        """DescribeQueue callback: focused-describe the changed symbols of one settled
        file and patch their descriptions in. RAISES on LLM failure so the queue re-arms
        (backoff-as-retry). Clobber-guarded: re-reads each symbol and skips one whose
        body moved again since it was queued (a newer edit already re-queued it)."""
        from .codeindex import SymbolIndex, describe_symbols, match_meta

        from .diag import DIAG

        syms = list(pending.values())
        with DIAG.labelled(f"{proj}: {rel}"):  # the generation call's status row
            descs = await asyncio.to_thread(describe_symbols, self.config.generate, syms)
        if not descs:
            return {"described": 0, "file": rel}
        store = SymbolIndex(self.paths.project_dir(proj))
        patched = 0
        with self.code.lock(proj):
            for fq, sym in pending.items():
                cur = store.read(fq)
                if cur is None or cur.get("content_hash") != sym.get("content_hash"):
                    continue  # dropped / re-edited → skip
                # by the symbol's own `fqn` — the blob labelled each block with it,
                # so an exact hit is expected. Matching on the bare `name` first is
                # what let two same-named methods in one file overwrite each other's
                # description. `fq` here is the store KEY (a reference); the name the
                # model echoed is a different string and is carried in the payload.
                d, kw = match_meta(str(sym.get("fqn") or ""), descs)
                if d:
                    cur["description"] = d
                    cur["keywords"] = kw  # [] included — marks the attempt durable
                    store.write(cur)
                    patched += 1
        if patched:
            self.code.bump_epoch(proj)  # queries now see fresh descriptions
        return {"described": patched, "file": rel}

    async def index_phased(
        self,
        proj: str,
        root: Path,
        globs: list[str],
        budget_s: float | None = None,
        crib_at: float | None = None,
    ) -> dict[str, Any]:
        """Re-index a project in PHASES under one budget, the most useful work
        first (design "Transient projects, out-of-store homes, and code overlays":
        a bundle's overlay re-indexed in the sandbox against a PR checkout):

          1. extract: changed/added files' STRUCTURE (hash-gated: unchanged files
             cost nothing), then the records of files that are gone are dropped;
          2. reresolve: every record's in-project callers rebuilt from every
             record's calls, and calls that now point at nothing reported as
             DANGLING (still called, removed or renamed);
          3. describe: symbols still waiting for a description, file by file.

        Each phase reports what it left unfinished; a phase the budget never
        reached says so. The top-level counts are the extract sweep's, so the
        result reads like a plain index."""
        loop = asyncio.get_running_loop()
        deadline = (loop.time() + budget_s) if budget_s is not None else None

        def remaining() -> float | None:
            return None if deadline is None else max(deadline - loop.time(), 0.0)

        def spent() -> bool:
            return deadline is not None and loop.time() >= deadline

        def file_hashes() -> dict[str, str]:
            return {str(e["file"]): str(e.get("file_hash") or e.get("content_hash") or "")
                    for e in self.code.records(proj) if e.get("file")}

        before = file_hashes()
        files = self.services.enumerate_code_files(root, globs)
        extract = await self._index_project_code(
            proj, root, globs, remaining(), crib_at, describe_mode="none", files=files)
        present = {str(f.resolve().relative_to(root.resolve())) for f in files}
        deleted = sorted(set(before) - present) if extract["complete"] else []
        for rel in deleted:
            self.code.drop_file(proj, rel)
        after = file_hashes()
        # the files this pass re-extracted: their records' hash moved (or new)
        # (a file emptied of symbols has no `after` entry but is still on disk:
        # it changed, and its old edges must go too)
        changed = {f for f in before.keys() | after.keys()
                   if before.get(f) != after.get(f)} - set(deleted)
        phases: dict[str, Any] = {
            "extract": {"complete": extract["complete"],
                        "remaining_files": extract["remaining"],
                        "changed_files": sorted(changed),
                        "deleted_files": deleted},
        }
        if spent():
            phases["reresolve"] = {"complete": False, "reason": "budget spent"}
        else:
            phases["reresolve"] = await asyncio.to_thread(
                self.reresolve_edges, proj, changed, set(deleted))
        phases["describe"] = await self._describe_pending(proj, root, spent)
        out = {**extract, "phases": phases}
        out["complete"] = all(ph.get("complete") for ph in phases.values())
        if dangling := phases["reresolve"].get("dangling"):
            out["dangling"] = dangling
        return out

    def reresolve_edges(
        self, proj: str, changed: set[str], deleted: set[str] | None = None
    ) -> dict[str, Any]:
        """Bring the edges that touch re-extracted files up to date, from the
        language server's own data, leaving every other edge as it was.

        A re-extracted (`changed`) file's records carry fresh edges both ways
        (outgoing calls, and incoming callers from the server's call hierarchy
        across the checkout): they are kept. A record in an UNCHANGED file drops
        any caller located in a changed or `deleted` file (those callers' current
        calls are the authority) and gains each changed-file record whose calls
        now reach it. Edges between unchanged files are untouched. An edge is
        `name [file]`, resolved against (name, file); a call into a changed or
        deleted file that no record answers is reported as `dangling` (still
        called, removed or renamed)."""
        from .codeindex import SymbolIndex
        from .symbols import decode_edge, encode_edge

        touched = set(changed) | (deleted or set())
        with self.code.lock(proj):
            recs = self.code.records(proj)
            by_key: dict[tuple[str, str], list[int]] = {}
            for i, e in enumerate(recs):
                by_key.setdefault((str(e.get("name")), str(e.get("file"))), []).append(i)
            incoming: dict[int, set[str]] = {}
            dangling: list[dict[str, Any]] = []
            for e in recs:
                me = encode_edge(str(e.get("name")), str(e.get("file")))
                from_changed = str(e.get("file")) in changed
                for c in e.get("calls") or []:
                    cproj, name, rel, _ = decode_edge(c, proj)
                    if cproj != proj:
                        continue
                    hits = by_key.get((name, rel))
                    if hits:
                        if from_changed:
                            for i in hits:
                                incoming.setdefault(i, set()).add(me)
                    elif rel in touched:
                        dangling.append({"caller": me, "callee": c,
                                         "file": e.get("file"), "line": e.get("line")})
            store = SymbolIndex(self.paths.project_dir(proj))
            updated = 0
            for i, e in enumerate(recs):
                if str(e.get("file")) in changed:
                    continue  # the server just recorded its callers
                old = list(e.get("called_by") or [])

                def stale(c: str) -> bool:
                    cproj, _name, rel, _loc = decode_edge(c, proj)
                    return cproj == proj and rel in touched

                new = sorted({c for c in old if not stale(c)} | incoming.get(i, set()))
                if new != sorted(old):
                    e["called_by"] = new
                    store.write(e)
                    updated += 1
            if updated:
                self.code.bump_epoch(proj)
        if updated:
            self.code.refresh(proj)
        return {"complete": True, "records_updated": updated,
                "dangling": sorted(dangling, key=lambda d: (str(d["file"]),
                                                             str(d["caller"])))}

    async def _describe_pending(self, proj: str, root: Path, spent: Any) -> dict[str, Any]:
        """Describe the project's symbols still waiting for one (content but no
        description), file by file, until `spent()`. The budget is checked
        between files: one file's describe call runs to completion (bounded by
        [generate] timeout), so it can overrun the budget by that much."""
        if self.config.generate.resolved_mode() == "off":
            return {"complete": True, "skipped": "[generate] mode = off"}
        by_file: dict[str, dict[str, dict]] = {}
        for e in self.code.records(proj):
            if e.get("content_hash") and not e.get("description") and e.get("file"):
                by_file.setdefault(str(e["file"]), {})[symbol_key(e)] = e
        described = files_done = 0
        failed: list[dict[str, str]] = []
        todo = sorted(by_file)
        for n, rel in enumerate(todo):
            if spent():
                return {"complete": False, "described": described,
                        "files_described": files_done, "remaining_files": len(todo) - n,
                        **({"failed": failed} if failed else {})}
            try:
                r = await self._describe_and_patch(proj, root, rel, by_file[rel])
                described += r.get("described", 0)
                files_done += 1
            except Exception as exc:  # noqa: BLE001 — one file's LLM failure: go on
                failed.append({"file": rel, "error": str(exc)})
        return {"complete": not failed, "described": described,
                "files_described": files_done, "remaining_files": len(failed),
                **({"failed": failed} if failed else {})}

    async def _index_project_code(
        self,
        proj: str,
        root: Path,
        globs: list[str],
        budget_s: float | None = None,
        crib_at: float | None = None,
        describe_mode: str = "inline",
        files: list[Path] | None = None,
    ) -> dict[str, Any]:
        """Index every source file under `globs` (or `files`, already enumerated).
        Non-code files self-skip (NoServer).

        `budget_s` makes the sweep RESUMABLE: files not reached before the soft deadline
        are DEFERRED (not processed this call) and reported as `remaining` with
        `complete=False`, so a long reindex fits inside a bounded (e.g. MCP) call and the
        caller re-invokes to continue — the content-hash/keyword gate skips finished files."""
        from .codeindex import SymbolIndex

        if files is None:
            files = self.services.enumerate_code_files(root, globs)
        loop = asyncio.get_running_loop()
        # None: unbounded; 0 or less: no time at all (everything deferred)
        deadline = (loop.time() + budget_s) if budget_s is not None else None
        deferred = 0
        # Parse the prior index ONCE and group it BY FILE, so each call is handed only
        # its own file's entries. Grouping is what actually makes this O(N): the old
        # by-fqname dict still had to be scanned per file to find that file's symbols
        # (twice — the vanished set and the deletion gate), so it moved the
        # O(files × symbols) off disk rather than removing it.
        prior_by_file: dict[str, list[dict]] = {}
        for _e in self.code.records(proj):
            prior_by_file.setdefault(str(_e.get("file") or ""), []).append(_e)
        # Index files CONCURRENTLY, bounded by [generate].concurrency (same default as
        # the notes describe path). The per-file describe is a network-bound LLM call
        # and _index_code_file_tracked takes the project lock only for the tiny write (not the
        # LLM), so N-at-once cuts the cold-onboard wall-clock ~N×. Bulk sweep pins the
        # root to the project's `.crib` root (consistent source_root) and skips the
        # per-file edge-patch (the LSP hands each file its cross-file edges directly).
        sem = asyncio.Semaphore(max(1, self.config.generate.concurrency))

        # MEMBERSHIP pins (docs §3.2): didOpen the sweep's FULL doc set on servers
        # whose spec opts in (`pinWorkspace`) — an open doc is in the server's
        # analysis set even when its own discovery would miss it (shuck can't find
        # extensionless autoloads), so cross-file edges cover everything crib
        # enumerated. Held for the sweep, released in the finally.
        from .codeindex import _POOL, server_for

        extra_roots = [
            r["root"].resolve()
            for r in self.services.project_refs(proj)
            if r["root"] is not None
            and not r["root"].resolve().is_relative_to(root.resolve())
        ]
        pins: dict[str, tuple[list[str], dict, list[tuple[Path, str]]]] = {}
        for f in files:
            sel = server_for(str(f.resolve().relative_to(root.resolve())), abspath=f)
            if sel and sel[3].get("pinWorkspace"):
                label, argv, lang, spec = sel
                pins.setdefault(label, (argv, spec, []))[2].append((f, lang))
        for label, (argv, spec, docs) in pins.items():
            try:
                await asyncio.to_thread(
                    _POOL.pin_docs, root, label, argv, spec, docs, extra_roots
                )
            except Exception:  # noqa: BLE001 — pinning is best-effort enrichment
                pass

        async def _one(f: Path) -> tuple[Path, dict[str, Any] | None, str | None]:
            rel = str(f.resolve().relative_to(root.resolve()))
            async with sem:
                # DEADLINE check after acquiring the slot: a file that queued past the
                # budget is deferred to the next call, not processed now.
                if deadline is not None and loop.time() > deadline:
                    return f, {"deferred": True}, None
                try:
                    r = await asyncio.to_thread(
                        self._index_code_file_tracked,
                        root,
                        rel,
                        proj,
                        False,
                        prior_by_file.get(rel, []),
                        describe_mode,
                    )
                    if (r or {}).get("descriptions_error"):
                        # live desc-fail visibility: a rate-limited describe must
                        # never look like progress on the ticker
                        with self.code.indexing_lock:
                            sw = self.code.sweeps.get(proj)
                            if sw is not None:
                                sw["failed"] = (sw.get("failed") or 0) + 1
                    return f, r, None
                except Exception as exc:  # noqa: BLE001 — one bad file never aborts the sweep
                    return f, None, str(exc)
                finally:
                    with self.code.indexing_lock:  # live progress for `status` pollers
                        sw = self.code.sweeps.get(proj)
                        if sw is not None:
                            sw["done"] = (sw.get("done") or 0) + 1

        syms = desc = indexed = describes_failed = 0
        errors: list[dict[str, str]] = []
        # Files the sweep could not READ (undecodable/vanished). Distinct from the
        # ordinary self-skip of a non-code file (no LSP server), which is expected
        # and silent — these are reported so a hole in the index is never invisible.
        skipped: list[dict[str, str]] = []
        # Code files the server returned NO symbols for (crib.emptyextract).
        empty: list[dict[str, Any]] = []
        with self.code.indexing_lock:
            entry: dict[str, float | None] = {
                "done": 0,
                "total": len(files),
                "started": time.monotonic(),
                # scope fingerprint: the .crib mtime this enumeration came from —
                # a kick against a changed .crib can detect the mismatch and
                # warn instead of racing a stale-scoped sweep.
                "crib_at": crib_at,
            }
            self.code.sweeps[proj] = entry
        try:
            for f, r, err in await asyncio.gather(*(_one(f) for f in files)):
                if (r or {}).get("deferred"):
                    deferred += 1
                elif err is not None:
                    errors.append({"file": str(f), "error": err})
                elif isinstance(r, dict) and r.get("skipped"):
                    if r.get("skipped_kind") == "unreadable":
                        skipped.append({"file": str(f), "error": r["skipped"]})
                    elif r.get("skipped_kind") == "empty":
                        empty.append({"file": str(f), "server": r.get("server"),
                                      "kept_prior": r.get("symbols", 0)})
                else:
                    indexed += 1
                    syms += (r or {}).get("symbols", 0)
                    desc += (r or {}).get("described", 0)
                    if (r or {}).get("descriptions_error"):
                        describes_failed += 1
            # NATURAL finish RETAINS the entry (with final counts + stamp) — the
            # poller's 'finished OK' must be distinguishable from 'vanished' or
            # 'never started' long after; the project's NEXT sweep replaces it.
            # (A CANCEL pops the counters here via raised CancelledError below —
            # its stale 'running' entry is exactly what must not linger.)
            with self.code.indexing_lock:
                sw = self.code.sweeps.get(proj)
                if sw is not None:
                    sw["done"] = sw.get("total") or sw.get("done")
                    sw["finished_at"] = time.time()
        except asyncio.CancelledError:
            with self.code.indexing_lock:
                self.code.sweeps.pop(proj, None)
            if pins:
                await asyncio.to_thread(_POOL.unpin, root)
            raise
        finally:
            if pins:
                await asyncio.to_thread(_POOL.unpin, root)
        out: dict[str, Any] = {
            "files_indexed": indexed,
            "files_seen": len(files),
            "symbols": syms,
            "described": desc,
            "describes_failed": describes_failed,
            "complete": deferred == 0,
            "remaining": deferred,
        }
        if deferred == 0:
            # Stamp only a sweep that reached every file. A run cut short by the
            # budget leaves part of the project at the old shape, and claiming
            # otherwise is what would let an incremental write in on top of it.
            SymbolIndex(self.paths.project_dir(proj)).record_schema()
        if errors:
            out["errors"] = errors
        if skipped:
            out["skipped"] = skipped
            print(
                f"[crib] code index {proj}: {len(skipped)} unreadable file(s) "
                f"skipped (first: {skipped[0]['file']})",
                file=sys.stderr,
            )
        if empty:
            out["empty_extracts"] = empty
            servers = sorted({str(e["server"]) for e in empty})
            print(
                f"[crib] code index {proj}: {len(empty)} code file(s) got NO symbols "
                f"from {', '.join(servers)} (first: {empty[0]['file']}): the server "
                "may not have loaded its language's runtime; `crib project doctor` "
                "has the list",
                file=sys.stderr,
            )
        return out
