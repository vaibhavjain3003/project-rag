# Implementation Plan: Pragmatic Build Strategy

## Philosophy

The **HLD.md** and **DESIGN-TRADEOFFS.md** describe the production-grade target architecture. This document defines what we **actually build** vs what we **leave as a well-defined placeholder**. The goal: a working system that demonstrates production thinking without over-engineering for an assignment.

**Key principle:** Every placeholder has a clean interface/abstraction so it's obvious where the production upgrade would slot in.

---

## Stack Simplifications

| Component | Production Target | Assignment Build | Why Simplified |
|-----------|------------------|-----------------|----------------|
| **Orchestration** | Temporal | Celery + Redis | Temporal is heavy to set up. Celery gives us async with retry/DLQ in 10 lines. |
| **BM25 Search** | OpenSearch (managed) | Skip (vector-only search) | Another service to run. Vector search alone is sufficient for demo. Placeholder interface ready. |
| **Hybrid Retrieval** | Qdrant vectors + OpenSearch BM25 + RRF | Qdrant vector search only | Single data store. Hybrid is a config flag that can be enabled later. |
| **Re-ranker** | BGE-reranker on GPU | Placeholder (pass-through) | Needs GPU infra. Interface defined, returns results unchanged. |
| **Query Rewriting** | Adaptive (HyDE / decomposition / multi-query) | Simple LLM rewrite (single call) | Full adaptive pipeline is complex. One rewrite call shows the concept. |
| **Conversation Memory** | Hybrid (entity store + summary + sliding window) | Sliding window (last 5 turns in Redis) | Simplest approach that still works. |
| **Semantic Caching** | 3-layer hierarchical cache | Skip (no caching) | Adds complexity with minimal demo value. |
| **OCR** | Tesseract + Textract (tiered) | Tesseract only (best-effort) | Textract needs AWS credentials and costs money. |
| **LlamaParse** | Fallback for complex PDFs | Skip | Paid API. Unstructured.io handles most cases. |
| **Embedding Model** | Voyage AI (per-tenant configurable) | OpenAI text-embedding-3-small | Cheapest, simplest API. Provider abstraction still supports swapping. |
| **LLM** | Multi-model (Haiku/Sonnet/Opus routing) | Single model: Claude Sonnet 4 (or GPT-4o-mini for cost) | Multi-model routing is config, not code. Use one model. |
| **Message Queue** | Apache Kafka | Redis (via Celery) | Kafka is heavy. Redis handles our demo scale fine. |
| **Cost Tracking** | Kafka events -> aggregation -> billing table | Simple counter in PostgreSQL | Full event streaming is overkill for demo. |
| **Versioning** | Blue-green with grace period | Simple overwrite (re-index on update) | Blue-green adds significant complexity for marginal demo value. |
| **Incremental Re-indexing** | Config version tracking + selective re-processing | Skip (manual re-index all) | Nice-to-have, not demo-critical. |
| **Rate Limiting** | Token bucket in Redis (Lua script) | Simple Redis counter (fixed window) | Shows the concept. Token bucket is an optimization. |
| **Circuit Breaker** | Full circuit breaker pattern | Simple try/except with 3 retries | Shows resilience thinking. Full pattern is a library away. |
| **Infra** | Kubernetes + Terraform + ArgoCD | Docker Compose (local) + single cloud VM deploy | K8s is for scale, not demo. |
| **Observability** | OTel + Prometheus + Grafana + LangFuse | Structured logging + basic /health and /metrics endpoints | Full stack takes a day to set up. Logging + health checks show the intent. |

---

## What We Actually Build (Ordered)

