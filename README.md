# Multi-Tenant Enterprise RAG Platform

A production-grade Retrieval-Augmented Generation platform built for multi-tenant enterprise use. Designed for legal, financial, and healthcare workloads where strict data isolation, citation accuracy, and operational reliability are non-negotiable.

---

## Architecture

```
Upload              Query
  │                   │
  ▼                   ▼
S3/R2            Auth + Rate Limit
  │                   │
  ▼                   ▼
Celery Worker    Query Rewriter (Haiku)
  │                   │
  ├─ Parse            ▼
  ├─ Chunk       Vector Search (Qdrant)
  ├─ Embed            │
  └─ Index ──────► RRF Fusion
                       │
                       ▼
                  Score-Order Reranker
                       │
                       ▼
                  Context Optimizer
                       │
                       ▼
                  LLM Generation (Claude/GPT)
                       │
                       ▼
                  Citation Validation + SSE
```

Each tenant gets an isolated Qdrant collection, scoped PostgreSQL records, and rate-limited API access. No cross-tenant data leakage is architecturally possible — the collection name is always derived from the authenticated tenant's ID, never from user input.

**Full design rationale:** [`docs/HLD.md`](docs/HLD.md) · [`docs/DESIGN-TRADEOFFS.md`](docs/DESIGN-TRADEOFFS.md)

---

## Stack

| Layer | Technology |
|-------|-----------|
| API | FastAPI + Uvicorn |
| Task queue | Celery + Redis (Upstash) |
| Vector DB | Qdrant Cloud |
| Relational DB | PostgreSQL (Neon) |
| Object storage | Cloudflare R2 |
| Embeddings | OpenAI `text-embedding-3-small` |
| LLM | Claude Sonnet (primary) · GPT-4o-mini (fallback) |
| Tracing | OpenTelemetry |
| Auth | SHA-256 hashed API keys, Bearer token |

---

## Quickstart (local)

### Prerequisites

- Python 3.12+
- A running Celery worker (see below)
- API keys: OpenAI (required), Anthropic (optional)
- Managed services: Neon, Upstash Redis, Qdrant Cloud, Cloudflare R2 — or set `DATABASE_URL`/`REDIS_URL`/`QDRANT_HOST` to local equivalents

### Setup

```bash
git clone <repo>
cd project-rag

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # fill in API keys and connection strings
alembic upgrade head   # run DB migrations
```

### Run

```bash
# Start API server + Celery worker in a tmux session
./scripts/serve.sh

# With Cloudflare Tunnel (public HTTPS URL)
./scripts/serve.sh --tunnel
```

Or manually:

```bash
uvicorn src.main:app --host 0.0.0.0 --port 8000
celery -A src.celery_app worker --pool=solo --queues=ingestion --loglevel=info
```

### Verify

```bash
curl http://localhost:8000/health
```

```json
{
  "status": "ok",
  "postgres": "ok",
  "redis": "ok",
  "qdrant": "ok",
  "storage": "ok"
}
```

---

## API

### 1. Create a tenant

```bash
curl -X POST http://localhost:8000/api/v1/tenants \
  -H 'Content-Type: application/json' \
  -d '{"name": "Acme Legal"}'
```

```json
{ "id": "550e8400-...", "name": "Acme Legal" }
```

### 2. Generate an API key

```bash
curl -X POST http://localhost:8000/api/v1/tenants/550e8400-.../api-keys \
  -H 'Content-Type: application/json' \
  -d '{"name": "prod-key"}'
```

```json
{ "raw_key": "rag_live_Kxxxxxxxxxxxxxxxxxx" }
```

The raw key is shown once. It is stored as a SHA-256 hash — not recoverable later.

### 3. Upload a document

```bash
curl -X POST http://localhost:8000/api/v1/documents \
  -H 'Authorization: Bearer rag_live_Kxxxxxxxxxxxxxxxxxx' \
  -F 'file=@contract.pdf'
```

```json
{ "id": "a1b2c3...", "status": "processing", "chunk_count": null }
```

Returns `202 Accepted`. Ingestion runs asynchronously via Celery.

### 4. Check ingestion status

