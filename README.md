<p align="center">
  <img src="docs/images/cribsheet-logo-v2@2x.png" alt="cribsheet logo" width="200">
</p>

<h1 align="center">cribsheet</h1>

<p align="center"><em>persistent memory for your AI — plain markdown on disk, semantically indexed</em></p>

Your AI assistant forgets everything between sessions. **cribsheet** gives it a
durable, searchable memory — as plain markdown files you own, not a black box —
that persists across sessions and is shared across every agent and tool you run.

It remembers three kinds of things:

- **Notes** — conventions, gotchas, hard-won facts. Written as markdown, found by
  meaning (semantic + keyword search), not just exact words.
- **Code** — a symbol index of your repos: every function/class/method with an LLM
  "what it does" description, a real call graph (who calls what), and any durable
  *learnings* you pin to a symbol. It answers the questions `grep` can't — *find
  this by concept*, *what calls this*, *what does this do* — across files.
- **Decisions and plans** — settled design choices and work items as a *graph*, not
  prose: each records what it rests on, so an edit anywhere names what it just put
  out of date, and a plan outlives the session that wrote it.

Disk is the source of truth; the vector index is a derived, rebuildable cache. One
warm process serves your editor (over MCP) and your terminal (`crib <noun> <verb>`) alike.

> `crib` = the command. `cribsheet` = the project. See **[DESIGN.md](DESIGN.md)**
> for the full architecture.

## Why

- **Agents forget. Memory should be durable and shared.** A decision you made last
  week, in another repo, in another tool's session, is one `lookup` away — because
  it's the same markdown tree behind every agent.
- **`grep` can't answer "what does this do" or "what calls this."** The code index
  answers by *intent* and traces the real call graph, so an agent (or you) finds
  code by concept and understands its neighbourhood in one call.
- **`grep` can't tell you what a change *invalidates*, either.** Design decisions and
  plan items carry dependency edges, so a decision knows what it rests on and what
  rests on it: change one and you're told, with the chain, which decisions just went
  stale — and finishing a plan item names what it just unblocked. Prose in a file
  can't make that promise; the graph can.
- **It's plain markdown you own.** No proprietary store — edit notes in your own
  editor, diff them in git, sync them across machines. The index rebuilds itself.
- **Built to actually get used.** The hard part of memory isn't storing — it's
  *recall at the right moment*. cribsheet ships the delivery layer: a one-line
  directive that keeps the habit in context, plugins that wire it into Claude Code,
  and an always-warm daemon so a lookup is never the slow path.

## Quickstart

**1 — Install** — cribsheet is on PyPI; `uv` (or `pipx`) puts `crib` on your PATH
with the heavy deps isolated:

```bash
uv pip install cribsheet     # or: uv tool install cribsheet  ·  pipx install cribsheet
```

crib needs Python 3.14 or newer (`uv tool install` and `uvx` fetch one for you).

That's the complete product — store, ONNX embedder (no torch), MCP server + warm
daemon, watcher, and generation (polyllmkit, pulled from PyPI). Two extras:
`[st]`, the torch embedder (host-specific wheels), and `[m2v]`, model2vec static
embeddings (numpy only). No submodule dance — `vendor/llmkit` is only for
hacking on llmkit itself.

On **Python 3.15** the ONNX parts (fastembed: the reranker and `fe:` embedders)
aren't installed yet, because onnxruntime has no 3.15 wheels. crib still installs
and runs there; with `[st]` (torch) installed, it uses the same models through
sentence-transformers instead:

- the **reranker** runs the same model (identical scores);
- a **`fe:` embedder** runs the same model name. For `BAAI/bge-*` models the
  vectors are the same, so an existing store is kept as is; any other `fe:`
  model is re-embedded once under `st:<model>`, since its vectors may differ.
  Either way crib warns at startup: set `[embed] model = "st:<model>"` in
  `config.toml` so the setting matches what runs (for a `BAAI/bge-*` model
  that switch re-embeds once). A model sentence-transformers can't load
  either falls back to the hash embedder on an empty store, or refuses to
  start on a store with vectors, naming the fix.

