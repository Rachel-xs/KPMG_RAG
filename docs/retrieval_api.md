# Retrieval API Contract v1

**Status:** v1, 2026-10-29. Additive over v0 (signed off 2026-10-08): every v0 field, filter and error is unchanged, so v0 consumers keep working without edits. §16 lists what v1 adds. **Current agreed version: v1.3 (2026-11-27)**; §17–§21 list each additive step, and §21 holds the pre-check statuses, routing, evidence rules, defaults and indexes that Agents build on.
**Owner:** RAG team
**Enforced by:** `rag/contract.py` (schema and validation) and `tests/test_contract.py`. The conformance tests run against both the real retriever and the Agent mock.
**Consumers:** Agent, Evaluation, UI, Data Engineering.

This document defines the interface between the RAG retrieval layer and the teams that use it. v0 replaces three earlier versions that did not match each other: the RAG draft, repo doc v0.1, and the Agent mock. Section 12 lists what changed for each of them.

---

## 1. Function

```python
from rag.retrieve import retrieve          # real tool
# from mock_retrieval_tool import retrieve  # drop-in mock (same contract), see §11

def retrieve(
    query: str,
    filters: dict | None = None,
    top_k: int = 10,
    trace_id: str | None = None,   # v1
) -> list[RetrievedChunk]:
    ...
```

| Parameter | Type | Required | Default | Rules |
|---|---|---|---|---|
| `query` | `str` | yes | — | Non-empty after stripping whitespace. The Agent may pass a rewritten query. |
| `filters` | `dict \| None` | no | `None` | Metadata filters, applied **before** ranking (§3). |
| `top_k` | `int` | no | `10` | `1 ≤ top_k ≤ 50`. `bool` is rejected. The frozen systems and the Agent read 15 (§21.C). |
| `trace_id` | `str \| None` | no | `None` | **v1.** The caller's trace / correlation ID (e.g. the LangGraph run ID). Non-empty, at most 128 characters, otherwise `ValueError`. Echoed in `metadata.trace_id` and in `logs/retrieval.jsonl`. |

`retrieve()` **does**: locate evidence, rank chunks, and return the exact chunk text with provenance.
`retrieve()` **does not**: generate answers, perform calculations, judge correctness, rewrite or summarize chunk text, or hide retrieved evidence.

The ranking method is fixed by the RAG team. It is currently `hybrid`: BM25 plus dense retrieval, combined with Reciprocal Rank Fusion (RRF) using k=60. Method is not a parameter of the public tool. The Evaluation team compares methods through the internal `Retriever.search(..., method=...)` (§10).

Index location: with `RAG_BACKEND=chroma`, `$RAG_CHROMA_DIR` (the Chroma store, e.g. `data/round1/chroma_C1`); `$RAG_INDEX_DIR` only for the custom baseline. Leave `RAG_INDEX_DIR` and `RAG_COVERAGE_MANIFEST` unset when serving Chroma, so the pre-check reads the same index (§21.D).

---

## 2. Return value

The function returns `list[RetrievedChunk]`:

* The list is ordered by `score` descending. Ties are broken by `chunk_id` ascending, so the order is deterministic.
* `rank` runs from 1 to n in list order, and `len(results) <= top_k`.
* For the same query, filters, `top_k` and `index_version`, the result is identical.
* A valid request with no matches returns `[]`. It never returns `None` and never raises.

---

## 3. Filters

All keys are optional. Within one key, a list means OR. Across keys, conditions are combined with AND. A key whose value is `None` is ignored, so the Agent can always send the full dict.

| Key | Value type | Matching | Example |
|---|---|---|---|
| `ticker` | `str` / `list[str]` | exact, case-insensitive | `"MSFT"`, `["JPM","BAC"]` |
| `cik` | `str` / `int` / list | normalized to 10 digits | `789019` or `"0000789019"` |
| `form` | `str` / list | exact, case-insensitive | `"10-Q"` |
| `accession_number` | `str` / list | exact. Dashes optional on input. | `"0001193125-26-191507"` |
| `filing_date` | `"YYYY-MM-DD"` / list | exact | `"2026-04-29"` |
| `reporting_period_end` | `"YYYY-MM-DD"` / list | exact | `"2026-03-31"` |
| `fiscal_year` | `int` / list | exact. Fiscal year = calendar year in which the company's fiscal year **ends**. | `2026` |
| `fiscal_period` | `"FY"\|"Q1"\|"Q2"\|"Q3"\|"Q4"` / list | exact, case-insensitive | `"Q3"` |
| `section` | `str` / list | **whole-word prefix**, case-insensitive (see below) | `"Part I Item 2"`, `"Item 1A"`, `"Part I"` |
| `is_table` | `bool` | exact | `true` |

**Section matching:** `"Part I"` matches `Part I Item 1` and `Part I Item 2`, but not `Part II Item 1A`. `"Item 1"` does not match `Item 1A`.

**Durations are not filters.** A single chunk, such as an income-statement table, usually contains three-month and nine-month columns together. Phrases like "three months ended" or "nine months ended" therefore go **in the query**. `reporting_period_end` and `fiscal_period` identify the *filing*, not the column.

Example: Microsoft's fiscal year ends June 30, so the 10-Q for the period ended 2026-03-31 has `fiscal_year=2026, fiscal_period="Q3"`.

---

## 4. `RetrievedChunk` schema

