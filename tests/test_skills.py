"""The crib-memory skill: served over MCP (SEP-2640 resources + skills/list) and installed by
the standalone installer under mcp-combiner's skills-distribution contract."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension

from crib import skill_install
from crib.app import Crib
from crib.config import Config
from crib.paths import Paths
from crib.server import build_server
from crib.store import InMemoryStore

SKILL = "crib-memory"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def homes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point both install targets into a throwaway home."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return tmp_path


@pytest.fixture()
def mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for v in ("CRIB_CONFIG_DIR", "CRIB_DATA_DIR", "CRIB_INDEX_DIR"):
        monkeypatch.setenv(v, str(tmp_path / v))
    return build_server(Crib(Paths.resolve().ensure(), Config(), InMemoryStore()))


# --- served over MCP ------------------------------------------------------------


def test_the_skill_is_served_as_resources(mcp) -> None:
    async def scenario() -> tuple[list[str], str, str]:
        async with Client(mcp) as client:
            uris = [str(r.uri) for r in await client.list_resources()]
            skill_md = await client.read_resource(f"skill://{SKILL}/SKILL.md")
            manifest = await client.read_resource(f"skill://{SKILL}/_manifest")
        return uris, getattr(skill_md[0], "text", ""), getattr(manifest[0], "text", "")

    uris, skill_md, manifest = asyncio.run(scenario())
    assert f"skill://{SKILL}/SKILL.md" in uris
    assert skill_md.startswith(f"---\nname: {SKILL}\n")
    # The installer's digest is defined over exactly this _manifest text.
    assert manifest == skill_install.manifest_json(skill_install.packaged_skill())


def test_skills_list_on_a_modern_session(mcp) -> None:
    async def scenario() -> list[str]:
        async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
            return [str(s.uri) for s in await client.list_skills()]

    assert asyncio.run(scenario()) == [f"skill://{SKILL}/SKILL.md"]


def test_the_always_on_parts_are_short_and_point_at_the_skill(mcp) -> None:
    """The cues stay always-on (directive + server instructions); the detail
    moved to the skill, which carries what the directive used to."""
    directive = (ROOT / "DIRECTIVE.md").read_text()
    assert len(directive) < 4000 and SKILL in directive
    for cue in ("code_lookup", "note_lookup", "design_add", "plan_add", "project="):
        assert cue in directive, cue
    # The plan and design cues stay STRONG here, not only in the skill: a
    # skill loads once the model already thinks of crib, and these must fire
    # before that (George, 2026-11-30).
    for strong in ("walk past most", "Catch yourself", "owe it to the graph",
                   "first I'll", "plan_lookup", "plan_status", "plan_next",
                   "design_lookup", "design_check", "drops the edges"):
        assert strong in directive, strong
    instr = mcp.instructions or ""
    assert f"skill://{SKILL}/SKILL.md" in instr
    assert f"skill://cribsheet/{SKILL}/SKILL.md" in instr  # behind mcp-combiner
    body = skill_install.packaged_skill().files["SKILL.md"].decode()
    for detail in (
        "design_supersede",
        "design_reaffirm",
        "plan_next",
        "design_import",
        "design_promote",
        "learning_add",
        "claude_memory",
    ):
        assert detail in body, detail


# --- standalone installer --------------------------------------------------------


def _marker(directory: Path) -> dict[str, str]:
    data: dict[str, str] = json.loads((directory / ".installed-by").read_text())
    return data


def test_install_writes_the_skill_and_its_marker(homes: Path) -> None:
    roots: dict[skill_install.Target, Path] = {
        "claude": homes / "claude" / "skills",
        "agents": homes / ".agents" / "skills",
    }
    for target, root in roots.items():
        outcome = skill_install.install(target)
        assert outcome.action == "installed" and outcome.path == root / SKILL
        assert (root / SKILL / "SKILL.md").is_file()
        marker = _marker(root / SKILL)
        manifest = skill_install.manifest_json(skill_install.packaged_skill())
        assert marker["owner"] == "standalone" and marker["source"] == "cribsheet"
        assert marker["skill"] == SKILL
        assert (
            marker["digest"]
            == "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
        )
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", marker["installed_at"])
        assert [p.name for p in root.iterdir()] == [SKILL]  # no staging left behind


def test_claude_target_falls_back_to_dot_claude(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert skill_install.target_dir("claude") == tmp_path / ".claude" / "skills"


def test_reinstall_is_a_no_op_when_current_and_updates_when_stale(homes: Path) -> None:
    skill_install.install("claude")
    assert skill_install.install("claude").action == "current"
    directory = homes / "claude" / "skills" / SKILL
    marker = _marker(directory)
    marker["digest"] = "sha256:" + "0" * 64
    (directory / ".installed-by").write_text(json.dumps(marker))
    (directory / "stray.md").write_text("old file")
    assert skill_install.install("claude").action == "updated"
    assert not (directory / "stray.md").exists()  # replaced wholesale, not merged


def test_a_combiner_owned_copy_is_left_alone(homes: Path) -> None:
    directory = homes / "claude" / "skills" / SKILL
    directory.mkdir(parents=True)
    marker = {"owner": "mcp-combiner", "source": "cribsheet", "skill": SKILL}
    (directory / ".installed-by").write_text(json.dumps(marker))
    (directory / "SKILL.md").write_text("combiner copy")
    assert skill_install.install("claude").action == "combiner-managed"
    assert skill_install.uninstall("claude").action == "combiner-managed"
    assert (directory / "SKILL.md").read_text() == "combiner copy"
    assert "managed by mcp-combiner" in skill_install.status("claude")
    assert "leaves it alone" in skill_install.status("claude")


@pytest.mark.parametrize(
    "marker",
    [None, {"owner": "standalone", "source": "svg-mcp", "skill": SKILL}],
    ids=["unmarked", "other-source"],
)
def test_unmarked_or_foreign_copies_are_skipped(
    homes: Path, marker: dict[str, str] | None
) -> None:
    directory = homes / "claude" / "skills" / SKILL
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text("someone else's")
    if marker is not None:
        (directory / ".installed-by").write_text(json.dumps(marker))
    install = skill_install.install("claude")
    remove = skill_install.uninstall("claude")
    assert install.action == remove.action == "skipped" and not install.ok
    assert (directory / "SKILL.md").read_text() == "someone else's"


def test_uninstall_removes_only_our_copy(homes: Path) -> None:
    assert skill_install.uninstall("agents").action == "absent"
    skill_install.install("agents")
    assert skill_install.uninstall("agents").action == "removed"
    assert not (homes / ".agents" / "skills" / SKILL).exists()


def test_cli(homes: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert skill_install.cli(["install"]) == 0
    assert skill_install.cli(["status", "--target", "agents"]) == 0
    out = capsys.readouterr().out
    assert "claude: installed" in out and "agents: installed" in out
    assert "agents: standalone copy" in out and "up to date" in out
    (homes / "claude" / "skills" / SKILL / ".installed-by").unlink()
    assert (
        skill_install.cli(["install", "--target", "claude"]) == 1
    )  # now unmarked: skipped


# --- ported from svg-mcp's tests (installers kept in lockstep) --------------------


def test_symlinked_skill_dir_is_never_written_or_removed(homes: Path) -> None:
    real = homes / "elsewhere" / SKILL
    real.mkdir(parents=True)
    (real / "SKILL.md").write_text("mine")
    root = homes / "claude" / "skills"
    root.mkdir(parents=True)
    (root / SKILL).symlink_to(real)
    install = skill_install.install("claude")
    remove = skill_install.uninstall("claude")
    assert install.action == remove.action == "skipped"
    assert "symlink" in install.message
    assert (real / "SKILL.md").read_text() == "mine"


def test_symlinked_target_dir_is_followed(homes: Path) -> None:
    real = homes / "real-skills"
    real.mkdir()
    (homes / "claude").mkdir()
    (homes / "claude" / "skills").symlink_to(real)
    assert skill_install.install("claude").action == "installed"
    assert (real / SKILL / "SKILL.md").is_file()


def test_unwritable_target_is_reported_not_raised(homes: Path) -> None:
    root = homes / "claude" / "skills"
    root.mkdir(parents=True)
    root.chmod(0o500)
    try:
        outcome = skill_install.install("claude")
    finally:
        root.chmod(0o700)
    assert outcome.action == "skipped" and "couldn't write" in outcome.message


def test_skip_warnings_go_to_stderr(
    homes: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = homes / "claude" / "skills" / SKILL
    directory.mkdir(parents=True)
    assert skill_install.cli(["install", "--target", "claude"]) == 1
    captured = capsys.readouterr()
    assert "not touching it" in captured.err and captured.out == ""


def test_a_failed_swap_never_destroys_the_previous_copy(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both the swap and the restore fail (e.g. a concurrent installer): the previous copy
    must survive in the staging folder, and the message must say where."""
    skill_install.install("claude")
    directory = homes / "claude" / "skills" / SKILL
    (directory / "user-note.md").write_text("keep me")
    marker = _marker(directory)
    marker["digest"] = "sha256:" + "0" * 64  # force an update
    (directory / ".installed-by").write_text(json.dumps(marker))

    real_rename = Path.rename

    def failing_rename(self: Path, target: Path | str) -> Path:
        if Path(target) == directory:
            raise OSError(39, "Directory not empty")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)
    outcome = skill_install.install("claude")
    monkeypatch.setattr(Path, "rename", real_rename)

    assert outcome.action == "skipped" and "kept at" in outcome.message
    kept = Path(outcome.message.split("kept at ")[1].split(":")[0])
    assert (kept / "user-note.md").read_text() == "keep me"


