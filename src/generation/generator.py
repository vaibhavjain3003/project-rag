"""
Generator — LLM answer generation with citation support.

Design:
  Generator receives ALL its dependencies via constructor (DI).
  generate() for blocking requests; stream() for SSE responses.

  Responsibilities:
    1. Build the full prompt (delegates to PromptBuilder).
    2. Call the LLM (delegates to LLMProvider).
    3. Validate citations (delegates to CitationHandler).
    4. Return a structured GenerationResponse that includes token counts.

  Nothing here knows about HTTP, Redis, or PostgreSQL.
  Cost tracking: callers receive (input_tokens, output_tokens, model) and
  pass them to UsageTracker — keeping Generator free of infrastructure concerns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import AsyncIterator

import structlog

from src.generation.citation_handler import Citation, CitationHandler
from src.generation.context_optimizer import ContextSource
from src.generation.llm_provider import LLMProvider, get_llm_provider
from src.generation.prompt_builder import PromptBuilder

logger = structlog.get_logger()


# ---------------------------------------------------------------------------
# Data transfer objects
# ---------------------------------------------------------------------------

@dataclass
class GenerationRequest:
    question:             str
    sources:              list[ContextSource]
    conversation_history: list[dict]          = field(default_factory=list)
    max_answer_tokens:    int                 = 2_000
    tenant_config:        dict                = field(default_factory=dict)


@dataclass
class GenerationResponse:
    answer:        str
    citations:     list[Citation]
    model:         str
    input_tokens:  int
    output_tokens: int


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

class Generator:
    """
    Orchestrates prompt construction → LLM call → citation validation.
    """

    def __init__(
        self,
        llm_provider:     LLMProvider,
        prompt_builder:   PromptBuilder,
        citation_handler: CitationHandler,
    ) -> None:
        self._llm             = llm_provider
        self._prompt_builder  = prompt_builder
        self._citation_handler = citation_handler

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        """Blocking generation — returns the complete response."""
        system   = self._prompt_builder.build_system_prompt(request.tenant_config)
        messages = self._prompt_builder.build_messages(
            question=request.question,
            sources=request.sources,
            conversation_history=request.conversation_history,
        )

        raw_answer, input_tokens, output_tokens = await self._llm.complete(
            messages=messages,
            system=system,
            max_tokens=request.max_answer_tokens,
        )

        valid_ids  = {src.source_id for src in request.sources}
        answer     = self._citation_handler.validate_answer(raw_answer, valid_ids)
        citations  = self._citation_handler.extract_citations(answer, request.sources)

        logger.info(
            "generation_done",
            sources_provided=len(request.sources),
            citations_used=len(citations),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

        model_name = getattr(self._llm, "_model", "unknown")
        return GenerationResponse(
            answer=answer,
            citations=citations,
            model=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    async def stream(self, request: GenerationRequest) -> AsyncIterator[str]:
        """
        Streaming generation.
        Yields raw text deltas from the LLM.
        Caller is responsible for accumulating the full answer and post-processing.
        """
        system   = self._prompt_builder.build_system_prompt(request.tenant_config)
        messages = self._prompt_builder.build_messages(
            question=request.question,
            sources=request.sources,
            conversation_history=request.conversation_history,
        )
        async for delta in self._llm.stream(
            messages=messages,
            system=system,
            max_tokens=request.max_answer_tokens,
        ):
            yield delta


# ---------------------------------------------------------------------------
# Default factory
# ---------------------------------------------------------------------------

def build_generator(provider_name: str = "anthropic", model: str | None = None) -> Generator:
    return Generator(
        llm_provider=get_llm_provider(provider_name=provider_name, model=model),
        prompt_builder=PromptBuilder(),
        citation_handler=CitationHandler(),
    )
