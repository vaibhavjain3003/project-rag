"""
Re-ranking abstraction.

Design:
  Reranker (ABC)         — cross-encoder interface: reads (query, chunk) pairs together.
  PassthroughReranker    — returns input order; production placeholder.

Why re-ranking matters (even if the stub doesn't do it):
  Vector search retrieves the top 50 candidates fast but approximately —
  it cannot see how each word in the query relates to each word in the chunk.
  A cross-encoder reads both together, catching query-chunk pairs that vector
  similarity misses (negation, exact terminology, rare proper nouns).

Production swap options:
  - Self-hosted: BGE-reranker-v2-m3 via NVIDIA Triton (data stays on-prem, <2% recall loss)
  - Managed:     CohereReranker — higher accuracy, 100-200ms, data leaves infra

To enable: implement BGEReranker(Reranker) or CohereReranker(Reranker) and pass
it to RetrievalService via build_retrieval_service(). No other code changes.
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


class PassthroughReranker(Reranker):
    """
    Returns the top_k results in their current RRF-sorted order.
    Replace with BGEReranker or CohereReranker for production cross-encoding.
    """

    async def rerank(
        self,
        query:   str,
        results: list[SearchResult],
        top_k:   int,
    ) -> list[SearchResult]:
        logger.debug("reranker_passthrough", hint="no cross-encoder — using fusion score order")
        return results[:top_k]
