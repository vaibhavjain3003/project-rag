"""
Query API schemas — request and response value objects.

Kept in their own module so the API layer, pipeline, and tests can import
them without pulling in the full pipeline dependency graph.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field


class QueryRequest(BaseModel):
    question:        str              = Field(..., min_length=1, max_length=2_000)
    conversation_id: uuid.UUID | None = Field(None, description="Continue an existing conversation.")
    top_k:           int              = Field(default=10, ge=1, le=50)
    document_ids:    list[uuid.UUID] | None = Field(
        None, description="Restrict retrieval to specific documents."
    )


class SourceChunk(BaseModel):
    document_id:   uuid.UUID
    filename:      str
    chunk_index:   int
    page_numbers:  list[int]
    section_title: str
    text:          str
    score:         float


class QueryResponse(BaseModel):
    answer:          str
    sources:         list[SourceChunk]
    conversation_id: uuid.UUID
    is_degraded:     bool  = False   # True if vector DB was unavailable
    input_tokens:    int
    output_tokens:   int
    model:           str