`[m2v]` embeds with no runtime at all. Without `[st]`, lookups skip the rerank,
and a `fe:` embedder takes that last path.

<details><summary>Dev install (editable venv / uv)</summary>

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e .                        # deps (incl. polyllmkit) from PyPI

uv sync                                 # or: uv pip install -e .

# the torch embedder + llmkit's native LLM adapters (polyllmkit from PyPI):
pip install -e '.[st]' 'polyllmkit[md,bridge,anthropic,google,claude]'

# hacking on llmkit itself: overlay the submodule editable (uv sync restores git)
git submodule update --init && pip install -e ./vendor/llmkit
```
</details>

**2 — Wire it into Claude Code.** One plugin installs the MCP server, the `/crib`
command, and the "reach for memory" directive:

```bash
claude plugin marketplace add georgeharker/cribsheet
claude plugin install cribsheet
```

**The plugin needs nothing installed by hand.** It fetches
[`sharedserver`](https://github.com/georgeharker/sharedserver) (prebuilt — no Rust
toolchain) and `crib` itself on first use if they aren't already present; `curl` and
[`uv`](https://docs.astral.sh/uv/) are the only prerequisites. sharedserver keeps
**one warm crib** serving every session, and it's the same process the CLI attaches to.

Anything you've installed yourself wins: a `crib` or `sharedserver` already on `PATH`
is used as-is, and `$CRIB_BIN` / `$SHAREDSERVER_BIN` are honoured without being
second-guessed. `/crib` goes through the same resolution as the backend, so the CLI and
the MCP server can never disagree about which `crib` they mean.

**On OpenCode?** The counterpart plugin lives in
[`plugins/opencode`](https://github.com/georgeharker/cribsheet/tree/main/plugins/opencode) and does the same three
things (MCP server on `:7732`, `/crib` command, reach-for-crib directive). Add it to
your `opencode.json`:

```json
{ "plugin": ["@geohar/opencode-cribsheet@latest"] }
```

Full options are in the plugin's [README](https://github.com/georgeharker/cribsheet/blob/main/plugins/opencode/README.md); the
`MCP_COMBINER` switch below applies to it too.

**On Pi?** [Pi](https://pi.dev) needs **[`pi-mcp-adapter`](https://pi.dev/packages/pi-mcp-adapter)**
(`pi install npm:pi-mcp-adapter`) plus the `@geohar/pi-cribsheet` extension in
[`plugins/pi`](https://github.com/georgeharker/cribsheet/tree/main/plugins/pi), which does the same three things
(MCP server on `:7732`, `/crib` command, reach-for-crib directive). Point the adapter at
crib with a one-line `mcp.json` ([`plugins/pi/mcp.json.example`](https://github.com/georgeharker/cribsheet/tree/main/plugins/pi/mcp.json.example))
and load the extension via `~/.pi/agent/extensions/` or `settings.json`. Full options
(`PI_CRIBSHEET_*`) are in the plugin's [README](https://github.com/georgeharker/cribsheet/blob/main/plugins/pi/README.md);
the `MCP_COMBINER` switch below applies to it too (combiner-served → directive + `/crib`
only).

**The plugin writes to your user-scope MCP config** (`claude mcp add|remove`) rather
than declaring a server in its manifest — that is what lets one plugin serve both
deployments, and it means crib appears in `claude mcp list` as a user server you can
inspect or remove.

**Already have crib served another way?** If an aggregator such as
[mcp-companion](https://github.com/georgeharker/mcp-companion) already proxies
crib's tools, a second registration would mount every tool twice. Set the switch
**once**, machine-wide, and the plugin registers nothing — you still get `/crib` and
the directive:

```sh
# ~/.zshenv — must be set before Claude Code starts
export MCP_COMBINER=1                    # a combiner serves my MCPs…
export MCP_COMBINER_SERVES_CRIBSHEET=0   # …except crib — per-backend override, wins
```

It's a **global toggle, not per-session**, and it converges both ways: setting it
removes crib's registration, unsetting it restores it. A change lands in the *next*
session. Details: [docs/plugin-mcp-registration.md](docs/plugin-mcp-registration.md).

Prefer to wire it by hand? Copy [`DIRECTIVE.md`](https://github.com/georgeharker/cribsheet/blob/main/DIRECTIVE.md) (the always-on
directive every plugin injects) into your global `$CLAUDE_CONFIG_DIR/CLAUDE.md`,
or your client's equivalent: it is what keeps the habit in context (tool
descriptions alone load too late to form it).

The directive names the cues; the detail is the `crib-memory` skill (see
[The crib-memory skill](#the-crib-memory-skill)).

**3 — Set up generation (recommended).** crib uses an LLM to write a one-line
description and search keywords for every code symbol, and optional summaries of
your notes. They are what let `code lookup` find a function by what it does rather
than what it's called. Point crib at a provider once:

```bash
crib generate setup     # finds the providers this machine has, asks which, writes the config
crib generate test      # one small call per purpose: is the key good, does it reply?
```

`setup` looks for API keys in your environment (`OLLAMA_API_KEY`,
`OPENCODE_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`), a local
OpenAI-compatible server (Ollama, llama-swap), the `claude` CLI, and providers
you already defined for zsh-ai. It shows the change to
`~/.config/crib/models.toml` and `~/.config/crib/config.toml` as a diff, backs both
up, and writes them only when you say yes.

Without a provider, crib still indexes code structure (names, signatures, calls),
but generates nothing in the background (`[generate] mode = "explicit"`): symbols
wait for a description until you configure one and run `crib project index`.
`crib status` counts what is waiting. Details:
[docs/generate.toml.example](docs/generate.toml.example).

To pick the profile per machine without editing either file, set
`CRIB_GENERATE_PROFILE` (a profile in `models.toml`; it also clears any
`[generate] provider`) or `CRIB_GENERATE_PROVIDER` (one named provider). They
override `config.toml` when set and not blank. Set them where the crib daemon is
launched (your MCP client's or combiner's server environment, or the shell
profile it inherits), then restart the daemon: config is read once at
startup. `crib generate test` and `crib status` show the values in use and
say which came from the environment.

**4 — Use it.** The CLI verbs mirror the MCP tools, so anything Claude does you can
do too:

```bash
# notes
crib note store "The store server is refcounted by sharedserver." -p notes  # remember a fact
crib note lookup "how is the store server managed" -p notes                # find it by meaning
crib note apropos "how is the store server managed" -p notes               # hits as full sections

