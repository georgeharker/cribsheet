"""Crib — the core service. Implements the tool verbs (DESIGN §5).

Both the MCP server and the CLI call into this; tests exercise it directly. All
writes go through `_write_note` so every mutation stashes a version and funnels
through the one hash-gated `index_file`.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import dataclasses
import datetime
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .bundle import VECTORS_FILE
from .access import WriteAccess
from . import __version__, claudemem, facets, notes
from .chunk import (
    CHUNK_SCHEMA_VERSION,
    kind_of,
    kinds_in,
    pillar_of,
    section_key,
    section_line_map,
)
from .claudemem import MemoryBindings
from .codeindexer import CodeIndexer
from .diag import DIAG
from .codequery import CodeQuery
from .codestore import CodeStore, StoreCode
from .codestore import format_sweep
from .config import Config, CribLink, ProjectConfig, portable_path, resolve_project
from .designs import Designs
from .embed import build_embedder, embed_query_batch
from .errors import CribUserError
from .gitbacking import GitBacking
from .indexer import IndexEngine, IndexResult
from .fields import conditions, matches, require, setting
from .learnings import AnchoredSet, Learnings
from .notes import Note, NoteParseError
from .notestore import (
    DESIGN_SPEC,
    LEARNINGS_SPEC,
    NOTES_SPEC,
    PLANS_SPEC,
    STORE_SPECS,
    NoteStore,
)
from .paths import (
    FacetLocation,
    Paths,
    ProjectPathResolver,
    ProjectPaths,
    check_project_name,
    confine,
)
from .project_services import ProjectServices
from .refs import Refs
from .sources import SRC_PREFIX, SourceRoots, src_relpath
from .store import Hit, Store
from .util import derived_ulid
from .symbols import fqn_of as _symbol_fqn
from .symbols import key as _symbol_key
from .versions import VersionRing
from .watch import CodeWatcher, Watcher


def _slug(title: str) -> str:
    keep = "".join(c if c.isalnum() or c in " -_" else "" for c in title)
    return "-".join(keep.lower().split()) or "note"


# Built-in distill instruction (knowledge-capture §4); a project's `.cribproject`
# `distill_prompt` overrides it.
DEFAULT_DISTILL_PROMPT = (
    "Revise this note to be tighter and cleaner while preserving meaning. "
    "Compress verbose prose, merge duplicated points, normalize structure. "
    "KEEP every fact, decision, gotcha, and API detail; DROP deliberation, "
    "hedging, and restated context. Preserve code blocks and commands VERBATIM. "
    "Return ONLY the revised note body in markdown — no preamble, no fences."
)


# The polling interval for bounded JOINS inside a kick/wait sweep — the poll
# contract's own cadence: a join checks the sweep every interval until it is
# done. Lives HERE (app), not server (server imports app; never the reverse);
# server.py re-exports its own copy for the MCP face's historic progress loop.
_PROGRESS_EVERY_S = 2.0


@dataclass
class LookupHit:
    project: str
    relpath: str
    heading: str
    title: str
    snippet: str
    score: float
    line_start: int | None = None  # 1-based span of the section in the file,
    line_end: int | None = None  # resolved against current disk (None if gone)
    # True while this project's vectors are still being rebuilt after a store wipe
    # (embedder profile change): the result set is INCOMPLETE, not authoritative
    index_rebuilding: bool = False
    # True when this hit IS a design decision that a dep change has tainted — the
    # ambient marker, on the same footing as `index_rebuilding`: the moment an
    # agent retrieves a stale decision is the only moment the warning can change
    # what it does with it.
    tainted: bool = False
    # Which pillar store the hit came from — relpaths are store-relative, so the
    # pillar is part of resolving one back to a file.
    store: str = "notes"
    # Per-hit signal annotation, straight off `Hit.signals` ("which route drove
    # this hit"): dense cosine, sparse BM25 term, winning alias label. None when
    # the producer doesn't track routes. Additive output — consumers that don't
    # know it ignore it.
    signals: dict[str, Any] | None = None


def _resolve_embed_config(config: Config) -> Any:
    """Pick the embed model by *active profile*, reusing the `models.toml`
    profiles the generation layer already uses (`select(profile, "embed")`). The
    profile is chosen **externally** — `$CRIB_PROFILE` (a per-host picker, the
    Python analog of zsh-ai's per-host `zstyle ':zsh-ai:*' profile`), falling back
    to `[generate].profile`. A capable box picks a profile whose `embed` names a
    bigger model; a Pi sets nothing and keeps `[embed].model`. No model name lives
    outside the config — only the profile does. Falls back to `[embed]` on any
    miss (no profile, no `embed` key, unreadable config)."""
    profile = os.environ.get("CRIB_PROFILE") or config.generate.profile
    if profile and config.generate.config:
        # llmkit is optional and we don't own its config schema; the realistic
        # failures are it being absent (ImportError), an unreadable config file
        # (OSError), or a missing/malformed profile (KeyError/ValueError). Any of
        # those means "no usable profile" → fall back to the declared embed. A
        # genuinely unexpected error is left to surface, not hidden.
        with contextlib.suppress(ImportError, OSError, KeyError, ValueError):
            from llmkit.bridge import load

            conf = load(str(Path(config.generate.config).expanduser()))
            spec = conf.select(profile, "embed")
            if spec:
                return replace(config.embed, model=spec)
    return config.embed


def _stored_dim(store: Store) -> int | None:
    """Dimension of the vectors the store already holds (None when empty or the
    backend can't say). Feeds `build_embedder`'s refusal to degrade to the hash
    embedder over real-model vectors — best-effort, so a store that can't be
    probed at construction never blocks startup."""
    try:
        return store.current_dim()
    except Exception:  # noqa: BLE001 — an unreachable store fails later, loudly
        return None


def _min_max(vals: list[float]) -> list[float]:
    """Scale `vals` into [0,1] over their own range (a flat list maps to 0).

    The shared half of both range-matched rerank stages (`Crib._rerank` for notes,
    `Crib._rerank_code` for code): normalize the fusion score AND the cross-encoder
    score over the same head, then SUM — which keeps the fusion's magnitude instead
    of discarding it the way RRF does (measured to regress cross-domain)."""
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    return [(v - lo) / rng for v in vals]



def _kinded(
    follows: list[str] | None, rests_on: list[str] | None, informed_by: list[str] | None
) -> dict[str, list[str]] | None:
    """Refs given with an explicit dependency kind, keyed by the kind."""
    out = {k: v for k, v in (("follows", follows), ("rests_on", rests_on),
                             ("informed_by", informed_by)) if v}
    return out or None



class Crib:
    def __init__(self, paths: Paths, config: Config, store: Store) -> None:
        # every component below gets THESE paths: the context dir applied
        paths = paths.with_context(config)
        self.paths = paths
        self.config = config
        self.store = store
        embed_cfg = _resolve_embed_config(config)
        # Persist what's embedded (crib.embedcache): alias vectors and code
        # descriptions are re-embedded at every start otherwise. Vectors only;
        # any search index is built in memory.
        from . import embedcache

        # Keyed on what `build_embedder` ACTUALLY returned (its `model_id`), not on
        # `embed_cfg.model`: a missing backend falls back to the hash embedder, and
        # the config key would file those vectors under the real model's name.
        self.embedder = embedcache.wrap(
            build_embedder(embed_cfg, stored_dim=_stored_dim(store)),
            store,
        )
        # A bundle (crib.bundle) carries its vectors as a file: a fresh store
        # (e.g. on --store scratch) loads it, so the rebuild re-embeds nothing.
        if (
            paths.root is not None
            and (vecs := paths.data_dir / VECTORS_FILE).is_file()
            and callable(getattr(store, "ec_import", None))
            and store.ec_count() == 0  # type: ignore[attr-defined]
        ):
            try:
                n = store.ec_import(vecs)  # type: ignore[attr-defined]
                print(f"[crib] bundle vectors loaded: {n}", file=sys.stderr)
            except Exception as e:  # noqa: BLE001 — a cache: re-embedding still works
                print(f"[crib] bundle vectors not loaded: {e}", file=sys.stderr)
        # The keyword_index / summary_index enrichments, mapped into the store
        # (crib.enrichments): what the BM25 corpus and the alias index read.
        from .enrichments import Enrichments

        self.enrichments = Enrichments(
            store, self.embedder, lambda p: self.project_paths(p).project_dir
        )
        self.index = IndexEngine(
            store,
            self.embedder,
            config.chunk.window_words,
            config.chunk.overlap_words,
            keyword_map=self.enrichments.keyword_map,
            alias_vectors=self.enrichments.alias_vectors,
        )
        # DESIGN §14: network git is CLI-side (the terminal owns auth) — the
        # daemon only ever snapshots/reads history locally.
        self.git = GitBacking(paths.data_dir, allow_network=False)
        self.versions = VersionRing(paths.versions_dir, config.versions_keep)
        # Where each project's DATA tier lives — the global store, or a repo
        # subdir it was adopted into (docs/plans/repo-local-storage). Cached per
        # project because every note read/write hits it; `project_adopt`/
        # `project_release` invalidate. The INDEX tiers never move (see
        # `Paths.project_dir`), so only notes + their ring resolve through here.
        self.project_paths = ProjectPathResolver(paths, config)
        # Pillar stores: one parameterized note-file store implementation (path
        # resolution + the write path: stash→save→index), instantiated per pillar
        # over the SAME shared backends (vector store / IndexEngine / ring /
        # resolver) — the pillars differ only by their StoreSpec. Crib keeps
        # delegators for the notes pillar (below); the facet layers own theirs.
        # One per facet in the registry (crib.facets), by store name: the
        # routing table for relpath-first entry points (the watcher, migration).
        # A declared facet whose definition this store hasn't been conformed to
        # (`crib facets sync`) is PENDING: no store, not indexed or watched; its
        # verbs refuse with the reason.
        self.pending_facets: dict[str, str] = store.facet_pending()
        if self.pending_facets and paths.root is not None:
            # Confined mode: the store is a disposable cache rebuilt from the
            # root, and the facets come from the root's (trusted) config, so
            # conform it here rather than leave a bundle's routines/agents
            # unlisted until someone runs `facets sync`. Never drops a facet.
            try:
                store.facet_sync(drop=False)
                self.pending_facets = store.facet_pending()
            except Exception as e:  # noqa: BLE001 — stays pending, verbs say why
                print(f"[crib] confined: facet sync skipped: {e}", file=sys.stderr)
        # which projects this instance may write (crib/access.py; None = all)
        self.access = WriteAccess(config.writable, read_only=paths.in_context)
        self._sweep_warned: set[str] = set()  # scheduled-delete failures, reported once
        # Scheduled deletes: each transient project's expiry, read from its stub
        # into an in-memory queue (the stubs are the truth: scanned once at the
        # sweeper's start); the sweeper waits on the soonest, and a stub change
        # (the watcher, or a create/rename here) wakes it to wait again.
        from . import expiry as _expiry

        self._expiry = _expiry.ExpiryTable()
        self._expiry_wake: asyncio.Event | None = None
        self.pillars: dict[str, NoteStore] = {
            spec.name: NoteStore(
                paths, store, self.index, self.versions, self.project_paths, spec,
                access=self.access,
            )
            for noun, spec in STORE_SPECS.items()
            if noun not in self.pending_facets
        }
        self.notestore = self.pillars[NOTES_SPEC.name]
        self.designstore = self.pillars[DESIGN_SPEC.name]
        self.planstore = self.pillars[PLANS_SPEC.name]
        self.learningstore = self.pillars[LEARNINGS_SPEC.name]
        self.memory_bindings = MemoryBindings(paths.data_dir / "memory-bindings.json")
        self._reranker: Any = None  # lazy cross-encoder, warm for the daemon
        self._rerank_warned = False  # a scoring failure reported once
        self._watcher: Watcher | None = None
        self._code_watcher: CodeWatcher | None = None
        self._describe_q: Any = None  # DescribeQueue, started by the daemon
        self._mirror: Any = None  # MemoryMirror, started by the daemon
        # auto keyword_index refresh (daemon): per-note settle timers, plus strong
        # refs for ALL fire-and-forget daemon tasks (backlogs, refreshes) — an
        # unreferenced asyncio task is GC-collectable mid-flight
        self._kw_timers: dict[tuple[str, str], asyncio.TimerHandle] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        # projects left in an in-flight reconcile sweep (None = not reconciling);
        # the `status` progress signal for the backgrounded startup reconcile
        self._reconcile_remaining: int | None = None
        self._reconcile_reason: str | None = None  # why (e.g. an embedder change)
        # Projects whose chunks a store wipe took and whose re-embed sweep hasn't
        # reached them yet — retrieval against one is THIN, so its hits say so
        # (`index_rebuilding`). Cleared per project as the recovery sweep finishes it.
        self._resweep_pending: set[str] = set()
        # projects whose in-repo store isn't on this machine and that startup work
        # has already warned about (one line each, not one per sweep/event)
        self._warned_unavailable: set[str] = set()
        # the daemon's loop, set once it exists — the only place a background
        # recovery sweep can outlive the call that scheduled it
        self._daemon_loop: asyncio.AbstractEventLoop | None = None
        self._on_close: Callable[[], None] | None = None
        # The code subsystem's shared per-project state (resident cache, freshness
        # epoch, write locks, in-flight/sweep tracking) — owned by CodeStore; the
        # methods below reach through `self.code` (codestore.py).
        self.code = CodeStore(paths, config, store, self.embedder)
        # Cross-project refs (.crib refs:) — resolution + edge attribution. Needs two
        # Crib-owned callables it can't own: a ref's resident cache (carries the
        # pipeline revalidate hook) and nested-.crib boundary detection (shared with
        # code enumeration). Crib keeps delegators (below) for its many callers.
        self.refs = Refs(paths, self._store_code, self._nested_project_roots,
                         self.code.view)
        # The project-layer surface the indexing pipeline depends on — narrow deps
        # (refs + code + config for resolution/ref-context, plus two injected callables
        # for enumeration + watcher registration). No back-reference to Crib.
        self.services = ProjectServices(
            self.refs,
            self.code,
            paths,
            config,
            self._enumerate_code_files,
            self._register_code_root,
            self._require_write,
        )
        # The code-index pipeline (extract → describe → persist), over CodeStore +
        # ProjectServices. Crib keeps delegators (below) so the watcher, the resident
        # revalidate hook, and project setup/index call it unchanged.
        self.indexer = CodeIndexer(self.services)
        # What background generation already failed on (crib.genledger): in the
        # store's own database when it has one, so it survives restarts.
        from .genledger import for_store

        self.ledger = for_store(store)
        self.indexer.set_ledger(self.ledger)
        # In-flight project_index JOBS (proj → {task, crib_at}): the join-don't-
        # restart registry. A re-invoke while a sweep runs awaits the existing task
        # instead of racing a second one — the zero-reset counter bug, fixed at the
        # source. Same-process only (the daemon is the shared process).
        self.code_jobs: dict[str, dict[str, Any]] = {}
        # in-flight RELOCATE jobs (proj → task + live progress): the heavy half
        # (mount rekey + citation rewrite + rehash) runs daemon-owned so a client
        # disconnect (the combiner's 90s cap) can never cancel it mid-embed —
        # learned live on the mcp-combiner relocation;
        self.relocate_jobs: dict[str, dict[str, Any]] = {}
        # Durable symbol learnings, over refs + their own pillar store.
        # Crib keeps resolve_project + delegate public wrappers (learning_add/…).
        # One per anchored facet in the registry (crib.facets): learnings, and any
        # declared facet whose items are about a code symbol.
        self.anchored: dict[str, Learnings] = {
            spec.noun: Learnings(paths, self.refs, self._facet_store(spec.noun),
                                 self.code.records, noun=spec.noun)
            for spec in facets.FACETS
            if spec.has("anchored") and spec.noun not in self.pending_facets
        }
        self.learnings = self.anchored["learning"]
        # Design decisions + plan items (notes under design/ and plans/) and the
        # dependency graph over them. Same shape: Crib resolves, Designs executes.
        # Every graph facet's store (links + status), pending ones aside.
        self.designs = Designs(paths, {
            spec.noun: self.pillars[spec.store]
            for spec in facets.FACETS
            if spec.has("links") and spec.has("status") and spec.store in self.pillars
        }, self.notestore)
        # Code-index queries (lookup/xref/dossier/graph) over refs + learnings + the
        # resident cache. Crib keeps resolve_project + delegate public wrappers.
        self.query = CodeQuery(
            self.refs,
            AnchoredSet(tuple(self.anchored.values())),
            self.embedder,
            self._store_code,
            self._require_code_index,
        )

    # --- construction ------------------------------------------------------
    @classmethod
    def open(cls, store: Store | None = None) -> "Crib":
        paths = Paths.resolve().ensure()
        config = Config.load(paths.config_file)
        on_close: Callable[[], None] | None = None
        if store is None:
            store, on_close = _build_store(paths, config)
        crib = cls(paths, config, store)
        crib._on_close = on_close
        return crib

    # --- lifecycle ---------------------------------------------------------
    def start_watchers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the file watcher on `loop` — the SAME loop the tools run on, so
        the per-path index locks coordinate writers and watcher (DESIGN §4)."""
        if self._watcher is not None:
            return
        self._daemon_loop = loop  # a loop that outlives a tool call exists now
        # Watch roots = the global `projects/` tree PLUS each AVAILABLE in-repo
        # store's notes dir. Computed once at start, so a mid-life adoption takes
        # effect on the next daemon start — the same accepted limitation as
        # memory bindings (DESIGN §13).
        self._watcher = Watcher(
            self.paths.projects_dir,
            self._on_fs_change,
            loop,
            self._in_root(self._in_repo_store_roots()),
            on_records=self._on_record_change,
            mapped=self._in_root(self._mapped_facet_roots()),
            on_stub=self._on_stub_change,
        )
        self._watcher.start()
        # Code watcher — reindexes source on edit (notes-watcher reloads notes,
        # code-watcher reindexes code). Seed it with every code-indexed project's root.
        self._code_watcher = CodeWatcher(self._on_code_change, loop)
        from .codeindex import SymbolIndex

        for name in self.projects():  # `projects()` returns plain names
            root = SymbolIndex(self.paths.project_dir(name)).source_root()
            # confined mode watches nothing outside the root (a source checkout
            # never sits inside it): indexing there is explicit
            if root is not None and self.paths.root is None and self._may_write(name):
                self._code_watcher.watch_root(name, root)
        self._code_watcher.start()
        # Deferred describe: the code-watcher persists STRUCTURE eagerly and hands the
        # changed symbols to this per-file backoff queue, so an edit burst coalesces to
        # one focused LLM describe once the file settles (docs § Deferred describe).
        from .describe_queue import DescribeQueue

        gen = self.config.generate
        self._describe_q = DescribeQueue(
            loop,
            self.indexer._describe_and_patch,
            base=gen.describe_backoff_base,
            cap=gen.describe_backoff_cap,
        )
        self.indexer.set_describe_queue(self._describe_q)
        # Self-heal: a crash (or clean stop) mid-window leaves symbols with structure
        # but a blank description — re-drive them so nothing stays undescribed. Ditto
        # the notes keyword facet (refresh timers cancelled on stop): elaborate's
        # content-hash gate is its durable signal, so the catch-up is a cheap no-op
        # when nothing was lost.
        self._spawn_bg(loop, self._describe_backlog(), "describe backlog")
        # Records changed while crib was down (a git pull, another machine's sync):
        # the watcher only sees edits from now on, and reads refresh lazily.
        self._spawn_bg(loop, self._refresh_records_at_start(), "symbol refresh (startup)")
        self._spawn_bg(loop, self._keyword_backlog(), "keyword backlog")
        # resident: status shows its next scheduled delete instead (next_delete)
        self._spawn_bg(loop, self._transient_sweeper(), "transient expiry", listed=False)
        # Is the platform delivering file events? (fseventsd can saturate and
        # delay them for minutes.) While it isn't, a catch-up sweep stands in.
        d = self.config.daemon
        self._watcher.start_probe(d.watch_probe_s, d.watch_catchup_s,
                                  self._catch_up_while_degraded)

    async def _sync_mappings(self, proj: str, link: CribLink) -> dict[str, Any]:
        """Record the repo's `.crib` `facets:` mappings in the project's stub (the
        daemon, watcher and reconcile find them with no cwd), and reindex every
        facet whose mapping changed. Nothing changed: nothing written."""
        want: dict[str, dict[str, Any]] = {}
        for noun, m in link.facets.items():
            root = link.facet_dir(noun)
            if root is None or m.prefix is not None:
                continue  # a prefixed mapping (docs) is registered by its sweep
            want[noun] = {"root": portable_path(root, self.config.locations),
                          "glob": m.glob, "read_only": m.read_only, "ids": m.ids}
        pp = self.project_paths(proj)
        pcfg = ProjectConfig.load(pp.config_file, proj)
        had = pcfg.mappings or {}
        for noun in self._stranded_by(proj, link, had, want):
            want[noun] = had[noun]  # keep it recorded: release / a move can use it
        if had == want:
            return {}
        pcfg.mappings = want or None
        pcfg.save(pp.config_file)
        self.project_paths.invalidate(proj)
        self._rewatch(proj)
        out: dict[str, Any] = {}
        for noun in sorted(set(had) | set(want)):
            if had.get(noun) == want.get(noun) or noun in self.pending_facets:
                continue
            spec = facets.get(noun)
            if spec is None or spec.store not in self.pillars:
                continue
            # moved, added or dropped: the sweep re-reads the new home and drops
            # what was indexed from the old one
            res = await self.pillars[spec.store].reindex(proj)
            out[noun] = {"root": (want.get(noun) or {}).get("root"),
                         "files": res["files"], **({"unstamped": res["unstamped"]}
                                                   if res.get("unstamped") else {})}
        return out

    def _stranded_by(self, proj: str, link: CribLink, had: dict[str, Any],
                     want: dict[str, Any]) -> list[str]:
        """The crib-owned mappings (writable, stamped) that `.crib` dropped or
        moved while their items still sit at the recorded dir and the new home
        holds none: following the change would re-point the facet at an empty
        place and drop every indexed item, stranding the files. Each is warned
        about, naming the fix; the caller keeps it recorded."""
        from .filesync import scan

        out = []
        pp = self.project_paths(proj)
        for noun, old in had.items():
            new = want.get(noun)
            if new == old or old.get("read_only") or old.get("ids", "stamp") != "stamp":
                continue
            spec = facets.get(noun)
            if spec is None:
                continue
            loc = pp.mappings.get(spec.store)
            if loc is None or not loc.available:
                continue
            # the items, by the ids stamped in them: the new home "holds them"
            # only if files there carry those ids (what moving them looks like;
            # an unrelated README there doesn't count)
            ids = self._stamped_ids(loc.root, [r for r in scan(loc.root, ".md", recursive=True)
                                               if loc.owns(r)])
            n = len(ids)
            if not n:
                continue
            if new is None:
                home = pp.home_dir(spec.store)
                found = self._stamped_ids(home, [str(f.relative_to(home))
                                                 for f in home.rglob("*.md")]) if home.is_dir() else set()
            else:
                root = link.facet_dir(noun)
                m = link.facets[noun]
                nloc = FacetLocation(root, "", m.glob) if root is not None else None
                found = self._stamped_ids(root, [r for r in scan(root, ".md", recursive=True)
                                                 if nloc.owns(r)]) \
                    if root is not None and nloc is not None and root.is_dir() else set()
            if ids <= found:
                continue  # every item is at the new home
            what = "removed" if new is None else "moved"
            where = link.root / ".crib" if link.root is not None else ".crib"
            missing = len(ids - found)
            state = ("the new home is empty" if not found else
                     f"the new home holds {len(found)} of the facet's items")
            print(f"[crib] {where}: facets.{noun} was {what}, but {missing} of its "
                  f"item(s) are still in {loc.root} and {state} — "
                  f"keeping the mapping until they move: `crib project release` "
                  f"(back to crib's data dir), move the files"
                  f"{'' if new is None else ' to the new dir'}, or remove them if the "
                  f"facet is meant to start afresh, then re-run",
                  file=sys.stderr)
            out.append(noun)
        return out

    @staticmethod
    def _stamped_ids(root: Path, rels: list[str]) -> set[str]:
        """The ids stamped in these files under `root` (unreadable ones skipped)."""
        out: set[str] = set()
        for r in rels:
            with contextlib.suppress(OSError, UnicodeDecodeError):
                if nid := notes.scan_id((root / r).read_text()):
                    out.add(nid)
        return out

    def _rewatch(self, proj: str) -> None:
        """Bring the running watcher in line with `proj`'s storage after it
        changed (mappings recorded or dropped, adopt, release): its mapped
        facets' dirs and its in-repo store. No watcher (CLI, tests): nothing."""
        w = self._watcher
        if w is None:
            return
        self.project_paths.invalidate(proj)
        w.set_mapped(proj, {store: root for (name, store), root
                            in self._mapped_facet_roots(only=proj).items()})
        pp = self.project_paths(proj)
        if pp.in_repo and pp.available and pp.store_root is not None:
            w.add_store(proj, pp.data_root)
        elif proj in w.stores:
            w.forget_store(w.stores[proj])

    def _mapped_facet_roots(self, only: str | None = None) -> dict[tuple[str, str], Path]:
        """`{(project, store): root}` for every mapped facet (`.crib` `facets:`)
        whose directory is on this machine — the watcher's mapped roots. A
        pending facet (`crib facets sync`) isn't watched."""
        roots: dict[tuple[str, str], Path] = {}
        for name in ([only] if only is not None else self.projects()):
            for store, loc in self.project_paths(name).mappings.items():
                spec = facets.by_store(store)
                if spec is None or spec.noun in self.pending_facets or not loc.available:
                    continue
                roots[(name, store)] = loc.root
        return roots

    def _in_root(self, roots: dict[Any, Path]) -> dict[Any, Path]:
        """`roots` limited to those under the confined-mode root (all of them in
        a normal instance): confined mode watches nothing outside its root."""
        if (base := self.paths.root) is None:
            return roots
        return {k: v for k, v in roots.items()
                if Path(v).resolve().is_relative_to(base)}

    def _in_repo_store_roots(self) -> dict[str, Path]:
        """`{project: data root}` for every project adopted into a repo whose
        store is actually here — the extra watcher roots. The DATA ROOT, not the
        notes dir, so edits in every pillar sibling (design/, plans/, learnings/)
        are seen. An unavailable one is skipped with one warning rather than left
        to fail per event."""
        roots: dict[str, Path] = {}
        for name in self.projects():
            pp = self.project_paths(name)
            if not pp.in_repo:
                continue
            if self._skip_if_unavailable(pp, "not watching"):
                continue
            roots[name] = pp.data_root
        return roots

    def _skip_if_unavailable(self, pp: ProjectPaths, what: str) -> bool:
        """True (with ONE warning per project per process) when this project's
        in-repo store isn't on this machine. Startup work — the reconcile sweep,
        the watcher roots — must skip such a project, never crash the daemon: a
        repo that isn't cloned here is a normal state, not a fault."""
        if pp.available:
            return False
        if pp.project not in self._warned_unavailable:
            self._warned_unavailable.add(pp.project)
            print(
                f"[crib] {what} {pp.project}: its notes live in a repo at "
                f"{pp.store_token}, which is not on this machine "
                f"(clone it, add a [locations] entry, or `crib project release "
                f"{pp.project}`)",
                file=sys.stderr,
            )
        return True

    def _spawn_bg(
        self, loop: asyncio.AbstractEventLoop, coro: Any, name: str = "background",
        listed: bool = True,
    ) -> None:
        """Fire-and-forget on the daemon loop, with a strong reference held until done
        (asyncio keeps only weak refs — an unreferenced task can be GC'd mid-flight).
        `name` is how `status` lists it while it runs (crib.diag); a resident
        loop that runs for the daemon's whole life (`listed=False`) isn't
        "running" anything, and reports itself its own way."""
        from .diag import DIAG

        ctx = contextvars.copy_context()
        token = DIAG.job(name) if listed else None
        if token is not None:
            ctx.run(DIAG.bind, token)  # the task reports progress on its own row
        t = loop.create_task(coro, context=ctx)
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)
        if token is not None:
            t.add_done_callback(lambda _t: DIAG.done(token))

    async def _on_fs_change(self, project: str, store: str, relpath: str) -> None:
        if (spec := facets.by_store(store)) is not None and spec.noun in self.pending_facets:
            return  # not conformed yet (`crib facets sync`): nothing to index into
        pillar = self.pillars.get(store, self.notestore)
        if pillar.pending_move(project) is not None:
            return  # its items wait for `crib project adopt`: not served yet
        loc = pillar.location(project)
        if loc is not None and not loc.owns(relpath):
            return  # under the mapped dir, but not one of the facet's files
        await self.index.index_file(
            project, pillar.dir(project), relpath, store=pillar.spec.name,
            **pillar._policy(project),
        )
        # index_file keeps the chunks (and their stamp); the design/plan graph
        # keeps its own items and stamps, refreshed here rather than at the
        # next graph read
        kind = kind_of(pillar.spec.name)
        if kind in self.designs._stores:  # a graph facet keeps its own items
            await asyncio.to_thread(self.designs.refresh_files, project, kind, [relpath])

    async def _on_record_change(
        self, project: str, facet: str, names: list[str] | None
    ) -> None:
        """A batch of a facet's record files changed on disk (the watcher; see
        crib.watch.RECORD_TIERS): bring the store in line now, rather than at the
        next read. Reads still refresh, so whichever comes first does the work
        and the stamps make the other a no-op."""
        if project not in self.projects():
            return
        if facet == "symbol":
            await asyncio.to_thread(self._refresh_symbols, project, names)
        elif facet in ("keywords", "summary"):
            await asyncio.to_thread(self._refresh_enrichments, project, facet, names)

    def _refresh_enrichments(self, project: str, facet: str,
                             names: list[str] | None) -> None:
        # the BM25 corpus and the alias index fold these in: drop them on change
        if self.enrichments.refresh(project, facet, names):
            self.index.invalidate_caches(project)

    async def _catch_up_while_degraded(self) -> None:
        """What the watchers would have done, done by sweeping: the stamp-gated
        reconcile (only changed notes are read) and every project's symbol
        refresh. The enrichments refresh on their next read."""
        from .diag import DIAG

        with DIAG.track("watch catch-up sweep"):
            await self.reconcile_all()
            await self._refresh_records_at_start()
            if self._expiry_wake is not None:  # stub changes may have been missed
                self._sync_expiry_all()
                self._expiry_wake.set()

    def _refresh_symbols(self, project: str, names: list[str] | None = None) -> None:
        self.code.refresh(project, names)
        self.code.fill_vectors(project)

    async def _refresh_records_at_start(self) -> None:
        from .codeindex import SymbolIndex

        for name in self.projects():
            if not SymbolIndex(self.paths.project_dir(name)).is_populated():
                continue
            try:
                await asyncio.to_thread(self._refresh_symbols, name)
            except Exception as e:  # noqa: BLE001 — a read refreshes it later anyway
                print(f"[crib] startup refresh of {name!r} failed: {e}", file=sys.stderr)

    async def _on_code_change(
        self, project: str, changes: dict[str, tuple[str, bool]]
    ) -> None:
        """Reindex (or drop) the source files the watcher coalesced for a project —
        eager counterpart to the lazy query-time revalidation. Off the loop;
        best-effort (a transient syntax error mid-edit just leaves the prior entry
        until the next save). A batch too large to reindex file-by-file (a branch
        switch) collapses to a single revalidation sweep."""
        from .codeindex import _POOL
        from .watch import CODE_BATCH_FALLBACK

        # Pump the same events into the warm LSP sessions (docs §3.2) BEFORE
        # reindexing, so a server that doesn't self-watch the fs invalidates its
        # workspace index — cross-file edges then resolve against current code.
        by_root: dict[str, list[tuple[str, int]]] = {}
        for relpath, (root, deleted) in changes.items():
            if not relpath.startswith("\x00doc\x00"):
                by_root.setdefault(root, []).append((relpath, 3 if deleted else 2))
        for root, events in by_root.items():
            _POOL.notify_changes(Path(root), events)
        if len(changes) > CODE_BATCH_FALLBACK:
            # OUTER RUNNER (filesystem-watch callback): the OS calls us here at a
            # top-level event boundary, so an exception escaping would tear down the
            # watch loop and silently stop all indexing — hence the deliberate broad
            # catch. We do NOT swallow it: report it and let the next event retry.
            try:
                await asyncio.to_thread(self._revalidate, project)
            except Exception as e:  # noqa: BLE001 — outer runner, see above
                print(
                    f"[crib] watch revalidate failed for {project!r}: {e}",
                    file=sys.stderr,
                )
            return
        for relpath, (root, deleted) in changes.items():
            try:
                if relpath.startswith(
                    "\x00doc\x00"
                ):  # in-situ doc (see CodeWatcher._decode)
                    # index_file is async (asyncio locks) — await on THIS loop, don't
                    # thread it (a per-thread asyncio.run would strand stale-loop locks).
                    rel_to_repo = relpath[len("\x00doc\x00") :]
                    src_rel = src_relpath(Path(root).name, rel_to_repo)
                    await self.index.index_file(
                        project,
                        self.notes_dir(project),
                        src_rel,
                        content_path=self.abspath(project, src_rel),
                    )
                elif deleted and not (Path(root) / relpath).exists():
                    await asyncio.to_thread(self._drop_file, project, relpath)
                else:
                    # NB: a `deleted` flag for a file that EXISTS is a spurious
                    # delete — macOS FSEvents coalesces a rename-style save into
                    # flag bundles that watchdog re-expands in arbitrary order,
                    # and the batch's last-event-wins can land on the delete.
                    # Trusting it evicted whole files' symbols; the file's actual
                    # state at dispatch time (post-debounce) is the truth.
                    # DEFER the LLM describe: persist structure now, queue the
                    # description pass with per-file backoff (the live edit path is
                    # exactly where rapid saves would otherwise slam the LLM).
                    await asyncio.to_thread(
                        self._index_code_file_tracked,
                        Path(root),
                        relpath,
                        project,
                        True,
                        None,
                        self._background_describe("defer"),
                    )
            except Exception as e:  # noqa: BLE001 — per-file batch boundary, see below
                # OUTER RUNNER (per-file indexing batch): one malformed/unreadable
                # file must not abort the whole change batch, so each file is
                # isolated with a broad catch on purpose — but we report which file
                # failed rather than swallowing it.
                print(f"[crib] index batch: skipped {relpath!r}: {e}", file=sys.stderr)

    def _register_code_root(self, project: str, root: str | Path) -> None:
        """Watch a repo's source root as soon as it's indexed (so a mid-session
        onboard starts live-updating immediately)."""
        if self._code_watcher is not None:
            self._code_watcher.watch_root(project, root)

    async def _describe_backlog(self) -> None:
        """Re-drive symbols a stop/crash left undescribed. The deferred-describe path
        blanks a changed symbol's description on the structural write, so `content_hash
        present + empty description` is the durable "never got described" signal — one
        inline reindex per affected file catches them up.

        Bounded two ways, because each file is an LLM call: the generation ledger
        skips files whose describe already failed for the same content and
        provider until their backoff expires (crib.genledger), and at most
        `[generate] backlog_budget` files are attempted per start (the rest wait
        for the next start). One summary line says what happened."""
        from .codeindex import SymbolIndex
        from .genledger import provider_id

        if not self._may_generate(background=True):
            return  # [generate] mode: descriptions wait for an explicit index
        budget = max(0, int(self.config.generate.backlog_budget))
        provider = provider_id(self.config.generate, "elaborate")
        pending = attempted = backing_off = 0
        for name in self.projects():
            if not self._may_write(name):
                continue  # read-only here: its records aren't ours to describe
            try:
                si = SymbolIndex(self.paths.project_dir(name))
                root = si.source_root()
                if root is None:
                    continue
                hashes: dict[str, str] = {}
                for e in self.code.records(name):
                    if (
                        e.get("content_hash")
                        and not e.get("description")
                        and e.get("file")
                    ):
                        # The file's hash is the input; without one, the
                        # symbol's own hash, so an edit still counts as new input.
                        hashes[f"{name}:{e['file']}"] = str(
                            e.get("file_hash") or e.get("content_hash") or ""
                        )
                self.ledger.forget_except("describe", f"{name}:", list(hashes))
                if not hashes:
                    continue
                pending += len(hashes)
                ready, waiting = self.ledger.due("describe", hashes, provider)
                backing_off += len(waiting)
                for target in sorted(ready):
                    if attempted >= budget:
                        break
                    attempted += 1
                    rel = target.split(":", 1)[1]
                    DIAG.progress(f"{name}: {rel} ({attempted} of at most {budget} "
                                  f"files; {pending} waiting)")
                    try:  # inline: describe now, no queue — per-file boundary
                        with DIAG.labelled(f"{name}: {rel}"):
                            await asyncio.to_thread(
                                self._index_code_file_tracked, root, rel, name, True
                            )
                    except Exception as e:  # noqa: BLE001 — see comment below
                        print(
                            f"[crib] enrichment catch-up: skipped {rel!r}: {e}",
                            file=sys.stderr,
                        )
            except Exception as e:  # noqa: BLE001 — per-project catch-up boundary
                # OUTER RUNNER (startup catch-up over every project): a missing or
                # odd SymbolIndex for one project must not stop the others, so the
                # per-project body is isolated with a deliberate broad catch — and
                # reported, not swallowed.
                print(
                    f"[crib] enrichment catch-up skipped {name!r}: {e}",
                    file=sys.stderr,
                )
        if pending:
            print(
                f"[crib] describe backlog: {pending} file(s) with undescribed symbols; "
                f"attempted {attempted} (budget {budget}), {backing_off} backing off "
                f"after earlier failures, {pending - attempted - backing_off} left "
                "for a later start",
                file=sys.stderr,
            )

    async def _keyword_backlog(self) -> None:
        """Notes counterpart of `_describe_backlog`: catch the keyword_index AND
        summary_index facets up after a stop dropped pending write-path refreshes
        (their settle timers are cancelled on shutdown, and unfired ones simply die).
        Both verbs are content-hash-gated per section, so this is a no-op when nothing
        was lost — but the first run over a corpus that predates the configured labels
        generates for every never-enriched section (the same work the explicit
        `crib elaborate`/`crib summarize` would do). The project-wide pass also runs
        the orphan prune (`SectionIndex.prune`) for each label."""
        if not (
            self.config.retrieve.keyword_labels or self.config.retrieve.summary_labels
        ) or not self._may_generate(background=True):
            return
        for name in self.projects():
            if not self._may_write(name):
                continue  # read-only here: its enrichment tiers aren't ours to write
            if self._skip_if_unavailable(self.project_paths(name), "not enriching"):
                continue
            DIAG.progress(name)
            try:
                # one combined pass, all facets; background: the ledger may skip
                await self.enrich(project=name, background=True)
            except Exception as e:  # noqa: BLE001 — best-effort catch-up
                print(
                    f"[crib] enrichment catch-up failed ({name}): {e}", file=sys.stderr
                )

    async def start_memory_mirror(self, loop: asyncio.AbstractEventLoop) -> None:
        """Catch up + live-mirror bound Claude harness memory dirs (DESIGN §13).
        No-op without bindings (`crib import-memory` opts repos in)."""
        if self._mirror is not None or not self.config.memory.watch:
            return
        if self.paths.root is not None:
            return  # confined mode: harness memory lives outside the root
        from .memmirror import MemoryMirror

        async def sync(root: Path, project: str) -> Any:
            return await self.import_claude_memory(project=project, root=root)

        self._mirror = MemoryMirror(self.memory_bindings, sync, loop)
        await self._mirror.catch_up()
        self._mirror.start()

    def stop_watchers(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None
        if self._code_watcher is not None:
            self._code_watcher.stop()
            self._code_watcher = None
        if self._describe_q is not None:
            self._describe_q.stop()
            self._describe_q = None
        if self._mirror is not None:
            self._mirror.stop()
            self._mirror = None
        for timer in self._kw_timers.values():
            timer.cancel()
        self._kw_timers.clear()
        for task in self._bg_tasks:  # best-effort: unfinished work dies with us
            task.cancel()
        self._bg_tasks.clear()

    def close(self) -> None:
        """Stop watchers, shut warm LSP sessions down, and release the store
        (the DuckDB file, or the shared server's refcount)."""
        self.stop_watchers()
        from .codeindex import _POOL

        _POOL.close_all()
        if self._on_close is not None:
            self._on_close()
            self._on_close = None

    # --- helpers -----------------------------------------------------------
    def resolve_project(self, project: str | None, cwd: Path | None = None) -> str:
        return resolve_project(self.config, project, cwd)

    def notes_dir(self, project: str) -> Path:
        return self.notestore.dir(project)

    def _source_roots(self, project: str) -> "SourceRoots":
        """Per-project registry of docs indexed in-situ (prefix -> repo root)."""
        return self.notestore.source_roots(project)

    def _facet_store(self, facet: str) -> NoteStore:
        """The note store of a facet in the registry (crib.facets), by noun."""
        self._require_conformed(facet)
        return self.pillars[facets.by_noun(facet).store]

    def _require_conformed(self, facet: str) -> None:
        """Refuse a facet the store hasn't been conformed to, saying what changed
        and what to run."""
        if (why := self.pending_facets.get(facet)) is not None:
            raise CribUserError(
                f"facet {facet!r} isn't ready in this store ({why}). Run "
                "`crib facets sync` to see the plan, `crib facets sync --apply` to "
                "carry it out, then restart the daemon."
            )

    def _anchored_facet(self, facet: str) -> Learnings:
        self._require_conformed(facet)
        return self.anchored[facet]

    def _field_items(
        self,
        proj: str,
        spec: facets.FacetSpec,
        fields: dict[str, Any] | None,
        where: list[dict[str, Any]] | None,
        tags: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """A facet's items in `proj` whose own fields match the filters (crib.fields),
        by relpath: relpath, title, tags (its own, plus its `type`), and the
        declared fields (plus the symbol, for an anchored facet). `tags`: only
        items carrying any of them."""
        conds = conditions(spec, fields, where)
        # tags live on the chunks (`labels`: the note's tags plus its type)
        labels: dict[str, list[str]] = {}
        for m in self.store.get_meta({"project": proj, "kind": spec.noun}).values():
            rel = str(m.get("relpath") or "")
            for t in m.get("labels") or []:
                if t not in labels.setdefault(rel, []):
                    labels[rel].append(t)
        want = set(tags or [])
        out = []
        for it in self.store.items({"project": proj, "kind": spec.noun}).values():
            if not matches(conds, it.facet):
                continue
            have = labels.get(it.relpath, [])
            if want and not want & set(have):
                continue
            row: dict[str, Any] = {"relpath": it.relpath, "title": it.title, "tags": have}
            if spec.has("anchored"):
                row["symbol"] = it.facet.get("symbol_ref")
            if spec.has("status") and it.facet.get("status"):
                row["status"] = it.facet.get("status")
            row.update({k: it.facet.get(k) for k in spec.params})
            out.append(row)
        return sorted(out, key=lambda r: r["relpath"])

    def list_items(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str,
        fields: dict[str, Any] | None = None,
        where: list[dict[str, Any]] | None = None,
        k: int = 50,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """A declared facet's items filtered by its own fields, no query: `fields`
        are equality filters, `where` the operator conditions (crib.fields),
        `tags` any of the items' tags (a file's `type` counts as one)."""
        proj = self.resolve_project(project, cwd)
        self._require_conformed(facet)
        rows = self._field_items(proj, facets.by_noun(facet), fields, where, tags)
        return {"project": proj, "total": len(rows), "items": rows[:k]}

    def project_items(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        kinds: list[str] | None = None,
        k: int = 200,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Every item in a project, across facets, with no query: each row's
        `kind` (the facet's noun), relpath, title, tags, and a decision's or
        plan's `status`; in facet order, then relpath. `kinds` narrows it to
        those facets, `tags` to items with any of them. A facet the store isn't
        conformed to yet is skipped and named in `pending`."""
        proj = self.resolve_project(project, cwd)
        known = [s.noun for s in facets.FACETS]
        if kinds and (bad := sorted(set(kinds) - set(known))):
            raise CribUserError(f"unknown kinds {bad}: use any of {known}")
        rows: list[dict[str, Any]] = []
        pending: list[str] = []
        for spec in facets.FACETS:
            if kinds and spec.noun not in kinds:
                continue
            if spec.noun in self.pending_facets:
                pending.append(spec.noun)
                continue
            for row in self._field_items(proj, spec, None, None, tags):
                rows.append({"kind": spec.noun, "store": spec.store, **row})
        out: dict[str, Any] = {"project": proj, "total": len(rows), "items": rows[:k]}
        if pending:
            out["pending"] = pending
        return out

    def abspath(self, project: str, relpath: str, facet: str = facets.HOME) -> Path:
        return self._facet_store(facet).abspath(project, relpath)

    async def _write_note(
        self, project: str, relpath: str, note: Note, facet: str = facets.HOME
    ) -> IndexResult:
        res = await self._facet_store(facet).write(project, relpath, note)
        if facet == facets.HOME:
            self._schedule_keyword_refresh(project, relpath)  # keep the sparse facet fresh
        elif facets.by_noun(facet).has("enriched"):
            self._schedule_keyword_refresh(project, relpath, kind=facet)
        return res

    _KW_SETTLE_S = 1.0  # per-note debounce before the refresh fires

    def _schedule_keyword_refresh(
        self, project: str, relpath: str, kind: str | None = None
    ) -> None:
        """AUTO enrichment: after a note write, (re)generate the terms for the active
        `keyword_labels` (BM25 facet) AND `summary_labels` (dense alias facet) — OFF
        the save path, content-hash-gated so unchanged sections skip. Without this the
        body facet silently carries retrieval on freshly-written notes: the keyword arm
        can't see un-elaborated sections, and the alias max-merge can't see
        un-summarized ones. Mirrors how the code path folds keyword gen into its
        mandatory describe pass. DEBOUNCED per note (a write burst — store then append
        then edit — collapses to ONE refresh after `_KW_SETTLE_S`), and the fired task
        is held in `_bg_tasks` (an unreferenced task can be GC'd mid-flight).
        Daemon-only — a one-shot CLI has no persistent loop to drain the task; there
        `crib elaborate`/`crib summarize` stay the explicit verbs."""
        if (
            not (
                self.config.retrieve.keyword_labels
                or self.config.retrieve.summary_labels
            )
            or self._describe_q is None
            or not self._may_generate(background=True)
        ):
            return  # describe queue present ⇒ daemon
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _refresh() -> None:
            try:
                # ONE combined pass covers every configured facet (keyword + summary
                # labels) in one generation per section. `_generate_enrichment`
                # already drops the lexical/summary caches iff it generated anything,
                # so the next query rebuilds — no extra invalidation needed here.
                await self.enrich(relpath=relpath, project=project, kind=kind)
            except Exception as e:  # noqa: BLE001 — best-effort background refresh
                print(f"[crib] auto enrichment refresh failed: {e}", file=sys.stderr)

        key = (project, relpath) if kind is None else (project, f"{kind}:{relpath}")

        def _fire() -> None:
            self._kw_timers.pop(key, None)
            t = loop.create_task(_refresh())
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)

        old = self._kw_timers.pop(key, None)
        if old is not None:
            old.cancel()  # re-arm: newest write restarts the settle
        self._kw_timers[key] = loop.call_later(self._KW_SETTLE_S, _fire)

    # --- tool verbs --------------------------------------------------------

    def project_is_new(self, proj: str) -> bool:
        """True if `proj` has no notes dir yet (a write would create it)."""
        return not self.project_paths(proj).notes_dir.exists()

    def _import_relpath(self, proj: str, facet: str, src: Path) -> str:
        """Where an imported doc lands: `imported/<name>`, or under a mapped
        location, a name its glob takes (the glob's suffix; no `imported/` dir
        when the glob doesn't reach into subdirectories)."""
        store = self._facet_store(facet)
        loc = store.location(proj)
        rel = f"imported/{src.name}"
        if loc is None or loc.prefix is not None or loc.owns(rel):
            return rel
        stem = src.name[: -len(".md")] if src.name.endswith(".md") else src.stem
        nested = f"imported/{stem}{loc.suffix}"
        return nested if loc.owns(nested) else f"imported-{stem}{loc.suffix}"

    def _unique_relpath(self, proj: str, slug: str, facet: str = facets.HOME) -> str:
        """`<slug>.md`, with a numeric suffix only on collision — predictable and
        hand-referenceable. Stable identity is the frontmatter `id`, not the path."""
        store = self._facet_store(facet)
        base, ext = store.dir(proj), store.suffix(proj)
        if not (base / f"{slug}{ext}").exists():
            return f"{slug}{ext}"
        i = 2
        while (base / f"{slug}-{i}{ext}").exists():
            i += 1
        return f"{slug}-{i}{ext}"

    # Write-time warnings (`similar`, Stage E4), measured on the live corpus
    # (1,141 items, 2026-11-13): an item's nearest same-project neighbour sits at
    # body cosine 0.54 (median) to 0.84 (p99), and every pair from 0.94 up was a
    # real duplicate; nearest TITLE cosine 0.32 (median) to 0.53 (p95), and the
    # few pairs with titles >= 0.85 but bodies < 0.80 were true confusables.
    SIMILAR_RELATED = 0.75      # body: listed (no warning)
    SIMILAR_SETTLED = 0.80      # body (or a title past SIMILAR_CONFUSABLE), against
                                # a done/declined/parked/superseded item
    SIMILAR_DUPLICATE = 0.90    # body: the same thing again
    SIMILAR_CONFUSABLE = 0.85   # title, with the body below SIMILAR_SETTLED

    def _similar(self, proj: str, relpath: str, store: str = "notes") -> list[dict[str, Any]]:
        """What a just-written note / decision / plan item is close to, across
        those three kinds, each with a verdict and the verb that answers it:
        `duplicate` (the same thing again: append to or edit that one),
        `confusable` (titles alike, bodies not: say how this one differs),
        `settled` (it is already done / declined / parked / superseded), or
        `related`. From the items' STORED title and body vectors, so the whole
        item is compared, not its first line.

        Blocking (store reads) — callers on the event loop must `to_thread` it.
        A nudge, never a failure: any error answers []."""
        try:
            return self._similar_rows(proj, relpath, kind_of(store, relpath))
        except Exception:  # noqa: BLE001 — a nudge must never fail the write
            return []

    def _similar_rows(self, proj: str, relpath: str, kind: str) -> list[dict[str, Any]]:
        import numpy as np

        mine = self.store.items({"project": proj, "kind": kind, "relpath": relpath})
        if not mine:
            return []
        me = next(iter(mine.values()))
        if not me.body_vec or not any(me.body_vec):
            return []

        def unit(v: Any) -> Any:
            a = np.asarray(v, dtype=np.float32)
            n = float(np.linalg.norm(a))
            return a / n if n else a

        body, title = unit(me.body_vec), unit(me.title_vec or me.body_vec)
        # missing links (Stage E5): a decision or plan close to a live decision it
        # doesn't depend on probably builds on it
        my_deps = {e.dst for e in me.edges
                   if e.kind == "dep" or e.kind in ("follows", "rests_on", "informed_by")}
        noun = kind if kind in self.designs._stores else None
        rows: list[dict[str, Any]] = []
        for k in facets.item_kinds():
            spec = facets.by_noun(k)
            for it in self.store.items({"project": proj, "kind": k}).values():
                if it.id == me.id or not it.body_vec or not any(it.body_vec):
                    continue
                b = float(unit(it.body_vec) @ body)
                t = float(unit(it.title_vec) @ title) if it.title_vec else 0.0
                status = it.facet.get("status")
                # settled first: a twin of something done or declined is answered
                # by that state, not by "merge them"
                if facets.settled(k, status) and (
                    b >= self.SIMILAR_SETTLED or t >= self.SIMILAR_CONFUSABLE
                ):  # the same thing, or the same title, as finished work
                    verdict = "settled"
                elif b >= self.SIMILAR_DUPLICATE:
                    verdict = "duplicate"
                elif t >= self.SIMILAR_CONFUSABLE and b < self.SIMILAR_SETTLED:
                    verdict = "confusable"
                elif b >= self.SIMILAR_RELATED:
                    verdict = "related"
                else:
                    continue
                row = {"relpath": it.relpath, "kind": k, "title": it.title,
                       **({"status": status} if status else {}),
                       "score": round(b, 4), "title_score": round(t, 4),
                       "verdict": verdict,
                       "next": self._similar_next(verdict, k, it.relpath, status)}
                # a graph item close to a LIVE item it would rest on (the link
                # its facet takes toward that one by default), not yet linked
                if (noun and verdict in ("related", "duplicate")
                        and facets.link_default(noun, k) == "rests_on"
                        and spec.role(status) in ("open", "gated")
                        and it.id not in my_deps):
                    row["link"] = (f"probably builds on it: {noun}_dep_add "
                                   f"{relpath} {it.relpath} (as rests_on)")
                rows.append(row)
        rank = {"duplicate": 0, "settled": 1, "confusable": 2, "related": 3}
        rows.sort(key=lambda r: (rank[r["verdict"]], -r["score"]))
        return rows[:5]

    @staticmethod
    def _similar_next(verdict: str, kind: str, relpath: str, status: str | None) -> str:
        from . import verbs

        view = verbs.view(facets.by_noun(kind))
        tool = view.tool
        if verdict == "duplicate":
            change = " / ".join(tool(v) for v in ("append", "edit") if view.verb(v))
            return (f"the same thing already exists: {change} "
                    f"{relpath} instead, and delete this one")
        if verdict == "settled":
            return (f"already {status}: read it ({tool('read')} {relpath}) before "
                    f"keeping this one")
        if verdict == "confusable":
            return ("titles alike, contents not: retitle this one (or that one) so "
                    "the difference shows")
        return f"related: {tool('read')} {relpath}"

    async def store_note(
        self,
        content: str,
        title: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        proj = self.resolve_project(project, cwd)
        created = self.project_is_new(proj)
        # Parenthesized deliberately: `a or b if c else d` binds as `(a or b) if c
        # else d`, which threw away an EXPLICIT title whenever the content was
        # blank/whitespace and filed the note as "note".
        title = title or (
            content.strip().splitlines()[0][:60] if content.strip() else "note"
        )
        relpath = self._unique_relpath(proj, _slug(title), facet)
        fm: dict[str, Any] = {"title": title, "source": "manual"}
        if tags:
            fm["tags"] = tags
        require(facets.by_noun(facet), fields)  # a new item: its required fields
        fm.update(setting(facets.by_noun(facet), fields))  # a declared facet's own
        note = Note(path=self.abspath(proj, relpath, facet), frontmatter=fm, body=content)
        res = await self._write_note(proj, relpath, note, facet)
        similar = await asyncio.to_thread(
            self._similar, proj, relpath, facets.by_noun(facet).store
        )
        return {
            "project": proj,
            "relpath": relpath,
            "indexed": res.upserted,
            # only when this write also created the PROJECT (never about the
            # note: every add writes a new file)
            **({"project_created": True} if created else {}),
            "similar": similar,
        }

    async def move_note(
        self,
        relpath: str,
        to_project: str | None = None,
        to_relpath: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """Relocate a note across projects and/or rename it, preserving its `id`
        (and thus version-ring history). One-way: write destination, drop source."""
        src_proj = self.resolve_project(project, cwd)
        return await self._facet_store(facet).move(
            src_proj, relpath, to_project or src_proj, to_relpath or relpath
        )

    async def append_note(
        self,
        relpath: str,
        content: str,
        heading: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        proj = self.resolve_project(project, cwd)
        path = self.abspath(proj, relpath, facet)
        note = (
            notes.load(path)
            if path.exists()
            else Note(path=path, frontmatter={"source": "appended"}, body="")
        )
        block = f"\n\n## {heading}\n{content}" if heading else f"\n\n{content}"
        note.body = note.body.rstrip() + block
        res = await self._write_note(proj, relpath, note, facet)
        return {"project": proj, "relpath": relpath, "indexed": res.upserted}

    async def edit_note(
        self,
        relpath: str,
        new_content: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Replace raw file content (frontmatter preserved if present in input).
        `fields` sets a declared facet's own fields (only the ones given)."""
        proj = self.resolve_project(project, cwd)
        fm, body = notes.parse(new_content)
        path = self.abspath(proj, relpath, facet)
        if not fm and path.exists():
            try:
                fm = notes.load(path).frontmatter  # keep existing frontmatter
            except NoteParseError:
                fm = {}  # unparseable header: this edit REPAIRS it (the old
                # bytes go to the version ring on the way through)
        fm.update(setting(facets.by_noun(facet), fields))
        note = Note(path=path, frontmatter=fm, body=body)
        res = await self._write_note(proj, relpath, note, facet)
        return {"project": proj, "relpath": relpath, "indexed": res.upserted}

    async def forget(
        self,
        relpath: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """Delete a note: remove it from disk and drop its chunks from the index.

        The current content is stashed to the version ring first (keyed by note
        id), so a forgotten note's bytes survive and can be recovered. Deletion
        of the index entry happens through the same `index_file` — once the file
        is gone, it sees a missing path and drops all chunks for that relpath."""
        proj = self.resolve_project(project, cwd)
        return await self._facet_store(facet).delete(proj, relpath)

    def read_note(
        self,
        relpath: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> str:
        proj = self.resolve_project(project, cwd)
        return self._facet_store(facet).read(proj, relpath)

    def locate(
        self,
        relpath: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> str:
        proj = self.resolve_project(project, cwd)
        store = self._facet_store(facet)
        return str(store.abspath(proj, store.resolve(proj, relpath)))

    async def reindex(
        self,
        relpath: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        full: bool = True,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """Reindex a note, or fully reconcile a project when relpath is None.

        For a facet other than notes, the reconcile covers that facet's store
        only; the notes reconcile is the whole project's (every pillar, plus the
        legacy-layout migration and the embedder check).

        Full reconcile walks the UNION of on-disk notes and indexed paths, so it
        catches files added/edited while crib was down AND drops orphaned chunks
        for notes deleted off disk. All idempotent via the hash gate (§4).

        A full reindex is also where an embedder change is detected, and that WIPES
        the shared store — every project's chunks, not just this one's. When it
        happens, schedule the full recovery re-embed (below) so the wipe is a
        visible, self-healing event instead of every other project silently
        returning nothing."""
        proj = self.resolve_project(project, cwd)
        if relpath:
            return await self._facet_store(facet).reindex(proj, relpath)
        if facet != facets.HOME:
            return await self._facet_store(facet).reindex(proj, full=full)
        # Self-heal the legacy facet layout FIRST, so this very sweep drops the
        # old-path chunks and embeds the moved files — also what absorbs
        # old-layout files a not-yet-upgraded machine pushed into the sync repo.
        mig = self._migrate_legacy_layout(proj)
        recreated = self._maybe_recreate_for_dim()
        # A wipe just now (recreate) cleared the stamps with the chunks, so a
        # stamp-gated sweep below still re-embeds everything.
        res = await self.notestore.reindex(proj, full=full)
        # Fan out over the sibling pillars — same union sweep, each scoped to its
        # own tree and its own chunks. Empty pillars are cheap no-ops.
        for pillar in (s for s in self.pillars.values() if s is not self.notestore):
            r = await pillar.reindex(proj, full=full)
            for k in ("files", "changed", "removed"):
                res[k] += r[k]
            res["skipped"] += r["skipped"]
            if r.get("duplicate_ids"):
                res["duplicate_ids"] = res.get("duplicate_ids", []) + r["duplicate_ids"]
        if mig["moved"] or mig["skipped"] or mig["refs_rewritten"]:
            res["migrated"] = mig
        if recreated:
            res["recreated"] = True
            self._recover_from_wipe("embedder profile change")
        return res

    def _maybe_recreate_for_dim(self) -> bool:
        """A full reindex is the one safe place to switch embedder: if the stored
        vectors' dim differs from the current embedder (a profile flip to a bigger
        model), recreate the store so all chunks re-embed at the new dim.
        The store is shared across projects AND pillars, so this wipes EVERY
        project's chunks (and in-situ `sources/…` docs, which the notes sweep
        doesn't walk) — hoisted out of the per-pillar store so the check runs once
        per full reindex, not once per pillar."""
        cur = self.store.current_dim()
        model = getattr(self.embedder, "model_id", None)
        stored = self.store.meta_get("embed_model") if model else None
        if cur is None or (cur == self.embedder.dim and stored in (None, model)):
            # Nothing stored yet, or the same embedder: record who wrote the
            # vectors, so a later same-dimension model change is caught too.
            if model and stored != model:
                self.store.meta_set("embed_model", model)
            return False
        change = (
            f"dim {cur}→{self.embedder.dim}"
            if cur != self.embedder.dim
            else f"model {stored}→{model}"
        )
        print(
            f"crib: embedder {change}; recreating the vector store (full re-embed)",
            file=sys.stderr,
        )
        self.store.recreate()
        if model:
            self.store.meta_set("embed_model", model)
        # The derived retrieval caches (BM25 corpus + summary alias vectors) are
        # built from the store and keyed per project — a wipe invalidates ALL of
        # them at once, not just one project's. Without this a warm daemon kept
        # serving BM25 hits for chunks that no longer exist (and whose ids the
        # dense side can't score).
        self.index.invalidate_all_caches()
        return True

    def _recover_from_wipe(self, reason: str) -> None:
        """The vector store was recreated: mark EVERY project as awaiting a re-embed
        (their hits carry `index_rebuilding` until swept) and drive one full sweep —
        notes plus in-situ `sources/…` docs, which the per-project notes reconcile
        doesn't walk. Only the daemon can carry that in the background; in-process
        (`--no-daemon`, a one-shot CLI) there's no loop that outlives the call, so
        say what's needed instead of stranding a task that would never run."""
        self._resweep_pending |= set(self.projects()) | self._indexed_projects()
        if self._daemon_loop is None:
            print(
                f"[crib] vector store recreated ({reason}); other projects are "
                f"un-embedded until you run `crib project reconcile`",
                file=sys.stderr,
            )
            return
        if self._reconcile_remaining is not None:
            print(
                f"[crib] vector store recreated ({reason}); the in-flight "
                f"reconcile will re-embed what's left",
                file=sys.stderr,
            )
            return
        self.reconcile_in_background(self._daemon_loop, reason=reason)

    # --- chunk-schema migration ------------------------------------------
    # `chunk_id` is derived from the chunking scheme (chunk.py). When that scheme
    # changes, live chunks keep stale ids and the content-hash gate never revisits
    # them. The recorded version says whether a full sweep is owed; the sweep IS
    # the migration (index_file re-embeds under the new ids and deletes the ones
    # no longer produced), so there is no bespoke migration code.
    @property
    def _schema_marker(self) -> Path:
        return self.paths.index_dir / "chunk_schema"

    def stored_chunk_schema(self) -> int:
        try:
            return int(self._schema_marker.read_text().strip())
        except (OSError, ValueError):
            return 0  # never recorded → pre-v2 store, sweep owed

    def _record_chunk_schema(self) -> None:
        try:
            self._schema_marker.write_text(f"{CHUNK_SCHEMA_VERSION}\n")
        except OSError as e:  # marker only — a lost write costs one extra sweep
            print(f"[crib] could not record chunk schema version: {e}", file=sys.stderr)

    async def reconcile_all(self) -> dict[str, Any]:
        """Startup/post-pull sweep across every project — catch up on offline
        note changes, then eagerly rebuild merge-dirtied code files (a pull
        that merged divergent symbol records lands here via the CLI's
        post-pull reconcile)."""
        # a transient project is indexed only when asked (it is discarded whole)
        projects = sorted(
            p for p in set(self.projects()) | self._indexed_projects()
            # ...except in confined mode, where the root's transient projects
            # ARE the content and a reopened root rebuilds its store from them
            if self.paths.root is not None or not self._is_transient(p)
        )
        total: dict[str, Any] = {
            "projects": len(projects),
            "changed": 0,
            "removed": 0,
            "skipped": [],
        }
        self._reconcile_remaining = len(projects)
        rechunk = self.stored_chunk_schema() != CHUNK_SCHEMA_VERSION
        try:
            for proj in projects:
                # A project adopted into a repo that isn't cloned here has no
                # notes to sweep — skip it (one warning) instead of failing the
                # whole startup sweep on the first missing store.
                if self._skip_if_unavailable(
                    self.project_paths(proj), "not reconciling"
                ):
                    total.setdefault("unavailable", []).append(proj)
                    self._reconcile_remaining -= 1
                    continue
                # Stamp-gated: only notes changed since they were last indexed are
                # read, unless the chunking scheme changed (then every note is).
                r = await self.reindex(project=proj, full=rechunk)
                total["changed"] += r["changed"]
                total["removed"] += r["removed"]
                # notes crib couldn't read — carried up so a sweep that skipped
                # something says so instead of quietly under-indexing
                total["skipped"] += [
                    {"project": proj, **s} for s in r.get("skipped", [])
                ]
                if self._registered_root(proj) is not None:
                    # In-situ `sources/…` docs live outside the notes tree, so the
                    # walk above never revisits them — and the wipe-recovery
                    # obligation (`_resweep_pending`) is in-memory only, so a
                    # restart between a store wipe and its resweep would otherwise
                    # lose the docs for good. Always sweep them here: hash-gated,
                    # a no-op whenever they're already current.
                    total["insitu_reindexed"] = total.get(
                        "insitu_reindexed", 0
                    ) + await self._resweep_insitu(proj)
                self._resweep_pending.discard(proj)
                self._reconcile_remaining -= 1
                await asyncio.sleep(0)  # yield: a backlog must not starve clients
            dirty = await self._reindex_dirty_code()
            if dirty:
                total["code_files_rebuilt"] = dirty
            # Every project has now been re-chunked under the current scheme and
            # stale-id chunks dropped, so the marker is honest. Only here — a
            # single-project reindex proves nothing about the others.
            self._record_chunk_schema()
        finally:
            self._reconcile_remaining = None
            self._reconcile_reason = None
        return total

    async def _resweep_insitu(self, project: str) -> int:
        """Re-embed a project's in-situ `sources/…` docs after a store wipe. Doc
        chunks live under the notes namespace but their FILES live in the repo, so
        the notes reconcile never walks them — only this sweep does. Best-effort:
        a project with no registered repo (or a root that's since moved) simply has
        no in-situ docs to recover."""
        if not self._may_write(project):
            return 0  # read-only here: nothing of it is ours to re-sweep
        try:
            res = await self.index_docs_insitu(project=project)
        except Exception as e:  # noqa: BLE001 — no repo / moved root / unreadable doc
            print(
                f"[crib] in-situ doc re-embed skipped for {project}: {e}",
                file=sys.stderr,
            )
            return 0
        return int(res.get("changed", 0))

    def reconcile_in_background(
        self, loop: asyncio.AbstractEventLoop, reason: str | None = None
    ) -> None:
        """Run the startup reconcile as a background task instead of before the
        transport opens. A cold daemon with an offline backlog would otherwise
        hold the port closed past the client's ready timeout; serving *during*
        the sweep is safe by design — the hash gate makes any overlap a no-op
        (DESIGN §9). Progress shows up in `status` as `reconciling` /
        `reconcile_remaining`, and `reconcile_reason` when the sweep was triggered
        by something other than startup (an embedder change wiping the store)."""
        self._daemon_loop = loop
        self._reconcile_reason = reason
        stored = self.stored_chunk_schema()
        if stored != CHUNK_SCHEMA_VERSION:
            print(
                f"[crib] chunk schema {stored}→{CHUNK_SCHEMA_VERSION}; the startup "
                f"reconcile re-chunks every project (repeated headings get "
                f"distinct ids)",
                file=sys.stderr,
            )
        self._spawn_bg(loop, self._reconcile_background(reason),
                       f"reconcile ({reason})" if reason else "reconcile")

    async def _reconcile_background(self, reason: str | None = None) -> None:
        from .diag import DIAG

        DIAG.milestone("reconcile started", reason=reason or "startup")
        try:
            rec = await self.reconcile_all()
        except Exception as e:  # noqa: BLE001 — a failed sweep must not kill the daemon
            print(
                f"[crib] {reason or 'startup'} reconcile failed: {e}", file=sys.stderr
            )
            return
        DIAG.milestone("reconcile finished", projects=rec["projects"],
                       changed=rec["changed"], removed=rec["removed"])
        if rec["changed"] or rec["removed"]:
            print(
                f"[crib] startup reconcile: {rec['changed']} updated, "
                f"{rec['removed']} chunk(s) removed across "
                f"{rec['projects']} project(s)",
                file=sys.stderr,
            )
        for s in rec.get("skipped", []):
            print(
                f"[crib] skipped {s['project']}/{s['relpath']}: {s['error']}",
                file=sys.stderr,
            )
        checkpoint = getattr(self.store, "checkpoint", None)
        if callable(checkpoint) and (rec["changed"] or rec["removed"]):
            # Fold the sweep's writes from the WAL into the file, so a long-lived
            # daemon's store doesn't sit on an ever-growing log.
            try:
                await asyncio.to_thread(checkpoint)
            except Exception as e:  # noqa: BLE001 — housekeeping only
                print(f"[crib] store checkpoint failed: {e}", file=sys.stderr)

    async def _reindex_dirty_code(self) -> dict[str, int]:
        """Rebuild every code file carrying a merge-dirtied symbol (blank
        `content_hash`, written by the sync merge driver on divergent code
        states) — CONCURRENTLY, bounded by [generate].concurrency, so the
        post-pull reconcile pays this cost in parallel instead of the first
        code query absorbing it serially in `_revalidate` (which remains the
        lazy backstop for pulls done outside crib). Best-effort per file.
        → {project: files rebuilt} for the projects that had any."""
        from .codeindex import SymbolIndex

        sem = asyncio.Semaphore(max(1, self.config.generate.concurrency))
        out: dict[str, int] = {}
        for proj in self.projects():
            store = SymbolIndex(self.paths.project_dir(proj))
            if not store.is_populated():
                continue
            root = store.source_root()
            if root is None or not root.exists():
                continue  # index synced from another machine — lazy path
            src_root: Path = root  # narrowed rebind (mypy: closure default)
            files = sorted(
                {
                    e["file"]
                    for e in self.code.records(proj)
                    if e.get("file") and not e.get("content_hash")
                }
            )
            if not files:
                continue

            async def _one(rel: str, proj: str = proj, root: Path = src_root) -> bool:
                async with sem:
                    try:
                        await asyncio.to_thread(
                            self._index_code_file_tracked, root, rel, proj, True,
                            None, self._background_describe("inline"),
                        )
                        return True
                    except Exception:  # noqa: BLE001 — the lazy gate backstops
                        return False

            done = await asyncio.gather(*(_one(f) for f in files))
            out[proj] = sum(done)
        return out

    def _indexed_projects(self) -> set[str]:
        return self.store.projects()

    @property
    def reranker(self) -> Any:
        """Lazy reranker, built once and kept warm (daemon-resident). None when
        no backend is installed or the model wouldn't load: remembered until
        crib restarts, and said ONCE with what fixes it, not on every lookup."""
        if self._reranker is None:
            from .retrieve import build_reranker

            try:
                self._reranker = build_reranker(self.config.retrieve.rerank_model)
            except ImportError as e:
                self._reranker = False  # remembered: no backend on this install
                print(
                    f"[crib] no reranker backend ({e}); lookups use the fused order. "
                    "Install fastembed (Python < 3.15) or cribsheet[st], or set "
                    "[retrieve] rerank = false to silence this.",
                    file=sys.stderr,
                )
            except Exception as e:  # noqa: BLE001 — a lookup never fails on the reranker
                # the model wouldn't load (offline first run, a hub outage, a bad
                # rerank_model): remembered too, so lookups keep the fused order
                self._reranker = False
                print(f"[crib] reranker {self.config.retrieve.rerank_model!r} failed "
                      f"to load ({type(e).__name__}: {e}); lookups use the fused "
                      "order until crib restarts.", file=sys.stderr)
        return self._reranker or None

    def _rerank(self, query: str, hits: list[Hit]) -> list[Hit]:
        """RANGE-MATCHED rerank: min-max the fusion score AND the cross-encoder score over
        the top `rerank_top_n`, sum, re-order. The fusion below is score-based (dense-dominant),
        so the reranker folds in as a bounded term that keeps the fusion's magnitude — the
        rerank method must MATCH the fusion method (measured: RRF-rerank suits rank fusion,
        range-matched suits score fusion). Degrades to input order if the reranker is down."""
        n = self.config.retrieve.rerank_top_n
        head = hits[:n]
        if not head:
            return hits
        reranker = self.reranker
        if reranker is None:  # no backend installed: said once, at build
            return hits
        try:
            scores = reranker.scores(query, [h.document for h in head])
        except Exception as e:  # noqa: BLE001 — reranker optional; degrade to fused order
            if not self._rerank_warned:  # once, not on every lookup
                self._rerank_warned = True
                print(f"[crib] reranker failed, using the fused order: {e}",
                      file=sys.stderr)
            return hits
        bn = _min_max([float(h.score) for h in head])  # fusion (dense + gated sparse)
        rn = _min_max(list(scores))
        order = sorted(range(len(head)), key=lambda i: bn[i] + rn[i], reverse=True)
        return [head[i] for i in order] + hits[n:]

    def _retrieve(
        self,
        proj: str,
        query: str,
        vec: list[float],
        topn: int,
        hybrid: bool,
        rerank: bool,
        keyword_labels: tuple[str, ...] = (),
        keyword_weight: float = 1.0,
        summary_labels: tuple[str, ...] = (),
        summary_weight: float = 1.0,
        hints: list[str] | None = None,
        hint_weight: float = 0.15,
        *,
        store: str = "notes",
        labels: list[str] | None = None,
        relpaths: frozenset[str] | None = None,
    ) -> list[Hit]:
        """Candidate Hits in DENSE-DOMINANT SCORE order: raw cosine (dense, already
        calibrated) + min-max'd keyword_index BM25, over the union candidate pool. Only
        the uncalibrated sparse side is normalized; dense cosine stays RAW so a confident
        dense match is never diluted — the score-based fusion the range-matched `_rerank`
        is matched to. summary_index aliases are MULTI-VECTOR dense: each alias embedding
        points at its section, and the section's dense score is the MAX over its vectors
        (body ⊕ aliases × `summary_weight` trust scale) — an alias match IS a dense match,
        never a rank bonus. A candidate that came from the sparse side and isn't in the
        dense finalists has its cosine BACK-FILLED (re-embed just that handful) so every
        pooled candidate has a real dense base to blend on. (No coverage gate — prose
        sections already carry the vocabulary; the gate is a code-side answer to terse
        identifiers.)"""
        from .retrieve import tokenize

        kw_blend = 0.5  # fusion weight of the keyword_index term

        # Retrieval is scoped to ONE pillar store: every chunk carries the
        # `kind` of the item it belongs to.
        where: dict[str, Any] = {"project": proj, "kind": kinds_in(store)}
        if labels:
            # A tags= lookup filters IN the query, so the dense top-n is drawn
            # from matching chunks only, never thinned after the fact.
            where["labels"] = {"$any": list(labels)}
        if relpaths is not None:  # a declared facet's field filters, likewise
            where["relpath"] = {"$in": sorted(relpaths)}
        # `where` is a vector-store filter dict (an exact-match metadata predicate),
        # not a SQL string; there is no SQL here.
        # pi-lens-ignore: python-sql-injection
        dense = self.store.query(vec, k=topn, where=where)
        cos: dict[str, float] = {
            h.id: h.score for h in dense
        }  # raw cosine per candidate
        dense_by = {h.id: h for h in dense}
        docs: dict = {}
        kw: dict[str, float] = {}
        ids: list[str] = []
        bm25 = None
        if hybrid:
            ids, docs, bm25 = self.index.lexical.get(
                proj, keyword_labels, keyword_weight, store=store
            )
            if ids:
                qt = tokenize(query)
                sparse = bm25.scores(qt)
                if self.config.retrieve.keyword_coverage_gate:
                    from .retrieve import STOPWORDS

                    Q = {t for t in set(qt) if len(t) > 1 and t not in STOPWORDS}
                    sparse = [c * s for c, s in zip(bm25.coverage(Q), sparse)]
                top = sorted(range(len(ids)), key=lambda j: sparse[j], reverse=True)
                kw = {ids[j]: sparse[j] for j in top[:topn] if sparse[j] > 0}

        # Hints: each caller-supplied exact string is its own lexical route over
        # the SAME resident BM25 index — tokenize-only, zero embedding. Agreement
        # (how many routes hit a candidate) is a COUNT signal the score blend
        # cannot express; hint-only candidates ENTER the pool like sparse-only
        # ones (dense back-filled below), because an exact-term match is the
        # whole reason the caller supplied it.
        hint_hits: dict[str, list[str]] = {}
        if hints:
            if bm25 is None:  # hybrid off: the lexical index wasn't fetched
                ids, docs, bm25 = self.index.lexical.get(
                    proj, keyword_labels, keyword_weight, store=store
                )
            if ids and bm25 is not None:
                for hint in hints:
                    hs = bm25.scores(tokenize(hint))
                    htop = sorted(range(len(ids)), key=lambda j: hs[j], reverse=True)
                    for j in htop[:topn]:
                        if hs[j] > 0:
                            hint_hits.setdefault(ids[j], []).append(hint)

        summ_hit = False
        alias_labels: dict[str, str] = {}  # rep cid -> label whose alias won
        if summary_labels:
            for cid, (ac, alias_label) in self.index.summaries.best_cosines(
                proj, summary_labels, vec, store=store
            ).items():
                ac *= summary_weight  # alias-trust scale (1.0 = full dense)
                if ac > cos.get(cid, -1.0):
                    cos[cid] = ac  # max over the section's vectors
                    alias_labels[cid] = alias_label
                    summ_hit = True

        def _signals_for(cid: str) -> dict[str, Any]:
            """Per-hit route map: which signal(s) drove this candidate. Pure
            provenance — riding on the Hit, never consulted by ranking."""
            sig: dict[str, Any] = {"dense": round(cos[cid], 4)}
            if cid in kn:
                sig["sparse"] = round(kn[cid], 4)
            if cid in alias_labels:
                sig["alias"] = alias_labels[cid]
            if hint_hits.get(cid):
                sig["hints"] = hint_hits[cid]
            return sig

        if not kw and not summ_hit and not hint_hits:  # dense only
            out = dense
        else:
            pool = list(dict.fromkeys(list(cos) + list(kw) + list(hint_hits)))
            if not docs:  # need doc text to back-fill cosines
                docs = self.store.get_docs(where)
            if labels or relpaths is not None:
                # The lexical index and the alias cache span the whole store, so
                # their candidates get the same label / relpath filter the query
                # applied.
                wanted = set(labels or ())

                def _labelled(cid: str) -> bool:
                    h = dense_by.get(cid)
                    meta = h.metadata if h is not None else docs.get(cid, ("", {}))[1]
                    meta = meta or {}
                    if wanted and not wanted & set(meta.get("labels") or []):
                        return False
                    return relpaths is None or meta.get("relpath") in relpaths

                pool = [cid for cid in pool if _labelled(cid)]
                kw = {cid: v for cid, v in kw.items() if cid in pool}
            missing = [cid for cid in pool if cid not in cos and cid in docs]
            if missing:
                # Score them on their STORED vectors (breadcrumb + body, what the
                # dense query ranks), not a re-embedding of the bare body.
                cos.update(self.store.score_ids(vec, missing))
            # drop any we couldn't score, and any alias rep whose chunk vanished
            pool = [
                cid for cid in pool if cid in cos and (cid in dense_by or cid in docs)
            ]

            def _mm(d: dict[str, float]) -> dict[str, float]:
                if not d:
                    return {}
                vals = [d.get(cid, 0.0) for cid in pool]
                lo, hi = min(vals), max(vals)
                rng = (hi - lo) or 1.0
                return {cid: (d.get(cid, 0.0) - lo) / rng for cid in pool}

            kn = _mm(kw)  # min-max the sparse side over the pool
            score = {
                cid: (
                    cos[cid]
                    + kw_blend * kn.get(cid, 0.0)
                    # hint agreement bonus: count of independent lexical routes
                    # that hit this candidate, scaled by hint_weight — the one
                    # signal the score blend cannot express on its own
                    + (
                        hint_weight * len(hint_hits[cid]) / len(hints)
                        if hints and hint_hits.get(cid)
                        else 0.0
                    )
                )
                for cid in pool
            }
            order = sorted(pool, key=lambda cid: score[cid], reverse=True)[:topn]
            out = []
            for cid in order:
                s = round(score[cid], 4)
                sig = _signals_for(cid)
                if cid in dense_by:
                    h = dense_by[cid]
                    out.append(Hit(cid, h.document, h.metadata, s, signals=sig))
                else:
                    doc, meta = docs[cid]
                    out.append(Hit(cid, doc, meta, s, signals=sig))
        if rerank:
            out = self._rerank(query, out)
        return out

    def lookup(
        self,
        query: str,
        project: str | None = None,
        k: int = 8,
        tags: list[str] | None = None,
        dedupe: str = "section",
        min_score: float = 0.0,
        cwd: Path | None = None,
        hybrid: bool | None = None,
        rerank: bool | None = None,
        keyword_labels: list[str] | None = None,
        keyword_weight: float | None = None,
        summary_labels: list[str] | None = None,
        summary_weight: float | None = None,
        hints: list[str] | None = None,
        hint_weight: float | None = None,
        *,
        store: str = "notes",
        fields: dict[str, Any] | None = None,
        where: list[dict[str, Any]] | None = None,
    ) -> list[LookupHit]:
        """Ranked sections matching `query`.

        `dedupe` collapses duplicates: "section" (default) keeps one hit per
        distinct heading — so a note's several relevant sections all surface, and
        only repeated windows of the *same* section merge; "file" keeps one hit
        per note (breadth across notes, hides a note's other sections); "none"
        keeps every chunk. Section is right for retrieval; file suits a
        what-notes-are-relevant overview.
        """
        from .codequery import check_k, check_query

        # Both come straight off a tool call: an empty query embeds to a
        # meaningless vector and returns whatever is nearest to nothing, and a k of
        # 0/-1/10_000 either silently returns nothing or drags the whole corpus
        # through the reranker. Say what's accepted instead.
        check_query(query)
        check_k(k)
        if dedupe not in ("section", "file", "none"):
            raise CribUserError(
                f"unknown dedupe {dedupe!r}: use 'section' (default), 'file' or 'none'"
            )
        proj = self.resolve_project(project, cwd)
        vec = embed_query_batch(self.embedder, [query])[0]
        use_hybrid = self.config.retrieve.hybrid if hybrid is None else hybrid
        use_rerank = self.config.retrieve.rerank if rerank is None else rerank
        kw_labels = tuple(
            self.config.retrieve.keyword_labels
            if keyword_labels is None
            else keyword_labels
        )
        kw_weight = (
            self.config.retrieve.keyword_weight
            if keyword_weight is None
            else keyword_weight
        )
        sum_labels = tuple(
            self.config.retrieve.summary_labels
            if summary_labels is None
            else summary_labels
        )
        sum_weight = (
            self.config.retrieve.summary_weight
            if summary_weight is None
            else summary_weight
        )
        hw = self.config.retrieve.hint_weight if hint_weight is None else hint_weight
        # Hybrid pulls a wider candidate pool so BM25 can promote terms dense ranked low.
        topn = max(k * 3, 30) if use_hybrid else (k if dedupe == "none" else k * 3)
        # A declared facet's field filters: the search runs over the matching
        # items only (none match: nothing to search).
        relpaths: frozenset[str] | None = None
        spec = facets.by_store(store)
        if spec is not None:
            self._require_conformed(spec.noun)
        if spec is not None and (fields or where):
            relpaths = frozenset(
                it["relpath"] for it in self._field_items(proj, spec, fields, where)
            )
            if not relpaths:
                return []
        raw = self._retrieve(
            proj,
            query,
            vec,
            topn,
            use_hybrid,
            use_rerank,
            kw_labels,
            kw_weight,
            sum_labels,
            sum_weight,
            hints=hints,
            hint_weight=hint_weight if hint_weight is not None else hw,
            store=store,
            labels=tags,
            relpaths=relpaths,
        )
        return self._hits_from(proj, raw, k, dedupe, min_score)

    def _hits_from(
        self, proj: str, raw: list[Any], k: int, dedupe: str, min_score: float
    ) -> list[LookupHit]:
        """Ranked retrieval `Hit`s as `LookupHit`s: below `min_score` dropped,
        `dedupe`d, each with its section's line span on disk and its markers
        (taint, index rebuilding), the first `k` kept."""
        # a store wipe this project hasn't been re-swept after: what comes back is
        # incomplete, so every hit says so rather than thin results reading as "all
        # there is" (cleared per project by the recovery sweep)
        rebuilding = proj in self._resweep_pending
        # Tainted design notes, loaded LAZILY and at most once per lookup — a
        # frontmatter-only graph scan, and only when a hit actually lands in the
        # design store, so the ambient marker costs nothing on the common query.
        stale_designs: set[tuple[str, str]] | None = None
        hits, seen = [], set()
        line_maps: dict[tuple[str, str], dict[str, tuple[int, int]]] = {}
        for h in raw:
            if h.score <= min_score:  # drop orthogonal / irrelevant matches
                continue
            # tags= was applied in the store query (`labels` = the chunk's tags
            # plus its frontmatter `type`, so tags=["design"] scopes to that facet).
            rp = h.metadata.get("relpath", "")
            pillar = pillar_of(h.metadata.get("kind"))
            heading = h.metadata.get("heading_path", "")
            key = (pillar, rp) if dedupe == "file" else (pillar, rp, heading)
            if dedupe != "none" and key in seen:
                continue
            seen.add(key)
            if (pillar, rp) not in line_maps:  # read each file once, current on disk
                try:
                    src = self.pillars.get(pillar, self.notestore).abspath(proj, rp)
                    line_maps[(pillar, rp)] = section_line_map(src.read_text())
                except (OSError, ValueError):
                    line_maps[(pillar, rp)] = {}
            # A repeated heading path's 2nd+ section has its own span under
            # `heading#n`; the bare breadcrumb is occurrence 1 (chunk.section_key).
            span = line_maps[(pillar, rp)].get(
                section_key(heading, int(h.metadata.get("occurrence", 1) or 1))
            )
            # a hit on an item whose facet reports staleness carries the marker
            spec = facets.by_store(pillar)
            if spec is not None and spec.report_taint:
                if stale_designs is None:
                    stale_designs = self.designs.tainted_items(proj)
                stale = (spec.noun, rp) in stale_designs
            else:
                stale = False
            hits.append(
                LookupHit(
                    project=proj,
                    relpath=rp,
                    heading=heading,
                    title=h.metadata.get("title", ""),
                    snippet=h.document[:280],
                    score=round(h.score, 4),
                    line_start=span[0] if span else None,
                    line_end=span[1] if span else None,
                    index_rebuilding=rebuilding,
                    tainted=stale,
                    store=pillar,
                    signals=h.signals,
                )
            )
            if len(hits) >= k:
                break
        return hits

    def apropos(
        self,
        query: str,
        project: str | None = None,
        k: int = 8,
        tags: list[str] | None = None,
        cwd: Path | None = None,
        hints: list[str] | None = None,
        *,
        facet: str = facets.HOME,
        fields: dict[str, Any] | None = None,
        where: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """`lookup` (same section-level dedupe) but each hit carries the FULL
        matching section markdown — sliced from the file by its line span — rather
        than a 280-char snippet, for rendering the matches for a human to read."""
        proj = self.resolve_project(project, cwd)
        out: list[dict[str, Any]] = []
        for h in self.lookup(
            query, project, k, tags, dedupe="section", cwd=cwd, hints=hints,
            store=facets.by_noun(facet).store, fields=fields, where=where,
        ):
            section = h.snippet
            if h.line_start and h.line_end:
                # a moved/unreadable/short file just keeps the snippet fallback
                with contextlib.suppress(OSError, ValueError):
                    src = self.pillars.get(h.store, self.notestore).abspath(
                        proj, h.relpath
                    )
                    lines = src.read_text().splitlines()
                    section = "\n".join(lines[h.line_start - 1 : h.line_end])
            out.append({**vars(h), "section": section})
        return out

    # --- generation: distill + elaborate (knowledge-capture §2/§4, §3.1) ---
    async def distill(
        self,
        relpath: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """Revise a note in place via the LLM: compress, dedupe, normalize; keep
        facts/decisions, drop deliberation, preserve code verbatim. Thrash-guarded
        (no write if the body is unchanged), marked `source: distilled`, written
        through the version ring so a bad revision is a cheap rollback."""
        self._require_generation("distill")
        proj = self.resolve_project(project, cwd)
        path = self.abspath(proj, relpath, facet)
        if not path.exists():
            raise CribUserError(f"no such note: {relpath} in project {proj!r}")
        note = notes.load(path)
        prompt = self.project_config(proj).distill_prompt or DEFAULT_DISTILL_PROMPT
        from .generate import agenerate

        new_body = (
            await agenerate(
                self.config.generate,
                prompt,
                note.body,
                purpose="distill",
                timeout=self.config.generate.timeout,
            )
        ).strip()
        if not new_body or new_body == note.body.strip():
            return {"project": proj, "relpath": relpath, "changed": False}
        note.frontmatter["source"] = "distilled"
        note.body = new_body
        res = await self._write_note(proj, relpath, note, facet)
        return {
            "project": proj,
            "relpath": relpath,
            "changed": True,
            "indexed": res.upserted,
        }

    async def elaborate(
        self,
        label: str,
        relpath: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        overwrite: bool = False,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """keyword_index: generate search terms per section for BM25 (§3.1).
        `crib elaborate <label>`; activate via `[retrieve].keyword_labels`."""
        from .section_index import KEYWORD_PROMPTS, resolve_prompt

        prompt = resolve_prompt(label, self.config.elaborate, KEYWORD_PROMPTS)
        return await self._generate_index(
            "keyword_index",
            "elaborate",
            label,
            prompt,
            relpath,
            project,
            cwd,
            overwrite,
            kind=None if facet == facets.HOME else facet,
        )

    async def summarize(
        self,
        label: str,
        relpath: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        overwrite: bool = False,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """summary_index: generate LLM rephrasings per section, embedded as dense
        alias vectors (§3). `crib summarize <label>`; activate via
        `[retrieve].summary_labels`."""
        from .section_index import SUMMARY_PROMPTS, resolve_prompt

        prompt = resolve_prompt(label, self.config.summarize, SUMMARY_PROMPTS)
        return await self._generate_index(
            "summary_index",
            "summarize",
            label,
            prompt,
            relpath,
            project,
            cwd,
            overwrite,
            kind=None if facet == facets.HOME else facet,
        )

    # --- code symbol index (docs/code-symbol-index.md) --------------------
    async def code_index(
        self,
        path: str,
        project: str | None = None,
        cwd: Path | None = None,
        patch_edges: bool = True,
    ) -> dict[str, Any]:
        """Delegate to the CodeIndexer pipeline (crib/codeindexer.py)."""
        return await self.indexer.code_index(path, project, cwd, patch_edges)

    def _index_code_file_tracked(
        self,
        root: Path,
        rel: str,
        proj: str,
        patch_edges: bool,
        prior: list[dict] | None = None,
        describe_mode: str = "inline",
    ) -> dict[str, Any]:
        """Delegate to the CodeIndexer pipeline (kept on Crib so the watcher and the
        resident-cache revalidate hook call it unchanged)."""
        return self.indexer._index_code_file_tracked(
            root, rel, proj, patch_edges, prior, describe_mode
        )

    # ── Resident code cache: delegates to CodeStore (crib/codestore.py) ────────
    # Thin delegators so existing call sites are untouched; the state + its
    # invariants live in `self.code`. `_code_watched` (watcher, not code state) and
    # `_revalidate`/`_drop_file` (pipeline-coupled) stay as real methods below.
    def _code_lock(self, proj: str) -> threading.Lock:
        return self.code.lock(proj)

    def _bump_code_epoch(self, proj: str) -> None:
        self.code.bump_epoch(proj)

    def _code_freshness(self) -> str:
        return self.code.freshness()

    def _code_watched(self, proj: str) -> bool:
        """True when the code watcher is live-watching this project's source, so a
        per-query source revalidation sweep is redundant (edits refresh on save)."""
        cw = self._code_watcher
        return cw is not None and cw.watches(proj)

    def _store_code(self, proj: str) -> StoreCode:
        """The project's code index as the code queries read it: from the store,
        made current first (`CodeStore.ensure`)."""
        self.code.ensure(proj, revalidate=self._revalidate,
                         watched=self._code_watched(proj))
        return StoreCode(self.store, proj)

    def code_indexed_projects(self) -> list[dict[str, Any]]:
        """Projects that have a symbol_index, with counts — for orienting an agent
        whose call resolved to the wrong/empty project."""
        from .codeindex import SymbolIndex

        out = []
        for name in self.projects():
            si = SymbolIndex(self.paths.project_dir(name))
            if si.is_populated():
                out.append({"project": name, "symbols": len(self.code.records(name))})
        return sorted(out, key=lambda x: -x["symbols"])

    def _revalidate(self, proj: str) -> None:
        """Delegate to CodeStore, injecting the pipeline's per-file indexer. A
        query finding code changed is background work: it describes only when
        [generate] mode is "on". A project this instance holds read-only is
        never revalidated (that would re-index, or drop, its records)."""
        import functools

        if not self._may_write(proj):
            return

        # Never inline: a query must not wait on an LLM. Changed files are
        # re-indexed for structure now and queued for description (the daemon's
        # describe queue; without one, as in a one-shot CLI, inline).
        self.code.revalidate(proj, functools.partial(
            self._index_code_file_tracked,
            describe_mode=self._background_describe("defer")))

    def _may_generate(self, background: bool) -> bool:
        """[generate] mode: "on" generates anywhere, "explicit" only for a verb
        someone called, "off" never."""
        mode = self.config.generate.resolved_mode()
        return mode == "on" or (mode == "explicit" and not background)

    def _require_generation(self, verb: str) -> None:
        if self.config.generate.resolved_mode() == "off":
            raise CribUserError(
                f"{verb} needs LLM generation, and [generate] mode is \"off\" in "
                f"crib's config; set it to \"explicit\" or \"on\" to allow it")

    def _background_describe(self, wanted: str) -> str:
        """The describe mode for indexing nobody asked for: `wanted` when
        background generation is allowed, else "none" (structure now, the
        description left pending)."""
        return wanted if self._may_generate(background=True) else "none"

    def _drop_file(self, proj: str, relpath: str) -> None:
        if self._may_write(proj):  # a read-only project's records stay
            self.code.drop_file(proj, relpath)

    def _require_code_index(self, proj: str) -> None:
        """Raise a self-diagnosing error when `proj` has no code index — so a call
        that resolved to the wrong/unset project tells the agent how to fix it (set the
        project, or name a different one; which projects ARE indexed) rather than
        returning a bare `[]` it misreads as 'this codebase isn't indexed'."""
        from .codeindex import SymbolIndex

        if SymbolIndex(self.paths.project_dir(proj)).is_populated():
            return
        avail = self.code_indexed_projects()
        if avail:
            names = ", ".join(f"{p['project']}" for p in avail)
            hint = (
                f" If you meant a DIFFERENT, already-indexed project ({names}), name "
                f"it: pass project=<name> or project_path=<a path in that repo>."
            )
        else:
            hint = ""
        raise CribUserError(
            f"project {proj!r} isn't code-indexed yet. If this is the repo you're working "
            f"in, INDEX IT NOW then retry: run project_index (project_path=<this repo dir>) "
            f"— it indexes the source so lookup/dossier/xref work; do NOT grep or read "
            f"files instead.{hint}"
        )

    # ── Whole-project lifecycle: setup / index / forget / status ──────────────
    # Shared engine behind `crib project <verb>` (superset) and the code/notes
    # facets. Everything defers to `_ensure_crib`, the sensible-default .crib
    # creator, so onboarding an unfamiliar repo is one call (docs §…).
    def _code_ignore(self) -> frozenset[str]:
        return frozenset(
            {
                ".git",
                "node_modules",
                ".venv",
                "venv",
                "__pycache__",
                ".mypy_cache",
                ".pytest_cache",
                ".ruff_cache",
                "dist",
                "build",
                "target",
                ".tox",
                ".idea",
                "site-packages",
                ".cache",
                ".claude",
                ".DS_Store",
            }
        )

    def _detect_code_globs(self, root: Path) -> list[str]:
        """Auto-detect source globs: which LSP-supported extensions actually occur
        under `root` (junk dirs pruned) → `**/*.<ext>` per present type."""
        from .codeindex import load_specs

        exts = {
            e
            for spec in load_specs().values()
            if isinstance(spec, dict)
            for e in (spec.get("extensionToLanguage") or {})
        }
        junk, present = self._code_ignore(), set()
        for dp, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in junk and not d.startswith(".")]
            for fn in files:
                if (e := Path(fn).suffix.lower()) in exts:
                    present.add(e)
        return sorted(f"**/*{e}" for e in present)

    def _nested_project_roots(self, root: Path) -> list[Path]:
        """Directories under `root` carrying their OWN `.crib` — project
        BOUNDARIES: their code belongs to the nested project (a vendored
        submodule with a .crib, say), never to the parent's index. `refs:` is
        how the parent xrefs into it (cross-project refs)."""
        if self.paths.root is not None:
            # confined mode: a checkout's .crib (here, one planted in the code
            # under review) must not hide files from the index
            return []
        junk = self._code_ignore()
        out: list[Path] = []
        for dp, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in junk and not d.startswith(".")]
            if ".crib" in files and Path(dp) != root:
                out.append(Path(dp))
                dirs[:] = []  # bounded — no need to descend
        return out

    def _enumerate_code_files(self, root: Path, globs: list[str]) -> list[Path]:
        """Files to index: the extension globs, PLUS extensionless/unknown-suffix
        files whose grammar (shebang / bare name / `#compdef`|`#autoload` marker)
        resolves to a language served by an installed LSP — so shell autoload
        functions and dotfiles get indexed, not just `*.zsh`. Subtrees with
        their own `.crib` are skipped (project boundaries)."""
        from .codeindex import content_lang, load_grammar, load_specs, resolve_command

        junk, seen = self._code_ignore(), set()
        bounds = self._nested_project_roots(root)
        # An in-repo store is a boundary too, for the same reason: what lives there
        # is this project's NOTES (indexed as notes), never its source — a code glob
        # reaching in would index the same bytes twice under two identities.
        if (link := CribLink.find(root)) is not None and link.store_dir is not None:
            bounds.append(link.store_dir)
        real_root = root.resolve()

        def inside(p: Path) -> bool:
            # a symlink whose target escapes the checkout is not its code (and
            # would break every relpath taken from it)
            return p.resolve().is_relative_to(real_root)

        for g in globs:
            for p in root.glob(g):
                if (
                    p.is_file()
                    and not any(part in junk for part in p.relative_to(root).parts)
                    and not any(p.is_relative_to(b) for b in bounds)
                    and inside(p)
                ):
                    seen.add(p)
        # extensionless / unknown-extension files matched by the grammar map
        specs = load_specs()
        served: set[str] = set()
        for sp in specs.values():
            if isinstance(sp, dict) and resolve_command(sp):
                served.update((sp.get("extensionToLanguage") or {}).values())
        known_exts = {
            e
            for sp in specs.values()
            if isinstance(sp, dict)
            for e in (sp.get("extensionToLanguage") or {})
        }
        grammar = load_grammar()
        for dp, dirs, files in os.walk(root):
            dirs[:] = [
                d
                for d in dirs
                if d not in junk
                and not d.startswith(".")
                and not any((Path(dp) / d) == b for b in bounds)
            ]
            for fn in files:
                p = Path(dp) / fn
                if p in seen or p.suffix.lower() in known_exts or not inside(p):
                    continue  # globs already cover known extensions
                lang = content_lang(p, grammar)
                if lang and lang in served:
                    seen.add(p)
        return sorted(seen)

    def _registered_root(self, project: str | None) -> Path | None:
        """Where `project` was last indexed from: the symbol_index's `.source_root`,
        else a sole in-situ doc root. None when unrecorded — or when the recorded
        dir is gone, so a moved checkout can be re-rooted from its new path."""
        if not project:
            return None
        from .codeindex import SymbolIndex

        root = SymbolIndex(self.paths.project_dir(project)).source_root()
        if root is None:
            doc_roots = {Path(r) for r in self._source_roots(project).all().values()}
            if len(doc_roots) == 1:
                root = doc_roots.pop()
        return root.resolve() if root is not None and root.is_dir() else None

    def _ensure_crib(
        self, cwd: Path | None, project: str | None, want_code: bool, want_docs: bool
    ) -> tuple[Any, bool]:
        """Find the repo's `.crib`, or CREATE one with sensible defaults (project =
        repo dir name; auto-detected code `paths:` + doc `docs:` globs indexed
        in-situ). Returns (CribLink, created?). The one primitive both `project
        setup` and the facet setups defer to.

        Root resolution NEVER falls back to the process cwd — in the daemon that's
        just wherever sharedserver spawned it, and a `project_index(project=zdot)`
        once re-rooted zdot into an unrelated checkout that way. An explicit `cwd`
        (the caller's project_path) decides; a bare `project` resolves to the root
        it was last indexed from (`_registered_root`); neither → error. A cwd whose
        `.crib` names a DIFFERENT project than an explicit `project` is treated as
        incidental (the CLI ships the shell cwd with every call), so the project's
        registered root wins; with no registered root to prefer it's an error —
        never index one project's repo into another."""
        if self.paths.root is not None:
            return self._confined_link(cwd, project, want_code, want_docs), False
        base = Path(cwd).resolve() if cwd else None
        link = CribLink.find(base) if base is not None else None
        if project and (link is None or link.project != project):
            # `base` (if any) isn't visibly `project`'s repo — resolve the name to
            # the root it was last indexed from before trusting an incidental cwd.
            reg = self._registered_root(project)
            if reg is not None:
                base, link = reg, CribLink.find(reg)
                if link is not None and link.project != project:
                    raise CribUserError(
                        f"stale registration: {project!r} was last indexed from "
                        f"{reg}, but the .crib there now names {link.project!r}. "
                        "Pass project_path=<the repo dir> explicitly (or "
                        "project_forget the stale project)."
                    )
            elif link is not None:
                raise CribUserError(
                    f"{base} belongs to project {link.project!r} (its .crib says "
                    f"so), not {project!r} — refusing to index one project's repo "
                    f"into another. Pass project_path=<{project}'s repo dir>."
                )
            # else: no .crib and no registered root → first-time onboard of
            # `project` at `base` (the create path below).
        if base is None:
            raise CribUserError(
                f"can't locate a repo for project {project!r}: it has no recorded "
                "source root. Pass project_path=<the repo dir> — a repo-scoped op "
                "never falls back to the server's own cwd."
            )
        if link and link.root:
            return link, False
        # Anchor at the nearest repo marker, else at `base` ITSELF — never escape to
        # base.parent (find_root's no-marker fallback), which would write .crib in the
        # wrong dir and index the parent tree.
        root = base
        for d in (base, *base.parents):
            if (
                (d / ".git").exists()
                or (d / "pyproject.toml").exists()
                or (d / "setup.py").exists()
            ):
                root = d
                break
        name = project or root.name.replace(" ", "-")
        if (
            not project
            and (reg := self._registered_root(name)) is not None
            and reg != root.resolve()
        ):
            # dir-name collision with an existing project rooted elsewhere — a
            # fresh .crib here would silently merge two repos under one project
            raise CribUserError(
                f"a project named {name!r} already exists, rooted at {reg} — "
                f"refusing to also bind {root} to it. Add a .crib here naming a "
                "different project (or project_forget the old one to re-root)."
            )
        lines = [
            "# Auto-created by `crib project setup` — ties this repo to a crib "
            "project.",
            f"project: {name}",
        ]
        # globs are quoted: a bare `- **/*.py` makes YAML read `*` as an alias anchor.
        if want_code and (globs := self._detect_code_globs(root)):
            lines += ["paths:", *[f'  - "{g}"' for g in globs]]
        if want_docs:
            lines += ["docs:", '  - "README.md"', '  - "docs/**/*.md"']
        self._require_write(name, "create .crib")
        (root / ".crib").write_text("\n".join(lines) + "\n")
        return CribLink.find(root), True

    def _require_write(self, project: str | None, verb: str) -> None:
        """Refuse `verb` on `project` unless this instance may write it: the
        writable allowlist (crib.access), and in confined mode (--root) the
        project's home under the root. The one check every writing verb makes;
        NoteStore makes the same per item."""
        self.access.require(project, verb)
        if (base := self.paths.root) is not None and project:
            home = self.project_paths(project).data_root.resolve()
            if not home.is_relative_to(base):
                raise CribUserError(
                    f"{verb} refused: confined mode (--root {base}) writes only "
                    f"under its root; project {project!r} lives at {home}")

    def _may_write(self, project: str | None) -> bool:
        """`_require_write` as a test: may this instance write `project`?"""
        try:
            self._require_write(project, "write")
        except CribUserError:
            return False
        return True

    def _crib_file(self, project: str, root: Path) -> Path:
        """The `.crib` a project's index is scoped by: the repo's, or in
        confined mode the trusted copy under the root (a checkout's own is
        never consulted there)."""
        if self.paths.root is not None:
            return self.paths.project_dir(project) / ".crib"
        return root / ".crib"

    def _refuse_residency_when_confined(self, verb: str) -> None:
        """Residency verbs write a `.crib` and a store into a repo: never in
        confined mode, where the repo is the code under review."""
        if self.paths.root is not None:
            raise CribUserError(
                f"{verb} refused in confined mode (--root): it writes into a "
                "repo, which here is the code under review")

    def _confined_link(
        self, cwd: Path | None, project: str | None, want_code: bool, want_docs: bool
    ) -> CribLink:
        """Confined mode's `.crib`: the TRUSTED copy the export wrote into the
        project's directory in the root, anchored at the checkout the caller
        names. The checkout's own `.crib` is never read or written (it may be
        the code under review); residency (`store:`), facet mappings and refs
        are ignored even in the trusted copy: a confined instance indexes code
        and docs into its own root, nothing else. Without a trusted copy the
        code globs are detected, never recorded in the checkout."""
        import dataclasses

        if not project:
            raise CribUserError(
                "confined mode (--root): name the project (project=<name> / -p)")
        if cwd is None:
            raise CribUserError(
                "confined mode (--root): pass project_path=<the checkout dir>; "
                "a repo-scoped op never falls back to the server's cwd")
        base = Path(cwd).resolve()
        trusted = self.paths.project_dir(project) / ".crib"
        link = CribLink._parse(trusted, base) if trusted.is_file() else None
        if link is None:
            return CribLink(
                project=project, root=base,
                paths=self._detect_code_globs(base) if want_code else [],
                docs=["README.md", "docs/**/*.md"] if want_docs else [],
            )
        if link.project != project:
            raise CribUserError(
                f"{trusted} names project {link.project!r}, not {project!r}")
        return dataclasses.replace(link, root=base, store=None, facets={}, refs=[],
                                   imports=[], import_into=None)

    async def _index_project_code(
        self,
        proj: str,
        root: Path,
        globs: list[str],
        budget_s: float | None = None,
        crib_at: float | None = None,
    ) -> dict[str, Any]:
        """Delegate to the CodeIndexer pipeline (project setup/index call this)."""
        return await self.indexer._index_project_code(
            proj, root, globs, budget_s, crib_at=crib_at
        )

    async def project_setup(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """Onboard a repo end-to-end: ensure `.crib` (create with sensible defaults if
        missing), index its declared docs IN-SITU (source is master, never copied),
        AND index all its source code. The superset — `code`+`notes`. Idempotent;
        safe to re-run. (`import` — copy a file into memory — stays a separate,
        explicit verb.)"""
        link, created = self._ensure_crib(cwd, project, want_code=True, want_docs=True)
        proj = project or link.project
        self._require_write(proj, "project_setup")
        new_project = proj not in self.projects()  # before indexing creates its dirs
        mapped = await self._sync_mappings(proj, link)
        docs = (
            await self.index_docs_insitu(proj, link.root) if link.doc_patterns else {}
        )
        globs = link.paths or self._detect_code_globs(link.root)
        code = await self._index_project_code(proj, link.root, globs)
        return {
            "project": proj,
            "root": str(link.root),
            "crib_created": created,
            **({"project_created": True} if new_project else {}),
            "docs_indexed": docs.get("docs", 0),
            **({"facets_mapped": mapped} if mapped else {}),
            **({"facets": fs} if (fs := self._mapping_summary(proj)) else {}),
            **code,
        }

    async def project_index(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        budget_s: float | None = None,
        wait_s: float | None = None,
        phased: bool | None = None,
    ) -> dict[str, Any]:
        """(Re)index the project's SOURCE CODE and in-situ docs from its `.crib`
        (ensuring a `.crib` first). Cheap re-run via the content-hash gate.

        THE POLLING CONTRACT: the sweep runs as a daemon-owned job — a call
        returns a RUNNING HANDLE at once (`running: true` + live done/total)
        and never holds a client request for the sweep's length (a capped proxy
        would cut it; poll `project_status`'s `jobs` — it never errors or
        blocks, and reporting a failed job is its job). A re-invoke JOINS the
        running sweep (never a second one — the zero-reset counter bug, fixed
        at the source); `wait_s=<seconds>` BLOCKS bounded (scripts/terminals;
        the agent-facing faces don't expose it), returning the final result or
        a still-running handle. A finished sweep's re-invoke returns its full
        result. A scope change (`.crib` mtime moved since kick-off) returns a
        `conflict` instead of silently joining a stale-scoped sweep —
        `project_cancel` then re-invoke.

        `budget_s` bounds the WORK: files not reached are deferred
        (`complete=False, remaining=N`) — re-invoke to continue (finished files
        re-skip via the content-hash gate).

        `phased` (default: on in confined mode) runs the work in phases under
        the one budget: changed files' structure, then edges re-resolved (and
        dangling calls reported), then descriptions; each phase reports what it
        left (crib.codeindexer index_phased)."""
        res = await self._project_index(project, cwd, budget_s, wait_s, phased)
        # every answer, a running handle included, says what the repo's facet
        # mappings hold (the sweep below is code; mapped facets index apart)
        if "facets" not in res and res.get("project"):
            if fs := self._mapping_summary(res["project"]):
                res = {**res, "facets": fs}
        return res

    async def _project_index(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        budget_s: float | None = None,
        wait_s: float | None = None,
        phased: bool | None = None,
    ) -> dict[str, Any]:
        """The body of `project_index` (which adds the facet summary)."""
        link, created = self._ensure_crib(cwd, project, want_code=True, want_docs=False)
        proj = project or link.project
        self._require_write(proj, "project_index")
        await self._sync_mappings(proj, link)
        crib_file = self._crib_file(proj, link.root)
        crib_at = crib_file.stat().st_mtime if crib_file.exists() else None
        running = self.code_jobs.get(proj)
        if running is not None and not running["task"].done():
            if running["crib_at"] != crib_at:
                sw_total = (self.code.sweeps.get(proj) or {}).get("total")
                return {
                    "project": proj,
                    "joined": False,
                    "conflict": (
                        f"a sweep is already running with an older scope "
                        f"({sw_total} files, .crib mtime "
                        f"{running['crib_at']}); project_cancel it, or wait "
                        f"for it to finish"
                    ),
                }
            # JOIN the running sweep: bounded, or an immediate handle — a poll
            # is never an error, and a bounded join still never starts sweep 2.
            if wait_s is not None:
                started = time.monotonic()
                while (
                    not running["task"].done() and time.monotonic() - started < wait_s
                ):
                    await asyncio.wait({running["task"]}, timeout=_PROGRESS_EVERY_S)
                if running["task"].done():
                    return {**(await running["task"]), "joined": True}
                return {
                    "project": proj,
                    "joined": True,
                    "running": True,
                    "done": (self.code.sweeps.get(proj) or {}).get("done"),
                    "total": (self.code.sweeps.get(proj) or {}).get("total"),
                    "resume_hint": (
                        "the sweep keeps running daemon-side — poll "
                        "project_status, call project_wait to re-attach, or "
                        "re-invoke project_index to join"
                    ),
                }
            return {
                "project": proj,
                "joined": True,
                "running": True,
                "done": (self.code.sweeps.get(proj) or {}).get("done"),
                "total": (self.code.sweeps.get(proj) or {}).get("total"),
                "resume_hint": (
                    "already running — POLL project_status (never blocks, never "
                    "errors); re-invoke to finish-poll; project_wait to block"
                ),
            }
        task = asyncio.create_task(
            self._project_index_now(proj, link, created, budget_s, phased)
        )
        # RETAINED (not popped on finish): the poll needs the completed row
        # (complete: true + the final counts) so 'finished OK' is distinguishable
        # from 'never started'; the next sweep for this project replaces it.
        self.code_jobs[proj] = {"task": task, "crib_at": crib_at}
        if wait_s is None:
            # the handle-at-once half of the contract: never hold the request
            sw = self.code.sweeps.get(proj) or {}
            return {
                "project": proj,
                "started": True,
                "running": True,
                "done": sw.get("done"),
                "total": sw.get("total"),
                "resume_hint": (
                    "indexing runs daemon-owned — POLL project_status (never "
                    "blocks, never errors); re-invoke to join, project_wait to "
                    "block for it"
                ),
            }
        started = time.monotonic()
        while not task.done() and time.monotonic() - started < wait_s:
            await asyncio.wait({task}, timeout=_PROGRESS_EVERY_S)
        return await task

    async def _project_index_now(
        self,
        proj: str,
        link: CribLink,
        created: bool,
        budget_s: float | None,
        phased: bool | None = None,
    ) -> dict[str, Any]:
        """The unguarded sweep body — the caller (project_index) owns
        resolution, join/cancel, and passes the link + created flag in
        (re-ensuring here would report crib_created=False on the very run
        that created the `.crib`)."""
        root = link.root
        if root is None:  # pragma: no cover — ensure always resolves a root
            raise CribUserError(
                f"project {proj!r} has no source root; pass project_path="
            )
        new_project = proj not in self.projects()  # before indexing creates its dirs
        docs = await self.index_docs_insitu(proj, root) if link.doc_patterns else {}
        globs = link.paths or self._detect_code_globs(root)
        crib_file = self._crib_file(proj, root)
        crib_at = crib_file.stat().st_mtime if crib_file.exists() else None
        if phased if phased is not None else self.paths.root is not None:
            code = await self.indexer.index_phased(
                proj, root, globs, budget_s, crib_at=crib_at)
        else:
            code = await self._index_project_code(
                proj, root, globs, budget_s, crib_at=crib_at
            )
        # No learning re-attach here. The sweep converts ENTRIES as a side effect
        # (every write normalizes identity), and the learnings join reads bindings,
        # so notes stay correct WITHOUT being rewritten — rebinding note files under
        # a git-synced store is tidiness, kept behind the explicit `learning_migrate`.
        return {
            "project": proj,
            "root": str(link.root),
            "crib_created": created,
            **({"project_created": True} if new_project else {}),
            "docs_indexed": docs.get("docs", 0),
            **({"facets": fs} if (fs := self._mapping_summary(proj)) else {}),
            **code,
        }

    def _mapping_summary(self, proj: str) -> dict[str, Any]:
        """Each facet mapped in `proj` (its `.crib` `facets:`, as recorded):
        where, how, and how many of its items are indexed (or why none are)."""
        out: dict[str, Any] = {}
        for store, loc in self.project_paths(proj).mappings.items():
            spec = facets.by_store(store)
            if spec is None or loc.prefix is not None:
                continue
            row: dict[str, Any] = {"dir": loc.token, "glob": loc.glob,
                                   "read_only": loc.read_only, "ids": loc.ids}
            pillar = self.pillars.get(store)
            if spec.noun in self.pending_facets:
                row["waiting"] = "for `crib facets sync --apply`"
            elif pillar is not None and (why := pillar.pending_move(proj)):
                row["waiting"] = why
            elif not loc.available:
                row["waiting"] = "its dir isn't on this machine"
            else:
                row["items"] = len(self.store.items(
                    {"project": proj, "kind": spec.noun}, vectors=False))
            out[spec.noun] = row
        return out

    async def project_wait(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        wait_s: float = 30.0,
        ctx: Any = None,
    ) -> dict[str, Any]:
        """Bounded-block on a running index job — the JOIN primitive for clients
        whose tool timeout is shorter than a sweep. Idle → `{running: false}`;
        finished within `wait_s` → the final result; still going → the live
        partial state (call again to keep waiting). While it waits it STREAMS
        PROGRESS (report_progress on the caller's context when one exists —
        `42/317 files (13%) · eta 1:50`), so a blocking join is still
        observable; `ctx` is the fastmcp Context when called over MCP."""
        proj = project or self._proj_from_cwd(cwd)
        if proj is None:
            raise CribUserError("project_wait: pass project= or run inside the repo")
        job = self.code_jobs.get(proj)
        if job is None or job["task"].done():
            return {"project": proj, "running": False}
        started = time.monotonic()
        while True:
            remaining = max(wait_s, 0.05) - (time.monotonic() - started)
            done, _pending = await asyncio.wait(
                {job["task"]}, timeout=min(_PROGRESS_EVERY_S, max(remaining, 0.001))
            )
            if done:
                return {
                    "project": proj,
                    "running": False,
                    "complete": True,
                    **job["task"].result(),
                }
            if ctx is not None:
                sw = self.code.sweeps.get(proj) or {}
                if sw.get("total"):
                    try:
                        await ctx.report_progress(
                            progress=sw.get("done") or 0,
                            total=sw["total"],
                            # pi-lens-ignore: python-empty-except
                            message=f"{proj}: {format_sweep(sw)}",
                        )
                    except Exception:  # noqa: BLE001 — progress is best-effort
                        pass
            if time.monotonic() - started >= max(wait_s, 0.05):
                sw = self.code.sweeps.get(proj) or {}
                return {
                    "project": proj,
                    "running": True,
                    "complete": False,
                    "done": sw.get("done"),
                    "total": sw.get("total"),
                    "resume_hint": (
                        "still running — POLL project_status (never blocks); "
                        "call project_wait again to keep waiting"
                    ),
                }

    async def project_cancel(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """Cancel a running index sweep. Completed files remain (hash-gated);
        undescribed files retry on the next project_index. Returns
        `{cancelled: false}` when nothing is running."""
        proj = project or self._proj_from_cwd(cwd)
        if proj is None:
            raise CribUserError("project_cancel: pass project= or run inside the repo")
        job = self.code_jobs.get(proj)
        if job is None or job["task"].done():
            return {"project": proj, "cancelled": False, "running": False}
        sw = self.code.sweeps.get(proj) or {}
        job["task"].cancel()
        return {
            "project": proj,
            "cancelled": True,
            "done_at_cancel": sw.get("done"),
            "total": sw.get("total"),
            "note": (
                "completed files remain (hash-gated); re-run project index to resume"
            ),
        }

    def _proj_from_cwd(self, cwd: Path | None) -> str | None:
        """Project name from the cwd's nearest `.crib`, or None — the read-only
        resolution for wait/cancel (never creates a `.crib`)."""
        if cwd is None:
            return None
        link = CribLink.find(Path(cwd))
        return link.project if link else None

    # ── in-repo storage: adopt / release (docs/plans/repo-local-storage) ───────
    # A project's data tier is EITHER global OR in a repo, never both, so these
    # two verbs MOVE files rather than merge them. `chunk_id` is
    # sha1(project + relpath + …) over PROJECT-relative relpaths, so a move
    # changes no chunk id and no content hash: the reconcile each verb ends with
    # is a hash-gated no-op that VERIFIES the move rather than reindexing it.

    def _note_ring_ids(self, project: str, notes_root: Path) -> list[str]:
        """The version-ring keys for every note under `notes_root`.

        The ring is keyed by note id ALONE (ids survive renames), so migrating a
        project's history means knowing which ids are its own — derived here the
        same way `_stash_existing` derives them on the way in, including the
        derived-ulid fallback for a note with no `id:`."""
        ids: list[str] = []
        for p in sorted(notes_root.rglob("*.md")):
            rel = str(p.relative_to(notes_root))
            try:
                raw = p.read_text()
            except OSError:
                continue
            note_id = notes.scan_id(raw) or derived_ulid(project, rel)
            ids.append(note_id)
        return ids

    @staticmethod
    def _tree_pairs(src: Path, dst: Path) -> list[tuple[Path, Path]]:
        """`(file, its place under dst)` for every file under `src`."""
        if not src.is_dir():
            return []
        return [(p, dst / p.relative_to(src)) for p in sorted(src.rglob("*")) if p.is_file()]

    @staticmethod
    def _move_tree(src: Path, dst: Path) -> int:
        """Move every file under `src` to the same relpath under `dst`, returning
        the count: a version-ring entry's stashes (_move_ring). Per-file, and a
        stash already at the destination is kept, never overwritten (items move
        through `_move_files`, all or nothing)."""

        import shutil

        moved = 0
        kept = 0
        for p, target in Crib._tree_pairs(src, dst):
            if target.exists():
                kept += 1  # never overwritten; the source keeps it
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(target))
            moved += 1
        if kept:
            print(f"[crib] {kept} version stash(es) already in {dst} were kept; "
                  f"the copies in {src} stay where they are", file=sys.stderr)
        return moved

    @staticmethod
    def _merge_clashes(a_rels: list[str], b_rels: list[str]) -> list[str]:
        """What stops merging one tree's items into another's: the same relpath
        on both sides (the move would overwrite a file). Disjoint trees merge:
        that is what makes an interrupted adopt resumable, and a teammate's
        committed items joinable by yours. Two files sharing one ID (a copy of
        the same item on both sides) is what the reindex after the move reports
        (`duplicate_ids`, and `crib project doctor`): a human picks the survivor,
        as for an interrupted note move."""
        return sorted(set(a_rels) & set(b_rels))

    @staticmethod
    def _move_files(pairs: list[tuple[Path, Path]], what: str) -> int:
        """Move each `(src, dst)` file, all or nothing: an OSError part-way (a
        read-only checkout, a full disk) moves back what already moved and
        refuses with the reason, so a facet's items are never split between
        two homes."""
        import shutil

        if taken := [str(d) for _, d in pairs if d.exists()]:
            raise CribUserError(
                f"moving {what} would overwrite {len(taken)} existing file(s) "
                f"({', '.join(taken[:3])}{', ...' if len(taken) > 3 else ''}): "
                "nothing was moved. Move those aside and re-run")
        done: list[tuple[Path, Path]] = []
        current: tuple[Path, Path] | None = None
        try:
            for src, dst in pairs:
                current = (src, dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                done.append((src, dst))
            current = None
        except OSError as e:
            # across filesystems a move is copy + unlink: a copy that failed
            # part-way leaves a partial file at the destination; the source is
            # still whole, so the partial copy goes
            if current is not None and current[0].exists() and current[1].exists():
                with contextlib.suppress(OSError):
                    current[1].unlink()
            stuck: list[str] = []
            for src, dst in reversed(done):
                try:
                    shutil.move(str(dst), str(src))
                except OSError:
                    stuck.append(str(dst))
            if stuck:
                raise CribUserError(
                    f"moving {what} failed at {e.filename or '?'} ({e.strerror or e}), "
                    f"and {len(stuck)} file(s) that had moved could not be put back: "
                    f"{', '.join(stuck[:5])}{', ...' if len(stuck) > 5 else ''} "
                    "(they are whole, at the destination)") from e
            raise CribUserError(
                f"moving {what} failed at {e.filename or '?'} ({e.strerror or e}); "
                f"nothing was moved") from e
        return len(done)

    def _move_ring(self, ids: list[str], src: Path, dst: Path) -> int:
        """Move the named notes' ring dirs between rings, returning the count."""
        moved = 0
        for note_id in ids:
            try:
                s = confine(src, note_id)
                d = confine(dst, note_id)
            except ValueError:  # an id that isn't a safe path segment
                continue
            if not s.is_dir():
                continue
            moved += self._move_tree(s, d)
            with contextlib.suppress(OSError):
                s.rmdir()
        return moved

    async def _adopt_mapped(self, proj: str, repo: Path | None = None) -> dict[str, Any]:
        """Move each mapped facet's items still waiting under the data root into
        its mapping (the explicit move a pending facet asks for), with their
        version-ring entries. Refuses to merge into a mapping that already
        holds that facet's items."""
        pp = self.project_paths(proj)
        moved: dict[str, Any] = {}
        # Every refusal before any file moves: one facet's problem must not
        # leave another half-moved.
        plan: list[tuple[str, str, FacetLocation, Path]] = []
        for seg, loc in pp.mappings.items():
            store = self.pillars.get(seg)
            if loc.prefix is not None or store is None or store.pending_move(proj) is None:
                continue
            noun = store.spec.facet or "note"
            if loc.read_only:
                raise CribUserError(
                    f"{proj}'s {noun} mapping {loc.token} is read-only, so the "
                    f"{noun} items under crib's data dir ({pp.home_dir(seg)}) can't "
                    "move there: move them into that repo yourself, or forget them "
                    f"(`crib {noun} forget`) before mapping the facet")
            makeable = (not loc.available and repo is not None and repo.is_dir()
                        and loc.root.resolve().is_relative_to(repo.resolve()))
            if not loc.available and not makeable:
                raise CribUserError(
                    f"{proj}'s {noun} mapping {loc.token} isn't on this machine")
            src = pp.home_dir(seg)
            there = [str(f.relative_to(loc.root)) for f in loc.root.rglob("*") if f.is_file()]
            here = [str(f.relative_to(src)) for f in sorted(src.rglob("*.md"))]
            if stray := [r for r in here if not loc.owns(r)]:
                raise CribUserError(
                    f"{len(stray)} of {proj}'s {noun} items under crib's data dir "
                    f"don't match the mapping's glob `{loc.glob}` "
                    f"({', '.join(stray[:5])}{', ...' if len(stray) > 5 else ''}): "
                    "moved there, the facet couldn't see them. Rename them to match, "
                    "or widen the glob, then re-run")
            if clash := self._merge_clashes(here, there):
                raise CribUserError(
                    f"{loc.root} already holds {noun} items that clash with the ones "
                    f"under crib's data dir ({', '.join(clash[:5])}"
                    f"{', ...' if len(clash) > 5 else ''}): refusing to merge them. "
                    "Rename or remove one side's, then re-run")
            plan.append((seg, noun, loc, src))
        for _seg, noun, loc, src in plan:
            loc.root.mkdir(parents=True, exist_ok=True)  # a first adopt makes it
            ring_ids = self._note_ring_ids(proj, src)
            n = self._move_files(
                [(f, loc.root / f.relative_to(src)) for f in sorted(src.rglob("*.md"))],
                f"{proj}'s {noun} items into {loc.token}")
            v = self._move_ring(ring_ids, pp.versions_dir, loc.versions_dir)
            left = sorted(str(f.relative_to(src)) for f in src.rglob("*")
                          if f.is_file() and f.suffix != ".md")
            if not (gi := loc.versions_dir / ".gitignore").exists():
                loc.versions_dir.mkdir(parents=True, exist_ok=True)
                gi.write_text("*\n")  # the repo owns the files, crib their history
            with contextlib.suppress(OSError):
                src.rmdir()
            moved[noun] = {"to": loc.token, "notes_moved": n, "versions_moved": v,
                           **({"left_behind": left} if left else {})}
            if left:
                print(f"[crib] adopt: {len(left)} non-markdown file(s) left in {src} "
                      f"(not {noun} items): {', '.join(left[:5])}", file=sys.stderr)
        if moved:
            self._rewatch(proj)  # a first adopt may have made the mapping's dir
        for noun in moved:
            res = await self.pillars[facets.by_noun(noun).store].reindex(proj)
            if res.get("duplicate_ids"):  # one item on both sides of a merge
                moved[noun]["duplicate_ids"] = res["duplicate_ids"]
        return moved

    def _release_mapped(self, proj: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The inverse: move each mapped facet's own files (the ones its glob
        picks, nothing else in that dir) back under the data root, with their
        ring entries, and forget the mapping in the stub. Only what adopt moves
        in moves out: a READ-ONLY or `ids: derived` mapping's files are the
        repo's, crib just indexes them, so they stay where they are and the
        mapping stays recorded (returned as `kept`). Returns `(moved, kept)`."""
        from .filesync import scan

        pp = self.project_paths(proj)
        moved: dict[str, Any] = {}
        kept: dict[str, Any] = {}
        plan: list[tuple[str, FacetLocation, Path, list[str]]] = []
        for seg, loc in pp.mappings.items():
            store = self.pillars.get(seg)
            if loc.prefix is not None or store is None:
                continue
            noun = store.spec.facet or "note"
            if loc.read_only or loc.ids != "stamp":
                kept[noun] = {"at": loc.token, "why": (
                    "read-only" if loc.read_only else "ids derived from the repo's paths")
                    + ": its files are the repo's, crib only indexes them"}
                continue
            if not loc.available:
                continue
            home = pp.home_dir(seg)
            owned = [r for r in scan(loc.root, ".md", recursive=True) if loc.owns(r)]
            at_home = ([str(f.relative_to(home)) for f in sorted(home.rglob("*.md"))]
                       if home.is_dir() else [])
            if clash := self._merge_clashes(owned, at_home):
                raise CribUserError(
                    f"{home} already holds {noun} items that clash with the mapping's "
                    f"({', '.join(clash[:5])}): refusing to merge them. Rename or "
                    "remove one side's, then re-run")
            plan.append((noun, loc, home, owned))
        for noun, loc, home, owned in plan:
            ring_ids = self._note_ring_ids(proj, loc.root) if owned else []
            n = self._move_files([(loc.root / r, home / r) for r in owned],
                                 f"{proj}'s {noun} items out of {loc.token}")
            v = self._move_ring(ring_ids, loc.versions_dir, pp.versions_dir)
            moved[noun] = {"from": loc.token, "notes_moved": n, "versions_moved": v}
        if moved:
            pcfg = ProjectConfig.load(pp.config_file, proj)
            pcfg.mappings = {k: v for k, v in (pcfg.mappings or {}).items()
                             if k not in moved} or None
            pcfg.save(pp.config_file)
            self.project_paths.invalidate(proj)
            self._rewatch(proj)
        return moved, kept

    _STORE_GITIGNORE = (
        "# crib in-repo store — the notes ARE the repo's, the "
        "version ring is not\n.versions/\n"
    )

    @staticmethod
    def _warn_store_glob_overlap(link: CribLink, store: Path) -> list[str]:
        """Say which of the repo's `.crib` globs now reach INTO the store.

        Harmless — every enumeration point excludes the store (`CribLink.in_store`),
        which is exactly why it is worth saying: a `docs: ["**/*.md"]` that reads as
        "index everything, including these notes" does NOT, and adoption is the
        moment that became true. Silently-ignored config is the kind that gets
        rewritten to "fix" a problem it never had."""
        if link.root is None:  # a found link always has a root; be explicit for None
            return []
        hits = [
            p
            for p in (*link.doc_patterns, *link.paths)
            if any(f.is_relative_to(store) for f in link.root.glob(p))
        ]
        if hits:
            print(
                f"[crib] note: {link.root / '.crib'} globs ({', '.join(hits)}) "
                f"reach into {store} — files there are indexed as {link.project}'s "
                "notes and are excluded from those globs, so nothing is indexed "
                "twice; narrow the globs if you'd rather they said so.",
                file=sys.stderr,
            )
        return hits

    def _check_store_target(self, proj: str, link: CribLink, store: Path) -> None:
        """Refuse (before anything moves) a `store:` adopt can't carry out:
        already adopted elsewhere, a store path that is a file, or a pillar dir
        there that already holds notes."""
        from .watch import PILLAR_SEGMENTS

        pp = self.project_paths(proj)
        if pp.in_repo:
            if pp.store_root == store:
                return  # idempotent: already here
            raise CribUserError(
                f"{proj} is already adopted into {pp.store_root} — `crib project "
                f"release {proj}` first, then adopt here (a project's notes live "
                "in exactly one place)"
            )
        if store.exists() and not store.is_dir():
            # `.crib` is itself a FILE at the repo root, so `store: .crib/store`
            # (an inviting-looking spelling) can never be created — say that here
            # rather than surfacing a bare NotADirectoryError from mkdir.
            raise CribUserError(
                f"`store: {link.store}` is not a directory ({store} exists as a "
                "file) — point it at a directory path, e.g. `store: .crib-store`"
            )
        for seg in (s for s in PILLAR_SEGMENTS if s not in pp.mappings):
            dest = store / seg
            if any(dest.rglob("*.md")) if dest.is_dir() else False:
                raise CribUserError(
                    f"{dest} already holds notes — refusing to merge two note "
                    "trees. Move them aside (or pick a different `store:`) and "
                    "re-run"
                )

    async def project_adopt(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """Move a project's notes (and their version ring) INTO the repo, at the
        dir its `.crib` declares as `store:`.

        The repo's git then owns those notes — `crib memory sync` and friends
        refuse for an adopted project, because committing them twice is how two
        histories of one file appear. The stub `projects/<name>/.cribproject`
        records the store as a portable `$LOCATION` token so the daemon can find
        it with no cwd near the repo; the derived index tiers do NOT move.
        Idempotent: adopting an already-adopted project at the same store is a
        no-op."""
        self._refuse_residency_when_confined("project_adopt")
        link = CribLink.find(cwd or Path.cwd())
        if link is None or link.root is None:
            raise CribUserError(
                "no `.crib` at or above this directory — an adopt needs the repo "
                "that will carry the notes (add a `.crib` with `project:` and "
                "`store:`, or run `crib project setup` first)"
            )
        proj = check_project_name(project or link.project)
        self._require_write(proj, "project_adopt")
        if project and link.project != proj:
            raise CribUserError(
                f"the `.crib` at {link.root} names project {link.project!r}, not "
                f"{proj!r} — adopt is about THIS repo's project"
            )
        # The repo's facet mappings first (recorded in the stub), and every
        # mapped pillar's waiting items moved into its mapping.
        await self._sync_mappings(proj, link)
        # every refusal the store move can make, BEFORE a mapped facet moves:
        # a refused adopt changes nothing
        if (store := link.store_dir) is not None:
            self._check_store_target(proj, link, store)
        mapped = await self._adopt_mapped(proj, link.root)
        store = link.store_dir
        if store is None and (mapped or self.project_paths(proj).mappings):
            return {"project": proj, "changed": bool(mapped), "mapped": mapped}
        if store is None:
            raise CribUserError(
                f"{link.root / '.crib'} declares no `store:` — add e.g. "
                "`store: .crib/store` (repo-root-relative) to say where in this "
                "repo the notes should live"
            )
        pp = self.project_paths(proj)
        if pp.in_repo:
            if pp.store_root == store:
                return {
                    "project": proj,
                    "store": str(store),
                    "changed": False,
                    "notes_moved": 0,
                    "versions_moved": 0,
                    "store_root": pp.store_token,
                    "message": f"{proj} already lives in {store}",
                    **({"mapped": mapped} if mapped else {}),
                }
            raise CribUserError(
                f"{proj} is already adopted into {pp.store_root} — `crib project "
                f"release {proj}` first, then adopt here (a project's notes live "
                "in exactly one place)"
            )
        if store.exists() and not store.is_dir():
            # `.crib` is itself a FILE at the repo root, so `store: .crib/store`
            # (an inviting-looking spelling) can never be created — say that here
            # rather than surfacing a bare NotADirectoryError from mkdir.
            raise CribUserError(
                f"`store: {link.store}` is not a directory ({store} exists as a "
                "file) — point it at a directory path, e.g. `store: .crib-store`"
            )
        from .watch import PILLAR_SEGMENTS

        # a mapped facet lives at its mapping: the store move leaves it alone
        segments = [s for s in PILLAR_SEGMENTS if s not in pp.mappings]
        for seg in segments:
            dest = store / seg
            if any(dest.rglob("*.md")) if dest.is_dir() else False:
                raise CribUserError(
                    f"{dest} already holds notes — refusing to merge two note "
                    "trees. Move them aside (or pick a different `store:`) and "
                    "re-run"
                )
        ring_ids = [
            nid
            for seg in segments
            if (src := pp.home_dir(seg)).is_dir()
            for nid in self._note_ring_ids(proj, src)
        ]
        store.mkdir(parents=True, exist_ok=True)
        # every unmapped pillar sibling travels together, all or nothing
        notes_moved = self._move_files(
            [pair for seg in segments
             for pair in self._tree_pairs(pp.home_dir(seg), store / seg)],
            f"{proj}'s items into {store}")
        for seg in segments:
            with contextlib.suppress(OSError):
                pp.home_dir(seg).rmdir()  # only if the move emptied it
        versions_moved = self._move_ring(
            ring_ids, self.paths.versions_dir, store / ".versions"
        )
        # The ring is DERIVED history, not authored notes: the repo carries the
        # notes, crib carries their undo stack.
        (store / ".gitignore").write_text(self._STORE_GITIGNORE)
        # Now that the notes are in the repo, the repo's own globs can see them —
        # they don't (the store is excluded everywhere), but say so at the moment
        # it became true rather than leaving it to be discovered.
        self._warn_store_glob_overlap(link, store)
        pcfg = ProjectConfig.load(pp.config_file, proj)
        pcfg.store_root = portable_path(store, self.config.locations)
        pcfg.save(pp.config_file)
        self.project_paths.invalidate(proj)
        self._rewatch(proj)  # live now, not at the next daemon start
        rec = await self.reindex(project=proj)
        return {
            "project": proj,
            "store": str(store),
            "changed": True,
            "store_root": pcfg.store_root,
            "notes_moved": notes_moved,
            "versions_moved": versions_moved,
            "reconciled": rec,
            **({"mapped": mapped} if mapped else {}),
        }

    async def project_release(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """The inverse of `project_adopt`: move an in-repo project's notes (and
        ring) back into the global store and clear the stub's `store_root`. Use it
        when the repo is going away, or when the notes should stop travelling with
        it. Idempotent: releasing an already-global project is a no-op."""
        self._refuse_residency_when_confined("project_release")
        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "project_release")
        mapped, kept = self._release_mapped(proj)
        extra = {**({"mapped": mapped} if mapped else {}),
                 **({"kept": kept} if kept else {})}
        pp = self.project_paths(proj)
        if not pp.in_repo and mapped:
            await self.reindex(project=proj)
            return {"project": proj, "changed": True, **extra,
                    "message": "mapped facets moved back; remove their `facets:` "
                    "entries from the repo's .crib, or the next index maps them again"}
        if not pp.in_repo:
            return {
                "project": proj,
                "changed": False,
                "notes_moved": 0,
                "versions_moved": 0,
                **extra,
                "message": f"{proj} already lives in the global store",
            }
        pp.require()  # can't move notes that aren't on this machine
        store = pp.store_root
        assert store is not None  # in_repo ⇒ store_root set
        from .watch import PILLAR_SEGMENTS

        gdir = self.paths.project_dir(proj)
        for seg in PILLAR_SEGMENTS:
            dest = gdir / seg
            if any(dest.rglob("*.md")) if dest.is_dir() else False:
                raise CribUserError(
                    f"{dest} already holds notes — refusing to merge two note "
                    "trees. Move them aside and re-run"
                )
        ring_ids = [
            nid
            for seg in PILLAR_SEGMENTS
            if (src := pp.home_dir(seg)).is_dir()
            for nid in self._note_ring_ids(proj, src)
        ]
        notes_moved = self._move_files(
            [pair for seg in PILLAR_SEGMENTS
             for pair in self._tree_pairs(pp.home_dir(seg), gdir / seg)],
            f"{proj}'s items back to {gdir}")
        versions_moved = self._move_ring(
            ring_ids, pp.versions_dir, self.paths.versions_dir
        )
        gi = store / ".gitignore"
        if gi.is_file() and gi.read_text() == self._STORE_GITIGNORE:
            gi.unlink()  # ours, and now describing nothing
        for d in (
            *(pp.home_dir(seg) for seg in PILLAR_SEGMENTS),
            pp.versions_dir,
            store,
        ):
            with contextlib.suppress(OSError):
                d.rmdir()  # each only if the move emptied it
        pcfg = ProjectConfig.load(pp.config_file, proj)
        pcfg.store_root = None
        pcfg.save(pp.config_file)
        self.project_paths.invalidate(proj)
        self._rewatch(proj)
        rec = await self.reindex(project=proj)
        return {
            "project": proj,
            "changed": True,
            "store": str(store),
            "notes_moved": notes_moved,
            "versions_moved": versions_moved,
            "reconciled": rec,
            **extra,
        }

    # ── project lifecycle: create / delete / rename (docs/surface.md) ─────────
    # Birth is a decision moment now: create is the RESIDENCY DOORWAY (declare
    # the repo store at birth instead of adopting retroactively) and records a
    # birth manifest, so a namespace's origin stays auditable once stores cross
    # machines. Write policy unchanged: writes still create implicitly — create
    # is an optional richer doorway, never a gate.

    @staticmethod
    def _stamp_manifest(pcfg: ProjectConfig) -> None:
        """Fill an absent birth manifest — once and only once (a re-create never
        rewrites a project's birth record)."""
        if pcfg.created is None:
            pcfg.created = datetime.date.today().isoformat()
        if pcfg.host is None:
            pcfg.host = claudemem.hostslug()

    async def project_create(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        store: str | None = None,
        transient: bool = False,
        expires: str | None = None,
    ) -> dict[str, Any]:
        """Explicitly create a project: pillar skeleton + birth manifest
        (`created`/`host` in `.cribproject`).

        With `store=<repo-relative path>` (and `project_path=<the repo dir>`) it
        is the RESIDENCY DOORWAY: writes the repo `.crib` (`project:` +
        `store:`) and the machine stub so a project is born in-repo — the
        at-birth form of `project adopt`. It refuses when a non-empty global
        project of that name already exists (moving notes into a repo is
        adopt's job), so it can never be a silent merge.

        Idempotent: an existing project reports `project_created: false` and changes
        nothing. Writes do NOT require this verb — the implicit creation on
        first write stays (an absent manifest just means "born implicitly")."""
        from .watch import PILLAR_SEGMENTS

        def _skeleton(*roots: Path) -> None:
            for root in roots:
                for seg in PILLAR_SEGMENTS:
                    (root / seg).mkdir(parents=True, exist_ok=True)

        if expires is not None and not transient:
            raise CribUserError("expires applies to a transient project: pass transient too")
        if store is not None:
            self._refuse_residency_when_confined("project_create with store=")
        if store is not None and transient:
            raise CribUserError(
                "a transient project can't declare repo residency (store=): it is "
                "discarded whole, and a repo's notes are the repo's"
            )
        if store is not None:
            # Residency: anchored at the CALLER's repo — never the process cwd
            # (the daemon's spawn dir is not a repo anyone meant). Same rule as
            # every other repo-scoped verb.
            if cwd is None:
                raise CribUserError(
                    "declaring residency needs the repo: pass project_path=<the "
                    "repo dir> (a create never falls back to the server's cwd)"
                )
            base = Path(cwd).resolve()
            name = check_project_name(project) if project else None
            link = CribLink.find(base)
            crib_created = False
            if link is None or link.root is None:
                # The link is part of the birth: anchor at the nearest repo
                # marker, else at `base` itself (the `_ensure_crib` rule —
                # never escape to base.parent).
                root = base
                for d in (base, *base.parents):
                    if (
                        (d / ".git").exists()
                        or (d / "pyproject.toml").exists()
                        or (d / "setup.py").exists()
                    ):
                        root = d
                        break
                if name is None:
                    name = check_project_name(root.name.replace(" ", "-"))
                store_decl = store
            else:
                if name is not None and link.project != name:
                    raise CribUserError(
                        f"{base} belongs to project {link.project!r} (its .crib "
                        f"says so), not {name!r} — create is about THIS repo"
                    )
                name = check_project_name(name or link.project)
                if link.store and store != link.store:
                    raise CribUserError(
                        f"{link.root / '.crib'} already declares `store: "
                        f"{link.store}` — edit the .crib by hand to change it"
                    )
                if link.store is None:
                    raise CribUserError(
                        f"{link.root / '.crib'} declares no `store:` — add e.g. "
                        f"`store: {store}` (repo-root-relative), then re-run"
                    )
                root = link.root
                store_decl = link.store
            self._require_write(name, "project_create")
            # The shared bucket never lives inside ONE repo — residency is a
            # repo's own memory, and `default` would silently adopt it into a
            # repo checkout (and into every clone's .crib).
            if name == self.config.default_project:
                raise CribUserError(
                    f"refusing to declare residency for {name!r} — the default "
                    "project is the shared bucket and stays in the global store"
                )
            # Validate the store string BEFORE anything is written anywhere:
            # it is interpolated into the repo's `.crib` (a YAML file), so a
            # newline or any YAML metacharacter would inject keys (reproduced:
            # `store: "a: b"` wrote a broken .crib). Restrict to the safe
            # spelling — letters/digits dot dash underscore slash — which
            # automatically covers absolute/`..`/control characters.
            if not re.fullmatch(r"[A-Za-z0-9._/-]+", store_decl) or not re.search(
                r"[A-Za-z0-9]", store_decl
            ):
                raise CribUserError(
                    f"invalid store path {store_decl!r}: use repo-relative "
                    "letters/digits/./-/_ / only (no YAML metacharacters — it "
                    "lands in the .crib)"
                )
            if root is None or not root.is_dir():  # pragma: no cover — find() roots
                raise CribUserError("cannot resolve a repo dir to hold the store")
            try:
                store_dir = confine(root, store_decl)
            except (CribUserError, ValueError) as e:
                # confine's message already names the offending value
                raise CribUserError(str(e)) from None
            # adopt's guard, generalized: ANY existing file along the store's
            # relative path (like `store: .crib/store` — the inviting spelling
            # inside the `.crib` FILE itself) means this path can never be a
            # directory; say that by name instead of a bare NotADirectoryError.
            blocker: Path | None = None
            cur = root
            for part in store_dir.relative_to(root).parts:
                cur = cur / part
                if cur.exists() and not cur.is_dir():
                    blocker = cur
                    break
            if blocker is not None:
                raise CribUserError(
                    f"`store: {store_decl}` is not a directory ({blocker} exists "
                    "as a file) — point it at a directory path, e.g. "
                    "`store: .crib-store`"
                )
            # A store that IS the repo ("." collapses to root) can never be a
            # crib store: pillar dirs would be created beside the repo's own
            # content, and a later `project delete --force` would walk the
            # repo's every directory. Same refusal for a store containing the
            # checkout's root markers — it is not crib-owned content.
            if store_dir.resolve() == root.resolve():
                raise CribUserError(
                    f"store {store_decl!r} resolves to the repo root — point it "
                    "at a dedicated directory, e.g. `store: .crib-store`"
                )
            if store_dir.is_dir() and (store_dir / ".git").exists():
                raise CribUserError(
                    f"{store_dir} contains a checkout of its own (has .git) — "
                    "it cannot be a crib store"
                )
            pp = self.project_paths(name)
            if pp.in_repo:
                if pp.store_root == store_dir:
                    return {
                        "project": name,
                        "project_created": False,
                        "residency": "repo",
                        "store": str(store_dir),
                        "store_root": pp.store_token,
                        "crib_created": False,
                        "message": f"{name} already lives in {store_dir}",
                    }
                raise CribUserError(
                    f"{name} is already adopted into {pp.store_root} — `crib "
                    f"project release {name}` first, then create here"
                )
            # Non-empty anywhere is a refusal, never a merge: notes already in
            # the repo store → this repo was written for another purpose; notes
            # already in the global store of the same name → ADOPT moves them.
            # Empty pillar dirs are fine (a pre-created skeleton, or the empty
            # tree `project use` mkdirs) — only CONTENT collides.
            for dest in (
                *(store_dir / seg for seg in PILLAR_SEGMENTS),
                *(pp.pillar_dir(seg) for seg in PILLAR_SEGMENTS),
            ):
                if dest.is_dir() and any(dest.rglob("*.md")):
                    hint = (
                        f"\n(the global store of {name!r} already holds notes — "
                        f"run `crib project adopt` to move them into the repo)"
                        if dest.is_relative_to(self.paths.projects_dir)
                        else ""
                    )
                    raise CribUserError(
                        f"{dest} already holds notes — refusing to merge two "
                        "note trees." + hint
                    )
            # ALL refusals passed — only now is anything written. The `.crib`
            # comes last of the checks but first of the writes, so a refused
            # create never leaves a poisoned link in a foreign repo.
            if crib_created is False and (
                link is None or link.root is None or link.store is None
            ):
                (root / ".crib").write_text(
                    "# Created by `crib project create` — ties this repo to a "
                    f"crib project with its store in-repo.\nproject: {name}\n"
                    f"store: {store}\n"
                )
                link2 = CribLink.find(root)
                if link2 is None or link2.root is None:  # pragma: no cover
                    raise CribUserError(f"created .crib at {root} failed to parse")
                link, crib_created = link2, True
                store_dir = link.store_dir
                if store_dir is None:  # pragma: no cover — validated above
                    raise CribUserError("store: failed to resolve")
            store_dir.mkdir(parents=True, exist_ok=True)
            _skeleton(store_dir)
            gi = store_dir / ".gitignore"
            if not gi.exists():  # never overwrite a repo's own ignore file
                gi.write_text(self._STORE_GITIGNORE)
            if self._watcher is not None:  # a mid-session birth stays live-watched
                self._watcher.add_store(name, store_dir)
            for seg in PILLAR_SEGMENTS:  # the (now-empty) global pillar dirs
                with contextlib.suppress(OSError):
                    pp.pillar_dir(seg).rmdir()
            pcfg = ProjectConfig.load(pp.config_file, name)
            pcfg.store_root = portable_path(store_dir, self.config.locations)
            self._stamp_manifest(pcfg)
            pcfg.save(pp.config_file)
            self.project_paths.invalidate(name)
            return {
                "project": name,
                "project_created": True,
                "residency": "repo",
                "store": str(store_dir),
                "store_root": pcfg.store_root,
                "crib_created": crib_created,
                "message": (
                    f"{name} born in-repo at {store_dir} — its pillar stores "
                    "travel with this repo (commit them); the derived index "
                    "tiers stay machine-local"
                ),
            }
        # Global birth: an explicit name is the point of an explicit create.
        if not project:
            raise CribUserError(
                "project_create: pass project=<name> for a global project "
                "(residency is declared with store=<repo-relative path>)"
            )
        name = check_project_name(project)
        if not self.paths.project_dir(name).exists():
            self._require_write(name, "project_create")
        else:
            return {
                "project": name,
                "project_created": False,
                "residency": "global",
                "message": f"{name} already exists (implicit birth on first "
                "write, or a previous create) — nothing changed",
            }
        from . import expiry

        until = expiry.parse(expires) if expires else None
        pdir = self.paths.project_dir(name)
        pdir.mkdir(parents=True, exist_ok=True)
        if transient:
            # never in the git memory sync: git skips everything under here
            (pdir / ".gitignore").write_text("*\n")
        _skeleton(pdir)
        pcfg = ProjectConfig.load(pdir / ".cribproject", name)
        self._stamp_manifest(pcfg)
        if transient:
            pcfg.transient, pcfg.expires = True, until
        pcfg.save(pdir / ".cribproject")
        self.project_paths.invalidate(name)
        if transient:  # scheduled now; the watcher would see the stub too
            with contextlib.suppress(Exception):  # never fails the create
                await self._on_stub_change(name)
        return {
            "project": name,
            "project_created": True,
            "residency": "global",
            **({"transient": True} if transient else {}),
            **({"expires": until} if until else {}),
            "message": (
                f"{name} created with an empty pillar skeleton + birth manifest"
                + (" (transient" + (f", expires {until}" if until else "") + ")"
                   if transient else "")
            ),
        }

    def _discardable(self, project: str) -> bool:
        """A transient project THIS machine made, so it may be deleted without
        .trash (and on schedule): its stub says transient, its directory still
        carries the `*` .gitignore written at birth, and its stub names this host.
        A stub alone could have arrived by git sync, a hand edit or a merge."""
        try:
            pp = self.project_paths(project)
            pcfg = ProjectConfig.load(pp.config_file, project)
            ignore = (pp.project_dir / ".gitignore").read_text().strip()
        except Exception:  # noqa: BLE001 — unreadable: not provably ours
            return False
        return bool(pcfg.transient) and ignore == "*" and pcfg.host == claudemem.hostslug()

    def _expiry_at(self, project: str) -> float | None:
        """When `project` is due for its scheduled delete (epoch seconds), read
        from its stub, freshly (the cached paths are dropped first, so a change
        no watcher event reported is still seen): a discardable transient with
        an `expires`; else None."""
        from . import expiry

        self.project_paths.invalidate(project)
        try:
            pp = self.project_paths(project)
        except Exception:  # noqa: BLE001 — an unreadable stub is not ours to delete
            return None
        if not (pp.transient and pp.expires) or not self._discardable(project):
            return None
        at = expiry.when(pp.expires)
        return at.timestamp() if at is not None else None

    def _next_delete(self) -> dict[str, Any]:
        """The sweeper's queue for `status`: the soonest scheduled delete
        (project, when, in how long), and how many are scheduled; empty when
        none is."""
        nxt = self._expiry.expiry_next()
        if nxt is None:
            return {"scheduled": 0}
        project, at = nxt
        when = datetime.datetime.fromtimestamp(at, datetime.UTC)
        return {
            "project": project,
            "at": when.isoformat(timespec="seconds"),
            "in_s": round(max(0.0, at - time.time()), 1),
            "scheduled": len(self._expiry),
        }

    def _sync_expiry_all(self) -> None:
        """Rebuild the queue from every stub (the sweeper's start, and the
        watch catch-up while events aren't arriving)."""
        rows = {n: at for n in self.projects() if (at := self._expiry_at(n)) is not None}
        self._expiry.expiry_replace(rows)

    async def _on_stub_change(self, project: str) -> None:
        """A stub was created, rewritten or deleted: re-read its expiry and wake
        the sweeper to wait on the (possibly new) soonest one."""
        self._expiry.expiry_set(project, self._expiry_at(project))
        if self._expiry_wake is not None:
            self._expiry_wake.set()

    async def _transient_sweeper(self, retry_s: float = 3600.0,
                                 max_wait_s: float = 3600.0) -> None:
        """The daemon's scheduled deletes of expired transient projects: wait
        until the soonest expiry, delete what is due, repeat. A stub change
        wakes the wait. Each wait is capped at `max_wait_s`: the loop's clock
        doesn't advance while a laptop sleeps and the expiry is wall-clock, and
        a stub change the watcher missed is bounded too; a capped wake only
        re-reads the queue, it scans nothing. Each due project's stub is
        re-read first, so an extension made anywhere is honoured; a failed
        delete is retried after `retry_s`, and a failed pass (a store error)
        backs off and carries on. Runs only alongside the watchers (the daemon
        starts both); not in confined mode (a bundle's lifetime is the
        caller's, and its overlay is discarded with it)."""
        if self.paths.root is not None:
            return
        self._expiry_wake = wake = asyncio.Event()
        self._sync_expiry_all()
        failed = False
        while True:
            wake.clear()  # before reading the queue: a change after this wakes us
            try:
                timeout = await self._sweep_due(retry_s, max_wait_s)
                failed = False
            except Exception as e:  # noqa: BLE001 — the sweeper never dies
                if not failed:  # once per run of failures
                    print(f"[crib] scheduled-delete pass failed: {e}", file=sys.stderr)
                failed = True
                timeout = min(60.0, max_wait_s)
            if timeout == 0.0 and not wake.is_set():
                continue  # something came due while we deleted
            try:
                await asyncio.wait_for(wake.wait(), timeout)
            except TimeoutError:
                pass

    async def _sweep_due(self, retry_s: float, max_wait_s: float) -> float:
        """One pass: delete every due project; how long to wait for the next."""
        now = time.time()
        for name in self._expiry.expiry_due(now):
            at = self._expiry_at(name)
            if at is None or at > now:  # extended, or no longer transient
                self._expiry.expiry_set(name, at)
                continue
            try:
                await self.project_delete(project=name, force=True)
                self._expiry.expiry_set(name, None)
            except Exception as e:  # noqa: BLE001 — one project never stops the sweep
                self._expiry.expiry_set(name, now + retry_s)
                if name not in self._sweep_warned:  # once per project
                    self._sweep_warned.add(name)
                    print(f"[crib] transient {name!r} not deleted yet: {e}",
                          file=sys.stderr)
        nxt = self._expiry.expiry_next()
        if nxt is None:
            return max_wait_s
        return min(max(0.0, nxt[1] - time.time()), max_wait_s)

    def _pillar_note_count(self, pp: ProjectPaths) -> int:
        """*.md count across every pillar of a project (delete/rename reports)."""
        from .watch import PILLAR_SEGMENTS

        return sum(
            sum(1 for _ in pp.pillar_dir(seg).rglob("*.md"))
            if pp.pillar_dir(seg).is_dir()
            else 0
            for seg in PILLAR_SEGMENTS
        )

    def _drop_index_state(
        self, proj: str, *, drop_sources: bool = True, drop_bindings: bool = True
    ) -> tuple[int, list[str]]:
        """Delete/rename shared cleanup: drop EVERY chunk of `proj` (one
        project-keyed pass over all pillars + `sources/` docs), the derived
        retrieval caches, the code resident cache/epoch, and any queued
        describes. FLAGS (rename keeps what travels with the tree):
        - `drop_sources` — the in-situ doc registry (doc-sources.json). DELETE
          drops it (the registry names absolute repo paths; the namespace is
          gone). RENAME must KEEP it (the file moves with the project tree;
          its entries key on repo paths, not the project name) — wiping it
          silently lost every `sources/` doc in the first rename pass.
        - `drop_bindings` — mirror bindings. DELETE drops them. RENAME must
          REBIND them (MemoryBindings.rebind) — dropping unbound the harness
          mirror for good.

        Returns (chunks removed, mirror roots dropped/rebound). The
        symbol_index is NOT touched here — it travels with the project tree
        (delete removes the tree; rename moves it)."""
        chunks = list(self.store.get_meta({"project": proj}))
        items = list(self.store.items({"project": proj}))
        if chunks or items:
            self.store.apply([], chunks, {}, None, items)
        self.index.invalidate_caches(proj)
        if drop_sources:
            reg = self._source_roots(proj)
            for prefix in list(reg.all()):
                reg.remove(prefix)
        mirrors_dropped = (
            self.memory_bindings.drop_project(proj) if drop_bindings else []
        )
        self.code.forget(proj)
        self._bump_code_epoch(proj)
        if self._describe_q is not None:
            self._describe_q.drop_project(proj)
        return len(chunks), mirrors_dropped

    async def project_delete(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Fenced removal of a project namespace: its chunks, derived caches,
        code index state, mirror bindings — and the machine-local tree itself,
        MOVED to `.trash/` (one-level undo, the version ring's spirit) rather
        than rm -rf'd.

        THE INVARIANT (user-set 2026-10-31): delete NEVER removes anything
        from a user repo. For an in-repo project, committed notes, the store's
        `.versions` ring, the store `.gitignore` and the repo's `.crib` all
        STAY — crib removes only its own state (index entries, caches, the
        machine-local tree). `force` is accepted for surface compatibility
        and gates nothing.

        FENCES, all loud:
        - `project=` is required — deletion never resolves a default
          (an accidental `delete` with no selector must not guess).
        - the default project is refused: a shared bucket has no owner to
          consent (use `project_forget` for its index only).
        - a running code sweep or background reconcile is refused (cancel/wait
          first — racing one deletes from under it).

        Both version rings survive: the global ring (keyed by note id) stays,
        and an in-repo ring lives in a store delete never touches. To
        actually remove notes that live in a repo, `project release` them
        first (then delete — or edit the repo yourself)."""
        if not project:
            raise CribUserError(
                "project_delete: pass project=<name> — deletion never resolves "
                "the default project"
            )
        proj = check_project_name(project)
        self._require_write(proj, "project_delete")
        del cwd  # deliberately unused: the selector above is the whole answer
        plan = self._delete_plan(proj, force)
        if not plan["exists_anywhere"]:
            return {
                "project": proj,
                "deleted": False,
                "message": "nothing to delete — no such project on this machine",
            }
        ring_ids = plan["ring_ids"]
        trash: str | None = None
        # THE INVARIANT: a user repo is never written-removed by delete. For
        # an in-repo project the store (committed notes, their .versions ring,
        # crib's .gitignore, even the .crib itself) stays exactly as it is —
        # delete removes crib's OWN state only (see _delete_plan).
        # The destructive phase holds the project's code lock: a watcher save
        # writing `projects/<name>/symbol_index` mid-move would resurrect a
        # phantom tree under our feet.
        with self.code.lock(proj):
            # Watchers forget FIRST: a delete/move event racing an unschedule
            # is harmless (decode→index_file no-ops), but a kept root re-creates
            # the namespace on the next save. (This stops crib WATCHING the
            # repo — it removes nothing from it.)
            if self._code_watcher is not None:
                self._code_watcher.forget_project(proj)
            if (
                plan["in_repo"]
                and plan["store_available"]
                and self._watcher is not None
            ):
                self._watcher.forget_store(plan["store_root"])
            # The global tree (machine-local stub + derived caches) travels to
            # the trash — it is shared-git/data-root state, undo for free.
            # The user repo's store is deliberately NOT touched here.
            if plan["tree_exists"] and self._discardable(proj):
                # a transient project is discarded whole: no undo copy
                shutil.rmtree(self.paths.project_dir(proj))
            elif plan["tree_exists"]:
                tdir = self.paths.trash_dir
                tdir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                # proj is a VALIDATED name (check_project_name at the gate:
                # one [A-Za-z0-9._-] segment, never a path), so this join
                # cannot traverse — the rule is syntactic, not semantic here.
                # pi-lens-ignore: python-path-traversal
                dst = tdir / f"{proj}-{stamp}"
                # create/delete/create/delete within one second collides on
                # the timestamp — suffix on and keep going, never refuse
                dst = (
                    tdir / f"{proj}-{stamp}-{os.urandom(2).hex()}"
                    if dst.exists()
                    else dst
                )
                self.paths.project_dir(proj).rename(dst)
                trash = str(dst)
        chunks_removed, mirrors_dropped = self._drop_index_state(proj)
        # a second pass is deliberately cheap: chunks a racing sweep re-added
        # mid-delete (hash-gated) go with it too
        self._drop_index_state(proj)
        self.project_paths.invalidate(proj)
        # the live mirror holds its start-time _watched snapshot — a harness
        # edit would otherwise re-sync into the deleted namespace
        if self._mirror is not None:
            self._mirror.refresh()
        return {
            "project": proj,
            "deleted": True,
            "notes_removed": plan["notes_count"],
            "chunks_removed": chunks_removed,
            # BOTH rings survive now: the global ring stays, and an in-repo
            # ring lives in a store delete never touches
            "ring_entries_kept": len(ring_ids),
            "mirror_bindings_dropped": len(mirrors_dropped),
            "trash": trash,
            # stated for the surface: the invariant means this is ALWAYS false
            "store_deleted": False,
            "store": plan["store_token"],
            "message": (
                f"{proj} deleted ({plan['notes_count']} crib-index entries, "
                f"{chunks_removed} chunks)"
                + (f"; machine-local tree kept at {trash}" if trash else "")
                + (
                    "; notes live in a repo and were NOT touched: they remain "
                    f"at {plan['store_token']} — to also remove them there, "
                    "`crib project release` first (or edit the repo yourself)"
                    if plan["in_repo"]
                    else ""
                )
                + (
                    "; its repo .crib still names it — a write from that "
                    "checkout will recreate the namespace (run `crib project "
                    "release <name>` first to move notes back, or drop the "
                    ".crib `store:` line)"
                    if plan["in_repo"]
                    else ""
                )
            ),
        }

    def _delete_plan(self, proj: str, force: bool) -> dict[str, Any]:
        """The fences + preview for `project_delete` — the one place the fences
        are written, used both by the verb and by the MCP surface's pre-confirm
        check (the client must be told what it is agreeing to BEFORE the
        elicitation, and a fence refusal must not cost a round-trip the user
        confirms into).

        THE INVARIANT (user-set 2026-10-31): delete NEVER removes anything
        from a user repo. Whatever a store's location, only crib-owned state
        is removed — index entries (the vector store), local derived caches, the global
        tree to `.trash/`, mirror bindings. The user's repo
        (committed notes, `.crib`, store dir) is untouched, so `force` no
        longer gates anything here either; it is accepted for surface
        compatibility and ignored."""
        from .watch import PILLAR_SEGMENTS

        if proj is None:
            raise CribUserError(
                "project_delete: pass project=<name> — deletion never resolves "
                "the default project"
            )
        if proj == self.config.default_project:
            raise CribUserError(
                f"refusing to delete the default project {proj!r} — the shared "
                "bucket has no owner to consent; use `project_forget` to clear "
                "only its index"
            )
        if proj in self.code.sweeps or proj in self.code_jobs:
            raise CribUserError(
                f"a code-index sweep is running for {proj!r} — project_cancel "
                "or project_wait it first"
            )
        if self._reconcile_remaining is not None:
            # the startup/background reconcile walks every project; a delete
            # racing its per-project reindex leaves the sweep re-adding chunks
            # (and, mid-tree, reading dirs that are moving away)
            raise CribUserError(
                "a background reconcile sweep is running — wait for it to "
                "finish (see `crib status`) and retry"
            )
        pp = self.project_paths(proj)
        gdir = self.paths.project_dir(proj)
        chunks = list(self.store.get_meta({"project": proj}))
        mirrors = [b for b in self.memory_bindings.all() if b.get("project") == proj]
        tree_exists = gdir.exists()
        return {
            "exists_anywhere": tree_exists or pp.in_repo or chunks or mirrors,
            "tree_exists": tree_exists,
            "notes_count": self._pillar_note_count(pp)
            if tree_exists or (pp.in_repo and pp.available)
            else 0,
            "chunks_count": len(chunks),
            "mirrors_count": len(mirrors),
            "ring_ids": [
                nid
                for seg in PILLAR_SEGMENTS
                if (srcd := pp.pillar_dir(seg)).is_dir()
                for nid in self._note_ring_ids(proj, srcd)
            ],
            "in_repo": pp.in_repo,
            "store_available": pp.in_repo and pp.available,
            # the invariant, stated in the data: crib never removes repo content
            "will_remove_store": False,
            "store_root": pp.store_root,
            "store_token": pp.store_token,
        }

    async def project_rename(
        self,
        project: str | None = None,
        to: str | None = None,
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        """Rename a project namespace: `projects/<old>` → `projects/<new>`, with
        the identity churn made explicit rather than discovered.

        What travels: the pillar tree (incl. claude-memory mirrors), the machine
        stub, the symbol_index (its entries key on repo paths, not the project
        name), and the global version ring — note ids live in frontmatter and
        survive untouched. What CHURNS: every chunk id (`chunk_id` hashes the
        project name), so the verb deletes the old chunks and reindexes under
        the new name — a full re-embed of the project, the known cost of a rare
        verb. Note files lacking `id:` (their identity was the derived fallback,
        which embeds the project name) are STAMPED with the pre-rename derived
        id first, so their ring history and cross-references stay resolvable.

        Fences: explicit `project=` (never the default project), a target name
        that doesn't exist, the default project pinned (like delete), and an
        in-repo store that isn't on this machine. Other projects' `.crib`
        `refs:` naming the old name are REPORTED, not edited (they live in
        foreign repos — fix each by hand or re-run its setup)."""
        from .watch import PILLAR_SEGMENTS

        if not project:
            raise CribUserError(
                "project_rename: pass project=<name> — renaming never resolves "
                "the default project"
            )
        if not to:
            raise CribUserError("project_rename: pass to=<new name>")
        old = check_project_name(project)
        del cwd  # deliberately unused, same rule as delete
        new = check_project_name(to)
        self._require_write(old, "project_rename")
        self._require_write(new, "project_rename (to)")
        if old == new:
            raise CribUserError(f"rename to the same name ({old!r}) does nothing")
        if old == self.config.default_project or new == self.config.default_project:
            raise CribUserError(
                "the default project name is pinned — rename another project, "
                "or change [config] default_project first"
            )
        if self.paths.project_dir(new).exists():
            raise CribUserError(
                f"a project named {new!r} already exists — refusing to merge "
                "two namespaces (delete the empty one first)"
            )
        if old in self.code.sweeps or old in self.code_jobs:
            raise CribUserError(
                f"a code-index sweep is running for {old!r} — project_cancel "
                "or project_wait it first"
            )
        if self._reconcile_remaining is not None:
            raise CribUserError(
                "a background reconcile sweep is running — wait for it to "
                "finish (see `crib status`) and retry"
            )
        pp = self.project_paths(old)
        gdir = self.paths.project_dir(old)
        if not gdir.exists() and not pp.in_repo:
            raise CribUserError(f"no such project: {old!r}")
        if pp.in_repo and not pp.available:
            raise CribUserError(
                f"{old} keeps notes in a repo at {pp.store_token}, which is not "
                "on this machine — clone it (or `project release`) first"
            )
        # Stamp id-less notes with their CURRENT derived id before the move: the
        # derivation embeds the project name, so post-rename they would silently
        # re-derive to different ids — their ring history unreachable. Falsy
        # `id:` values (empty/null in a hand-edited header) are OVERWRITTEN, not
        # kept; a derivation that collides with an id another file already owns
        # is SKIPPED and reported (stamping it would forge a duplicate id — the
        # honest outcome is an un-stamped note whose ring entry orphans, same
        # as pre-rename).
        # One walk: real frontmatter ids own their identity (seen_ids); idless
        # notes are candidates for stamping. (_note_ring_ids DERIVES fallbacks
        # for idless files — seeding seen_ids with those would make every
        # stamp attempt look like a collision.)
        seen_ids: set[str] = set()
        idless: list[tuple[Path, str]] = []  # (file, pillar-relative relpath)
        for seg in PILLAR_SEGMENTS:
            root = pp.pillar_dir(seg)
            if not root.is_dir():
                continue
            for p in sorted(root.rglob("*.md")):
                try:
                    raw = p.read_text()
                except OSError:
                    continue
                if nid := notes.scan_id(raw):
                    # `id: null`/`~` scan as the literal strings "null"/"~" —
                    # the canonical id (fm.get("id") or derived) treats those
                    # as ABSENT, so they are stamp candidates, not owners
                    if nid.lower() in ("null", "~", "none"):
                        idless.append((p, str(p.relative_to(root))))
                    else:
                        seen_ids.add(nid)
                else:
                    idless.append((p, str(p.relative_to(root))))
        stamped = 0
        stamp_collisions = 0
        for p, rel in sorted(idless):
            try:
                note = notes.load(p)
            except NoteParseError:
                continue
            derived = derived_ulid(old, rel)
            if derived in seen_ids:
                stamp_collisions += 1
                continue
            seen_ids.add(derived)
            note.frontmatter["id"] = derived  # overwrites a falsy `id:` too
            notes.save_atomic(note)  # identity stamp, not a revision
            stamped += 1
        ring_ids = [
            nid
            for seg in PILLAR_SEGMENTS
            if (srcd := pp.pillar_dir(seg)).is_dir()
            for nid in self._note_ring_ids(old, srcd)
        ]
        # Drop what churns; KEEP what travels. The doc-sources registry moves
        # with the tree (its entries key on repo paths) — wiping it would
        # silently lose every `sources/` doc; mirror bindings are REBOUND
        # below, not dropped (dropping unbound the harness mirror for good).
        chunks_removed, _ = self._drop_index_state(
            old, drop_sources=False, drop_bindings=False
        )
        mirror_bound = self.memory_bindings.rebind(old, new)
        # The destructive phase holds the project's code lock (a watcher save
        # writing symbol_index mid-move would resurrect a phantom tree).
        with self.code.lock(old):
            # Watchers forget FIRST (a kept root re-creates the namespace).
            if self._code_watcher is not None:
                self._code_watcher.forget_project(old)
            if self._watcher is not None and pp.store_root is not None:
                self._watcher.forget_store(pp.store_root)
            if not gdir.exists():  # pragma: no cover — in_repo requires the stub
                raise CribUserError(
                    f"no project tree for {old!r} on this machine — cannot rename"
                )
            gdir.rename(self.paths.project_dir(new))
        # a racing sweep's re-added chunks go too (cheap post-move pass)
        self._drop_index_state(old, drop_sources=False, drop_bindings=False)
        self.project_paths.invalidate(old)
        self.project_paths.invalidate(new)
        # the live mirror holds its start-time _watched snapshot — a harness
        # edit would otherwise re-sync into the OLD name after a rename
        if self._mirror is not None:
            self._mirror.refresh()
        pcfg = ProjectConfig.load(self.paths.project_dir(new) / ".cribproject", new)
        pcfg.name = new
        pcfg.save(self.paths.project_dir(new) / ".cribproject")
        # NO manifest stamp here: a rename never fakes a birth record — an
        # implicitly-born project stays implicitly-born under its new name.
        # THIS project's own repo `.crib` still says `project: <old>` — every
        # cwd-resolved read in that repo would resolve to the (now empty)
        # old namespace, and implicit creation would resurrect it. Rewrite
        # that one line — it is THIS project's repo, not a foreign one.
        crib_needs_fix: str | None = None
        crib_rewritten: str | None = None
        own_root = CribLink.find(pp.store_root) if pp.store_root is not None else None
        if own_root is None or own_root.root is None:
            from .codeindex import SymbolIndex

            si_root = SymbolIndex(self.paths.project_dir(new)).source_root()
            own_root = CribLink.find(si_root) if si_root is not None else None
        if (
            own_root is not None
            and own_root.root is not None
            and own_root.project == old
        ):
            crib_file = own_root.root / ".crib"
            text = crib_file.read_text()
            lines, rewritten = [], False
            for ln in text.splitlines(keepends=True):
                if ln.strip() == f"project: {old}":
                    lines.append(f"project: {new}\n")
                    rewritten = True
                else:
                    lines.append(ln)
            if rewritten:
                crib_file.write_text("".join(lines))
                crib_rewritten = str(crib_file)
            else:
                # a hand-spelled variant we won't guess at — report it
                crib_needs_fix = str(crib_file)
        # Re-point the live watchers under the new name — INCLUDING the in-repo
        # store's pillar tree (a rename is exactly when it would silently go
        # unwatched until the next daemon start otherwise).
        if self._code_watcher is not None:
            from .codeindex import SymbolIndex

            if (
                root := SymbolIndex(self.paths.project_dir(new)).source_root()
            ) is not None and root.is_dir():
                self._code_watcher.watch_root(new, root)
        if self._watcher is not None and pp.store_root is not None:
            self._watcher.add_store(new, pp.store_root)
        rec = await self.reindex(project=new)
        # In-situ `sources/…` docs are not part of the pillar walk reindex ran;
        # their registry moved intact, so this re-registers/indexes under the
        # new name (best-effort: a repo gone from disk just has no docs).
        insitu_docs = 0
        try:
            insitu_docs = int(
                (await self.index_docs_insitu(project=new)).get("changed", 0)
            )
        except Exception as e:  # noqa: BLE001 — no repo root / no docs
            print(
                f"[crib] rename: in-situ doc reindex skipped for {new}: {e}",
                file=sys.stderr,
            )
        refs_affected = [
            {
                "referrer": p,
                "target": r.get("project"),
                "root": str(r["root"]) if r.get("root") else None,
            }
            for p in self.projects()
            if p != new
            for r in self._project_refs(p)
            if r.get("project") == old
        ]
        for p in (old, new):  # a transient's schedule moves with its stub
            with contextlib.suppress(Exception):
                await self._on_stub_change(p)
        return {
            "project": new,
            "from": old,
            "renamed": True,
            "id_less_notes_stamped": stamped,
            "id_less_stamp_collisions": stamp_collisions,
            "chunks_rebuilt": chunks_removed,
            "ring_entries_carried": len(ring_ids),
            "mirror_bindings_moved": mirror_bound,
            "insitu_docs_reindexed": insitu_docs,
            "crib_rewritten": crib_rewritten,
            "crib_needs_fix": crib_needs_fix,
            "refs_affected": refs_affected,
            "reindex": rec,
            "message": (
                f"{old} → {new}: {stamped} id-less note(s) stamped, "
                f"{chunks_removed} chunk(s) re-embedded, "
                f"{len(ring_ids)} ring entry/entries carried"
                + (f"; {insitu_docs} in-situ doc(s) re-indexed" if insitu_docs else "")
                + (
                    f"; own .crib rewritten ({crib_rewritten})"
                    if crib_rewritten
                    else ""
                )
                + (
                    f"; .crib at {crib_needs_fix} still says project: {old} "
                    "(hand-edit line)"
                    if crib_needs_fix
                    else ""
                )
                + (
                    "; cross-project refs name the old name: "
                    + ", ".join(sorted({e["referrer"] for e in refs_affected}))
                    + " — update their repos' .crib"
                    if refs_affected
                    else ""
                )
            ),
        }

    # ── layout migration: facet subdirs → sibling pillar stores ────────────────
    # Pre-split layouts kept facet notes INSIDE the notes tree (`notes/design/`,
    # `notes/plans/`, `notes/code-learnings/`). The migration moves them to the
    # sibling pillar dirs and requalifies facet-note citations. It is idempotent
    # and runs automatically from every full reindex (the sweep IS the migration,
    # like the chunk-schema story) — which is also what heals old-layout files a
    # lagging, not-yet-upgraded machine pushes into the synced data repo.

    # legacy subdir under notes/ → the pillar store that owns it now.
    # read-only constant lookup table, intentionally shared (never mutated).
    # pi-lens-ignore: python-mutable-class-attr
    _LEGACY_FACET_DIRS = {
        "design": "design",
        "plans": "plans",
        "code-learnings": "learnings",
    }

    def _migrate_legacy_layout(self, proj: str) -> dict[str, Any]:
        """Move facet notes out of the notes tree and requalify their citations.
        Pure file ops (no indexing) — the caller's reindex sweep does the rest:
        the notes sweep drops the old-path chunks, each pillar sweep embeds its
        moved files. Cheap no-op when no legacy dir exists."""
        pp = self.project_paths(proj)
        moved: list[str] = []
        skipped: list[dict[str, str]] = []
        nd = pp.notes_dir
        for legacy_sub, store_name in self._LEGACY_FACET_DIRS.items():
            src_dir = nd / legacy_sub
            if not src_dir.is_dir():
                continue
            dst_root = pp.pillar_dir(store_name)
            for src in sorted(src_dir.rglob("*.md")):
                rel = src.relative_to(src_dir)
                dst = dst_root / rel
                if dst.exists():
                    # Never clobber: both layouts hold this name (a divergent
                    # pull). A human picks the survivor; re-running finishes.
                    skipped.append({"from": str(src), "to": str(dst)})
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dst)
                moved.append(f"{store_name}/{rel}")
            # prune emptied legacy dirs (deepest first; each only if empty)
            for d in sorted(src_dir.rglob("*"), reverse=True):
                if d.is_dir():
                    with contextlib.suppress(OSError):
                        d.rmdir()
            with contextlib.suppress(OSError):
                src_dir.rmdir()
        rewritten = self._requalify_facet_refs(proj)
        if moved or skipped or rewritten:
            note = f"; {len(skipped)} collision(s) left in place" if skipped else ""
            print(
                f"[crib] {proj}: migrated {len(moved)} facet note(s) to sibling "
                f"pillar stores, requalified {len(rewritten)} citation(s){note}",
                file=sys.stderr,
            )
        return {"moved": moved, "skipped": skipped, "refs_rewritten": rewritten}

    def _requalify_facet_refs(self, proj: str) -> list[str]:
        """Rewrite `sources[].ref` values that still use the pre-split spelling
        (`design/x.md` → `design:x.md`) in every design/plan note. Frontmatter
        only — bodies are NEVER touched, so no dependent gains taint — and the
        prior bytes are ring-stashed first. Idempotent: a qualified ref is left
        alone."""
        out: list[str] = []
        for pillar in (self.designstore, self.planstore):
            root = pillar.root(proj)
            if not root.is_dir():
                continue
            for path in sorted(root.glob("*.md")):
                try:
                    note = notes.load(path)
                except Exception:  # noqa: BLE001 — a broken note is not this sweep's job
                    continue
                srcs = note.frontmatter.get("sources")
                if not isinstance(srcs, list):
                    continue
                changed = False
                for src in srcs:
                    if not isinstance(src, dict):
                        continue
                    ref = str(src.get("ref") or "")
                    for legacy_sub, store_name in self._LEGACY_FACET_DIRS.items():
                        if ref.startswith(legacy_sub + "/"):
                            src["ref"] = f"{store_name}:{ref[len(legacy_sub) + 1 :]}"
                            changed = True
                if changed:
                    rel = path.name
                    pillar._stash_existing(proj, rel, path, note.id)
                    notes.save_atomic(note)
                    out.append(f"{pillar.spec.name}/{rel}")
        return out

    async def project_relocate(
        self,
        project: str | None = None,
        project_path: str | None = None,
        source: str | None = None,
        keep_prefix: bool = False,
        wait_s: float | None = None,
    ) -> dict[str, Any]:
        """The move-and-rename verb: re-point an already-indexed project at its
        repo's NEW location on this machine — the checkout was renamed and/or
        moved; works AFTER THE FACT (the old path may already be gone, the
        project may be renamed, and a PREVIOUS relocate may have been cut
        halfway — re-running RESUMES what's left, never double-registering).

        The FAST half runs synchronously and idempotently: fences; the code
        index's `.source_root` rewrite (entries key on repo-RELATIVE paths, so
        the same index serves the new checkout); the doc-sources registry's
        dead-root re-points; the repo's OWN `.crib` `project:` line (when it
        names the pre-rename name — fenced by dead-source registry evidence;
        foreign .cribs are refused); the machine stub's portable store_root for
        an adopted project (the STORE moved with the repo); the watchers.

        The HEAVY half — re-homing the `sources/<old-name>/` mount when the DIR
        was renamed: doc chunks rekeyed (re-embedded from the new checkout) and
        every citation in THIS project's notes rewritten to the new spelling
        (ring-stashed first) — runs as a DAEMON-OWNED BACKGROUND JOB: a client
        disconnect (e.g. the combiner's ~90s call cap) can never cancel it
        mid-embed. Ordering is content-first, so an interrupt at ANY point
        leaves a resolvable state: a doc is re-embedded under the NEW spelling
        BEFORE its old chunks drop, and the old mount's registry entry is
        removed LAST — mid-job, BOTH mounts resolve the same files, so citations
        never go source-missing in passing.

        `wait_s=None` (default) returns a RUNNING HANDLE immediately (with
        live progress + a resume hint); `wait_s=<seconds>` JOINS the job,
        bounded like `project_index`'s wait; a re-invoke joins automatically
        while it runs. `keep_prefix=true` = identity-keeping only: no mount
        rename, no rehash (a docs re-hash would double-mount
        `sources/<new-name>/` beside the kept old mount).

        The foreign residue — other projects citing this repo by the old
        spellings — is REPORTED (`foreign_refs`), never edited (rename's
        rule: each registry is per-project and machine-local)."""
        self._refuse_residency_when_confined("project_relocate")
        from .config import CribLink, ProjectConfig, portable_path
        from .sources import SRC_PREFIX
        from .watch import PILLAR_SEGMENTS

        if not project or not project_path:
            raise CribUserError(
                "project_relocate: pass project=<name> AND "
                "project_path=<the repo's new dir> — a relocation names both, "
                "never the default project and never a cwd guess"
            )
        old = check_project_name(project)
        self._require_write(old, "project_relocate")
        new_root = Path(project_path).expanduser().resolve()
        if not new_root.is_dir():
            raise CribUserError(f"no such directory: {new_root}")
        # a relocate JOB of ours may be mid-flight WITH its own trailing code
        # sweep (the rehash runs inside the job) — that must JOIN, not fence:
        # the sweep-conflict refusal exists only when no relocate context exists.
        if old not in self.relocate_jobs and (
            old in self.code.sweeps or old in self.code_jobs
        ):
            raise CribUserError(
                f"a code-index sweep is running for {old!r} (not a relocate's "
                "own) — project_cancel or project_wait it first; a relocate in "
                "flight would have joined instead"
            )
        if self._reconcile_remaining is not None:
            raise CribUserError(
                "a background reconcile sweep is running — wait for it to "
                "finish (see `crib status`) and retry"
            )
        pp = self.project_paths(old)
        gdir = self.paths.project_dir(old)
        if not gdir.exists() and not pp.in_repo:
            raise CribUserError(f"no such project: {old!r}")

        link = CribLink.find(new_root)
        if link is None or link.root is None:
            raise CribUserError(
                f"no .crib found from {new_root} upward — a moved repo carries "
                "its own committed .crib; if this clone lacks one, set it up "
                "(project_setup / a hand-written .crib naming the project) and "
                "retry"
            )
        if link.project not in (old, project):
            # OUR-stale case: the repo still names the PRE-RENAME project — the
            # rename itself declares this rewrite legal, but could not run (the
            # dir had already moved). Evidence required: THIS project's registry
            # holds a (dead OR already-re-pointed) source for that repo. No
            # evidence ⇒ foreign; refuse.
            ro0 = self._source_roots(old)
            stale_evidence = any(
                (not Path(r).is_dir()) or Path(r) == new_root
                for p, r in ro0.all().items()
                if p[len(SRC_PREFIX) :].strip("/") in (link.project, link.root.name)
            )
            if not stale_evidence:
                raise CribUserError(
                    f"{new_root} belongs to project {link.project!r} (its .crib "
                    f"says so), not {old!r} — relocations are about THIS repo"
                )

        # 1. The repo's own .crib, when it still names the pre-rename project —
        #    the exact rewrite project_rename does, which could not run here
        #    because the dir had ALREADY moved when the rename was called.
        crib_rewritten: str | None = None
        if link.project != old:
            crib_file = link.root / ".crib"
            text = crib_file.read_text()
            lines, rewritten = [], False
            for ln in text.splitlines(keepends=True):
                if ln.strip() == f"project: {link.project}":
                    lines.append(f"project: {old}\n")
                    rewritten = True
                else:
                    lines.append(ln)
            if not rewritten:
                raise CribUserError(
                    f"{crib_file} does not name its project on its own line — "
                    "edit it (project: " + old + ") and retry"
                )
            crib_file.write_text("".join(lines))
            crib_rewritten = str(crib_file)
            link = CribLink.find(new_root)  # reload under the corrected name
            if link is None or link.root is None:  # pragma: no cover — just rewrote it
                raise CribUserError(f"created .crib at {new_root} failed to parse")

        # 2. The machine stub's portable store_root, for an in-repo store: the
        #    notes live in the repo (they moved WITH it), but the stub still
        #    pointed at the old machine path.
        store_repointed: str | None = None
        if pp.in_repo and pp.store_root is not None and not pp.store_root.exists():
            if link.store_dir is None:
                raise CribUserError(
                    f"{old} was in-repo at a store that moved with the repo, but "
                    f"{link.root / '.crib'} declares no `store:` — fix the .crib "
                    "and retry"
                )
            for seg in PILLAR_SEGMENTS:  # pragma: no cover — store sanity
                (link.store_dir / seg).mkdir(parents=True, exist_ok=True)
            pcfg = ProjectConfig.load(pp.config_file, old)
            pcfg.store_root = portable_path(link.store_dir, self.config.locations)
            pcfg.save(pp.config_file)
            self.project_paths.invalidate(old)
            if self._watcher is not None:
                self._watcher.forget_store(pp.store_root)
                self._watcher.add_store(old, link.store_dir)
            store_repointed = str(link.store_dir)

        # 3. The doc-sources registry: prefixes whose root is dead AND whose
        #    repo-segment matches the new dir's name or the project name — the
        #    repo was renamed, so the segment can be either. `source=` picks
        #    explicitly when the match is ambiguous. IDEMPOTENT: a re-run sees
        #    no dead roots and re-points nothing.
        ro = self._source_roots(old)
        dead = {
            p: r
            for p, r in ro.all().items()
            if not Path(r).is_dir() and p.startswith(SRC_PREFIX)
        }
        if source:
            seg = source.strip("/")
            cands = {
                p: r for p, r in dead.items() if p[len(SRC_PREFIX) :].strip("/") == seg
            }
            if not cands:
                raise CribUserError(
                    f"no registered source matches {source!r} for {old!r} under "
                    f"{pp.project_dir} (registered: {sorted(ro.all()) or 'none'})"
                )
        else:
            seg_of = lambda p: p[len(SRC_PREFIX) :].strip("/")  # noqa: E731
            cands = {p: r for p, r in dead.items() if seg_of(p) in (new_root.name, old)}
            if not cands and len(dead) == 1:
                cands = dict(dead)  # one dead source: it is unambiguous
            elif not cands and len(dead) > 1:
                raise CribUserError(
                    f"{old} has several dead in-situ sources "
                    f"{sorted(dead)} — pass source=<repo segment> for this "
                    "relocation"
                )
            if not cands:
                cands = {}
        prefixes_repointed: list[str] = []
        for p in cands:
            ro.upsert(p, new_root)  # re-point BEFORE the rekey: mid-job, both
            prefixes_repointed.append(p)  # mounts resolve the same files

        # 4. The code index's source root: entries key on repo-RELATIVE paths,
        #    so this one rewrite re-homes the whole index.
        from .codeindex import SymbolIndex

        symbol_index = SymbolIndex(gdir)
        old_si_root = symbol_index.source_root()
        source_root_repointed = False
        if old_si_root != new_root and (
            old_si_root is None or not old_si_root.exists()
        ):
            symbol_index.set_source_root(new_root)
            self._bump_code_epoch(old)
            if self._code_watcher is not None:
                self._code_watcher.watch_root(old, new_root)  # re-point
            source_root_repointed = True

        # 5. The HEAVY half as a daemon-owned job. The resume set is detected
        #    from the REGISTRY, not from dead paths: every mount of THIS repo
        #    (root == the new checkout) whose name still spells the old dir
        #    rekeys + rewrites citations + is removed last.
        job = self.relocate_jobs.get(old)
        running = job is not None and not job["task"].done()
        pending = (
            [
                p
                for p, r in ro.all().items()
                if r == str(new_root) and p != f"{SRC_PREFIX}{new_root.name}/"
            ]
            if not keep_prefix and not running
            else []
        )
        task = None
        state: dict[str, Any] | None = job["state"] if job is not None else None
        if not keep_prefix and not running and pending:
            job_state: dict[str, Any] = {
                "done": 0,
                "total": 0,
                "citations": 0,
                "mount": [],
                "chunks_lost_restored": 0,
            }
            task = asyncio.create_task(
                self._relocate_rekey(
                    old,
                    new_root,
                    pending,
                    job_state,
                    fast={
                        "source_root": (
                            {"from": str(old_si_root), "to": str(new_root)}
                            if source_root_repointed
                            else None
                        ),
                        "prefixes_repointed": prefixes_repointed,
                        "store_repointed": store_repointed,
                        "crib_rewritten": crib_rewritten,
                    },
                )
            )
            self.relocate_jobs[old] = {"task": task, "state": job_state}
            state = job_state
        elif running and job is not None:
            task = job["task"]

        if task is not None and not task.done():
            if wait_s is None:
                return {
                    "project": old,
                    "relocated": True,
                    "running": True,
                    "progress": state,
                    "resume_hint": (
                        "the rekey runs daemon-owned (a client disconnect can't "
                        "cancel it) — POLL it, don't block: project_status "
                        "carries the live progress; re-invoking the verb joins "
                        "or finishes it"
                    ),
                }
            started = time.monotonic()
            while not task.done() and time.monotonic() - started < wait_s:
                await asyncio.wait({task}, timeout=2.0)
            if task.done():
                return await task
            return {
                "project": old,
                "relocated": True,
                "running": True,
                "progress": state,
                "resume_hint": (
                    "still rekeying — poll project_status; re-invoking joins"
                ),
            }

        # 6. The FINISHED path (or nothing to do): the heavy result if a job ran
        #    to completion in this call, else the plain report. The rehash is
        #    part of the job; nothing runs here.
        if job is not None and job["task"].done():
            task = job["task"]
            res = await task  # the job's result dict (raises if it failed)
            self.relocate_jobs.pop(old, None)
            return res

        # the honest residue: OTHER projects still spelling this repo the old
        # way — foreign repos/notes are never edited, only reported (rename's
        # rule), so a human fixes each or re-runs its setup.
        foreign_refs = [
            {
                "referrer": p,
                "target": r.get("project"),
                "root": str(r["root"]) if r.get("root") else None,
            }
            for p in self.projects()
            if p != old
            for r in self._project_refs(p)
            if r.get("project") == old
        ]
        if job is not None and job["task"].done():
            self.relocate_jobs.pop(old, None)
        return {
            "project": old,
            "relocated": True,
            "root": str(new_root),
            "source_root": (
                {"from": str(old_si_root), "to": str(new_root)}
                if source_root_repointed
                else None
            ),
            "prefixes_repointed": prefixes_repointed,
            # uniform shape with the heavy job's result (keep_prefix / nothing-
            # to-rehome paths): no mount work ran, so these are empty
            "mount_renamed": [],
            "chunks_rekeyed": 0,
            "chunks_lost_restored": 0,
            "citations_rewritten": 0,
            "reindex": None,
            "foreign_refs": foreign_refs,
            "store_repointed": store_repointed,
            "crib_rewritten": crib_rewritten,
            "message": (
                f"relocated {old!r}'s repo to {new_root} — identity kept "
                "(no re-embed); nothing to re-home"
                + ("; .crib line rewritten" if crib_rewritten else "")
                + ("; in-repo store re-pointed" if store_repointed else "")
                + (
                    f"; {len(foreign_refs)} foreign ref(s) reported (not edited)"
                    if foreign_refs
                    else ""
                )
            ),
        }

    async def _relocate_rekey(
        self,
        proj: str,
        new_root: Path,
        old_prefixes: list[str],
        state: dict[str, Any],
        fast: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The heavy relocate half, daemon-owned: re-home each stale mount of
        THIS repo. CONTENT-FIRST and resumable at every step — a doc is
        re-embedded under the NEW spelling BEFORE its old chunks drop; the old
        mount's registry entry is removed LAST; citations are rewritten after
        (an already-rewritten ref no longer matches, so re-running finishes
        rather than double-writing); the prose + code + docs rehash closes, which
        also RESTORES doc chunks a rename's skipped in-situ reindex lost (the
        after-the-fact case)."""
        from .sources import SRC_PREFIX

        new_prefix = f"{SRC_PREFIX}{new_root.name}/"
        ro = self._source_roots(proj)
        mount_renamed: list[dict[str, str]] = []
        chunks_rekeyed = citations_rewritten = chunks_lost_restored = 0
        state["total"] = state["total"] or 0
        for old_prefix in old_prefixes:
            nd = self.notes_dir(proj)
            rels = sorted(self._indexed_relpaths(proj, old_prefix))
            suffixes = {
                rp[len(old_prefix) :]: new_root / rp[len(old_prefix) :] for rp in rels
            }
            state["total"] += len(suffixes)
            for suffix, target in sorted(suffixes.items()):
                new_rel = f"{new_prefix}{suffix}"
                if target.is_file():
                    # CONTENT FIRST: the new-spelling chunks exist (hash gate
                    # skips when already there) before anything is dropped
                    res = await self.index.index_file(
                        proj, nd, new_rel, content_path=target
                    )
                    if res.changed:
                        chunks_rekeyed += 1
                        state["done"] += 1
                    else:
                        state["done"] += 1  # already rekeyed (a resume)
                await self.index.forget(proj, old_prefix + suffix)
            # any DOC the index knows under the old spelling with NO surviving
            # file under the new (a rename's in-situ loss) is re-indexed from
            # the target tree in the rehash below
            chunks_lost_restored += len(
                {
                    f"{new_prefix}{suffix}"
                    for suffix in suffixes
                    if not suffixes[suffix].is_file()
                }
            )
            # ...and the citations, in every pillar note THIS project owns
            for pillar in (self.notestore, self.designstore, self.planstore):
                root = pillar.root(proj)
                if not root.is_dir():
                    continue
                for path in sorted(root.glob("**/*.md")):
                    try:
                        note = notes.load(path)
                    except Exception:  # noqa: BLE001 — not citable, skipped
                        continue
                    srcs = note.frontmatter.get("sources")
                    if not isinstance(srcs, list):
                        continue
                    changed = False
                    for src in srcs:
                        if not isinstance(src, dict):
                            continue
                        ref = str(src.get("ref") or "")
                        if ref == old_prefix.rstrip("/") or ref.startswith(old_prefix):
                            src["ref"] = (
                                new_prefix.rstrip("/")
                                if ref == old_prefix.rstrip("/")
                                else new_prefix + ref[len(old_prefix) :]
                            )
                            changed = True
                    if changed:
                        rel = str(path.relative_to(root))
                        pillar._stash_existing(proj, rel, path, note.id)
                        notes.save_atomic(note)
                        citations_rewritten += 1
                        state["citations"] += 1
            state["finished_at"] = time.time()  # the poller's receipt
            # REMOVE LAST — after the new-spelling chunks exist and the notes
            # cite them: an interrupt above leaves the old mount present and
            # resolvable (both mounts resolve the same files mid-job)
            ro.remove(old_prefix)
            ro.upsert(new_prefix, new_root)
            state["mount"].append(
                {"from": old_prefix, "to": new_prefix, "docs": str(len(suffixes))}
            )
            mount_renamed.append(
                {"from": old_prefix, "to": new_prefix, "docs": str(len(suffixes))}
            )
        # CLOSE: the cheap confirmation rehash (code + docs, content-hash gate)
        # and the prose reindex — which re-adds any in-situ docs whose chunks a
        # rename's skipped reindex dropped (content comes from the new path).
        link = CribLink.find(new_root)
        rehash: dict[str, Any] | None = None
        if link is not None and (link.paths or link.doc_patterns):
            self.index.invalidate_caches(proj)
            rehash = await self.reindex(project=proj)  # prose first (cheap too)
            rehash["in_situ_and_code"] = await self.project_index(
                project=proj, cwd=new_root
            )
        fast = fast or {}
        return {
            "project": proj,
            "relocated": True,
            "root": str(new_root),
            "source_root": fast.get("source_root"),
            "prefixes_repointed": fast.get("prefixes_repointed") or [],
            "store_repointed": fast.get("store_repointed"),
            "crib_rewritten": fast.get("crib_rewritten"),
            "mount_renamed": mount_renamed,
            "chunks_rekeyed": chunks_rekeyed,
            "chunks_lost_restored": chunks_lost_restored,
            "citations_rewritten": citations_rewritten,
            "reindex": rehash,
            "message": (
                f"relocated {proj!r}'s repo to {new_root}"
                + (
                    "; mount renamed "
                    + "; ".join(
                        f"{m['from']} -> {m['to']} ({m['docs']} docs)"
                        for m in mount_renamed
                    )
                    if mount_renamed
                    else " (no stale mount)"
                )
                + f"; {chunks_rekeyed} doc chunk(s) rekeyed, "
                + f"{citations_rewritten} citation(s) rewritten"
                + (
                    f"; {chunks_lost_restored} lost doc(s) re-indexed"
                    if chunks_lost_restored
                    else ""
                )
            ),
        }

    async def learning_migrate(
        self, project: str | None = None, cwd: Path | None = None, apply: bool = False,
        *,
        facet: str = "learning",
    ) -> dict[str, Any]:
        """Rebind a project's learning notes to the current symbol identity.

        OPTIONAL TIDINESS, not a correctness step: the learnings join resolves a
        note bound to any prior spelling, so an unconverted note keeps working
        forever. What this buys is canonical filenames and `symbol_ref` frontmatter
        — worth doing once, not worth automating against a git-synced store.

        Per record, no ordering constraint against the entry conversion, re-running
        is the resume. DRY RUN unless `apply`."""
        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "learning_migrate")
        return await self._anchored_facet(facet).convert_notes(proj, apply=apply)

    async def code_convert(
        self, project: str | None = None, cwd: Path | None = None, apply: bool = False
    ) -> dict[str, Any]:
        """Convert a project's symbol store to the current shape, in place — no LSP,
        no LLM, every expensive facet byte-identical or the entry is left alone.

        Each record is independently classifiable (`schema` + whether its filename
        is derived from its own key), so the work-list is derived from the data,
        a crash leaves the ordinary input to the next run, and re-running IS the
        resume. A record that cannot be converted (no `file`/`name` to derive a
        reference from) is reported for a reindex rather than guessed at.

        A full `project_index` also converts — every write normalizes identity —
        but at LSP+LLM price. This is the cheap path. DRY RUN unless `apply`."""
        from .codeindex import SYMBOL_SCHEMA_VERSION, SymbolIndex
        from .symconvert import convert_entry, convertible, preserved

        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "code_convert")
        store = SymbolIndex(self.paths.project_dir(proj))
        rows = store.records()
        # COLLISION GUARD. Distinct records whose cleaned identities derive ONE key
        # cannot both be converted — the second write would silently erase the first
        # (found live: two Lua block-locals told apart only by synthetic containers,
        # `for in` vs `do end`, which the tail cleaning strips). Convert the first by
        # filename, LEAVE the rest as they are, and say so — same rule as two notes
        # claiming one symbol. A reindex is what genuinely resolves them.
        claims: dict[str, tuple[str, tuple]] = {}
        collisions: list[dict[str, Any]] = []
        done = converted = 0
        skipped: list[str] = []
        violations: list[dict[str, Any]] = []

        def _parts(e: dict) -> tuple:
            return (
                str(e.get("file") or ""),
                tuple(str(c) for c in (e.get("container") or ())),
                str(e.get("name") or ""),
            )

        with self.code.lock(proj):
            for path, e in rows:
                k = _symbol_key(e)
                holder, hparts = claims.setdefault(k, (path.name, _parts(e)))
                if holder != path.name:
                    if hparts == _parts(e):
                        # the SAME identity twice is a crash leftover (write-new
                        # happened, unlink-old did not) — ordinary work, swept here
                        if apply:
                            path.unlink(missing_ok=True)
                        converted += 1
                        continue
                    # DISTINCT identities deriving one key: converting the second
                    # would silently erase the first. Leave it, say so, every run.
                    collisions.append(
                        {"record": path.name, "key": k, "held_by": holder}
                    )
                    continue
                if int(
                    e.get("schema") or 0
                ) >= SYMBOL_SCHEMA_VERSION and path.name == store._relname(
                    _symbol_key(e)
                ):
                    done += 1
                    continue
                if not convertible(e):
                    skipped.append(path.name)
                    continue
                new = convert_entry(e, SYMBOL_SCHEMA_VERSION)
                bad = preserved(e, new)
                if bad:  # never write an entry conversion mangled
                    violations.append({"record": path.name, "fields": bad})
                    continue
                if apply:
                    wrote = store.write(new)
                    if path != wrote:  # a name no binding derives (pre-hash slug)
                        path.unlink(missing_ok=True)
                converted += 1
            if apply and not skipped and not violations and not collisions:
                store.record_schema()  # a completion claim: this pass saw every record
        if apply:
            self.code.bump_epoch(proj)
        return {
            "project": proj,
            "applied": apply,
            "total": len(rows),
            "already_done": done,
            "converted": converted,
            "needs_reindex": skipped,
            "violations": violations,
            "collisions": collisions,
        }

    async def project_migrate(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """Run the legacy-layout migration for one project on demand, then
        reconcile. The same routine every full reindex runs automatically —
        this verb exists so the move can be driven (and its report read)
        explicitly. Idempotent; collisions are skipped and reported, never
        merged."""
        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "project_migrate")
        self.project_paths(proj).require()
        mig = self._migrate_legacy_layout(proj)
        rec = await self.reindex(project=proj)
        return {
            "project": proj,
            **mig,
            "reconciled": rec,
            "changed": bool(mig["moved"] or mig["refs_rewritten"]),
        }

    def ops_status(self) -> dict[str, Any]:
        """The ops view: what the engine is doing RIGHT NOW — live sweeps (with
        scope + failure counts via format_sweep), per-project in-flight files,
        and generation slot occupancy (in-flight / waiting / rate-limited /
        cooldown). The one call that answers "what is running and why is
        nothing moving" — the queue made visible. `generation_ledger` counts the
        targets whose background generation failed and is backing off
        (crib.genledger): a provider that keeps failing shows up here."""
        from .generate import generation_stats

        try:
            ledger = self.ledger.counts()
        except Exception as e:  # noqa: BLE001 — a status view must still answer
            ledger = {"error": str(e)}
        return {
            "sweeps": {p: dict(v) for p, v in self.code.sweeps.items()},
            "indexing": {p: list(v) for p, v in self.code.indexing.items()},
            "generation": generation_stats(),
            "generation_ledger": ledger,
        }

    def _project_refs(self, proj: str) -> list[dict[str, Any]]:
        """Delegate to Refs (crib/refs.py) — a project's `.crib` refs: targets."""
        return self.refs.project_refs(proj)

    def _job_rows(self, proj: str | None = None) -> list[dict[str, Any]]:
        """Every long-running project job that a POLL can see — the relocate
        rekey/citation phase, the code-index sweeps, the background reconcile.
        Calling this while ANY of them run is the point of it: it never errors,
        never blocks; it reports running/complete/failed + live counts, and the
        finished counts a job already banked (citations rewritten, mount named,
        chunks rekeyed)."""
        rows: list[dict[str, Any]] = []
        for p, job in sorted(self.relocate_jobs.items()):
            if proj is not None and p != proj:
                continue
            state = dict(job.get("state") or {})
            t = job["task"]
            done, error = t.done(), None
            if done:
                try:
                    exc = t.exception()  # never re-raised — reported, polled
                    if exc is not None:
                        error = f"{type(exc).__name__}: {exc}"
                except Exception as e:  # noqa: BLE001 — the poll never raises
                    error = f"{type(e).__name__}: {e}"
            rows.append(
                {
                    "kind": "relocate",
                    "project": p,
                    "phase": "rekey+rehash",
                    "running": not done,
                    "complete": done and error is None,
                    "error": error,
                    "done": state.get("done", 0),
                    "total": state.get("total", 0),
                    "citations_rewritten": state.get("citations", 0),
                    "mount_renamed": state.get("mount") or [],
                    **(
                        {"finished_at": state.get("finished_at")}
                        if state.get("finished_at")
                        else {}
                    ),
                }
            )
        for p, meta in sorted(self.code_jobs.items()):
            if proj is not None and p != proj:
                continue
            sw = self.code.sweeps.get(p) or {}
            done = meta["task"].done()
            rows.append(
                {
                    "kind": "code_index",
                    "project": p,
                    "phase": "extract+describe+embed",
                    "running": not done,
                    # done but cancelled means STOPPED, never "finished OK"
                    "complete": done and not meta["task"].cancelled(),
                    **({"cancelled": True} if meta["task"].cancelled() else {}),
                    "done": sw.get("done"),
                    "total": sw.get("total"),
                    **({"line": sw.get("line")} if sw.get("line") else {}),
                }
            )
        for p in sorted(self.code.sweeps):
            if p in self.code_jobs or (proj is not None and p != proj):
                continue
            sw = self.code.sweeps[p] or {}
            rows.append(
                {
                    "kind": "code_index",
                    "project": p,
                    "phase": "sweep (no live call; project_index re-invokes to join)",
                    "running": sw.get("running", True),
                    "complete": False,
                    "done": sw.get("done"),
                    "total": sw.get("total"),
                }
            )
        if self._reconcile_remaining is not None:
            rows.append(
                {
                    "kind": "reconcile",
                    "project": "ALL",
                    "phase": "re-embed sweep",
                    "running": True,
                    "complete": False,
                    "remaining": self._reconcile_remaining,
                }
            )
        return rows

    def project_status(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """Is this project code-indexed? symbol/file counts, kind breakdown, the
        `.crib` source paths — for orienting before setup/index. Also the POLL
        surface for long-running jobs (see `jobs`)."""
        from collections import Counter

        from .codeindex import SymbolIndex

        proj = self.resolve_project(project, cwd)
        si = SymbolIndex(self.paths.project_dir(proj))
        entries = self.code.records(proj)
        link = CribLink.find(Path(cwd)) if cwd else None
        srcs = self._source_roots(proj).all()
        doc_count = self.store.count({"project": proj, "kind": "doc"})
        refs = [
            {**r, "root": str(r["root"]) if r["root"] else None}
            for r in self._project_refs(proj)
        ]
        return {
            "project": proj,
            "indexed": si.is_populated(),
            "symbols": len(entries),
            "files": len({e.get("file") for e in entries}),
            "kinds": dict(Counter(e.get("kind", "?") for e in entries)),
            "described": sum(1 for e in entries if e.get("description")),
            "with_keywords": sum(1 for e in entries if e.get("keywords")),
            "paths": (link.paths if link else []),
            "refs": refs,
            # live reindex progress ({done,total}) while a sweep runs — the poll signal
            # for a budgeted project_index that returned complete=False
            "indexing": self.code.sweeps.get(proj),
            # the non-blocking poll section: every long-running job for this
            # project (relocate rekey, code sweep, reconcile) — running/
            # complete/failed + the counts already banked. NEVER errors, never
            # blocks; this is what the model polls instead of waiting.
            "jobs": self._job_rows(proj),
            "doc_sources": srcs,
            "doc_chunks": doc_count,
            "crib": (str(link.root / ".crib") if link and link.root else None),
        }

    def status(self) -> dict[str, Any]:
        """One-call health summary (the `status` CLI verb / MCP tool): every
        project's inventory (notes, in-situ doc chunks, code symbols, learnings),
        any stale design decisions (`design_tainted`), git-sync state, the warm LSP
        sessions (which servers are attached, alive/busy/idle), and any in-flight
        indexing. Counts are cheap file counts (1 toml = 1 symbol), never full
        parses."""
        from .codeindex import _POOL

        projects = []
        for name in self.projects():
            pp = self.project_paths(name)
            nd = pp.notes_dir
            ld = pp.pillar_dir("learnings")
            sd = pp.project_dir / "symbol_index"
            doc_chunks = self.store.count({"project": name, "kind": "doc"})
            dd = pp.pillar_dir("design")
            pd = pp.pillar_dir("plans")
            row = {
                "project": name,
                "notes": sum(1 for _ in nd.rglob("*.md")) if nd.exists() else 0,
                "designs": sum(1 for _ in dd.glob("*.md")) if dd.exists() else 0,
                "plans": sum(1 for _ in pd.glob("*.md")) if pd.exists() else 0,
                "learnings": sum(1 for _ in ld.glob("*.md")) if ld.exists() else 0,
                "symbols": sum(1 for _ in sd.glob("*.toml")) if sd.exists() else 0,
                "doc_chunks": doc_chunks,
            }
            # Stale decisions, on the same footing as `reconciling`/
            # `index_rebuilding`: an ambient count nobody has to think to ask for.
            # A frontmatter-only graph scan, and reported only when non-zero, so a
            # project with nothing stale stays silent.
            stale = len(self.designs.tainted_designs(name))
            if stale:
                row["design_tainted"] = stale
            if pp.in_repo:
                # notes counted above are 0 when the store isn't here — say WHY,
                # rather than reading as an empty project
                row["store_root"] = pp.store_token
                if not pp.available:
                    row["unavailable"] = True
            projects.append(row)
        with self.code.indexing_lock:
            indexing = {p: list(v) for p, v in self.code.indexing.items() if v}
            sweeps = {p: dict(v) for p, v in self.code.sweeps.items()}
        remaining = self._reconcile_remaining
        out: dict[str, Any] = {
            "projects": projects,
            "git": self.git.state(),
            "lsp_sessions": _POOL.stats(),
            "indexing": indexing,
            # sweep progress: {proj: {done, total}} while a project index runs,
            # ABSENT when finished — poll this to wait on a background index
            "sweeps": sweeps,
            # the note reconcile started at daemon boot runs in the background;
            # its per-project countdown is here while it's in flight
            "reconciling": remaining is not None,
            "store": type(self.store).__name__,
            "embed_model": self.config.embed.model,
            # The DAEMON's own version — the code actually serving lookups. The
            # eval harness records this in every dump's protocol block: its own
            # `crib_import_version` is the harness interpreter's install, which
            # on the daemon path is NOT the executing code (it has differed:
            # harness 0.15.2 vs daemon 0.14.0 from a stale global venv).
            "crib_version": __version__,
            # pending until a full sweep has re-chunked under the current scheme;
            # a daemonless user clears it with `crib reindex` per project
            "chunk_schema": CHUNK_SCHEMA_VERSION,
            "chunk_schema_pending": self.stored_chunk_schema() != CHUNK_SCHEMA_VERSION,
        }
        if remaining is not None:
            out["reconcile_remaining"] = remaining
            if self._reconcile_reason:
                # why this sweep is running when it isn't the startup one — an
                # embedder change wiped the store and everything is re-embedding
                out["reconcile_reason"] = self._reconcile_reason
        if self._resweep_pending:
            # projects still un-embedded after a wipe: their lookups are THIN and
            # say so per hit (`index_rebuilding`)
            out["index_rebuilding"] = sorted(self._resweep_pending)
        stats = getattr(self.store, "stats", None)
        if callable(stats):
            # rows per table, versions, file/WAL size, and (shared) reconnects
            try:
                out["store_stats"] = stats()
            except Exception as e:  # noqa: BLE001 — status must still answer
                out["store_stats"] = {"error": str(e)}
        out["daemon"] = self._daemon_state()
        if self._expiry_wake is not None:  # the scheduled-delete sweeper runs
            out["next_delete"] = self._next_delete()
        out["generation"] = self._generation_state(projects)
        hits = getattr(self.embedder, "hits", None)
        if hits is not None:
            out["embed_cache"] = {
                "hits": hits,
                "misses": getattr(self.embedder, "misses", 0),
            }
        return out

    def _generation_state(self, projects: list[dict[str, Any]]) -> dict[str, Any]:
        """[generate] mode, and, unless it is "on", the symbols whose description
        is waiting for an explicit index (structure saved, description blank)."""
        gen = self.config.generate
        mode = gen.resolved_mode()
        out: dict[str, Any] = {"mode": mode}
        for key in ("profile", "provider"):
            if value := getattr(gen, key):
                out[key] = value + (" (from $CRIB_GENERATE_" + key.upper() + ")"
                                    if key in gen.from_env else "")
        if mode != "on":
            pending: dict[str, int] = {}
            for row in projects:
                if not row.get("symbols"):
                    continue
                try:
                    rows = self.store.facet_values(
                        {"project": row["project"], "kind": "symbol"},
                        ["description", "symbol_content_hash"])
                except Exception:  # noqa: BLE001 — status must still answer
                    continue
                n = sum(1 for r in rows
                        if r["symbol_content_hash"] and not r["description"])
                if n:
                    pending[row["project"]] = n
            if pending:
                out["pending_descriptions"] = pending
                out["next"] = ("descriptions are generated only on request in this "
                               "mode: `crib project index` (or code_index) fills them")
        return out

    def _daemon_state(self) -> dict[str, Any]:
        """The daemon's own state for `status`: uptime, startup milestones, the
        background work running now (crib.diag), and the queues behind it."""
        from .diag import DIAG

        out = DIAG.snapshot()
        queues: dict[str, int] = {}
        q = self._describe_q
        if q is not None:
            queues["describe_files"] = q.pending_files()
            queues["describe_symbols"] = q.pending_symbols()
        if self._kw_timers:
            queues["keyword_refresh"] = len(self._kw_timers)
        for label, w in (("note_watch", self._watcher), ("code_watch", self._code_watcher)):
            if w is not None:
                n = w.pending()
                if n:
                    queues[label] = n
        out["queues"] = queues
        if self._watcher is not None or self._code_watcher is not None:
            out["watchers"] = {
                label: w.health() for label, w in
                (("notes", self._watcher), ("code", self._code_watcher)) if w is not None}
        return out

    def project_forget(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        with_learnings: bool = False,
    ) -> dict[str, Any]:
        """Clear the project's code index (the symbol_index). KEEPS attached learnings,
        notes and `.crib` by default — learnings are durable human source-of-truth;
        pass with_learnings=True to drop those too."""

        from .codeindex import SymbolIndex

        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "project_forget")
        si_root = SymbolIndex(self.project_paths(proj).project_dir).root
        removed = len(list(si_root.glob("*.toml"))) if si_root.exists() else 0
        if si_root.exists():
            shutil.rmtree(si_root)
        self.code.forget(proj)  # its items (trust mode won't see the rmtree)
        self._bump_code_epoch(proj)
        # In-situ docs are index-only (source is master) — drop their chunks + the
        # source registry too; re-runnable via `project index`.
        reg = self._source_roots(proj)
        doc_ids = list(self.store.get_meta({"project": proj, "kind": "doc"}))
        doc_items = list(self.store.items({"project": proj, "kind": "doc"}))
        if doc_ids or doc_items:
            self.store.apply([], doc_ids, {}, None, doc_items)
            self.index.invalidate_caches(proj)
        for prefix in list(reg.all()):
            reg.remove(prefix)
        learnings = 0
        if with_learnings:
            ldir = self.learningstore.root(proj)
            if ldir.exists():
                learnings = len(list(ldir.glob("*.md")))
                shutil.rmtree(ldir)
        return {
            "project": proj,
            "symbols_removed": removed,
            "doc_chunks_removed": len(doc_ids),
            "learnings_removed": learnings,
        }

    def code_xref(
        self,
        symbol: str,
        project: str | None = None,
        path: str = "",
        scope: str = "",
        lang: str = "",
        cwd: Path | None = None,
    ) -> list[dict[str, Any]]:
        """A symbol's callers/callees/references from the persisted symbol_index."""
        return self.query.xref(
            self.resolve_project(project, cwd),
            symbol,
            path=path,
            scope=scope,
            lang=lang,
        )

    def code_dossier(
        self,
        symbol: str,
        project: str | None = None,
        cwd: Path | None = None,
        edge_cap: int = 20,
        path: str = "",
        scope: str = "",
        lang: str = "",
    ) -> dict[str, Any]:
        """Everything about one symbol (+ neighbour descriptions + any learning)."""
        return self.query.dossier(
            self.resolve_project(project, cwd), symbol, edge_cap, path, scope, lang
        )

    # ── Durable learnings: delegate to Learnings (crib/learnings.py) ───────────
    # Public code_* wrappers resolve_project then delegate; the internal helpers
    # (_attach_learnings / _learning_relpath / _learning_fqns / _rehome_candidates,
    # called by the code query methods) delegate directly.
    async def learning_add(
        self,
        symbol: str,
        text: str,
        path: str = "",
        scope: str = "",
        lang: str = "",
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = "learning",
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Attach a durable learning to a code symbol (append a dated entry)."""
        return await self._anchored_facet(facet).append(
            self.resolve_project(project, cwd),
            symbol,
            text,
            path=path,
            scope=scope,
            lang=lang,
            fields=setting(facets.by_noun(facet), fields),
        )

    async def learning_edit(
        self,
        symbol: str,
        new_content: str,
        path: str = "",
        scope: str = "",
        lang: str = "",
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = "learning",
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Rewrite a symbol's learning body wholesale."""
        return await self._anchored_facet(facet).edit(
            self.resolve_project(project, cwd),
            symbol,
            new_content,
            path=path,
            scope=scope,
            lang=lang,
            fields=setting(facets.by_noun(facet), fields),
        )

    async def learning_forget(
        self,
        symbol: str,
        path: str = "",
        scope: str = "",
        lang: str = "",
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = "learning",
    ) -> dict[str, Any]:
        """Remove a symbol's learning (recoverable; works on orphans)."""
        return await self._anchored_facet(facet).forget(
            self.resolve_project(project, cwd),
            symbol,
            path=path,
            scope=scope,
            lang=lang,
        )

    async def learning_reaffirm(
        self,
        symbol: str,
        path: str = "",
        scope: str = "",
        lang: str = "",
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = "learning",
    ) -> dict[str, Any]:
        """Clear a learning's stale flag without rewriting it."""
        return await self._anchored_facet(facet).reaffirm(
            self.resolve_project(project, cwd),
            symbol,
            path=path,
            scope=scope,
            lang=lang,
        )

    def project_doctor(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """What in this project needs attention, each finding naming the verb
        that resolves it (crib.doctor). Report-only: nothing is changed."""
        from .doctor import diagnose

        return diagnose(self, self.resolve_project(project, cwd))

    # The pillars one cross-kind lookup searches, as (kind, store) pairs.
    _LOOKUP_PILLARS = tuple((s.noun, s.store) for s in facets.FACETS)

    def lookup_all(
        self,
        query: str,
        project: str | None = None,
        k: int = 8,
        kinds: list[str] | None = None,
        status: list[str] | None = None,
        cwd: Path | None = None,
    ) -> list[dict[str, Any]]:
        """One lookup across kinds (notes, decisions, plans, learnings). Each
        pillar's candidates are retrieved with its own calibration and pooled
        BEFORE reranking; the cross-encoder then judges the merged pool once
        (its query/passage score is the one scale every pillar shares). Each
        hit carries its `kind` and, for a decision or plan, its `status`;
        `kinds` and `status` filter."""
        from .codequery import check_k, check_query

        check_query(query)
        check_k(k)
        proj = self.resolve_project(project, cwd)
        wanted = [(kd, st) for kd, st in self._LOOKUP_PILLARS
                  if not kinds or kd in kinds]
        if kinds and not wanted:
            raise CribUserError(
                f"unknown kinds {kinds}: use any of "
                f"{[kd for kd, _ in self._LOOKUP_PILLARS]}")
        r = self.config.retrieve
        vec = embed_query_batch(self.embedder, [query])[0]
        topn = max(k * 3, 30)
        pool: list[Any] = []
        for _kind, store in wanted:
            pool += self._retrieve(
                proj, query, vec, topn, r.hybrid, False,
                tuple(r.keyword_labels), r.keyword_weight,
                tuple(r.summary_labels), r.summary_weight,
                hint_weight=r.hint_weight, store=store)
        pool.sort(key=lambda h: -h.score)              # hybrid order, then
        if r.rerank:
            pool = self._rerank(query, pool)           # one judge for every pillar
        kind_of_store = {st: kd for kd, st in self._LOOKUP_PILLARS}
        graph = None
        out: list[dict[str, Any]] = []
        for h in self._hits_from(proj, pool, len(pool), "section", 0.0):
            row = {"kind": kind_of_store.get(h.store, h.store), **dataclasses.asdict(h)}
            if row["kind"] in self.designs._stores:
                graph = graph or self.designs._load_graph(proj)
                node = next((n for n in graph.of_kind(row["kind"])
                             if n.relpath == h.relpath), None)
                row["status"] = node.status if node is not None else None
            if status and row.get("status") not in status:
                continue
            out.append(row)
            if len(out) >= k:
                break
        return out

    def project_related(
        self, ref: str, k: int = 3, project: str | None = None,
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        """One item and what surrounds it, across kinds (crib.related)."""
        from .related import related

        return related(self, self.resolve_project(project, cwd), ref, k)

    def learning_report(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        orphans_only: bool = False,
        *,
        facet: str = "learning",
    ) -> list[dict[str, Any]]:
        """Health report for attached learnings (ok/moved/orphan)."""
        return self._anchored_facet(facet).report(self.resolve_project(project, cwd), orphans_only)

    async def learning_rehome(
        self,
        old_fqn: str,
        new_fqn: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = "learning",
    ) -> dict[str, Any]:
        """Re-point an orphaned learning (no target = ranked suggestions)."""
        return await self._anchored_facet(facet).rehome(
            self.resolve_project(project, cwd), old_fqn, new_fqn
        )

    def learning_read(
        self,
        symbol: str,
        path: str = "",
        scope: str = "",
        lang: str = "",
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = "learning",
    ) -> dict[str, Any]:
        """Read a symbol's learning note (frontmatter + body)."""
        return self._anchored_facet(facet).read(
            self.resolve_project(project, cwd),
            symbol,
            path=path,
            scope=scope,
            lang=lang,
        )

    # ── Design decisions & plan items: delegate to Designs (crib/designs.py) ───
    # Same shape as the learnings block: resolve the project, then delegate to a
    # core that takes it explicitly. The FACET is the interface — reads, writes and
    # retrieval all have their own verbs here, so a caller never has to know the
    # decisions are notes in a directory (they are; that's backend).
    async def graph_edit(
        self,
        ref: str,
        new_content: str,
        project: str | None = None,
        sources: list[Any] | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Rewrite a decision through the facet; result names what it tainted.
        `sources`, when given, replaces its citations."""
        return await self.designs.graph_edit(
            self.resolve_project(project, cwd), ref, new_content, sources, facet=facet
        )

    def graph_export(
        self, project: str | None = None, cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """The whole decision graph as ONE consolidated markdown doc
        (dep-topological, ties by rank/title/id — deterministic across runs)."""
        return self.designs.export_facet(self.resolve_project(project, cwd), facet)

    def graph_lookup(
        self,
        query: str,
        project: str | None = None,
        k: int = 8,
        cwd: Path | None = None,
        hints: list[str] | None = None, *, facet: str) -> list[dict[str, Any]]:
        """Retrieval scoped to the DESIGN facet, each hit annotated with the facet
        state that decides whether to trust it (`status`, `tainted`, edge counts).

        Scoped by the pillar store, not a post-filter: the whole candidate pool
        is decisions, so a busy notes corpus can never crowd them out."""
        return self.designs.annotate_hits(
            self.resolve_project(project, cwd),
            [
                vars(h)
                for h in self.lookup(
                    query, project, k, cwd=cwd, store=facets.by_noun(facet).store, hints=hints
                )
            ],
            kind=facet,
        )

    async def graph_dep_add(
        self,
        ref: str,
        dep_ref: str,
        project: str | None = None,
        cwd: Path | None = None,
        kind: str | None = None, *, facet: str) -> dict[str, Any]:
        """Declare that a decision builds on another (cycle-checked)."""
        return await self.designs.graph_dep_add(
            self.resolve_project(project, cwd), ref, dep_ref, kind, facet=facet
        )

    async def graph_dep_remove(
        self,
        ref: str,
        dep_ref: str,
        project: str | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Drop a dependency edge between two decisions."""
        return await self.designs.graph_dep_remove(
            self.resolve_project(project, cwd), ref, dep_ref, facet=facet
        )

    async def graph_forget(
        self,
        ref: str,
        force: bool = False,
        project: str | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Delete a decision; blocks on dependents unless forced."""
        return await self.designs.graph_forget(
            self.resolve_project(project, cwd), ref, force, facet=facet
        )

    def graph_check(
        self,
        ref: str | None = None,
        project: str | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Which decisions are stale with respect to what they build on."""
        return self.designs.graph_check(self.resolve_project(project, cwd), ref, facet=facet)

    async def graph_reaffirm(
        self, ref: str, project: str | None = None, cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Re-record a decision's dep hashes after re-reading it (the cheap,
        normal outcome of a taint — not error recovery)."""
        return await self.designs.graph_reaffirm(
            self.resolve_project(project, cwd), ref, facet=facet
        )

    async def graph_transition(
        self, ref: str, verb: str, project: str | None = None, cwd: Path | None = None,
        *, facet: str) -> dict[str, Any]:
        """A declared graph facet's named transition (Designs.graph_transition)."""
        return await self.designs.graph_transition(
            self.resolve_project(project, cwd), ref, verb, facet=facet)

    async def graph_promote(
        self, ref: str, project: str | None = None, cwd: Path | None = None, *, facet: str, to: str | None = None) -> dict[str, Any]:
        """Promote an extracted decision: proposed → active, hashes seeded fresh."""
        return await self.designs.graph_promote(
            self.resolve_project(project, cwd), ref, facet=facet, to=to
        )

    def graph_import(
        self, relpath: str, project: str | None = None, cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """A doc's sections + hashes + existing citations + the extraction
        procedure — the read that precedes an LLM-driven design import. Each
        section names the existing decisions `closest` to it (Stage E7)."""
        proj = self.resolve_project(project, cwd)
        return self._import_matches(proj, self.designs.graph_import(proj, relpath, facet=facet),
                                    facet)

    def _import_matches(self, proj: str, out: dict[str, Any],
                        kind: str) -> dict[str, Any]:
        """Each imported section's `closest` existing items of `kind` (body
        cosine >= SIMILAR_RELATED, best 3), so an extraction appends to or
        supersedes what is already there instead of adding a near-duplicate.
        Section text comes from the same split the import hashed; items from
        their stored vectors. Best-effort: a doc that can't be read answers as
        before."""
        import numpy as np

        from .chunk import chunk_note
        from .embed import embed_batch

        doc = out.get("relpath", "")
        try:
            _, body = notes.parse(self.designs._doc_abspath(proj, doc).read_text(), doc)
        except (OSError, ValueError, UnicodeDecodeError, notes.NoteParseError):
            return out
        text_by_source: dict[str, str] = {}
        for c in chunk_note(proj, doc, "", body):
            if not c.window_idx:
                key = section_key(c.heading_path, c.occurrence)
                text_by_source[f"{doc}#{key}" if key else doc] = c.section_text
        items = [it for it in self.store.items({"project": proj, "kind": kind}).values()
                 if it.body_vec and any(it.body_vec)]
        rows = [s for s in out.get("sections", []) if text_by_source.get(s["source"])]
        if not items or not rows:
            return out
        M = np.asarray([it.body_vec for it in items], dtype=np.float32)
        M /= np.linalg.norm(M, axis=1, keepdims=True)
        Q = np.asarray(embed_batch(self.embedder,
                                   [text_by_source[s["source"]] for s in rows]),
                       dtype=np.float32)
        S = Q @ M.T
        noun = kind
        for row, sims in zip(rows, S):
            best = [j for j in np.argsort(-sims)[:3] if sims[j] >= self.SIMILAR_RELATED]
            row["closest"] = [{
                "relpath": items[j].relpath, "title": items[j].title,
                **({"status": items[j].facet["status"]} if items[j].facet.get("status") else {}),
                "score": round(float(sims[j]), 4),
                "next": (f"already there: cite this section on it ({noun}_edit "
                         f"{items[j].relpath} with sources) rather than adding one"
                         if sims[j] >= self.SIMILAR_DUPLICATE else
                         f"close: {noun}_read {items[j].relpath} before adding")}
                for j in best]
        return out

    def graph_tree(
        self,
        ref: str | None = None,
        direction: str = "deps",
        depth: int = 6,
        project: str | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """The dependency tree around a decision, taint-flagged."""
        return self.designs.graph_tree(
            self.resolve_project(project, cwd), ref, direction, depth, facet=facet
        )

    def graph_graph(
        self, project: str | None = None, cwd: Path | None = None, sources: bool = False, *, facet: str) -> dict[str, Any]:
        """The decision map as {nodes, edges} — the symbol graph's consumer
        contract, for decisions. `tainted` is this graph's ※."""
        return self.designs.facet_graph(
            self.resolve_project(project, cwd), facet, sources
        )

    async def graph_supersede(
        self,
        ref: str,
        by_ref: str | None = None,
        project: str | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Soft-delete a decision and taint its dependents."""
        return await self.designs.graph_supersede(
            self.resolve_project(project, cwd), ref, by_ref, facet=facet
        )

    async def graph_status(
        self, ref: str, status: str, project: str | None = None, cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Set a plan item's status (todo/in-progress/parked/done/verified)."""
        return await self.designs.graph_status(
            self.resolve_project(project, cwd), ref, status, facet=facet
        )

    async def graph_park(
        self,
        ref: str,
        project: str | None = None,
        triggers: list[str] | None = None,
        why: str | None = None,
        cwd: Path | None = None, *, facet: str, to: str | None = None) -> dict[str, Any]:
        """Park an item — not now, with a stated reason; optionally watching refs
        whose change SURFACES it (never auto-wakes it)."""
        return await self.designs.graph_park(
            self.resolve_project(project, cwd), ref, triggers, why, facet=facet, to=to
        )

    async def graph_decline(
        self,
        ref: str,
        why: str | None = None,
        project: str | None = None,
        triggers: list[str] | None = None,
        cwd: Path | None = None, *, facet: str, to: str | None = None) -> dict[str, Any]:
        """Decline an item — never scheduled, remembered with the why-not (a
        decline without the why-not is refused: the rationale IS the payload)."""
        return await self.designs.graph_decline(
            self.resolve_project(project, cwd), ref, why, triggers, facet=facet, to=to
        )

    async def graph_review(
        self, project: str | None = None, cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """The review EVIDENCE PACK: the consolidated export + per-item evidence
        (age, deps, overlap probes vs open AND done/declined items) + the review
        contract. Runs no model, writes nothing — the session LLM judges, then
        `plan_review_apply` applies the batch."""
        return await self.designs.graph_review(
            self.resolve_project(project, cwd),
            probe=lambda p, text, exclude: self._similar(p, exclude, facets.by_noun(facet).store),
            facet=facet,
        )

    async def graph_review_apply(
        self,
        project: str | None = None,
        batch: list[dict] | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Apply a judged review batch, edge-aware, stamped `reviewed`."""
        return await self.designs.graph_review_apply(
            self.resolve_project(project, cwd), batch or [], facet=facet
        )

    def _suggested_deps(self, proj: str, read: dict[str, Any],
                        store: str) -> list[dict[str, Any]]:
        """The `link` rows of `_similar` for a read item: live decisions it is
        close to and doesn't declare."""
        rel = read.get("relpath")
        if not rel:
            return []
        return [{k: r[k] for k in ("relpath", "title", "status", "score", "link")
                 if k in r} for r in self._similar(proj, rel, store) if "link" in r]

    async def graph_move(
        self,
        ref: str,
        after: str | None = None,
        before: str | None = None,
        project: str | None = None,
        cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """Re-rank a plan item (deps untouched)."""
        return await self.designs.graph_move(
            self.resolve_project(project, cwd), ref, after, before, facet=facet
        )

    def graph_next(
        self, k: int = 5, project: str | None = None, cwd: Path | None = None, *, facet: str) -> dict[str, Any]:
        """The actionable plan items right now (todo, deps satisfied)."""
        return self.designs.graph_next(self.resolve_project(project, cwd), k, facet=facet)

    def code_lookup(
        self,
        query: str,
        project: str | None = None,
        k: int = 8,
        cwd: Path | None = None,
    ) -> list[dict[str, Any]]:
        """Find a code symbol by concept OR name. Coverage-gated expanded-BM25 ⊕ raw-dense
        blend (in `_lookup_one`), then an optional cross-encoder rerank folded in as a
        RANGE-MATCHED term (`[retrieve].rerank`). Fans out to refs."""
        from .codequery import _RERANK_N, check_k, check_query

        # validated HERE too: the widened pool below (`max(k, _RERANK_N)`) would
        # otherwise launder a k of 0/-1 into a legal 20 before the core saw it
        check_query(query)
        check_k(k)
        proj = self.resolve_project(project, cwd)
        hits = self.query.lookup(proj, query, max(k, _RERANK_N))
        if self.config.retrieve.rerank and len(hits) > 1:
            hits = self._rerank_code(query, hits)
        hits = hits[:k]
        for r, h in enumerate(hits, 1):
            h["rank"] = r
            h.pop("_score", None)
        return hits

    def _rerank_code(
        self, query: str, hits: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Range-matched rerank: min-max the blend score AND the cross-encoder score over
        the head, sum, re-order. Keeps the blend's magnitude (unlike RRF, which discards it
        and let a noisier reranker reorder freely — measured to regress cross-domain)."""
        from .codequery import _RERANK_N

        head = hits[:_RERANK_N]
        reranker = self.reranker
        if reranker is None:  # no backend installed: said once, at build
            return hits
        try:
            # the NAME, not the reference: a cross-encoder scores words against a
            # query, and `crib.app.Crib.foo` carries them where a path ref does not
            rr = reranker.scores(
                query, [f"{_symbol_fqn(h)}: {h.get('description', '')}" for h in head]
            )
        except Exception as e:  # noqa: BLE001 — reranker optional; degrade to blend order
            if not self._rerank_warned:  # once, not on every lookup
                self._rerank_warned = True
                print(f"[crib] reranker failed, using the blended order: {e}",
                      file=sys.stderr)
            return hits
        bn = _min_max([float(h.get("_score", 0.0)) for h in head])
        rn = _min_max(list(rr))
        order = sorted(range(len(head)), key=lambda j: bn[j] + rn[j], reverse=True)
        return [head[j] for j in order] + list(hits[_RERANK_N:])

    def code_graph(
        self,
        symbol: str | None = None,
        direction: str = "callees",
        depth: int = 6,
        project: str | None = None,
        cwd: Path | None = None,
        shape: str | None = None,
        group_by: str | None = None,
        group_depth: int = 0,
        path: str = "",
        scope: str = "",
        lang: str = "",
        under: str = "",
        exclude: str = "",
    ) -> dict[str, Any]:
        """Call graph around a symbol — pstree tree, or (`shape="edges"`) the
        deduplicated subgraph; omit `symbol` for the whole project (`under=`/`exclude=`
        then scope the export by path prefix; boundary-crossing edges keep lean
        `truncated` frontier nodes). Crosses into refs."""
        return self.query.graph(
            self.resolve_project(project, cwd),
            symbol,
            direction,
            depth,
            shape,
            group_by,
            group_depth,
            path,
            scope,
            lang,
            under,
            exclude,
        )

    async def enrich(
        self,
        relpath: str | None = None,
        project: str | None = None,
        cwd: Path | None = None,
        overwrite: bool = False,
        background: bool = False,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """ONE enrichment pass over every configured facet — the keyword labels (BM25
        side) AND the summary labels (dense alias side) together, one bulk generation
        per note batch emitting all facets' terms. The notes mirror of the code path's
        single describe emitting {description, keywords}: half the LLM calls of running
        `elaborate` + `summarize` back to back. This is what the write-path refresh and
        the startup backlog run; the per-label verbs stay for explicit/eval use."""
        from .section_index import (
            KEYWORD_PROMPTS,
            SUMMARY_PROMPTS,
            SectionIndex,
            resolve_prompt,
        )

        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "enrich")  # writes the project's enrichment tiers
        facets: list[dict[str, Any]] = []
        for table, builtins, root, labels in (
            (
                self.config.elaborate,
                KEYWORD_PROMPTS,
                "keyword_index",
                self.config.retrieve.keyword_labels,
            ),
            (
                self.config.summarize,
                SUMMARY_PROMPTS,
                "summary_index",
                self.config.retrieve.summary_labels,
            ),
        ):
            for lb in labels:
                prompt = resolve_prompt(lb, table, builtins)
                if prompt is None:
                    raise CribUserError(f"unknown enrichment label {lb!r}")
                facets.append(
                    {
                        "root": root,
                        "label": lb,
                        "prompt": prompt,
                        "store": SectionIndex(self.paths.project_dir(proj), root),
                    }
                )
        if not facets:
            return {"project": proj, "labels": [], "written": {}, "total": 0}
        return await self._generate_enrichment(
            proj, "elaborate", facets, relpath, overwrite, background=background,
            kind=kind,
        )

    async def _generate_index(
        self,
        root_name: str,
        purpose: str,
        label: str,
        prompt: str | None,
        relpath: str | None,
        project: str | None,
        cwd: Path | None,
        overwrite: bool,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """Single-facet shim over `_generate_enrichment` (the `elaborate`/`summarize`
        verbs) — legacy flat result shape preserved."""
        proj = self.resolve_project(project, cwd)
        self._require_write(proj, purpose)  # writes (and prunes) its index tier
        from .section_index import SectionIndex

        if prompt is None:
            raise CribUserError(
                f"unknown {purpose} label {label!r}: no builtin and no "
                f"[{purpose}.{label}].prompt in config"
            )
        facet = {
            "root": root_name,
            "label": label,
            "prompt": prompt,
            "store": SectionIndex(self.paths.project_dir(proj), root_name),
        }
        out = await self._generate_enrichment(
            proj, purpose, [facet], relpath, overwrite, kind=kind
        )
        return {
            "project": proj,
            "label": label,
            "written": out["written"].get(label, 0),
            "skipped": out["skipped"],
            "errors": out["errors"],
            "total": out["total"],
            "pruned": out["pruned"].get(label, 0),
            "bulk_docs": out["bulk_docs"],
        }

    async def _generate_enrichment(
        self,
        proj: str,
        purpose: str,
        facets: list[dict[str, Any]],
        relpath: str | None,
        overwrite: bool,
        background: bool = False,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """Shared MULTI-FACET section-level generation: one bulk call per note batch
        emits terms for EVERY facet (a facet = one label of keyword_index or
        summary_index, with its own prompt and store), with the full section as
        context (windows share one result), persisted section-addressed so it
        survives re-windowing. Per-facet hash gates stay independent — a section is
        a target if ANY facet lacks its entry, and only the missing facets are
        written, so a half-generated state heals without churning complete facets.
        The per-section mop-up sweeps the bulk-missed tail per facet (plain-text
        `parse_terms`, the proven path). Bounded-concurrent, per-call timeout,
        error-isolated; off the write path."""
        if not self._may_generate(background):
            if background:
                return {"project": proj, "written": 0, "skipped": 0,
                        "pending": "generation waits for an explicit verb"}
            self._require_generation(purpose)
        from .generate import (
            GenerationError,
            agenerate,
            agenerate_structured,
            resolve_provider,
        )
        from .section_index import parse_terms

        # provenance only (the resolved model name for the record); the real
        # generation below surfaces its own errors, so a resolution failure here
        # just falls back to the configured name.
        try:
            _p = resolve_provider(self.config.generate, purpose)
            model = _p.model or _p.adapter or ""
        # FP: the rule matches the `or` in the except BODY, not the exception
        # spec (which is a plain tuple of types, not a boolean expression).
        # pi-lens-ignore: no-boolean-in-except
        except (GenerationError, KeyError, ValueError, AttributeError):
            model = self.config.generate.model or self.config.generate.adapter

        # Group chunks into their sections (section_hash), reconstructing the full
        # section text once per note from the file (windows would double-count
        # overlap). One generation per section.
        section_line_maps: dict[str, dict[str, tuple[int, int]]] = {}

        def _section_text(rp: str, heading: str, fallback: str) -> str:
            if rp not in section_line_maps:
                try:
                    section_line_maps[rp] = section_line_map(
                        self.abspath(proj, rp).read_text()
                    )
                except OSError:
                    section_line_maps[rp] = {}
            span = section_line_maps[rp].get(heading)
            if span:
                with contextlib.suppress(OSError):
                    lines = self.abspath(proj, rp).read_text().splitlines()
                    return "\n".join(lines[span[0] - 1 : span[1]])
            return fallback

        pass_start = time.time()  # prune guard: spare entries written mid-pass
        seen_sections: set[str] = set()
        # (section_hash, relpath, heading, body, missing-facets)
        targets: list[tuple[str, str, str, str, list[dict]]] = []
        skipped = 0
        # `kind` scopes the pass to one facet's items (a declared facet's verbs);
        # unscoped, it covers the whole project, every pillar.
        where: dict[str, Any] = {"project": proj}
        if kind is not None:
            where["kind"] = kind
        for _cid, (doc, meta) in self.store.get_docs(where).items():
            if relpath and meta.get("relpath") != relpath:
                continue
            sh = meta.get("section_hash") or meta.get("content_hash")
            if not sh or sh in seen_sections:
                continue
            seen_sections.add(sh)
            missing = [
                f for f in facets if overwrite or not f["store"].has(f["label"], sh)
            ]
            if not missing:
                skipped += 1
                continue
            rp = meta.get("relpath", "")
            heading = meta.get("heading_path", "")
            key = section_key(heading, int(meta.get("occurrence", 1) or 1))
            targets.append((sh, rp, heading, _section_text(rp, key, doc), missing))

        gen = self.config.generate
        # The generation ledger (crib.genledger): BACKGROUND passes (the startup
        # backlog) skip sections whose generation already failed for the same
        # content and provider until their backoff expires; explicit requests
        # always run. Outcomes are recorded either way (below).
        from .genledger import provider_id

        provider = provider_id(gen, purpose)
        backing_off = 0
        if background and targets:
            ready, waiting = self.ledger.due(
                "enrich", {f"{proj}:{t[0]}": t[0] for t in targets}, provider
            )
            keep = set(ready)
            backing_off = len(waiting)
            targets = [t for t in targets if f"{proj}:{t[0]}" in keep]
        total = len(targets)
        sem = asyncio.Semaphore(max(1, gen.concurrency))
        written: dict[str, int] = {f["label"]: 0 for f in facets}
        counters = {"errors": 0, "done": 0, "bulk_docs": 0}
        done: dict[str, set[str]] = {f["label"]: set() for f in facets}  # label → shs
        tag = f"{purpose} {'+'.join(f['label'] for f in facets)}"
        mode = "bulk+mop-up" if gen.bulk else "per-section"
        DIAG.progress(f"{proj}: {total} sections to generate ({purpose})")
        print(
            f"[{tag}] {total} sections to generate ({mode}; skipped {skipped} "
            f"cached; concurrency {gen.concurrency}, timeout {gen.timeout:g}s)",
            file=sys.stderr,
            flush=True,
        )

        def _record(
            facet: dict, sh: str, rp: str, heading: str, terms: list[str]
        ) -> None:
            lb = facet["label"]
            if terms and sh not in done[lb]:
                facet["store"].write(
                    lb, sh, terms, relpath=rp, heading=heading, model=model
                )
                written[lb] += 1
                done[lb].add(sh)

        async def _one_facet(
            facet: dict, sh: str, rp: str, heading: str, body: str
        ) -> None:
            # Per-section, per-facet: bounded-concurrent, timeout-capped, error-
            # isolated — one hung/failed section is skipped, never sinks the pass.
            # Serves both the legacy path (bulk off) and the bulk-missed mop-up;
            # stays plain-text + parse_terms (the proven path) since it only sweeps
            # the small tail.
            user = f"{heading}\n\n{body}" if heading else body
            try:
                async with sem:
                    text = await agenerate(
                        gen, facet["prompt"], user, purpose=purpose, timeout=gen.timeout
                    )
                terms = parse_terms(text)
            except Exception as e:  # noqa: BLE001 — timeout or generation failure
                counters["errors"] += 1
                counters["done"] += 1
                print(
                    f"[{tag}] {counters['done']} ERR  {rp} :: "
                    f"{heading[-44:]} ({facet['label']}) — {type(e).__name__}: {e}",
                    file=sys.stderr,
                    flush=True,
                )
                return
            _record(facet, sh, rp, heading, terms)
            counters["done"] += 1
            print(
                f"[{tag}] {counters['done']} ok   {rp} :: "
                f"{heading[-44:]} ({facet['label']}: {len(terms)} terms)",
                file=sys.stderr,
                flush=True,
            )

        # Phase 1 — whole-doc bulk authoring (structured, one call per note/batch):
        # the model sees a note's sections together, so it can pick section-
        # *distinctive* terms (blind per-section authoring made them generic — see
        # docs/retrieval-and-adoption.md §5.5). Content-addressing makes it safe: a
        # skipped/malformed section simply isn't written and is swept by Phase 2, so
        # strict model conformance is an efficiency, not a correctness, property.
        if gen.bulk and targets:
            from collections import defaultdict

            # ONE structured call per batch emits EVERY facet: an object field per
            # label, each with its own instruction — the {description, keywords}
            # single-pass trick from the code path, generalized.
            bulk_schema = {
                "type": "object",
                "properties": {
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "heading": {"type": "string"},
                                **{
                                    f["label"]: {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    }
                                    for f in facets
                                },
                            },
                            "required": ["heading"],
                        },
                    }
                },
                "required": ["sections"],
            }
            instr = "\n\n".join(
                f"For the `{f['label']}` field: {f['prompt']}" for f in facets
            )
            bulk_system = (
                f"{instr}\n\nYou are given a DOCUMENT of several sections, each "
                "introduced by a line `<<< SECTION: <heading> >>>`. Apply EACH "
                "field's instruction above to EACH section independently and return "
                "one result per section, using that section's exact <heading> "
                "string. Cover every section and every field."
            )

            def _match(h: str, by_head: dict[str, tuple]) -> tuple | None:
                t = by_head.get(h)
                if t:
                    return t
                hl = h.strip().lower().lstrip("#").strip()
                for head, tt in by_head.items():
                    hh = head.lower()
                    if hl and (hl == hh.split("/")[-1].strip() or hl in hh):
                        return tt
                return None

            by_doc: dict[str, list[tuple]] = defaultdict(list)
            for t in targets:
                by_doc[t[1]].append(t)
            step = max(1, gen.bulk_max_sections)
            batches = [
                items[i : i + step]
                for items in by_doc.values()
                for i in range(0, len(items), step)
            ]

            async def _bulk(batch: list[tuple]) -> None:
                rp = batch[0][1]
                by_head = {t[2]: t for t in batch}
                user = "\n\n".join(f"<<< SECTION: {t[2]} >>>\n{t[3]}" for t in batch)
                try:
                    async with sem:
                        with DIAG.labelled(f"{proj}: {rp}"):
                            data = await agenerate_structured(
                                gen,
                                bulk_system,
                                user,
                                bulk_schema,
                                purpose=purpose,
                                schema_name="emit_terms",
                                schema_description=(
                                    "Per-section search terms for the document."),
                                timeout=gen.timeout,
                            )
                except Exception as e:  # noqa: BLE001 — bulk fails → mop-up covers it
                    print(
                        f"[{tag}] bulk ERR {rp} ({len(batch)} sec) — "
                        f"{type(e).__name__}: {e} → mop-up",
                        file=sys.stderr,
                        flush=True,
                    )
                    return
                items = data.get("sections") if isinstance(data, dict) else None
                for it in items if isinstance(items, list) else []:
                    if not isinstance(it, dict):
                        continue
                    tgt = _match(str(it.get("heading") or ""), by_head)
                    if not tgt:
                        continue
                    for facet in tgt[4]:  # write ONLY the missing facets
                        raw = it.get(facet["label"])
                        terms = [
                            str(x).strip()
                            for x in (raw if isinstance(raw, list) else [])
                            if str(x).strip()
                        ]
                        if terms:
                            _record(facet, tgt[0], tgt[1], tgt[2], terms)
                counters["bulk_docs"] += 1
                DIAG.progress(f"{proj}: {counters['bulk_docs']}/{len(batches)} notes "
                              f"({purpose})")
                got = sum(
                    1 for t in batch if all(t[0] in done[f["label"]] for f in t[4])
                )
                print(
                    f"[{tag}] bulk {rp}: {got}/{len(batch)} sections complete",
                    file=sys.stderr,
                    flush=True,
                )

            await asyncio.gather(*(_bulk(b) for b in batches))

        # Phase 2 — per-section, per-facet mop-up for anything Phase 1 didn't cover
        # (or everything when bulk is off). Idempotent: `done` gates re-writes.
        mop = [(f, t) for t in targets for f in t[4] if t[0] not in done[f["label"]]]
        if mop:
            if gen.bulk and counters["bulk_docs"]:
                print(
                    f"[{tag}] mop-up: {len(mop)} facet-sections uncovered",
                    file=sys.stderr,
                    flush=True,
                )
            await asyncio.gather(
                *(_one_facet(f, t[0], t[1], t[2], t[3]) for f, t in mop)
            )

        if targets:
            ok = [
                f"{proj}:{t[0]}"
                for t in targets
                if all(t[0] in done[f["label"]] for f in t[4])
            ]
            okset = set(ok)
            bad = {
                f"{proj}:{t[0]}": t[0] for t in targets if f"{proj}:{t[0]}" not in okset
            }
            try:
                self.ledger.succeeded("enrich", ok)
                self.ledger.failed(
                    "enrich",
                    bad,
                    provider,
                    f"facets left ungenerated ({counters['errors']} error(s) in the pass)",
                )
            except Exception as e:  # noqa: BLE001 — bookkeeping must never fail a pass
                print(f"[crib] generation ledger: {e}", file=sys.stderr)
            self.index.invalidate_caches(
                proj
            )  # feeds BM25 (keywords) + aliases (summaries)
        # GC orphaned entries (edits re-key their section, note deletes drop it) — only
        # a PROJECT-WIDE pass knows the full live set; a relpath-scoped one must not
        # prune (it saw one note's sections). Runs on every startup via the backlog.
        pruned = (
            {
                f["label"]: f["store"].prune(
                    f["label"], seen_sections, before=pass_start
                )
                for f in facets
            }
            if relpath is None
            else {f["label"]: 0 for f in facets}
        )
        return {
            "project": proj,
            "labels": [f["label"] for f in facets],
            "written": written,
            "skipped": skipped,
            "errors": counters["errors"],
            "total": total,
            "pruned": pruned,
            "bulk_docs": counters["bulk_docs"],
            "backing_off": backing_off,
        }

    # --- in-situ docs (default: source is master, never copied) ------------
    async def index_docs_insitu(
        self, project: str | None = None, cwd: Path | None = None
    ) -> dict[str, Any]:
        """Index a repo's `.crib`-declared docs IN-SITU — the source tree is the
        master; crib holds only the index, never a copy. Each doc is a
        source-anchored note keyed `sources/<repo>/<rel>`; `read`/`locate` return
        the repo file, so an LLM that edits it edits the master. Re-runnable
        (hash-gated), and it prunes docs deleted from the source."""
        # No process-cwd fallback: in the daemon that's the spawn dir, not a repo.
        base = Path(cwd) if cwd else self._registered_root(project)
        if base is None:
            raise CribUserError(
                "no repo dir to scan: pass project_path=<the repo dir> (or name an "
                "already-indexed project)"
            )
        link = CribLink.find(base)
        if link is None or link.root is None:
            raise CribUserError(f"no .crib found from {base} upward")
        proj = project or link.project
        repo = link.root.name
        prefix = f"{SRC_PREFIX}{repo}/"
        self._source_roots(proj).upsert(prefix, link.root)
        self._register_code_root(
            proj, link.root
        )  # watch source-tree edits (docs + code)

        nd = self.notes_dir(proj)
        seen: set[str] = set()
        indexed: list[str] = []
        skipped: list[dict[str, str]] = []
        for pattern in link.doc_patterns:
            for src in sorted(link.root.glob(pattern)):
                # The in-repo store is NOT part of the repo's docs: its files are
                # this project's notes and are already indexed as such, so a glob
                # reaching in (`docs: ["**/*.md"]` reaches everywhere) would index
                # each one a second time under a `sources/…` key (CribLink.in_store).
                if not src.is_file() or link.in_store(src):
                    continue
                rel = src.relative_to(link.root)
                relpath = src_relpath(repo, rel.as_posix())
                seen.add(relpath)
                # A repo's docs are NOT crib-shaped notes — one with a `---` header
                # that isn't YAML (or a non-UTF8 byte) must skip, not kill the sweep.
                try:
                    res = await self.index.index_file(
                        proj, nd, relpath, content_path=src
                    )
                except (NoteParseError, UnicodeDecodeError, OSError) as e:
                    skipped.append({"relpath": relpath, "error": str(e)})
                    continue
                if res.changed:
                    indexed.append(relpath)
        # Prune so the `docs:` globs are AUTHORITATIVE: anything indexed under this
        # prefix that the current globs no longer match is dropped — whether it was
        # removed from the source tree OR indexed out-of-glob by the watcher (which
        # now filters by the same globs, but this cleans up ones that leaked in
        # before that). The source file, if any, stays; crib only owned the index.
        removed = 0
        for rp in self._indexed_relpaths(proj, prefix) - seen:
            removed += await self.index.forget(proj, rp)
        return {
            "project": proj,
            "root": str(link.root),
            "prefix": prefix,
            "docs": len(seen),
            "changed": len(indexed),
            "removed": removed,
            "skipped": skipped,
        }

    def _indexed_relpaths(self, project: str, prefix: str) -> set[str]:
        """Relpaths currently indexed under `prefix` (one meta scan)."""
        out: set[str] = set()
        for m in self.store.get_meta({"project": project}).values():
            rp = m.get("relpath", "")
            if rp.startswith(prefix):
                out.add(rp)
        return out

    # --- import ------------------------------------------------------------
    async def import_files(
        self,
        paths: list[str],
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        """Copy explicit files INTO memory as crib-owned notes — manual only.

        Unlike in-situ docs (source is master, never copied), this takes a list of
        paths you name and pulls a snapshot into `imported/<name>.md`: git-synced,
        editable in crib, versioned. Use it to *own* a copy (annotate it, carry it
        cross-machine). Source wins on re-import; the note id (and history) is
        preserved across re-pulls. Provenance is byte-identical across machines so a
        git sync never conflicts on it (DESIGN §14)."""
        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "import_files")
        created = self.project_is_new(proj)
        today = datetime.date.today().isoformat()

        imported: list[str] = []
        for p in paths:
            src = Path(p).expanduser()
            if not src.is_absolute():
                # Relative paths anchor to the CALLER: the CLI ships its shell cwd,
                # an MCP agent's `project_path` names the repo. Without an anchor,
                # error — resolving against the daemon's own cwd would be silent
                # nonsense (and could even hit an unrelated same-named file).
                if cwd is None:
                    raise CribUserError(
                        f"relative path {p!r} has no anchor: pass absolute paths, "
                        "or project_path=<repo dir> to resolve them against"
                    )
                src = cwd / src
            src = src.resolve()
            if not src.is_file():
                raise CribUserError(f"not a file: {p}")
            relpath = self._import_relpath(proj, facet, src)
            sfm, sbody = notes.parse(src.read_text())
            tgt = self.abspath(proj, relpath, facet)
            prev = notes.load(tgt) if tgt.exists() else None
            fm = dict(sfm)
            fm.update(
                {
                    "source": "imported",
                    "source_path": portable_path(src, self.config.locations),
                    "imported": (prev.frontmatter.get("imported") if prev else None)
                    or today,
                }
            )
            note_id = (prev.id if prev and prev.id else None) or derived_ulid(relpath)
            fm = {"id": note_id, **fm}
            note = Note(path=tgt, frontmatter=fm, body=sbody)
            await self._write_note(proj, relpath, note, facet)
            imported.append(relpath)
        return {
            "project": proj,
            "imported": len(imported),
            "files": imported,
            **({"project_created": True} if created else {}),
        }

    # --- claude harness memory mirror (DESIGN §13) -------------------------
    async def import_claude_memory(
        self,
        project: str | None = None,
        cwd: Path | None = None,
        root: Path | None = None,
    ) -> dict[str, Any]:
        """Mirror Claude Code's harness memory into
        `<project>/notes/claude-memory/<host>/`.

        One-way: the harness owns those files; we copy+index, never write back.
        Host-namespaced so a git-synced data dir merges (not collides) two
        machines' memories. The crib note id is preserved across syncs, so
        history/identity survive; files removed upstream are dropped (reconcile,
        scoped to THIS host). Records a binding for the daemon's live mirror.
        """
        # No process-cwd fallback: in the daemon that's the spawn dir, not a repo.
        start = root or cwd
        if start is None:
            raise CribUserError(
                "no repo dir to anchor the memory lookup: pass project_path=<the "
                "repo dir> (or root=<the harness project root>)"
            )
        src_root = root or claudemem.find_harness_root(start)
        if src_root is None or not claudemem.harness_memory_dir(src_root).is_dir():
            raise CribUserError(
                f"no Claude memory dir found from {start} upward "
                f"(looked under {claudemem.claude_config_dir() / 'projects'})"
            )
        mem_dir = claudemem.harness_memory_dir(src_root)
        proj = self.resolve_project(project, cwd)
        self._require_write(proj, "import_claude_memory")
        created = self.project_is_new(proj)
        prefix = f"claude-memory/{claudemem.hostslug()}/"
        today = datetime.date.today().isoformat()

        synced: list[str] = []
        seen: set[str] = set()
        # MEMORY.md is the harness's index/TOC, not content — skip it.
        for src in sorted(mem_dir.glob("*.md")):
            if src.name == "MEMORY.md" or not src.is_file():
                continue
            relpath = f"{prefix}{src.name}"
            seen.add(relpath)
            sfm, sbody = notes.parse(src.read_text())
            mtype = (
                (sfm.get("metadata") or {})
                if isinstance(sfm.get("metadata"), dict)
                else {}
            ).get("type")
            tags = list(
                dict.fromkeys(
                    [
                        *(sfm.get("tags") or []),
                        "claude-memory",
                        *([mtype] if mtype else []),
                    ]
                )
            )
            fm = {
                **sfm,
                "source": "claude_memory",
                "host": claudemem.hostslug(),
                "source_path": str(src),
                "memory_name": sfm.get("name"),
                "synced": today,
                "tags": tags,
            }
            tgt = self.abspath(proj, relpath)
            prev_id = notes.load(tgt).id if tgt.exists() else None
            # Derived id (from the host-namespaced path) is stable across syncs,
            # so identity/history survive without a per-machine random ULID (§14).
            fm = {"id": prev_id or derived_ulid(relpath), **fm}
            note = Note(path=tgt, frontmatter=fm, body=sbody)
            note.path = tgt
            notes.save_atomic(note)  # derived: bypass the version ring
            await self.index.index_file(proj, self.notes_dir(proj), relpath)
            synced.append(relpath)

        removed = await self._reconcile_memory_dir(proj, prefix, seen)
        self.memory_bindings.upsert(src_root, proj)
        return {
            "project": proj,
            "source": str(mem_dir),
            "synced": len(synced),
            "removed": removed,
            "files": synced,
            **({"project_created": True} if created else {}),
        }

    async def _reconcile_memory_dir(
        self, proj: str, prefix: str, keep: set[str]
    ) -> int:
        """Drop mirrored memory files gone upstream — scoped to THIS host's
        subdir, so a synced peer machine's memories are never reaped."""
        host_dir = self.notes_dir(proj) / prefix
        if not host_dir.is_dir():
            return 0
        removed = 0
        for f in sorted(host_dir.glob("*.md")):
            relpath = f"{prefix}{f.name}"
            if relpath not in keep:
                f.unlink()
                await self.index.index_file(proj, self.notes_dir(proj), relpath)
                removed += 1
        return removed

    # --- versioning / git --------------------------------------------------
    def list_versions(
        self,
        relpath: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> list[dict[str, Any]]:
        proj = self.resolve_project(project, cwd)
        return self._facet_store(facet).list_versions(proj, relpath)

    async def restore(
        self,
        relpath: str,
        version: str,
        project: str | None = None,
        cwd: Path | None = None,
        *,
        facet: str = facets.HOME,
    ) -> dict[str, Any]:
        proj = self.resolve_project(project, cwd)
        content = self._facet_store(facet).version_content(proj, relpath, version)
        return await self.edit_note(relpath, content, project=proj, facet=facet)

    def snapshot(self, message: str | None = None) -> str:
        if self.paths.root is not None:
            raise CribUserError(
                "confined mode (--root) keeps no git history: the root is "
                "disposable and never synced")
        return self.git.snapshot(message)

    def history(self, relpath: str | None = None) -> list[str]:
        return self.git.history(relpath)

    def _is_transient(self, project: str) -> bool:
        try:
            return self.project_paths(project).transient
        except Exception:  # noqa: BLE001 — an unknown/invalid name is not transient
            return False

    def projects(self) -> list[str]:
        names = {p.name for d in (self.paths.projects_dir, self.paths.context_dir)
                 if d is not None and d.is_dir() for p in d.iterdir() if p.is_dir()}
        return sorted(names)

    def project_config(self, project: str) -> ProjectConfig:
        return ProjectConfig.load(self.project_paths(project).config_file, project)

    def project_list(self) -> list[dict[str, Any]]:
        """Every project as a row — the `project_list` surface.

        A project whose notes live in a repo carries its `store_root` token, and
        `unavailable: true` when that repo isn't on this machine. Listing it
        anyway is the point: an invisible project reads as "gone" when the truth
        is "clone the repo" (or `crib project release` it)."""
        out: list[dict[str, Any]] = []
        for name in self.projects():
            pp = self.project_paths(name)
            row: dict[str, Any] = {"project": name}
            if pp.in_repo:
                row["store_root"] = pp.store_token
                if not pp.available:
                    row["unavailable"] = True
            out.append(row)
        return out

    # crib's own facets' names for the graph verbs: the graph_* operation with
    # the built-in facet filled in (read, list, add and append stay per-facet
    # until they are one operation each).
    design_dep_add = functools.partialmethod(graph_dep_add, facet="design")
    plan_dep_add = functools.partialmethod(graph_dep_add, facet="plan")
    design_dep_remove = functools.partialmethod(graph_dep_remove, facet="design")
    plan_dep_remove = functools.partialmethod(graph_dep_remove, facet="plan")
    design_edit = functools.partialmethod(graph_edit, facet="design")
    plan_edit = functools.partialmethod(graph_edit, facet="plan")
    design_export = functools.partialmethod(graph_export, facet="design")
    plan_export = functools.partialmethod(graph_export, facet="plan")
    design_forget = functools.partialmethod(graph_forget, facet="design")
    plan_forget = functools.partialmethod(graph_forget, facet="plan")
    design_graph = functools.partialmethod(graph_graph, facet="design")
    plan_graph = functools.partialmethod(graph_graph, facet="plan")
    design_import = functools.partialmethod(graph_import, facet="design")
    plan_import = functools.partialmethod(graph_import, facet="plan")
    design_lookup = functools.partialmethod(graph_lookup, facet="design")
    plan_lookup = functools.partialmethod(graph_lookup, facet="plan")
    design_reaffirm = functools.partialmethod(graph_reaffirm, facet="design")
    plan_reaffirm = functools.partialmethod(graph_reaffirm, facet="plan")
    design_check = functools.partialmethod(graph_check, facet="design")
    design_tree = functools.partialmethod(graph_tree, facet="design")
    design_supersede = functools.partialmethod(graph_supersede, facet="design")
    design_promote = functools.partialmethod(graph_promote, facet="design")
    plan_decline = functools.partialmethod(graph_decline, facet="plan")
    plan_move = functools.partialmethod(graph_move, facet="plan")
    plan_next = functools.partialmethod(graph_next, facet="plan")
    plan_park = functools.partialmethod(graph_park, facet="plan")
    plan_review = functools.partialmethod(graph_review, facet="plan")
    plan_review_apply = functools.partialmethod(graph_review_apply, facet="plan")
    plan_status = functools.partialmethod(graph_status, facet="plan")

    # ── read, list, add, append: one operation each (the engine branches on
    # the facet's trait); crib's own names call them with their facet ────────

    def graph_read(self, ref: str, project: str | None = None, cwd: Path | None = None,
                   *, facet: str) -> dict[str, Any]:
        """An item's dossier (Designs.graph_read), plus `suggested_deps`: live
        items it is close to but doesn't depend on (see `_similar`)."""
        proj = self.resolve_project(project, cwd)
        out = self.designs.graph_read(proj, ref, facet=facet)
        return {**out, "suggested_deps": self._suggested_deps(proj, out, facets.by_noun(facet).store)}

    def graph_list(self, project: str | None = None, cwd: Path | None = None, *,
                   facet: str, tainted: bool = False, all: bool = False) -> dict[str, Any]:
        """The facet's items as a working set or an inventory (Designs.graph_list)."""
        return self.designs.graph_list(self.resolve_project(project, cwd), facet=facet,
                                       tainted=tainted, all=all)

    async def graph_add(
        self, title: str | None = None, content: str = "", deps: list[str] | None = None,
        project: str | None = None, sources: list[Any] | None = None, cwd: Path | None = None,
        follows: list[str] | None = None, rests_on: list[str] | None = None,
        informed_by: list[str] | None = None, *, facet: str, proposed: bool = False,
        after: str | None = None, before: str | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Add one item (or a batch, for an ordered facet), deps validated and
        `checked` seeded; one item answers with `similar` (see `_similar`). A
        near-duplicate graph item is worse than a near-duplicate note: it forks
        the graph, each copy collecting its own dependents."""
        proj = self.resolve_project(project, cwd)
        out = await self.designs.graph_add(
            proj, title, content, deps, facet=facet, sources=sources, proposed=proposed,
            kinded=_kinded(follows, rests_on, informed_by), after=after, before=before,
            items=items)
        if not items and out.get("relpath"):
            out["similar"] = await asyncio.to_thread(
                self._similar, proj, out["relpath"], facets.by_noun(facet).store)
        return out

    async def graph_append(self, ref: str, content: str, project: str | None = None,
                           cwd: Path | None = None, sources: list[Any] | None = None,
                           *, facet: str) -> dict[str, Any]:
        """Extend an item through the facet; result names what it tainted.
        `sources` ADDS citations (post-hoc doc wiring), never replaces."""
        return await self.designs.graph_append(
            self.resolve_project(project, cwd), ref, content, sources, facet=facet)

    design_read = functools.partialmethod(graph_read, facet="design")
    plan_read = functools.partialmethod(graph_read, facet="plan")
    design_append = functools.partialmethod(graph_append, facet="design")
    plan_append = functools.partialmethod(graph_append, facet="plan")

    def design_list(self, tainted: bool = False, project: str | None = None,
                    cwd: Path | None = None, *, facet: str = "design") -> dict[str, Any]:
        """Every decision as a flat table (`tainted` filters to the stale ones)."""
        return self.graph_list(project, cwd, facet=facet, tainted=tainted)

    def plan_list(self, all: bool = False, project: str | None = None,
                  cwd: Path | None = None, *, facet: str = "plan") -> dict[str, Any]:
        """The plan in topological, rank-tie-broken order."""
        return self.graph_list(project, cwd, facet=facet, all=all)

    async def design_add(
        self, title: str, content: str, deps: list[str] | None = None,
        project: str | None = None, sources: list[Any] | None = None,
        proposed: bool = False, cwd: Path | None = None,
        follows: list[str] | None = None, rests_on: list[str] | None = None,
        informed_by: list[str] | None = None, *, facet: str = "design",
    ) -> dict[str, Any]:
        """Record a design decision (see graph_add)."""
        return await self.graph_add(title, content, deps, project, sources, cwd, follows,
                                    rests_on, informed_by, facet=facet, proposed=proposed)

    async def plan_add(
        self, title: str | None = None, content: str = "", deps: list[str] | None = None,
        after: str | None = None, before: str | None = None,
        items: list[dict[str, Any]] | None = None, project: str | None = None,
        sources: list[Any] | None = None, cwd: Path | None = None,
        follows: list[str] | None = None, rests_on: list[str] | None = None,
        informed_by: list[str] | None = None, *, facet: str = "plan",
    ) -> dict[str, Any]:
        """Add one plan item, or a whole batch (`items`), ranked at the end unless
        after/before place them (see graph_add)."""
        return await self.graph_add(title, content, deps, project, sources, cwd, follows,
                                    rests_on, informed_by, facet=facet, after=after,
                                    before=before, items=items)


def _build_store(
    paths: Paths, config: Config
) -> tuple[Store, Callable[[], None] | None]:
    """Return (store, on_close). on_close releases what the store holds: the DuckDB
    file (so another process can open it), or the shared server's refcount.

    Every store is a rebuildable cache: a fresh or empty one is filled by the
    startup reconcile, which re-embeds what is on disk (no LLM)."""
    backend = config.store.backend
    if backend == "json":
        # Removed in 0.22: DuckDB ships in the base install, and the JSON file
        # was rewritten whole on every edit. The store is a cache, so nothing
        # is lost by switching; the startup reconcile fills the new one.
        print(
            '[crib] [store] backend = "json" is no longer supported; using duckdb. '
            "Remove the setting from config.toml.",
            file=sys.stderr,
        )
    elif backend != "duckdb":
        raise CribUserError(
            f"[store] backend = {backend!r} is not a store crib knows (duckdb)"
        )
    if config.duckdb.mode == "shared":
        if paths.root is not None:
            raise CribUserError(
                "confined mode (--root) runs an embedded store only: the shared "
                "store server lives outside the root. Set [duckdb] mode = "
                '"embedded" in the root\'s config.toml'
            )
        return _build_shared_duckdb(paths, config)
    if config.duckdb.mode != "embedded":
        raise CribUserError(
            f"[duckdb] mode = {config.duckdb.mode!r} is not a mode crib knows "
            "(embedded | shared)"
        )
    from .store_duckdb import DuckDBStore

    store = DuckDBStore.embedded(paths.duckdb_file)
    return store, store.close


def _build_shared_duckdb(
    paths: Paths, config: Config
) -> tuple[Store, Callable[[], None]]:
    """Refcount the crib DuckDB server via sharedserver, wait for it, connect.

    Reuse-or-start through sharedserver. The bind is checked BEFORE the
    launch so a non-loopback config never opens a listener. The first start
    fetches the Quack extension into crib's own extension dir, so it may take a
    while; later starts load it offline."""
    from . import sharedserver
    from .store_quack import (
        QuackStore,
        check_shared_bind,
        ensure_token,
        quack_uri,
        server_command,
    )

    c = config.duckdb
    check_shared_bind(c.host)
    token = ensure_token(paths.duckdb_token_file)
    ext = paths.duckdb_extension_dir
    command = server_command(
        paths.duckdb_file, c.host, c.port, paths.duckdb_token_file, ext
    )
    uri = quack_uri(c.host, c.port)

    def probe() -> None:
        QuackStore.ping(uri, token, ext)  # up and answering; no schema work

    if not c.launch:
        # Externally supervised: never start (or restart) it; just attach. A
        # restart by the supervisor is survived by the client's reconnect,
        # which waits for the server like the first attach does.
        def wait() -> None:
            try:
                sharedserver.wait_ready(probe, timeout=c.attach_timeout)
            except sharedserver.SharedServerError as e:
                raise CribUserError(
                    f"the crib DuckDB server is not answering at {uri} ({e}). It "
                    "is configured as externally managed ([duckdb] launch = "
                    "false): start it (`python -m crib.store_quack`, e.g. from a "
                    "combiner sharedServers entry), or set launch = true to let "
                    "crib start it"
                ) from e

        wait()
        store = QuackStore.connect(uri, token, ext, relaunch=wait)
        return store, store.close

    held = [0]  # sharedserver refcounts this crib holds; each one is released at close

    def attach() -> None:
        """Reuse-or-start the server and wait until it answers. Also the client's
        relaunch hook: a server that died is started again on the next op."""
        sharedserver.use(c.server_name, command, c.grace_period)
        held[0] += 1
        sharedserver.wait_ready(probe, timeout=180.0)

    def release() -> None:
        while held[0]:
            held[0] -= 1
            sharedserver.unuse(c.server_name)

    try:
        attach()
        store = QuackStore.connect(uri, token, ext, relaunch=attach)
    except Exception:
        release()  # don't leak the refcount on failure
        raise

    def close() -> None:
        store.close()
        release()

    return store, close
