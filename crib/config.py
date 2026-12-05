"""Config loading: global config.toml, .cribproject, .crib (DESIGN §6, §10)."""

from __future__ import annotations

import sys
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from .access import writable_from
from .errors import CribUserError
from .paths import check_project_name, confine, confined_root


def _warn(msg: str) -> None:
    print(f"[crib] {msg}", file=sys.stderr)


# Per-machine generation choice without editing config: these override
# [generate] profile / provider (a set, non-empty value wins). Setting the
# profile also clears a provider forced in config.toml, which would otherwise
# win over it silently. The daemon reads them from ITS environment (whatever
# launched it: the combiner, sharedserver, a shell).
GENERATE_PROFILE_ENV = "CRIB_GENERATE_PROFILE"
GENERATE_PROVIDER_ENV = "CRIB_GENERATE_PROVIDER"


def _generate_from_env(gen: GenerateConfig) -> None:
    """Apply $CRIB_GENERATE_PROFILE / $CRIB_GENERATE_PROVIDER to `gen`, noting
    which values came from the environment (`gen.from_env`)."""
    import os

    if profile := (os.environ.get(GENERATE_PROFILE_ENV) or "").strip():
        gen.profile, gen.provider = profile, None
        gen.from_env = (*gen.from_env, "profile")
    if provider := (os.environ.get(GENERATE_PROVIDER_ENV) or "").strip():
        gen.provider = provider
        gen.from_env = (*gen.from_env, "provider")


def _confined_locations(cfg: "Config") -> None:
    """In confined mode `$ROOT` names the root wherever it is mounted, so a
    bundle's stubs can point at `$ROOT/context/<p>` portably."""
    if (root := confined_root()) is not None:
        cfg.locations["ROOT"] = str(root)  # the root's own config can't move it


def _warn_unknown(config_file: Path, table: str, data: dict, known: set[str]) -> None:
    """One line naming the file, the table and every key we're ignoring — the
    only way a typo is ever noticed once it stops being fatal."""
    if unknown := sorted(k for k in data if k not in known):
        _warn(
            f"{config_file}: unknown key(s) in [{table}]: "
            f"{', '.join(unknown)} — ignored"
        )


def _table(kind: type, current: Any, data: dict, config_file: Path, table: str) -> Any:
    """Overlay a config table onto the defaults, keeping only keys `kind`
    actually declares (see `Config.load`)."""
    known = {f.name for f in fields(kind)}
    _warn_unknown(config_file, table, data, known)
    return kind(**{**vars(current), **{k: v for k, v in data.items() if k in known}})


@dataclass
class EmbedConfig:
    # "hash" = dependency-free dev embedder; "fe:<model>" = fastembed (ONNX,
    # Python < 3.15); "st:<model>" = sentence-transformers (torch, [st]);
    # "m2v:<model>" = model2vec static embeddings (numpy only, [m2v]).
    model: str = "hash"
    dim: int = 256  # only used by the hash embedder
    # torch device for the `st:` backend: "auto" (cuda→mps→cpu), or a forced
    # "cuda" / "mps" / "cpu". Ignored by the hash and fastembed backends.
    device: str = "auto"
    # Asymmetric retrieval: instruction prepended to QUERY text only (passages
    # stay raw) before embedding. None = auto (the canonical instruction for
    # English BGE models, "" for everything else); set "" to disable, or a
    # custom string. Only the query path changes, so no reindex is needed.
    query_prefix: str | None = None


@dataclass
class ChunkConfig:
    """How long sections are split for embedding. A section longer than
    `window_words` is cut into overlapping windows; `overlap_ratio` is the
    fraction of each window re-shared with its neighbour (so a knob set once
    holds steady if the window size changes). Changing either re-chunks notes —
    run `crib reindex` (or bounce the daemon) to apply to existing docs."""

    window_words: int = 320  # keep windows under the model's 512-token cap
    overlap_ratio: float = 0.20  # 0.0–<1.0; 0.20 => 64-word overlap at 320

    @property
    def overlap_words(self) -> int:
        # Clamp below the window so the windowing step can't stall.
        ratio = min(max(self.overlap_ratio, 0.0), 0.9)
        return min(round(self.window_words * ratio), self.window_words - 1)


@dataclass
class MemoryConfig:
    """Mirroring of Claude Code harness memory into crib projects (DESIGN §13).
    `watch` enables the daemon's live mirror over bound repos (opted in via
    `crib import-memory`); the one-shot `import-memory` works regardless."""

    watch: bool = True


