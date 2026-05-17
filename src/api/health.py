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
        from src.core.redis_client import make_redis_client
        r = make_redis_client()
        await r.ping()
        await r.aclose()
        return "ok"
    except Exception as e:
        return f"error: {e}"


async def _check_qdrant() -> str:
    try:
        from qdrant_client import QdrantClient
        # Use url= when host already contains the protocol (e.g. Qdrant Cloud URLs).
        host = settings.qdrant_host
        if host.startswith("http://") or host.startswith("https://"):
            client = QdrantClient(url=host, api_key=settings.qdrant_api_key or None)
        else:
            client = QdrantClient(
                host=host,
                port=settings.qdrant_port,
                api_key=settings.qdrant_api_key or None,
            )
        client.get_collections()
        return "ok"
    except Exception as e:
        return f"error: {e}"


async def _check_storage() -> str:
    """Check S3-compatible object storage (MinIO or Cloudflare R2)."""
    try:
        import boto3
        from botocore.exceptions import ClientError
        s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
        )
        s3.head_bucket(Bucket=settings.s3_bucket_name)
        return "ok"
    except ClientError as e:
        code = e.response["Error"]["Code"]
        # 403 = bucket exists but no permission to inspect — still reachable
        return "ok" if code == "403" else f"error: {e}"
    except Exception as e:
        return f"error: {e}"


@router.get("/health")
async def health_check():
    checks = {
        "postgres": await _check_postgres(),
        "redis": await _check_redis(),
        "qdrant": await _check_qdrant(),
        "storage": await _check_storage(),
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