```python
RetrievedChunk = {
    "rank": int,                         # 1-based position in this response
    "chunk_id": str,                     # opaque, see §5
    "text": str,                         # exact stored chunk text, never rewritten
    "score": float,                      # higher = more relevant; comparable only within one call

    "section": str | None,               # canonical SEC item, e.g. "Part I Item 2"; None if unlabeled

    "ticker": str | None,
    "cik": str,                          # always 10-digit zero-padded string
    "company_name": str,

    "form": str,                         # "10-K" | "10-Q"
    "accession_number": str,             # with dashes
    "filing_date": str,                  # YYYY-MM-DD
    "reporting_period_end": str | None,  # YYYY-MM-DD (EDGAR period of report)

    "source_url": str | None,            # SEC document URL

    "chunking_version": str,
    "extraction_version": str,
    "index_version": str,

    "metadata": dict,                    # optional documented keys, see §6
}
```

All 17 top-level fields are always present, and only those marked `| None` may be null. `rag.contract.validate_chunk()` checks this.

### Example

```json
{
  "rank": 1,
  "chunk_id": "MSFT-0001193125-26-191507-0001",
  "text": "INCOME STATEMENTS (In millions, ...) ... Total revenue 82,886 70,066 241,832 205,283 ...",
  "score": 0.032787,
  "section": "Part I Item 1",
  "ticker": "MSFT",
  "cik": "0000789019",
  "company_name": "Microsoft Corporation",
  "form": "10-Q",
  "accession_number": "0001193125-26-191507",
  "filing_date": "2026-04-29",
  "reporting_period_end": "2026-03-31",
  "source_url": "https://www.sec.gov/Archives/edgar/data/789019/000119312526191507/msft-20260331.htm",
  "chunking_version": "item-aware-v0-t600-m800",
  "extraction_version": "rag.parse-v0",
  "index_version": "a41f09c2e1d3",
  "metadata": {
    "section_title": "Income Statements",
    "fiscal_year": 2026,
    "fiscal_period": "Q3",
    "is_table": true,
    "n_tokens": 512,
    "retrieval_method": "hybrid",
    "retrieval_backend": "chroma",
    "bm25_rank": 1,
    "dense_rank": 2,
    "request_id": "b7c1..."
  }
}
```

---

## 5. Field rules

* **`chunk_id`** is an **opaque string**. Do not parse it. It is unique within an `index_version`, and stable across rebuilds as long as `chunking_version` does not change. The current format is `{ticker}-{accession}-{seq:04d}`, but Data Engineering may replace it once `sec.chunks` becomes the source of truth.
* **`text`** is the exact stored text. Tables are rendered as Markdown with their caption line. The contextual header used for indexing (company, form, period, section) is **not** included in `text`.
* **`score`** is a raw value: the RRF score for hybrid, the BM25 score, or cosine similarity. It is rounded to 6 decimals and is **not normalized**. Scores are comparable only within one call, so consumers should rely on order and must not apply fixed thresholds.
* **`section`** is the canonical SEC Item key. 10-Q items carry their Part prefix (`"Part I Item 2"`) because Item numbers repeat across Parts. Text that cannot be assigned to an Item returns `None`. The human-readable title is in `metadata.section_title`.
* **Versions:**
  * `chunking_version` changes when chunk boundaries change.
  * `extraction_version` changes when parsed text changes.
  * `index_version` is a hash of the chunk file, so it changes whenever the corpus or chunks change.
  * Every evaluation result must record `index_version`.

---

## 6. `metadata` (optional, documented keys only)

Consumers must read these keys with `.get()` and must not depend on any key not listed here.

| Key | Type | Meaning |
|---|---|---|
| `section_title` | `str \| None` | e.g. `"Results of Operations"` |
| `fiscal_year` | `int \| None` | see §3 |
| `fiscal_period` | `str \| None` | `FY`/`Q1`–`Q4` |
| `is_table` | `bool` | chunk is (part of) a table |
| `n_tokens` | `int \| None` | chunk length |
| `retrieval_method` | `str` | `hybrid` / `bm25` / `dense` / `mock_keyword_overlap` |
| `retrieval_backend` | `str` | `custom` / `chroma`; enables like-for-like architecture comparisons |
| `bm25_rank`, `dense_rank` | `int \| None` | component ranks (hybrid only, for error analysis) |
| `request_id` | `str` | joins this result to `logs/retrieval.jsonl` |
| `first_stage_rank` | `int \| None` | rank before the optional reranker (only when reranking is on; off by default) |
| `trace_id` | `str` | **v1.** the caller's `trace_id`, present only when one was passed |
| `section_id` | `str` | **v1.** Data Engineering's section ID for the chunk's section |
| `section_path` | `str` | **v1.** readable breadcrumb, e.g. `"Part I Item 1 > Note 16 — Segment Information > Revenue by segment"`. Built from section, section title and table name; empty, `Unlabeled` and repeated parts are skipped |
| `table_id` | `str` | **v1.** table chunks only: ID of the source table, shared by all pieces of one table |
| `table_name` | `str` | **v1.** table chunks only: the table's caption as printed (max 160 characters) |
| `parent_id` | `str` | **v1.** ID of the parent context (`table_id` for a whole table, `win:<chunk_ids>` for a text window) |
| `parent_text` | `str` | **v1.** parent context for small-to-big reading: the whole table if it fits 1,500 tokens, else the chunk; for text, previous + this + next chunk of the same section, shrunk to fit. `text` is always contained in it. Cite `text`/`chunk_id`, read `parent_text` |

v1 keys appear **only when the index carries them** (indexes built with `build_chunk_variant.py --with-parents`). A v0 index returns exactly the v0 keys. Consumers must keep using `.get()`.

