"""
CitationHandler — post-processes LLM output to extract and validate citations.

Pipeline:
  1. extract_citations(): parse [SRC_N] refs from the raw answer text.
  2. validate_answer():   remove or replace out-of-range [SRC_N] refs.
  3. build_sources():     return structured Citation objects for the API response.

Why post-generation validation matters:
  LLMs occasionally hallucinate source numbers (e.g. [SRC_7] when only 3 sources
  exist) or cite the wrong source for a claim. Validation catches these before
  they reach the user. We remove invalid refs rather than erroring — a partial
  answer with correct citations is better than no answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.generation.context_optimizer import ContextSource

_CITATION_PATTERN = re.compile(r"\[SRC_(\d+)\]")


@dataclass
class Citation:
    source_id:     int
    document_id:   str
    filename:      str
    chunk_index:   int
    page_numbers:  list[int]
    section_title: str
    text:          str          # chunk text for display / highlighting
    score:         float


class CitationHandler:
    """Stateless — safe to share across requests."""

    def extract_citations(
        self,
        answer:  str,
        sources: list[ContextSource],
    ) -> list[Citation]:
        """
        Return one Citation object per unique source referenced in the answer,
        in the order they first appear.
        """
        source_map  = {src.source_id: src for src in sources}
        seen:  set[int]    = set()
        result: list[Citation] = []

        for match in _CITATION_PATTERN.finditer(answer):
            n = int(match.group(1))
            if n not in seen and n in source_map:
                seen.add(n)
                r = source_map[n].search_result
                result.append(Citation(
                    source_id=n,
                    document_id=r.document_id,
                    filename=r.filename,
                    chunk_index=r.chunk_index,
                    page_numbers=r.page_numbers,
                    section_title=r.section_title,
                    text=r.text,
                    score=r.score,
                ))
        return result

    def validate_answer(self, answer: str, valid_ids: set[int]) -> str:
        """
        Remove [SRC_N] references where N is not in valid_ids.
        Keeps the surrounding text intact.
        """
        def replace(match: re.Match) -> str:
            n = int(match.group(1))
            return match.group(0) if n in valid_ids else ""

        return _CITATION_PATTERN.sub(replace, answer).strip()
