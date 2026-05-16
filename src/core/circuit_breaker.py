"""
Circuit breaker — prevents cascading failures from external services.

States:
  CLOSED    → Normal operation; failures are counted.
  OPEN      → Short-circuit; calls fail fast without contacting the service.
  HALF_OPEN → Test mode; one probe let through.
              Success → CLOSED, failure → OPEN.

Usage:
    cb = CircuitBreaker("embedding-provider", failure_threshold=5, recovery_timeout=30)
    try:
        result = await cb.call(some_async_func, arg1, arg2)
    except CircuitOpenError:
        # service is unavailable; use degraded path
    except Exception:
        # the underlying function failed; circuit tracked the failure
"""

from __future__ import annotations

import asyncio
import time
from enum import Enum
from typing import Any, Awaitable, Callable, TypeVar

import structlog

logger = structlog.get_logger()

T = TypeVar("T")


class CircuitState(str, Enum):
    CLOSED    = "closed"
    OPEN      = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(RuntimeError):
    """Raised when a call is rejected because the circuit is OPEN."""


class CircuitBreaker:
    """
    Single-service async circuit breaker.

    Concurrency: asyncio.Lock makes transitions atomic within one event loop.
    State lives in memory and resets on process restart (per-pod state is fine;
    production would use Redis-backed state for multi-pod consistency).

    Args:
        name:              Human-readable identifier for logging.
        failure_threshold: Consecutive failures before opening the circuit.
        recovery_timeout:  Seconds in OPEN before attempting HALF_OPEN.
        success_threshold: Consecutive successes in HALF_OPEN to close the circuit.
    """

    def __init__(
        self,
        name:              str,
        failure_threshold: int   = 5,
        recovery_timeout:  float = 30.0,
        success_threshold: int   = 2,
    ) -> None:
        self._name              = name
        self._failure_threshold = failure_threshold
        self._recovery_timeout  = recovery_timeout
        self._success_threshold = success_threshold

        self._state           = CircuitState.CLOSED
        self._failure_count   = 0
        self._success_count   = 0
        self._last_failure_at = 0.0
        self._lock            = asyncio.Lock()

    @property
    def state(self) -> CircuitState:
        return self._state

    @property
    def name(self) -> str:
        return self._name

    async def call(self, func: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        """
        Execute *func* if the circuit allows.

        Raises:
            CircuitOpenError: if the circuit is OPEN and recovery hasn't been attempted.
            Exception:        whatever *func* raises (failure is tracked internally).
        """
        async with self._lock:
            if self._state == CircuitState.OPEN:
                elapsed = time.monotonic() - self._last_failure_at
                if elapsed >= self._recovery_timeout:
                    self._state = CircuitState.HALF_OPEN
                    self._success_count = 0
                    logger.info("circuit_half_open", circuit=self._name)
                else:
                    raise CircuitOpenError(
                        f"Circuit '{self._name}' is OPEN "
                        f"(retry in {self._recovery_timeout - elapsed:.0f}s)"
                    )

        try:
            result = await func(*args, **kwargs)
        except Exception as exc:
            await self._on_failure(exc)
            raise

        await self._on_success()
        return result

    # ------------------------------------------------------------------
    # Private state transitions
    # ------------------------------------------------------------------

    async def _on_success(self) -> None:
        async with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self._success_threshold:
                    self._state = CircuitState.CLOSED
                    self._failure_count = 0
                    logger.info("circuit_closed", circuit=self._name)
            elif self._state == CircuitState.CLOSED:
                self._failure_count = 0  # reset on any success

    async def _on_failure(self, exc: Exception) -> None:
        async with self._lock:
            self._failure_count  += 1
            self._last_failure_at = time.monotonic()
            logger.warning(
                "circuit_failure",
                circuit=self._name,
                failures=self._failure_count,
                threshold=self._failure_threshold,
                error=str(exc),
            )
            if self._state in (CircuitState.CLOSED, CircuitState.HALF_OPEN):
                if self._failure_count >= self._failure_threshold:
                    self._state = CircuitState.OPEN
                    logger.error(
                        "circuit_opened",
                        circuit=self._name,
                        failures=self._failure_count,
                    )
