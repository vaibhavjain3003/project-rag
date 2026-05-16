"""
UsageTracker — async, fire-and-forget per-request cost recording.

Design:
  - Every LLM call (generate / rewrite) emits a UsageEvent.
  - Written to PostgreSQL via asyncio.create_task — never blocks the response path.
  - Errors are logged but never propagate to the caller.
  - Cost is computed here using a static price table (updated per model release).

Cost table (micro-dollars per token):
  input_upmd  = input cost per 1M tokens, scaled by 1e6 (= cost per token in μUSD * 1e6 / 1e6)
  stored as integers; final cost = (upmd * tokens) // 1_000_000
"""

from __future__ import annotations

import uuid
from typing import Optional

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.usage_event import UsageEvent

logger = structlog.get_logger()


# ---------------------------------------------------------------------------
# Price table  (μUSD per token = USD/1M)
# Expressed as integers to keep arithmetic exact.
# ---------------------------------------------------------------------------

_INPUT_UPMD:  dict[str, int] = {
    "claude-sonnet-4-6":          3_000,
    "claude-opus-4-6":           15_000,
    "claude-haiku-4-5-20251001":    250,
    "gpt-4o-mini":                  150,
    "gpt-4o":                     5_000,
    # Embedding models billed on input only
    "text-embedding-3-small":        20,
    "text-embedding-3-large":       130,
    "voyage-3-large":               120,
}

_OUTPUT_UPMD: dict[str, int] = {
    "claude-sonnet-4-6":         15_000,
    "claude-opus-4-6":           75_000,
    "claude-haiku-4-5-20251001":  1_250,
    "gpt-4o-mini":                  600,
    "gpt-4o":                    15_000,
}


def compute_cost_microdollars(
    model:         str,
    input_tokens:  int,
    output_tokens: int = 0,
) -> int:
    """
    Returns cost in micro-dollars (1 USD = 1_000_000 μUSD).

    Example: 1000 input + 500 output with claude-sonnet-4-6
        = (3_000 * 1000 + 15_000 * 500) / 1_000_000
        = 10_500_000 / 1_000_000  ≈ 10 μUSD  (i.e. $0.000010)
    """
    in_cost  = _INPUT_UPMD.get(model, 0)
    out_cost = _OUTPUT_UPMD.get(model, 0)
    return (in_cost * input_tokens + out_cost * output_tokens) // 1_000


# ---------------------------------------------------------------------------
# UsageTracker
# ---------------------------------------------------------------------------

class UsageTracker:
    """
    Records a single usage event to PostgreSQL.

    Instantiate once per application (singleton) or per request (cheap).
    """

    async def record(
        self,
        db:            AsyncSession,
        tenant_id:     uuid.UUID,
        event_type:    str,
        model:         Optional[str]      = None,
        input_tokens:  int                = 0,
        output_tokens: int                = 0,
        document_id:   Optional[uuid.UUID] = None,
    ) -> None:
        """
        Persist a usage event.  Call inside asyncio.create_task so it never
        blocks the response path — errors are swallowed after logging.
        """
        try:
            cost = compute_cost_microdollars(
                model or "", input_tokens, output_tokens
            )
            event = UsageEvent(
                tenant_id=tenant_id,
                event_type=event_type,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_microdollars=cost,
                document_id=document_id,
            )
            db.add(event)
            await db.commit()
            logger.debug(
                "usage_recorded",
                tenant_id=str(tenant_id),
                event_type=event_type,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost / 1_000_000,
            )
        except Exception as exc:
            logger.error("usage_record_failed", error=str(exc))


# Module-level singleton
_tracker: UsageTracker | None = None


def get_usage_tracker() -> UsageTracker:
    global _tracker
    if _tracker is None:
        _tracker = UsageTracker()
    return _tracker
