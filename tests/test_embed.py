"""Asymmetric query-instruction handling (recall-sensitive, regression-prone)."""

from crib.config import EmbedConfig
from crib.embed import (
    _BGE_EN_QUERY_INSTRUCTION,
    HashEmbedder,
    _resolve_query_prefix,
)


def test_bge_en_gets_query_instruction_by_default():
    cfg = EmbedConfig(model="st:BAAI/bge-small-en-v1.5")
    assert (
        _resolve_query_prefix(cfg, "BAAI/bge-small-en-v1.5")
        == _BGE_EN_QUERY_INSTRUCTION
    )


def test_explicit_empty_prefix_disables_instruction():
    cfg = EmbedConfig(model="st:BAAI/bge-small-en-v1.5", query_prefix="")
    assert _resolve_query_prefix(cfg, "BAAI/bge-small-en-v1.5") == ""


def test_custom_prefix_wins():
    cfg = EmbedConfig(model="st:whatever", query_prefix="query: ")
    assert _resolve_query_prefix(cfg, "whatever") == "query: "


def test_non_bge_models_get_no_instruction():
    cfg = EmbedConfig(model="fe:intfloat/e5-small")
    assert _resolve_query_prefix(cfg, "intfloat/e5-small") == ""
    # multilingual bge-m3 doesn't use the English s2p instruction
    assert (
        _resolve_query_prefix(EmbedConfig(model="fe:BAAI/bge-m3"), "BAAI/bge-m3") == ""
    )


def test_hash_embedder_query_is_symmetric():
    emb = HashEmbedder(dim=64)
    assert emb.embed_query(["hello world"]) == emb.embed(["hello world"])


# ── The hash fallback must not silently answer over real-model vectors ────────


def _uninstalled(monkeypatch):
    """Make every real backend look uninstalled (the ImportError path)."""
    import crib.embed as e

    for name in ("SentenceTransformerEmbedder", "FastEmbedEmbedder"):
        monkeypatch.setattr(
            e,
            name,
            lambda *a, **k: (_ for _ in ()).throw(ImportError("no backend here")),
        )


def test_hash_fallback_still_applies_to_an_empty_store(monkeypatch):
    import pytest

    from crib.embed import build_embedder

    _uninstalled(monkeypatch)
    cfg = EmbedConfig(model="fe:BAAI/bge-small-en-v1.5")
    # nothing stored yet → degrade (a missing optional dep can't brick the server)
    assert isinstance(build_embedder(cfg, stored_dim=None), HashEmbedder)
    # …and a store that already holds hash vectors at the same dim is compatible
    assert isinstance(build_embedder(cfg, stored_dim=cfg.dim), HashEmbedder)
    # but real-model vectors are NOT: hash queries against them rank by a
    # meaningless dot product, at full confidence, with nothing saying so.
    with pytest.raises(RuntimeError, match="not installed"):
        build_embedder(cfg, stored_dim=384)


def test_m2v_embeds_with_model2vec_normalised(monkeypatch):
    """m2v:<model> builds a model2vec StaticModel (a stand-in here: no download)."""
    import sys
    import types

    from crib.embed import build_embedder

    class FakeStatic:
        name = ""

        @classmethod
        def from_pretrained(cls, name):
            inst = cls()
            inst.name = name
            return inst

        def encode(self, texts):
            return [[3.0, 4.0] for _ in texts]

    monkeypatch.setitem(
        sys.modules, "model2vec", types.SimpleNamespace(StaticModel=FakeStatic)
    )
    e = build_embedder(EmbedConfig(model="m2v:minishlab/potion-base-8M"))
    assert e.model_id == "m2v:minishlab/potion-base-8M" and e.dim == 2
    assert e.embed(["x"]) == [[0.6, 0.8]]


def test_a_missing_backend_names_its_own_install(monkeypatch, capsys):
    import sys

    from crib.embed import HashEmbedder, build_embedder

    monkeypatch.setitem(sys.modules, "model2vec", None)
    e = build_embedder(EmbedConfig(model="m2v:minishlab/potion-base-8M"))
    assert isinstance(e, HashEmbedder)
    assert "cribsheet[m2v]" in capsys.readouterr().err


