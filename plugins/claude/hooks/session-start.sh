#!/usr/bin/env bash
# SessionStart: converge crib's MCP registration to match the environment, warm the
# backend when we own it, then inject the reach-for-crib directive.
#
# See docs/plugin-mcp-registration.md. The switch is a GLOBAL toggle — set once in
# zshenv, never varied per session (the user-scope MCP registry it drives is global,
# so two sessions disagreeing would thrash each other):
#
#   MCP_COMBINER=1                     a combiner serves my MCPs -> don't register
#   MCP_COMBINER_SERVES_CRIBSHEET=0/1  per-backend override (wins)
#   (nothing set)                      standalone -> register + warm crib
#
# This is a CONVERGENCE step, not a one-way disable: both branches mutate, so setting
# the switch flips to combiner and unsetting it flips back, with no manual `claude
# mcp` either way. The env is the source of truth, not the registry.
#
# Registration changes land in the NEXT session (Claude Code fixes the MCP set at
# startup), and any write forces an MCP config reload — so steady state must perform
# no writes at all. Hence the guards below.
set -euo pipefail
dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

NAME=cribsheet
URL=http://127.0.0.1:7732/mcp

# stdout IS the SessionStart payload, so it must carry exactly ONE JSON object.
# Warnings are collected and emitted inside that object as `systemMessage`; printing
# them separately produced two concatenated objects and one was silently dropped.
# (SessionStart stderr is invisible at exit 0, so stderr alone would not be seen.)
_warnings=""
warn() {
  _warnings="${_warnings}${_warnings:+ }$1"
  echo "$1" >&2
}