@dataclass
class RetrieveConfig:
    """How `lookup`/`apropos` rank. `hybrid` blends the dense vector ranking with
    a BM25 lexical ranking by SCORE — dense-dominant fusion (`raw_cosine + beta ×
    minmax(bm25)`, beta=0.5 notes / 1.0 code), never RRF intra-project (measured:
    RRF's flat rank-space cannot move a raw cosine; see retrieve.py's module
    docstring). RRF is used ONLY cross-project, in code_lookup's fan-out, where
    per-project lists sit on incomparable scales.

    `rerank` folds a cross-encoder over the top `rerank_top_n` candidates into the
    (score-based, dense-dominant) fusion as a RANGE-MATCHED term — it reads (query,
    passage) jointly, fixing vocabulary-divergent queries that both dense and BM25 miss.
    ON by default: measured a clear lift on both the code and notes paths (the biggest
    single lever); costs one model inference per candidate (warm in the daemon, ONNX/CPU)
    and degrades gracefully to the fused order if the model is unavailable."""

    hybrid: bool = True
    rerank: bool = True
    rerank_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"  # small ONNX cross-encoder
    rerank_top_n: int = 20  # candidate pool to rerank
    # keyword_index labels folded into the BM25 corpus (§3.1): each names a
    # section-addressed keyword set under
    # <project>/keyword_index/<label>/<section_hash>.toml. Empty = none. Generate
    # with `crib elaborate <label>`; activate a subset here for retrieval.
    keyword_labels: list[str] = field(default_factory=list)
    # Weight of keyword_index tokens in BM25 relative to body tokens (1.0 = equal).
    # <1.0 damps them so generic LLM terms lift recall without reshuffling ranks;
    # 0.3 measured best on the eval harness.
    keyword_weight: float = 0.3
    # summary_index labels whose LLM rephrasings are embedded as alias vectors on
    # the dense side (§3), so a paraphrased query matches a section even with zero
    # shared tokens. Section-addressed under
    # <project>/summary_index/<label>/<section_hash>.toml. Generate with
    # `crib summarize <label>`.
    #
    # Once a REMOVAL CANDIDATE (docs/retrieval-and-adoption.md §5.5 verdict): against
    # the RRF-era rank-bonus wiring it never lifted recall (already saturated) and
    # moved MRR only marginally/inconsistently (0 to +0.025, sometimes negative),
    # while being the most expensive enrichment (an LLM call per section).
    # 2026-07-13: under the multi-vector MAX-merge (an alias match IS a dense match)
    # `summary` measured +0.013 MRR / +0.010 recall@3 over the shipped stack on the
    # n=1876 harvested gold set — a real but small lift.
    #
    # 2026-08-06: `asks` — doc2query-style QUESTIONS phrased in a user's words rather
    # than the section's jargon — measures an order of magnitude more on that same
    # n=1876 set, A/B'd with only this field varying:
    #
    #     summary          MRR 0.6370   recall@3 0.7004
    #     summary + asks   MRR 0.7165   recall@3 0.7830   (+0.0795 / +0.0826)
    #
    # and the movement is additive, not a reshuffle: of 1876 queries, 160 crossed
    # INTO top-3 against 5 that fell out (all 3 -> 4, i.e. at the cutoff), net +155.
    # It closes the vocabulary gap the body/`summary` embeddings miss — paraphrased
    # queries that share no tokens with the section they want.
    #
    # DEFAULTED ON because naming a label costs nothing on its own: retrieval over a
    # label with no generated records is a no-op, so this only takes effect for users
    # who have actually run `crib summarize`. GENERATION stays opt-in — that is where
    # the LLM cost lives, and the keyword_labels convention still holds there. Summary
    # labels ride the same write-path debounce + startup backlog + prune GC as
    # keyword_labels, so freshness is automatic once generated.
    summary_labels: list[str] = field(default_factory=lambda: ["summary", "asks"])
    # Alias-TRUST scale on the multi-vector merge: a section's dense score is
    # max(body cosine, alias cosine × summary_weight) — 1.0 treats an alias match
    # as a full dense match (the index-side design intent); below 1.0 discounts
    # LLM aliases relative to real body matches. (The old meaning — RRF list
    # weight — died with the rank-bonus port it parameterized.)
    summary_weight: float = 1.0
    # Weight of the hint agreement bonus (caller-supplied exact strings, each run
    # as its own lexical route): bonus = hint_weight × (routes agreeing / n_hints),
    # stacked on the blend. 0.15 = the summary-trust band; hints are OFF unless
    # the caller passes any — the weight only matters then. Measured-or-killed:
    # paired dumps under the eval protocol; a null at the 0.02 noise floor
    # deletes the feature (zvec-grep Transferable 1, "hints" not "anchors").
    hint_weight: float = 0.15
    # covpc-gate the notes BM25 arm (scale each doc's BM25 by the fraction of the
    # query's informative tokens its field contains) — the code path's answer to
    # diffuse sparse matches. MEASURED 2026-07-13 (n=1876): exactly neutral overall
    # and a pure segment trade — exact-phrase queries +0.021 MRR, paraphrase
    # queries −0.019 — so it stays OFF for notes, where paraphrase is the binding
    # constraint (code keeps its gate: terse identifier fields are the case it wins).
    keyword_coverage_gate: bool = False
    # How the resident code-index cache decides it's stale on a `code_*` query
    # (the cache keeps parsed symbols + description embeddings resident so a query
    # need not re-parse every TOML and re-embed every description):
    #   "scan"  — stat the symbol_index dir each query (catches ANY on-disk change,
    #             incl. an out-of-process `git pull`); also runs the lazy source
    #             mtime revalidation unless the code watcher already covers the
    #             project. Safe default.
    #   "trust" — invalidate only on an in-process index write (epoch bump) and
    #             rely on the code watcher for source edits. Fastest — no per-query
    #             stat sweep — and lossless WHEN the watcher is running; a
    #             `git pull` of the store isn't seen until the next in-process write.
    code_freshness: str = "scan"


