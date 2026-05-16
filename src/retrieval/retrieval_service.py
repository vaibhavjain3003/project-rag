"""
RetrievalService — hybrid search orchestrator.

Pipeline per query variant:
  vector_results  = VectorSearcher.search(query)
  keyword_results = KeywordSearcher.search(query)  (stub → [] in dev)
  fused           = RRFusion.fuse(vector_results, keyword_results)

Across all query variants:
  all_results = [fuse(variant_1), fuse(variant_2), ...]
  global_fuse = RRFusion.fuse(*all_results)    <- multi-query fusion
  top_k       = Reranker.rerank(primary_query, global_fuse, top_k)

is_degraded flag:
  Set when vector search fails and we fall back to keyword-only.
  Propagated in QueryResponse so the caller can signal degraded UX.
"""

from __future__ import annotations

import asyncio

import structlog

from src.core.circuit_breaker import CircuitOpenError
from src.retrieval.fusion import RRFusion
from src.retrieval.reranker import Reranker, PassthroughReranker
from src.retrieval.searcher import KeywordSearcher, SearchResult, StubKeywordSearcher, VectorSearcher
from src.services.embedding import EmbeddingProvider, get_embedding_provider

logger = structlog.get_logger()


class RetrievalService:

    def __init__(
        self,
        vector_searcher:  VectorSearcher,
        keyword_searcher: KeywordSearcher,
        fusion:           RRFusion,
        reranker:         Reranker,
    ) -> None:
        self._vector   = vector_searcher
        self._keyword  = keyword_searcher
        self._fusion   = fusion
        self._reranker = reranker

    async def search(
        self,
        queries:      list[str],
        tenant_id:    str,
        top_k:        int = 20,
        document_ids: list[str] | None = None,
    ) -> tuple[list[SearchResult], bool]:
        """
        Run hybrid retrieval for one or more query variants.

        Returns:
            (results, is_degraded)
            is_degraded=True when vector search failed; keyword-only fallback was used.
        """
        is_degraded = False
        per_query_fused: list[list[SearchResult]] = []

        for query in queries:
            # Run vector and keyword search concurrently for each variant
            try:
                vector_task  = self._vector.search(query, tenant_id, top_k * 3, document_ids)
                keyword_task = self._keyword.search(query, tenant_id, top_k * 3, document_ids)
                vector_results, keyword_results = await asyncio.gather(
                    vector_task, keyword_task, return_exceptions=True
                )

                if isinstance(vector_results, Exception):
                    error_type = "circuit_open" if isinstance(vector_results, CircuitOpenError) else "vector_search_failed"
                    logger.warning(error_type, error=str(vector_results))
                    vector_results = []
                    is_degraded    = True
                if isinstance(keyword_results, Exception):
                    logger.warning("keyword_search_failed", error=str(keyword_results))
                    keyword_results = []

                # Assign per-backend ranks for RRF
                for i, r in enumerate(vector_results):
                    r.vector_rank = i + 1
                for i, r in enumerate(keyword_results):
                    r.keyword_rank = i + 1

                fused = self._fusion.fuse(vector_results, keyword_results)
                per_query_fused.append(fused)

            except Exception as exc:
                logger.error("retrieval_error", query=query[:80], error=str(exc))
                is_degraded = True

        if not per_query_fused:
            return [], True

        # Fuse across all query variants to produce the global ranking
        global_ranked = self._fusion.fuse(*per_query_fused)
        reranked      = await self._reranker.rerank(queries[0], global_ranked, top_k)

        logger.info(
            "retrieval_done",
            query_variants=len(queries),
            candidates=len(global_ranked),
            returned=len(reranked),
            is_degraded=is_degraded,
        )
        return reranked, is_degraded


# ---------------------------------------------------------------------------
# Default factory
# ---------------------------------------------------------------------------

def build_retrieval_service(embedding_provider: EmbeddingProvider | None = None) -> RetrievalService:
    provider = embedding_provider or get_embedding_provider()
    return RetrievalService(
        vector_searcher=VectorSearcher(embedding_provider=provider),
        keyword_searcher=StubKeywordSearcher(),  # swap: OpenSearchKeywordSearcher()
        fusion=RRFusion(k=60),
        reranker=PassthroughReranker(),           # swap: BGEReranker() or CohereReranker()
    )