# code — onboard a repo, then ask it questions grep can't answer
cd ~/Development/myrepo
crib project setup                                # index code + docs (one call)
crib code lookup "combine ranked lists"           # find a symbol by CONCEPT
crib code dossier LexicalCache.get                # everything about one symbol
crib code graph reciprocal_rank_fusion            # walk the call graph (pstree)
crib learning add reciprocal_rank_fusion \
     "fuses by RANK, not score — robust to scale differences"   # pin a learning to it

# decisions & plans — what was settled, and the work that rests on it
crib design add "Content-hash gating is the only write/watcher coordination" \
     "One idempotent, hash-gated index path under a per-path lock." \
     --dep "Disk is truth, the index is a rebuildable cache" -p cribsheet
crib design check -p cribsheet          # what a change put out of date, and why
crib plan add "Backfill section hashes for existing citations" -p cribsheet
crib plan next -p cribsheet             # "where was I" — this session or a later one

# project lifecycle — deliberate birth / rename / fenced delete
crib project create toucan --store .crib-store -P ~/Development/toucan
                                        # born IN-REPO (skeleton + birth manifest
                                        # + the repo's .crib store declaration)
crib project rename toucan toucan2      # ids + ring survive; re-embeds
crib project delete toucan2             # confirmed in the terminal; → .trash
```

That's the loop: **store what's worth keeping, look it up by meaning, onboard a repo
and explore it by concept, and settle a decision where the graph can tell you later
what depends on it.** An agent that hits an unindexed repo self-diagnoses toward
`project setup`, runs it, and carries on.

## The crib-memory skill

The always-on directive is short: it names the cues. The detail behind them
(verb tables, how decision deps and taint work, the plan facet, importing a
doc, learnings) is the **`crib-memory`** skill, shipped inside the cribsheet
package. The server serves it (`skill://crib-memory/SKILL.md`) to clients that
read MCP skills.