@dataclass
class GenerateConfig:
    """LLM generation for `distill` and `elaborate` (knowledge-capture §2).

    Preferred: point `config` at an llmkit **providers/profiles** TOML (the same
    schema as `~/.config/zsh-ai/models.toml` — `[defaults]` / `[providers.<name>]`
    / `[profiles.<name>]`), then pick a provider per *purpose* (`distill`,
    `elaborate`) via a `profile`'s widget keys, or force one with `provider`.
    This is how the generation endpoints ("eps") are driven — many defined,
    selected by name/profile, switchable per machine.

    Fallback: if `config` is unset, the inline single-provider fields
    (adapter/model/endpoint/…) build one `Provider` directly. Needs the matching
    llmkit extra (`llmkit[bridge]` for openai, `[anthropic]`, `[google]`,
    `[claude]`)."""

    # When crib may generate (descriptions, keywords, summaries):
    #   "on"        whenever it needs to, including in the background (watcher
    #               edits, startup catch-ups, a query that finds code changed);
    #   "explicit"  only when asked (project_index, code_index, elaborate,
    #               summarize, distill): background work saves structure and
    #               leaves descriptions pending, counted in `status`;
    #   "off"       never; the generation verbs refuse.
    # Unset: "on" when generation is configured (a providers `config`, or an
    # inline adapter other than the Claude CLI fallback), else "explicit", so a
    # daemon nobody set up never drives the Claude CLI on its own.
    mode: str | None = None
    # providers/profiles file (llmkit format, like models.toml)
    config: str | None = None
    profile: str | None = None  # profile whose widget keys map purpose→provider
    provider: str | None = None  # force a named provider (wins over profile)
    # which of profile/provider came from $CRIB_GENERATE_PROFILE/_PROVIDER (set
    # by Config.load, never read from the file)
    from_env: tuple[str, ...] = ()
    # inline single-provider fallback (used only when `config` is unset)
    adapter: str = "claude_code"  # claude_code | openai-compatible | anthropic | google
    model: str | None = None
    endpoint: str | None = None
    api_key_env: str | None = None
    api_key: str | None = None
    def resolved_mode(self) -> str:
        """`mode`, or its default (see `mode`)."""
        if self.mode:
            if self.mode not in ("on", "explicit", "off"):
                raise ValueError(
                    f"[generate] mode must be on, explicit or off, not {self.mode!r}")
            return self.mode
        configured = bool(self.config) or self.adapter != "claude_code"
        return "on" if configured else "explicit"

    max_tokens: int = 8192  # inline-fallback default; keep generous — a low
    # cap truncates bulk structured output (the models.toml
    # providers set 8192 too; 2048/1024 cut batches mid-JSON)
    temperature: float = 0.2
    # per-call wall-clock cap (seconds) — a hung endpoint is abandoned, not left
    # to stall a batch; concurrency bounds parallel generation calls (network-
    # bound, so N-at-once cuts an elaborate pass wall-clock ~Nx).
    timeout: float = 90.0
    concurrency: int = 6
    # Whole-doc bulk authoring: one structured call per note (all its sections at
    # once, so the model can pick section-*distinctive* terms), with a per-section
    # mop-up for any section the bulk pass skipped. `bulk_max_sections` batches a
    # large note so the structured output fits `max_tokens` — the binding limit is
    # the model's output cap, so keep the provider's `max_tokens` generous (the old
    # implicit 1024 truncated batches; see models.toml). A batch that still overruns
    # or the model skips is caught by the mop-up, not lost. Set `bulk=false` for the
    # legacy one-call-per-section path.
    bulk: bool = True
    bulk_max_sections: int = 10
    # Deferred code-symbol describe (docs/code-symbol-index.md § Deferred describe):
    # a live edit persists STRUCTURE (symbols + call graph) immediately and queues the
    # per-symbol LLM description pass PER FILE with exponential backoff, so an edit
    # burst coalesces to one focused describe once the file settles. `base` is the
    # first delay; it doubles per re-edit up to `cap` (which also paces retries when
    # the LLM is down). Cold onboard and explicit `code_index` still describe inline.
    describe_backoff_base: float = 2.0
    describe_backoff_cap: float = 240.0
    # Startup catch-up budget: at most this many files' describes per daemon start
    # (each is one LLM call). The rest wait for later starts, and files that
    # already failed back off via the generation ledger (crib.genledger).
    backlog_budget: int = 50


@dataclass
class StoreConfig:
    """Which vector store backs the index (design: "Vector store moves to DuckDB on
    two paths"). `duckdb` (the default) is the DuckDB store, configured by the
    `[duckdb]` table, and the only store. chroma and the json store were removed
    in 0.22: every store is a rebuildable cache, so switching needs no
    migration; the startup reconcile re-embeds what's on disk."""

    backend: str = "duckdb"  # "duckdb" (the only store; "json" warns and uses it)


@dataclass
class DuckDBConfig:
    """The DuckDB store's two paths ([store] backend = "duckdb"). `embedded`: the
    daemon opens the file itself, one process per file. `shared`: a crib-owned
    server (`python -m crib.store_quack`, refcounted by sharedserver)
    serves the file over Quack and every crib process is a client. The server
    binds to loopback only, needs a token (a 0600 file beside the database), and
    is locked down so a token holder reaches only the store."""

    mode: str = "embedded"  # "embedded" | "shared"
    server_name: str = "crib-duckdb"
    grace_period: str = "1h"
    host: str = "127.0.0.1"  # loopback only; anything else is refused
    # 7734: crib's own 773x band (the MCP daemon is 7732).
    port: int = 7734
    # true: crib starts the server itself through sharedserver (refcounted).
    # false: an EXTERNAL supervisor runs it (e.g. a combiner sharedServers
    # entry running `python -m crib.store_quack`, which reads these same
    # settings); crib only attaches and waits up to `attach_timeout` for it.
    launch: bool = True
    attach_timeout: float = 60.0


PROTOCOLS = ("auto", "stateful", "stateless")
# Other spellings accepted for a protocol choice, mapped to its name.
PROTOCOL_SYNONYMS = {"2026-07-28": "stateless"}


def protocol_choice(value: object) -> str | None:
    """A `[daemon] protocol` value as its canonical name, or None when it isn't
    one. Compared as text: a bare TOML `2026-07-28` is a date literal, and
    reads as the same choice as the string."""
    text = str(value).strip()
    text = PROTOCOL_SYNONYMS.get(text, text)
    return text if text in PROTOCOLS else None


