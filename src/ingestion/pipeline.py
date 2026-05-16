"""
IngestionPipeline — orchestrates parse → chunk → embed → index.

Design:
  IngestionPipeline receives ALL its dependencies via constructor (DI).
  It knows nothing about S3 credentials, API keys, or which parser/chunker/
  embedding model is in use — those decisions belong to the caller.

  build_default_pipeline(filename) is the factory that wires the defaults for
  production use (called from the Celery task). Swapping to a different chunker
  or embedding provider requires changing one line in that factory, not editing
  the pipeline itself.

Idempotency guarantees:
  Deterministic Qdrant chunk IDs (uuid5) mean repeated runs upsert cleanly.
  Parsed elements and chunks are cached in object storage so re-indexing after
  a config change can skip expensive steps (e.g. only re-embed, skip re-parse).
"""

from __future__ import annotations

import structlog
from qdrant_client.models import PointStruct

from src.ingestion.chunker import ChunkingStrategy, StructureAwareChunker
from src.ingestion.parser import DocumentParser, ParserRegistry
from src.services.embedding import EmbeddingProvider, get_embedding_provider
from src.services.storage import StorageService, S3StorageService, parsed_key, chunks_key
from src.services.vector_store import VectorStore, make_chunk_point_id

logger = structlog.get_logger()

_INDEX_BATCH_SIZE = 100


class IngestionPipeline:
    """
    Executes the full document ingestion pipeline.

    Dependencies are injected; this class has no knowledge of where they come
    from or how they are configured.
    """

    def __init__(
        self,
        storage:            StorageService,
        parser:             DocumentParser,
        chunker:            ChunkingStrategy,
        embedding_provider: EmbeddingProvider,
    ) -> None:
        self._storage            = storage
        self._parser             = parser
        self._chunker            = chunker
        self._embedding_provider = embedding_provider

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(
        self,
        document_id:  str,
        tenant_id:    str,
        storage_key:  str,
        filename:     str,
        file_type:    str,
    ) -> int:
        """
        Run the pipeline end-to-end.

        Returns:
            Number of chunks successfully indexed into Qdrant.

        Raises:
            Any exception propagates to the Celery task, which handles
            retries and final failure recording.
        """
        log = logger.bind(document_id=document_id, tenant_id=tenant_id, doc_filename=filename)
        log.info("pipeline_start")

        raw_bytes = self._download_raw(storage_key, log)
        elements  = self._parse(raw_bytes, filename, tenant_id, document_id, log)

        if not elements:
            log.warning("pipeline_no_elements")
            return 0

        chunks = self._chunk(elements, filename, tenant_id, document_id, log)
        if not chunks:
            log.warning("pipeline_no_chunks")
            return 0

        embeddings = self._embed(chunks, log)
        count      = self._index(chunks, embeddings, document_id, tenant_id, file_type, filename, log)

        log.info("pipeline_complete", total_chunks=count)
        return count

    # ------------------------------------------------------------------
    # Private pipeline steps — one method per responsibility
    # ------------------------------------------------------------------

    def _download_raw(self, storage_key: str, log) -> bytes:
        log.info("pipeline_step", step="download")
        return self._storage.download(storage_key)

    def _parse(
        self,
        raw_bytes:   bytes,
        filename:    str,
        tenant_id:   str,
        document_id: str,
        log,
    ) -> list[dict]:
        log.info("pipeline_step", step="parse")
        p_key = parsed_key(tenant_id, document_id)
        try:
            elements = self._storage.download_json(p_key)
            log.info("pipeline_parse_cache_hit", element_count=len(elements))
        except Exception:
            elements = self._parser.parse(raw_bytes, filename)
            self._storage.upload_json(p_key, elements)
            log.info("pipeline_parse_done", element_count=len(elements))
        return elements

    def _chunk(
        self,
        elements:    list[dict],
        filename:    str,
        tenant_id:   str,
        document_id: str,
        log,
    ) -> list[dict]:
        log.info("pipeline_step", step="chunk")
        c_key = chunks_key(tenant_id, document_id)
        try:
            chunks = self._storage.download_json(c_key)
            log.info("pipeline_chunk_cache_hit", chunk_count=len(chunks))
        except Exception:
            chunks = self._chunker.chunk(elements=elements, document_name=filename)
            self._storage.upload_json(c_key, chunks)
            log.info("pipeline_chunk_done", chunk_count=len(chunks))
        return chunks

    def _embed(self, chunks: list[dict], log) -> list[list[float]]:
        log.info("pipeline_step", step="embed", chunk_count=len(chunks))
        texts      = [c["embedding_text"] for c in chunks]
        embeddings = self._embedding_provider.embed_documents(texts)
        log.info("pipeline_embed_done", dimensions=self._embedding_provider.dimensions)
        return embeddings

    def _index(
        self,
        chunks:      list[dict],
        embeddings:  list[list[float]],
        document_id: str,
        tenant_id:   str,
        file_type:   str,
        filename:    str,
        log,
    ) -> int:
        log.info("pipeline_step", step="index")
        store = VectorStore(
            tenant_id=tenant_id,
            dimensions=self._embedding_provider.dimensions,
        )
        store.ensure_collection()

        points = [
            PointStruct(
                id=make_chunk_point_id(document_id, chunk["chunk_index"]),
                vector=embedding,
                payload={
                    "document_id":       document_id,
                    "tenant_id":         tenant_id,
                    "chunk_index":       chunk["chunk_index"],
                    "filename":          filename,
                    "file_type":         file_type,
                    "text":              chunk["text"],
                    "contextual_header": chunk["contextual_header"],
                    "page_numbers":      chunk["page_numbers"],
                    "section_title":     chunk["section_title"],
                    "heading_hierarchy": chunk["heading_hierarchy"],
                    "token_count":       chunk["token_count"],
                    "char_count":        chunk["char_count"],
                    "is_table":          chunk["is_table"],
                },
            )
            for chunk, embedding in zip(chunks, embeddings)
        ]

        for i in range(0, len(points), _INDEX_BATCH_SIZE):
            store.upsert_chunks(points[i : i + _INDEX_BATCH_SIZE])

        log.info("pipeline_index_done", chunk_count=len(points))
        return len(points)


# ---------------------------------------------------------------------------
# Default pipeline factory — wires production dependencies
# ---------------------------------------------------------------------------

def build_default_pipeline(filename: str) -> IngestionPipeline:
    """
    Construct an IngestionPipeline with production defaults.

    Selecting a different parser, chunker, or embedding provider requires
    changing only this factory — the pipeline itself is unaware of the change.
    """
    return IngestionPipeline(
        storage=S3StorageService.from_settings(),
        parser=ParserRegistry.get(filename),
        chunker=StructureAwareChunker(),
        embedding_provider=get_embedding_provider(),
    )
