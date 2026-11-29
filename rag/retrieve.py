"""retrieve() — the tool the Agent team calls. Contract: docs/retrieval_api.md (v0), enforced in rag/contract.py.

Public API (what other teams use):
    from rag.retrieve import retrieve
    chunks = retrieve("What was Microsoft's total revenue?", filters={"ticker": "MSFT"}, top_k=10)

Internal / eval API:
    Retriever(index_dir).search(query, filters, top_k, method) -> envelope with request-level info
    (request_id, index_version, latency, warnings). Used by rag.evaluate and rag.cli.

Methods
  bm25    lexical (Okapi BM25)
  dense   cosine similarity on embeddings (brute force; fine for <1M chunks)
  hybrid  Reciprocal Rank Fusion of the two (Decision D1) — the default behind retrieve()
Metadata filters are applied BEFORE ranking (FinRank: filtering removes most hard negatives).
Every call is appended to logs/retrieval.jsonl (Decision D7).
"""
from __future__ import annotations

import json
import os
import pickle
import time
import uuid
from pathlib import Path

import numpy as np

from .evidence import assess, methods_overlap
from .contract import (
    DEFAULT_TOP_K,
    RetrievalUnavailableError,
    RetrievedChunk,
    chunk_matches,
    normalize_cik,
    normalize_filters,
    validate_query,
    validate_top_k,
    validate_trace_id,
)
from .embed import load_embedder
from .observability import traced_retriever
from .index import index_text  # noqa: F401  (re-exported for convenience)
from .text_utils import tokenize

METHODS = ("bm25", "dense", "hybrid")


def rrf(rank_lists: list[list[int]], k: int = 60) -> dict[int, float]:
    scores: dict[int, float] = {}
    for ranks in rank_lists:
        for r, doc in enumerate(ranks, start=1):
            scores[doc] = scores.get(doc, 0.0) + 1.0 / (k + r)
    return scores


def _filter_fields(c: dict) -> dict:
    """Filterable values of a stored chunk under the canonical v0 filter names."""
    return {
        "ticker": c.get("ticker"),
        "cik": c.get("cik"),
        "form": c.get("form"),
        "accession_number": c.get("accession_number", c.get("accession")),
        "filing_date": c.get("filing_date"),
        "reporting_period_end": c.get("reporting_period_end", c.get("period_of_report")),
        "fiscal_year": c.get("fiscal_year"),
        "fiscal_period": c.get("fiscal_period"),
        "section": c.get("section"),
        "is_table": c.get("is_table"),
    }


V1_PASSTHROUGH = ("section_id", "table_id", "table_name", "parent_id", "parent_text")


def section_path(c: dict) -> str | None:
    """'Part I Item 1 > ITEM 1. FINANCIAL STATEMENTS > Revenue by geography' (skips empty / repeated parts)."""
    parts = []
    for p in (c.get("section"), c.get("section_title"), c.get("table_name")):
        p = (p or "").strip()
        if p and p != "Unlabeled" and p.lower() not in {x.lower() for x in parts}:
            parts.append(p)
    return " > ".join(parts) or None


def to_contract(c: dict, rank: int, score: float, index_version: str, extra_meta: dict | None = None) -> RetrievedChunk:
    """Map a stored chunk record (rag.chunk format) to the RetrievedChunk schema (v1: v0 + optional metadata)."""
    meta = {
        "section_title": c.get("section_title") or None,
        "fiscal_year": c.get("fiscal_year"),
        "fiscal_period": c.get("fiscal_period"),
        "is_table": bool(c.get("is_table", False)),
        "n_tokens": c.get("n_tokens"),
    }
    # v1 optional keys: only when the index carries them, so v0 indexes return exactly what they did before
    meta.update({k: c[k] for k in V1_PASSTHROUGH if c.get(k)})
    if c.get("section_id") or c.get("table_name"):
        sp = section_path(c)
        if sp:
            meta["section_path"] = sp
    meta.update(extra_meta or {})
    section = c.get("section")
    return {
        "rank": rank,
        "chunk_id": str(c["chunk_id"]),
        "text": c["text"],
        "score": float(score),
        "section": section if section and section != "Unlabeled" else None,
        "ticker": c.get("ticker") or None,
        "cik": normalize_cik(c["cik"]),
        "company_name": c.get("company_name", c.get("company", "")),
        "form": c["form"],
        "accession_number": c.get("accession_number", c.get("accession")),
        "filing_date": c["filing_date"],
        "reporting_period_end": c.get("reporting_period_end", c.get("period_of_report")) or None,
        "source_url": c.get("source_url") or None,
        "chunking_version": c.get("chunking_version") or "unversioned",
        "extraction_version": c.get("extraction_version") or "unversioned",
        "index_version": index_version,
        "metadata": meta,
    }