### Phase 1: Foundation (~3-4 hours)
```
project-rag/
├── docker-compose.yml          # PostgreSQL, Redis, Qdrant, MinIO
├── src/
│   ├── main.py                 # FastAPI app entry point
│   ├── config.py               # Settings (Pydantic BaseSettings)
│   ├── database.py             # SQLAlchemy async engine + session
│   ├── models/                 # SQLAlchemy ORM models
│   │   ├── tenant.py           # Tenant, TenantConfig
│   │   ├── document.py         # Document, DocumentVersion
│   │   ├── api_key.py          # APIKey (hashed)
│   │   └── __init__.py
│   ├── api/
│   │   ├── deps.py             # Dependency injection (get_db, get_tenant_context)
│   │   ├── auth.py             # API key validation middleware
│   │   ├── tenants.py          # CRUD: create/get tenant
│   │   ├── documents.py        # Upload, list, get status
│   │   ├── query.py            # RAG query endpoint
│   │   └── health.py           # Health check + basic metrics
│   ├── core/
│   │   ├── tenant_context.py   # TenantContext dataclass + middleware
│   │   └── rate_limiter.py     # Simple Redis fixed-window rate limiter
│   ├── services/
│   │   ├── embedding.py        # EmbeddingProvider ABC + OpenAI impl
│   │   ├── vector_store.py     # VectorStoreService (Qdrant wrapper with tenant isolation)
│   │   ├── llm.py              # LLMProvider ABC + Claude/OpenAI impl
│   │   ├── reranker.py         # RerankerService ABC + PassThrough impl (PLACEHOLDER)
│   │   └── storage.py          # ObjectStorage (S3/MinIO wrapper)
│   ├── ingestion/
│   │   ├── tasks.py            # Celery tasks: ingest_document
│   │   ├── parser.py           # DocumentParser (Unstructured.io)
│   │   ├── chunker.py          # StructureAwareChunker (contextual headers)
│   │   └── pipeline.py         # Orchestrates: parse -> chunk -> embed -> index
│   ├── retrieval/
│   │   ├── retriever.py        # HybridRetriever (vector-only for now, interface for BM25)
│   │   ├── query_rewriter.py   # QueryRewriter ABC + SimpleLLMRewriter
│   │   └── context_builder.py  # ContextBuilder (token budgeting, citation labels)
│   ├── generation/
│   │   ├── generator.py        # AnswerGenerator (LLM call with citations)
│   │   └── citation.py         # CitationValidator (post-generation check)
│   └── memory/
│       └── conversation.py     # SlidingWindowMemory (Redis, last 5 turns)
├── alembic/                    # Database migrations
├── tests/
├── requirements.txt
├── Dockerfile
└── README.md
```

**Acceptance Criteria:**

- [ ] `docker compose up` starts PostgreSQL, Redis, Qdrant, and MinIO without errors. All containers healthy within 30 seconds.
- [ ] `GET /health` returns `200 OK` with per-dependency status: `{"postgres": "ok", "redis": "ok", "qdrant": "ok", "minio": "ok"}`. If any dependency is down, it returns `503` with the failing component.
- [ ] FastAPI app starts on port 8000. Swagger UI accessible at `/docs`.
- [ ] Alembic migration runs successfully (`alembic upgrade head`) and creates all tables: `tenants`, `documents`, `document_versions`, `api_keys`.
- [ ] `POST /api/v1/tenants` with `{"name": "Acme Legal"}` returns `201` with a `tenant_id` (UUID). Calling it again with the same name creates a separate tenant (names are not unique identifiers).
- [ ] `POST /api/v1/tenants/{id}/api-keys` returns a raw API key (shown once) prefixed `rag_live_`. The key is stored as a SHA-256 hash in PostgreSQL -- the raw key is not recoverable from the DB.
- [ ] Requests to any `/api/v1/documents` or `/api/v1/query` endpoint without a valid `Authorization: Bearer <api_key>` header return `401 Unauthorized`.
- [ ] Requests with a valid API key have a `TenantContext` object available in the request, containing `tenant_id`, `user_id`, and tenant config.
- [ ] Pydantic `Settings` class loads config from environment variables and `.env` file. Missing required vars (e.g., `OPENAI_API_KEY`) fail fast at startup with a clear error.

---

### Phase 2: Document Ingestion (~4-5 hours)
1. **Upload endpoint** -- Accept file, compute SHA-256, store in MinIO, create PG record, dispatch Celery task
2. **Document parser** -- Unstructured.io partitioning (PDF, DOCX, HTML, text)
3. **Chunker** -- Structure-aware with contextual headers. 512 token target, 50 token overlap
4. **Embedding** -- OpenAI text-embedding-3-small via abstraction layer
5. **Vector indexing** -- Qdrant upsert with tenant collection isolation, deterministic chunk IDs
6. **Celery pipeline** -- parse -> chunk -> embed -> index. 3 retries with exponential backoff. Failed = DLQ status in PG