**Without mcp-combiner**, install it into your client's skills folder yourself:

| how | where it installs |
|---|---|
| `/cribsheet:skill` in Claude Code | `$CLAUDE_CONFIG_DIR/skills`, else `~/.claude/skills` |
| `/crib skill` in Pi | `~/.agents/skills` |
| `crib skills install --target claude` | as `/cribsheet:skill` |
| `crib skills install --target agents` | `~/.agents/skills` (Pi, OpenCode and other Agent Skills clients) |
| `crib skills install` (`--target all`, the default) | both |

`crib skills uninstall` and `crib skills status` take the same `--target`, and
the slash commands take the same actions (`/cribsheet:skill status`,
`/crib skill uninstall`). OpenCode has no slash command for it: run
`crib skills install`, since OpenCode reads both folders. A newly installed or
updated skill loads from the client's **next session**. Each install carries an
`.installed-by` marker, so `crib skills` only ever updates or removes its own
copy.

**Behind mcp-combiner**, the combiner handles the skill for you: it appears as
`skill://cribsheet/crib-memory/SKILL.md`; Pi loads it live in each chat, and
Claude Code and OpenCode get it synced at session start. The standalone
installer leaves the combiner's copy alone.

## The surface

Every command reads as **`crib <noun> <verb>`** (and the matching MCP tool
`<noun>_<verb>`) — seven nouns, each with its own verbs:

![The command surface — note / design / plan / code / learning / project / memory and their verbs](docs/images/command-surface.png)

Every capability, its CLI form, its MCP tool, and a one-liner lives in
**[docs/surface.md](docs/surface.md)** — the full reference. Grouped by task:

| | notes | code | decisions & plans |
|---|---|---|---|
| **find** | `note lookup` / `note apropos` (full sections) | `code lookup` (concept ⊕ name), `code dossier`, `code graph`/`xref` | `design lookup`/`read`/`tree`, `plan list`/`next` |
| **write** | `note store`, `note append`, `note edit`, `note forget`, `note move` | `learning add`/`edit`/`forget` | `design add`/`edit`/`append` (`--dep`), `plan add`/`status` |
| **onboard** | `note import` (files → memory), `note import-memory` | `project setup` / `index` / `status` | `design import` / `plan import` (extract from a doc) |
| **housekeeping** | `note reindex`, `project reconcile`, `note versions`, `note restore`, `memory history` | `learning report`, `learning rehome` | `design check` / `reaffirm` / `promote` / `supersede` |

Notes and code share one store, so `lookup` surfaces a repo's docs alongside your
stored knowledge. A repo's `.crib` file ties it to a project and declares which
source and docs to index (docs are indexed **in-situ** — the repo stays the master;
crib holds only the index).

Decisions and plan items live in their own pillar stores — sibling `design/` and
`plans/` dirs sharing the note-store machinery but never the note search — and the
facet verbs are the way in, because only they speak the dependency edges. Who owns
which bytes, and which verbs may write them, is [docs/storage.md](docs/storage.md).

By default a verb attaches to the **warm daemon** (the same process the MCP server
runs), so it's fast; `--no-daemon` runs in-process, `--json` gives machine output.

On a colour terminal, query and list output is styled by what each part is:
ranks dim, names and titles bold, kinds magenta, statuses by value, warnings
yellow, and file paths cyan and clickable where the terminal supports links.
Piped output is plain text, unchanged. `--color auto|always|never` overrides the
detection, `NO_COLOR` turns it off, and any role can be restyled in the
`[styles]` section of `$CRIB_THEME_FILE` (e.g. `crib.path = blue underline`;
the roles are listed in [`crib/style.py`](crib/style.py)).

## Going further