```bash
curl http://localhost:8000/api/v1/documents/a1b2c3... \
  -H 'Authorization: Bearer rag_live_Kxxxxxxxxxxxxxxxxxx'
```

```json
{ "id": "a1b2c3...", "status": "active", "chunk_count": 24 }
```

### 5. Query

```bash
curl -X POST http://localhost:8000/api/v1/query \
  -H 'Authorization: Bearer rag_live_Kxxxxxxxxxxxxxxxxxx' \
  -H 'Content-Type: application/json' \
  -d '{"question": "What is the liability cap?"}'
```

```json
{
  "answer": "The liability cap is limited to fees paid in the 12 months preceding the claim [SRC_1].",
  "sources": [
    {
      "document_id": "a1b2c3...",
      "filename": "contract.pdf",
      "page_numbers": [7],
      "section_title": "4. Limitation of Liability",
      "score": 0.91
    }
  ],
  "conversation_id": "conv_xyz...",
  "is_degraded": false
}
```

### 6. Streaming query (SSE)

```bash
curl -N -X POST http://localhost:8000/api/v1/query/stream \
  -H 'Authorization: Bearer rag_live_Kxxxxxxxxxxxxxxxxxx' \
  -H 'Content-Type: application/json' \
  -d '{"question": "Summarize the payment terms"}'
```

Events: `{"type": "chunk", "content": "..."}` · `{"type": "sources", "sources": [...]}` · `{"type": "done", ...}`

---

## Supported file types

`.pdf` · `.docx` · `.doc` · `.txt` · `.md` · `.html` · `.htm` · `.pptx` · `.xlsx` · `.csv`

---

## Key design decisions

- **Collection-per-tenant isolation** — Qdrant collection name is derived from `tenant_id`, never user input. SQL queries always include `WHERE tenant_id = ?`.
- **Structure-aware chunking** — Unstructured.io typed elements (Title, NarrativeText, Table) drive chunk boundaries. Each chunk gets a contextual header: `[Document: MSA | Section: 4. Liability | Page: 7]`.
- **Content-hash deduplication** — SHA-256 of raw bytes on upload; re-uploading identical content returns the existing document without re-indexing.
- **Circuit breaker on embedding provider** — 5 failures → circuit opens → vector search falls back to score-order results; `is_degraded: true` surfaces in the response.
- **Exact-match query cache** — Redis, SHA-256 key, 1h TTL. Repeated identical questions skip the full pipeline.
- **Conversation memory** — Sliding window (last 5 turns) stored in Redis; full audit log in PostgreSQL.

---

## Smoke test

```bash
python scripts/smoke_test.py
# With query (requires ANTHROPIC_API_KEY or OPENAI_API_KEY):
python scripts/smoke_test.py
```

---

## Environment variables

| Variable | Description |
|----------|-------------|
| `DATABASE_URL` | Async PostgreSQL URL (`postgresql+asyncpg://...`) |
| `DATABASE_URL_SYNC` | Sync URL for Alembic migrations |
| `REDIS_URL` | Redis URL (`redis://` or `rediss://` for TLS) |
| `QDRANT_HOST` | Qdrant host (URL with protocol for Qdrant Cloud) |
| `QDRANT_API_KEY` | Qdrant Cloud API key |
| `S3_ENDPOINT_URL` | S3-compatible endpoint (Cloudflare R2, MinIO, AWS) |
| `S3_ACCESS_KEY` | S3 access key |
| `S3_SECRET_KEY` | S3 secret key |
| `S3_BUCKET_NAME` | Bucket name |
| `OPENAI_API_KEY` | OpenAI key (embeddings + optional generation) |
| `ANTHROPIC_API_KEY` | Anthropic key (generation, optional) |
| `SENTRY_DSN` | Sentry DSN for error tracking (optional) |
| `APP_ENV` | `development` or `production` |

---

## Docs

- [`docs/HLD.md`](docs/HLD.md) — full architecture design with trade-off analysis
- [`docs/DESIGN-TRADEOFFS.md`](docs/DESIGN-TRADEOFFS.md) — decision log for every major component choice
- [`docs/roadmap.md`](docs/roadmap.md) — planned enhancements (BM25, re-ranking, semantic cache, observability)