# Run "$@" for at most $1 seconds; its stdout only if it finished and succeeded
# (a hung crib must never hold up the session start).
_bounded() {
  local secs="$1" out pid killer
  shift
  out="$(mktemp "${TMPDIR:-/tmp}/crib-hook.XXXXXX")" || return 0
  "$@" >"$out" 2>/dev/null &
  pid=$!
  ( sleep "$secs"; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  killer=$!
  if wait "$pid" 2>/dev/null; then cat "$out"; fi
  kill "$killer" 2>/dev/null || true
  rm -f "$out"
}

# Is version $1 at least $2 (dotted-numeric prefix; an empty $2 accepts any)?
# The rule every cribsheet and svg-mcp plugin shares (bin/crib's _version_ge).
_version_ge() {
  [[ -n "$2" ]] || return 0
  local a b i x y
  local IFS=.
  read -r -a a <<<"${1%%[!0-9.]*}"
  read -r -a b <<<"${2%%[!0-9.]*}"
  for i in 0 1 2; do
    x="${a[i]:-0}"; y="${b[i]:-0}"
    ((10#${x:-0} > 10#${y:-0})) && return 0
    ((10#${x:-0} < 10#${y:-0})) && return 1
  done
  return 0
}

# This machine's DECLARED facets (its own facets file) aren't in the shipped
# directive, which describes crib's own; `crib facets instructions` generates
# their section here (registry only, no store opened). It must never stall
# session start: nothing without a facets file; only an executable $CRIB_BIN or
# the `crib` on PATH, called DIRECTLY (bin/crib would fall back to a `uvx`
# download when that crib is older than the plugin); capped at 5 s (macOS has no
# timeout(1)). An older crib without the subcommand prints nothing. The MCP
# server's own instructions carry the same section.

_declared_facets() {
  local ff="${CRIB_FACETS_FILE:-${CRIB_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/crib}/facets.toml}"
  [[ -f "$ff" ]] || return 0
  local c="${CRIB_BIN:-}" want="" have=""
  if [[ -z "$c" || ! -x "$c" ]]; then
    c="$(command -v crib 2>/dev/null || true)"
    [[ -n "$c" && -x "$c" ]] || return 0
    # a crib on PATH counts only if it is at least this plugin's version (an
    # override, $CRIB_BIN, is taken as given)
    want="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
      "$dir/.claude-plugin/plugin.json" 2>/dev/null | head -1)"
    if [[ -n "$want" ]]; then
      have="$(_bounded 5 "$c" --version | awk '{print $NF}')" || true
      { [[ -n "$have" ]] && _version_ge "$have" "$want"; } || return 0
    fi
  fi
  [[ "$c" -ef "$dir/bin/crib" ]] && return 0  # ourselves: that is the uvx path
  _bounded 5 "$c" facets instructions
}

# Canonical source: DIRECTIVE.md at the repo root. instructions.txt is a
# committed COPY of it, re-synced by scripts/bump-version.sh — never a symlink:
# marketplace installs copy the plugin subtree into a cache with no repo root,
# where a ../../ symlink dangles and this hook silently emits nothing.
_emit() {
  local txt="$dir/instructions.txt" ctx="" extra=""
  [[ -f "$txt" ]] && ctx="$(cat "$txt")"
  extra="$(_declared_facets)"
  [[ -n "$extra" ]] && ctx="${ctx}${ctx:+$'\n\n'}${extra}"
  [[ -z "$ctx" && -z "$_warnings" ]] && return 0
  if command -v jq >/dev/null 2>&1; then
    jq -n --arg ctx "$ctx" --arg sys "$_warnings" \
      '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:$ctx}}
       + (if $sys == "" then {} else {systemMessage:$sys} end)'
  else
    # Pure-bash JSON escaping. Backslash first (it escapes everything after), newline
    # last (so the \n it introduces is not re-escaped), then delete raw C0 controls —
    # JSON forbids all of U+0000–U+001F, and one stray byte from a colourising shim
    # would invalidate the envelope and lose the instructions AND the warnings.
    local ctx_e="$ctx" sys_e="$_warnings" f
    for f in ctx_e sys_e; do
      local s="${!f}"
      s=${s//\\/\\\\}; s=${s//\"/\\\"}
      s=${s//$'\t'/\\t}; s=${s//$'\r'/\\r}; s=${s//$'\n'/\\n}
      s=${s//[$'\x01'-$'\x1f']/}
      printf -v "$f" '%s' "$s"
    done
    if [[ -n "$_warnings" ]]; then
      printf '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"%s"},"systemMessage":"%s"}\n' "$ctx_e" "$sys_e"
    else
      printf '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"%s"}}\n' "$ctx_e"
    fi
  fi
}
# Emitted on EVERY exit path, including an unexpected `set -e` abort part way
# through: a trap, not a call at the end, so an error in registration or warm-up
# never costs the session its directive (same as svg-mcp's and mcp-combiner's
# hooks). The hook always exits 0: Claude Code documents SessionStart JSON as
# read on exit 0, so an abort is reported in the systemMessage instead.
_on_exit() {
  local rc=$?  # first statement: the status the hook was exiting with
  [ "$rc" -eq 0 ] || warn "cribsheet: session-start aborted (exit $rc)"
  _emit
  exit 0
}
trap _on_exit EXIT

_truthy() {
  case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    ''|0|false|no|off) return 1 ;;
    *) return 0 ;;
  esac
}

# Does a combiner serve $1? The per-backend override wins over the global switch.
combiner_serves() {
  local name per per_set
  name=$(printf '%s' "$1" | tr '[:lower:]-' '[:upper:]_')
  eval "per=\${MCP_COMBINER_SERVES_$name-}"
  eval "per_set=\${MCP_COMBINER_SERVES_$name+set}"
  if [ -n "$per_set" ]; then _truthy "$per"; return; fi
  _truthy "${MCP_COMBINER-}"
}

# Is $NAME already in the user-scope MCP config?
#
# The fast path reads the config JSON directly (~35ms) because this runs on EVERY
# session start; `claude mcp get` is authoritative but costs ~1.7s, which in steady
# state is pure waste. This is only the CHECK — every mutation still goes through the
# supported CLI. Exit 2 ("can't tell": file moved, unparseable, no python) falls back
# to the slow-but-correct probe rather than guessing, because guessing "absent" would
# re-add and reload MCP on every single session.
_registered() {
  local rc=0
  python3 -c '
import json, os, sys
try:
    cands = []
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        cands.append(os.path.join(os.path.expanduser(cfg), ".claude.json"))
    cands += [os.path.expanduser("~/.claude.json"),
              os.path.expanduser("~/.config/claude/.claude.json")]
    for p in cands:
        if os.path.exists(p):
            with open(p) as fh:
                d = json.load(fh)
            sys.exit(0 if sys.argv[1] in (d.get("mcpServers") or {}) else 1)
    sys.exit(2)
except Exception:
    sys.exit(2)
' "$NAME" || rc=$?
  if [ "$rc" -le 1 ]; then return "$rc"; fi
  claude mcp get "$NAME" >/dev/null 2>&1
}

# All `claude`/sharedserver output is silenced: this hook's stdout IS the
# SessionStart JSON payload, and a stray line would corrupt it.
if combiner_serves "$NAME"; then
  # The combiner is the MCP. Ensure we are not registered alongside it.
  if _registered; then
    claude mcp remove "$NAME" --scope user >/dev/null 2>&1 || true
  fi
else
  # Standalone: ensure we are registered (with the inbound-auth bearer when
  # CRIBSHEET_AUTH_TOKEN is set), and keep one warm crib behind it.
  #
  # This hook runs with the FULL environment — SessionStart hooks are NOT subject to
  # Claude Code's headersHelper env-redaction (which strips *TOKEN*-named vars from a
  # per-connection helper) — so it reads CRIBSHEET_AUTH_TOKEN and bakes a STATIC
  # `Authorization: Bearer <token>` header via `claude mcp add -H`. No headersHelper,
  # so the redaction that bites the combiner does not apply. The backend enforces the
  # SAME token (server.py resolves CRIBSHEET_AUTH_TOKEN and gates /mcp), and
  # sharedserver/bin/crib inherit this hook's env — so set the token before launching
  # `claude` and the client header and the server gate light up together; unset ⇒ both
  # open. Steady state is zero-write; a mismatch (first run, rotation, toggle) reconciles
  # with one remove+add, which is also the only path that reloads MCP.
  _desired_auth="${CRIBSHEET_AUTH_TOKEN:-}"

  _crib_register() {
    if [ -n "$_desired_auth" ]; then
      claude mcp add --transport http "$NAME" "$URL" \
        -H "Authorization: Bearer $_desired_auth" --scope user >/dev/null 2>&1 || true
    else
      claude mcp add --transport http "$NAME" "$URL" --scope user >/dev/null 2>&1 || true
    fi
  }

  # 0 = registered with matching url AND Authorization (do nothing); 1 = needs
  # (re)register; 2 = can't tell (fall back to presence). Comparing the header is what
  # makes token rotation/toggle converge without re-adding every session.
  _in_sync() {
    python3 -c '
import json, os, sys
name, url, want = sys.argv[1], sys.argv[2], sys.argv[3]
cands = []
cfg = os.environ.get("CLAUDE_CONFIG_DIR")
if cfg:
    cands.append(os.path.join(os.path.expanduser(cfg), ".claude.json"))
cands += [os.path.expanduser("~/.claude.json"),
          os.path.expanduser("~/.config/claude/.claude.json")]
for p in cands:
    if os.path.exists(p):
        try:
            with open(p) as fh:
                d = json.load(fh)
        except Exception:
            sys.exit(2)
        srv = (d.get("mcpServers") or {}).get(name)
        if not srv:
            sys.exit(1)
        if srv.get("url") != url:
            sys.exit(1)
        cur = (srv.get("headers") or {}).get("Authorization") or ""
        sys.exit(0 if cur == want else 1)
sys.exit(2)
' "$NAME" "$URL" "${_desired_auth:+Bearer $_desired_auth}"
  }

  # NB: `set -e` is in effect — capture the non-zero return via `||`, never a bare
  # `_in_sync; rc=$?` (that would exit the hook before rc is read).
  _sync_rc=0
  _in_sync || _sync_rc=$?
  if [ "$_sync_rc" -eq 1 ]; then
    claude mcp remove "$NAME" --scope user >/dev/null 2>&1 || true
    _crib_register
  elif [ "$_sync_rc" -eq 2 ]; then
    _registered || _crib_register
  fi
  # Both wrappers resolve their tool and fetch it when absent, so nothing needs
  # installing by hand: bin/sharedserver (PATH -> standard dirs -> release download),
  # bin/crib (override -> checkout -> PATH if new enough -> pinned uvx ->
  # latest). /crib uses bin/crib too, so the CLI and the MCP backend can never
  # disagree about which crib they mean.
  ss="$dir/bin/sharedserver"
  cribbin="$dir/bin/crib"
  if [[ ! -x "$ss" || ! -x "$cribbin" ]]; then
    warn 'cribsheet: a bundled wrapper under bin/ is missing or not executable — the crib MCP backend will not start.'
  else
    # Say so when bin/crib would fall back to the latest release because the
    # pinned one can't be fetched (it runs in the background below, where its
    # choice is otherwise invisible). Only when this session starts the backend:
    # attaching to a running one (sharedserver check: 0 active, 1 grace) needs
    # no probe. Bounded at 5 s: on a cold cache the fetch carries on in the
    # background (only bin/crib is killed), warming the cache; a timeout just
    # means no warning this session.
    _ss_rc=0; "$ss" check "$NAME" >/dev/null 2>&1 || _ss_rc=$?
    if [[ "$_ss_rc" -gt 1 ]]; then
      case "$(CRIBSHEET_LAUNCHER_PROBE=1 _bounded 5 "$cribbin")" in
        latest)
          warn 'cribsheet: this plugin'"'"'s pinned cribsheet release could not be fetched; trying the latest release.' ;;
        none)
          warn 'cribsheet: no crib of at least this plugin'"'"'s version on PATH, and no uvx to fetch one: the crib MCP backend will not start. Install uv (https://docs.astral.sh/uv/), or install crib: uv tool install cribsheet.'
          exit 0 ;;
      esac
    fi
    "$ss" use "$NAME" --pid "$PPID" --grace-period 1h -- \
      "$cribbin" --mcp --http --host 127.0.0.1 --port 7732 >/dev/null 2>&1 || true
  fi
fi

