"""Bundles: a self-contained, disposable crib root handed to a sandbox (plan
"Overlays 5"; design "Transient projects, out-of-store homes, and code
overlays", parts 6, 7, 9)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from crib import bundle as bundles
from crib.app import Crib
from crib.config import Config
from crib.errors import CribUserError
from crib.paths import ROOT_ENV, Paths
from crib.store import InMemoryStore


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def trusted(tmp_path, monkeypatch):
    """A trusted-side crib with a base project (`toucan`, indexed from a repo
    with a .crib) and a context project (`llmkit`)."""
    monkeypatch.setenv("CRIB_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CRIB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CRIB_INDEX_DIR", str(tmp_path / "index"))
    monkeypatch.setenv(ROOT_ENV, "x")
    monkeypatch.delenv(ROOT_ENV)
    monkeypatch.delenv("CRIB_WRITABLE", raising=False)
    paths = Paths.resolve().ensure()
    crib = Crib(paths, Config(), InMemoryStore())
    run(
        crib.store_note("the base knows sprockets", title="Base note", project="toucan")
    )
    run(crib.design_add("Ground", "A decision.", project="toucan"))
    run(crib.store_note("the context knows gears", title="Ctx note", project="llmkit"))
    repo = tmp_path / "toucan-repo"
    repo.mkdir()
    (repo / ".crib").write_text(
        'project: toucan\npaths:\n  - "src/**/*.py"\nstore: evil\n'
    )
    from crib.codeindex import SymbolIndex

    si = SymbolIndex(paths.project_dir("toucan"))
    si.set_source_root(repo)
    (si.root / "rec.toml").write_text('symbol_ref = "a.py#f"\n')
    (paths.config_dir / "lsp.json").write_text("{}\n")
    return paths


def _create(paths, tmp_path, **kw):
    return bundles.create(
        paths,
        Config(),
        tmp_path / "b",
        "toucan:pr-1",
        kw.pop("context", ["llmkit"]),
        **kw,
    )


def test_create_writes_a_self_contained_bundle(trusted, tmp_path):
    out = _create(trusted, tmp_path)
    b = tmp_path / "b"
    assert out["overlay"] == "toucan@pr-1" and out["context"] == ["llmkit"]
    ov = b / "data" / "projects" / "toucan@pr-1"
    assert (ov / "notes" / "base-note.md").exists()
    assert any((ov / "design").glob("*.md"))
    assert (ov / "symbol_index" / "rec.toml").exists()
    stub = (ov / ".cribproject").read_text()
    assert "transient: true" in stub and "expires:" not in stub  # the caller's
    trusted_crib = (ov / ".crib").read_text()
    assert "project: toucan@pr-1" in trusted_crib and "src/**/*.py" in trusted_crib
    assert "store" not in trusted_crib  # residency never carried
    assert (b / "context" / "llmkit" / "notes" / "ctx-note.md").exists()
    # the context project lives WHOLE in the context dir, nothing in the root
    assert (b / "context" / "llmkit" / ".cribproject").is_file()
    assert "store_root" not in (b / "context" / "llmkit" / ".cribproject").read_text()
    assert not (b / "data" / "projects" / "llmkit").exists()
    cfg = (b / "config" / "config.toml").read_text()
    assert 'writable = ["toucan@pr-1"]' in cfg and 'mode = "embedded"' in cfg
    assert 'context_dir = "$ROOT/context"' in cfg
    assert (b / "config" / "lsp.json").exists()
    import tomllib

    m = tomllib.loads((b / "bundle.toml").read_text())
    assert m["overlay"] == "toucan@pr-1" and m["context"] == ["llmkit"]
    assert (
        "expires" not in m
        and "max_expires" not in bundles.registry(trusted)[str(b.resolve())]
    )
    assert str(b.resolve()) in bundles.registry(trusted)
    assert not any(b.rglob(".versions"))


def test_create_refuses_bad_input(trusted, tmp_path):
    with pytest.raises(CribUserError, match="<base>:<name>"):
        bundles.create(trusted, Config(), tmp_path / "x", "toucan", [])
    with pytest.raises(CribUserError, match="no project 'nope'"):
        bundles.create(trusted, Config(), tmp_path / "x", "nope:pr", [])
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "f").write_text("x")
    with pytest.raises(CribUserError, match="isn't empty"):
        bundles.create(trusted, Config(), tmp_path / "full", "toucan:pr", [])


def test_the_sandbox_opens_it_confined(trusted, tmp_path, monkeypatch):
    """Opened with --root: the overlay is writable, the context readable and
    read-only, and everything indexes from the bundle's own files."""
    _create(trusted, tmp_path)
    monkeypatch.setenv(ROOT_ENV, str(tmp_path / "b"))
    paths = Paths.resolve()
    cfg = Config.load(paths.config_file)
    assert cfg.writable == ["toucan@pr-1"]
    box = Crib(paths, cfg, InMemoryStore())
    run(box.reconcile_all())
    assert any(
        "base-note" in h.relpath for h in box.lookup("sprockets", project="toucan@pr-1")
    )
    assert any("ctx-note" in h.relpath for h in box.lookup("gears", project="llmkit"))
    run(box.store_note("review finding", title="Finding", project="toucan@pr-1"))
    from crib.access import ReadOnlyProject

    with pytest.raises(ReadOnlyProject):
        run(box.store_note("nope", title="Nope", project="llmkit"))


