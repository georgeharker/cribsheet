"""Hybrid retrieval: fuse a dense (vector) ranking with a sparse (BM25) one.

Dense embeddings nail paraphrase/semantics but underweight exact-term matches,
so terse keyword queries ("restart server") can rank generic-but-on-topic prose
above the section that literally documents the command. BM25 is the opposite —
it rewards exact terms. Fusing the two rankings recovers both.

**The primary fusion is DENSE-DOMINANT SCORE FUSION, not RRF.** Both query paths
blend `raw_cosine + beta * minmax(bm25)` over the union candidate pool, min-maxing
only the uncalibrated sparse side so a confident dense match is never diluted:
`app.py:_retrieve` (notes, beta=0.5) and `codequery.py:_lookup_one` (code, beta=1.0,
coverage-gated). `reciprocal_rank_fusion` below is used ONLY for CROSS-PROJECT
fusion in `CodeQuery.lookup`, where the per-project lists really are on incomparable
scales and equal-weight rank voting is what we want.

RRF scores by position, not raw score, so incomparable magnitudes never have to be
reconciled; `k` damps low ranks (at 60, rank 1 = 1/61 ~= 0.0164, rank 10 = 1/70
~= 0.0143 - a gentle, long-tailed weighting). That flatness is exactly why it lost
the intra-project job: ~13% of dynamic range across the whole top-10 cannot move a
raw cosine of ~0.7, and scaling it up amplifies rank quantisation noise rather than
recovering signal. Rank-space and score-space signals do not combine additively at
any weight - see `SummaryVectorCache.best_cosines` for the measured case that forced
the change, and the fix, which was to move the signal into the dense arm by max
rather than to reweight it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
import re
import threading
from collections import Counter
from typing import TYPE_CHECKING, Any, Callable

import numpy as np

from .chunk import kinds_in

if TYPE_CHECKING:
    from .store import Store

_TOKEN = re.compile(r"[A-Za-z0-9_]+")


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN.findall(text)]


# Function words carried by natural-language queries that shouldn't count toward the
# keyword-coverage gate (they match everything). Deliberately small — content words win.
STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "that",
        "to",
        "of",
        "for",
        "and",
        "or",
        "in",
        "on",
        "by",
        "its",
        "it",
        "is",
        "then",
        "so",
        "with",
        "into",
        "which",
        "given",
        "this",
        "them",
        "only",
        "before",
        "after",
        "up",
        "re",
        "back",
        "single",
        "one",
    }
)


def _as_tf(doc) -> dict[str, float]:
    """A doc's term-frequency map. Accepts a token list (each token counts 1) or a
    pre-weighted mapping token→weight, so callers can down/up-weight sources —
    e.g. elaboration terms below body terms."""
    if isinstance(doc, dict):
        return {k: float(v) for k, v in doc.items()}
    return {k: float(v) for k, v in Counter(doc).items()}


@dataclass(frozen=True)
class PostingStats:
    """What BM25 needs from a corpus held in the store, for one query: the corpus
    size and total length, each query term's document frequency, and, for every
    document containing a query term, its length and its query terms' frequencies.
    Only what the query touches is ever loaded."""

    n: int
    total_length: float
    df: dict[str, int]
    docs: dict[str, tuple[float, dict[str, float]]]


def bm25_idf(n: int, df: int) -> float:
    """BM25+ idf: always positive, so common terms still rank, never subtract."""
    return math.log(1 + (n - df + 0.5) / (df + 0.5))


def bm25_term(idf: float, f: float, length: float, avgdl: float,
              k1: float = 1.5, b: float = 0.75) -> float:
    """One query term's contribution to one document's BM25 score."""
    return idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * length / avgdl))


class BM25:
    """Okapi BM25 over a fixed corpus. Each doc is a token list OR a weighted
    term-frequency mapping (token→float); weighted docs let a caller score some
    token sources below others (e.g. LLM-elaboration terms at <1.0).

    `k1` controls term-frequency saturation, `b` the document-length penalty —
    the standard defaults are fine for prose and code.
    """

    def __init__(self, corpus, k1: float = 1.5, b: float = 0.75):
        self.corpus = corpus
        self.k1, self.b = k1, b
        self.n = len(corpus)
        self.tf: list[dict[str, float]] = [_as_tf(d) for d in corpus]
        # doc length = total (weighted) term mass; equals token count for lists.
        self.lengths = [sum(t.values()) for t in self.tf]
        self.avgdl = (sum(self.lengths) / self.n) if self.n else 0.0
        df: Counter[str] = Counter()
        for t in self.tf:
            df.update(t.keys())
        self.idf = {t: bm25_idf(self.n, c) for t, c in df.items()}

    def coverage(self, qtokens: set[str]) -> list[float]:
        """Fraction of the query's informative tokens present in each doc's field
        (∈ [0,1]) — the covpc gate (same shape as the code path's
        `_ResidentCode.coverage`): demotes a diffuse BM25 match that shares only a
        stray rare token with the query."""
        n = max(len(qtokens), 1)
        return [sum(1 for t in qtokens if t in tf) / n for tf in self.tf]

    def scores(self, query: list[str]) -> list[float]:
        out = [0.0] * self.n
        for t in query:
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i, tf in enumerate(self.tf):
                f = tf.get(t)
                if not f:
                    continue
                out[i] += bm25_term(idf, f, self.lengths[i], self.avgdl, self.k1, self.b)
        return out


def bm25_from_postings(stats: PostingStats, query: list[str], k1: float = 1.5,
                       b: float = 0.75) -> dict[str, float]:
    """BM25 over a corpus held in the store (`Store.postings`): the same formula
    and the same term order as `BM25.scores`, for the documents that contain a
    query term. {item_id: score}, positive scores only."""
    avgdl = (stats.total_length / stats.n) if stats.n else 0.0
    out: dict[str, float] = {}
    for t in query:
        df = stats.df.get(t)
        if not df:
            continue
        idf = bm25_idf(stats.n, df)
        for item_id, (length, tf) in stats.docs.items():
            f = tf.get(t)
            if f:
                out[item_id] = out.get(item_id, 0.0) + bm25_term(idf, f, length, avgdl, k1, b)
    return out


def coverage_from_postings(stats: PostingStats, qtokens: set[str]) -> dict[str, float]:
    """`BM25.coverage` for the documents in `stats`: the fraction of the query's
    informative tokens each one's field contains."""
    n = max(len(qtokens), 1)
    return {i: sum(1 for t in qtokens if t in tf) / n for i, (_l, tf) in stats.docs.items()}


