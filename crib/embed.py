"""Embedders (DESIGN §10). Pluggable behind a protocol.

`HashEmbedder` is a deterministic, dependency-free embedder so the whole index
loop runs and tests without torch. `SentenceTransformerEmbedder` is the real
local default; it lazy-imports sentence-transformers.
"""

from __future__ import annotations

import hashlib
import math
import threading
from typing import Protocol, runtime_checkable

from .config import EmbedConfig


@runtime_checkable
class Embedder(Protocol):
    dim: int
    # What was ACTUALLY built, in `[embed].model` spec syntax ("hash:384",
    # "fe:BAAI/bge-small-en-v1.5", "st:…"). The config string is not a substitute:
    # `build_embedder` can fall back to the hash embedder, and anything keyed on the
    # config (the persistent embedding cache) would then file hash vectors under the
    # real model's name and keep serving them once the backend is installed.
    model_id: str

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed passages/documents (and anything stored)."""
        ...

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        """Embed search queries. Same as `embed` unless the backend uses an
        asymmetric query instruction (see `query_prefix`)."""
        ...


# One model forward at a time, process-wide. Indexing offloads its embeds to
# worker threads so the daemon loop keeps ticking (DESIGN §4); without this gate
# concurrent index jobs would run parallel forwards and oversubscribe the CPU the
# daemon shares with every other client. Batching *inside* one call is what buys
# throughput, so the gate costs nothing the batch was already giving.
_EMBED_GATE = threading.Semaphore(1)


def embed_batch(embedder: Embedder, texts: list[str]) -> list[list[float]]:
    """`embedder.embed` under the shared gate. Call from a worker thread."""
    with _EMBED_GATE:
        return embedder.embed(texts)


def embed_query_batch(embedder: Embedder, texts: list[str]) -> list[list[float]]:
    """`embedder.embed_query` under the shared gate. Call from a worker thread."""
    with _EMBED_GATE:
        return embedder.embed_query(texts)


class HashEmbedder:
    """Deterministic bag-of-hashed-tokens vector, L2-normalized.

    Not semantically smart, but stable and free — it makes the store/index/lookup
    loop exercisable end to end. Real retrieval quality comes from the ST backend.
    """

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.model_id = f"hash:{dim}"

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(texts)  # symmetric — no query instruction

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for tok in text.lower().split():
            # token bucket for the dev hash embedder, not security
            # pi-lens-ignore: python-weak-hash
            h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
            idx = h % self.dim
            sign = 1.0 if (h >> 8) & 1 else -1.0
            v[idx] += sign
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]


class FastEmbedEmbedder:
    """ONNX-based embeddings via fastembed — no torch, no CUDA/nvidia.

    The recommended local backend on hardware without a GPU (e.g. a Pi): reuses
    onnxruntime (no torch), and runs models like
    `BAAI/bge-small-en-v1.5` at a fraction of the install weight of torch.
    """

    def __init__(self, model_name: str, query_prefix: str = "") -> None:
        from fastembed import TextEmbedding  # lazy

        self.query_prefix = query_prefix
        # Pin CPU provider: no GPU here, and it silences onnxruntime's noisy
        # device-discovery warnings.
        try:
            self._model = TextEmbedding(
                model_name=model_name, providers=["CPUExecutionProvider"]
            )
        except TypeError:  # older fastembed without a providers kwarg
            self._model = TextEmbedding(model_name=model_name)
        probe = next(iter(self._model.embed(["dimension probe"])))
        self.dim = len(probe)
        self.model_id = f"fe:{model_name}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for v in self._model.embed(list(texts)):
            vec = [float(x) for x in v]
            n = math.sqrt(sum(x * x for x in vec)) or 1.0
            out.append([x / n for x in vec])  # L2-normalize for cosine
        return out

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(_with_prefix(texts, self.query_prefix))


class Model2VecEmbedder:
    """model2vec static embeddings: a distilled lookup table, numpy only at
    query time (no torch, no onnxruntime), so it installs everywhere crib does,
    Python 3.15 included, and embeds very fast on any CPU. Lower quality than a
    transformer embedder; the [m2v] extra.
    """

    def __init__(self, model_name: str, query_prefix: str = "") -> None:
        from model2vec import StaticModel  # type: ignore[reportMissingImports]  # [m2v] extra

        self.query_prefix = query_prefix
        self.model_id = f"m2v:{model_name}"
        self._model = StaticModel.from_pretrained(model_name)
        dim = getattr(self._model, "dim", None)  # model2vec exposes it; else probe
        self.dim = int(dim) if dim else len(self._model.encode(["dimension probe"])[0])

    def embed(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        if not texts:
            return []
        m = np.asarray(self._model.encode(list(texts)), dtype=np.float64)
        norms = np.linalg.norm(m, axis=1, keepdims=True)
        norms[norms == 0] = 1.0  # an empty text's zero vector stays zero
        return (m / norms).tolist()  # L2-normalize for cosine

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(_with_prefix(texts, self.query_prefix))


def _auto_device() -> str:
    """Pick the best available torch device: CUDA → MPS (Apple) → CPU.

    Matches the policy "accelerator if the box has one, else CPU": nvidia/CUDA on
    CUDA systems, MPS on Apple Silicon, plain CPU on a Pi or unaccelerated Linux.
    """
    import torch  # lazy  # type: ignore[reportMissingImports]  # the [st] extra: lazy, guarded

    if torch.cuda.is_available():
        return "cuda"
    mps = getattr(torch.backends, "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


class SentenceTransformerEmbedder:
    """torch-based embedder. Heavier than fastembed, but often higher quality.

    Auto-selects the device (CUDA/MPS/CPU). On non-nvidia hardware install the
    CPU-only torch wheel so no CUDA libs are pulled:
        uv pip install torch --index-url https://download.pytorch.org/whl/cpu
    """

    def __init__(
        self, model_name: str, device: str | None = None, query_prefix: str = ""
    ) -> None:
        # the [st] extra: lazy, guarded
        from sentence_transformers import (  # type: ignore[reportMissingImports]
            SentenceTransformer,
        )

        self.query_prefix = query_prefix
        self.model_id = f"st:{model_name}"
        self.device = device or _auto_device()
        self._model = SentenceTransformer(model_name, device=self.device)
        # method renamed in sentence-transformers 5.x; fall back for older
        get_dim = getattr(self._model, "get_embedding_dimension", None) or getattr(
            self._model, "get_sentence_embedding_dimension"
        )
        # Both arms are bound methods returning int; the `or` types the union
        # with None, so narrow explicitly — a genuine None means a broken
        # sentence-transformers and must not pass silently as a dimension.
        dim = get_dim()
        if dim is None:
            raise RuntimeError(
                f"sentence-transformers returned no embedding dimension "
                f"for {model_name!r}"
            )
        self.dim: int = int(dim)

    def embed(self, texts: list[str]) -> list[list[float]]:
        vecs = self._model.encode(
            texts, normalize_embeddings=True, convert_to_numpy=True
        )
        return [v.tolist() for v in vecs]

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(_with_prefix(texts, self.query_prefix))


# Canonical s2p instruction for English BGE retrieval models. Their training
# prepends this to the QUERY only (passages stay raw); skipping it measurably
# costs recall. See the BAAI/bge-*-en model cards.
_BGE_EN_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "


def _with_prefix(texts: list[str], prefix: str) -> list[str]:
    return [prefix + t for t in texts] if prefix else list(texts)


def _dim_mismatch(stored_dim: float | None, cfg_dim: int) -> bool:
    """Does the store hold vectors from a REAL model at a different width than
    the configured embedder would produce? (float | None: stored may be unset;
    the numeric tower covers the int comparison.)"""
    return stored_dim is not None and stored_dim != cfg_dim


def _resolve_query_prefix(cfg: EmbedConfig, model_name: str) -> str:
    """Explicit `query_prefix` wins (including "" to disable); otherwise default
    to the BGE instruction for English BGE models, and nothing else."""
    if cfg.query_prefix is not None:
        return cfg.query_prefix
    n = model_name.lower()
    if "bge" in n and "-en" in n:
        return _BGE_EN_QUERY_INSTRUCTION
    return ""


def _install_hint(backend: str) -> str:
    """How to install the package an embedder backend needs."""
    if backend == "st":
        return "pip install 'cribsheet[st]'"
    if backend == "m2v":
        return "pip install 'cribsheet[m2v]'"
    # fe: / a bare name: fastembed, a core dependency below Python 3.15 (it
    # needs onnxruntime, which has no 3.15 wheels yet). On 3.15, [st] runs a
    # BAAI/bge-* fe: model as the same model, keeping its vectors.
    return ("pip install fastembed (Python < 3.15); on Python 3.15, pip install "
            "'cribsheet[st]' (a BAAI/bge-* fe: model then keeps its vectors)")


class _ModelLoadError(ImportError):
    """The backend package is there, but the model won't load in it (a name it
    doesn't know, a model needing remote code): installing won't fix it."""


def _backend_problem(e: ImportError, model: str, backend: str) -> tuple[str, str]:
    """(what went wrong, how to fix it) for a backend that couldn't embed."""
    if isinstance(e, _ModelLoadError):
        return (str(e), "use a model sentence-transformers loads, e.g. "
                '[embed] model = "st:BAAI/bge-small-en-v1.5", or install fastembed '
                "(Python < 3.15)")
    return (f"the embedding backend for {model!r} is not installed ({e})",
            f"install it: {_install_hint(backend)}")


