# Architectural Gaps: Implementation Plan

Gaps identified during the `/grill-me` architecture review. Ordered by impact and dependency.

---

## Gap 1 — BM25 Keyword Search via Qdrant Sparse Vectors

**Problem:** Current retrieval is vector-only. Misses exact matches: section numbers ("12.3.b"), proper nouns, rare domain terms.

**Approach:** Add sparse vector (BM25) support directly in Qdrant using `fastembed` — avoids running a separate OpenSearch cluster.

### Files to change

| File | Change |
|------|--------|
| `src/services/vector_store.py` | Add `sparse_vectors_config` to collection creation; add sparse vector to each upserted point |
| `src/retrieval/searcher.py` | Add `_bm25_encoder` (fastembed `SparseTextEmbedding`); build sparse query vector; run prefetch query combining dense + sparse; apply RRF fusion on results |
| `requirements.txt` | Add `fastembed>=0.4.0` |

### Key implementation detail

```python
# Collection creation — add alongside existing dense config
sparse_vectors_config={
    "bm25": SparseVectorsConfig(index=SparseIndexParams(on_disk=False))
}

# Upsert — each point gets both vectors
PointStruct(
    id=...,
    vector={"dense": embedding, "bm25": sparse_vector},
    payload={...}
)

# Query — prefetch dense + sparse, fuse with RRF
client.query_points(
    collection_name=collection,
    prefetch=[
        Prefetch(query=dense_vector, using="dense", limit=50),
        Prefetch(query=SparseVector(indices, values), using="bm25", limit=50),
    ],
    query=FusionQuery(fusion=Fusion.RRF),
    limit=top_k,
)
```

### Migration note
Existing collections don't have the sparse vector config. Either drop + recreate (dev) or add a migration script that recreates collections with the new config and re-indexes all documents.

---

## Gap 2 — Re-ranking (Tier-Based)

**Problem:** Retrieved chunks are ranked by vector similarity only — no cross-encoder re-ranking for relevance quality.

**Approach:** Two implementations behind a common interface; selection driven by tenant isolation tier.

### Files to change

| File | Change |
|------|--------|
| `src/retrieval/reranker.py` | New file: `Reranker` ABC + `CohereReranker` (standard/enterprise) + `BGEReranker` (regulated, self-hosted) |
| `src/retrieval/retrieval_service.py` | Inject `Reranker`; call after vector search, before context assembly |
| `src/config.py` | Add `COHERE_API_KEY: str \| None`, `RERANKER_MODEL_URL: str \| None` |
| `requirements.txt` | Add `cohere>=5.0.0` |

### Interface

```python
class Reranker(ABC):
    @abstractmethod
    async def rerank(self, query: str, chunks: list[dict], top_n: int) -> list[dict]: ...

class CohereReranker(Reranker):
    """standard + enterprise tiers — sends data to Cohere API"""

class BGEReranker(Reranker):
    """regulated tier — calls self-hosted BGE endpoint via HTTP"""

def get_reranker(isolation_tier: str) -> Reranker:
    if isolation_tier == "regulated":
        return BGEReranker(url=settings.RERANKER_MODEL_URL)
    return CohereReranker(api_key=settings.COHERE_API_KEY)
```

---

## Gap 3 — Semantic Query Cache

**Problem:** Identical or near-identical queries hit the full pipeline every time — redundant LLM calls, latency, cost.

**Approach:** Per-tenant Qdrant collection (`cache_{tenant_id}`) stores query embeddings + full answers. On each query, check cosine similarity > 0.95 before retrieving.

### Files to change

| File | Change |
|------|--------|
| `src/query/semantic_cache.py` | New file: `SemanticCache` — `get(query_embedding)` + `set(query_embedding, answer, sources)` |
| `src/query/query_pipeline.py` | Check cache before retrieval; populate cache after generation |
| `src/services/vector_store.py` | Add `ensure_cache_collection(tenant_id)` method |

### Key implementation detail

```python
class SemanticCache:
    COLLECTION_PREFIX = "cache_"
    SIMILARITY_THRESHOLD = 0.95
    TTL_SECONDS = 3600  # 1 hour

    async def get(self, tenant_id: str, query_embedding: list[float]) -> CacheHit | None:
        results = client.search(
            collection_name=f"cache_{tenant_id}",
            query_vector=query_embedding,
            limit=1,
            score_threshold=self.SIMILARITY_THRESHOLD,
        )
        if results and not self._is_expired(results[0].payload):
            return CacheHit(answer=results[0].payload["answer"], ...)
        return None

    async def set(self, tenant_id: str, query_embedding: list[float], answer: str, sources: list):
        client.upsert(f"cache_{tenant_id}", points=[
            PointStruct(id=uuid4(), vector=query_embedding,
                        payload={"answer": answer, "sources": sources,
                                 "cached_at": time.time(), "ttl": self.TTL_SECONDS})
        ])
```

---

## Gap 5 — Document Versioning with `alive_from` + Hash-Diff Updates

**Problem:** Re-uploading a document deletes all chunks and re-indexes from scratch even if only metadata changed.

### Sub-gap 5a — Content hash deduplication

**Files:** `src/api/documents.py`, `src/models/document.py`

On upload, compute `SHA-256` of raw bytes. If a document with the same `content_hash` already exists for this tenant → return existing document, skip ingestion entirely.

Add `content_hash: str` column to `documents` table (new Alembic migration).

### Sub-gap 5b — `alive_from` field for time-gated activation