class Retriever:
    def __init__(self, index_dir: str | Path, log_dir: str | Path | None = "logs", rrf_k: int = 60,
                 candidate_k: int = 100, method: str = "hybrid", reranker=None, rerank_pool: int = 30):
        self.index_dir = Path(index_dir)
        self.reranker, self.rerank_pool = reranker, rerank_pool  # optional cross-encoder (rag.rerank)
        if not (self.index_dir / "meta.json").exists():
            raise RetrievalUnavailableError(f"no index found at {self.index_dir} (run `python -m rag.cli index --backend custom`)")
        if method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}")
        self.meta = json.loads((self.index_dir / "meta.json").read_text())
        self.chunks = [json.loads(l) for l in open(self.index_dir / "chunks.jsonl") if l.strip()]
        with open(self.index_dir / "bm25.pkl", "rb") as f:
            self.bm25 = pickle.load(f)
        self.emb_matrix = np.load(self.index_dir / "embeddings.npy")
        self.embedder = load_embedder(self.meta["embedder"], self.index_dir / "embedder.pkl")
        self.rrf_k, self.candidate_k, self.method = rrf_k, candidate_k, method
        self.log_path = Path(log_dir) / "retrieval.jsonl" if log_dir else None
        self._fields = [_filter_fields(c) for c in self.chunks]

    # ---------- filtering ----------
    def _mask(self, nf: dict) -> np.ndarray:
        if not nf:
            return np.ones(len(self.chunks), dtype=bool)
        return np.array([chunk_matches(f, nf) for f in self._fields], dtype=bool)

    # ---------- rankers ----------
    def _rank_bm25(self, query: str, idx: np.ndarray) -> tuple[list[int], dict[int, float]]:
        s = self.bm25.scores(tokenize(query))[idx]
        order = np.argsort(-s, kind="stable")[: self.candidate_k]
        return [int(idx[o]) for o in order if s[o] > 0], {int(idx[o]): float(s[o]) for o in order}

    def _rank_dense(self, query: str, idx: np.ndarray):
        q = self.embedder.encode([query], is_query=True)[0]
        s = self.emb_matrix[idx] @ q
        order = np.argsort(-s, kind="stable")[: self.candidate_k]
        return [int(idx[o]) for o in order], {int(idx[o]): float(s[o]) for o in order}, self.embedder.tokens_used

    # ---------- public API ----------
    def retrieve(self, query: str, filters: dict | None = None, top_k: int = DEFAULT_TOP_K) -> list[RetrievedChunk]:
        """Contract v0: ranked list of RetrievedChunk (possibly empty). Uses this Retriever's default method."""
        return self.search(query, filters, top_k, self.method)["results"]

    def search(self, query: str, filters: dict | None = None, top_k: int = DEFAULT_TOP_K, method: str | None = None,
               rerank: bool | None = None, trace_id: str | None = None) -> dict:
        """Envelope for eval/debugging: {request_id, index_version, latency_ms, warnings, results: [RetrievedChunk]}.

        rerank=None uses the reranker if this Retriever has one; False forces first-stage order (for A/B runs).
        """
        t0 = time.perf_counter()
        validate_query(query)
        validate_top_k(top_k)
        validate_trace_id(trace_id)
        nf = normalize_filters(filters)
        method = method or self.method
        if method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}")

        request_id = uuid.uuid4().hex
        warnings, tokens = [], 0
        idx = np.flatnonzero(self._mask(nf))
        scored: list[tuple[int, float]] = []
        dbg: dict[int, dict] = {}
        overlap = None

        if len(idx) == 0:
            warnings.append("No chunks match the filters.")
        elif method == "bm25":
            order, sc = self._rank_bm25(query, idx)
            scored = [(d, sc[d]) for d in order]
        elif method == "dense":
            order, sc, tokens = self._rank_dense(query, idx)
            scored = [(d, sc[d]) for d in order]
        else:
            b_order, _ = self._rank_bm25(query, idx)
            d_order, _, tokens = self._rank_dense(query, idx)
            scored = list(rrf([b_order, d_order], self.rrf_k).items())
            overlap = methods_overlap(b_order, d_order)
            b_pos = {d: r for r, d in enumerate(b_order, 1)}
            d_pos = {d: r for r, d in enumerate(d_order, 1)}
            dbg = {d: {"bm25_rank": b_pos.get(d), "dense_rank": d_pos.get(d)} for d, _ in scored}

        # Deterministic order: score desc (as returned, 6 dp), then chunk_id asc.
        scored = [(d, round(float(s), 6)) for d, s in scored]
        scored.sort(key=lambda x: (-x[1], str(self.chunks[x[0]]["chunk_id"])))

        use_rr = bool(self.reranker is not None and (rerank is None or rerank) and scored)
        if use_rr:
            from .index import index_text

            pool = scored[: max(self.rerank_pool, top_k)]
            first = {d: r for r, (d, _) in enumerate(pool, 1)}
            ce = self.reranker.score(query, [index_text(self.chunks[d]) for d, _ in pool])
            scored = [(d, round(float(s), 6)) for (d, _), s in zip(pool, ce)]
            scored.sort(key=lambda x: (-x[1], str(self.chunks[x[0]]["chunk_id"])))
            for d, _ in scored:
                dbg.setdefault(d, {})["first_stage_rank"] = first[d]
            method_label = f"{method}+rerank"
        else:
            method_label = method

        iv = self.meta["index_version"]
        results = [
            to_contract(self.chunks[d], rank, s, iv,
                        {"retrieval_method": method_label, "retrieval_backend": "custom", "request_id": request_id,
                         **({"trace_id": trace_id} if trace_id else {}), **dbg.get(d, {})})
            for rank, (d, s) in enumerate(scored[:top_k], start=1)
        ]
        resp = {
            "request_id": request_id,
            "trace_id": trace_id,
            "query": query,
            "filters": filters or {},
            "method": method_label,
            "backend": "custom",
            "reranker": self.reranker.spec if use_rr else None,
            "top_k": top_k,
            "index_version": iv,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
            "tokens": {"query_embedding": tokens},
            "warnings": warnings,
            **assess(nf, results, len(idx), overlap),
            "results": results,
        }
        self._log(resp, n_candidates=len(idx))
        return resp

    def _log(self, resp: dict, n_candidates: int) -> None:
        if not self.log_path:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            **{k: resp[k] for k in ("request_id", "trace_id", "query", "filters", "method", "backend", "top_k", "latency_ms", "index_version")},
            "query_embedding_tokens": resp["tokens"]["query_embedding"],
            "n_candidates": n_candidates,
            "chunk_ids": [r["chunk_id"] for r in resp["results"]],
            "scores": [r["score"] for r in resp["results"]],
        }
        with open(self.log_path, "a") as f:
            f.write(json.dumps(row) + "\n")


