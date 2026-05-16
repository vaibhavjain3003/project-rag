# Deployment Plan: Oracle Cloud Always Free

## Why Oracle Cloud

The only permanently free option that supports both a web service and a background Celery worker with adequate RAM:

| Platform | RAM | Free Forever | Worker Support |
|----------|-----|-------------|----------------|
| **Oracle Cloud ARM (Ampere A1)** | 24 GB / 4 OCPUs total | YES | YES |
| Oracle Cloud AMD | 1 GB × 2 VMs | YES | YES |
| Google Cloud e2-micro | 1 GB × 1 VM | YES | Tight |
| Hugging Face Spaces | 16 GB, 1 container | YES | NO (suspends 48h) |
| Fly.io | 256 MB | NO (2h trial only) | — |
| Koyeb | 512 MB | NO (acquired by Mistral, Feb 2026) | — |

**Use ARM Ampere A1**: allocate as 2 VMs × 2 OCPU / 12 GB RAM each.

---

## External Managed Services (unchanged)

| Service | Provider | Free Tier |
|---------|----------|-----------|
| PostgreSQL | **Neon.tech** | 0.5 GB, no expiry |
| Redis | **Upstash** | 10K commands/day, 256 MB |
| Vector DB | **Qdrant Cloud** | 1 cluster, 1 GB RAM |
| Object Storage | **Cloudflare R2** | 10 GB/mo, no egress fees |

---

## RAM Constraint & Local Worker Fallback

Oracle ARM VMs have 12 GB RAM — plenty for the API and worker. For very large PDF batches that push memory limits, run the worker locally:

```bash
# .env already has REDIS_URL pointing to Upstash production
celery -A src.celery_app worker --pool=solo --queues=ingestion --loglevel=info
```

Local worker connects to the same Upstash Redis queue and picks up tasks from the cloud API. No code change needed.

---

## Oracle Cloud VM Setup

### 1. Create Account
- Go to cloud.oracle.com → Create Account
- Add credit card (verification only — no charges within Always Free limits)

### 2. Create VM Instance

**Compute → Instances → Create Instance**

| Field | Value |
|-------|-------|
| Name | `rag-api` (repeat for `rag-worker`) |
| Image | Ubuntu 22.04 |
| Shape | **VM.Standard.A1.Flex** (Ampere ARM) |
| OCPU | 2 |
| Memory | 12 GB |
| SSH Key | Upload your `~/.ssh/id_rsa.pub` |

### 3. Open Port 8000

**Networking → Virtual Cloud Networks → your VCN → Security Lists → Default → Add Ingress Rule**

| Field | Value |
|-------|-------|
| Source CIDR | `0.0.0.0/0` |
| Protocol | TCP |
| Destination Port | `8000` |

### 4. SSH into VM

```bash
ssh ubuntu@<public-ip>
```

### 5. Install Docker

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker ubuntu
newgrp docker   # apply group without logout
```

### 6. Clone Repo & Configure

```bash
git clone https://github.com/<your-username>/project-rag.git
cd project-rag
cp .env.example .env.prod
nano .env.prod   # fill in all production values (see env var table below)
```

### 7. Deploy

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

Watch logs:
```bash
docker compose -f docker-compose.prod.yml logs -f api     # migrations + uvicorn
docker compose -f docker-compose.prod.yml logs -f worker  # celery ready
```

---

## Environment Variables for `.env.prod`

| Variable | Where to get it |
|----------|----------------|
| `DATABASE_URL` | Neon → Connection string (change `postgresql://` → `postgresql+asyncpg://`) |
| `DATABASE_URL_SYNC` | Neon → Connection string (keep `postgresql://`) |
| `REDIS_URL` | Upstash → Redis → Connect → `rediss://...` |
| `QDRANT_HOST` | Qdrant Cloud → Cluster URL (e.g. `abc123.us-east4-0.gcp.cloud.qdrant.io`) |
| `QDRANT_PORT` | `6333` |
| `QDRANT_API_KEY` | Qdrant Cloud → Cluster → API Keys → Create |
| `S3_ENDPOINT_URL` | Cloudflare → R2 → `https://<account-id>.r2.cloudflarestorage.com` |
| `S3_ACCESS_KEY` | Cloudflare R2 API Token → Access Key ID |
| `S3_SECRET_KEY` | Cloudflare R2 API Token → Secret Access Key |
| `S3_BUCKET_NAME` | `rag-documents` |
| `OPENAI_API_KEY` | platform.openai.com → API Keys |
| `APP_ENV` | `production` |
| `LOG_LEVEL` | `INFO` |

---

## Code Files for Deployment (already implemented)

| File | Purpose |
|------|---------|
| `Dockerfile` | Multi-stage build, ENTRYPOINT = entrypoint.sh |
| `entrypoint.sh` | Runs `alembic upgrade head` then `exec "$@"` |
| `docker-compose.prod.yml` | API + worker only, no local services |
| `alembic/env.py` | Reads `DATABASE_URL_SYNC` from env (not hardcoded) |
| `src/config.py` | `QDRANT_API_KEY` field added |

---

## Verification

```bash
# From your local machine:
curl http://<oracle-public-ip>:8000/health

# Fast smoke test (no LLM calls)
BASE_URL=http://<oracle-public-ip>:8000 SKIP_QUERY=1 python scripts/smoke_test.py

# Full smoke test
BASE_URL=http://<oracle-public-ip>:8000 python scripts/smoke_test.py
```

Expected API logs on first start:
```
Running database migrations...
Alembic: Running upgrade ...
Migrations complete.
INFO: Uvicorn running on http://0.0.0.0:8000
```

Expected worker logs:
```
Running database migrations...
Migrations complete.
celery@<hostname> ready.
```

---

## Updates

```bash
# On the Oracle VM, pull latest and rebuild
cd project-rag
git pull origin main
docker compose -f docker-compose.prod.yml up -d --build
```
