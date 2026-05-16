# Deployment Plan: Fly.io (Free Tier)

## Goal

Host the platform publicly at zero cost using Fly.io's free allowance (3 shared VMs, always-on) and free-tier managed services for every dependency.

---

## External Service Setup

| Service | Provider | Free Tier | Notes |
|---------|----------|-----------|-------|
| PostgreSQL | **Neon.tech** | 0.5 GB, no expiry, serverless PG | Preferred over Render (expires in 30 days) |
| Redis | **Upstash** | 10K commands/day, 256 MB | Create Redis database, copy `rediss://` URL |
| Vector DB | **Qdrant Cloud** | 1 cluster, 1 GB RAM | Create free cluster, copy host + API key |
| Object Storage | **Cloudflare R2** | 10 GB/mo free, no egress | Create bucket `rag-documents`, generate R2 API token |
| API service | **Fly.io** app `rag-platform-api` | shared-cpu-1x, 256 MB, always-on | Exposes port 8000 |
| Worker service | **Fly.io** app `rag-platform-worker` | shared-cpu-1x, 256 MB, always-on | Background, no port |

**Setup order:** Neon → Upstash → Qdrant Cloud → Cloudflare R2 → then Fly.io (needs all URLs first).

---

## RAM Constraint & Local Celery Fallback

Fly.io free VMs have **256 MB RAM**. This is fine for:
- FastAPI (API service) — ~80 MB idle
- Celery worker processing **small/text documents** — ~150 MB

But **NOT fine for large/scanned PDFs** — `unstructured` can spike to 500 MB+ during parsing.

**Solution:** Run the worker locally for heavy documents. It connects to the same Upstash Redis queue:

```bash
# In a terminal on your local machine:
REDIS_URL=rediss://<upstash-url> \
DATABASE_URL=postgresql+asyncpg://<neon-url> \
DATABASE_URL_SYNC=postgresql://<neon-url> \
QDRANT_HOST=<id>.qdrant.io \
QDRANT_API_KEY=<key> \
S3_ENDPOINT_URL=https://<id>.r2.cloudflarestorage.com \
S3_ACCESS_KEY=<key> \
S3_SECRET_KEY=<secret> \
S3_BUCKET_NAME=rag-documents \
OPENAI_API_KEY=<key> \
celery -A src.celery_app worker --pool=solo --queues=ingestion --loglevel=info
```

Or add all these to your `.env` and run:
```bash
celery -A src.celery_app worker --pool=solo --queues=ingestion --loglevel=info
```

The cloud API submits tasks to Upstash Redis → your local worker picks them up → indexes into Qdrant Cloud. No code change needed; it's just pointing at the same queue.

---

## Code Changes (Already Done)

| File | Change |
|------|--------|
| `alembic/env.py` | Reads `DATABASE_URL_SYNC` from env, overrides hardcoded `alembic.ini` |
| `entrypoint.sh` | Runs `alembic upgrade head` then `exec "$@"` on startup |
| `Dockerfile` | `ENTRYPOINT ["./entrypoint.sh"]`, keeps `CMD` as uvicorn |
| `src/config.py` | Added `qdrant_api_key: str \| None = None` |
| `src/services/vector_store.py` | Passes `api_key` to `QdrantClient` |
| `fly.toml` | Fly.io config for API service |
| `fly.worker.toml` | Fly.io config for Celery worker |

---

## Deployment Steps

### 1. Install Fly CLI

```bash
# macOS
brew install flyctl

# or
curl -L https://fly.io/install.sh | sh
```

### 2. Login and create two apps

```bash
fly auth login

fly apps create rag-platform-api
fly apps create rag-platform-worker
```

### 3. Set secrets on both apps

```bash
# API secrets
fly secrets set \
  DATABASE_URL="postgresql+asyncpg://<neon-pooler-url>" \
  DATABASE_URL_SYNC="postgresql://<neon-pooler-url>" \
  REDIS_URL="rediss://<upstash-url>" \
  QDRANT_HOST="<id>.qdrant.io" \
  QDRANT_PORT="6333" \
  QDRANT_API_KEY="<qdrant-api-key>" \
  S3_ENDPOINT_URL="https://<account-id>.r2.cloudflarestorage.com" \
  S3_ACCESS_KEY="<r2-access-key>" \
  S3_SECRET_KEY="<r2-secret-key>" \
  S3_BUCKET_NAME="rag-documents" \
  OPENAI_API_KEY="<openai-key>" \
  --app rag-platform-api

# Worker secrets (same values)
fly secrets set \
  DATABASE_URL="postgresql+asyncpg://<neon-pooler-url>" \
  DATABASE_URL_SYNC="postgresql://<neon-pooler-url>" \
  REDIS_URL="rediss://<upstash-url>" \
  QDRANT_HOST="<id>.qdrant.io" \
  QDRANT_PORT="6333" \
  QDRANT_API_KEY="<qdrant-api-key>" \
  S3_ENDPOINT_URL="https://<account-id>.r2.cloudflarestorage.com" \
  S3_ACCESS_KEY="<r2-access-key>" \
  S3_SECRET_KEY="<r2-secret-key>" \
  S3_BUCKET_NAME="rag-documents" \
  OPENAI_API_KEY="<openai-key>" \
  --app rag-platform-worker

### 4. Deploy API

```bash
fly deploy --config fly.toml
```

Watch logs — should see:
```
Running database migrations...
Alembic: Running upgrade ...
Migrations complete.
INFO: Uvicorn running on http://0.0.0.0:8000
```

### 5. Deploy worker

```bash
fly deploy --config fly.worker.toml
```

Watch logs — should see:
```
Running database migrations...
Migrations complete.
celery@<hostname> ready.
```

---

## Verification

```bash
# Get your API URL
fly status --app rag-platform-api

# Health check
curl https://rag-platform-api.fly.dev/health

# Fast smoke test (no LLM calls, no embedding cost)
BASE_URL=https://rag-platform-api.fly.dev SKIP_QUERY=1 python scripts/smoke_test.py

# Full smoke test
BASE_URL=https://rag-platform-api.fly.dev python scripts/smoke_test.py
```

---

## Env Var Reference

| Variable | Where to get it |
|----------|----------------|
| `DATABASE_URL` | Neon → Project → Connection string (pooled, change `postgresql://` to `postgresql+asyncpg://`) |
| `DATABASE_URL_SYNC` | Neon → Project → Connection string (pooled, keep `postgresql://`) |
| `REDIS_URL` | Upstash → Redis → Connect → copy `rediss://...` URL |
| `QDRANT_HOST` | Qdrant Cloud → Cluster → URL (e.g. `abc123.us-east4-0.gcp.cloud.qdrant.io`) |
| `QDRANT_PORT` | `6333` |
| `QDRANT_API_KEY` | Qdrant Cloud → Cluster → API Keys → Create |
| `S3_ENDPOINT_URL` | Cloudflare → R2 → Manage R2 API Tokens → `https://<account-id>.r2.cloudflarestorage.com` |
| `S3_ACCESS_KEY` | Cloudflare R2 API Token → Access Key ID |
| `S3_SECRET_KEY` | Cloudflare R2 API Token → Secret Access Key |
| `S3_BUCKET_NAME` | `rag-documents` (create this bucket in R2 first) |
| `OPENAI_API_KEY` | platform.openai.com → API Keys |
