"""
ConversationStore — Redis-backed sliding-window conversation memory.

Key schema (all keys TTL-refreshed on every write):
  conv:{id}:messages  — JSON list of last WINDOW_SIZE message dicts
  conv:{id}:summary   — str: periodically-updated conversation arc summary
  conv:{id}:entities  — JSON dict: resolved named entities {"it": "Acme Corp MSA", ...}

Why Redis (not PostgreSQL for the hot path):
  Memory is loaded on every query request (~10ms budget).
  PostgreSQL round-trips add 5-20ms each. Redis is sub-millisecond.
  PostgreSQL is still the durable audit log (ConversationMessage table).
  Redis is ephemeral (TTL) — if it expires, the conversation context resets
  but the audit trail is intact.

TTL: 24 hours. Long enough for a full working session; prevents unbounded growth.
"""

from __future__ import annotations

import json

import redis.asyncio as aioredis

from src.config import settings

_TTL_SECONDS = 86_400       # 24 hours
WINDOW_SIZE  = 10            # max message objects in the sliding window


class ConversationStore:
    """
    All Redis I/O for conversation state.
    Stateless except for the connection pool — safe to share across requests.
    """

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis = aioredis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
        )

    # ------------------------------------------------------------------
    # Message window
    # ------------------------------------------------------------------

    async def get_messages(self, conversation_id: str) -> list[dict]:
        raw = await self._redis.get(f"conv:{conversation_id}:messages")
        return json.loads(raw) if raw else []

    async def append_message(
        self,
        conversation_id: str,
        role:            str,
        content:         str,
        sources:         list | None = None,
    ) -> None:
        key      = f"conv:{conversation_id}:messages"
        messages = await self.get_messages(conversation_id)
        messages.append({
            "role":    role,
            "content": content,
            **({"sources": sources} if sources else {}),
        })
        # Keep only the latest WINDOW_SIZE entries
        if len(messages) > WINDOW_SIZE:
            messages = messages[-WINDOW_SIZE:]
        await self._redis.set(key, json.dumps(messages), ex=_TTL_SECONDS)

    # ------------------------------------------------------------------
    # Summary (updated every 5 turns by QueryPipeline)
    # ------------------------------------------------------------------

    async def get_summary(self, conversation_id: str) -> str:
        return await self._redis.get(f"conv:{conversation_id}:summary") or ""

    async def set_summary(self, conversation_id: str, summary: str) -> None:
        await self._redis.set(
            f"conv:{conversation_id}:summary", summary, ex=_TTL_SECONDS
        )

    # ------------------------------------------------------------------
    # Entity store (for coreference resolution)
    # ------------------------------------------------------------------

    async def get_entities(self, conversation_id: str) -> dict[str, str]:
        raw = await self._redis.get(f"conv:{conversation_id}:entities")
        return json.loads(raw) if raw else {}

    async def update_entities(
        self,
        conversation_id: str,
        new_entities:    dict[str, str],
    ) -> None:
        """Merge new_entities into the existing entity store."""
        existing = await self.get_entities(conversation_id)
        existing.update(new_entities)
        await self._redis.set(
            f"conv:{conversation_id}:entities",
            json.dumps(existing),
            ex=_TTL_SECONDS,
        )

    async def close(self) -> None:
        await self._redis.aclose()
