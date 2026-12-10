#!/usr/bin/env bash
#
# Bump the whole repo's version in FULL LOCKSTEP, then commit and tag.
#
# Writes ONE version into EVERY version-bearing manifest this repo has:
#   - pyproject.toml            (version = "X.Y.Z")                  — if present
#   - Cargo.toml                ([package] version = "X.Y.Z")        — if present
#   - the Claude Code plugin    plugins/*/.claude-plugin/plugin.json ("version")
#   - the opencode plugin       plugins/opencode/package.json        ("version")
#   - the marketplace listing   .claude-plugin/marketplace.json      (plugins[].version)
# and the version pins in source the manifests don't cover:
#   - CRIBSHEET_TOOL_VERSION    plugins/{pi,opencode}/src/index.ts   (the uvx fallback)
# and creates ONE release tag:
#   - vX.Y.Z                    (the unified release trigger for PyPI / npm / crate)
#
# Baseline is the highest current version among the manifests, so nothing ever
# moves backward. A repo with no nvim version manifest still takes its nvim
# release from the same vX.Y.Z tag.
#
# Usage:
#   scripts/bump-version.sh 0.4.0        # explicit version
#   scripts/bump-version.sh patch        # bump patch from the highest current
#   scripts/bump-version.sh minor        # bump minor, zero patch
#   scripts/bump-version.sh major        # bump major, zero minor+patch
#
# Options:
#   --no-tag       update + commit, skip the tag
#   --no-commit    update files only (implies --no-tag)
#   -n, --dry-run  print what would change; touch nothing
#
# Refuses a dirty tree (unless --no-commit) so the bump is its own clean commit.
# Pushing is left to you.

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die() { echo "error: $*" >&2; exit 1; }

# bash 3.2 — what macOS still ships as /bin/bash — has no `mapfile`, and the
# `declare -n` nameref that would replace it only arrived in 4.3. Read lines into
# a named array the portable way instead, so this script runs on a stock Mac and
# not just one with a Homebrew bash on PATH.
#   Usage: read_lines <arrayname> < <(cmd)
read_lines() { # $1 = array name
  local __arr="$1" __line
  eval "$__arr=()"
  while IFS= read -r __line; do eval "$__arr+=(\"\$__line\")"; done
}

# ---- locate manifests -------------------------------------------------------
MANIFESTS=()   # every file that gets the new version
TARGETS=()     # parallel: "toml" | "json"
# Filled by read_lines through eval, which linters can't follow; declaring them
# here (empty) shows shellcheck and shuck they're assigned.
_py=(); _cg=(); _pj=(); _oc=()

# pyproject.toml: the project's own (root OR a package subdir, e.g. combiner/),
# excluding vendored/submodule copies (vendor/, node_modules/).
read_lines _py < <(find "$ROOT" -name pyproject.toml \
                   -not -path '*/vendor/*' -not -path '*/node_modules/*' -not -path '*/target/*' -not -path '*/.git/*' 2>/dev/null \
                   | while read -r f; do grep -qE '^version *= *"' "$f" && echo "$f"; done)
if [ "${#_py[@]}" -eq 1 ]; then MANIFESTS+=("${_py[0]}"); TARGETS+=("toml")
elif [ "${#_py[@]}" -gt 1 ]; then die "multiple versioned pyproject.toml found; pick one: ${_py[*]}"; fi

# Cargo.toml: the one with a top-level [package] version (rust/ or root). Skip target/.
read_lines _cg < <(find "$ROOT" -name Cargo.toml -not -path '*/target/*' -not -path '*/node_modules/*' 2>/dev/null \
                   | while read -r f; do grep -qE '^version *= *"' "$f" && echo "$f"; done)
CARGO=""
if [ "${#_cg[@]}" -eq 1 ]; then CARGO="${_cg[0]}"; MANIFESTS+=("$CARGO"); TARGETS+=("toml")
elif [ "${#_cg[@]}" -gt 1 ]; then die "multiple versioned Cargo.toml found; pick one: ${_cg[*]}"; fi

