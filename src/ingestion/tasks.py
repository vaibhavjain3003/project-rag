"""
Celery task for document ingestion.

Design:
  DocumentStatusRepository — owns all PG status mutations (single responsibility).
  _BaseTask               — Celery base class; calls repo.mark_failed() on terminal failure.
  ingest_document         — thin task: build pipeline, run, update status. Nothing else.

Retry policy:
  Up to 3 retries with exponential backoff (2 → 4 → 8 seconds).
  All exceptions are retried — the pipeline itself distinguishes transient from
  permanent errors via its exception types. On permanent failure (retries exhausted),
  on_failure() is called and the document status is set to "failed".
"""

from __future__ import annotations

import structlog
from celery import Task
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from src.celery_app import celery_app
from src.config import settings
from src.ingestion.pipeline import build_default_pipeline
from src.models.document import Document

logger = structlog.get_logger()


# ---------------------------------------------------------------------------
# DocumentStatusRepository — single responsibility: PG document status updates
# ---------------------------------------------------------------------------

class DocumentStatusRepository:
    """
    Manages document lifecycle state in PostgreSQL.

    Uses a synchronous SQLAlchemy session because Celery workers are synchronous.
    Kept separate from the task so the mutation logic is independently testable.
    """

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def mark_processing(self, document_id: str) -> None:
        self._update(document_id, status="processing")

    def mark_active(self, document_id: str, chunk_count: int) -> None:
        self._update(document_id, status="active", chunk_count=chunk_count)

    def mark_failed(self, document_id: str, error: str) -> None:
        self._update(document_id, status="failed", error_message=error[:2000])

    def _update(self, document_id: str, **fields) -> None:
        with self._session_factory() as session:
            doc = session.execute(
                select(Document).where(Document.id == document_id)
            ).scalar_one_or_none()
            if doc:
                for key, value in fields.items():
                    setattr(doc, key, value)
                session.commit()


# Module-level repository — one sync engine, shared across task invocations.
_sync_engine   = create_engine(settings.database_url_sync, pool_pre_ping=True)
_SyncSession   = sessionmaker(bind=_sync_engine, expire_on_commit=False)
_status_repo   = DocumentStatusRepository(session_factory=_SyncSession)


# ---------------------------------------------------------------------------
# Celery base task — plugs the repository into the failure hook
# ---------------------------------------------------------------------------

class _BaseIngestionTask(Task):
    abstract = True

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        doc_id = kwargs.get("document_id") or (args[0] if args else None)
        if doc_id:
            _status_repo.mark_failed(doc_id, str(exc))
        logger.error(
            "ingest_task_failed",
            task_id=task_id,
            document_id=doc_id,
            error=str(exc),
        )


# ---------------------------------------------------------------------------
# Celery task
# ---------------------------------------------------------------------------

@celery_app.task(
    bind=True,
    base=_BaseIngestionTask,
    name="src.ingestion.tasks.ingest_document",
    max_retries=3,
    default_retry_delay=2,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=False,
)
def ingest_document(
    self: Task,
    document_id: str,
    tenant_id:   str,
    storage_key: str,
    filename:    str,
    file_type:   str,
) -> dict:
    """
    Celery task: run the ingestion pipeline for one document.

    The pipeline is built fresh per task so its dependencies (parser, chunker,
    embedding provider) are selected based on the document's filename/type.
    Status transitions: processing → active (success) | failed (permanent failure).
    """
    log = logger.bind(
        document_id=document_id,
        tenant_id=tenant_id,
        celery_task_id=self.request.id,
    )
    log.info("ingest_task_start")
    _status_repo.mark_processing(document_id)

    pipeline    = build_default_pipeline(filename)
    chunk_count = pipeline.run(
        document_id=document_id,
        tenant_id=tenant_id,
        storage_key=storage_key,
        filename=filename,
        file_type=file_type,
    )

    _status_repo.mark_active(document_id, chunk_count)
    log.info("ingest_task_complete", chunk_count=chunk_count)
    return {"document_id": document_id, "chunk_count": chunk_count}
