import uuid
import time
import logging
import os

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.api import health, tenants, documents, query

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.dev.ConsoleRenderer() if os.getenv("APP_ENV", "development") == "development"
        else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
)

logger = structlog.get_logger()

app = FastAPI(
    title="Multi-Tenant Enterprise RAG Platform",
    version="0.1.0",
    description="Production-grade RAG platform with multi-tenant isolation, document ingestion, and semantic search.",
)

# OpenTelemetry — must be called after app creation and before first request
from src.observability.tracing import setup_tracing  # noqa: E402
setup_tracing(app)


_RATE_LIMITED_PATHS = frozenset({"/api/v1/query", "/api/v1/query/stream", "/api/v1/documents"})


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """
    Token-bucket rate limiting for tenant-facing API paths.

    Reads tenant ID from the Bearer token's API key lookup.
    Skips health checks and other internal paths.
    """
    if request.url.path in _RATE_LIMITED_PATHS or request.url.path.startswith("/api/v1/"):
        # Extract API key from Authorization header (Bearer token)
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            raw_key = auth_header.removeprefix("Bearer ").strip()
            if raw_key:
                from src.core.token_bucket import check_rate_limit

                # Tier is resolved after auth; use key prefix as best-effort identifier
                # (full tier resolution happens in get_tenant_context)
                import hashlib
                tenant_key = hashlib.sha256(raw_key.encode()).hexdigest()[:16]
                result = await check_rate_limit(tenant_key, tier="standard")

                if not result.allowed:
                    retry_after_sec = max(1, result.retry_after_ms // 1000)
                    return JSONResponse(
                        status_code=429,
                        content={
                            "detail": "Rate limit exceeded",
                            "error_code": "RATE_LIMITED",
                            "retry_after_seconds": retry_after_sec,
                        },
                        headers={
                            "X-RateLimit-Limit":     str(result.limit),
                            "X-RateLimit-Remaining": "0",
                            "X-RateLimit-Reset":     str(retry_after_sec),
                            "Retry-After":           str(retry_after_sec),
                        },
                    )

                request.state.rate_limit = result

    response = await call_next(request)

    # Attach rate limit headers to every API response
    if hasattr(request.state, "rate_limit"):
        r = request.state.rate_limit
        response.headers["X-RateLimit-Limit"]     = str(r.limit)
        response.headers["X-RateLimit-Remaining"] = str(r.remaining)

    return response


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    start = time.perf_counter()

    response = await call_next(request)

    latency_ms = round((time.perf_counter() - start) * 1000, 2)
    logger.info(
        "request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        latency_ms=latency_ms,
        request_id=request_id,
    )
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    from src.generation.llm_provider import LLMConfigurationError
    if isinstance(exc, LLMConfigurationError):
        logger.warning("llm_not_configured", error=str(exc), path=request.url.path)
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc), "error_code": "LLM_NOT_CONFIGURED"},
        )
    logger.error("unhandled_exception", error=str(exc), path=request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "error_code": "INTERNAL_ERROR"},
    )


# Register routers
app.include_router(health.router)
app.include_router(tenants.router)
app.include_router(documents.router)
app.include_router(query.router)