def test_delete_trusts_the_registry_not_the_manifest(trusted, tmp_path):
    """The manifest is writable in the sandbox: a planted path in it is never
    deleted; only the registered bundle and context dirs are."""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("precious")
    out = _create(trusted, tmp_path, context_to=tmp_path / "ctx")
    b = tmp_path / "b"
    (b / "bundle.toml").write_text(
        (b / "bundle.toml").read_text() + f"context_dir = {json.dumps(str(victim))}\n"
    )
    gone = bundles.delete(trusted, b)
    assert set(gone["removed"]) == {str(b.resolve()), out["context_dir"]}
    assert (victim / "keep").read_text() == "precious"
    with pytest.raises(CribUserError, match="not a registered bundle"):
        bundles.delete(trusted, b)


def test_listing_states(trusted, tmp_path):
    _create(trusted, tmp_path)
    rows = bundles.listing(trusted)
    assert len(rows) == 1 and rows[0]["state"] == "present"
    import shutil

    shutil.rmtree(tmp_path / "b")
    assert bundles.listing(trusted)[0]["state"] == "missing"


def test_the_cli(trusted, tmp_path, capsys):
    from crib import cli

    assert (
        cli.main(
            [
                "bundle",
                "create",
                str(tmp_path / "b"),
                "--overlay",
                "toucan:pr-1",
                "--context",
                "llmkit",
            ]
        )
        == 0
    )
    assert "crib --root" in capsys.readouterr().out
    assert cli.main(["--json", "bundle", "list"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["overlay"] == "toucan@pr-1"
    assert cli.main(["bundle", "delete", str(tmp_path / "b")]) == 0
    assert cli.main(["bundle", "delete", str(tmp_path / "b")]) == 2


def test_a_location_may_be_a_token_itself():

    from crib.config import expand_location

    locs = {"ROOT": "/mnt/bundle", "CONTEXT": "$ROOT/context"}
    assert expand_location("$CONTEXT/llmkit", locs) == Path(
        "/mnt/bundle/context/llmkit"
    )
    cyc = {"A": "$B/x", "B": "$A/y"}
    expand_location("$A/z", cyc)  # a cycle terminates (whatever it yields)


# ── 5b: the bundle's vectors ─────────────────────────────────────────────────


class _CountingEmbedder:
    """A cacheable (non-hash) embedder that counts what it computes."""

    model_id = "test-counting"
    dim = 8

    def __init__(self, calls):
        self.calls = calls

    def _vec(self, t):
        import hashlib

        d = hashlib.sha256(t.encode()).digest()
        v = [b / 255.0 for b in d[: self.dim]]
        n = sum(x * x for x in v) ** 0.5 or 1.0
        return [x / n for x in v]

    def embed(self, texts):
        self.calls.extend(texts)
        return [self._vec(t) for t in texts]

    def embed_query(self, texts):
        return [self._vec(t) for t in texts]


@pytest.fixture()
def counting(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "crib.app.build_embedder", lambda cfg, stored_dim=None: _CountingEmbedder(calls)
    )
    return calls


def test_create_builds_the_bundle_store_and_its_vector_file(
    trusted, tmp_path, counting
):
    out = bundles.create(trusted, Config(), tmp_path / "b", "toucan:pr-1", ["llmkit"])
    b = tmp_path / "b"
    assert out["vectors"] and out["vectors"] > 0
    assert (b / "data" / "embed-cache.parquet").is_file()
    assert (b / "index" / "duckdb" / "crib.duckdb").is_file()  # a ready store too
    assert counting  # first time: computed


def test_vectors_read_through_the_main_cache(trusted, tmp_path, counting):
    """A second bundle of the same projects computes nothing: every vector is
    found in the main store's cache (filled here from the first bundle)."""
    from crib.store_duckdb import DuckDBStore

    bundles.create(trusted, Config(), tmp_path / "b1", "toucan:pr-1", ["llmkit"])
    main = DuckDBStore.embedded(trusted.duckdb_file)
    main.ec_import(tmp_path / "b1" / "data" / "embed-cache.parquet")
    main.close()
    counting.clear()
    out = bundles.create(trusted, Config(), tmp_path / "b2", "toucan:pr-2", ["llmkit"])
    assert out["vectors"] and counting == []


def test_a_store_rebuilt_elsewhere_reembeds_nothing(
    trusted, tmp_path, counting, monkeypatch
):
    """The sandbox keeps its store on scratch (--store): the fresh store loads
    the bundle's vector file, and the rebuild computes nothing."""
    from crib.app import _build_store

    bundles.create(trusted, Config(), tmp_path / "b", "toucan:pr-1", ["llmkit"])
    counting.clear()
    monkeypatch.setenv(ROOT_ENV, str(tmp_path / "b"))
    monkeypatch.setenv("CRIB_STORE", str(tmp_path / "scratch"))
    paths = Paths.resolve().ensure()
    cfg = Config.load(paths.config_file)
    store, close = _build_store(paths, cfg)
    try:
        box = Crib(paths, cfg, store)
        from crib.store_duckdb import DuckDBStore

        assert isinstance(store, DuckDBStore)
        assert store.ec_count() > 0  # loaded from the bundle's file
        run(box.reconcile_all())
        for p in ("toucan@pr-1", "llmkit"):
            box.code.refresh(p)
            box.code.fill_vectors(p)
        assert counting == []
        assert any(
            "base-note" in h.relpath
            for h in box.lookup("sprockets", project="toucan@pr-1")
        )
    finally:
        if close is not None:
            close()


def test_no_vectors_skips_the_store(trusted, tmp_path, counting):
    out = bundles.create(
        trusted, Config(), tmp_path / "b", "toucan:pr-1", [], vectors=False
    )
    assert out["vectors"] is None and counting == []
    assert not (tmp_path / "b" / "data" / "embed-cache.parquet").exists()


def test_the_trusted_source_root_is_never_carried(trusted, tmp_path):
    """`.source_root` is the trusted machine's repo path: a sandbox would
    revalidate against it (dropping records, or reading trusted code)."""
    bundles.create(
        trusted, Config(), tmp_path / "b", "toucan:pr-1", ["llmkit"], vectors=False
    )
    assert not list((tmp_path / "b").rglob(".source_root"))


def test_a_read_only_projects_records_survive_revalidation(
    trusted, tmp_path, monkeypatch
):
    """Inside the sandbox a context project is read-only: revalidation and
    file drops never touch its records, even if a source root says files are
    gone."""
    from crib.codeindex import SymbolIndex

    bundles.create(
        trusted, Config(), tmp_path / "b", "toucan:pr-1", ["llmkit"], vectors=False
    )
    monkeypatch.setenv(ROOT_ENV, str(tmp_path / "b"))
    paths = Paths.resolve()
    paths = paths.with_context(Config.load(paths.config_file))
    assert paths.in_context("llmkit")
    si = SymbolIndex(paths.project_dir("llmkit"))
    si.write(
        {
            "fqn": "m.f",
            "name": "f",
            "kind": "function",
            "lang": "python",
            "module": "m",
            "parent": "",
            "content_hash": "h",
            "file": "m.py",
            "line": 1,
            "signature": "def f():",
            "description": "d",
            "container": [],
            "calls": [],
            "called_by": [],
            "name_terms": ["f"],
            "symbol_ref": "m.py#f",
        }
    )
    si.set_source_root(tmp_path / "gone")  # e.g. a path that isn't in the pod
    box = Crib(paths, Config.load(paths.config_file), InMemoryStore())
    box._revalidate("llmkit")
    box._drop_file("llmkit", "m.py")
    assert [e["name"] for e in box.code.records("llmkit")] == ["f"]


# ── review fixes: the trusted side vs a hostile sandbox ──────────────────────


def test_a_failed_create_leaves_nothing_behind(trusted, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(bundles, "_build_vectors", boom)
    with pytest.raises(RuntimeError):
        bundles.create(
            trusted,
            Config(),
            tmp_path / "b",
            "toucan:pr-1",
            ["llmkit"],
            context_to=tmp_path / "ctx",
        )
    assert not (tmp_path / "b").exists() and not (tmp_path / "ctx").exists()
    assert bundles.registry(trusted) == {}
    monkeypatch.undo()
    bundles.create(trusted, Config(), tmp_path / "b", "toucan:pr-1", [], vectors=False)


def test_a_context_copy_mounted_elsewhere(trusted, tmp_path, monkeypatch):
    """--context-to writes the context copy outside the bundle; --context-mount
    says where the sandbox sees it; a confined instance reads it there."""
    mount = tmp_path / "ro-mount"
    bundles.create(
        trusted,
        Config(),
        tmp_path / "b",
        "toucan:pr-1",
        ["llmkit"],
        context_to=mount,
        context_mount=str(mount),
        vectors=False,
    )
    assert (mount / "llmkit" / "notes" / "ctx-note.md").exists()
    assert not (tmp_path / "b" / "context").exists()
    assert (
        f'context_dir = "{mount}"'
        in (tmp_path / "b" / "config" / "config.toml").read_text()
    )
    monkeypatch.setenv(ROOT_ENV, str(tmp_path / "b"))
    paths = Paths.resolve()
    box = Crib(paths, Config.load(paths.config_file), InMemoryStore())
    assert box.project_paths("llmkit").data_root == mount / "llmkit"
    run(box.reconcile_all())
    assert any("ctx-note" in h.relpath for h in box.lookup("gears", project="llmkit"))


# ── re-review fixes ──────────────────────────────────────────────────────────


def test_a_failed_create_never_touches_a_preexisting_context_to(
    trusted, tmp_path, monkeypatch
):
    """--context-to given without --context: a failure leaves it alone (B-2)."""
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "precious.txt").write_text("keep me")

    def boom(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(bundles, "_build_vectors", boom)
    with pytest.raises(KeyboardInterrupt):
        bundles.create(
            trusted, Config(), tmp_path / "b", "toucan:pr-1", [], context_to=mine
        )
    assert (mine / "precious.txt").read_text() == "keep me"
    assert not (tmp_path / "b").exists()


# ── context projects: a read-only second projects dir ───────────────────────


def test_a_context_project_is_read_only_and_cannot_be_shadowed(
    trusted, tmp_path, monkeypatch
):
    _create(trusted, tmp_path)
    b = tmp_path / "b"
    cfgf = b / "config" / "config.toml"
    # even listed as writable, and even with a same-named dir planted in the root
    cfgf.write_text(
        cfgf.read_text().replace(
            'writable = ["toucan@pr-1"]', 'writable = ["toucan@pr-1", "llmkit"]'
        )
    )
    (b / "data" / "projects" / "llmkit" / "notes").mkdir(parents=True)
    monkeypatch.setenv(ROOT_ENV, str(b))
    paths = Paths.resolve()
    box = Crib(paths, Config.load(paths.config_file), InMemoryStore())
    assert box.paths.project_dir("llmkit") == b / "context" / "llmkit"
    with pytest.raises(CribUserError, match="read-only context project"):
        run(box.store_note("nope", title="Nope", project="llmkit"))


def test_a_read_only_context_mount_loads_without_writing(
    trusted, tmp_path, monkeypatch
):
    """The pod mounts the context read-only: opening, reconciling and reading
    never write there."""
    import os
    import stat

    _create(trusted, tmp_path)
    b = tmp_path / "b"
    ctx = b / "context"
    files = [p for p in ctx.rglob("*")]
    for p in [ctx, *files]:
        p.chmod(p.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    try:
        before = {p: p.stat().st_mtime_ns for p in [ctx, *files]}
        monkeypatch.setenv(ROOT_ENV, str(b))
        paths = Paths.resolve()
        box = Crib(paths, Config.load(paths.config_file), InMemoryStore())
        r = run(box.reconcile_all())
        assert not r["skipped"]
        assert any(
            "ctx-note" in h.relpath for h in box.lookup("gears", project="llmkit")
        )
        # the enrichment catch-up, with generation on, skips the context project
        monkeypatch.setattr(box, "_may_generate", lambda **kw: True)
        touched: list[str] = []
        monkeypatch.setattr(
            box,
            "_skip_if_unavailable",
            lambda pp, why: touched.append(pp.project) or True,
        )
        run(box._keyword_backlog())
        assert "llmkit" not in touched
        with pytest.raises(CribUserError, match="read-only context project"):
            run(box.enrich(project="llmkit"))
        box.close()
        assert {p: p.stat().st_mtime_ns for p in [ctx, *files]} == before
        assert sorted(ctx.rglob("*")) == sorted(files)
    finally:
        for p in [ctx, *ctx.rglob("*")]:
            os.chmod(p, p.stat().st_mode | stat.S_IWUSR)


# ── nits from round 4 ───────────────────────────────────────────────────────


def test_item_links_resolve_context_projects(trusted, tmp_path, monkeypatch):
    """The CLI's file links find a context project's items in the context dir."""
    from crib import cli, style

    _create(trusted, tmp_path)
    monkeypatch.setenv(ROOT_ENV, str(tmp_path / "b"))
    monkeypatch.setattr(style, "enabled", lambda: True)
    monkeypatch.setattr(style, "file_link", lambda path: str(path))  # no tty here
    monkeypatch.setattr(cli, "_ITEM_PATHS", {})
    link = cli._item_link("llmkit", "ctx-note.md", "notes")
    assert link is not None and "context/llmkit/notes/ctx-note.md" in link


def test_lsp_json_commands_become_bare_names_in_the_bundle(trusted, tmp_path):
    """The bundle runs in another image: a path command from this machine is
    reduced to its bare name (found on PATH there); bare ones are unchanged."""
    import json as _json

    (trusted.config_dir / "lsp.json").write_text(
        _json.dumps(
            {
                "gopls": {"command": "/opt/homebrew/bin/gopls", "args": ["serve"]},
                "ty": {"command": "ty", "args": ["server"]},
            }
        )
    )
    out = bundles.create(
        trusted, Config(), tmp_path / "b", "toucan:pr-1", [], vectors=False
    )
    specs = _json.loads((tmp_path / "b" / "config" / "lsp.json").read_text())
    assert specs["gopls"] == {"command": "gopls", "args": ["serve"]}
    assert specs["ty"]["command"] == "ty"
    assert out["lsp_rewritten"] == {"gopls": "/opt/homebrew/bin/gopls"}


# ── seeding a real project from a bundle ─────────────────────────────────────


def _id_of(text: str) -> str:
    import re

    m = re.search(r"^id: (\S+)", text, re.M)
    assert m is not None, text[:200]
    return m.group(1)


def _seeded_bundle(trusted, tmp_path):
    """A bundle whose overlay gained a decision that rests on the base's."""

    _create(trusted, tmp_path, context=[], vectors=False)
    ov = tmp_path / "b" / "data" / "projects" / "toucan@pr-1"
    base = next((ov / "design").glob("*.md")).read_text()
    base_id = _id_of(base)
    (ov / "design" / "review-finding.md").write_text(
        "---\nid: 01J0000000000000000000000Z\ntitle: Review finding\ntype: design\n"
        f"status: active\ndeps:\n- {base_id}\nchecked: {{}}\n---\n\nFound it.\n"
    )
    return ov, base_id


def test_seed_makes_a_new_project_with_fresh_ids_and_an_intact_graph(trusted, tmp_path):

    ov, base_id = _seeded_bundle(trusted, tmp_path)
    bundles_out = bundles.seed(trusted, tmp_path / "b", "reviewed")
    assert bundles_out["copied"] == {"notes": 1, "design": 2, "symbols": 1}
    dest = trusted.project_dir("reviewed")
    texts = {p.name: p.read_text() for p in (dest / "design").glob("*.md")}
    ids = {n: _id_of(t) for n, t in texts.items()}
    assert (
        base_id not in ids.values() and "01J0000000000000000000000Z" not in ids.values()
    )
    finding = texts["review-finding.md"]
    other = next(i for n, i in ids.items() if n != "review-finding.md")
    assert f"- {other}" in finding  # the dep follows its item to the fresh id
    assert "status: active" in finding
    assert (dest / "symbol_index" / "rec.toml").exists()


def test_seed_options_facets_symbols_proposed(trusted, tmp_path):
    _seeded_bundle(trusted, tmp_path)
    out = bundles.seed(
        trusted,
        tmp_path / "b",
        "r2",
        facet_names=["design"],
        symbols=False,
        proposed=True,
    )
    dest = trusted.project_dir("r2")
    assert out["copied"] == {"design": 2}
    assert not (dest / "notes").exists() and not (dest / "symbol_index").exists()
    assert all(
        "status: proposed" in p.read_text() for p in (dest / "design").glob("*.md")
    )
    with pytest.raises(CribUserError, match="no facet"):
        bundles.seed(trusted, tmp_path / "b", "r3", facet_names=["nope"])


def test_seed_reads_the_bundle_as_untrusted_input(trusted, tmp_path):
    """Symlinked files and dirs, FIFOs and oversized files in the bundle are
    skipped: nothing outside the bundle is read through it."""
    import os

    ov, _ = _seeded_bundle(trusted, tmp_path)
    secret = tmp_path / "secret.md"
    secret.write_text("---\ntitle: secret\n---\nprivate\n")
    (ov / "notes" / "link.md").symlink_to(secret)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.md").write_text("outside\n")
    (ov / "notes" / "sub").symlink_to(tmp_path / "outside")
    os.mkfifo(ov / "notes" / "fifo.md")
    (ov / "notes" / "huge.md").write_text("x" * (bundles._SEED_MAX + 1))
    out = bundles.seed(trusted, tmp_path / "b", "r4")
    dest = trusted.project_dir("r4") / "notes"
    assert out["copied"]["notes"] == 1
    assert sorted(p.name for p in dest.rglob("*")) == ["base-note.md"]


def test_seed_needs_a_bundle_and_names_an_ambiguous_project(trusted, tmp_path):
    with pytest.raises(CribUserError, match="not a bundle"):
        bundles.seed(trusted, tmp_path / "nothing", "x")
    _create(trusted, tmp_path, context=[], vectors=False)
    (tmp_path / "b" / "data" / "projects" / "second").mkdir()
    with pytest.raises(CribUserError, match="name one with --project"):
        bundles.seed(trusted, tmp_path / "b", "x")


def test_the_seed_cli_creates_seeds_and_indexes(trusted, tmp_path, capsys):
    from crib import cli

    _seeded_bundle(trusted, tmp_path)
    assert (
        cli.main(["--no-daemon", "bundle", "seed", str(tmp_path / "b"), "reviewed"])
        == 0
    )
    assert "seeded reviewed" in capsys.readouterr().out
    assert (trusted.project_dir("reviewed") / "design" / "review-finding.md").exists()
    assert (
        cli.main(["--no-daemon", "bundle", "seed", str(tmp_path / "b"), "reviewed"])
        == 2
    )  # exists


def _ULID_RE_IN(text: str) -> bool:
    return bundles._ULID_RE.search(text) is not None


def test_seed_keeps_the_seeded_graph_current(trusted, tmp_path):
    """Ids are rewritten in frontmatter only: prose citing another item's id
    stays byte-identical, so the fingerprints a dependent recorded still hold
    and the seeded project has no stale decisions (review of 09ce0af)."""
    from crib.app import Crib

    crib = Crib(trusted, Config(), InMemoryStore())
    ground = _id_of(
        next((trusted.project_dir("toucan") / "design").glob("*.md")).read_text()
    )
    base = run(
        crib.design_add(
            "Base",
            f"Builds on {ground}; see it for history.",
            deps=[ground],
            project="toucan",
        )
    )
    run(crib.design_add("Child", "Rests on Base.", deps=[base["id"]], project="toucan"))
    assert crib.design_check(project="toucan")["tainted"] == []  # current before
    _create(trusted, tmp_path, context=[], vectors=False)
    out = bundles.seed(trusted, tmp_path / "b", "reviewed")
    src = tmp_path / "b" / "data" / "projects" / "toucan@pr-1" / "design"
    for f in src.glob("*.md"):  # every body arrives byte-identical (ids in prose too)
        seeded_text = (trusted.project_dir("reviewed") / "design" / f.name).read_text()
        assert (
            bundles._split_frontmatter(seeded_text)[1]
            == bundles._split_frontmatter(f.read_text())[1]
        ), f.name
    assert _ULID_RE_IN(
        bundles._split_frontmatter((src / "base.md").read_text())[1]
    )  # the prose really does cite an id
    assert out["dangling_refs"] == 0
    seeded = Crib(trusted, Config(), InMemoryStore())
    run(seeded.reconcile_all())
    check = seeded.design_check(project="reviewed")
    assert check["designs"] == 3 and check["tainted"] == [], check


def test_seed_counts_references_to_items_not_copied(trusted, tmp_path):
    _seeded_bundle(trusted, tmp_path)
    out = bundles.seed(trusted, tmp_path / "b", "r5", facet_names=["design"])
    assert out["dangling_refs"] == 0
    ov = tmp_path / "b" / "data" / "projects" / "toucan@pr-1"
    (ov / "plans").mkdir(exist_ok=True)
    (ov / "plans" / "p.md").write_text(
        "---\nid: 01J0000000000000000000000P\ntitle: P\ntype: plan\nstatus: todo\n"
        "deps:\n- 01J0000000000000000000000Z\n---\n\nwork\n"
    )
    out = bundles.seed(trusted, tmp_path / "b", "r6", facet_names=["plans"])
    assert out["dangling_refs"] == 1  # its dep is a design item, not copied


def test_proposed_changes_only_the_frontmatter(trusted, tmp_path):
    ov, _ = _seeded_bundle(trusted, tmp_path)
    (ov / "design" / "quoted.md").write_text(
        "---\nid: 01J0000000000000000000000Q\ntitle: Q\ntype: design\n"
        "status: superseded\n---\n\nexample:\nstatus: active\nend\n"
    )
    bundles.seed(trusted, tmp_path / "b", "r7", proposed=True)
    text = (trusted.project_dir("r7") / "design" / "quoted.md").read_text()
    assert "status: superseded" in text and "\nstatus: active\nend" in text


def test_seed_refuses_a_symlinked_data_dir(trusted, tmp_path):
    _create(trusted, tmp_path, context=[], vectors=False)
    b = tmp_path / "b"
    import shutil

    shutil.move(str(b / "data"), str(tmp_path / "elsewhere"))
    (b / "data").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(CribUserError, match="symlink"):
        bundles.seed(trusted, b, "x")


def test_seed_caps_the_total(trusted, tmp_path, monkeypatch):
    _seeded_bundle(trusted, tmp_path)
    monkeypatch.setattr(bundles, "_SEED_MAX_FILES", 1)
    with pytest.raises(CribUserError, match="refusing"):
        bundles.seed(trusted, tmp_path / "b", "x")


def test_listing_drops_old_expiry_fields(trusted, tmp_path):
    _create(trusted, tmp_path, context=[], vectors=False)
    reg = bundles.registry(trusted)
    for entry in reg.values():
        entry["expires"] = entry["max_expires"] = "2026-01-01T00:00:00+00:00"
    bundles._save_registry(trusted, reg)
    row = bundles.listing(trusted)[0]
    assert "expires" not in row and "max_expires" not in row


@pytest.mark.parametrize(
    "text",
    [
        "---\r\nid: 01J00000000000000000000CRX\r\ntitle: C\r\ntype: design\r\n"
        "status: active\r\n---\r\n\r\nCRLF body cites 01J00000000000000000000CRX.\r\n",
        "---\nid: 01J00000000000000000000EFX\ntitle: E\ntype: design\nstatus: active\n---",
        "---\nid: 01J00000000000000000000SPX\ntitle: S\ntype: design\nstatus: active\n--- \n"
        "\nbody\n---\nmore 01J00000000000000000000SPX\n",
    ],
    ids=["crlf", "fence-at-eof", "fence-with-space"],
)
def test_seed_splits_frontmatter_as_crib_does(trusted, tmp_path, text):
    """The splitter follows notes.parse: CRLF, a closing fence at EOF, a fence
    line with trailing space. The id is renewed (no collision with the source),
    --proposed applies, and the body is untouched (re-review of 1c50bf8)."""

    from crib import notes

    ov, _ = _seeded_bundle(trusted, tmp_path)
    old = _id_of(text)
    assert bundles._ULID_RE.fullmatch(old), old  # a valid ULID, or nothing renews it
    (ov / "design" / "edge.md").write_text(text, newline="")
    bundles.seed(trusted, tmp_path / "b", "edge", proposed=True)
    out = (trusted.project_dir("edge") / "design" / "edge.md").read_bytes().decode()
    fm, body = notes.parse(out)
    _fm0, body0 = notes.parse(text)
    assert fm["id"] != old and fm["status"] == "proposed"
    assert body == body0  # prose, including the id it cites, byte-identical


def test_seed_refuses_mid_walk_before_reading_past_the_cap(
    trusted, tmp_path, monkeypatch
):
    _seeded_bundle(trusted, tmp_path)
    reads: list[str] = []
    real = bundles.os.read

    def counting(fd, n):
        reads.append("r")
        return real(fd, n)

    monkeypatch.setattr(bundles.os, "read", counting)
    monkeypatch.setattr(bundles, "_SEED_MAX_FILES", 1)
    with pytest.raises(CribUserError, match="refusing"):
        bundles.seed(trusted, tmp_path / "b", "x")
    assert len(reads) == 1  # the second file was never read


def test_proposed_handles_a_quoted_status(trusted, tmp_path):
    ov, _ = _seeded_bundle(trusted, tmp_path)
    (ov / "design" / "q.md").write_text(
        "---\nid: 01J0000000000000000000000Y\ntitle: Q\ntype: design\n"
        "status: 'active'\n---\n\nbody\n"
    )
    bundles.seed(trusted, tmp_path / "b", "q", proposed=True)
    from crib import notes

    fm, _ = notes.parse((trusted.project_dir("q") / "design" / "q.md").read_text())
    assert fm["status"] == "proposed"


def test_a_ulid_in_a_title_is_not_a_dangling_reference(trusted, tmp_path):
    ov, _ = _seeded_bundle(trusted, tmp_path)
    (ov / "design" / "t.md").write_text(
        "---\nid: 01J0000000000000000000000T\ntitle: about 01J0000000000000000000000X\n"
        "type: design\nstatus: active\n---\n\nbody\n"
    )
    assert bundles.seed(trusted, tmp_path / "b", "t")["dangling_refs"] == 0


def test_a_wrapped_title_and_a_commented_status(trusted, tmp_path):
    """A ULID in a folded title's continuation is not a reference; --proposed
    still applies to `status: active  # comment` (review of the dev6 range)."""
    from crib import notes

    ov, _ = _seeded_bundle(trusted, tmp_path)
    (ov / "design" / "w.md").write_text(
        "---\nid: 01J0000000000000000000000W\ntitle: >-\n  long title naming\n"
        "  01J0000000000000000000000X here\ntype: design\n"
        "status: active  # settled at review\n---\n\nbody\n")
    out = bundles.seed(trusted, tmp_path / "b", "w", proposed=True)
    assert out["dangling_refs"] == 0
    fm, _ = notes.parse((trusted.project_dir("w") / "design" / "w.md").read_text())
    assert fm["status"] == "proposed"