**Acceptance Criteria:**

- [ ] `POST /api/v1/documents` accepts a multipart file upload (PDF, DOCX, HTML, or TXT). Returns `202 Accepted` with `{"document_id": "<uuid>", "status": "processing"}` within 500ms (file is NOT processed synchronously).
- [ ] The raw uploaded file is stored in MinIO at path `{tenant_id}/raw/{document_id}/{filename}`. Verified via MinIO console or `mc ls`.
- [ ] A document record is created in PostgreSQL with `status = 'processing'` and `content_hash` (SHA-256 of raw file bytes).
- [ ] **Idempotency:** Uploading the exact same file (same bytes) for the same tenant returns `409 Conflict` with the existing `document_id`. No duplicate processing occurs.
- [ ] A Celery background task picks up the job and processes the document through the full pipeline: parse -> chunk -> embed -> index.
- [ ] **Parsing:** Unstructured.io extracts text from a PDF with headings, paragraphs, and tables. The parser returns typed elements (`Title`, `NarrativeText`, `Table`, `ListItem`).
- [ ] **Chunking:** The chunker produces chunks of ~512 tokens. Each chunk has a contextual header prepended: `[Document: <filename> | Section: <heading> | Page: <N>]`. Tables are never split across chunks.
- [ ] **Embedding:** Each chunk is embedded via OpenAI `text-embedding-3-small`. The `EmbeddingProvider` ABC allows swapping to a different provider by implementing the interface.
- [ ] **Vector indexing:** Chunks are upserted into Qdrant in a collection named `tenant_{tenant_id}`. Each point has a deterministic ID derived from `document_id + chunk_index` (uploading the same document version twice does not create duplicate vectors).
- [ ] Each Qdrant point's payload includes: `tenant_id`, `document_id`, `chunk_index`, `text`, `page_numbers`, `section_hierarchy`, `token_count`.
- [ ] After successful indexing, the document's status in PostgreSQL is updated to `'active'`. `GET /api/v1/documents/{id}` returns `{"status": "active", "chunk_count": N}`.
- [ ] **Failure handling:** If embedding API fails, the Celery task retries up to 3 times with exponential backoff (1s, 2s, 4s). After all retries exhausted, the document status is set to `'failed'` with an `error_message` in PostgreSQL.
- [ ] `GET /api/v1/documents` lists all documents for the authenticated tenant with their current status (`processing`, `active`, `failed`). Documents from other tenants are never returned.
- [ ] A 5-page text PDF completes ingestion (upload to `active` status) in under 60 seconds.

---

### Phase 3: RAG Query Pipeline (~4-5 hours)
7. **Query endpoint** -- Accept question + optional filters, return answer with citations
8. **Query rewriter** -- Simple LLM call to rephrase (placeholder for full adaptive pipeline)
9. **Vector retrieval** -- Qdrant search with tenant collection, metadata filtering, top-20
10. **Re-ranker** -- PassThrough implementation (returns results unchanged). Interface ready for BGE.
11. **Context builder** -- Token budget (8K default), citation labeling `[SRC_N]`, chunk ordering
12. **Answer generation** -- LLM call with structured citation instructions, streaming SSE
13. **Citation validation** -- Verify each citation references a real chunk

**Acceptance Criteria:**