def code_candidate(entry: dict) -> bool:
    """Whether a code symbol is a code-lookup candidate at all: it has a
    description or name terms to be found by."""
    return bool(entry.get("description") or entry.get("name_terms"))


def code_field_terms(entry: dict) -> list[str]:
    """A code symbol's EXPANDED lexical field: its local name plus its generated
    keywords, tokenized and sub-tokenized. The keywords are the query-independent
    vocabulary expansion, so a behavioural query gets sparse hits the terse
    identifier alone can't offer. The local name, not the qualified name_terms:
    module and path sub-tokens inflate the coverage gate. Not de-duplicated: a
    repeated behavioural term's frequency measurably helps. The one definition,
    used by the resident index and by the store's postings."""
    text = entry.get("name", "") + " " + " ".join(entry.get("keywords") or [])
    return [t.lower() for t in (tokenize(text) + _subtokens(text))]


def _lexical_text(document: str, meta: dict | None) -> str:
    """BM25 corpus text: the section's heading breadcrumb (from metadata)
    prepended to the body, mirroring the dense side's `Chunk.index_text` so a
    keyword query matching only a section's *subject* still scores. Applies on
    the next cache rebuild — no re-embed needed (docs/retrieval-and-adoption.md §3)."""
    head = (meta or {}).get("heading_path", "")
    return f"{head.replace('/', ' ')}\n{document}" if head else document


# Split a token on camelCase / PascalCase / acronym boundaries (the tokenizer
# keeps these whole because there's no separator). `_TOKEN` already keeps
# underscores, so snake_case is handled by splitting on "_" first.
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z0-9]+|[A-Z]+|[0-9]+")


def _subtokens(text: str) -> list[str]:
    """Component words of compound identifiers the tokenizer keeps whole —
    snake_case (`_` is a word char) and camel/PascalCase (no separator at all).
    So a spaced query ("restart server", "index file", "lexical cache") matches a
    single-token identifier (`:MCPRestartServer`, `index_file`, `LexicalCache`).
    Only genuine compounds contribute — plain words are already indexed from the
    body. Tier-1 keyword sidecar (docs/retrieval-and-adoption.md §3): on-the-fly,
    no storage, always current."""
    extra: list[str] = []
    for tok in _TOKEN.findall(text):
        parts = [p for seg in tok.split("_") for p in _CAMEL.findall(seg)]
        if len(parts) > 1:
            extra.extend(p.lower() for p in parts)
    return extra


