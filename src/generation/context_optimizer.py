"""
ContextOptimizer — selects and orders chunks within a token budget.

Two responsibilities:
  1. Budget: trim the result list so the concatenated context fits within
     max_tokens, leaving headroom for the question and system prompt.
  2. Order: place the best chunks at the beginning AND end of the context
     window, not in the middle. LLMs suffer from "lost-in-the-middle"
     degradation — they attend more to edge positions. This ordering costs
     nothing and meaningfully improves answer quality on longer contexts.

ContextSource is the value object shared between ContextOptimizer,
PromptBuilder, and CitationHandler.
"""

from __future__ import annotations

from dataclasses import dataclass

import tiktoken

from src.retrieval.searcher import SearchResult

_TOKENIZER = tiktoken.get_encoding("cl100k_base")

DEFAULT_MAX_CONTEXT_TOKENS = 12_000
# Leave room for system prompt + question + answer + formatting
_RESERVED_TOKENS = 3_000


@dataclass
class ContextSource:
    """One source chunk as seen by the generation layer."""
    source_id:     int           # 1-indexed; maps to [SRC_N] in the answer
    search_result: SearchResult


class ContextOptimizer:
    """
    Converts a ranked list of SearchResults into a token-budgeted,
    optimally-ordered list of ContextSources.
    """

    def __init__(self, max_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS) -> None:
        self._max_tokens = max_tokens

    def optimize(self, results: list[SearchResult]) -> list[ContextSource]:
        """
        Select chunks that fit within the token budget, then reorder for
        lost-in-middle mitigation.

        Args:
            results: Ranked results (best first) from the retrieval pipeline.

        Returns:
            ContextSource list ordered for LLM consumption:
            [best, 3rd, 5th, ..., 6th, 4th, 2nd]  ← edges get best chunks
        """
        budget     = self._max_tokens - _RESERVED_TOKENS
        selected:  list[SearchResult] = []
        used_docs: set[str] = set()
        total_tokens = 0

        for result in results:
            chunk_tokens = _count_tokens(result.text)
            if total_tokens + chunk_tokens > budget:
                break
            selected.append(result)
            used_docs.add(result.document_id)
            total_tokens += chunk_tokens

        # Lost-in-middle mitigation: interleave best chunks to edges
        reordered = _interleave_to_edges(selected)

        return [
            ContextSource(source_id=i + 1, search_result=r)
            for i, r in enumerate(reordered)
        ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _count_tokens(text: str) -> int:
    return len(_TOKENIZER.encode(text))


def _interleave_to_edges(items: list) -> list:
    """
    Redistribute items so the highest-scoring ones sit at the edges.

    [1, 2, 3, 4, 5, 6] → [1, 3, 5, 6, 4, 2]
                           ^─start─^  ^─end─^

    Rationale: LLMs attend better to tokens at the start and end of a
    long context. Scores come from RRF fusion, so lower index = better rank.
    """
    if len(items) <= 3:
        return items
    start, end = [], []
    for i, item in enumerate(items):
        if i % 2 == 0:
            start.append(item)
        else:
            end.append(item)
    return start + list(reversed(end))