- [ ] `POST /api/v1/query` with `{"question": "What is the refund policy?"}` returns a JSON response with `{"answer": "...", "citations": [...], "chunks_used": N}`.
- [ ] The answer is grounded in the tenant's documents. Asking about content that doesn't exist in the tenant's corpus returns an answer like "I could not find information about this in the available documents" (no hallucination).
- [ ] **Citations:** Each citation in the response includes `source_id`, `document_name`, `page_numbers`, and a `supporting_quote` extracted from the source chunk. Citations are numbered `[1]`, `[2]`, etc. inline in the answer text.
- [ ] **Citation validation:** Every citation in the response maps to a real chunk that was in the LLM context. No hallucinated citation IDs (e.g., referencing `[SRC_5]` when only 3 chunks were provided).
- [ ] **Streaming:** `POST /api/v1/query/stream` returns an SSE (Server-Sent Events) stream. The first token appears within 2 seconds. Tokens stream incrementally. The final event contains the full `citations` array.
- [ ] **Metadata filtering:** `POST /api/v1/query` accepts optional `filters: {"category": "contract"}` which are applied as Qdrant payload filters before vector search. Only chunks matching the filter are returned.
- [ ] **Query rewriting:** The `QueryRewriter` interface is defined as an ABC. `SimpleLLMRewriter` is implemented and makes one LLM call to rephrase the query (e.g., resolving pronouns from conversation context). The rewriter can be replaced by swapping the implementation in config.
- [ ] **Re-ranker placeholder:** The `RerankerService` ABC is defined. `PassThroughReranker` returns chunks in their original retrieval order. A `# TODO: Replace with BGEReranker for production` comment is present.
- [ ] **Context builder:** The context builder fits chunks into an 8K token budget. If retrieved chunks exceed the budget, lower-ranked chunks are dropped. Chunks are labeled `[SRC_1]`, `[SRC_2]`, etc. for the LLM to reference.
- [ ] **Conversation support:** `POST /api/v1/conversations` creates a conversation. `POST /api/v1/conversations/{id}/query` queries within that conversation's context. The second query in a conversation can reference the first (e.g., "What about the late fee?" after asking about payment terms should resolve correctly using the sliding window history).
- [ ] **Conversation memory:** Last 5 turns are stored in Redis and included in the LLM prompt. `ConversationMemory` ABC is defined with `SlidingWindowMemory` implementation.
- [ ] Query latency for a tenant with <1000 documents is under 5 seconds end-to-end (excluding LLM generation time, which depends on the provider).

---

### Phase 4: Multi-Tenancy & Auth (~2-3 hours)
14. **API key auth** -- SHA-256 hashed keys, lookup middleware, TenantContext injection
15. **Tenant isolation** -- Collection-per-tenant in Qdrant, tenant_id filtering everywhere
16. **Tenant config** -- JSONB in PG, Pydantic validation, configurable model/chunking preferences
17. **Rate limiting** -- Simple Redis counter (X requests per minute per tenant)
18. **Quotas** -- Document count + storage tracking in PG

**Acceptance Criteria:**

- [ ] **Tenant isolation (critical):** Create Tenant A and Tenant B. Upload documents to Tenant A. Query as Tenant B. Result: zero chunks returned, answer states no relevant documents found. This is the single most important test.
- [ ] **Tenant isolation in Qdrant:** Each tenant's vectors are in a separate Qdrant collection (`tenant_{tenant_id}`). There is no code path where a search can cross collection boundaries. The `VectorStoreService` derives the collection name from the authenticated `tenant_id`, never from user input.
- [ ] **Tenant isolation in PostgreSQL:** All document queries include a `WHERE tenant_id = ?` clause. Listing documents as Tenant A never returns Tenant B's documents.
- [ ] **API key scoping:** An API key belongs to exactly one tenant. Using Tenant A's API key authenticates as Tenant A. There is no way to access Tenant B's data with Tenant A's key.
- [ ] **Tenant config:** `PATCH /api/v1/tenants/{id}/config` accepts a JSON body like `{"llm_model": "gpt-4o-mini", "chunk_size": 1024}`. Config is stored as JSONB in PostgreSQL and validated against a Pydantic model. Invalid config (e.g., `chunk_size: -1`) returns `422`.
- [ ] **Rate limiting:** After exceeding the configured limit (e.g., 60 requests/minute), subsequent requests return `429 Too Many Requests` with `Retry-After` and `X-RateLimit-Remaining` headers. Requests from other tenants are not affected (per-tenant isolation).
- [ ] **Quotas:** Tenants have a configurable `max_documents` quota (default: 10,000). Uploading beyond the quota returns `403 Forbidden` with `{"detail": "Document quota exceeded. Limit: 10000, Current: 10000"}`. Storage usage (total bytes) is tracked per tenant.
- [ ] **Multiple API keys per tenant:** A tenant can have multiple API keys. Revoking one key (`DELETE /api/v1/tenants/{id}/api-keys/{key_id}`) does not affect other keys. Revoked keys return `401` immediately.