@dataclass
class DaemonConfig:
    """The long-lived `crib --mcp --http` process the CLI attaches to.

    It IS the MCP server: one warm process per machine, shared by Claude (over
    MCP) and the `crib` CLI (as an MCP client). sharedserver owns its lifecycle
    — refcount + grace keep it warm between CLI calls; `name`/`host`/`port` must
    match the sharedServer registration so everyone attaches to the same process.
    """

    enabled: bool = True
    name: str = "cribsheet"  # sharedserver name (== the MCP registration)
    host: str = "127.0.0.1"
    port: int = 7732  # crib's MCP band (the DuckDB server is 7734)
    grace_period: str = "1h"  # keep warm this long after the last client
    # The daemon's stderr, also written here (crib.diag): "auto" is
    # `<index dir>/daemon.log`, "" keeps no log. Rolls to `.1` past log_max_mb.
    log_file: str = "auto"
    log_max_mb: int = 5
    # File-event health (crib.watch.Watcher.start_probe): probe delivery every
    # watch_probe_s seconds (0: never); while degraded, sweep every
    # watch_catchup_s seconds in its place.
    watch_probe_s: float = 60.0
    watch_catchup_s: float = 120.0
    # Which MCP protocol revisions the daemon offers: "auto" offers both (a
    # client that asks with server/discover gets 2026-07-28, one that sends
    # initialize gets the stateful handshake); "stateful" offers only the
    # initialize handshake; "stateless" (or "2026-07-28") offers only the
    # 2026-07-28 revision and refuses initialize. crib
    # keeps no per-connection state, so every choice serves the same tools.
    protocol: str = "auto"

    def resolved_protocol(self) -> str:
        """`protocol`, checked (see `protocol`)."""
        proto = protocol_choice(self.protocol)
        if proto is None:
            raise ValueError(
                f"[daemon] protocol must be auto, stateful or stateless, "
                f"not {self.protocol!r}")
        return proto


@dataclass
class ToolsConfig:
    """Which tool SETS the MCP face exposes, per deployment (DESIGN: exposure).

    `expose` lists set NAMES (`notes/designs/plans/code/learnings/projects/
    memory`); empty = everything (the default, and what a pi session wants).
    The `system` set (status/ops/project_reconcile — the poll/meta surface)
    always rides along, filtered or not. The `crib serve --tools`
    comma-list overrides this file setting."""

    expose: list[str] = field(default_factory=list)


