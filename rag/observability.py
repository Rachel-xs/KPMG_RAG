"""Tracing hook for the public retrieval calls: one LangSmith "retriever" span per call when tracing is on.

The Agent team runs LangGraph with LangSmith. When their process has tracing enabled
(LANGSMITH_TRACING=true, or LANGCHAIN_TRACING_V2=true) and calls one of RAG's public functions inside a traced
node, the span nests under their trace automatically and shows: query, filters, top_k, trace_id, backend,
index_version, latency and the returned chunks (as LangSmith retriever documents).

Spans: `rag.retrieve` (list of chunks), `rag.retrieve_with_status` and `rag.retrieve_multi` (contract v1.1 / v1.2
envelopes; the span also records evidence_status, weak_reasons and, for multi, the sub-searches). Each public call
makes exactly one span: retrieve_with_status() and retrieve_multi() call the backend directly, not retrieve().

The wrapper never changes what the function returns. Without the `langsmith` package, `traced_retriever` returns
the function unchanged, so RAG has no hard dependency on LangSmith.
"""
from __future__ import annotations

import functools
import os
from typing import Callable

ENVELOPE_KEYS = ("evidence_status", "weak_reasons", "warnings", "trace_id", "request_id", "subqueries", "skipped",
                 "top_k_each")


def tracing_enabled() -> bool:
    flag = os.environ.get("LANGSMITH_TRACING") or os.environ.get("LANGCHAIN_TRACING_V2") or ""
    return flag.strip().lower() in {"1", "true", "yes"}


def _results_of(out) -> list | None:
    """The chunk list of a retrieve() result (a list) or of a v1.1 / v1.2 envelope (a dict with "results")."""
    if isinstance(out, list):
        return out
    if isinstance(out, dict) and isinstance(out.get("results"), list):
        return out["results"]
    return None


def _as_documents(outputs):
    """LangSmith renders retriever runs from [{page_content, type, metadata}].

    `outputs` is what LangSmith passes: the returned dict itself, or {"output": value} for a returned list.
    For an envelope, the summary fields (evidence_status, sub-searches, ...) are kept next to the documents.
    """
    value = outputs.get("output", outputs) if isinstance(outputs, dict) and "results" not in outputs else outputs
    results = _results_of(value)
    if results is None:
        return outputs
    docs = []
    for r in results:
        meta = {k: v for k, v in r.items() if k not in ("text", "metadata")}
        meta.update({k: v for k, v in (r.get("metadata") or {}).items() if k != "parent_text"})
        docs.append({"page_content": r.get("text", ""), "type": "Document", "metadata": meta})
    out = {"documents": docs}
    if isinstance(value, dict):
        out.update({k: value[k] for k in ENVELOPE_KEYS if k in value})
    return out


def _span_metadata(out) -> dict | None:
    results = _results_of(out)
    if results is None:
        return None
    m = results[0].get("metadata", {}) if results else {}
    meta = {
        "rag_index_version": results[0].get("index_version") if results else None,
        "rag_backend": m.get("retrieval_backend"),
        "rag_method": m.get("retrieval_method"),
        "rag_request_id": m.get("request_id"),
        "trace_id": m.get("trace_id"),
        "n_results": len(results),
    }
    if isinstance(out, dict):
        meta["evidence_status"] = out.get("evidence_status")
        meta["weak_reasons"] = out.get("weak_reasons")
        if out.get("trace_id") is not None:
            meta["trace_id"] = out["trace_id"]
        if "subqueries" in out:
            meta["n_subqueries"] = len(out.get("subqueries") or [])
    return meta


def traced_retriever(fn: Callable | None = None, *, name: str = "rag.retrieve"):
    """Wrap a public retrieval function in a LangSmith retriever span named `name`.

    Use as `@traced_retriever` (span "rag.retrieve") or `@traced_retriever(name="rag.retrieve_multi")`.
    """
    if fn is None:
        return lambda f: traced_retriever(f, name=name)
    try:
        from langsmith import traceable
        from langsmith.run_helpers import get_current_run_tree
    except ImportError:  # pragma: no cover - langsmith is optional
        return fn

    @functools.wraps(fn)
    def inner(*args, **kwargs):
        out = fn(*args, **kwargs)
        if tracing_enabled():
            run = get_current_run_tree()
            meta = _span_metadata(out)
            if run is not None and meta is not None:
                run.add_metadata({k: v for k, v in meta.items() if v is not None})
        return out

    traced = traceable(run_type="retriever", name=name, process_outputs=_as_documents)(inner)
    try:
        traced.__rag_untraced__ = fn  # the plain function, for tests
    except AttributeError:  # pragma: no cover
        pass
    return traced