`score` is comparable only within one call of this tool. It is not comparable with scores from GraphRAG, SQL or any other tool, or across calls.

Reserved for v0.x, to be added once Data Engineering provides them (additive, so no new contract version is needed): `char_start`, `char_end` (offsets in the source text), `source_sha256`, and `source_locator` (XPath).

---

## 7. Errors

| Situation | Behavior |
|---|---|
| Empty or non-string `query` | `ValueError("query must be a non-empty string")` |
| `top_k` not a positive int (incl. `0`, `-5`, `2.5`, `True`, `"10"`) | `ValueError("top_k must be a positive integer")` |
| `top_k > 50` | `ValueError("top_k must be <= 50")` |
| `filters` not a dict | `ValueError("filters must be a dict or None")` |
| Unknown filter key | `ValueError("unsupported filter: <key>")`. Old names get a hint, e.g. `unsupported filter: form_type (use 'form')`. Unknown keys are never silently ignored. |
| Malformed filter value (bad date, empty list, non-bool `is_table`, `fiscal_period="three_months_ended_..."`) | `ValueError("invalid value for filter '<key>': ...")` |
| Valid request, nothing matches | `[]` |
| Index missing or unreadable | `rag.contract.RetrievalUnavailableError` (a `RuntimeError`) |

**Rule for the Agent:** `[]` means "no evidence found". An exception means "retrieval is broken". The Agent must not answer as if there is no evidence when an exception was raised.

---

## 8. Quantitative questions

`retrieve()` returns the text that contains the numbers, usually table chunks. To bias toward tables, pass `is_table=True`. The Agent or reasoning layer does the arithmetic.

Structured XBRL facts and text-to-SQL are **out of scope for v0**. They are expected in a separate tool or a v1 hybrid contract, and will not be added to `retrieve()` silently.

---

## 9. Provenance

Every result carries `chunk_id, section, ticker, cik, company_name, form, accession_number, filing_date, reporting_period_end, source_url, chunking_version, extraction_version, index_version`. From these you can identify the company, filing, source document, chunk and processing version behind any answer. `accession_number` is the cross-team document key.

---

## 10. Evaluation compatibility

* **Relevance:** the Evaluation team judges relevance by `chunk_id` when gold chunk IDs exist. Until then, they use evidence matching: metadata keys plus `contains` strings, as described in `eval/README.md` and `rag/evaluate.py`. Gold labels survive re-chunking only through evidence matching.
* **Multiple acceptable chunks** for one evidence region are stored as an any-of set within one evidence item. The item counts as found if any of those chunks appears.
* **Default metrics:**
  * `evidence_recall@10`, also reported @5. Deep multi-evidence questions are scored by the share of evidence items found.
  * `MRR@10`, computed against the first relevant chunk.
  * `hit@k` and `provenance@k` are secondary metrics.
* **Envelope for experiments:** a backend retriever's `search(query, filters, top_k, method)` returns `{request_id, index_version, backend, method, top_k, latency_ms, tokens, warnings, results: [RetrievedChunk]}`. The `results` list is the same as `retrieve()` with the same arguments. This is an internal API for Evaluation and the CLI, not part of the Agent contract.
* **Logging:** every call appends one line to `logs/retrieval.jsonl` with `timestamp, request_id, query, filters, backend, method, top_k, latency_ms, n_candidates, chunk_ids, scores, index_version`.
* **Benchmark leakage:** gold questions, answers and grading metadata must never be indexed.

---

## 11. Mock for other teams

`mock/mock_retrieval_tool.py` is a standalone file (standard library only) with the **same signature, filters, schema, ordering and errors**. It contains 6 chunks from the MSFT 10-Q, accession `0001193125-26-191507`, and ranks them by keyword overlap. Its ranking quality is meaningless; only its shape is guaranteed. `tests/test_contract.py` runs the same conformance tests against the mock and the real tool, so code built on the mock works unchanged when you switch to `from rag.retrieve import retrieve`.

---

## 12. What changed from the earlier versions

| Earlier version | Old | v0 final |
|---|---|---|
| Agent mock | `retrieve(query, ticker=..., form_type=..., fiscal_period=..., section=..., top_k=5)` | `retrieve(query, filters={...}, top_k=10)` |
| Agent mock | `form_type` | `form` |
| Agent mock | `fiscal_period="three_months_ended_2026-03-31"` | Use `reporting_period_end="2026-03-31"` and/or `fiscal_period="Q3"`. Put the duration in the query. |
| Agent mock | substring `section` match | whole-word prefix match on canonical key |
| Agent mock | `document_id`, `latency_ms` per result | removed. Use `accession_number`; latency is in logs and `search()`. |
| Agent mock | `retrieval_method` top-level | `metadata.retrieval_method` |
| Repo v0.1 | `Retriever.retrieve(...)` returned an envelope dict | `retrieve()` returns a list. The envelope moved to `Retriever.search()`. |
| Repo v0.1 | `k`, `method` params | `top_k`. `method` is internal only. |
| Repo v0.1 | `metadata.accession`, `metadata.company`, `period_of_report`, int `cik` | top-level `accession_number`, `company_name`, `reporting_period_end`, 10-digit string `cik` |
| Repo v0.1 | `debug` | `metadata.bm25_rank` / `metadata.dense_rank` |
| Repo v0.1 | unknown filter error text | `unsupported filter: <key>` |
| RAG draft | no `rank`, `index_version`; open questions | added. Open questions are resolved in §13. |

---

## 13. Decisions on the draft's open questions