@dataclass
class Config:
    default_project: str = "default"
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    embed: EmbedConfig = field(default_factory=EmbedConfig)
    chunk: ChunkConfig = field(default_factory=ChunkConfig)
    retrieve: RetrieveConfig = field(default_factory=RetrieveConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    store: StoreConfig = field(default_factory=StoreConfig)
    duckdb: DuckDBConfig = field(default_factory=DuckDBConfig)
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    generate: GenerateConfig = field(default_factory=GenerateConfig)
    # `[elaborate.<label>]` / `[summarize.<label>]` tables → per-label prompt.
    # Built-in labels have defaults in crib/section_index.py; a config entry
    # overrides or defines a new label. `elaborate` → keyword_index (BM25),
    # `summarize` → summary_index (dense).
    elaborate: dict[str, dict[str, Any]] = field(default_factory=dict)
    summarize: dict[str, dict[str, Any]] = field(default_factory=dict)
    versions_keep: int = 20
    watch: bool = True
    # Named path roots → local absolute dirs, e.g. {"DEV": "~/Development"}.
    # Provenance paths are stored as portable `$NAME/rest` tokens against these
    # (HOME is always implied) so an imported note's `source_repo` reads the same
    # on every machine instead of conflicting on the absolute prefix (DESIGN §14).
    locations: dict[str, str] = field(default_factory=dict)
    # The projects this instance may WRITE; None = every project (crib/access.py).
    # $CRIB_WRITABLE (comma-separated) wins over the file.
    writable: list[str] | None = None
    # A read-only second projects dir (crib.paths.Paths.context_dir): a bundle's
    # context projects. `$LOCATION` tokens ($ROOT) expand.
    context_dir: str | None = None

    @classmethod
    def load(cls, config_file: Path) -> "Config":
        """Read `config.toml`, tolerating keys this version doesn't know.

        A typo'd (or newer-version) key must never be fatal: config is read by
        EVERY command, so a `TypeError` out of a dataclass constructor takes the
        whole tool down over one misspelling. Unknown keys are dropped with a
        warning that names file, table and key."""
        cfg = cls()
        if not config_file.exists():
            _generate_from_env(cfg.generate)
            cfg.writable = writable_from(cfg.writable)
            _confined_locations(cfg)
            return cfg
        try:
            data = tomllib.loads(config_file.read_text())
        except tomllib.TOMLDecodeError as e:
            raise CribUserError(f"{config_file}: invalid TOML — {e}") from e
        sub = {
            "embed": EmbedConfig,
            "chunk": ChunkConfig,
            "retrieve": RetrieveConfig,
            "memory": MemoryConfig,
            "store": StoreConfig,
            "duckdb": DuckDBConfig,
            "daemon": DaemonConfig,
            "generate": GenerateConfig,
            "tools": ToolsConfig,
        }
        if "chroma" in data:  # removed backend: say so once, don't call it a typo
            _warn(
                f"{config_file}: [chroma] is ignored: crib no longer supports chroma "
                "(the index lives in DuckDB, [store]/[duckdb]); delete the table"
            )
            data = {k: v for k, v in data.items() if k != "chroma"}
        _warn_unknown(config_file, "top level", data, {f.name for f in fields(cls)})
        if "default_project" in data:
            cfg.default_project = str(data["default_project"])
        if "versions_keep" in data:
            try:
                cfg.versions_keep = int(data["versions_keep"])
            except (TypeError, ValueError):
                _warn(
                    f"{config_file}: versions_keep must be a number, got "
                    f"{data['versions_keep']!r} — using {cfg.versions_keep}"
                )
        if "watch" in data:
            cfg.watch = bool(data["watch"])
        if isinstance(cd := data.get("context_dir"), str) and cd.strip():
            cfg.context_dir = cd
        if "writable" in data:
            w = data["writable"]
            if isinstance(w, list) and all(isinstance(x, str) for x in w):
                cfg.writable = list(w)
            else:
                _warn(f"{config_file}: writable must be a list of project names — ignored")
        for name, kind in sub.items():
            if t := data.get(name):
                if not isinstance(t, dict):
                    _warn(f"{config_file}: [{name}] must be a table — ignored")
                    continue
                setattr(
                    cfg, name, _table(kind, getattr(cfg, name), t, config_file, name)
                )
        # [daemon] protocol, as its canonical name (see protocol_choice); an
        # unknown value warns and falls back to "auto" (both revisions, a
        # superset of either pin) instead of failing every command.
        proto = protocol_choice(cfg.daemon.protocol)
        if proto is None:
            _warn(
                f"{config_file}: [daemon] protocol must be \"auto\", \"stateful\" "
                f"or \"stateless\", got {cfg.daemon.protocol!r}; using \"auto\""
            )
            proto = "auto"
        cfg.daemon.protocol = proto
        if isinstance(el := data.get("elaborate"), dict):
            cfg.elaborate = {
                str(k): dict(v) for k, v in el.items() if isinstance(v, dict)
            }
        if isinstance(sm := data.get("summarize"), dict):
            cfg.summarize = {
                str(k): dict(v) for k, v in sm.items() if isinstance(v, dict)
            }
        if isinstance(loc := data.get("locations"), dict):
            cfg.locations = {str(k): str(v) for k, v in loc.items()}
        _generate_from_env(cfg.generate)
        cfg.writable = writable_from(cfg.writable)
        _confined_locations(cfg)
        return cfg


@dataclass
class ProjectConfig:
    """`.cribproject` — per-project config living in the project's data dir."""

    name: str
    embed_model: str | None = None
    distill_prompt: str | None = None
    versions_keep: int | None = None
    # Set ⇒ this project's DATA tier (notes + their version ring) lives in a code
    # repo, at this portable `$LOCATION/rest` token (see `portable_path`). Written
    # by `project adopt`, cleared by `project release`. Machine-LOCAL: it is the
    # only way the daemon finds an adopted store without a cwd near the repo,
    # which is why it is recorded here and not only in the repo's `.crib`.
    store_root: str | None = None
    # Birth manifest, written by `project_create` (docs/surface.md — project
    # lifecycle). A namespace's origin becomes auditable the moment stores cross
    # machines: WHEN and on WHICH host it was born. Both default None so every
    # pre-create project loads unchanged — an absent manifest means "born
    # implicitly on first write", which is true.
    created: str | None = None
    host: str | None = None
    # Per-facet locations recorded from the repo's `.crib` `facets:` (the facet
    # registry's one location mechanism): noun -> {root: `$LOCATION/...` token,
    # glob, read_only, ids}. Machine-local for the same reason as store_root.
    mappings: dict[str, dict[str, Any]] | None = None
    # A TRANSIENT project (`project_create --transient`): made for one job and
    # discarded. Never git-synced (its dir carries a `*` .gitignore), no version
    # ring, not in the startup reconcile, deleted without .trash; when `expires`
    # (an ISO-8601 UTC time) passes, the daemon deletes it (a scheduled delete).
    transient: bool | None = None
    expires: str | None = None

    @classmethod
    def load(cls, path: Path, fallback_name: str) -> "ProjectConfig":
        if not path.exists():
            return cls(name=fallback_name)
        return cls.loads(path.read_text(), fallback_name, where=str(path))

    @classmethod
    def loads(cls, text: str, fallback_name: str, where: str = "<stub>") -> "ProjectConfig":
        """A stub from its text (a caller that reads it safely, crib.bundle)."""
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):  # hand-edited into something else
            _warn(
                f"ignoring {where}: expected a YAML mapping, got {type(data).__name__}"
            )
            return cls(name=fallback_name)
        return cls(
            name=data.get("name", fallback_name),
            embed_model=data.get("embed_model"),
            distill_prompt=data.get("distill_prompt"),
            versions_keep=data.get("versions_keep"),
            store_root=data.get("store_root"),
            created=data.get("created"),
            host=data.get("host"),
            mappings=m if isinstance(m := data.get("mappings"), dict) and m else None,
            # only a real YAML true counts ("false" as a string is not truthy)
            transient=(data["transient"] is True or str(data["transient"]).lower() == "true")
            if "transient" in data else None,
            expires=str(data["expires"]) if data.get("expires") else None,
        )

    def save(self, path: Path) -> None:
        """Write the known keys back as YAML. `.cribproject` was read-only until
        `project adopt` had to record a `store_root`, so this deliberately dumps
        only the fields this dataclass declares — a hand-added key it doesn't know
        would be dropped, which is why nothing but the migration verbs writes it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.dumps())

    def dumps(self) -> str:
        """The stub's YAML text (see `save`)."""
        data = {"name": self.name}
        for key in (
            "embed_model",
            "distill_prompt",
            "versions_keep",
            "store_root",
            "created",
            "host",
            "mappings",
            "transient",
            "expires",
        ):
            if (value := getattr(self, key)) is not None:
                data[key] = value
        return yaml.safe_dump(data, sort_keys=False)