def test_a_failed_swap_with_a_successful_restore_leaves_it_unchanged(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill_install.install("claude")
    directory = homes / "claude" / "skills" / SKILL
    marker = _marker(directory)
    marker["digest"] = "sha256:" + "0" * 64
    (directory / ".installed-by").write_text(json.dumps(marker))
    real_rename = Path.rename

    def fail_new_only(self: Path, target: Path | str) -> Path:
        if self.name == "new" and Path(target) == directory:
            raise OSError(39, "Directory not empty")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_new_only)
    outcome = skill_install.install("claude")
    monkeypatch.setattr(Path, "rename", real_rename)
    assert outcome.action == "skipped" and "left unchanged" in outcome.message
    assert (directory / "SKILL.md").is_file()
    assert [p.name for p in directory.parent.iterdir()] == [SKILL]  # staging cleaned up


def test_marker_source_is_the_servers_own_name(mcp) -> None:
    """mcp-combiner treats a standalone copy as the same source when the marker's `source`
    equals the server's serverInfo.name (or its config key), so the two must not drift."""
    server_name, source = mcp.name, skill_install.SOURCE
    assert source == server_name


def test_cli_action_defaults_to_install(homes: Path) -> None:
    assert skill_install.cli(["--target", "agents"]) == 0
    assert (homes / ".agents" / "skills" / SKILL / "SKILL.md").is_file()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("", {"claude": "installed"}),
        ("status --target agents", {"agents": "not installed"}),
        ("--target agents", {"agents": "installed"}),
        ("uninstall --target all", {"claude": "isn't installed", "agents": "isn't installed"}),
    ],
)
def test_the_claude_command_defaults_its_target_by_prepending(homes, capsys, args,
                                                               expected) -> None:
    """/cribsheet:skill runs `bin/crib skills --target claude $ARGUMENTS`: the
    default target comes FIRST, so a typed --target (later) wins, and an empty
    action installs."""
    import shlex

    from crib import cli

    command = (ROOT / "plugins" / "claude" / "commands" / "skill.md").read_text()
    assert '/bin/crib" skills --target claude $ARGUMENTS`' in command
    assert cli.main(["skills", "--target", "claude", *shlex.split(args)]) in (0, 1)
    out = capsys.readouterr().out + capsys.readouterr().err
    for target, word in expected.items():
        line = next(ln for ln in out.splitlines() if ln.startswith(f"{target}:"))
        assert word in line, out
    assert len([ln for ln in out.splitlines() if ln.split(":")[0] in ("claude", "agents")]) == len(expected)
