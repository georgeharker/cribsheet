"""The Pi and OpenCode plugins' crib resolvers, driven through their BUILT
JavaScript (plugins/*/dist, from `npm run build`) with stand-in binaries. The
rule every plugin shares: an override (command, checkout) first; a crib on PATH
only if its --version is at least the plugin's pin; then the pinned uvx, whose
launched command falls back to the latest release with a warning. Skipped when
node or the build isn't there (CI doesn't build the plugins)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

HARNESS = r"""
import { readFileSync, existsSync } from "node:fs"
import { spawnSync, spawn } from "node:child_process"
const [file, flavour, pathDir, cmdEnv] = process.argv.slice(2)
const src = readFileSync(file, "utf8")
const pin = src.match(/const CRIBSHEET_TOOL_VERSION = "([^"]+)"/)[1]
const launch = src.match(/const UVX_LAUNCH = ([\s\S]*?);\n/)[1]
const grab = (n) => src.match(new RegExp(`function ${n}\\([\\s\\S]*?\\n}\\n`))[0]
const names = ["splitArgs", "onPath", "numericPrefix", "versionGe", "installedNewEnough", "resolveCrib"]
if (flavour === "pi") names.unshift("env")
const body = `const CRIBSHEET_TOOL_VERSION = ${JSON.stringify(pin)};\nconst UVX_LAUNCH = ${launch};\n` +
  names.map(grab).join("\n") + "\nreturn resolveCrib;"
const env = { PATH: `${pathDir}:/usr/bin:/bin`, ...(cmdEnv ? JSON.parse(cmdEnv) : {}) }
const resolve = flavour === "pi"
  ? new Function("spawnSync", "spawn", "existsSync", "process", body)(spawnSync, spawn, existsSync, { env })
  : new Function("spawnSync", "spawn", "existsSync", body)(spawnSync, spawn, existsSync)
const out = (r) => r ? { cmd: r.cmd, args: r.args, uvx: !!r.uvx } : null
const res = flavour === "pi" ? [resolve(true), resolve(false)] : [resolve({}, env, true), resolve({}, env, false)]
console.log(JSON.stringify({ pin, fetch: out(res[0]), nofetch: out(res[1]) }))
"""


def _dist(flavour: str) -> Path:
    d = ROOT / "plugins" / flavour / "dist" / "index.js"
    if not shutil.which("node") or not d.exists():
        pytest.skip(f"node or the {flavour} plugin build is missing")
    return d


def _resolve(
    tmp_path: Path,
    flavour: str,
    crib: str | None,
    uvx: str = "exit 0",
    cmd_env: dict | None = None,
) -> dict:
    bins = tmp_path / "bins"
    bins.mkdir(exist_ok=True)
    for name, script in (("crib", crib), ("uvx", uvx)):
        target = bins / name
        target.unlink(missing_ok=True)
        if script is not None:
            target.write_text(f"#!/bin/sh\n{script}\n")
            target.chmod(0o755)
    h = tmp_path / "h.mjs"
    h.write_text(HARNESS)
    done = subprocess.run(
        [
            "node",
            str(h),
            str(_dist(flavour)),
            flavour,
            str(bins),
            json.dumps(cmd_env or {}),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("flavour", ["pi", "opencode"])
def test_the_resolver_follows_the_shared_rule(tmp_path, flavour):
    none = _resolve(tmp_path, flavour, None)
    assert none["fetch"]["uvx"] and none["nofetch"] is None
    pin = none["pin"]
    same = _resolve(tmp_path, flavour, f'echo "crib {pin}"')
    assert same["fetch"]["cmd"] == "crib" and same["nofetch"]["cmd"] == "crib"
    older = _resolve(tmp_path, flavour, 'echo "crib 0.1.0"')
    assert older["fetch"]["uvx"] and older["nofetch"] is None  # too old: skipped
    broken = _resolve(tmp_path, flavour, "exit 3")
    assert broken["fetch"]["uvx"] and broken["nofetch"] is None


def test_an_explicit_command_is_taken_as_given(tmp_path):
    out = _resolve(
        tmp_path,
        "pi",
        'echo "crib 0.1.0"',
        cmd_env={"PI_CRIBSHEET_COMMAND": "/opt/mycrib", "PI_CRIBSHEET_ARGS": "--x"},
    )
    assert out["fetch"] == {"cmd": "/opt/mycrib", "args": ["--x"], "uvx": False}


@pytest.mark.parametrize("flavour", ["pi", "opencode"])
@pytest.mark.parametrize(
    ("uvx", "picked", "warned"),
    [
        ('echo "uvx $*"', "cribsheet@", False),
        (
            'case "$*" in *"cribsheet@"*) exit 1;; esac\necho "uvx $*"',
            "--from cribsheet crib",
            True,
        ),
    ],
)
def test_the_uvx_launch_falls_back_to_the_latest(
    tmp_path, flavour, uvx, picked, warned
):
    """The launched uvx command runs the pin, or the latest with a warning when
    the pin can't be fetched; the arguments pass through."""
    out = _resolve(tmp_path, flavour, None, uvx=uvx)
    cmd = out["fetch"]
    done = subprocess.run(
        [cmd["cmd"], *cmd["args"], "--mcp", "--http"],
        env={"PATH": f"{tmp_path / 'bins'}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    last = done.stdout.strip().splitlines()[-1]
    assert picked in last and last.endswith("crib --mcp --http")
    assert ("trying the latest release" in done.stderr) is warned


@pytest.mark.parametrize("flavour", ["pi", "opencode"])
def test_a_checkout_wins_over_a_current_crib_on_path(tmp_path, flavour):
    """The shared order: a configured checkout (that exists, with uv) comes
    before a crib on PATH, even a current one; a missing checkout is skipped."""
    var = "PI_CRIBSHEET_CHECKOUT" if flavour == "pi" else "OPENCODE_CRIBSHEET_CHECKOUT"
    tree = tmp_path / "checkout"
    tree.mkdir()
    pin = _resolve(tmp_path, flavour, None)["pin"]
    current = f'echo "crib {pin}"'
    (tmp_path / "bins").mkdir(exist_ok=True)
    uv = tmp_path / "bins" / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n")
    uv.chmod(0o755)
    out = _resolve(tmp_path, flavour, current, cmd_env={var: str(tree)})
    assert out["fetch"]["cmd"] == "uv" and str(tree) in out["fetch"]["args"]
    out = _resolve(tmp_path, flavour, current, cmd_env={var: str(tmp_path / "gone")})
    assert out["fetch"]["cmd"] == "crib"

