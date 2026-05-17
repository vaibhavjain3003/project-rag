"""
Search abstractions for the retrieval pipeline.

Design:
  SearchResult        — value object carrying everything downstream needs from one chunk.
  VectorSearcher      — wraps VectorStore; converts Qdrant ScoredPoints to SearchResults.
  KeywordSearcher     — ABC for BM25/keyword search.
  NullKeywordSearcher — Null-object implementation; runs vector-only retrieval.
    Swap: implement OpenSearchKeywordSearcher(KeywordSearcher) or use Qdrant sparse
    vectors (fastembed BM25) to enable full hybrid retrieval.
    Requires zero changes to the retrieval pipeline.

Why separate VectorSearcher from VectorStore:
  VectorStore is a Qdrant-specific infrastructure class that manages collections.
  VectorSearcher is a retrieval-domain class that translates results.
  Adding OpenSearch as a second vector backend means implementing a second
  VectorSearcher, not modifying VectorStore.

Resilience:
  VectorSearcher wraps embed_query() in a CircuitBreaker.
  5 failures within recovery_timeout → circuit opens → raises CircuitOpenError.
  RetrievalService catches CircuitOpenError, skips vector search, sets is_degraded=True,
  and continues with BM25-only results. The LLM still answers; the response
  includes is_degraded=True so callers can surface a warning to users.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import structlog

from src.core.circuit_breaker import CircuitBreaker, CircuitOpenError  # noqa: F401
from src.services.embedding import EmbeddingProvider
from src.services.vector_store import VectorStore

logger = structlog.get_logger()

# One circuit breaker per process — shared across all requests.
_embedding_circuit: CircuitBreaker = CircuitBreaker(
    name="embedding-provider",
    failure_threshold=5,
    recovery_timeout=30.0,
    success_threshold=2,
)


# ---------------------------------------------------------------------------
# SearchResult value object
# ---------------------------------------------------------------------------

@dataclass
class SearchResult:
    """
    Unified result from any search backend (vector or keyword).
    Downstream code (fusion, reranker, context optimizer) depends only on this.
    """
    chunk_id:          str
    document_id:       str
    tenant_id:         str
    score:             float
    text:              str
    filename:          str
    file_type:         str
    chunk_index:       int
    page_numbers:      list[int]  = field(default_factory=list)
    section_title:     str        = ""
    contextual_header: str        = ""
    is_table:          bool       = False

    # Populated after fusion so RRFusion can set ranks
    vector_rank:  int | None = field(default=None, compare=False)
    keyword_rank: int | None = field(default=None, compare=False)


# ---------------------------------------------------------------------------
# Vector searcher
# ---------------------------------------------------------------------------

class VectorSearcher:
    """
    Translates a query embedding into SearchResults via Qdrant.

    Runs the Qdrant client call in a thread executor so callers can
    await it in an async context without blocking the event loop.
    """

    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
    ) -> None:
        self._embedding_provider = embedding_provider

    async def search(
        self,
        query_text:   str,
        tenant_id:    str,
        top_k:        int = 50,
        document_ids: list[str] | None = None,
    ) -> list[SearchResult]:
        """
        Embed the query and search Qdrant.

        Wraps embed_query in the embedding circuit breaker.
        Raises CircuitOpenError if the embedding provider is unavailable —
        callers should catch this and degrade to BM25-only.
        """
        query_vector = await _embedding_circuit.call(
            asyncio.to_thread, self._embedding_provider.embed_query, query_text
        )
        store = VectorStore(tenant_id=tenant_id, dimensions=self._embedding_provider.dimensions)
        scored_points = await asyncio.to_thread(
            store.search, query_vector, top_k, document_ids[0] if document_ids else None
        )
        results = [self._to_search_result(sp, tenant_id) for sp in scored_points]
        logger.debug("vector_search_done", tenant_id=tenant_id, hits=len(results))
        return results

    @staticmethod
    def _to_search_result(scored_point, tenant_id: str) -> SearchResult:
        p = scored_point.payload or {}
        return SearchResult(
            chunk_id=str(scored_point.id),
            document_id=p.get("document_id", ""),
            tenant_id=tenant_id,
            score=scored_point.score,
            text=p.get("text", ""),
            filename=p.get("filename", ""),
            file_type=p.get("file_type", ""),
            chunk_index=p.get("chunk_index", 0),
            page_numbers=p.get("page_numbers", []),
            section_title=p.get("section_title", ""),
            contextual_header=p.get("contextual_header", ""),
            is_table=p.get("is_table", False),
        )


# ---------------------------------------------------------------------------
# Keyword searcher
# ---------------------------------------------------------------------------

class KeywordSearcher(ABC):
    """
    BM25 / keyword search interface.

    Production implementation: OpenSearchKeywordSearcher — one collection/index
    per tenant, exposes the same async search() signature.
    """

    @abstractmethod
    async def search(
        self,
        query_text:   str,
        tenant_id:    str,
        top_k:        int = 50,
        document_ids: list[str] | None = None,
    ) -> list[SearchResult]: ...


class NullKeywordSearcher(KeywordSearcher):
    """
    Null-object implementation of KeywordSearcher.

    Returns no keyword results, giving the pipeline pure vector-only retrieval.
    The RRF fusion layer handles an empty keyword list gracefully — vector results
    are ranked by their vector scores alone.

    Replace with OpenSearchKeywordSearcher or a Qdrant sparse-vector (fastembed
    BM25) implementation to enable full hybrid retrieval.
    """

    async def search(self, query_text, tenant_id, top_k=50, document_ids=None) -> list[SearchResult]:
        logger.debug("keyword_search_disabled", mode="vector-only")
        return []