def _lexical_tf(
    document: str,
    meta: dict | None,
    extra_terms: list[str] | None = None,
    extra_weight: float = 1.0,
) -> dict[str, float]:
    """Weighted term-frequency for one chunk: body+heading+subtokens at weight
    1.0, plus `extra_terms` (LLM elaborations) at `extra_weight` — so elaboration
    tokens can be scored below body tokens (§3.1). The ONE corpus builder: BM25
    accepts a weighted mapping, so the unweighted token-list variant this replaced
    was a second spelling of the same thing that no caller used."""
    text = _lexical_text(document, meta)
    tf: dict[str, float] = {}
    for tok in tokenize(text) + _subtokens(text):
        tf[tok] = tf.get(tok, 0.0) + 1.0
    if extra_terms and extra_weight:
        blob = " ".join(extra_terms)
        for tok in tokenize(blob) + _subtokens(blob):
            tf[tok] = tf.get(tok, 0.0) + extra_weight
    return tf


def reciprocal_rank_fusion(
    rankings: list[list[str]], k: int = 60, weights: list[float] | None = None
) -> list[str]:
    """Fuse ranked id-lists (each best-first) into one ranking by RRF score.

    `weights` (one per ranking, default all 1.0) scales each list's vote — so a
    noisy-but-useful signal (e.g. summary alias vectors) can contribute below the
    primary dense/sparse lists instead of swamping them by equal vote."""
    ws = weights or [1.0] * len(rankings)
    fused: dict[str, float] = {}
    for ranking, w in zip(rankings, ws):
        for rank, doc_id in enumerate(ranking):
            fused[doc_id] = fused.get(doc_id, 0.0) + w / (k + rank + 1)
    return sorted(fused, key=lambda d: fused[d], reverse=True)


class CrossEncoderReranker:
    """A cross-encoder that re-scores (query, passage) pairs jointly (DESIGN
    §10.3). Unlike the bi-encoder (which embeds query and passage independently),
    it attends across both, so it bridges vocabulary gaps that cosine and BM25
    both miss — the precision stage over a recall-oriented candidate set.

    Wraps fastembed's ONNX `TextCrossEncoder` (CPU-pinned), lazy so the model
    loads once and stays warm in the daemon.
    """

    def __init__(self, model_name: str) -> None:
        from fastembed.rerank.cross_encoder import TextCrossEncoder  # lazy

        try:
            self._model = TextCrossEncoder(
                model_name, providers=["CPUExecutionProvider"]
            )
        except TypeError:  # older fastembed without a providers kwarg
            self._model = TextCrossEncoder(model_name)

    def scores(self, query: str, documents: list[str]) -> list[float]:
        """Relevance score per document (higher = more relevant). Not comparable
        to cosine — use it to *order*, not to threshold."""
        return [float(s) for s in self._model.rerank(query, documents)]


class QwenReranker:
    """Qwen3-Reranker (a causal-LM reranker) via transformers/torch.

    Not a sequence-classification cross-encoder: it judges each (query, document)
    as a yes/no question and we read the probability of "yes". Heavier than the
    ONNX MiniLM path (a ~0.6B LM forward per pair on CPU), but a stronger judge.
    """

    _PREFIX = (
        "<|im_start|>system\nJudge whether the Document meets the "
        "requirements based on the Query and the Instruct provided. Note "
        'that the answer can only be "yes" or "no".<|im_end|>\n'
        "<|im_start|>user\n"
    )
    _SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
    _INSTRUCT = "Given a search query, retrieve relevant passages that answer it"

    def __init__(self, model_name: str) -> None:
        import torch  # type: ignore[reportMissingImports]  # the [st] extra: lazy, guarded
        from transformers import AutoModelForCausalLM, AutoTokenizer  # type: ignore[reportMissingImports]  # the [st] extra: lazy, guarded

        self._torch = torch
        tok = AutoTokenizer.from_pretrained(model_name, padding_side="left")
        if tok is None:
            raise RuntimeError(f"transformers returned no tokenizer for {model_name!r}")
        self._tok = tok
        self._model = AutoModelForCausalLM.from_pretrained(model_name).eval()
        self._yes = self._tok.convert_tokens_to_ids("yes")
        self._no = self._tok.convert_tokens_to_ids("no")

    def scores(self, query: str, documents: list[str]) -> list[float]:
        torch = self._torch
        out: list[float] = []
        with torch.no_grad():
            for doc in documents:
                body = (
                    f"<Instruct>: {self._INSTRUCT}\n<Query>: {query}\n<Document>: {doc}"
                )
                text = self._PREFIX + body + self._SUFFIX
                inputs = self._tok(
                    text, return_tensors="pt", truncation=True, max_length=2048
                )
                last = self._model(**inputs).logits[0, -1]
                pair = torch.stack([last[self._no], last[self._yes]])
                out.append(float(torch.softmax(pair, dim=0)[1]))  # P(yes)
        return out


