"""The plugin instructions are COPIES of DIRECTIVE.md, never symlinks —
and never drifted ones.

Why the copy rule is load-bearing (mcp-companion 0.10.x): marketplace installs
and npm packs copy the plugin subtree out of the repo into a cache with no repo
root, and neither reliably preserves symlinks — a relative `../..` symlink
arrives dangling (or worse, dereferenced), so the SessionStart hook silently
emits no instructions. bump-version.sh re-syncs the copies on every release;
this test is the belt that fails LOUDLY if a copy goes missing, gets
symlinked by accident, or drifts from the directive between releases.

The instructions matter more than the MCP face's own "instructions=" text
through a combiner: the combiner does not forward an upstream's server
instructions, so for its clients the directive in instructions.txt IS the
instructions the model sees.
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "DIRECTIVE.md"
PLUGINS = ("claude", "opencode", "pi")


@pytest.mark.parametrize("plugin", PLUGINS)
def test_instructions_txt_is_a_drift_free_copy(plugin: str) -> None:
    path = ROOT / "plugins" / plugin / "instructions.txt"
    assert path.is_file(), f"missing: {plugin}/instructions.txt"
    # regular file, NOT a symlink: pack/instal copies may not preserve them
    assert not path.is_symlink(), (
        f"{plugin}/instructions.txt is a SYMLINK — pack/instal copies may arrive "
        "dangling; keep it a regular copy of DIRECTIVE.md"
    )
    assert path.read_text(encoding="utf-8") == EXAMPLE.read_text(encoding="utf-8"), (
        f"{plugin}/instructions.txt drifted from DIRECTIVE.md — re-sync it "
        "(scripts/bump-version.sh does this on every release; sync it now to land "
        "the edit between releases)"
    )


def _pyproject_version() -> str:
    import tomllib

    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


@pytest.mark.parametrize("plugin", ("opencode", "pi"))
def test_the_plugins_uvx_pin_is_the_release_version(plugin: str) -> None:
    """Pi and OpenCode uvx `cribsheet@<CRIBSHEET_TOOL_VERSION>` when no crib is
    installed; bump-version.sh keeps the pin equal to the release (sync_pin),
    so the server and the crib-memory skill match the plugin."""
    import re

    src = (ROOT / "plugins" / plugin / "src" / "index.ts").read_text()
    pins = re.findall(r'const CRIBSHEET_TOOL_VERSION *= *"([^"]+)"', src)
    assert pins == [_pyproject_version()], pins


def test_version_line_is_what_the_launchers_parse(capsys) -> None:
    """bin/crib (and the svg-mcp launcher pattern) reads `crib --version` with
    awk '{print $NF}': the last field must be the version alone."""
    from crib import cli

    with pytest.raises(SystemExit) as done:
        cli.main(["--version"])
    assert done.value.code == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("crib ") and len(line.split()) == 2, line


@pytest.mark.parametrize(
    ("stubs", "route"),
    [
        ({"uvx": "exit 0"}, "pinned"),
        ({"uvx": 'case "$*" in *"cribsheet@"*) exit 1;; esac\nexit 0'}, "latest"),
        ({"uvx": "exit 0", "crib": 'echo "crib 9.0.0"'}, "path"),
        ({"uvx": "exit 0", "crib": 'echo "crib 0.1.0"'}, "pinned"),  # too old: skipped
    ],
)
def test_the_claude_launcher_reports_its_route(tmp_path, stubs, route) -> None:
    """bin/crib with CRIBSHEET_LAUNCHER_PROBE=1 prints the route it would take
    instead of running; the SessionStart hook warns when that is `latest` (the
    pinned release couldn't be fetched)."""
    import os
    import shutil
    import subprocess

    plug = tmp_path / "plug"
    (plug / "bin").mkdir(parents=True)
    (plug / ".claude-plugin").mkdir()
    shutil.copy(ROOT / "plugins" / "claude" / "bin" / "crib", plug / "bin" / "crib")
    (plug / ".claude-plugin" / "plugin.json").write_text('{"version": "0.29.0-dev1"}')
    sb = tmp_path / "stubs"
    sb.mkdir()
    for name, body in stubs.items():
        (sb / name).write_text(f"#!/bin/sh\n{body}\n")
        (sb / name).chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{sb}:/usr/bin:/bin",
           "CLAUDE_PLUGIN_ROOT": str(plug), "CRIBSHEET_LAUNCHER_PROBE": "1"}
    done = subprocess.run(["bash", str(plug / "bin" / "crib"), "--mcp"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.stdout.strip() == route, done.stderr
    assert os.path.exists(plug / "bin" / "crib")


def _launcher_route(tmp_path, stubs: dict, plugin_bin_first: bool = False) -> str:
    import shutil
    import subprocess

    plug = tmp_path / "plug"
    (plug / "bin").mkdir(parents=True, exist_ok=True)
    (plug / ".claude-plugin").mkdir(exist_ok=True)
    shutil.copy(ROOT / "plugins" / "claude" / "bin" / "crib", plug / "bin" / "crib")
    (plug / ".claude-plugin" / "plugin.json").write_text('{"version": "0.29.0-dev1"}')
    sb = tmp_path / "stubs"
    sb.mkdir(exist_ok=True)
    for name, body in stubs.items():
        (sb / name).write_text(f"#!/bin/sh\n{body}\n")
        (sb / name).chmod(0o755)
    path = f"{sb}:/usr/bin:/bin"
    if plugin_bin_first:
        path = f"{plug / 'bin'}:{path}"
    env = {"HOME": str(tmp_path), "PATH": path, "CLAUDE_PLUGIN_ROOT": str(plug),
           "CRIBSHEET_LAUNCHER_PROBE": "1"}
    done = subprocess.run(["bash", str(plug / "bin" / "crib")], env=env,
                          capture_output=True, text=True, timeout=30)
    return done.stdout.strip()


def test_the_launcher_finds_a_real_crib_behind_itself_on_path(tmp_path) -> None:
    """With the plugin's own bin/ first on PATH, `command -v crib` would find
    the launcher; every match is walked, skipping itself, so the real crib
    further down is used (synced with svg-mcp's launcher)."""
    route = _launcher_route(tmp_path, {"crib": 'echo "crib 9.0.0"'}, plugin_bin_first=True)
    assert route == "path"


def test_the_launcher_reports_no_route_without_crib_or_uvx(tmp_path) -> None:
    """No new-enough crib and no uvx: probe mode says `none` (the hook warns
    that the backend won't start) instead of exiting 127 in the background."""
    assert _launcher_route(tmp_path, {}) == "none"
    assert _launcher_route(tmp_path, {"crib": 'echo "crib 0.1.0"'}) == "none"


def test_the_launcher_passes_piped_input_to_crib(tmp_path) -> None:
    """A note body piped through bin/crib (`crib note store -`, `note edit`)
    reaches the real crib untouched: the PATH walk reads its list on another
    descriptor and runs crib after the loop. With the plugin's bin/ first on
    PATH and two cribs behind it, crib once read the list of paths instead."""
    import shutil
    import subprocess

    plug = tmp_path / "plug"
    (plug / "bin").mkdir(parents=True)
    (plug / ".claude-plugin").mkdir()
    shutil.copy(ROOT / "plugins" / "claude" / "bin" / "crib", plug / "bin" / "crib")
    (plug / ".claude-plugin" / "plugin.json").write_text('{"version": "0.29.0-dev1"}')
    dirs = []
    for d in ("s1", "s2"):
        sd = tmp_path / d
        sd.mkdir()
        (sd / "crib").write_text(
            '#!/bin/sh\nif [ "$1" = --version ]; then echo "crib 9.0.0"; exit 0; fi\n'
            'echo "stdin: $(cat)"\n')
        (sd / "crib").chmod(0o755)
        dirs.append(str(sd))
    env = {"HOME": str(tmp_path), "CLAUDE_PLUGIN_ROOT": str(plug),
           "PATH": ":".join([str(plug / "bin"), *dirs, "/usr/bin", "/bin"])}
    done = subprocess.run(["bash", str(plug / "bin" / "crib"), "note", "edit", "X"],
                          input="typed body\n", env=env, capture_output=True, text=True,
                          timeout=30)
    assert done.stdout.strip() == "stdin: typed body", done.stdout + done.stderr


def test_without_crib_or_uvx_a_real_launch_fails_loudly(tmp_path) -> None:
    """Outside probe mode the no-route branch exits 127 with the fix, not 0
    in silence (0.29.0 ran `true` there; caught by svg-mcp's tests)."""
    import shutil
    import subprocess

    plug = tmp_path / "plug"
    (plug / "bin").mkdir(parents=True)
    (plug / ".claude-plugin").mkdir()
    shutil.copy(ROOT / "plugins" / "claude" / "bin" / "crib", plug / "bin" / "crib")
    (plug / ".claude-plugin" / "plugin.json").write_text('{"version": "0.29.0"}')
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CLAUDE_PLUGIN_ROOT": str(plug)}
    done = subprocess.run(["bash", str(plug / "bin" / "crib"), "--version"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 127 and "uvx is unavailable" in done.stderr


def test_a_crib_without_a_parseable_version_is_never_used(tmp_path) -> None:
    """Even when the plugin's version can't be read, a crib on PATH must report
    a version to be used (synced with svg-mcp's launcher)."""
    import shutil
    import subprocess

    plug = tmp_path / "plug"
    (plug / "bin").mkdir(parents=True)
    shutil.copy(ROOT / "plugins" / "claude" / "bin" / "crib", plug / "bin" / "crib")
    sb = tmp_path / "stubs"
    sb.mkdir()
    (sb / "crib").write_text("#!/bin/sh\nexit 0\n")  # prints no version
    (sb / "crib").chmod(0o755)
    (sb / "uvx").write_text("#!/bin/sh\nexit 0\n")
    (sb / "uvx").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{sb}:/usr/bin:/bin",
           "CLAUDE_PLUGIN_ROOT": str(plug), "CRIBSHEET_LAUNCHER_PROBE": "1"}
    done = subprocess.run(["bash", str(plug / "bin" / "crib")], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.stdout.strip() == "latest"  # no plugin version: no pin, so latest