read_lines _pj < <(find "$ROOT" -path '*/.claude-plugin/plugin.json' -not -path '*/node_modules/*' 2>/dev/null)
[ "${#_pj[@]}" -eq 1 ] || die "expected exactly one .claude-plugin/plugin.json, found ${#_pj[@]}: ${_pj[*]:-none}"
PLUGIN_JSON="${_pj[0]}"; MANIFESTS+=("$PLUGIN_JSON"); TARGETS+=("json")

OPENCODE_PKG="$ROOT/plugins/opencode/package.json"
if [ ! -f "$OPENCODE_PKG" ]; then
  read_lines _oc < <(find "$ROOT/plugins" -maxdepth 2 -name package.json -not -path '*/node_modules/*' 2>/dev/null)
  [ "${#_oc[@]}" -eq 1 ] || die "could not uniquely locate the opencode package.json"
  OPENCODE_PKG="${_oc[0]}"
fi
MANIFESTS+=("$OPENCODE_PKG"); TARGETS+=("json")

# The Pi extension's package.json — same lockstep role as the OpenCode one. Optional so
# an older checkout without the Pi plugin still bumps.
PI_PKG="$ROOT/plugins/pi/package.json"
if [ -f "$PI_PKG" ]; then MANIFESTS+=("$PI_PKG"); TARGETS+=("json"); fi

# The repo marketplace listing (.claude-plugin/marketplace.json) pins the Claude
# plugin's version in its plugins[] entry — it advertises the installable
# version to `/plugin marketplace`, so it must move in lockstep too. Its single
# "version" key is the plugin entry's (the manifest itself is unversioned).
MARKETPLACE_JSON="$ROOT/.claude-plugin/marketplace.json"
if [ -f "$MARKETPLACE_JSON" ] && grep -qE '"version" *:' "$MARKETPLACE_JSON"; then
  MANIFESTS+=("$MARKETPLACE_JSON"); TARGETS+=("json")
fi

# ---- args -------------------------------------------------------------------
do_commit=1; do_tag=1; dry_run=0; arg=""
for a in "$@"; do case "$a" in
  --no-tag)     do_tag=0 ;;
  --no-commit)  do_commit=0; do_tag=0 ;;
  -n|--dry-run) dry_run=1 ;;
  -h|--help)    sed -n '2,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
  -*)           die "unknown option: $a" ;;
  *)            [ -z "$arg" ] || die "unexpected extra argument: $a"; arg="$a" ;;
esac; done
[ -n "$arg" ] || die "need a version or bump type (X.Y.Z | patch | minor | major); see --help"

read_ver() { # $1=file $2=kind
  case "$2" in
    toml) grep -E '^version *= *"' "$1" | head -1 | sed -E 's/.*"([^"]+)".*/\1/' ;;
    json) grep -E '"version" *:'    "$1" | head -1 | sed -E 's/.*"version" *: *"([^"]+)".*/\1/' ;;
  esac
}
write_ver() { # $1=file $2=kind $3=new
  # NB: python3, not `sed -i -E "0,/re/s//../"`. That form is doubly GNU-only —
  # BSD/macOS sed reads `-i`'s argument as the backup suffix (so `-E` became one,
  # littering *-E files) and rejects the `0,/re/` address. The net effect on macOS
  # was a SILENT no-op: "updated N manifests" while every version stayed put, and
  # the follow-up commit then failed with "nothing added to commit". Replacing only
  # the first match, and erroring when there is none, keeps that failure loud.
  python3 - "$1" "$2" "$3" <<'PY'
import re, sys
path, kind, new = sys.argv[1:4]
pat = {"toml": r'^version *= *"[^"]+"', "json": r'"version" *: *"[^"]+"'}[kind]
rep = {"toml": f'version = "{new}"', "json": f'"version": "{new}"'}[kind]
src = open(path).read()
out, n = re.subn(pat, rep.replace("\\", "\\\\"), src, count=1, flags=re.M)
if n != 1:
    sys.exit(f"error: no {kind} version field matched in {path}")
open(path, "w").write(out)
PY
}

