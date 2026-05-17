"""
Re-ranking abstraction.

Design:
  Reranker (ABC)      — cross-encoder interface: reads (query, chunk) pairs together.
  ScoreOrderReranker  — returns candidates in their existing RRF score order.

Why re-ranking matters:
  Vector search retrieves the top 50 candidates fast but approximately —
  it cannot see how each word in the query relates to each word in the chunk.
  A cross-encoder reads both together, catching query-chunk pairs that vector
  similarity misses (negation, exact terminology, rare proper nouns).

Upgrade options (implement Reranker ABC, no other changes):
  - Self-hosted: BGEReranker — BGE-reranker-v2-m3 via Triton (data stays on-prem)
  - Managed:     CohereReranker — higher accuracy, 100-200ms, data leaves infra
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import structlog

from src.retrieval.searcher import SearchResult

logger = structlog.get_logger()


class Reranker(ABC):

    @abstractmethod
    async def rerank(
        self,
        query:   str,
        results: list[SearchResult],
        top_k:   int,
    ) -> list[SearchResult]:
        """Return the top_k most relevant results for `query`, re-ordered."""


class ScoreOrderReranker(Reranker):
    """
    Returns the top_k candidates in their existing RRF fusion score order.

    RRF fusion already provides a strong combined ranking from vector and keyword
    signals. This reranker preserves that order without an additional model call,
    keeping retrieval latency low at the cost of cross-encoder precision.
    """

    async def rerank(
        self,
        query:   str,
        results: list[SearchResult],
        top_k:   int,
    ) -> list[SearchResult]:
        logger.debug("reranker_score_order", candidates=len(results), top_k=top_k)
        return results[:top_k]
