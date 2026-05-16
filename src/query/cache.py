"""
QueryCache — exact-match query cache in Redis.

Cache key: sha256(lowercase(question)) scoped to tenant_id.
This is intentionally simple: exact-match, not semantic similarity.
Semantic cache (embedding-based, threshold 0.95) is a Phase 4 optimisation —
the interface here already supports it without changing callers.

TTL: 1 hour. Short enough to pick up document updates within an hour.
Invalidation: when a document is updated, purge cache entries that cited
chunks from it. Currently documented as a TODO (Phase 4).
"""

from __future__ import annotations

import hashlib
import json

import redis.asyncio as aioredis

from src.config import settings
from src.query.schemas import QueryResponse

_TTL_SECONDS = 3_600  # 1 hour


class QueryCache:

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis = aioredis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
        )

    async def get(self, tenant_id: str, question: str) -> QueryResponse | None:
        key = self._key(tenant_id, question)
        raw = await self._redis.get(key)
        if raw is None:
            return None
        try:
            return QueryResponse.model_validate(json.loads(raw))
        except Exception:
            return None

    async def set(self, tenant_id: str, question: str, response: QueryResponse) -> None:
        key = self._key(tenant_id, question)
        await self._redis.set(
            key,
            response.model_dump_json(),
            ex=_TTL_SECONDS,
        )

    async def invalidate(self, tenant_id: str, question: str) -> None:
        await self._redis.delete(self._key(tenant_id, question))

    @staticmethod
    def _key(tenant_id: str, question: str) -> str:
        q_hash = hashlib.sha256(question.strip().lower().encode()).hexdigest()
        return f"qcache:{tenant_id}:{q_hash}"


# Module-level singleton
_cache = QueryCache()


def get_query_cache() -> QueryCache:
    return _cache