# Semver precedence, not plain numeric sort. A prerelease ranks BELOW the release it
# leads to (0.6.4-alpha.5 < 0.6.4) — `sort -k3,3n` reads both third fields as 4 and
# breaks the tie the wrong way, so promoting a prerelease to its final version was
# rejected as "going backwards".
highest() {
  printf '%s\n' "$@" | python3 -c '
import sys
def key(v):
    core, _, pre = v.strip().partition("-")
    nums = [int(x) if x.isdigit() else 0 for x in (core.split(".") + ["0", "0"])[:3]]
    # No prerelease sorts above any prerelease of the same core version.
    if not pre:
        return (nums, 1, [])
    # Dot-separated identifiers: numeric ones compare numerically and below alphas.
    ids = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")]
    return (nums, 0, ids)
print(max((l for l in sys.stdin if l.strip()), key=key).strip())
'
}

curs=(); for i in "${!MANIFESTS[@]}"; do
  v="$(read_ver "${MANIFESTS[$i]}" "${TARGETS[$i]}")"
  [ -n "$v" ] || die "could not read version from ${MANIFESTS[$i]}"
  curs+=("$v")
done
base="$(highest "${curs[@]}")"

case "$arg" in
  major|minor|patch)
    IFS=. read -r M m p <<<"$base"
    [[ "$M" =~ ^[0-9]+$ && "$m" =~ ^[0-9]+$ && "$p" =~ ^[0-9]+$ ]] || die "baseline '$base' not X.Y.Z; pass an explicit version"
    case "$arg" in major) M=$((M+1)); m=0; p=0 ;; minor) m=$((m+1)); p=0 ;; patch) p=$((p+1)) ;; esac
    new="$M.$m.$p" ;;
  # A semver prerelease suffix is allowed (0.6.4-alpha.1, 1.0.0-rc.2). That is the
  # DEV RELEASE channel: cargo-dist marks any prerelease-suffixed tag as a GitHub
  # prerelease and — per the `announcement_is_prerelease` guard it generates — SKIPS
  # the crates.io publish job. So a prerelease tag exercises the full binary build,
  # installer generation and hosting with nothing irreversible happening on crates.io.
  # Only reachable as an explicit version; `patch`/`minor`/`major` never invent one.
  *) [[ "$arg" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z][0-9A-Za-z.-]*)?$ ]] \
       || die "'$arg' is not a valid X.Y.Z or X.Y.Z-prerelease version"; new="$arg" ;;
esac
TAG="v$new"

echo "manifests:"
for i in "${!MANIFESTS[@]}"; do printf '  %-7s %s  (%s)\n' "${curs[$i]}" "${MANIFESTS[$i]#"$ROOT"/}" "${TARGETS[$i]}"; done
echo "baseline (max) : $base"
echo "new version    : $new   (tag $TAG)"

if [ "$(highest "$base" "$new")" = "$base" ] && [ "$new" != "$base" ]; then
  die "new version $new is lower than baseline $base; refusing to go backwards"
fi

# The changelog must already describe the release. Pi shows a package's
# CHANGELOG.md entries newer than the version it last saw, matching headings
# like `## [X.Y.Z] - YYYY-MM-DD` against package.json, so a release with no
# heading of its own ships with nothing to show. Write the entry first.
CHANGELOG="$ROOT/CHANGELOG.md"
if [ -f "$CHANGELOG" ]; then
  grep -qE "^## \[$(printf '%s' "$new" | sed 's/[.]/\\./g')\]" "$CHANGELOG" \
    || die "CHANGELOG.md has no '## [$new]' heading; add the release notes first"
fi

# Dry-check the source pins BEFORE writing anything: a renamed pin must abort
# here, not after the manifests are rewritten (that left a half-bumped tree).
for _pin in "$ROOT/plugins/pi/src/index.ts" "$ROOT/plugins/opencode/src/index.ts"; do
  [ -f "$_pin" ] || continue
  grep -qE 'const CRIBSHEET_TOOL_VERSION *= *"[^"]+"' "$_pin" \
    || die "CRIBSHEET_TOOL_VERSION not found in ${_pin#"$ROOT"/} (renamed?); nothing written"