---

### Phase 5: Polish & Deploy (~3-4 hours)
19. **README** -- Setup instructions, architecture overview, API docs
20. **Docker Compose** -- Full local stack (PG, Redis, Qdrant, MinIO, API, Worker)
21. **Basic error handling** -- Retry on embedding failures, proper HTTP error responses
22. **Structured logging** -- JSON logs with tenant_id, request_id, latency
23. **Health endpoint** -- /health checks all dependencies, /metrics returns basic counters
24. **Deploy** -- Single VM with Docker Compose (Railway / Render / EC2)
25. **Seed data** -- Script to create a demo tenant and upload sample documents

**Acceptance Criteria:**

- [ ] **One-command startup:** A reviewer clones the repo, runs `cp .env.example .env` (fills in API keys), runs `docker compose up`, and the entire system is operational. No additional manual setup steps.
- [ ] **README completeness:** README includes: (a) architecture overview with diagram link, (b) prerequisites (Docker, API keys), (c) setup instructions (3 commands max), (d) API usage examples with `curl`, (e) link to HLD and design tradeoffs docs.
- [ ] **Seed script:** `python scripts/seed.py` creates a demo tenant, generates an API key, uploads 3-5 sample documents (bundled in `data/samples/`), and prints the API key + curl commands to try. A reviewer can test the full flow within 2 minutes of startup.
- [ ] **Error responses are consistent:** All error responses follow the format `{"detail": "Human-readable message", "error_code": "MACHINE_READABLE_CODE"}`. No raw Python tracebacks in responses. HTTP status codes are correct (400 for bad input, 401 for auth, 403 for quota/permission, 404 for not found, 409 for duplicate, 429 for rate limit, 500 for internal).
- [ ] **Structured logging:** Every log line is JSON with fields: `timestamp`, `level`, `message`, `request_id` (UUID per request), `tenant_id` (if authenticated), `latency_ms` (for completed requests). Logs from the Celery worker include `task_id` and `document_id`.
- [ ] **Health endpoint:** `GET /health` checks connectivity to PostgreSQL, Redis, Qdrant, and MinIO. Returns `200` with all-green status or `503` with the failing component(s) named. Response time is under 500ms.
- [ ] **Metrics endpoint:** `GET /metrics` returns basic counters: `total_documents_ingested`, `total_queries_processed`, `active_tenants`, `failed_ingestions`. These are simple PG counts, not Prometheus format.
- [ ] **Deployed and accessible:** The system is deployed to a public URL (Railway, Render, or EC2). The reviewer can hit `GET /health` and `POST /api/v1/query` from their machine. The seed data is pre-loaded so queries work immediately.
- [ ] **Dockerfile builds cleanly:** `docker build -t rag-platform .` completes without errors. The image size is under 2GB. Multi-stage build separates build deps from runtime.
- [ ] **No secrets in code:** API keys, database passwords, and provider credentials are loaded from environment variables / `.env` file. `.env` is in `.gitignore`. `.env.example` documents all required variables with placeholder values.
- [ ] **DELETE cleanup:** `DELETE /api/v1/documents/{id}` removes the document record from PostgreSQL, deletes vectors from Qdrant, and deletes the raw file from MinIO. Subsequent queries no longer return chunks from the deleted document.

**Total estimated effort: ~16-20 hours**

---

## Placeholder Interfaces (Production-Ready Extension Points)

Each placeholder has a clean abstract interface. To upgrade to production, you implement the interface -- no refactoring needed.

### Re-ranker
```python
class RerankerService(ABC):
    @abstractmethod
    async def rerank(self, query: str, chunks: list[Chunk], top_k: int) -> list[Chunk]:
        """Re-rank chunks by relevance to query."""
        pass

class PassThroughReranker(RerankerService):
    """Placeholder: returns chunks unchanged. Swap with BGEReranker for production."""
    async def rerank(self, query: str, chunks: list[Chunk], top_k: int) -> list[Chunk]:
        return chunks[:top_k]

# Production upgrade:
class BGEReranker(RerankerService):
    """Uses BAAI/bge-reranker-v2-m3 cross-encoder model."""
    async def rerank(self, query: str, chunks, top_k):
        scores = await self.model.score([(query, c.text) for c in chunks])
        ranked = sorted(zip(chunks, scores), key=lambda x: x[1], reverse=True)
        return [c for c, s in ranked[:top_k]]
```

