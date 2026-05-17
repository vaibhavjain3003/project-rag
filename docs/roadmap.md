# Roadmap

Approach informed by: https://arpitbhayani.me/blogs/rag-production

---

## Master TODO List

---

### Category 1 — Retrieval Quality (High Impact)

- [ ] **BM25 sparse vectors** (`plan-gaps.md Gap 1`)
  - `src/services/vector_store.py` — add `sparse_vectors_config` to collection creation
  - `src/retrieval/searcher.py` — replace `StubKeywordSearcher` with fastembed `SparseTextEmbedding`; hybrid prefetch + RRF fusion via `client.query_points()`
  - `requirements.txt` — add `fastembed>=0.4.0`
  - Migration: drop + recreate existing Qdrant collections (dev)

- [ ] **Re-ranking** (`plan-gaps.md Gap 2`)
  - `src/retrieval/reranker.py` — implement `CohereReranker` (standard/enterprise) and `BGEReranker` (regulated) behind `Reranker` ABC; replace `PassthroughReranker`
  - `src/retrieval/retrieval_service.py` — inject reranker, call after vector search
  - `src/config.py` — add `COHERE_API_KEY`, `RERANKER_MODEL_URL`
  - `requirements.txt` — add `cohere>=5.0.0`

- [ ] **Embedding model version guard**
  - Store embedding model name + version in every Qdrant point payload at upsert time (`src/services/vector_store.py`)
  - At query time, assert the collection's embedding model matches the current provider; raise `EmbeddingModelMismatch` if not (`src/retrieval/searcher.py`)
  - Prevents silent quality degradation when the embedding model config changes — vectors from different models are not comparable

- [ ] **Adaptive query rewriting** (`HLD §2.4`) — currently only multi-query (2 variants); route by type: simple factual → multi-query, complex → decomposition, abstract → HyDE
  - `src/generation/query_rewriter.py` — add query type classifier + HyDE + decomposition strategies

- [ ] **Multi-document synthesis / Map-Reduce** (`HLD §2.8`) — currently single-pass stuffing only
  - `src/query/query_pipeline.py` — add Map-Reduce path when >5 docs or context budget exceeded

---

### Category 2 — Re-indexing (Medium Impact)

- [ ] **Smart re-index on re-upload** (`plan-gaps.md Gap 5c`)
  - `src/services/document_service.py` — on re-upload: compute SHA-256 of new content; if changed, follow delete-old-chunks → re-chunk → re-embed → upsert-new flow
  - `src/services/vector_store.py` — verify `delete_document_chunks(document_id)` deletes by payload filter, not just IDs
  - **Chunk-level hashing for large docs:** for documents >50 chunks, hash each chunk independently; only re-embed chunks whose text changed, not the whole document. Store `chunk_hash` in Qdrant payload.

- [ ] **Incremental re-indexing on config change** (`HLD §1.11`)
  - `src/models/tenant.py` — add `processing_config_version: int` column
  - `src/models/document.py` — add `processing_config_version: int` column + `embedding_model: str` column
  - Background job: find docs with stale config version; re-embed using S3-cached chunks (skip parse/chunk)
  - **Alias-based zero-downtime swap**: build shadow index with new model, validate against benchmark queries, then atomically swap collection alias — don't delete old collection until confident

---

### Category 3 — Query Performance (High Impact)

- [ ] **Semantic query cache** (`plan-gaps.md Gap 3`) — near-duplicate queries (cosine > 0.95) return cached answer; skips retrieval + LLM
  - `src/query/semantic_cache.py` — new `SemanticCache` class using Qdrant `cache_{tenant_id}` collection
  - `src/query/query_pipeline.py` — check semantic cache before retrieval; populate after generation
  - `src/services/vector_store.py` — add `ensure_cache_collection(tenant_id)`

- [ ] **LLM fallback chain** (`HLD §4.4`) — Opus → Sonnet → Haiku on timeout/error; never silently downgrade without logging
  - `src/generation/llm_provider.py` — add fallback chain with 15s/30s timeouts

- [ ] **Circuit breaker for LLM** (`HLD §4.1`) — 5 failures in 10s → open circuit
  - `src/generation/generator.py` — wrap provider calls in circuit breaker (same pattern as embedding circuit breaker in `searcher.py`)

---

### Category 4 — Observability & Debugging (High Impact)