done

if [ "$dry_run" = 1 ]; then echo "(dry run) no files changed"; exit 0; fi

if [ "$do_commit" = 1 ]; then
  excl=(); for f in "${MANIFESTS[@]}"; do excl+=( ":!${f#"$ROOT"/}" ); done
  if [ -n "$(git -C "$ROOT" status --porcelain -- "${excl[@]}")" ]; then
    die "working tree has unrelated changes; commit or stash them first"
  fi
fi

if [ "$do_tag" = 1 ] && git -C "$ROOT" rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  die "tag $TAG already exists"
fi


for i in "${!MANIFESTS[@]}"; do write_ver "${MANIFESTS[$i]}" "${TARGETS[$i]}" "$new"; done
echo "updated ${#MANIFESTS[@]} manifests -> $new"

# Both plugins ship instructions.txt as a REAL FILE copied from
# DIRECTIVE.md — never a symlink. Marketplace installs copy the plugin
# subtree out of the repo into a cache with no repo root, so a ../../ symlink
# arrives dangling (whether it survives or is dereferenced at install is
# undocumented copy behavior — it failed for mcp-companion 0.10.x, where
# the SessionStart hook then silently emitted no instructions). Re-synced on
# every release so the copies cannot drift; the OpenCode npm prepack keeps its
# own copy step as a belt for ad-hoc publishes. (rm first: cp onto a symlink
# would write THROUGH it instead.)
INSTRS=()
for _plugdir in "$ROOT/plugins/claude" "$ROOT/plugins/opencode" "$ROOT/plugins/pi"; do
  [ -d "$_plugdir" ] && [ -f "$ROOT/DIRECTIVE.md" ] || continue
  rm -f "$_plugdir/instructions.txt"
  cp "$ROOT/DIRECTIVE.md" "$_plugdir/instructions.txt"
  INSTRS+=("$_plugdir/instructions.txt")
  echo "  synced ${_plugdir#"$ROOT"/}/instructions.txt from DIRECTIVE.md"
done

# The Pi package ships the changelog the same way, as a real file at the
# package root, where Pi reads it after an update (`pi.changelogPath`).
if [ -d "$ROOT/plugins/pi" ] && [ -f "$CHANGELOG" ]; then
  rm -f "$ROOT/plugins/pi/CHANGELOG.md"
  cp "$CHANGELOG" "$ROOT/plugins/pi/CHANGELOG.md"
  INSTRS+=("$ROOT/plugins/pi/CHANGELOG.md")
  echo "  synced plugins/pi/CHANGELOG.md from CHANGELOG.md"
fi

# Keep any Cargo.lock next to a bumped Cargo.toml in sync (the crate's own
# self-version entry, so a `--locked` build/publish doesn't fail).
LOCKS=()
for i in "${!MANIFESTS[@]}"; do
  [ "${TARGETS[$i]}" = "toml" ] || continue
  m="${MANIFESTS[$i]}"; case "$m" in */Cargo.toml) : ;; *) continue ;; esac
  lock="${m%/Cargo.toml}/Cargo.lock"; [ -f "$lock" ] || continue
  cname="$(grep -E '^name *= *"' "$m" | head -1 | sed -E 's/.*"([^"]+)".*/\1/')"
  [ -n "$cname" ] || continue
  # `-i.bak` + rm: portable across GNU and BSD sed (bare `-i` differs — see write_ver).
  sed -i.bak "/^name = \"$cname\"\$/{n;s/^version = \"[^\"]*\"\$/version = \"$new\"/;}" "$lock"
  rm -f "$lock.bak"
  LOCKS+=("$lock"); echo "  synced $(basename "$lock") ($cname -> $new)"
done

