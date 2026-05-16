"""
QueryPipeline — full query pipeline orchestrator.

This is the heart of Phase 3. It wires every component together via DI
and executes the following DAG on each request:

  1. Cache check         — exact-match Redis lookup
  2. Memory load         — conversation context from Redis
  3. Query rewriting     — 2-3 variants via Haiku
  4. Hybrid retrieval    — vector + keyword (stub) → RRF fusion → reranker
  5. Context optimisation— token-budget, lost-in-middle ordering
  6. LLM generation      — Claude Sonnet with full prompt + citation instructions
  7. Citation validation — strip out-of-range [SRC_N] refs
  8. Memory update       — append exchange to Redis + PG (async, non-blocking)
  9. Cache write         — store response for repeated questions

stream() follows the same DAG but replaces step 6 with a streaming LLM call,
yielding SSE-formatted JSON events to the HTTP handler.

SRP enforcement:
  This class orchestrates — it does not implement any individual step.
  All domain logic lives in the injected collaborators.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import AsyncIterator

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from src.billing.usage_tracker import get_usage_tracker
from src.core.tenant_context import TenantContext
from src.generation.context_optimizer import ContextOptimizer
from src.generation.generator import Generator, GenerationRequest
from src.generation.query_rewriter import QueryRewriter
from src.memory.memory_service import MemoryService
from src.query.cache import QueryCache
from src.query.schemas import QueryRequest, QueryResponse, SourceChunk
from src.retrieval.retrieval_service import RetrievalService

logger = structlog.get_logger()


class QueryPipeline:

    def __init__(
        self,
        retrieval_service:  RetrievalService,
        memory_service:     MemoryService,
        context_optimizer:  ContextOptimizer,
        query_rewriter:     QueryRewriter,
        generator:          Generator,
        cache:              QueryCache,
    ) -> None:
        self._retrieval  = retrieval_service
        self._memory     = memory_service
        self._optimizer  = context_optimizer
        self._rewriter   = query_rewriter
        self._generator  = generator
        self._cache      = cache

    # ------------------------------------------------------------------
    # Blocking response
    # ------------------------------------------------------------------

    async def run(
        self,
        request: QueryRequest,
        tenant:  TenantContext,
        db:      AsyncSession,
    ) -> QueryResponse:
        log = logger.bind(tenant_id=str(tenant.tenant_id), question=request.question[:80])

        # 1. Cache check
        cached = await self._cache.get(str(tenant.tenant_id), request.question)
        if cached:
            log.info("query_cache_hit")
            return cached

        # 2. Resolve / create conversation
        conversation_id, is_new = await self._memory.get_or_create_conversation(
            conversation_id=request.conversation_id,
            tenant_id=tenant.tenant_id,
            first_question=request.question,
            db=db,
        )

        # 3. Load memory context
        context = await self._memory.load_context(conversation_id)

        # 4. Query rewriting (gracefully degrades to original question on failure)
        query_variants = await self._rewriter.rewrite(
            question=request.question,
            context_summary=context.summary,
        )
        log.info("query_rewritten", variants=len(query_variants))

        # 5. Hybrid retrieval
        document_ids = [str(d) for d in request.document_ids] if request.document_ids else None
        results, is_degraded = await self._retrieval.search(
            queries=query_variants,
            tenant_id=str(tenant.tenant_id),
            top_k=request.top_k,
            document_ids=document_ids,
        )
        log.info("retrieval_done", results=len(results), degraded=is_degraded)

        # 6. Context window optimisation
        sources = self._optimizer.optimize(results)

        # 7. LLM generation
        gen_request = GenerationRequest(
            question=request.question,
            sources=sources,
            conversation_history=context.messages,
            tenant_config=tenant.config,
        )
        gen_response = await self._generator.generate(gen_request)

        # 8. Build API response
        response = QueryResponse(
            answer=gen_response.answer,
            sources=[
                SourceChunk(
                    document_id=uuid.UUID(c.document_id),
                    filename=c.filename,
                    chunk_index=c.chunk_index,
                    page_numbers=c.page_numbers,
                    section_title=c.section_title,
                    text=c.text,
                    score=c.score,
                )
                for c in gen_response.citations
            ],
            conversation_id=conversation_id,
            is_degraded=is_degraded,
            input_tokens=gen_response.input_tokens,
            output_tokens=gen_response.output_tokens,
            model=gen_response.model,
        )

        # 9. Background: persist exchange + update cache
        asyncio.create_task(
            self._post_response(
                conversation_id=conversation_id,
                question=request.question,
                answer=gen_response.answer,
                citations=gen_response.citations,
                tenant_id=str(tenant.tenant_id),
                db=db,
                response=response,
            )
        )

        return response

    # ------------------------------------------------------------------
    # Streaming response (SSE)
    # ------------------------------------------------------------------

    async def stream(
        self,
        request: QueryRequest,
        tenant:  TenantContext,
        db:      AsyncSession,
    ) -> AsyncIterator[str]:
        """
        Yields SSE-formatted JSON strings:
          {"type": "chunk",   "content": "text delta"}
          {"type": "sources", "sources": [...]}
          {"type": "done",    "conversation_id": "...", "is_degraded": bool}
        """
        # Steps 1-6 are identical to run() — pre-generation is not streamed
        conversation_id, _ = await self._memory.get_or_create_conversation(
            conversation_id=request.conversation_id,
            tenant_id=tenant.tenant_id,
            first_question=request.question,
            db=db,
        )
        context        = await self._memory.load_context(conversation_id)
        query_variants = await self._rewriter.rewrite(request.question, context.summary)

        document_ids = [str(d) for d in request.document_ids] if request.document_ids else None
        results, is_degraded = await self._retrieval.search(
            queries=query_variants,
            tenant_id=str(tenant.tenant_id),
            top_k=request.top_k,
            document_ids=document_ids,
        )

        sources = self._optimizer.optimize(results)

        gen_request = GenerationRequest(
            question=request.question,
            sources=sources,
            conversation_history=context.messages,
            tenant_config=tenant.config,
        )

        # Stream the LLM response token by token
        full_answer = []
        async for delta in self._generator.stream(gen_request):
            full_answer.append(delta)
            yield json.dumps({"type": "chunk", "content": delta})

        # Post-stream: validate citations, build source list
        from src.generation.citation_handler import CitationHandler
        handler   = CitationHandler()
        answer    = "".join(full_answer)
        valid_ids = {src.source_id for src in sources}
        answer    = handler.validate_answer(answer, valid_ids)
        citations = handler.extract_citations(answer, sources)

        source_dicts = [
            {
                "document_id":   c.document_id,
                "filename":      c.filename,
                "chunk_index":   c.chunk_index,
                "page_numbers":  c.page_numbers,
                "section_title": c.section_title,
                "text":          c.text,
                "score":         c.score,
            }
            for c in citations
        ]
        yield json.dumps({"type": "sources", "sources": source_dicts})
        yield json.dumps({
            "type":            "done",
            "conversation_id": str(conversation_id),
            "is_degraded":     is_degraded,
        })

        # Background: persist exchange
        asyncio.create_task(self._memory.append_exchange(
            conversation_id=conversation_id,
            question=request.question,
            answer=answer,
            sources=source_dicts,
            db=db,
        ))

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _post_response(
        self,
        conversation_id: uuid.UUID,
        question:        str,
        answer:          str,
        citations:       list,
        tenant_id:       str,
        db:              AsyncSession,
        response:        QueryResponse,
    ) -> None:
        """
        Background tasks after the response is returned:
          - Persist exchange to Redis + PG
          - Update entity store
          - Write to cache
        Errors here are logged but don't fail the request.
        """
        try:
            source_dicts = [
                {
                    "document_id":   str(c.document_id),
                    "filename":      c.filename,
                    "chunk_index":   c.chunk_index,
                    "page_numbers":  c.page_numbers,
                    "section_title": c.section_title,
                }
                for c in citations
            ]
            await self._memory.append_exchange(conversation_id, question, answer, source_dicts, db)
            await self._memory.extract_and_store_entities(conversation_id, question, answer, citations)
            await self._cache.set(tenant_id, question, response)

            # Emit cost event — non-blocking, errors are swallowed inside record()
            tenant_uuid = uuid.UUID(tenant_id) if isinstance(tenant_id, str) else tenant_id
            await get_usage_tracker().record(
                db=db,
                tenant_id=tenant_uuid,
                event_type="llm_query",
                model=response.model,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
            )
        except Exception as exc:
            logger.error("post_response_failed", error=str(exc))


# ---------------------------------------------------------------------------
# Default factory
# ---------------------------------------------------------------------------

def build_query_pipeline() -> QueryPipeline:
    """
    Wire the production query pipeline.
    Each collaborator's factory handles its own defaults.
    Swapping components (e.g. Cohere reranker, Voyage embeddings) requires
    changing the relevant factory — nothing here changes.
    """
    from src.generation.generator import build_generator
    from src.generation.query_rewriter import build_query_rewriter
    from src.memory.memory_service import get_memory_service
    from src.query.cache import get_query_cache
    from src.retrieval.retrieval_service import build_retrieval_service

    return QueryPipeline(
        retrieval_service=build_retrieval_service(),
        memory_service=get_memory_service(),
        context_optimizer=ContextOptimizer(),
        query_rewriter=build_query_rewriter(),
        generator=build_generator(),
        cache=get_query_cache(),
    )