| # | Question | v0 decision |
|---|---|---|
| RAG-1 | Raw or normalized score? | Raw, rounded to 6 decimals. Order is authoritative. |
| RAG-2 | Expose hybrid component scores? | Component **ranks** in `metadata` (`bm25_rank`, `dense_rank`), not scores. |
| RAG-3 | Structured facts in `retrieve()`? | No. Deferred to v1 or a separate tool (§8). |
| RAG-4 | Typed filter object? | Plain `dict` in v0, validated strictly. A typed object may come in v1. |
| Agent-1 | Fields sufficient for citation? | Yes. Cite `company_name, form, reporting_period_end, section, source_url`. |
| Agent-2/3 | Offsets, SHA-256? | Reserved optional `metadata` keys (§6), filled once Data Engineering delivers them. |
| Agent-4 | Raw scores needed? | Provided, but don't threshold on them. |
| Agent-5 | More filters? | Added `fiscal_year`, `fiscal_period`, `is_table`, and lists for OR. Date ranges are deferred. |
| Eval-1 | Relevance by `chunk_id`? | Yes when gold chunk IDs exist; otherwise evidence matching (§10). |
| Eval-2 | Multiple acceptable chunks? | Any-of set per evidence item. |
| Eval-3/4 | Recall@10? MRR? | `evidence_recall@10` (+@5) and MRR@10 against the first relevant chunk. |
| Eval-5 | Multi-evidence deep questions? | Score by the share of evidence items found within top-k. |
| DE-1..4 | `sec.chunk_citations` fields, `chunks.metadata` shape, version names, final chunk IDs | **Still open, owned by Data Engineering.** The contract treats `chunk_id` as opaque and versions as free strings, so their answers will not break v0. |

---

## 14. Versioning

This document is contract **v1**, and `rag.contract.CONTRACT_VERSION == "v1"`. v1 is additive only (§16); it carries its own number because it adds a call parameter (`trace_id`) and the teams asked to refer to it by name.

**Breaking changes require v1 and a heads-up to all consumer teams.** These include renaming or removing a top-level field, changing filter semantics, changing the return type, or changing error behavior.

**Additive changes are v0.x and do not break consumers.** These include adding a new optional `metadata` key or a new optional filter.

---

## 15. Definition of done (sign-off)

- [x] Inputs, output schema, provenance fields, empty-result and error behavior are specified (§1–7).
- [x] Real retriever and mock conform. 73 offline tests pass, including the contract tests run against both.
- [ ] Agent confirms they can consume the output (switch from old mock to new mock).
- [ ] Evaluation confirms metrics in §10.
- [ ] Data Engineering confirms the field sources and answers DE-1..4.
- [ ] Review comments from at least three groups resolved.

---

## 16. v1 changes (2026-10-29)

| Change | Why | Effect on consumers |
|---|---|---|
| `trace_id` parameter on `retrieve()`, `Retriever.search()`, the Chroma backend and the mock; echoed in `metadata.trace_id`, the `search()` envelope and the log row | Agents asked for end-to-end trace IDs (10/29 sync) | none unless passed |
| `section_id`, `section_path` | GraphRAG and UI asked for a section breadcrumb (View Sources) | optional keys |
| `table_id`, `table_name` | tables are cited by name; groups the pieces of one table | optional keys |
| `parent_id`, `parent_text` | small-to-big context: Gold v1 recall 0.852 → 0.890 at the same ~2.6k tokens | optional keys; the Agent passes `parent_text` to the reader instead of `text` |
| LangSmith retriever spans `rag.retrieve`, and since 11/29 `rag.retrieve_with_status` and `rag.retrieve_multi` (`rag/observability.py`; the envelope spans also record `evidence_status`, `weak_reasons` and the sub-searches; return values unchanged) | the call shows up nested inside the Agent's LangGraph trace with query, filters, index_version, backend, trace_id and the returned documents (`parent_text` left out) | only when `LANGSMITH_TRACING=true` and `langsmith` is installed; otherwise a no-op |
| Explicit note that `score` is not comparable across tools | GraphRAG gap doc | documentation only |

Not in v1: abstention signal (to be agreed with Evaluation and GraphRAG), structured numeric facts (separate SQL tool, see the routing proposal), `char_start`/`char_end`.

## 17. v1.1 changes (2026-11-09): evidence check

| Change | Why | Effect on consumers |
|---|---|---|
| `search()` envelope gains `evidence_status` (`ok` / `weak` / `empty`), `weak_reasons` and `evidence_checks` (custom and Chroma backends) | Mentor asked for a "weak result" signal so the Agent can fall back to GraphRAG. Round 1 showed RRF scores cannot be thresholded: median top-1 ≈ 0.032 and top-1/top-2 margin ≈ 0.0007 for hits, misses and unanswerable questions alike | additive fields; `retrieve()` and `RetrievedChunk` unchanged |
| New `retrieve_with_status(query, filters, top_k, trace_id)` returning `{results, evidence_status, weak_reasons, evidence_checks, warnings, request_id, trace_id}` | the Agent needs the status without switching to the debug envelope | opt-in; `retrieve()` stays the v1 entry point |

`weak_reasons` (no score threshold; checks in `rag/evidence.py`):

| reason | fires when | status |
|---|---|---|
| `filter_no_match` | the filters match no chunk (e.g. a filing outside the snapshot) | `empty` |
| `no_results` | the filters match chunks but nothing is returned | `empty` |
| `multi_target` | the filters list several tickers, forms, fiscal years or periods; split the query instead | `weak` |
| `entity_missing` | a ticker, fiscal year or fiscal period from the filters is absent from the results | `weak` |
| `methods_disagree` | hybrid only: BM25 top 10 and dense top 10 share no chunk (`evidence_checks.bm25_dense_overlap@10` = 0) | `weak` |