The blog's core insight: **production RAG failures are usually retrieval problems masquerading as LLM problems** — the model reasons correctly over the wrong context. Observability must be chunk-level, not just answer-level.

- [ ] **Sentry error tracking** (`plan-gaps.md Gap 7a`)
  - `src/main.py` — `sentry_sdk.init()` before app creation
  - `src/config.py` — add `SENTRY_DSN: str | None = None`
  - `requirements.txt` — add `sentry-sdk[fastapi]`

- [ ] **Per-request span architecture** (`plan-gaps.md Gap 7b`)
  Emit one structured log event per pipeline stage (maps directly to OpenTelemetry spans):
  ```
  embedding.query      — latency_ms, model, token_count
  retrieval.vector     — latency_ms, results_count, top_score, filters_applied
  retrieval.rerank     — latency_ms, input_count, output_count, model
  prompt.assembly      — latency_ms, total_tokens, chunks_used, chunks_dropped
  llm.generate         — latency_ms, model, input_tokens, output_tokens, stop_reason
  ```
  Each span includes `tenant_id`, `conversation_id`, `query_id` for correlation.
  - `src/query/query_pipeline.py` — emit stage events + final `rag_query_complete` summary (is_cache_hit, is_degraded, citation_count)

- [ ] **Chunk-level retrieval attribution**
  For every query, log which chunks were retrieved: `chunk_id`, `document_id`, `score`, `rank_before_rerank`, `rank_after_rerank`, `section_title`.
  This is the key diagnostic — when an answer is wrong, you can immediately see if the wrong chunks were retrieved or if the right chunks were ignored by the LLM.
  - `src/retrieval/retrieval_service.py` — emit `retrieval_chunks` structured log after reranking

- [ ] **LLM-as-judge answer quality scoring**
  After generation, send (question, context chunks, answer) to a fast model (Haiku) scoring:
  - `faithfulness` (0–1): is the answer grounded in the retrieved context?
  - `relevance` (0–1): does the answer address the question?
  Run on 5% of traffic + 100% of flagged/degraded responses. Log scores as structured events.
  Low faithfulness = LLM ignored context (generation problem). Low relevance = wrong chunks retrieved (retrieval problem).
  - `src/query/quality_scorer.py` — new file, async non-blocking, fires after response is returned
  - `src/query/query_pipeline.py` — dispatch quality scorer as background task

- [ ] **Prometheus metrics endpoint** (`HLD §4.7`)
  - `src/api/health.py` — add `/metrics/prometheus` endpoint using `prometheus_client`
  - `requirements.txt` — add `prometheus-client`
  - Key metrics: retrieval latency p95, rerank latency p95, faithfulness score avg, cache hit rate, degraded query rate — all per-tenant

---

## Implementation Batches

| Batch | Items | Rationale |
|-------|-------|-----------|
| **Batch 1** (retrieval quality) | BM25 sparse vectors + Re-ranking + Embedding model version guard | Deploy together — BM25 changes collection schema; version guard prevents silent regressions |
| **Batch 2** (observability) | Sentry + per-request spans + chunk attribution | Independent quick wins; chunk attribution is the most valuable debugging tool |
| **Batch 3** (quality loop) | LLM-as-judge scoring + Prometheus metrics | Needs batch 2's spans in place first |
| **Batch 4** (re-indexing) | Smart re-index + chunk-level hashing + incremental re-indexing | Sequential dependency |
| **Batch 5** (query perf) | Semantic cache + LLM fallback + circuit breaker | After batch 1 — cache needs stable embeddings |

---

### Already Implemented (for reference)

- ✅ Structure-aware chunking with contextual headers
- ✅ Vector search with embedding circuit breaker
- ✅ Content-hash deduplication on upload (doc-level)
- ✅ Multi-query rewriting via Haiku
- ✅ LLM generation (Claude + OpenAI) with streaming SSE
- ✅ Conversation memory (Redis sliding window + Postgres audit log)
- ✅ Token-bucket rate limiting (Redis Lua, per-tier)
- ✅ Document ingestion pipeline (parse → chunk → embed → index)
- ✅ API key authentication (Bearer token, hashed)
- ✅ OpenTelemetry structured tracing
- ✅ Exact-match query cache (Redis, SHA-256, 1h TTL)
- ✅ Re-upload of failed document triggers retry