### Hybrid Retrieval
```python
class RetrieverService(ABC):
    @abstractmethod
    async def retrieve(self, tenant_id: str, query: str, top_k: int, filters: dict) -> list[Chunk]:
        pass

class VectorRetriever(RetrieverService):
    """Current: vector-only search via Qdrant."""
    pass

# Production upgrade:
class HybridRetriever(RetrieverService):
    """Combines VectorRetriever + BM25Retriever via RRF fusion."""
    pass
```

### Query Rewriting
```python
class QueryRewriter(ABC):
    @abstractmethod
    async def rewrite(self, query: str, conversation_history: list) -> list[str]:
        pass

class SimpleLLMRewriter(QueryRewriter):
    """Current: single LLM call to clarify the query."""
    async def rewrite(self, query, history) -> list[str]:
        rewritten = await self.llm.rewrite(query, history[-5:])
        return [rewritten]

# Production upgrade:
class AdaptiveRewriter(QueryRewriter):
    """Classifies query type, applies HyDE/decomposition/multi-query accordingly."""
    pass
```

### Conversation Memory
```python
class ConversationMemory(ABC):
    @abstractmethod
    async def get_context(self, conversation_id: str) -> dict:
        pass
    @abstractmethod
    async def save_turn(self, conversation_id: str, role: str, content: str):
        pass

class SlidingWindowMemory(ConversationMemory):
    """Current: last 5 turns in Redis."""
    pass

# Production upgrade:
class HybridMemory(ConversationMemory):
    """Entity store + summary + sliding window."""
    pass
```

### Caching
```python
class QueryCache(ABC):
    @abstractmethod
    async def get(self, tenant_id: str, query: str) -> Optional[CachedAnswer]:
        pass
    @abstractmethod
    async def set(self, tenant_id: str, query: str, answer: Answer):
        pass

class NoOpCache(QueryCache):
    """Current: no caching. Always returns None."""
    async def get(self, tenant_id, query): return None
    async def set(self, tenant_id, query, answer): pass

# Production upgrade:
class SemanticCache(QueryCache):
    """Embedding-similarity based cache with TTL and invalidation."""
    pass
```

---

## What Impresses in an Assignment Review

1. **The docs (HLD + Design Tradeoffs)** -- Show you understand production architecture even if you built a simpler version. Reviewers read these first.
2. **Clean abstractions** -- Every placeholder has an interface. Shows you designed for extensibility.
3. **Tenant isolation actually works** -- Upload docs as Tenant A, query as Tenant B, get nothing. This is testable and impressive.
4. **Chunking quality** -- Structure-aware chunking with contextual headers is a differentiator. Most assignments use fixed-size chunks.
5. **Citation support** -- Answers trace back to specific documents and pages. Non-trivial to implement well.
6. **Idempotent ingestion** -- Upload the same file twice, no duplicates. Shows distributed systems awareness.
7. **Docker Compose runs the whole thing** -- `docker compose up` and the reviewer can test immediately.
8. **Streaming responses** -- SSE streaming of LLM output feels polished.
9. **Structured logging** -- Shows ops awareness even without full observability stack.

---

## API Surface (What the Reviewer Tests)

```
# Tenant Management
POST   /api/v1/tenants                    # Create tenant
GET    /api/v1/tenants/{id}               # Get tenant info
POST   /api/v1/tenants/{id}/api-keys      # Generate API key

# Document Ingestion
POST   /api/v1/documents                  # Upload document (multipart)
GET    /api/v1/documents                  # List documents (with status)
GET    /api/v1/documents/{id}             # Get document details + status
DELETE /api/v1/documents/{id}             # Delete document + vectors

# RAG Query
POST   /api/v1/query                     # Ask a question (returns answer + citations)
POST   /api/v1/query/stream              # Streaming version (SSE)

# Conversations
POST   /api/v1/conversations              # Start conversation
POST   /api/v1/conversations/{id}/query   # Query within conversation context

# System
GET    /health                            # Health check (all dependencies)
GET    /metrics                           # Basic usage counters
```
