import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import hash_api_key
from src.database import get_db
from src.models.api_key import ApiKey
from src.models.tenant import Tenant

router = APIRouter(prefix="/api/v1/tenants", tags=["tenants"])


class CreateTenantRequest(BaseModel):
    name: str
    isolation_tier: str = "standard"
    max_documents: int = 10_000


class TenantResponse(BaseModel):
    id: uuid.UUID
    name: str
    isolation_tier: str
    max_documents: int
    config: dict

    class Config:
        from_attributes = True


class CreateApiKeyRequest(BaseModel):
    name: str = "default"


class ApiKeyResponse(BaseModel):
    id: uuid.UUID
    key_prefix: str
    name: str
    raw_key: str | None = None


class UpdateTenantConfigRequest(BaseModel):
    config: dict


@router.post("", status_code=201, response_model=TenantResponse)
async def create_tenant(body: CreateTenantRequest, db: AsyncSession = Depends(get_db)):
    tenant = Tenant(
        name=body.name,
        isolation_tier=body.isolation_tier,
        max_documents=body.max_documents,
        config={},
    )
    db.add(tenant)
    await db.commit()
    await db.refresh(tenant)
    return tenant


@router.get("/{tenant_id}", response_model=TenantResponse)
async def get_tenant(tenant_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    tenant = result.scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant


@router.patch("/{tenant_id}/config", response_model=TenantResponse)
async def update_tenant_config(
    tenant_id: uuid.UUID, body: UpdateTenantConfigRequest, db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    tenant = result.scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    merged = {**(tenant.config or {}), **body.config}
    tenant.config = merged
    await db.commit()
    await db.refresh(tenant)
    return tenant


@router.post("/{tenant_id}/api-keys", status_code=201, response_model=ApiKeyResponse)
async def create_api_key(
    tenant_id: uuid.UUID, body: CreateApiKeyRequest = CreateApiKeyRequest(), db: AsyncSession = Depends(get_db)
):
    # Verify tenant exists
    result = await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Tenant not found")

    raw_key = f"rag_live_{secrets.token_urlsafe(32)}"
    key_hash = hash_api_key(raw_key)

    api_key = ApiKey(
        tenant_id=tenant_id,
        key_hash=key_hash,
        key_prefix=raw_key[:16],
        name=body.name,
    )
    db.add(api_key)
    await db.commit()
    await db.refresh(api_key)

    return ApiKeyResponse(
        id=api_key.id,
        key_prefix=api_key.key_prefix,
        name=api_key.name,
        raw_key=raw_key,
    )


@router.delete("/{tenant_id}/api-keys/{key_id}", status_code=204)
async def revoke_api_key(tenant_id: uuid.UUID, key_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.tenant_id == tenant_id)
    )
    api_key = result.scalar_one_or_none()
    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")
    api_key.is_active = False
    await db.commit()
