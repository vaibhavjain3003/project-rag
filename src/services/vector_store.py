"""
Qdrant vector store — tenant-isolated via one collection per tenant.

Collection naming: tenant_{tenant_id_no_hyphens}
Every operation routes through VectorStore so the collection name is NEVER
derived from user input — only from the authenticated tenant_id.
This is a defense-in-depth layer against cross-tenant data leakage.

`dimensions` is optional: required only for ensure_collection() and upsert_chunks().
Delete and search operations don't need it — pass dimensions=None for deletion-only use.
"""

from __future__ import annotations

import uuid

import structlog
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    ScoredPoint,
    VectorParams,
)

from src.config import settings

logger = structlog.get_logger()

_URL_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


class VectorStore:
    """
    Thin wrapper around Qdrant that enforces per-tenant collection isolation.

    Constructing a VectorStore is cheap — no network call is made until the
    first operation.
    """

    def __init__(
        self,
        tenant_id: str | uuid.UUID,
        dimensions: int | None = None,
        client: QdrantClient | None = None,
    ) -> None:
        """
        Args:
            tenant_id:  Authenticated tenant UUID. Used only to derive the
                        collection name — never passed through from user input.
            dimensions: Vector size. Required for ensure_collection() / upsert_chunks().
                        Pass None for delete-only operations.
            client:     Optional QdrantClient override, useful for testing.
        """
        self._tenant_id = str(tenant_id)
        self._collection = f"tenant_{str(tenant_id).replace('-', '')}"
        self._dimensions = dimensions
        _host = settings.qdrant_host
        self._client = client or (
            QdrantClient(url=_host, api_key=settings.qdrant_api_key or None)
            if _host.startswith("http://") or _host.startswith("https://")
            else QdrantClient(host=_host, port=settings.qdrant_port, api_key=settings.qdrant_api_key or None)
        )

    # ------------------------------------------------------------------
    # Collection lifecycle
    # ------------------------------------------------------------------

    def ensure_collection(self) -> None:
        """Create the collection if it doesn't exist (idempotent)."""
        if self._dimensions is None:
            raise ValueError("dimensions must be set to call ensure_collection()")
        existing = {c.name for c in self._client.get_collections().collections}
        if self._collection not in existing:
            self._client.create_collection(
                collection_name=self._collection,
                vectors_config=VectorParams(size=self._dimensions, distance=Distance.COSINE),
            )
            logger.info("qdrant_collection_created", collection=self._collection)

    def delete_collection(self) -> None:
        """Drop the entire tenant collection (used when deleting a tenant)."""
        self._client.delete_collection(self._collection)
        logger.info("qdrant_collection_deleted", collection=self._collection)

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    def upsert_chunks(self, points: list[PointStruct]) -> None:
        """Upsert a batch of chunk vectors. Deterministic IDs make this idempotent."""
        if not points:
            return
        self._client.upsert(collection_name=self._collection, points=points)
        logger.debug("qdrant_upsert", collection=self._collection, count=len(points))

    def delete_document_chunks(self, document_id: str) -> None:
        """Remove all chunk vectors for a specific document."""
        self._client.delete(
            collection_name=self._collection,
            points_selector=Filter(
                must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]
            ),
        )
        logger.info("qdrant_chunks_deleted", document_id=document_id)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    def search(
        self,
        query_vector: list[float],
        top_k: int = 20,
        document_id: str | None = None,
    ) -> list[ScoredPoint]:
        """
        Cosine similarity search within this tenant's collection.

        `document_id` optionally restricts results to a single document.
        """
        query_filter = None
        if document_id:
            query_filter = Filter(
                must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]
            )
        try:
            return self._client.search(
                collection_name=self._collection,
                query_vector=query_vector,
                limit=top_k,
                query_filter=query_filter,
                with_payload=True,
            )
        except Exception as exc:
            # Collection doesn't exist yet (no documents indexed for this tenant)
            if "not found" in str(exc).lower() or "doesn't exist" in str(exc).lower():
                return []
            raise


def make_chunk_point_id(document_id: str, chunk_index: int) -> str:
    """
    Deterministic chunk ID via uuid5(URL_namespace, "doc_id:chunk_index").

    Re-indexing the same document always produces the same IDs so Qdrant
    upsert is idempotent — no coordination needed between runs.
    """
    return str(uuid.uuid5(_URL_NAMESPACE, f"{document_id}:{chunk_index}"))
