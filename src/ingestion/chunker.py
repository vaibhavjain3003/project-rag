"""
Document chunking strategy abstraction.

Design:
  ChunkingConfig       — dataclass capturing all tuning parameters in one place.
  ChunkingStrategy (ABC) — single method: chunk(elements, document_name) → list[dict]
  StructureAwareChunker — default implementation using document structure as boundaries.

Adding a new strategy (e.g. SemanticChunker) requires only a new subclass.
The pipeline receives a ChunkingStrategy and never knows which concrete class it got.

StructureAwareChunker approach:
  Uses Unstructured.io's typed elements (Title, Header → chunk boundaries;
  Table, CodeSnippet → atomic, never split) combined with the contextual header
  trick from Anthropic's "contextual retrieval" research:
    [Document: MSA | Section: 4. Liability | Page: 7-8]
  The header is prepended to every embedding so semantically ambiguous chunks
  carry their document context into the vector space.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import tiktoken

_TOKENIZER = tiktoken.get_encoding("cl100k_base")

_HEADING_TYPES = frozenset({"Title", "Header", "SectionHeader"})
_ATOMIC_TYPES  = frozenset({"Table", "FigureCaption", "PageBreak"})
_CODE_TYPES    = frozenset({"CodeSnippet"})


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ChunkingConfig:
    """
    All tuning parameters for StructureAwareChunker in one immutable object.

    Frozen so instances can be safely shared across threads / tasks.
    """
    target_tokens:  int = 512   # soft target size (embedding model sweet spot)
    max_tokens:     int = 1024  # hard upper limit — split at sentence boundary
    min_tokens:     int = 100   # below this, merge with successor
    overlap_tokens: int = 50    # token overlap between consecutive chunks

    def __post_init__(self) -> None:
        if not (self.min_tokens < self.target_tokens <= self.max_tokens):
            raise ValueError(
                f"Require min_tokens < target_tokens <= max_tokens, "
                f"got {self.min_tokens} / {self.target_tokens} / {self.max_tokens}"
            )


DEFAULT_CONFIG = ChunkingConfig()


# ---------------------------------------------------------------------------
# Chunk value object
# ---------------------------------------------------------------------------

@dataclass
class Chunk:
    text:              str
    chunk_index:       int
    token_count:       int
    char_count:        int
    page_numbers:      list[int] = field(default_factory=list)
    section_title:     str       = ""
    heading_hierarchy: list[str] = field(default_factory=list)
    element_types:     list[str] = field(default_factory=list)
    is_table:          bool      = False
    contextual_header: str       = ""

    def to_dict(self) -> dict:
        return {
            "text":              self.text,
            "chunk_index":       self.chunk_index,
            "token_count":       self.token_count,
            "char_count":        self.char_count,
            "page_numbers":      self.page_numbers,
            "section_title":     self.section_title,
            "heading_hierarchy": self.heading_hierarchy,
            "element_types":     self.element_types,
            "is_table":          self.is_table,
            "contextual_header": self.contextual_header,
            # embedding_text = header + body — this is what gets embedded, not raw text
            "embedding_text": (
                f"{self.contextual_header}\n\n{self.text}".strip()
                if self.contextual_header
                else self.text
            ),
        }


# ---------------------------------------------------------------------------
# Abstract strategy
# ---------------------------------------------------------------------------

class ChunkingStrategy(ABC):

    @abstractmethod
    def chunk(self, elements: list[dict], document_name: str) -> list[dict]:
        """
        Convert a list of parsed document elements into a list of chunk dicts.
        Returns JSON-serialisable dicts (for MinIO artifact caching).
        """


# ---------------------------------------------------------------------------
# Structure-aware implementation
# ---------------------------------------------------------------------------

class StructureAwareChunker(ChunkingStrategy):
    """
    Chunks a document using its structural elements (headings, tables, code)
    as natural boundary signals, with configurable token limits and overlap.
    """

    def __init__(self, config: ChunkingConfig = DEFAULT_CONFIG) -> None:
        self._cfg = config

    def chunk(self, elements: list[dict], document_name: str) -> list[dict]:
        if not elements:
            return []

        builder = _ChunkBuilder(document_name=document_name, cfg=self._cfg)
        for el in elements:
            builder.consume(el)
        builder.flush()

        chunks = builder.chunks
        for i, c in enumerate(chunks):
            c.chunk_index = i
        return [c.to_dict() for c in chunks]


# ---------------------------------------------------------------------------
# Internal builder — separates accumulation state from the public strategy API
# ---------------------------------------------------------------------------

class _ChunkBuilder:
    """
    Stateful accumulator used internally by StructureAwareChunker.

    Kept private: callers interact only with StructureAwareChunker.chunk().
    """

    def __init__(self, document_name: str, cfg: ChunkingConfig) -> None:
        self._doc    = document_name
        self._cfg    = cfg
        self.chunks: list[Chunk] = []

        # Heading context
        self._heading_stack:   list[str] = []
        self._current_section: str       = ""

        # Current accumulator
        self._acc_texts:  list[str] = []
        self._acc_pages:  list[int] = []
        self._acc_types:  list[str] = []
        self._acc_tokens: int       = 0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def consume(self, el: dict) -> None:
        el_type = el.get("type", "Unknown")
        text    = el.get("text", "").strip()
        page    = el.get("metadata", {}).get("page_number")
        if not text:
            return

        if el_type in _HEADING_TYPES:
            self._handle_heading(el_type, text)
        elif el_type in _ATOMIC_TYPES:
            self._handle_atomic(el_type, text, page)
        elif el_type in _CODE_TYPES:
            self._handle_atomic(el_type, text, page)
        else:
            self._handle_narrative(el_type, text, page)

    def flush(self, overlap_tail: str = "") -> None:
        if not self._acc_texts:
            return
        text = "\n\n".join(self._acc_texts)
        if len(text.strip()) < 10:
            self._reset_acc()
            return
        self.chunks.append(self._build_chunk(
            text=text,
            pages=self._acc_pages,
            types=list(set(self._acc_types)),
        ))
        if overlap_tail:
            self._acc_texts  = [overlap_tail]
            self._acc_tokens = _count_tokens(overlap_tail)
            self._acc_pages  = list(set(self._acc_pages))
            self._acc_types  = []
        else:
            self._reset_acc()

    # ------------------------------------------------------------------
    # Private handlers
    # ------------------------------------------------------------------

    def _handle_heading(self, el_type: str, text: str) -> None:
        if self._acc_tokens >= self._cfg.min_tokens:
            self.flush()
        else:
            self._reset_acc()
        # Title resets the full hierarchy; Header pops one level
        if el_type == "Title":
            self._heading_stack.clear()
        elif len(self._heading_stack) > 1:
            self._heading_stack.pop()
        self._heading_stack.append(text)
        self._current_section = text

    def _handle_atomic(self, el_type: str, text: str, page: int | None) -> None:
        if self._acc_texts:
            self.flush()
        self.chunks.append(self._build_chunk(
            text=text,
            pages=[page] if page else [],
            types=[el_type],
            is_table=(el_type == "Table"),
        ))

    def _handle_narrative(self, el_type: str, text: str, page: int | None) -> None:
        el_tokens = _count_tokens(text)

        # Single element exceeds hard limit — split at sentence boundaries
        if el_tokens > self._cfg.max_tokens:
            if self._acc_texts:
                self.flush()
            for sub in _split_at_sentences(text, self._cfg.max_tokens):
                self._try_merge_or_append(sub, el_type, page)
            return

        # Would exceed soft target — flush with overlap, then start fresh
        if (
            self._acc_tokens + el_tokens > self._cfg.target_tokens
            and self._acc_tokens >= self._cfg.min_tokens
        ):
            self.flush(overlap_tail=self._overlap_tail())

        self._acc_texts.append(text)
        self._acc_types.append(el_type)
        self._acc_tokens += el_tokens
        if page:
            self._acc_pages.append(page)

    def _try_merge_or_append(self, text: str, el_type: str, page: int | None) -> None:
        tok = _count_tokens(text)
        if tok < self._cfg.min_tokens and self.chunks:
            prev = self.chunks[-1]
            merged = prev.text + "\n\n" + text
            if _count_tokens(merged) <= self._cfg.max_tokens:
                self.chunks[-1] = self._build_chunk(
                    text=merged,
                    pages=prev.page_numbers,
                    types=prev.element_types,
                    chunk_index=prev.chunk_index,
                )
                return
        self.chunks.append(self._build_chunk(
            text=text,
            pages=[page] if page else [],
            types=[el_type],
        ))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _overlap_tail(self) -> str:
        full   = "\n\n".join(self._acc_texts)
        tokens = _TOKENIZER.encode(full)
        if len(tokens) <= self._cfg.overlap_tokens:
            return full
        return _TOKENIZER.decode(tokens[-self._cfg.overlap_tokens :])

    def _reset_acc(self) -> None:
        self._acc_texts  = []
        self._acc_pages  = []
        self._acc_types  = []
        self._acc_tokens = 0

    def _build_chunk(
        self,
        text:        str,
        pages:       list[int],
        types:       list[str],
        is_table:    bool = False,
        chunk_index: int  = -1,
    ) -> Chunk:
        header = _build_contextual_header(
            document_name=self._doc,
            section_title=self._current_section,
            pages=pages,
        )
        return Chunk(
            text=text,
            chunk_index=chunk_index if chunk_index >= 0 else len(self.chunks),
            token_count=_count_tokens(text),
            char_count=len(text),
            page_numbers=sorted(set(pages)),
            section_title=self._current_section,
            heading_hierarchy=list(self._heading_stack),
            element_types=types,
            is_table=is_table,
            contextual_header=header,
        )


# ---------------------------------------------------------------------------
# Module-level pure utilities
# ---------------------------------------------------------------------------

def _count_tokens(text: str) -> int:
    return len(_TOKENIZER.encode(text))


def _split_at_sentences(text: str, max_tokens: int) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks, current, current_tok = [], [], 0
    for sentence in sentences:
        tok = _count_tokens(sentence)
        if current_tok + tok > max_tokens and current:
            chunks.append(" ".join(current))
            current, current_tok = [], 0
        current.append(sentence)
        current_tok += tok
    if current:
        chunks.append(" ".join(current))
    return chunks


def _build_contextual_header(
    document_name: str,
    section_title: str,
    pages: list[int],
) -> str:
    """
    [Document: MSA | Section: 4. Liability | Page: 7-8]
    Prepended to every embedding_text so the vector encodes document context.
    """
    parts = [f"Document: {document_name}"]
    if section_title:
        parts.append(f"Section: {section_title}")
    if pages:
        page_str = f"{min(pages)}-{max(pages)}" if len(pages) > 1 else str(pages[0])
        parts.append(f"Page: {page_str}")
    return "[" + " | ".join(parts) + "]"
