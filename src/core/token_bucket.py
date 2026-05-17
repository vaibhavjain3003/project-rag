"""
Token bucket rate limiter backed by Redis.

Algorithm:
  Each tenant stores {tokens, ts} in a Redis hash (key: ratelimit:{tier}:{tenant_id}).
  On each request:
    1. Compute elapsed seconds since last request.
    2. Refill: tokens = min(capacity, tokens + elapsed * rate).
    3. If tokens >= cost: consume, allow.
    4. Else: deny, return retry_after.

  Atomicity via Lua script — no TOCTOU races across concurrent requests.

Tier defaults (HLD §3.4):
  standard:   60 req/min  → rate=1.0  /s, burst=120
  enterprise: 600 req/min → rate=10.0 /s, burst=1200
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import redis.asyncio as aioredis

from src.config import settings

# ---------------------------------------------------------------------------
# Lua script — executed atomically by Redis
# ---------------------------------------------------------------------------

_LUA_SCRIPT = """
local key      = KEYS[1]
local capacity = tonumber(ARGV[1])
local rate     = tonumber(ARGV[2])    -- tokens/second (float)
local now_ms   = tonumber(ARGV[3])    -- current time in milliseconds
local cost     = tonumber(ARGV[4])    -- tokens to consume (usually 1)

local data     = redis.call('HMGET', key, 'tokens', 'ts')
local tokens   = tonumber(data[1]) or capacity
local last_ms  = tonumber(data[2]) or now_ms

-- Refill: add tokens proportional to elapsed time
local elapsed  = math.max(0, (now_ms - last_ms) / 1000.0)
tokens         = math.min(capacity, tokens + elapsed * rate)

if tokens >= cost then
    tokens = tokens - cost
    redis.call('HMSET', key, 'tokens', tokens, 'ts', now_ms)
    redis.call('EXPIRE', key, 86400)
    return {1, math.floor(tokens), 0}   -- {allowed, remaining, retry_after_ms}
else
    local deficit_ms = math.ceil((cost - tokens) / rate * 1000)
    redis.call('HMSET', key, 'tokens', tokens, 'ts', now_ms)
    redis.call('EXPIRE', key, 86400)
    return {0, 0, deficit_ms}           -- {denied, remaining, retry_after_ms}
end
"""


# ---------------------------------------------------------------------------
# Per-tier configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TierLimits:
    rate:     float  # tokens per second
    capacity: int    # burst capacity

_TIER_LIMITS: dict[str, TierLimits] = {
    "standard":   TierLimits(rate=1.0,  capacity=120),   # 60 req/min, burst 120
    "enterprise": TierLimits(rate=10.0, capacity=1200),  # 600 req/min, burst 1200
    "regulated":  TierLimits(rate=10.0, capacity=1200),  # same as enterprise
}

_DEFAULT_LIMITS = TierLimits(rate=1.0, capacity=120)


# ---------------------------------------------------------------------------
# Rate check result
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RateLimitResult:
    allowed:         bool
    remaining:       int    # remaining tokens (floor)
    retry_after_ms:  int    # milliseconds until next token available (0 if allowed)
    limit:           int    # capacity (for X-RateLimit-Limit header)
    rate:            float  # tokens/second (for documentation)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_redis_client: aioredis.Redis | None = None


def _get_redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        from src.core.redis_client import make_redis_client
        _redis_client = make_redis_client(decode_responses=False)
    return _redis_client


async def check_rate_limit(
    tenant_id: str,
    tier:      str  = "standard",
) -> RateLimitResult:
    """
    Check and consume one token for the given tenant.

    Returns RateLimitResult describing whether the request is allowed and
    the headers to return to the client.
    """
    limits  = _TIER_LIMITS.get(tier, _DEFAULT_LIMITS)
    key     = f"ratelimit:{tier}:{tenant_id}"
    now_ms  = int(time.time() * 1000)

    redis   = _get_redis()
    raw     = await redis.eval(  # type: ignore[attr-defined]
        _LUA_SCRIPT,
        1,
        key,
        str(limits.capacity),
        str(limits.rate),
        str(now_ms),
        "1",
    )
    allowed_flag, remaining, retry_after_ms = int(raw[0]), int(raw[1]), int(raw[2])

    return RateLimitResult(
        allowed=bool(allowed_flag),
        remaining=remaining,
        retry_after_ms=retry_after_ms,
        limit=limits.capacity,
        rate=limits.rate,
    )