# ---------- module-level tool (what the Agent imports) ----------
_DEFAULT: object | None = None


def make_retriever(
    backend: str,
    index_dir: str | Path,
    log_dir: str | Path | None = "logs",
    rrf_k: int = 60,
    candidate_k: int = 100,
    method: str = "hybrid",
    collection_name: str = "sec_filing_chunks",
):
    """Construct a backend without changing the Retrieval API v0 surface."""
    backend = backend.strip().lower()
    if backend == "custom":
        return Retriever(index_dir, log_dir, rrf_k, candidate_k, method)
    if backend == "chroma":
        from .chroma_backend import ChromaRetriever

        return ChromaRetriever(index_dir, log_dir, rrf_k, candidate_k, method, collection_name)
    raise ValueError("RAG_BACKEND must be 'custom' or 'chroma'")


def _default_retriever():
    global _DEFAULT
    if _DEFAULT is None:
        from .config import load_config

        cfg = load_config()
        rc, paths = cfg["retrieval"], cfg["paths"]
        # Explicit legacy RAG_INDEX_DIR still selects the custom baseline unless
        # RAG_BACKEND says otherwise. This keeps existing Agent/test deployments
        # working while the selected default moves to Chroma.
        backend_env = os.environ.get("RAG_BACKEND")
        if backend_env:
            backend = backend_env.lower()
        elif os.environ.get("RAG_CHROMA_DIR"):
            backend = "chroma"
        elif os.environ.get("RAG_INDEX_DIR"):
            backend = "custom"
        else:
            backend = rc.get("backend", "custom").lower()
        if backend == "chroma":
            index_dir = os.environ.get("RAG_CHROMA_DIR") or paths["chroma"]
        else:
            index_dir = os.environ.get("RAG_INDEX_DIR") or paths["index"]
        log_dir: str | Path | None = os.environ.get("RAG_LOG_DIR")
        log_dir = log_dir or paths["logs"]
        _DEFAULT = make_retriever(
            backend,
            index_dir,
            log_dir=log_dir,
            rrf_k=rc["rrf_k"],
            candidate_k=rc["candidate_k"],
            collection_name=rc.get("chroma_collection", "sec_filing_chunks"),
        )
        rr_spec = os.environ.get("RAG_RERANKER", rc.get("reranker"))
        if rr_spec and str(rr_spec).lower() != "none" and hasattr(_DEFAULT, "reranker"):
            from .rerank import load_reranker

            _DEFAULT.reranker = load_reranker(rr_spec)
    return _DEFAULT