class STCrossEncoderReranker:
    """The same cross-encoder through sentence-transformers (torch): the
    fallback where fastembed isn't installed (Python 3.15: onnxruntime has no
    wheels yet). Same model, same weights, so the same scores (measured on
    ms-marco-MiniLM-L-6-v2: identical to 4 decimal places, same order)."""

    def __init__(self, model_name: str) -> None:
        # the [st] extra: lazy, guarded
        from sentence_transformers import (  # type: ignore[reportMissingImports]
            CrossEncoder,
        )

        # CPU, as the fastembed path pins it: a reranker scores ~20 short pairs
        # per lookup, where a GPU/MPS context costs more than it saves
        self._model = CrossEncoder(_torch_cross_encoder_name(model_name), device="cpu")

    def scores(self, query: str, documents: list[str]) -> list[float]:
        return [float(s) for s in self._model.predict([(query, d) for d in documents])]


def _torch_cross_encoder_name(model_name: str) -> str:
    """The torch copy of an ONNX cross-encoder: `Xenova/<m>` (an ONNX export)
    is `cross-encoder/<m>`; any other name is used as given."""
    org, sep, name = model_name.partition("/")
    return f"cross-encoder/{name}" if sep and org.lower() == "xenova" else model_name


def build_reranker(model_name: str):
    """Pick a reranker backend by model name: Qwen → transformers LM judge;
    everything else → fastembed's ONNX cross-encoder, or the same model through
    sentence-transformers where fastembed isn't installed. Neither installed
    raises ImportError (the caller degrades to fused order)."""
    if "qwen" in model_name.lower():
        return QwenReranker(model_name)
    try:
        return CrossEncoderReranker(model_name)
    except ImportError:
        return STCrossEncoderReranker(model_name)