# Same treatment for a uv.lock beside a bumped pyproject.toml: it carries the
# project's OWN [[package]] entry, so `uv sync --locked` / `uv build --locked`
# fails against a stale one. (Missed until v0.6.0 — the release commit left it at
# the previous version and it only moved later, as an unrelated-looking dirty file.)
#
# NB uv writes the PEP 440 NORMALIZED version (0.6.0a1) where pyproject keeps the
# spelling as given (0.6.0-alpha.1), so the two strings differ for every
# prerelease and the value must be normalized before it is written.
normalize_pep440() {
  python3 - "$1" <<'PY'
import re, sys
v = sys.argv[1]
m = re.match(r'^(\d+(?:\.\d+)*)'                       # release segment
             r'(?:[-_.]?(a|alpha|b|beta|c|pre|preview|rc)[-_.]?(\d*))?'
             r'(?:[-_.]?(post|dev)[-_.]?(\d*))?$', v)
if not m:
    print(v); raise SystemExit           # unrecognised: pass through untouched
rel, pre, pren, post, postn = m.groups()
spell = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}
out = rel
if pre:
    out += spell.get(pre, pre) + (pren or "0")
if post:
    out += f".{post}{postn or '0'}"
print(out)
PY
}
for i in "${!MANIFESTS[@]}"; do
  [ "${TARGETS[$i]}" = "toml" ] || continue
  m="${MANIFESTS[$i]}"; case "$m" in */pyproject.toml) : ;; *) continue ;; esac
  lock="${m%/pyproject.toml}/uv.lock"; [ -f "$lock" ] || continue
  pname="$(sed -n '/^\[project\]/,/^\[/p' "$m" | grep -E '^name *= *"' | head -1 \
           | sed -E 's/.*"([^"]+)".*/\1/')"
  [ -n "$pname" ] || continue
  unew="$(normalize_pep440 "$new")"
  sed -i.bak "/^name = \"$pname\"\$/{n;s/^version = \"[^\"]*\"\$/version = \"$unew\"/;}" "$lock"
  rm -f "$lock.bak"
  LOCKS+=("$lock"); echo "  synced $(basename "$lock") ($pname -> $unew)"
done

# Version pins in source the manifests don't cover: the Pi and OpenCode
# plugins' CRIBSHEET_TOOL_VERSION (the release they uvx when no crib is
# installed). Same helper as svg-mcp's bump-version.sh, TS pins only.
PINS_AND_STRINGS=()
sync_pin() { # $1=file $2=label — replaces the pin's version with the new one
  local f="$1" label="$2"
  [ -f "$f" ] || return 0
  python3 - "$f" "$new" <<'PY'
import re, sys
path, new = sys.argv[1:3]
src = open(path).read()
out, n = re.subn(r'const CRIBSHEET_TOOL_VERSION *= *"[^"]+"',
                 f'const CRIBSHEET_TOOL_VERSION = "{new}"', src, count=1)
if n != 1:
    sys.exit(f"error: CRIBSHEET_TOOL_VERSION not matched in {path}")
open(path, "w").write(out)
PY
  PINS_AND_STRINGS+=("$f")
  echo "  synced ${f#"$ROOT"/} ($label -> $new)"
}
sync_pin "$ROOT/plugins/pi/src/index.ts" "CRIBSHEET_TOOL_VERSION"
sync_pin "$ROOT/plugins/opencode/src/index.ts" "CRIBSHEET_TOOL_VERSION"

[ "$do_commit" = 0 ] && { echo "files updated; skipped commit (--no-commit)"; exit 0; }

git -C "$ROOT" add "${MANIFESTS[@]}" ${LOCKS+"${LOCKS[@]}"} ${INSTRS+"${INSTRS[@]}"} ${PINS_AND_STRINGS+"${PINS_AND_STRINGS[@]}"}
git -C "$ROOT" commit -m "release: $TAG — lockstep version across all manifests"
echo "committed."

if [ "$do_tag" = 1 ]; then
  git -C "$ROOT" tag -a "$TAG" -m "$new"
  echo "tagged $TAG"
  echo; echo "push with:  git push && git push origin $TAG"
else
  echo "skipped tag (--no-tag)"
fi