@dataclass(frozen=True)
class FacetMapping:
    """One `.crib` `facets:` entry: where a facet's items live in this repo.

    `dir` is repo-relative (confined to the repo, like `store:`); `glob` picks
    the facet's files under it (relative to `dir`); a `read_only` mapping is
    indexed and searched but its verbs refuse to write; `ids` is how its items
    are identified: `stamp` writes an id into each file's frontmatter on first
    index (history survives renames), `derived` takes it from the relpath and
    writes nothing.

    A mapping with a `prefix` is ADDITIVE, not the facet's home: its files sit
    beside the facet's own items under that relpath namespace. That is what a
    repo's docs are: the notes facet mapped read-only, derived, under
    `sources/<repo>/`, with `globs` repo-root-relative (`docs:` is shorthand
    for exactly that mapping)."""

    noun: str
    dir: str
    glob: str = "**/*.md"
    read_only: bool = False
    ids: str = "stamp"
    prefix: str | None = None
    globs: tuple[str, ...] = ()

    @property
    def patterns(self) -> list[str]:
        """Its globs relative to the repo root."""
        rel = self.dir.strip("/")
        return [g if rel in ("", ".") else f"{rel}/{g}" for g in (self.globs or (self.glob,))]


@dataclass
class CribLink:
    """`.crib` — found at a code repo root; ties the repo to a crib project."""

    project: str
    paths: list[str] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    import_into: str | None = None
    root: Path | None = None  # dir the .crib was found in
    # Optional in-repo DATA store, repo-root-relative (e.g. `.crib/store`): this
    # repo carries its project's notes itself, committed with the repo. Declared
    # here (portable, travels with the checkout) and recorded per machine in the
    # global stub by `project adopt`. Validated on parse — see `store_dir`.
    store: str | None = None
    # Other crib projects this repo's code REFERENCES (cross-project xref):
    # project NAMES only, never paths — each machine resolves a ref to its own
    # local checkout via that project's `.source_root`, so the committed `.crib`
    # stays portable across differently-located clones.
    refs: list[str] = field(default_factory=list)
    # Per-facet locations (`facets:`), by noun — declared facets only, for now.
    facets: dict[str, FacetMapping] = field(default_factory=dict)

    def facet_dir(self, noun: str) -> Path | None:
        """A mapped facet's absolute directory in this repo (confined to it)."""
        m = self.facets.get(noun)
        if m is None or self.root is None:
            return None
        return confine(self.root, m.dir) if m.dir not in ("", ".") else self.root

    @property
    def store_dir(self) -> Path | None:
        """The absolute in-repo store dir, or None when `store:` is unset.

        Raises `ValueError` naming the offending value if the declared path is
        absolute or escapes the repo root — a `.crib` is hand-edited and travels
        between machines, so `store: /etc` or `store: ../../elsewhere` must be
        refused by NAME rather than silently planting a store outside the repo
        it claims to be part of (the same rule `confine` enforces everywhere else
        a caller-supplied relpath meets a store dir)."""
        if not self.store or self.root is None:
            return None
        return confine(self.root, self.store)

    def in_store(self, path: Path) -> bool:
        """Is `path` inside this repo's declared in-repo store?

        THE rule behind every enumeration point (`docs:` sweep, code sweep, code
        watcher): a path under the store never matches this `.crib`'s globs. The
        store holds the project's own NOTES, which crib indexes as notes keyed by
        their note relpath — so a `docs: ["**/*.md"]` reaching in would index each
        of them a SECOND time under a `sources/<repo>/…` key. Different chunk
        identity, so real duplicates and retrieval decoys, not hash-gated no-ops.
        Same treatment `.git`/`.versions` get, just declared rather than hardcoded.
        """
        try:
            # an exclusive mapping's dir is owned; a prefixed one (docs) sits
            # beside the facet's own items and owns nothing
            owned = [self.store_dir, *(self.facet_dir(n) for n, m in self.facets.items()
                                       if m.prefix is None)]
            p = Path(path).resolve()
            # a mapped facet's dir is crib-owned the same way (its files are
            # that facet's items, never docs or code too)
            return any(d is not None and p.is_relative_to(d.resolve()) for d in owned)
        except (ValueError, OSError):  # a `store:` that escapes the repo owns
            return False  # nothing; an unresolvable path is not ours

    @property
    def doc_patterns(self) -> list[str]:
        """Globs for docs indexed IN-SITU: the notes facet's prefixed mapping
        (`docs:`, or `facets: {note: ...}`; legacy `import:` as a fallback)."""
        m = self.facets.get("note")
        return m.patterns if m is not None and m.prefix is not None else []

    @classmethod
    def find(cls, start: Path) -> "CribLink | None":
        """Walk up from `start` looking for a usable `.crib` file.

        A `.crib` is a hand-edited file that can sit above ANY directory, so a
        malformed one must not raise: it would break every crib command run
        anywhere below it. A bad file is warned about and treated as absent —
        the walk continues upward.

        In confined mode (--root) there is none to find: a checkout's `.crib`
        may be the code under review, so it is never read (its project name,
        globs, refs, `store:` and boundaries alike); the trusted copy under the
        root is parsed directly (Crib._confined_link)."""
        from .paths import confined_root

        if confined_root() is not None:
            return None
        start = start.resolve()
        for d in (start, *start.parents):
            f = d / ".crib"
            if f.is_file() and (link := cls._parse(f, d)) is not None:
                return link
        return None

    @classmethod
    def _parse(cls, f: Path, d: Path) -> "CribLink | None":
        """One `.crib` → a link, or None (with a warning) if it can't be read,
        isn't a mapping, or names no project."""
        try:
            data = yaml.safe_load(f.read_text())
        except (yaml.YAMLError, OSError, UnicodeDecodeError) as e:
            _warn(f"ignoring malformed {f}: {e}")
            return None
        if data is None:
            data = {}
        if not isinstance(data, dict):
            _warn(f"ignoring {f}: expected a YAML mapping, got {type(data).__name__}")
            return None
        project = data.get("project")
        if not isinstance(project, str) or not project.strip():
            _warn(f"ignoring {f}: no `project:` name")
            return None
        link = cls(
            project=project.strip(),
            paths=_as_list(data.get("paths")),
            docs=_as_list(data.get("docs")),
            imports=_as_list(data.get("import")),
            import_into=data.get("import_into"),
            root=d,
            refs=_as_list(data.get("refs")),
            store=(
                str(s).strip() or None
                if isinstance(s := data.get("store"), str)
                else None
            ),
        )
        link.facets = _facet_mappings(f, d, data.get("facets"))
        if (globs := link.docs or link.imports) and "note" not in link.facets:
            # `docs:` is shorthand for the notes facet's prefixed mapping
            link.facets["note"] = _docs_mapping(d, tuple(globs))
        elif globs:
            _warn(f"{f}: `docs:` ignored — `facets.note` maps the docs")
        try:
            link.store_dir  # validate now, while we can name the file
        except ValueError as e:
            # Same contract as the rest of `.crib` parsing: a bad key is warned
            # about and dropped, never fatal — this file sits above someone's
            # whole tree, so raising would break every crib command run below it.
            # Dropping `store:` falls back to the global store; `project adopt`
            # then refuses with the reason rather than adopting a bogus path.
            _warn(f"{f}: ignoring `store:` — {e}")
            link.store = None
        _check_exclusive(f, link)
        return link


