import hashlib
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.tenant_context import TenantContext
from src.database import get_db
from src.models.api_key import ApiKey
from src.models.tenant import Tenant

security = HTTPBearer()


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


async def get_tenant_context(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: AsyncSession = Depends(get_db),
) -> TenantContext:
    key_hash = hash_api_key(credentials.credentials)

    result = await db.execute(
        select(ApiKey, Tenant)
        .join(Tenant, ApiKey.tenant_id == Tenant.id)
        .where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True))
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")

    api_key, tenant = row
    # Update last_used_at (fire-and-forget, don't block the request)
    await db.execute(
        update(ApiKey).where(ApiKey.id == api_key.id).values(last_used_at=datetime.now(timezone.utc))
    )
    await db.commit()

    return TenantContext(
        tenant_id=tenant.id,
        api_key_id=api_key.id,
        tenant_name=tenant.name,
        config=tenant.config or {},
        max_documents=tenant.max_documents,
        isolation_tier=tenant.isolation_tier,
    )