**Files:** `src/models/document.py`, `src/api/documents.py`, `src/retrieval/searcher.py`

Add `alive_from: datetime | None` to `documents` table and as an optional field on the upload request. Retrieval filters `alive_from < NOW()` so future-dated documents don't surface until their activation time.

```python
# Upload request
class DocumentUploadRequest(BaseModel):
    alive_from: datetime | None = None  # defaults to now

# Retrieval filter
must_conditions = [FieldCondition(key="alive_from", range=Range(lte=time.time()))]
```

### Sub-gap 5c — Smart re-index (skip embedding if content unchanged)

When a document is re-uploaded:

1. Compute `SHA-256` of new content
2. Compare with stored `content_hash`
3. **Content identical** → update only metadata (title, alive_from, etc.), skip ingestion entirely
4. **Content changed** → follow the blue-green replacement flow:
   - Identify all existing chunk IDs for `(tenant_id, document_id)`
   - Delete them from Qdrant
   - Re-chunk + re-embed the new content
   - Upsert new chunks with new deterministic IDs
   - Update `content_hash` in PostgreSQL

**Files:** `src/ingestion/tasks.py`, `src/services/vector_store.py` (add `delete_document_chunks(document_id)`), `src/models/document.py`

---

## Gap 6 — Storage Quota Soft Warning

**Problem:** Tenants approaching storage quota get no warning until hard rejection.

**Approach:** After successful upload, if tenant is >80% of storage quota, include `quota_warning` in the response.

### Files to change

| File | Change |
|------|--------|
| `src/api/documents.py` | After document creation, check `used_storage / quota_bytes`; if > 0.8 add `quota_warning` to response |
| `src/schemas/document.py` | Add `quota_warning: str \| None = None` to upload response schema |

```python
# In upload handler, after creating the document record:
usage_pct = tenant.used_storage_bytes / tenant.storage_quota_bytes
if usage_pct >= 0.8:
    response["quota_warning"] = (
        f"Storage {usage_pct:.0%} used. "
        f"{tenant.storage_quota_bytes - tenant.used_storage_bytes} bytes remaining."
    )
```

---

## Gap 7 — Observability: Sentry + RAG Quality Monitoring

**Problem:** No error alerting (crashes go unnoticed); no RAG-specific quality signals (are answers good?).

### Sub-gap 7a — Sentry error tracking

**Files:** `src/main.py`, `requirements.txt`

```python
# requirements.txt
sentry-sdk[fastapi]==2.x.x

# src/main.py — before app creation
import sentry_sdk
if settings.SENTRY_DSN:
    sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.APP_ENV,
                    traces_sample_rate=0.1)
```

Add `SENTRY_DSN: str | None = None` to `src/config.py`. All unhandled exceptions automatically sent to Sentry.

### Sub-gap 7b — RAG quality logging (Arize Phoenix or LangFuse)

Log each query's retrieval and generation quality signals as structured events:

```python
# Emit after each query completes
logger.info("rag_query_complete",
    tenant_id=tenant_id,
    question_length=len(question),
    chunks_retrieved=len(chunks),
    chunks_after_rerank=len(reranked),
    answer_length=len(answer),
    citation_count=len(sources),
    is_cache_hit=cache_hit,
    is_degraded=is_degraded,
    latency_ms=elapsed_ms,
)
```

These structured logs feed into whatever observability backend is configured (Jaeger/Loki/Phoenix).

**Files:** `src/query/query_pipeline.py`

---

## Gap 9 — Cross-Tenant Isolation Test

**Problem:** No automated test verifies that tenant A cannot access tenant B's documents. A missing `WHERE tenant_id = ?` bug is a ship-blocker.

### New file: `scripts/test_isolation.py`

```
Flow:
  1. Create tenant A + upload document A
  2. Create tenant B + upload document B (different content)
  3. Wait for both to index
  4. Query tenant A with tenant B's API key → expect 0 results or 401
  5. Query tenant B with tenant A's API key → expect 0 results or 401
  6. Direct Qdrant collection name check → verify collection names are different
  7. Clean up both tenants
```

Run as part of CI alongside `smoke_test.py`.

---

## Implementation Order

Recommended sequence based on dependencies and impact:

| # | Gap | Effort | Impact | Depends on |
|---|-----|--------|--------|-----------|
| 1 | BM25 sparse vectors | Medium | High (retrieval quality) | — |
| 2 | Re-ranking | Medium | High (retrieval quality) | Gap 1 (deploy together) |
| 5a | Content hash dedup | Small | Medium (cost/perf) | — |
| 5b | `alive_from` field | Small | Medium (feature) | 5a |
| 5c | Smart re-index | Medium | Medium (cost) | 5a, 5b |
| 6 | Quota soft warning | Small | Low (UX) | — |
| 3 | Semantic cache | Medium | High (cost/latency) | Gap 1 (needs embeddings) |
| 7a | Sentry | Small | High (ops) | — |
| 7b | RAG quality logging | Small | Medium (quality signals) | — |
| 9 | Cross-tenant test | Small | High (correctness) | — |

**Suggested batches:**
- **Batch 1** (retrieval quality): Gap 1 + Gap 2
- **Batch 2** (document lifecycle): Gap 5a + 5b + 5c
- **Batch 3** (ops + correctness): Gap 6 + 7a + 7b + 9
- **Batch 4** (caching): Gap 3 (after batch 1, needs stable embeddings)