def _facet_mappings(f: Path, root: Path, raw: Any) -> dict[str, FacetMapping]:
    """`.crib` `facets:` → mappings. Same contract as the rest of `.crib`: a bad
    entry is warned about and dropped, never fatal."""
    from . import facets as _facets

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _warn(f"{f}: ignoring `facets:` — expected a mapping of facet: {{dir, ...}}")
        return {}
    out: dict[str, FacetMapping] = {}
    for noun, spec in raw.items():
        what = f"{f}: ignoring `facets.{noun}`"
        facet = _facets.get(str(noun))
        if facet is None:
            _warn(f"{what} — no such facet ({', '.join(_facets.nouns())})")
            continue
        if facet.noun == _facets.HOME and isinstance(spec, dict):
            # notes take the docs form (read-only, derived, under sources/<repo>/)
            if spec.get("read_only", True) is not True or spec.get("ids", "derived") != "derived":
                _warn(f"{what} — notes are mapped read-only with derived ids (docs)")
                continue
            if bad := set(spec) - {"dir", "glob", "globs", "read_only", "ids"}:
                _warn(f"{what} — unknown keys {sorted(bad)}")
                continue
            globs = spec.get("globs") or ([spec["glob"]] if spec.get("glob") else [])
            m = _docs_mapping(root, tuple(_as_list(globs)) or ("**/*.md",),
                              str(spec.get("dir") or "."))
            try:
                confine(root, m.dir) if m.dir not in ("", ".") else root
            except ValueError as e:
                _warn(f"{what} — {e}")
                continue
            out[m.noun] = m
            continue
        if not isinstance(spec, dict) or not isinstance(spec.get("dir"), str):
            _warn(f"{what} — expected {{dir: <repo-relative dir>, glob?, read_only?, ids?}}")
            continue
        if bad := set(spec) - {"dir", "glob", "read_only", "ids"}:
            _warn(f"{what} — unknown keys {sorted(bad)}")
            continue
        ids = spec.get("ids", "stamp")
        if ids not in ("stamp", "derived"):
            _warn(f"{what} — ids is stamp or derived, not {ids!r}")
            continue
        glob = str(spec.get("glob") or "**/*.md")
        if not spec.get("read_only") and not writable_glob(glob):
            _warn(f"{what} — a writable mapping's glob is `*<suffix>` or "
                  f"`**/*<suffix>` ending in .md (crib names new items to match), "
                  f"not {glob!r}")
            continue
        if facet.builtin and (ids != "stamp" or spec.get("read_only")):
            # decisions, plans and learnings are written by their own verbs
            _warn(f"{what} — a built-in pillar maps writable, with stamped ids")
            continue
        m = FacetMapping(str(noun), spec["dir"].strip(), str(spec.get("glob") or "**/*.md"),
                         bool(spec.get("read_only", False)), ids)
        try:
            confine(root, m.dir)
        except ValueError as e:
            _warn(f"{what} — {e}")
            continue
        out[m.noun] = m
    return out


def writable_glob(glob: str) -> bool:
    """A glob crib can name new items under: `*<suffix>` or `**/*<suffix>`,
    the suffix ending in `.md` with no wildcards (`*.md`, `**/*.dec.md`)."""
    import re

    return re.fullmatch(r"(\*\*/)?\*[^/*?\[\]]*\.md", glob) is not None


def _check_exclusive(f: Path, link: CribLink) -> None:
    """Drop (with a warning) each exclusive mapping whose dir can't be the
    facet's own (see `_mapping_conflict`); the earlier one in `.crib` wins. A
    prefixed mapping (docs) owns nothing, so it is never in conflict."""
    if link.root is None:
        return
    root = _resolved(link.root)
    try:
        store = _resolved(link.store_dir) if link.store_dir is not None else None
    except ValueError:
        store = None
    taken: list[tuple[str, Path]] = []
    for noun, m in list(link.facets.items()):
        if m.prefix is not None:
            continue
        d = link.facet_dir(noun)
        d = _resolved(d) if d is not None else root
        if why := _mapping_conflict(m, d, root, store, link.store, taken):
            _warn(f"{f}: ignoring `facets.{noun}` — {why}")
            del link.facets[noun]
        else:
            taken.append((noun, d))


