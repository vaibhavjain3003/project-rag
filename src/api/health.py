from fastapi import APIRouter
from sqlalchemy import text

from src.database import async_session
from src.config import settings

router = APIRouter(tags=["system"])


async def _check_postgres() -> str:
    try:
        async with async_session() as db:
            await db.execute(text("SELECT 1"))
        return "ok"
    except Exception as e:
        return f"error: {e}"


async def _check_redis() -> str:
    try:
        import redis.asyncio as aioredis
        r = aioredis.from_url(settings.redis_url)
        await r.ping()
        await r.aclose()
        return "ok"
    except Exception as e:
        return f"error: {e}"


async def _check_qdrant() -> str:
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"http://{settings.qdrant_host}:{settings.qdrant_port}/healthz", timeout=3)
            return "ok" if resp.status_code == 200 else f"error: status {resp.status_code}"
    except Exception as e:
        return f"error: {e}"


async def _check_minio() -> str:
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{settings.s3_endpoint_url}/minio/health/live", timeout=3)
            return "ok" if resp.status_code == 200 else f"error: status {resp.status_code}"
    except Exception as e:
        return f"error: {e}"


@router.get("/health")
async def health_check():
    checks = {
        "postgres": await _check_postgres(),
        "redis": await _check_redis(),
        "qdrant": await _check_qdrant(),
        "minio": await _check_minio(),
    }
    all_ok = all(v == "ok" for v in checks.values())
    status_code = 200 if all_ok else 503
    from fastapi.responses import JSONResponse
    return JSONResponse(content={"status": "healthy" if all_ok else "degraded", **checks}, status_code=status_code)


@router.get("/metrics")
async def metrics():
    from sqlalchemy import func, select as sa_select
    from src.models.document import Document
    from src.models.tenant import Tenant

    async with async_session() as db:
        tenant_count = (await db.execute(sa_select(func.count()).select_from(Tenant))).scalar() or 0
        doc_count = (await db.execute(sa_select(func.count()).select_from(Document))).scalar() or 0
        active_docs = (
            await db.execute(
                sa_select(func.count()).select_from(Document).where(Document.status == "active")
            )
        ).scalar() or 0
        failed_docs = (
            await db.execute(
                sa_select(func.count()).select_from(Document).where(Document.status == "failed")
            )
        ).scalar() or 0

    return {
        "active_tenants": tenant_count,
        "total_documents_ingested": doc_count,
        "active_documents": active_docs,
        "failed_ingestions": failed_docs,
    }
