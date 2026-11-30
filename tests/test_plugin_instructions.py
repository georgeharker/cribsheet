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