def _mapping_conflict(m: FacetMapping, d: Path, root: Path, store: Path | None,
                      store_name: str | None, taken: list[tuple[str, Path]]) -> str | None:
    """Why `m` (resolved to `d`) can't be its facet's own dir, or None: the repo
    root itself (every markdown file in the repo would become the facet's,
    stamped, and moved by `release`), anything under `.git`, overlapping the
    `store:` dir, or nested in / containing / equal to another mapping's."""
    rel = d.relative_to(root) if d.is_relative_to(root) else None
    if rel is None:
        return (f"dir {m.dir!r} resolves outside the repo ({d}: a symlink?); "
                "map the facet to a directory inside it")
    if rel == Path("."):
        return (f"dir {m.dir!r} is the whole repo; map the facet to a directory "
                "of its own (e.g. `dir: workflows`)")
    if rel.parts[0] == ".git":
        return f"dir {m.dir!r} is inside .git"
    if store is not None and (d.is_relative_to(store) or store.is_relative_to(d)):
        return (f"dir {m.dir!r} overlaps `store: {store_name}` (the store holds the "
                "pillars it doesn't map; a mapped facet needs a dir outside it)")
    for other, o in taken:
        if d.is_relative_to(o) or o.is_relative_to(d):
            return f"dir {m.dir!r} overlaps facets.{other}'s; each facet needs its own dir"
    return None


def _docs_mapping(root: Path, globs: tuple[str, ...], dir: str = ".") -> FacetMapping:
    """A repo's docs as the notes facet's mapping: read-only, ids derived from
    the relpath, under `sources/<repo>/` (the sources registry's prefix)."""
    from . import facets as _facets
    from .sources import SRC_PREFIX

    return FacetMapping(_facets.HOME, dir, read_only=True, ids="derived",
                        prefix=f"{SRC_PREFIX}{root.name}/", globs=globs)


def _as_list(v: Any) -> list[str]:
    """A `.crib` list field, forgiving of the single-string spelling."""
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [str(x) for x in v]
    return []


def _resolved(p: Path) -> Path:
    """`resolve()` that never raises (a broken symlink, a vanished parent)."""
    try:
        return p.resolve()
    except OSError:
        return p


def _location_roots(locations: dict[str, str]) -> list[tuple[str, Path]]:
    """Configured roots plus the built-in HOME, each in BOTH its raw and
    symlink-resolved form, longest path first so a nested named root (`$DEV`
    under `$HOME`) wins the greedy match.

    Both forms matter because the two sides of the comparison come from
    different places: `~/Development` may be a symlink while a provenance path
    arrives already resolved (or the reverse — macOS hands out `/tmp` for
    `/private/tmp`). Matching only the literal spelling silently drops the path
    out of its own root, which is exactly the conflict `$LOCATION` prevents."""
    pairs: list[tuple[str, Path]] = []
    seen: set[tuple[str, Path]] = set()
    for name, p in (*locations.items(), ("HOME", str(Path.home()))):
        root = Path(p).expanduser()
        for form in (root, _resolved(root)):
            if (name, form) not in seen:
                seen.add((name, form))
                pairs.append((name, form))
    return sorted(pairs, key=lambda kp: len(str(kp[1])), reverse=True)


def portable_path(p: str | Path, locations: dict[str, str]) -> str:
    """Rewrite an absolute path to a machine-portable `$NAME/rest` token by
    substituting the longest matching configured location (HOME built in). Falls
    back to the plain string when nothing matches — better a stable, if
    non-portable, value than a crash."""
    ap = Path(p).expanduser()
    rp = _resolved(ap)
    # raw first: when both forms sit under the root, the literal one is the
    # spelling the caller meant (an inner symlink shouldn't rewrite the tail).
    candidates = [ap] if rp == ap else [ap, rp]
    for name, root in _location_roots(locations):
        for cand in candidates:
            try:
                rel = cand.relative_to(root)
            except ValueError:
                continue
            return f"${name}" if rel == Path(".") else f"${name}/{rel.as_posix()}"
    return str(ap)


def expand_location(token: str, locations: dict[str, str], _depth: int = 0) -> Path:
    """Expand a `$NAME/rest` token back to a local absolute path. The inverse of
    `portable_path`; an unknown name or a non-token is returned verbatim. A
    location may itself be a token (a bundle's `CONTEXT = "$ROOT/context"`):
    it is expanded in turn, a few levels deep at most (a cycle stops there)."""
    if not token.startswith("$"):
        return Path(token)
    head, _, rest = token[1:].partition("/")
    if head in locations:  # a configured location wins, HOME included
        value = locations[head]
        root: Path | None = (
            expand_location(value, locations, _depth + 1)
            if value.startswith("$") and _depth < 4 else Path(value).expanduser())
    elif head == "HOME":
        root = Path.home()
    else:
        root = None
    if root is None:
        return Path(token)
    return root / rest if rest else root


def resolve_project(
    cfg: Config,
    explicit: str | None,
    cwd: Path | None = None,
) -> str:
    """Project precedence (DESIGN §6): explicit arg -> .crib -> default.

    Whichever source wins, the name is validated here — it becomes a directory
    under `projects/`, and it comes from a tool argument or someone's `.crib`."""
    if explicit:
        return check_project_name(explicit)
    if confined_root() is not None:
        # confined mode takes NOTHING from a checkout's .crib (it may be the
        # code under review): the project is named, or it isn't resolved
        raise CribUserError(
            "confined mode (--root): name the project (project=<name> / -p); "
            "a checkout's .crib is never read")
    if cwd is not None and (link := CribLink.find(cwd)):
        return check_project_name(link.project)
    return check_project_name(cfg.default_project)
