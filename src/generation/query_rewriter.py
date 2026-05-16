"""
QueryRewriter — improves retrieval by generating query variants.

Why rewriting helps:
  Users rarely phrase questions the same way documents phrase answers.
  "What's the cancellation policy?" ≠ "termination" in an MSA.
  Generating paraphrases with different vocabulary catches matches the
  original query would miss.

Strategy: Multi-Query (safe default)
  - Resolve references from conversation context ("that contract" → "Acme Corp MSA")
  - Generate 1-2 paraphrases using a fast/cheap LLM (Haiku)
  - Always include the original question
  - Total: 2-3 query strings → fed into RetrievalService as variants

The HLD calls for adaptive routing (HyDE for abstract queries, decomposition
for comparisons). That's a straightforward extension: add a classify() step
that picks the rewriting strategy, then call the appropriate method.
For now, multi-query is the lowest-risk general-purpose strategy.
"""

from __future__ import annotations

import json

import structlog

from src.generation.llm_provider import LLMProvider, get_llm_provider, HAIKU

logger = structlog.get_logger()

_REWRITE_SYSTEM = (
    "You are a query expansion assistant. "
    "Given a user question, generate alternative phrasings that capture the same intent "
    "using different vocabulary. Focus on terms likely to appear in formal documents."
)

_REWRITE_USER_TEMPLATE = """\
Original question: {question}

Conversation context (use to resolve references like "it", "that", "this"):
{context_summary}

Generate exactly {n} alternative phrasings of the question.
Return a JSON array of strings only, no explanation.
Example: ["alternative 1", "alternative 2"]
"""


class QueryRewriter:
    """
    Generates query variants for multi-query retrieval.

    Uses a fast/cheap model (Haiku by default) since this runs on every request.
    Gracefully degrades: if rewriting fails, returns the original question only.
    """

    def __init__(
        self,
        llm_provider: LLMProvider,
        num_variants: int = 2,
    ) -> None:
        self._llm         = llm_provider
        self._num_variants = num_variants

    async def rewrite(
        self,
        question:        str,
        context_summary: str = "",
    ) -> list[str]:
        """
        Returns a list starting with the original question followed by variants.
        Always returns at least [question] even if the LLM call fails.
        """
        try:
            variants = await self._generate_variants(question, context_summary)
            # Prepend original so it always gets highest weight in RRF
            return [question] + variants
        except Exception as exc:
            logger.warning("query_rewrite_failed", error=str(exc))
            return [question]

    async def _generate_variants(self, question: str, context_summary: str) -> list[str]:
        user_message = _REWRITE_USER_TEMPLATE.format(
            question=question,
            context_summary=context_summary or "No prior conversation.",
            n=self._num_variants,
        )
        raw, _, _ = await self._llm.complete(
            messages=[{"role": "user", "content": user_message}],
            system=_REWRITE_SYSTEM,
            max_tokens=300,
        )

        # Parse JSON array from response
        raw = raw.strip()
        start, end = raw.find("["), raw.rfind("]")
        if start == -1 or end == -1:
            return []
        variants = json.loads(raw[start : end + 1])
        return [v.strip() for v in variants if isinstance(v, str) and v.strip()]


def build_query_rewriter(num_variants: int = 2) -> QueryRewriter:
    return QueryRewriter(
        llm_provider=get_llm_provider(provider_name="anthropic", model=HAIKU),
        num_variants=num_variants,
    )
