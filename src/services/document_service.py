"""
DocumentService — business logic for document upload and deletion.

Design:
  The API layer validates HTTP concerns (file size, content-type, auth).
  DocumentService owns business concerns:
    - document quota enforcement
    - content-hash deduplication
    - database record management
    - object storage coordination
    - task dispatch

  Separating these into a service means the HTTP handler becomes a thin
  translation layer. The service is also independently testable without
  spinning up a full FastAPI app.

Dependencies injected via constructor:
  StorageService      — pluggable object storage (S3, GCS, in-memory for tests)
  EmbeddingProvider   — needed for dimensions when building VectorStore for deletion
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import structlog
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.tenant_context import TenantContext
from src.models.document import Document
from src.services.embedding import EmbeddingProvider, get_embedding_provider
from src.services.storage import (
    StorageService,
    S3StorageService,
    chunks_key,
    parsed_key,
    raw_key,
)
from src.services.vector_store import VectorStore

logger = structlog.get_logger()

_MIME_MAP: dict[str, str] = {
    ".pdf":  "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc":  "application/msword",
    ".txt":  "text/plain",
    ".md":   "text/markdown",
    ".html": "text/html",
    ".htm":  "text/html",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv":  "text/csv",
}


class DocumentService:
    """
    Orchestrates document upload and deletion business logic.

    Each public method takes an AsyncSession rather than creating one
    internally — the caller (FastAPI handler) owns the transaction boundary.
    """

    def __init__(
        self,
        storage:            StorageService,
        embedding_provider: EmbeddingProvider,
    ) -> None:
        self._storage            = storage
        self._embedding_provider = embedding_provider

    async def upload(
        self,
        content:  bytes,
        filename: str,
        suffix:   str,
        tenant:   TenantContext,
        db:       AsyncSession,
    ) -> Document:
        """
        Persist and enqueue a document for ingestion.

        Returns the existing Document if this content was already uploaded
        by the same tenant (content-hash deduplication).
        Raises HTTPException on quota exceeded.
        """
        await self._check_quota(tenant, db)

        content_hash = hashlib.sha256(content).hexdigest()
        existing     = await self._find_by_hash(content_hash, tenant, db)
        if existing:
            if existing.status != "failed":
                # Already active or processing — return as-is (transparent dedup)
                return existing
            # Previous attempt failed — reset and retry ingestion
            existing.status        = "processing"
            existing.error_message = None
            existing.chunk_count   = None
            await db.commit()
            await db.refresh(existing)
            self._dispatch_ingestion(existing, tenant)
            return existing

        doc = await self._create_record(content, filename, suffix, content_hash, tenant, db)
        self._upload_to_storage(doc.storage_key, content, suffix)
        self._dispatch_ingestion(doc, tenant)
        return doc

    async def delete(
        self,
        document_id: uuid.UUID,
        tenant:      TenantContext,
        db:          AsyncSession,
    ) -> None:
        """
        Delete a document and all associated data (PG, Qdrant, object storage).

        Steps:
          1. Mark status "deleting" so in-flight tasks bail early.
          2. Remove Qdrant chunk vectors (best-effort).
          3. Remove object storage artifacts (best-effort).
          4. Delete the PG record.

        Best-effort cleanup: if Qdrant or S3 removal fails we still delete
        the PG record so the tenant isn't blocked. Orphaned vectors are
        safe to leave — they will never be returned because the document_id
        no longer exists in PostgreSQL.
        """
        doc = await self._get_tenant_document(document_id, tenant, db)

        doc.status = "deleting"
        await db.commit()

        self._delete_vector_chunks(str(document_id), str(tenant.tenant_id))
        self._delete_storage_artifacts(str(document_id), str(tenant.tenant_id), doc.storage_key)

        await db.delete(doc)
        await db.commit()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _check_quota(self, tenant: TenantContext, db: AsyncSession) -> None:
        doc_count = (
            await db.execute(
                select(func.count())
                .select_from(Document)
                .where(Document.tenant_id == tenant.tenant_id)
            )
        ).scalar() or 0
        if doc_count >= tenant.max_documents:
            raise HTTPException(
                status_code=429,
                detail=f"Document quota exceeded ({doc_count}/{tenant.max_documents}).",
            )

    async def _find_by_hash(
        self,
        content_hash: str,
        tenant:       TenantContext,
        db:           AsyncSession,
    ) -> Document | None:
        result = await db.execute(
            select(Document).where(
                Document.tenant_id  == tenant.tenant_id,
                Document.content_hash == content_hash,
            )
        )
        return result.scalar_one_or_none()

    async def _create_record(
        self,
        content:      bytes,
        filename:     str,
        suffix:       str,
        content_hash: str,
        tenant:       TenantContext,
        db:           AsyncSession,
    ) -> Document:
        doc_id      = uuid.uuid4()
        safe_name   = Path(filename).name  # strip any path traversal
        s3_key      = raw_key(str(tenant.tenant_id), str(doc_id), safe_name)
        doc = Document(
            id=doc_id,
            tenant_id=tenant.tenant_id,
            filename=safe_name,
            file_type=suffix.lstrip("."),
            file_size_bytes=len(content),
            content_hash=content_hash,
            status="processing",
            storage_key=s3_key,
        )
        db.add(doc)
        await db.commit()
        await db.refresh(doc)
        logger.info("document_record_created", document_id=str(doc_id), filename=safe_name)
        return doc

    def _upload_to_storage(self, s3_key: str, content: bytes, suffix: str) -> None:
        self._storage.ensure_bucket()
        self._storage.upload(
            key=s3_key,
            data=content,
            content_type=_MIME_MAP.get(suffix, "application/octet-stream"),
        )

    def _dispatch_ingestion(self, doc: Document, tenant: TenantContext) -> None:
        from src.ingestion.tasks import ingest_document
        ingest_document.delay(
            document_id=str(doc.id),
            tenant_id=str(tenant.tenant_id),
            storage_key=doc.storage_key,
            filename=doc.filename,
            file_type=doc.file_type,
        )
        logger.info("ingest_task_dispatched", document_id=str(doc.id))

    async def _get_tenant_document(
        self,
        document_id: uuid.UUID,
        tenant:      TenantContext,
        db:          AsyncSession,
    ) -> Document:
        result = await db.execute(
            select(Document).where(
                Document.id        == document_id,
                Document.tenant_id == tenant.tenant_id,
            )
        )
        doc = result.scalar_one_or_none()
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        return doc

    def _delete_vector_chunks(self, document_id: str, tenant_id: str) -> None:
        try:
            store = VectorStore(tenant_id=tenant_id)  # dimensions=None — delete doesn't need it
            store.delete_document_chunks(document_id)
        except Exception as exc:
            logger.warning("qdrant_cleanup_failed", document_id=document_id, error=str(exc))

    def _delete_storage_artifacts(
        self,
        document_id: str,
        tenant_id:   str,
        raw_storage_key: str,
    ) -> None:
        for key in (
            raw_storage_key,
            parsed_key(tenant_id, document_id),
            chunks_key(tenant_id, document_id),
        ):
            try:
                self._storage.delete(key)
            except Exception as exc:
                logger.warning("storage_cleanup_failed", key=key, error=str(exc))


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------

def get_document_service() -> DocumentService:
    """
    FastAPI Depends() factory.

    DocumentService is cheap to construct — a new instance per request is fine.
    In a high-traffic scenario, cache this at the application lifespan level.
    """
    return DocumentService(
        storage=S3StorageService.from_settings(),
        embedding_provider=get_embedding_provider(),
    )