def test_fe_falls_back_to_the_same_model_through_sentence_transformers(monkeypatch, capsys):
    """Python 3.15 has no fastembed (onnxruntime): a fe: model loads through
    sentence-transformers and KEEPS its fe: identity, so a store's vectors and
    cache stay valid (measured: cosine 0.999999 on bge-small, same ranking)."""
    import builtins
    import sys
    import types

    from crib.embed import SentenceTransformerEmbedder, build_embedder

    real = builtins.__import__

    def no_fastembed(name, *a, **kw):
        if name == "fastembed" or name.startswith("fastembed."):
            raise ImportError("no fastembed (Python 3.15)")
        return real(name, *a, **kw)

    class FakeST:
        def __init__(self, name, device=None):
            self.name = name

        def get_embedding_dimension(self):
            return 384

    monkeypatch.setattr(builtins, "__import__", no_fastembed)
    monkeypatch.setitem(sys.modules, "sentence_transformers",
                        types.SimpleNamespace(SentenceTransformer=FakeST))
    monkeypatch.setattr("crib.embed._auto_device", lambda: "cpu")
    e = build_embedder(EmbedConfig(model="fe:BAAI/bge-small-en-v1.5"))
    assert isinstance(e, SentenceTransformerEmbedder)
    assert e.model_id == "fe:BAAI/bge-small-en-v1.5" and e.dim == 384
    assert "through sentence-transformers" in capsys.readouterr().err


def _no_fastembed(monkeypatch, st_cls):
    import builtins
    import sys
    import types

    real = builtins.__import__

    def no_fastembed(name, *a, **kw):
        if name == "fastembed" or name.startswith("fastembed."):
            raise ImportError("no fastembed (Python 3.15)")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_fastembed)
    monkeypatch.setattr("crib.embed._auto_device", lambda: "cpu")
    monkeypatch.setitem(sys.modules, "sentence_transformers",
                        types.SimpleNamespace(SentenceTransformer=st_cls))


class _FakeST:
    def __init__(self, name, device=None):
        self.name = name

    def get_embedding_dimension(self):
        return 768


def test_a_non_bge_fe_model_reembeds_under_st_and_says_to_update(monkeypatch, capsys):
    """Without fastembed, a non-BGE fe: model runs as st:<name>, a different
    identity, so crib's model-change recreate re-embeds the store; the warning
    names the setting to update."""
    from crib.embed import SentenceTransformerEmbedder, build_embedder

    _no_fastembed(monkeypatch, _FakeST)
    e = build_embedder(EmbedConfig(model="fe:nomic-ai/nomic-embed-text-v1.5"))
    assert isinstance(e, SentenceTransformerEmbedder)
    assert e.model_id == "st:nomic-ai/nomic-embed-text-v1.5"
    err = capsys.readouterr().err
    assert "re-embeds the store" in err
    assert 'model (or profile) to "st:nomic-ai/nomic-embed-text-v1.5"' in err


def test_a_bge_fe_model_keeps_its_vectors_but_says_to_update(monkeypatch, capsys):
    from crib.embed import build_embedder

    _no_fastembed(monkeypatch, _FakeST)
    e = build_embedder(EmbedConfig(model="fe:BAAI/bge-small-en-v1.5"))
    assert e.model_id == "fe:BAAI/bge-small-en-v1.5"
    err = capsys.readouterr().err
    assert "nothing is re-embedded" in err and '"st:BAAI/bge-small-en-v1.5"' in err


def test_a_fe_model_sentence_transformers_cannot_load_degrades(monkeypatch, capsys):
    """A name sentence-transformers can't load either takes the usual
    no-backend path (hash on an empty store), never a startup crash."""
    from crib.embed import HashEmbedder, build_embedder

    class FailingST:
        def __init__(self, name, device=None):
            raise OSError("not on the hub")

    _no_fastembed(monkeypatch, FailingST)
    assert isinstance(build_embedder(EmbedConfig(model="fe:Qdrant/clip-ViT-B-32-text")),
                      HashEmbedder)
    err = capsys.readouterr().err
    # the real reason, and a fix that applies ([st] is installed: not "install it")
    assert "not on the hub" in err and "a model sentence-transformers loads" in err
    assert "cribsheet[st]" not in err


def test_a_model_load_failure_on_a_store_with_vectors_names_the_real_cause(monkeypatch):
    """The refusal (a store already holds vectors) carries the load error and a
    fix that applies, not "install it" for a package that is installed."""
    import pytest

    from crib.embed import build_embedder

    class NeedsRemoteCode:
        def __init__(self, name, device=None):
            raise ValueError("requires trust_remote_code=True")

    _no_fastembed(monkeypatch, NeedsRemoteCode)
    with pytest.raises(RuntimeError) as err:
        build_embedder(EmbedConfig(model="fe:jinaai/jina-embeddings-v3"), stored_dim=1024)
    msg = str(err.value)
    assert "trust_remote_code" in msg and "a model sentence-transformers loads" in msg

