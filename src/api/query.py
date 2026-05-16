"""
Query API — HTTP transport layer only.

POST /api/v1/query         — blocking; returns full QueryResponse JSON
POST /api/v1/query/stream  — SSE stream; yields chunk/sources/done events

Everything beyond HTTP validation and response formatting lives in QueryPipeline.
"""

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import get_tenant_context
from src.core.tenant_context import TenantContext
from src.database import get_db
from src.query.query_pipeline import QueryPipeline, build_query_pipeline
from src.query.schemas import QueryRequest, QueryResponse

router = APIRouter(prefix="/api/v1", tags=["query"])


def _get_pipeline() -> QueryPipeline:
    """FastAPI dependency — constructs the pipeline per request (cheap)."""
    return build_query_pipeline()


# ---------------------------------------------------------------------------
# POST /api/v1/query
# ---------------------------------------------------------------------------

@router.post("/query", response_model=QueryResponse)
async def query_documents(
    request:  QueryRequest,
    tenant:   TenantContext  = Depends(get_tenant_context),
    db:       AsyncSession   = Depends(get_db),
    pipeline: QueryPipeline  = Depends(_get_pipeline),
):
    """
    Answer a question using documents in the tenant's collection.

    - Continues an existing conversation if `conversation_id` is provided.
    - Creates a new conversation otherwise (ID returned in response).
    - Caches identical questions for 1 hour.
    """
    return await pipeline.run(request, tenant, db)


# ---------------------------------------------------------------------------
# POST /api/v1/query/stream
# ---------------------------------------------------------------------------

@router.post("/query/stream")
async def stream_query(
    request:  QueryRequest,
    tenant:   TenantContext = Depends(get_tenant_context),
    db:       AsyncSession  = Depends(get_db),
    pipeline: QueryPipeline = Depends(_get_pipeline),
):
    """
    Streaming version of /query.

    Returns a text/event-stream response. Events:
      data: {"type": "chunk",   "content": "<text delta>"}
      data: {"type": "sources", "sources": [<SourceChunk>, ...]}
      data: {"type": "done",    "conversation_id": "...", "is_degraded": false}
      data: [DONE]

    Use `conversation_id` from the "done" event to continue the conversation.
    """
    async def event_generator():
        async for event_json in pipeline.stream(request, tenant, db):
            yield f"data: {event_json}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")
