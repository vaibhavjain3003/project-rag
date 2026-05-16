"""
Embedding provider abstraction.

Design:
  EmbeddingProvider (ABC)       — interface; pipeline depends only on this.
  OpenAIEmbeddingProvider       — text-embedding-3-small implementation.
  EmbeddingProviderRegistry     — maps provider names → classes; adding Voyage AI
                                   means registering one new class, no call-site changes.

Asymmetric embeddings:
  Modern models use different processing for queries vs documents.
  embed_documents() is called at ingestion; embed_query() at search time.
  Getting this wrong silently degrades retrieval — the ABC makes the distinction explicit.

Resilience:
  Circuit breaking is applied at the VectorSearcher layer (retrieval/searcher.py),
  which is the async boundary where embed_query() is called via asyncio.to_thread.
  This keeps the synchronous EmbeddingProvider interface clean and lets the
  retrieval service degrade gracefully to BM25-only when the circuit is open.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod

import structlog
from openai import OpenAI

from src.config import settings

logger = structlog.get_logger()

OPENAI_MODEL_SMALL = "text-embedding-3-small"
OPENAI_DIMENSIONS_SMALL = 1536


# ---------------------------------------------------------------------------
# Abstract interface
# ---------------------------------------------------------------------------

class EmbeddingProvider(ABC):

    @property
    @abstractmethod
    def dimensions(self) -> int:
        """Vector dimensionality produced by this provider."""

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """
        Embed a batch of document chunks for indexing.
        Batching is handled internally; callers pass the full list.
        """

    @abstractmethod
    def embed_query(self, text: str) -> list[float]:
        """Embed a single user query for retrieval."""


# ---------------------------------------------------------------------------
# OpenAI implementation
# ---------------------------------------------------------------------------

class OpenAIEmbeddingProvider(EmbeddingProvider):
    """
    OpenAI text-embedding-3-small (default) or 3-large.

    Batches API calls in groups of 100 to reduce retry blast radius.
    The OpenAI client is created once and reused (thread-safe for reads).
    """

    _BATCH_SIZE = 100

    def __init__(self, model: str = OPENAI_MODEL_SMALL) -> None:
        self._model = model
        self._client = OpenAI(api_key=settings.openai_api_key)

    @property
    def dimensions(self) -> int:
        return OPENAI_DIMENSIONS_SMALL

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        results: list[list[float]] = []
        for i in range(0, len(texts), self._BATCH_SIZE):
            batch = texts[i : i + self._BATCH_SIZE]
            t0 = time.perf_counter()
            response = self._client.embeddings.create(model=self._model, input=batch)
            logger.debug(
                "embedding_batch",
                model=self._model,
                batch_size=len(batch),
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            )
            results.extend(item.embedding for item in response.data)
        return results

    def embed_query(self, text: str) -> list[float]:
        response = self._client.embeddings.create(model=self._model, input=[text])
        return response.data[0].embedding


# ---------------------------------------------------------------------------
# Registry — maps provider names to classes
# ---------------------------------------------------------------------------

class EmbeddingProviderRegistry:
    """
    Central registry for embedding providers.

    To add Voyage AI:
        EmbeddingProviderRegistry.register("voyage", VoyageEmbeddingProvider)
    Then select it via tenant config:
        get_embedding_provider("voyage")

    No existing code changes required (Open/Closed Principle).
    """

    _registry: dict[str, type[EmbeddingProvider]] = {}
    _instances: dict[str, EmbeddingProvider] = {}

    @classmethod
    def register(cls, name: str, provider_class: type[EmbeddingProvider]) -> None:
        cls._registry[name] = provider_class

    @classmethod
    def get(cls, name: str = "openai") -> EmbeddingProvider:
        """Return a cached singleton for the named provider."""
        if name not in cls._instances:
            provider_class = cls._registry.get(name)
            if provider_class is None:
                raise ValueError(
                    f"Unknown embedding provider '{name}'. "
                    f"Registered: {list(cls._registry)}"
                )
            cls._instances[name] = provider_class()
        return cls._instances[name]


# Built-in registrations — extend here or call register() from plugin code.
EmbeddingProviderRegistry.register("openai", OpenAIEmbeddingProvider)


def get_embedding_provider(provider_name: str = "openai") -> EmbeddingProvider:
    """Module-level convenience wrapper around the registry."""
    return EmbeddingProviderRegistry.get(provider_name)