- **Run the MCP server** — the plugin (Quickstart) is the easy path: it registers
  crib and keeps it warm for you. To run it yourself instead: `crib --mcp` (stdio) or
  `crib serve --http --port 7732`, registered as a
  [`sharedserver`](https://github.com/georgeharker/claude-sharedserver)-backed HTTP
  MCP so one warm crib serves every client (and the same process the CLI attaches
  to). Set `MCP_COMBINER=1` (or `MCP_COMBINER_SERVES_CRIBSHEET=1`) when something
  else already serves crib — a combiner, or your own external process — and the
  plugin will stand down rather than register a second copy.
- **Share across machines** — the data dir is a git repo; notes sync via plain git
  with a frontmatter-aware merge driver so provenance never conflicts:
  ```bash
  crib memory sync --remote git@host:notes.git   # first machine: create + push
  crib memory setup --remote git@host:notes.git  # every other: init + merge driver + pull
  crib memory sync                               # thereafter: commit + pull + push
  ```
  Full walkthrough: [docs/resume-on-new-machine.md](docs/resume-on-new-machine.md).
- **Your own kinds of item** — declare facets of your own (workflows, review
  findings, tickets, incidents) in `~/.config/crib/facets.toml`: each gets its
  own store, search, typed fields and tools (`routine_add`, `crib routine
  lookup`), and a repo can map one onto a directory of its own. `crib facets
  init` writes a commented starter; [docs/facets.md](docs/facets.md) has the
  rest.
- **Mirror Claude's own memory** — `crib note import-memory` (MCP: `note_import_memory`,
  so an agent can do it too) mirrors Claude Code's harness `memory/*.md` into crib
  (host-namespaced) and live-syncs it, so it's searchable alongside everything else.
- **Configure** — `$XDG_CONFIG_HOME/crib/config.toml` picks the embedder, retrieval
  mode, daemon, and backends; `crib info` prints the resolved paths. The defaults are
  sensible — a minimal override:
  ```toml
  [embed]
  model = "hash"          # or "fe:BAAI/bge-small-en-v1.5" (fastembed), "st:<model>",
                          # "m2v:minishlab/potion-base-8M" (model2vec, [m2v])
  [retrieve]
  hybrid = true           # dense ⊕ BM25, RRF-fused; rerank = true adds a cross-encoder
  [store]
  backend = "duckdb"      # the only store (the default; may be omitted)
  [duckdb]
  mode = "embedded"       # "embedded" | "shared" (a loopback DuckDB server via sharedserver)
  # store details and upgrading from chroma: docs/vector-store.md, docs/migrating-to-duckdb.md
  [locations]
  DEV = "~/Development"   # provenance paths stored as $DEV/… so they sync clean
  ```
  Language-server and generation-provider examples:
  [`docs/lsp.json.example`](docs/lsp.json.example),
  [`docs/generate.toml.example`](docs/generate.toml.example).

## Authentication (optional)

