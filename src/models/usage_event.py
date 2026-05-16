"""
UsageEvent — per-request cost and token tracking.

One row per LLM call (or embedding batch).
Cost is stored as micro-dollars (integer) to avoid floating-point precision issues:
  cost_usd = cost_microdollars / 1_000_000

Approximate model pricing (as of 2025):
  claude-sonnet-4-6:       $3.00 / 1M input,   $15.00 / 1M output
  claude-opus-4-6:         $15.00 / 1M input,  $75.00 / 1M output
  claude-haiku-4-5-*:      $0.25 / 1M input,   $1.25  / 1M output
  gpt-4o-mini:             $0.15 / 1M input,   $0.60  / 1M output
  text-embedding-3-small:  $0.02 / 1M tokens
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class UsageEvent(Base):
    __tablename__ = "usage_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # "llm_query" | "llm_rewrite" | "embedding" | "reranking"
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Cost in micro-dollars (cost_usd * 1_000_000) — avoids float precision issues
    cost_microdollars: Mapped[int] = mapped_column(BigInteger, default=0)
    # Optional FK to the document being processed (null for query events)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
