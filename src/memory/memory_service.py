"""
MemoryService — orchestrates conversation memory across Redis and PostgreSQL.

Two-layer persistence:
  Redis (ConversationStore)  — hot path: sliding window, entity store, summary.
                               Sub-millisecond reads on every query request.
  PostgreSQL (ConversationMessage) — cold audit trail: immutable record of every exchange.
                               Written async after responding (non-blocking).

ConversationContext is the value object passed into the query pipeline.
It carries everything needed for: reference resolution, conversation continuity,
and system-prompt personalisation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.memory.conversation_store import ConversationStore
from src.models.conversation import Conversation, ConversationMessage

logger = structlog.get_logger()


@dataclass
class ConversationContext:
    """Read-only snapshot of conversation state for the current turn."""
    conversation_id: uuid.UUID
    messages:        list[dict]       # sliding window (up to WINDOW_SIZE)
    entities:        dict[str, str]   # entity store for coreference resolution
    summary:         str              # conversation arc summary
    is_new:          bool = False     # True if we just created this conversation


class MemoryService:
    """
    Manages conversation lifecycle and memory hydration.

    Depends on:
      ConversationStore — all Redis operations (injected for testability)
      AsyncSession      — received per-call (not stored) so the unit of work is caller-controlled
    """

    def __init__(self, store: ConversationStore) -> None:
        self._store = store

    # ------------------------------------------------------------------
    # Conversation creation / lookup
    # ------------------------------------------------------------------

    async def get_or_create_conversation(
        self,
        conversation_id: uuid.UUID | None,
        tenant_id:       uuid.UUID,
        first_question:  str,
        db:              AsyncSession,
    ) -> tuple[uuid.UUID, bool]:
        """
        Resolve or create a Conversation record.

        Returns (conversation_id, is_new).
        """
        if conversation_id:
            result = await db.execute(
                select(Conversation).where(
                    Conversation.id        == conversation_id,
                    Conversation.tenant_id == tenant_id,
                )
            )
            existing = result.scalar_one_or_none()
            if existing:
                return existing.id, False
            # Provided ID doesn't exist for this tenant → create a new one
            logger.warning("conversation_id_not_found", id=str(conversation_id))

        convo = Conversation(
            tenant_id=tenant_id,
            title=first_question[:200],
        )
        db.add(convo)
        await db.commit()
        await db.refresh(convo)
        return convo.id, True

    # ------------------------------------------------------------------
    # Context loading (hot path — Redis)
    # ------------------------------------------------------------------

    async def load_context(self, conversation_id: uuid.UUID) -> ConversationContext:
        cid = str(conversation_id)
        messages, entities, summary = (
            await self._store.get_messages(cid),
            await self._store.get_entities(cid),
            await self._store.get_summary(cid),
        )
        # Convert stored messages to LLM-compatible format (strip sources key)
        llm_messages = [
            {"role": m["role"], "content": m["content"]}
            for m in messages
        ]
        return ConversationContext(
            conversation_id=conversation_id,
            messages=llm_messages,
            entities=entities,
            summary=summary,
        )

    # ------------------------------------------------------------------
    # Exchange persistence (called after generation)
    # ------------------------------------------------------------------

    async def append_exchange(
        self,
        conversation_id: uuid.UUID,
        question:        str,
        answer:          str,
        sources:         list,        # list of Citation-like dicts for audit
        db:              AsyncSession,
    ) -> None:
        """
        Persist one Q&A exchange to Redis (hot) and PostgreSQL (audit).
        Called after the response is sent — non-blocking from the user's perspective.
        """
        cid = str(conversation_id)

        # Redis: append user and assistant turns
        await self._store.append_message(cid, "user", question)
        await self._store.append_message(cid, "assistant", answer, sources=sources)

        # PostgreSQL: immutable audit log
        db.add(ConversationMessage(
            conversation_id=conversation_id,
            role="user",
            content=question,
        ))
        db.add(ConversationMessage(
            conversation_id=conversation_id,
            role="assistant",
            content=answer,
            sources=sources or None,
        ))
        await db.commit()
        logger.debug("exchange_persisted", conversation_id=cid)

    # ------------------------------------------------------------------
    # Entity extraction helper (called from QueryPipeline after generation)
    # ------------------------------------------------------------------

    async def extract_and_store_entities(
        self,
        conversation_id: uuid.UUID,
        question:        str,
        answer:          str,
        citations:       list,
    ) -> None:
        """
        Extract named entities from citations and store for coreference resolution.
        Lightweight: pulls filenames + section titles — no extra LLM call.
        """
        entities: dict[str, str] = {}
        for citation in citations:
            # Map common pronouns to document names based on what was cited
            doc_name = getattr(citation, "filename", "")
            if doc_name:
                # Store the last-mentioned document as the referent for "it" / "this"
                entities["it"]       = doc_name
                entities["this"]     = doc_name
                entities["the document"] = doc_name
        if entities:
            await self._store.update_entities(str(conversation_id), entities)


# ---------------------------------------------------------------------------
# Module-level singleton (one Redis connection pool for the application)
# ---------------------------------------------------------------------------

_store   = ConversationStore()
_service = MemoryService(store=_store)


def get_memory_service() -> MemoryService:
    return _service