When crib runs as an **HTTP daemon** (`crib serve --http` / behind a bridge) its
`/mcp` endpoint is **unauthenticated by default** — fine on loopback, but open the
moment you bind beyond `127.0.0.1`, or on a shared machine. Set
**`CRIBSHEET_AUTH_TOKEN`** and every request to `/mcp` must present
`Authorization: Bearer <token>`; a missing/wrong token gets a plain `401` (no
`WWW-Authenticate`, so standards clients don't drift into OAuth). Unset ⇒ open
(unchanged); `/health` stays open.

The `crib` CLI presents the same token automatically when it's set, so nothing
changes for local use. When crib runs behind the
[mcp-combiner](https://github.com/georgeharker/mcp-companion), give the combiner
the token in crib's `servers.json` entry:
`{"auth": {"bearer": "${CRIBSHEET_AUTH_TOKEN}"}}`. (The gate is
`crib/inbound_auth.py`, vendored byte-identical from the combiner.)

When crib runs **standalone** — its plugins register the MCP server directly with the
client, no combiner — setting `CRIBSHEET_AUTH_TOKEN` in the environment you launch the
client from is all you need: each plugin presents the bearer on the MCP connection
automatically (since **v0.10.1**), gated on the token (unset ⇒ no header, as before):

- **Claude Code** — the SessionStart hook registers with `claude mcp add … -H
  "Authorization: Bearer $CRIBSHEET_AUTH_TOKEN"`. The hook runs with the full
  environment (unlike a `headersHelper`, which Claude Code strips `*TOKEN*`-named vars
  from), so it bakes a static header — no per-connection helper. It reconciles
  url+header on every start, so rotating or unsetting the token converges without
  re-adding when nothing changed.
- **OpenCode** — the plugin's config hook adds the `Authorization` header to its `mcp` entry.
- **Pi** — run `/crib install-config` to write a pi-mcp-adapter `mcp.json` entry wired with
  `auth:"bearer", bearerTokenEnv:"CRIBSHEET_AUTH_TOKEN"` (pi-mcp-adapter has no runtime hook).

## How it works

The short version: every write funnels through one idempotent, content-hash-gated
index path under a per-path lock, so races degrade to redundant work, never a wrong
index. Retrieval fuses a dense vector ranking with a warm BM25 lexical ranking
(RRF), with an optional cross-encoder rerank. Embedder and store are both pluggable
(dependency-free defaults for dev). The code index is built live from language
servers (`.lsp.json` specs — ty/pyright, rust-analyzer, gopls, clangd, shuck, …) for
the structural facet and an LLM for the "what it does" descriptions.

The deep dives live in the docs — see **[Documentation](#documentation)** below.

## Documentation

**Using cribsheet**

- **[docs/guide.md](docs/guide.md)** — the user guide: the six facets, the
  noun-verb interface, and seven runnable workflows. *Start here.*
- **[docs/surface.md](docs/surface.md)** — the complete CLI ⇄ MCP reference: every
  noun, every verb, one line each.
- **[docs/storage.md](docs/storage.md)** — where each kind of content lives, who owns
  the bytes, and which verbs may write them.
- **[docs/facets.md](docs/facets.md)** — custom facets: declare your own kinds of
  item, their fields, statuses and repo mappings.
- **[docs/bundles.md](docs/bundles.md)** — crib for sandboxed review: bundles,
  confined mode (`--root`), and what the sandbox itself must provide.
- **[docs/vector-store.md](docs/vector-store.md)** — the DuckDB index: embedded vs
  shared mode, configuration, the per-machine caches, and recovery.
- **[docs/migrating-to-duckdb.md](docs/migrating-to-duckdb.md)** — upgrading from
  0.21.x, which used chroma.
- **[CHANGELOG.md](CHANGELOG.md)** — what changed in each release.
- **[docs/resume-on-new-machine.md](docs/resume-on-new-machine.md)** — share your
  memory across machines over plain git.

**Under the hood**

- **[DESIGN.md](DESIGN.md)** — the architecture and the *why*, end to end (with the
  hybrid-retrieval pipeline diagram).
- **[docs/implementation.md](docs/implementation.md)** — *how it works today*: a
  subsystem-by-subsystem map anchored to files and symbols (with the
  collaborator-architecture and code-index diagrams). *Start here to work on the code.*
- **[docs/code-symbol-index.md](docs/code-symbol-index.md)** — how the code↔note
  index is built, and the learnings model.
- **[docs/retrieval-and-adoption.md](docs/retrieval-and-adoption.md)** — retrieval
  quality, and why *delivery* (not capability) makes a memory tool get used.
- **[docs/knowledge-capture.md](docs/knowledge-capture.md)** — `distill` /
  `elaborate` / `summarize`, the generation layer over notes.

## Status & tests

The store → index → lookup path, the version ring, the file watcher, git sync, the
code index, and the full CLI + MCP surface all work. The dependency-free fallbacks
(hash embedder, JSON store, `--no-daemon`) are *code properties* that tests and CI
exercise, not install profiles.

```bash
pip install pytest && pytest -q
```

Two retrieval evals are opt-in, for changes to retrieval, chunking, enrichment or
the eval fixtures: the clean public corpus (`CRIB_EVAL_CORPUS=1`, ~3 min locally;
in CI, run the "Retrieval quality (clean corpus)" workflow by hand) and the large
gold set (`CRIB_EVAL_LARGE=1`, needs a seeded store; see `eval-large.yml`).