@traced_retriever
def retrieve(query: str, filters: dict | None = None, top_k: int = DEFAULT_TOP_K,
             trace_id: str | None = None) -> list[RetrievedChunk]:
    """Retrieval API Contract v1 (v0 + optional `trace_id`, echoed as metadata.trace_id).

    Returns up to `top_k` chunks ranked by relevance (score desc, then chunk_id asc); [] if nothing matches.
    Raises ValueError for invalid input; RetrievalUnavailableError if the index cannot be loaded.
    Backend: $RAG_BACKEND, else config.yaml retrieval.backend.
    Index location: $RAG_CHROMA_DIR for Chroma or $RAG_INDEX_DIR for custom.
    """
    validate_query(query)
    validate_top_k(top_k)
    validate_trace_id(trace_id)
    normalize_filters(filters)
    r = _default_retriever()
    return r.search(query, filters, top_k, trace_id=trace_id)["results"]


@traced_retriever(name="rag.retrieve_with_status")
def retrieve_with_status(query: str, filters: dict | None = None, top_k: int = DEFAULT_TOP_K,
                         trace_id: str | None = None) -> dict:
    """Contract v1.1: same search as `retrieve()`, plus the structural evidence check.

    Returns {"results": [RetrievedChunk], "evidence_status": "ok" | "weak" | "empty",
             "weak_reasons": [...], "evidence_checks": {...}, "warnings": [...], "request_id", "trace_id"}.
    `retrieve()` is unchanged; callers that want the fallback signal use this function.
    """
    validate_query(query)
    validate_top_k(top_k)
    validate_trace_id(trace_id)
    normalize_filters(filters)
    resp = _default_retriever().search(query, filters, top_k, trace_id=trace_id)
    return {k: resp[k] for k in ("results", "evidence_status", "weak_reasons", "evidence_checks", "warnings",
                                 "request_id", "trace_id")}


@traced_retriever(name="rag.retrieve_multi")
def retrieve_multi(query: str, filters: dict | None = None, top_k: int = DEFAULT_TOP_K, trace_id: str | None = None,
                   subqueries: list[dict] | None = None, top_k_each: int | None = None) -> dict:
    """Contract v1.2: one search per target, merged (see rag/multi.py).

    Same call as `retrieve_with_status()`. When the filters list several tickers, forms, fiscal years or
    fiscal periods (the `multi_target` case), it runs one sub-search per combination with `top_k_each` results
    each (default: top_k for up to 3 targets, else 5) and merges them round robin. Otherwise it is one search.
    Pass `subqueries=[{"query", "filters", "label"}]` to choose the split yourself (e.g. different wording per filing).

    Returns {"results", "subqueries", "skipped", "evidence_status", "weak_reasons", "warnings", "trace_id",
             "top_k_each"}; every result has metadata.subquery and metadata.subquery_rank.
    """
    from .multi import multi_search

    validate_top_k(top_k)
    return multi_search(_default_retriever().search, query, filters, top_k, trace_id=trace_id,
                        subqueries=subqueries, top_k_each=top_k_each)