class LexicalCache:
    """Per-project BM25 index, built lazily from the store and kept warm for the
    daemon's life (DESIGN §10.3). Rebuilding tokenizes the whole project corpus,
    so doing it every query wastes the daemon's warmth — instead we cache and
    invalidate on write.

    Invalidation is a dirty-flag drop, not an incremental edit: the write path
    (`IndexEngine.index_file`) calls `invalidate(project)` whenever it mutates a
    project, and the next query rebuilds. BM25 is a ranking aid over the vector
    store (the source of truth), so a momentarily stale index only delays a
    just-written chunk's lexical findability by one query — a far weaker
    correctness bar than the vector index, which makes the simple flag safe.

    One-shot callers (the `--no-daemon` CLI, tests) build a fresh Crib per run,
    so the cache is simply cold each time — no benefit, no harm.

    Keyed by ``(project, labels, weight)``: a corpus that folds in a given set of
    keyword_index labels (§3.1) at a given weight is cached separately, so the
    warm config-default corpus and an eval's per-run overrides coexist without
    clobbering each other. ``keyword_map(project, labels)`` supplies every
    section's keyword terms at once, ``{section_hash: terms}`` (section-
    identified, so they survive re-windowing; None/no-labels → plain
    body+heading BM25), from the store (crib.enrichments). Alias
    (summary_index) records are skipped — those feed the dense side, not BM25.

    Thread-safe: writers invalidate from worker threads while FastMCP's sync
    tools read from its threadpool. The entry table is guarded by a lock, but the
    (slow) build runs OUTSIDE it — a per-project generation counter, bumped by
    `invalidate`, discards a build whose corpus a write raced past. Entries are
    never mutated once published, so a caller holding one keeps a consistent view.
    """

    def __init__(
        self,
        store: "Store",
        keyword_map: Callable[[str, tuple[str, ...]], dict[str, list[str]]] | None = None,
    ) -> None:
        self._store = store
        self._elab = keyword_map
        # (project, store, labels, weight) -> (ids, {id:(doc,meta)}, BM25) — the
        # pillar store is part of the key so each pillar ranks over its OWN
        # corpus: facet text must not shape notes IDF/length norms, or vice versa.
        self._entries: dict[
            tuple[str, str, tuple[str, ...], float], tuple[list[str], dict, BM25]
        ] = {}
        self._lock = threading.Lock()
        self._gen: dict[str, int] = {}

    def invalidate(self, project: str) -> None:
        with self._lock:
            self._gen[project] = self._gen.get(project, 0) + 1
            for key in [k for k in self._entries if k[0] == project]:
                del self._entries[key]

    def invalidate_all(self) -> None:
        """Drop every project's entry — for a store-wide wipe (`recreate()`), which
        no per-project call covers."""
        with self._lock:
            for project in {k[0] for k in self._entries} | set(self._gen):
                self._gen[project] = self._gen.get(project, 0) + 1
            self._entries.clear()

    def get(
        self,
        project: str,
        labels: tuple[str, ...] = (),
        weight: float = 1.0,
        *,
        store: str = "notes",
    ) -> tuple[list[str], dict, BM25]:
        labels = tuple(labels)
        key = (project, store, labels, weight)
        with self._lock:
            entry = self._entries.get(key)
            gen = self._gen.get(project, 0)
        if entry is not None:
            return entry
        docs = self._store.get_docs({"project": project, "kind": kinds_in(store)})
        ids = list(docs)
        kmap = self._elab(project, labels) if labels and self._elab is not None else None
        corpus: list[dict[str, float]] = []
        for i in ids:
            doc, meta = docs[i]
            extra: list[str] | None = None
            if kmap is not None:
                # section-identified; fall back to content_hash pre-reindex
                sh = (meta or {}).get("section_hash") or (meta or {}).get(
                    "content_hash", ""
                )
                if sh:
                    extra = list(kmap.get(sh, []))
            corpus.append(_lexical_tf(doc, meta, extra, weight))
        entry = (ids, docs, BM25(corpus))
        with self._lock:
            if self._gen.get(project, 0) == gen:  # no write raced this build
                self._entries[key] = entry
        return entry