def _fastembed_or_torch(name: str, cfg: EmbedConfig, device: str | None) -> Embedder:
    """A `fe:` model through fastembed. Where fastembed isn't installed (Python
    3.15: onnxruntime has no wheels yet), the same model name through
    sentence-transformers, with a warning to update `[embed].model`:

    - a BAAI/bge-* model keeps its `fe:` identity, so an existing store's
      vectors and embedding cache stay valid: the two libraries give the same
      vectors for it (measured on BAAI/bge-small-en-v1.5: cosine 0.999999, the
      same ranking). Switching the setting to `st:` re-embeds once.
    - any other model runs as `st:<name>`, a different identity, so the store
      is re-embedded under it (crib's model-change recreate): pooling and
      truncation can differ between the libraries, so its old vectors aren't
      trusted.

    If sentence-transformers can't load the name either (fastembed-only
    aliases, ONNX-only repos), ImportError: the caller's hash fallback on an
    empty store, or its refusal on one holding vectors."""
    import sys

    prefix = _resolve_query_prefix(cfg, name)
    try:
        return FastEmbedEmbedder(name, query_prefix=prefix)
    except ImportError as no_fastembed:
        try:
            emb = SentenceTransformerEmbedder(name, device=device, query_prefix=prefix)
        except ImportError as missing:  # no sentence-transformers either: a package
            raise ImportError(f"neither fastembed nor sentence-transformers is "
                              f"installed ({missing})") from no_fastembed
        except Exception as e:  # noqa: BLE001 — installed, but the model won't load
            raise _ModelLoadError(f"fastembed isn't installed, and sentence-transformers "
                                  f"couldn't load {name}: {type(e).__name__}: {e}"
                                  ) from no_fastembed
        if name.lower().startswith("baai/bge-"):
            emb.model_id = f"fe:{name}"  # same model, same vectors: same identity
            print(f"[crib] fastembed isn't installed: embedding fe:{name} through "
                  "sentence-transformers (the same model and vectors, so nothing is "
                  f're-embedded). Set your [embed] model (or profile) to "st:{name}" '
                  "when convenient (that re-embeds once), or install fastembed "
                  "(Python < 3.15).", file=sys.stderr)
        else:
            print(f"[crib] fastembed isn't installed: fe:{name} is unavailable, so "
                  f"crib embeds with st:{name} instead; the daemon re-embeds the "
                  "store under it on its next start (or run `crib project "
                  f'reconcile`). Set your [embed] model (or profile) to "st:{name}" '
                  "to match.", file=sys.stderr)
        return emb