Round 1 validation (Gold Set v2, `scripts/run_round1_diag.py`): the check marks 2/105 hits, 7/19 misses, 3/10 unanswerable and
5/11 Exhibit 21 questions as not `ok`. A looser `methods_disagree` (overlap ≤ 2) would flag 16% of hits. It catches only 3/10
unanswerable questions, so abstention still needs the Agent's own evidence-sufficiency check; this signal is one input to it.

Tested and not adopted: `rrf_k` 20. It helps at k=10 on Gold v2 (0.847 → 0.871) but is slightly worse at k=8 on both sets
(Gold v1 0.834 → 0.823, Gold v2 0.815 → 0.806), and the Agent tool uses top_k=8. Recommended instead: top_k=10, which
gains on both sets with the current `rrf_k` 60 (Gold v1 0.834 → 0.857, Gold v2 0.815 → 0.847).

## 18. v1.2 changes (2026-11-11): retrieve_multi

| Change | Why | Effect on consumers |
|---|---|---|
| New `retrieve_multi(query, filters, top_k, trace_id, subqueries=None, top_k_each=None)` (`rag/multi.py`) | Round 1: 6 of the 19 retrieval misses need several filings at once (cross-company rankings EV2-040/042/043; 10-K + 10-Q derived figures EV1-037/038, EV2-045). One search lets the strongest filing crowd the rest out of the top k. v1.1 flags these as `multi_target`; v1.2 answers them | opt-in; `retrieve()` and `retrieve_with_status()` unchanged |

**Splitting.** Each of `ticker`, `form`, `fiscal_year`, `fiscal_period` whose filter lists more than one value is split; one
sub-search per combination (at most 20), other filter keys kept. Without such a list it is exactly one search, identical to
`retrieve_with_status()`. Callers can pass their own `subqueries=[{"query", "filters", "label"}]` instead.

**Depth.** `top_k_each` results per sub-search; default `top_k` for up to 3 targets, else 5 (ten companies → up to 50 chunks).