class SummaryVectorCache:
    """Warm per-(project, labels) cache of summary_index **alias vectors** — the
    dense counterpart to `LexicalCache` (§3). For active summary labels it embeds
    each section's LLM rephrasings once and holds the vectors, so a paraphrased
    query can match a section via cosine on its summary even when query and body
    share no tokens. Keyed by (project, labels) so an eval can A/B label sets
    without a rebuild; invalidated with the project on any write.

    The vectors live in the store (crib.enrichments: one `summary` item per
    alias line, embedded once and kept across restarts); this holds only the
    in-memory index over them, the float32 matrix `best_cosines` multiplies,
    rebuilt from the store when a write invalidates it. `alias_vectors(project,
    labels)` supplies them, `{(section_hash, label): [vector, ...]}` in line
    order.

    Thread-safe on the same generation-counter scheme as `LexicalCache` — the
    build here also embeds, so it especially must not run under the lock.
    """

    def __init__(
        self,
        store: "Store",
        alias_vectors: Callable[
            [str, tuple[str, ...]], dict[tuple[str, str], list[list[float]]]
        ] | None = None,
    ) -> None:
        self._store = store
        self._sum = alias_vectors
        # (project, store, labels)
        #   -> (section_hash -> [chunk_id], [(section_hash, winning_label, vec)])
        self._entries: dict[
            tuple[str, str, tuple[str, ...]],
            tuple[dict[str, list[str]], list[tuple[str, str, list[float]]]],
        ] = {}
        # The same vectors as ONE float32 matrix per entry, for `best_cosines`:
        #   key -> (M, [section_hash per row], [label per row])
        # Derived from `_entries[key]`, so it is dropped wherever that is.
        self._mats: dict[
            tuple[str, str, tuple[str, ...]],
            tuple[Any, list[str], list[str]],
        ] = {}
        self._lock = threading.Lock()
        self._gen: dict[str, int] = {}

    def invalidate(self, project: str) -> None:
        with self._lock:
            self._gen[project] = self._gen.get(project, 0) + 1
            for key in [k for k in self._entries if k[0] == project]:
                del self._entries[key]
                self._mats.pop(key, None)

    def invalidate_all(self) -> None:
        """Drop every project's alias vectors — the store-wide counterpart of
        `invalidate` (see `LexicalCache.invalidate_all`)."""
        with self._lock:
            for project in {k[0] for k in self._entries} | set(self._gen):
                self._gen[project] = self._gen.get(project, 0) + 1
            self._entries.clear()
            self._mats.clear()

    def get(
        self, project: str, labels: tuple[str, ...], *, store: str = "notes"
    ) -> tuple[dict[str, list[str]], list[tuple[str, str, list[float]]]]:
        key = (project, store, tuple(labels))
        with self._lock:
            entry = self._entries.get(key)
            gen = self._gen.get(project, 0)
        if entry is not None:
            return entry
        reps: dict[str, list[str]] = {}
        # Metadata only: the section hashes are all this needs, not the text.
        metas = self._store.get_meta({"project": project, "kind": kinds_in(store)})
        for cid, meta in metas.items():
            sh = (meta or {}).get("section_hash") or (meta or {}).get("content_hash")
            if sh:
                reps.setdefault(sh, []).append(cid)
        vecs: list[tuple[str, str, list[float]]] = []
        if labels and self._sum is not None:
            amap = self._sum(project, tuple(labels))
            for sh in reps:
                # Per label, so the winning ALIAS's label can ride on the score
                # (per-hit signal annotation).
                for label in labels:
                    for v in amap.get((sh, label), ()):
                        vecs.append((sh, label, v))
        entry = (reps, vecs)
        with self._lock:
            if self._gen.get(project, 0) == gen:  # no write raced this build
                self._entries[key] = entry
        return entry

    def _matrix(
        self,
        key: tuple[str, str, tuple[str, ...]],
        vecs: list[tuple[str, str, list[float]]],
    ) -> tuple[Any, list[str], list[str]]:
        """`(M, sections, labels)` for one cache entry: a float32 (len(vecs), dim)
        matrix, plus the section hash and label each ROW belongs to.

        Built once per entry and held beside it, because the alias vectors do not
        change while the entry lives. The vectors are ALREADY L2-NORMALISED by the
        embedder, so `M @ q` IS the cosine — no renormalisation here.

        Cached only while `_entries` still holds the key: a write that invalidated the
        project mid-build must not leave a matrix of its dropped vectors behind.
        """
        with self._lock:
            hit = self._mats.get(key)
        if hit is not None:
            return hit
        built = (
            np.asarray([v for _, _, v in vecs], dtype=np.float32),
            [sh for sh, _, _ in vecs],
            [label for _, label, _ in vecs],
        )
        with self._lock:
            if key in self._entries:
                self._mats[key] = built
        return built

    def best_cosines(
        self,
        project: str,
        labels: tuple[str, ...],
        query_vec: list[float],
        *,
        store: str = "notes",
    ) -> dict[str, tuple[float, str]]:
        """MAX query↔alias cosine per section, keyed by a representative chunk id,
        carrying the LABEL whose alias won — (cosine, label). The label is the
        per-hit signal annotation ("which index drove this hit"): without it the
        MAX merge discards the only thing a per-query diagnosis needs.

        The multi-vector semantics the index was built for: an alias embedding is
        ANOTHER dense vector pointing at the same section, so a query matching an
        alias IS a dense match for that section — the caller folds these into the
        dense arm by max, not into a separate ranked list (the old RRF-era port
        reduced aliases to a rank bonus on top of the BODY cosine, which under
        dense-dominant score fusion could never express a strong alias match —
        measured to only hurt, at any weight)."""
        reps, vecs = self.get(project, labels, store=store)
        best: dict[str, tuple[float, str]] = {}
        if vecs:
            # ONE matmul for every alias vector, then the per-section MAX over the
            # result. The reduction stays a Python loop on purpose: it carries the
            # WINNING LABEL, which a `np.maximum.reduceat` over sorted sections
            # cannot, and it keeps the original semantics exactly — strict `>`, so
            # among equal cosines the first row for a section wins, and sections
            # come out in first-appearance order.
            M, sections, row_labels = self._matrix(
                (project, store, tuple(labels)), vecs
            )
            cos = M @ np.asarray(query_vec, dtype=np.float32)
            for j, sh in enumerate(sections):
                c = float(cos[j])
                if c > best.get(sh, (-2.0, ""))[0]:
                    best[sh] = (c, row_labels[j])
        out: dict[str, tuple[float, str]] = {}
        for sh, (c, label) in best.items():
            ids = reps.get(sh) or []
            if ids:
                out[ids[0]] = (
                    c,
                    label,
                )  # section representative; dedupe collapses windows
        return out