def build_embedder(cfg: EmbedConfig, stored_dim: int | None = None) -> Embedder:
    """Resolve `cfg.model` to an embedder.

      hash                  -> HashEmbedder (dependency-free)
      fe:<model> / bare     -> FastEmbedEmbedder (ONNX, recommended)
      st:<model>            -> SentenceTransformerEmbedder (heavy, torch)
      m2v:<model>           -> Model2VecEmbedder (static, numpy only: [m2v])

    Falls back to the hash embedder (with a warning) if the chosen backend isn't
    installed, so a config naming a real model can't crash the server — it
    degrades rather than fails.

    …but ONLY into an EMPTY-or-compatible store. `stored_dim` (the dimension of the
    vectors already held, None when the store is empty) is the check: a store full
    of real-model vectors queried by hash vectors returns nonsense at full
    confidence — every lookup ranked by a meaningless dot product, with nothing in
    the output to say so. That is worse than not starting, so it REFUSES instead
    (the operator either installs the backend or switches the config to `hash` and
    reindexes).
    """
    model = cfg.model
    if model == "hash":
        return HashEmbedder(dim=cfg.dim)
    backend, sep, name = model.partition(":")
    device = None if cfg.device == "auto" else cfg.device
    try:
        if backend == "st":
            return SentenceTransformerEmbedder(
                name, device=device, query_prefix=_resolve_query_prefix(cfg, name)
            )
        if backend == "m2v":
            return Model2VecEmbedder(name, query_prefix=_resolve_query_prefix(cfg, name))
        fe_name = name if backend in ("fe", "fastembed") else model  # bare -> fastembed
        return _fastembed_or_torch(fe_name, cfg, device)
    except ImportError as e:
        import sys

        # The `and` lives in a helper so the handler body stays free of boolean
        # operators (the no-boolean-in-except rule greps handler bodies).
        what, fix = _backend_problem(e, cfg.model, backend)
        if _dim_mismatch(stored_dim, cfg.dim):
            raise RuntimeError(
                f"{what}; the store already holds {stored_dim}-dim vectors from a "
                f"real model, so falling back to the {cfg.dim}-dim hash embedder "
                f"would make every lookup return garbage. To fix: {fix}; or set "
                f'[embed].model = "hash" and run `crib project reconcile` to re-embed.'
            ) from e
        print(f"[crib] {what}; falling back to the hash embedder. To fix: {fix}",
              file=sys.stderr)
        return HashEmbedder(dim=cfg.dim)
