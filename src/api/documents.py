"""
Documents API — HTTP transport layer only.

Responsibilities:
  - Validate HTTP input (file extension, size, presence of auth token)
  - Translate between HTTP and the service layer
  - Format responses

Everything else — quota checks, deduplication, storage, task dispatch —
lives in DocumentService. Changing business logic never requires editing
this file, and changing HTTP behaviour never requires editing the service.
"""

import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, status
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import get_tenant_context
from src.core.tenant_context import TenantContext
from src.database import get_db
from src.models.document import Document
from src.services.document_service import DocumentService, get_document_service

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])

_MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB

_ALLOWED_EXTENSIONS = frozenset({
    ".pdf", ".docx", ".doc", ".txt", ".md",
    ".html", ".htm", ".pptx", ".xlsx", ".csv",
})


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class DocumentResponse(BaseModel):
    id:              uuid.UUID
    filename:        str
    file_type:       str
    file_size_bytes: int
    status:          str
    chunk_count:     int | None
    error_message:   str | None

    class Config:
        from_attributes = True


class DocumentListResponse(BaseModel):
    documents: list[DocumentResponse]
    total:     int


# ---------------------------------------------------------------------------
# GET /api/v1/documents
# ---------------------------------------------------------------------------

@router.get("", response_model=DocumentListResponse)
async def list_documents(
    tenant: TenantContext      = Depends(get_tenant_context),
    db:     AsyncSession       = Depends(get_db),
):
    result = await db.execute(
        select(Document)
        .where(Document.tenant_id == tenant.tenant_id)
        .order_by(Document.created_at.desc())
    )
    docs  = result.scalars().all()
    total = (
        await db.execute(
            select(func.count())
            .select_from(Document)
            .where(Document.tenant_id == tenant.tenant_id)
        )
    ).scalar() or 0
    return DocumentListResponse(
        documents=[DocumentResponse.model_validate(d) for d in docs],
        total=total,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/documents/{document_id}
# ---------------------------------------------------------------------------

@router.get("/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: uuid.UUID,
    tenant: TenantContext  = Depends(get_tenant_context),
    db:     AsyncSession   = Depends(get_db),
):
    result = await db.execute(
        select(Document).where(
            Document.id        == document_id,
            Document.tenant_id == tenant.tenant_id,
        )
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return DocumentResponse.model_validate(doc)


# ---------------------------------------------------------------------------
# POST /api/v1/documents
# ---------------------------------------------------------------------------

@router.post("", response_model=DocumentResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_document(
    file:    UploadFile      = File(...),
    tenant:  TenantContext   = Depends(get_tenant_context),
    db:      AsyncSession    = Depends(get_db),
    service: DocumentService = Depends(get_document_service),
):
    """
    Upload a document for async ingestion.

    Returns 202 Accepted immediately.
    Returns the existing document (same status code) if the content was already
    uploaded by this tenant — deduplication is transparent to the caller.
    """
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in _ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type '{suffix}'. Allowed: {', '.join(sorted(_ALLOWED_EXTENSIONS))}",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="Uploaded file is empty.")
    if len(content) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum is {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
        )

    doc = await service.upload(
        content=content,
        filename=file.filename or "upload",
        suffix=suffix,
        tenant=tenant,
        db=db,
    )
    return DocumentResponse.model_validate(doc)


# ---------------------------------------------------------------------------
# DELETE /api/v1/documents/{document_id}
# ---------------------------------------------------------------------------

@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID,
    tenant:  TenantContext   = Depends(get_tenant_context),
    db:      AsyncSession    = Depends(get_db),
    service: DocumentService = Depends(get_document_service),
):
    """Delete a document and all associated data (PG, Qdrant, object storage)."""
    await service.delete(document_id=document_id, tenant=tenant, db=db)