**Merging.** Round robin by rank (every target's #1, then every #2, ...); duplicates kept once. Each result gets
`metadata.subquery` (e.g. `"ticker=AAPL"`) and `metadata.subquery_rank`; `rank` is renumbered 1..n.

**Status.** `evidence_status` is `ok` only if every sub-search is `ok`; `empty` if nothing is returned. `weak_reasons` are
prefixed with the sub-search label (`"ticker=MU:entity_missing"`). A combination that matches no filing (e.g. a 10-K with
`fiscal_period` Q3) is listed under `skipped` and in `warnings`, and does not make the result weak.

Returns `{results, subqueries: [{label, query, filters, n_results, evidence_status, weak_reasons, request_id}], skipped,
evidence_status, weak_reasons, warnings, trace_id, top_k_each}`.

**When the Agent should call it:** whenever `retrieve_with_status()` returns `multi_target`, or directly for questions that
compare companies or combine a 10-K with a 10-Q. For a derived Q4, filters such as
`{"ticker": "MSFT", "fiscal_year": 2026, "fiscal_period": ["FY", "Q3"]}` give one 10-K and one 10-Q sub-search.

## 19. v1.3 draft (2026-11-16): deterministic pre-check `check_coverage` (settled in §21; its fallback table is replaced by §21.A.3)

**Status: draft for RAG / GraphRAG / Data / Agents to agree on (mentor 11/12).** Additive; nothing above changes.

Mentor guidance: before any retrieval, the Agent extracts the companies and periods asked about; a deterministic tool checks
whether those filings exist; the hits and misses go back to the Agent; if nothing hits, the Agent answers directly without
calling RAG. Ranking / filtering questions go to deterministic tools, not to the LLM.

```python
from rag.coverage import check_coverage, extract_request, precheck_question

check_coverage(tickers=None, companies=None, forms=None, fiscal_years=None, fiscal_periods=None,
               period_ends=None, combine="product") -> dict
precheck_question("What was Micorsoft's revenue for the quarter ended September 30, 2026?")   # rules-only extraction + check
```

| Field | Meaning |
|---|---|
| `status` | `all_hit` / `partial` / `none` / `unresolved` (no named company is in the corpus) / `no_target` (no company named: nothing to check, go on to retrieval) |
| `entities` | how each name resolved: `ticker`, `alias` or `fuzzy` (with `score`) |
| `unresolved` | names that match no corpus company |
| `targets` | per company × requested form / fiscal year / period / date: `hit` or `miss`, with `accessions` |
| `available` | per requested company, the filings we do have (so the reply can say what *can* be answered) |
| `filters` | `{"accession_number": [...]}` for the hits, ready for `retrieve_multi()` |
| `message` | one sentence the Agent can paraphrase |

Rules (conservative: a wrong `miss` refuses an answerable question; a wrong `hit` costs one retrieval call):
dates match a filing's period end within 7 days (52/53-week calendars), its prior-year comparative column, or (10-Q) the last
fiscal year end; a 10-K covers the prior fiscal year and Q4; company names resolve by ticker, alias, or one/two-typo fuzzy
match (names of 5+ characters). `combine="product"` for structured filters (each company × form × FY × period must exist),
`"independent"` for constraints pulled from free text.
Manifest: `$RAG_COVERAGE_MANIFEST` (a filings CSV from Data) or the index's `chunks.jsonl`.

Round 1 replay (`scripts/run_precheck_replay.py`, Gold v2.1, 155 questions, rules-only extraction from the question text):
**0 of 140 answerable questions blocked**; all 3 questions whose filing is not indexed (NTAP 10-Q) caught; 5 of 12
unanswerable questions caught before any retrieval (future or unfiled periods: EV1-063, EV1-065, EV2-046, EV2-047, EV2-050);
misspelled company names resolve 123/124 (exact matching alone: 15/124).

**Proposed fallback policy (to agree with Agents / GraphRAG / Data):**

| Situation | Action |
|---|---|
| pre-check `none` / `unresolved` | answer directly: not in the database, list `available`; no RAG / GraphRAG call |
| `partial` | retrieve only the hits; say which parts are missing |
| ranking / filtering / time-series question | deterministic tool (GraphRAG `structured_search` / SQL); LLM extracts parameters only |
| RAG `ok` | answer |
| RAG `weak` / `empty` | one fallback to GraphRAG / SQL |
| RAG `ok` but the Agent's evidence check says insufficient | per the Agents' experiment (targeted RAG retry vs direct graph fallback) |
| still insufficient after one fallback | decline with the reason |

## 20. v1.3 draft (2026-11-16): cell-level citations `rag.cells`

**Status: draft; derived from RAG's own table chunks until Data's table ↔ cell links land.** Additive.

```python
from rag.cells import parse_table, find_cells, cite_answer
find_cells(chunks, 82_886e6, period_end="2026-03-31", months=3)   # matching cells, right period first
cite_answer(answer_block, cited_chunks, period_months=3)          # adds "cell_citations"
cite_answer(answer_block, cited_chunks, values=[82_886e6, 70_066e6])   # derived answer: cite its inputs
```

A cell citation carries `cell_key` (`<table_id>|<row path>|<months>m@<period_end>`), `table_id`, `chunk_id`,
`table_name`, `row_label`, `row_path` (group label + row, e.g. `["Revenue", "Total revenue"]`), `column_header`,
`period_end`, `period_months` (0 = point in time), `value_text` as printed, `value` in base units, `unit_scale`,
`accession`, `ticker`, `form`, `source_url` and `period_match` (does the column's period match the one asked).

Parsing: the unit line sets the scale (per-share and % rows are not scaled; with no unit line, thousands / millions
are tried keeping every displayed digit); periods come from the header, the caption, leading period rows, Data's
`Columns:` line, or the company's fiscal year end for year-only headers. **A header that Data's export cut
(e.g. Micron's 10-Q) gets no period at all**: a number is then found but never claimed to be from the right
period. When Data publishes `(table_id, row key, column key)`, only `make_cell_key()` changes.

Round 1 dev check (`scripts/run_cell_citations.py`, final_v1 answers, Gold period = fact end date ± 7 days and
the same duration): **directly reported answers 59/61 pinned to the right cell** (EV1-016 is a sentence in MD&A,
not a table; EV2-019 sits under a cut Micron header); **Gold input figures 129/132**, which covers the 26 computed
answers (growth rates, ratios, derived Q4), whose own value is not printed anywhere. Parser: 1,632 of 1,668
table chunks parse; 59% of value cells get a period (the rest are mostly tables with no period axis, e.g.
segment or exhibit lists).

**Update (2026-11-16, PR #23).** `find_cells(..., kind="amount"|"percent")` keeps dollar amounts and percentages apart
(an EPS of $0.60 can no longer hit a "60%" cell). Small numbers (EPS, %, ratios) are compared to the cent / 0.005,
and "% Change" columns take the period of the table's current column (`cell_key` ends `|chg3m@<date>`).
"Number + reason" questions (`scripts/run_mixed_eval.py`, 21 dev questions whose answers state figures):
**56/58 figures that appear in a table are pinned to the cell in the right period** (34 more are computed by the
reader or stated only in prose); the explaining passage is retrieved for 18/20 anchored questions with final_v1
and 19/20 with the union variant. `scripts/demo_answer.py "<question>"` shows the whole chain for one question:
pre-check → retrieval → answer → numbers → cells → explaining paragraph.

## 21. v1.3 (2026-11-27): pre-check statuses, routing, evidence rules, defaults and indexes

**Status: agreed by RAG and Agents on 11/27** (Agents: "aligned with §§A–D"), GraphRAG's coverage included. v1.3 is
**additive**: no field, filter, return type or error of v1–v1.2 changes. It settles the §19 draft (pre-check) and records
what RAG and Agents checked together on Agents' PR #16. §20 (cell citations) stays a draft: cells are identified by RAG's own table parsing, not by IDs from Data's database.

### 21.A Pre-check (`check_coverage`)

**"Not in the corpus" always means RAG's corpus**, that is, the index RAG is running on (§21.D). It does not mean the
company is unknown to the system.

| `status` | Meaning | Agent action |
|---|---|---|
| `all_hit` | Every company and period asked about has a filing in RAG's corpus | Retrieve with `filters = {"ticker": ..., "accession_number": pc["filters"]["accession_number"]}` |
| `partial` | Some targets hit, some miss | Retrieve the hits only, and pass `pc["message"]` to the answer step so the answer says what is missing |
| `none` | The company is in RAG's corpus, but not the filing or period asked about | §21.A.3: another backend if it covers it, otherwise a direct reply listing `available` |
| `unresolved` | No named company is in RAG's corpus | §21.A.3: another backend if it covers it, otherwise a direct reply |
| `no_target` | The question names no company | Ask which company, or retrieve without filters if the question is about the whole corpus |

**21.A.2 Call pattern.** The LLM names the companies, the rules read the periods, and the pre-check maps both to
filings. Do not pass an LLM-filled `fiscal_period` as a filter: on the messy-wording set, 21 of them were wrong
(for example, "first six months" filled in as Q2).

```python
pc = check_coverage(tickers=llm_tickers or None,
                    companies=None if llm_tickers else rules["companies"],
                    period_ends=rules["period_ends"], fiscal_years=rules["fiscal_years"],
                    fiscal_periods=rules["fiscal_periods"], forms=rules["forms"],
                    combine="independent")
```

**21.A.3 Routing** (replaces the §19 table):

| Situation | Action |
|---|---|
| Pre-check `all_hit` | Retrieve from RAG directly (`retrieve_with_status` / `retrieve_multi`) for ordinary financial lookups, including historical ones, and general document questions. Structured or Graph only as the one fallback, or for the capability-specific exceptions below |
| Capability-specific question (any pre-check status) | Use the dedicated tool even when RAG covers the company: structured financial facts, an explicit request for Structured, a validated calculation workflow, or a supported ownership or relationship query (GraphRAG `graph_neighbours`, e.g. Exhibit 21 subsidiaries). RAG's coverage alone never blocks this choice |
| Pre-check `none` / `unresolved` | Check GraphRAG's coverage state for the company and period (§21.A.3.1) and act on it; no RAG retrieval call |
| `partial` | Retrieve only the hits; say what is missing |
| Ranking / filtering / time-series question | A deterministic tool (structured search); until that exists, a safe abstention |
| RAG `ok` | Answer |
| RAG `weak` / `empty` | One fallback to Graph or Structured |
| Still insufficient after one fallback | Decline with the reason |

**21.A.3.1 GraphRAG coverage states.** For a question RAG does not cover, the Agent reads each arm's
`describe_corpus()` and puts the company and the requested period into exactly one state:

| State | When | Agent action |
|---|---|---|
| `covered` | An arm's `describe_corpus()` lists the company **and** the requested period | Route to that arm (one call). This is the one fallback |
| `period_unverified` | An arm lists the company, but its `describe_corpus()` does not confirm the requested period (or the question names no period and the arm reports none) | No retrieval call. Safe reply: the company is in the database, but data for that period could not be confirmed; list the periods the arm does report, if any. Never answer with figures from another period |
| `unavailable` | The company is in a backend's configuration but cannot be served now: `on_hold`, not yet loaded, or `describe_corpus()` failed or timed out | No retrieval call. Direct reply: "not available yet" |
| `uncovered` | Every arm's `describe_corpus()` answered, and neither RAG nor any arm lists the company | No retrieval call. Direct reply: not in the database, plus RAG's `available` list |

`unavailable` and `uncovered` differ only in the message: "not yet" against "not covered". An arm whose
`describe_corpus()` failed never counts as confirming `uncovered`. Every trace records the state and the arm.

**Precedence (clarified 12/1).** States are decided per arm. If any eligible arm is `covered`, route to it, even when
another arm is `unavailable`. Next comes `period_unverified`; then `unavailable`; `uncovered` only when every arm
answered and none lists the company. A coverage snapshot that has expired and cannot be refreshed (the Agent's
internal `stale` state) never counts as `covered`: that arm is treated as `unavailable`, and if no other arm is
eligible the user gets the "not available yet" reply.

Coverage as of 11/28. RAG covers the 10 core companies (AAPL, CASY, MCK, MDT, MSFT, MU, NKE, NTAP, PH, TTWO).
GraphRAG's pipeline configuration lists 16 companies
([`extraction_pipeline/config/filings.yaml`](https://github.com/ZiyiClaudiaWang/KPMG-GraphRAG/blob/main/extraction_pipeline/config/filings.yaml)).
For the 10 core companies, that configuration lists exactly the 233 filings of RAG's demo index (every accession
matches). This is the target configuration, not what is deployed: on 11/28 the Neo4j graph still held 20 filings,
and the Structured arm is being expanded separately.

**GraphRAG's actual coverage is checked per arm with `describe_corpus()`**, not assumed from the configuration or
from RAG's index. The Graph and Structured arms may cover different filings. Route to an arm only for the companies
and periods its `describe_corpus()` reports; otherwise treat that arm as not covering the question.

| Ticker | In GraphRAG's configuration | Route |
|---|---|---|
| GOOGL, WMT, WDC | 20 filings each, FY2021–2026 | By §21.A.3.1. On 11/30, `describe_corpus()` listed WMT in the Graph arm without confirming FY2025, so "Walmart FY2025" is `period_unverified` |
| AMZN | 20 filings listed | By §21.A.3.1. On 12/1, Amazon was accessible through Graph search (`covered` for the periods `describe_corpus()` lists) |
| CAH, INTC | `on_hold`: Data is fixing the section split | `unavailable`: direct "not available yet" reply |

Deployed coverage reported by Agents on 12/1 (runtime `describe_corpus()`): Graph 14 companies / 313 filings;
Structured 10 companies / 20 filings. These numbers change as GraphRAG loads more filings; the Agent reads them at
runtime rather than from this table. The 11/28 note above is kept as a dated reference.

Route on the ticker the Agent's query understanding returns, not on RAG's name matching. In `rule_based` mode the
Agent matches these names (case-insensitive, allowing typos): GOOGL Alphabet, Google; AMZN Amazon, Amazon.com;
WMT Walmart, Wal-Mart; INTC Intel; CAH Cardinal Health (never a bare "Cardinal", which RAG's matcher resolves to
Carnival); WDC Western Digital.

**21.A.4 Known limits.**
- Period words with typos ("fiscla", "monhts") are not read, so the pre-check keeps all of that company's filings.
- A question asking two things at once is not split into sub-searches (holdout HB-016).
- On the 645-filing index, 11 of 24 common company names did not resolve (for example "Amazon" and "Meta"), and
  "Lowe's" matched Loews. A larger corpus needs an alias table. The 10 core companies are not affected.

### 21.B Evidence and citations (checked on PR #16, 11/25 and 11/26)

| Rule | Detail |
|---|---|
| B.1 `text` is verbatim | Evidence `text` is the chunk text exactly as retrieved; its SHA-256 equals that of the same `chunk_id` in the index. Checked for all 150 evidence rows of Agents' 11/26 traces |
| B.2 Derived values go in `derived_context` | Extracted values, inferred periods and simplified LLM context. Never written back into `text` |
| B.3 `derived_context.answer_text` is not a quote | It may be a generated sentence; citations shown to users always quote `text` |
| B.4 Every extracted figure is printed in its chunk | `as_reported` and `comparative_as_reported` must appear verbatim in that chunk's `text`, otherwise the figure is dropped |
| B.5 Inferred periods name their source | A period taken from another chunk (a table whose header row was cut off) carries `caption_chunk_id` |
| B.6 Calculations go through a tool | A deterministic calculator takes the B.4 inputs, and the answer cites the input chunks. In place since 11/26: case 12 = (82,886 − 70,066) / 70,066 = 18.3% |
| B.7 What a citation shows | `company_name, form, reporting_period_end, section, source_url`, plus `chunk_id` and `accession_number` |

### 21.C Defaults and which call to use

| Item | v1.3 |
|---|---|
| `top_k` | 15 for the reader context, as in `final_v1` / `final_v2` (on holdout B, the evidence for 3 questions sat at ranks 11–15). Replaces the "Agent uses 8" note in §1 |
| One company, one filing | `retrieve_with_status()` |
| Several companies, or a 10-K with a 10-Q | `retrieve_multi()`, one sub-search per target |
| No period in the question | Prefer the latest filing, or show the filing date with each cited figure (Full233 otherwise returns several years) |
| `evidence_status` | `ok` / `weak` / `empty` as in v1.1; never a score threshold |

### 21.D Indexes and deployment

| Index | `index_version` | Contents | Used for |
|---|---|---|---|
| Frozen | `7a7ad9801f86` | 20 filings, 10 companies, 3,736 chunks | Every official score (dev, holdout A/B, XBRL A); the joint checklist |
| Full, 10 companies | `3abed1490b13` | 233 filings, FY2021–2027, 37,957 chunks | The demo |
| Full plus | `37c4eb2f1628` | 645 filings, 261 companies, 102,760 chunks | XBRL B/C and the scale analysis only; not for the demo |

```
RAG_BACKEND=chroma
RAG_CHROMA_DIR=<absolute path>/chroma_C1      # the one index to retrieve from
# leave RAG_INDEX_DIR and RAG_COVERAGE_MANIFEST unset: the pre-check then reads the retriever's own chunks
```

- The pre-check and retrieval must use the same index. With only `RAG_CHROMA_DIR` set, `rag.coverage.default_index()`
  reads the chunks of the retriever the Agent calls. Agents confirmed on 11/27 that their Full233 demo runs this way.
- Indexes over about 33,000 chunks need the paged Chroma read (PR #37, main `6a7b001` or later).
- Before a run, `python scripts/repersist_chroma.py <chroma_dir> --check` must report every vector persisted.
- Every trace carries `index_version` and `backend`.
- Index packages are shared privately, never through Git. For evaluation, use `round1_frozen_7a7ad9801f86_full.zip`
  (`index_C1` + `chroma_C1`); the older `chroma_C1`-only package is enough for serving.

### 21.E Sign-off (11/27)

| Item | Status |
|---|---|
| Demo index and environment (§21.D) | Agents confirmed: `3abed1490b13`, with `RAG_INDEX_DIR` and `RAG_COVERAGE_MANIFEST` unset |
| Routing (§21.A.3) | Agents implemented: CAH/INTC get a direct reply; GOOGL, AMZN, WMT, WDC go to GraphRAG. 11/30: `all_hit` goes to RAG directly (MSFT FY2023: one vector call, 10 chunks accepted); Walmart FY2025 returns the `period_unverified` reply without retrieval; regression 200/200, Full233 cases 10/10 |
| Coverage states (§21.A.3.1) | Added 11/30 at Agents' request: `covered`, `period_unverified`, `unavailable`, `uncovered` |
| Final review (12/1) | Agents confirmed the merged v1.3 (four coverage states, per-arm discovery, failed discovery, RAG first for `all_hit`). Documentation clarifications added after the freeze: capability-specific exceptions to RAG first, state precedence and stale snapshots, 12/1 deployed coverage. Agent candidate `e0358f6`: regression 215/215, Full233 10/10, ownership retrieval through `graph_neighbours` |
| GraphRAG coverage (§21.A.3) | Clarified 11/28 at Agents' request: the 233-filing match is GraphRAG's configuration; deployed coverage is checked per arm with `describe_corpus()` |
| Calculator (§21.B.6) | Agents implemented; cases 4 and 12 checked by RAG |
| Evidence and citations (§21.B) | RAG checked Agents' PR #16 traces (all 150 evidence rows verbatim, citation fields complete) |
| LLM-mode query understanding and answers | **Deferred.** All joint tests so far ran in `rule_based` mode; Agents will rerun cases 2, 4, 5 and 8 in LLM mode once their runtime is configured |
