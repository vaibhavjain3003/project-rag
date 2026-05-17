"""
Document parser abstraction.

Design:
  DocumentParser (ABC)   — single method: parse(content, filename) → list[dict]
  UnstructuredParser     — Unstructured.io impl; outputs typed elements (Title,
                           NarrativeText, Table, …) that feed structure-aware chunking.
  PlainTextParser        — pure-Python UTF-8 fallback; no external dependency.
  ParserRegistry         — maps file extensions → parser instances.

Adding a new parser (e.g. EmailParser for .eml):
  1. Subclass DocumentParser, implement parse().
  2. ParserRegistry.register(".eml", EmailParser())
  No other code changes required.

Element dict schema (JSON-serialisable for MinIO caching):
  {
    "type": "Title" | "NarrativeText" | "Table" | "ListItem" | ...,
    "text": str,
    "metadata": {
      "page_number": int | None,
      "filename":    str,
      "filetype":    str,
      "section":     str | None
    }
  }
"""

from __future__ import annotations

import io
from abc import ABC, abstractmethod
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

_EXT_TO_MIME: dict[str, str] = {
    ".pdf":  "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc":  "application/msword",
    ".html": "text/html",
    ".htm":  "text/html",
    ".txt":  "text/plain",
    ".md":   "text/markdown",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv":  "text/csv",
}


# ---------------------------------------------------------------------------
# Abstract interface
# ---------------------------------------------------------------------------

class DocumentParser(ABC):
    """
    Contract for all document parsers.

    Implementors must be stateless (or treat state as read-only config)
    so a single parser instance can be shared across concurrent tasks.
    """

    @abstractmethod
    def parse(self, content: bytes, filename: str) -> list[dict]:
        """
        Convert raw file bytes into a list of structured element dicts.

        Returns an empty list if the document contains no extractable text.
        Never raises — implementations should catch and log internal errors,
        falling back to whatever partial output is available.
        """


# ---------------------------------------------------------------------------
# Unstructured.io implementation
# ---------------------------------------------------------------------------

class UnstructuredParser(DocumentParser):
    """
    Layout-aware parser backed by Unstructured.io.

    Outputs typed elements (Title, NarrativeText, Table, ListItem, …) that
    the StructureAwareChunker uses as chunk-boundary signals.

    Strategy:
      "hi_res" for PDFs — better heading/table detection (slower).
      "fast"   for everything else.
    """

    def parse(self, content: bytes, filename: str) -> list[dict]:
        try:
            from unstructured.partition.auto import partition
        except ImportError:
            logger.warning("unstructured not installed — delegating to PlainTextParser")
            return PlainTextParser().parse(content, filename)

        suffix = Path(filename).suffix.lower()
        content_type = _EXT_TO_MIME.get(suffix)
        strategy = "hi_res" if suffix == ".pdf" else "fast"

        try:
            elements = partition(
                file=io.BytesIO(content),
                content_type=content_type,
                metadata_filename=filename,
                strategy=strategy,
                include_page_breaks=True,
            )
        except Exception as exc:
            logger.error("unstructured_parse_error", filename=filename, error=str(exc))
            return PlainTextParser().parse(content, filename)

        result = [
            {
                "type": el.to_dict().get("type", "Unknown"),
                "text": str(el.text or "").strip(),
                "metadata": {
                    "page_number": getattr(el.metadata, "page_number", None),
                    "filename":    filename,
                    "filetype":    content_type or "unknown",
                    "section":     getattr(el.metadata, "section", None),
                },
            }
            for el in elements
            if str(el.text or "").strip()
        ]
        logger.info("unstructured_parse_done", filename=filename, element_count=len(result))
        return result


# ---------------------------------------------------------------------------
# Plain-text fallback
# ---------------------------------------------------------------------------

class PlainTextParser(DocumentParser):
    """
    Minimal UTF-8 parser — no external dependencies.

    Treats the entire file as a single NarrativeText block.
    Used as the fallback when Unstructured.io is unavailable or fails.
    """

    def parse(self, content: bytes, filename: str) -> list[dict]:
        text = content.decode("utf-8", errors="replace").strip()
        if not text:
            return []
        return [{
            "type": "NarrativeText",
            "text": text,
            "metadata": {
                "page_number": None,
                "filename":    filename,
                "filetype":    "text/plain",
                "section":     None,
            },
        }]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class ParserRegistry:
    """
    Maps file extensions to DocumentParser instances.

    Default mappings are set at the bottom of this module.
    Callers register custom parsers at application startup:
        ParserRegistry.register(".eml", EmailParser())
    """

    _registry: dict[str, DocumentParser] = {}
    _default: DocumentParser = PlainTextParser()

    @classmethod
    def register(cls, extension: str, parser: DocumentParser) -> None:
        cls._registry[extension.lower()] = parser

    @classmethod
    def get(cls, filename: str) -> DocumentParser:
        ext = Path(filename).suffix.lower()
        return cls._registry.get(ext, cls._default)


# Default registrations — all rich formats go through UnstructuredParser.
_unstructured = UnstructuredParser()
for _ext in (".pdf", ".docx", ".doc", ".html", ".htm", ".pptx", ".xlsx"):
    ParserRegistry.register(_ext, _unstructured)

# Plain text formats use the lightweight parser.
_plain = PlainTextParser()
for _ext in (".txt", ".md", ".csv"):
    ParserRegistry.register(_ext, _plain)
