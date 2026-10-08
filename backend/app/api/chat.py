import json
import logging
import psycopg

import anyio

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from fastapi.concurrency import run_in_threadpool

from app.ai.providers import AIProviderError
from app.extensions import limiter
from app.models import ChatRequest, ChatResponse


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["AI"])


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat", response_model=ChatResponse)
@limiter.limit("20/minute")
def chat(request: Request, payload: ChatRequest) -> ChatResponse:
    records = request.app.state.records
    record_id = records.start_chat(payload, request.app.state.ai_service.provider.model)
    try:
        response = request.app.state.ai_service.chat(payload)
    except AIProviderError as exc:
        logger.exception("AI provider request failed")
        records.finish_chat(record_id, "", "failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI service is temporarily unavailable",
        ) from exc
    except Exception:
        records.finish_chat(record_id, "", "failed")
        raise
    records.finish_chat(record_id, response.message.content, "completed")
    return response


@router.post("/chat/stream")
@limiter.limit("20/minute")
def chat_stream(request: Request, payload: ChatRequest) -> StreamingResponse:
    records = request.app.state.records
    record_id = records.start_chat(payload, request.app.state.ai_service.provider.model)
    try:
        stream = request.app.state.ai_service.stream(payload)
    except AIProviderError as exc:
        logger.exception("AI provider stream failed to start")
        records.finish_chat(record_id, "", "failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI service is temporarily unavailable",
        ) from exc
    except Exception:
        records.finish_chat(record_id, "", "failed")
        raise

    async def event_stream():
        parts = []
        outcome = "interrupted"
        chunks = iter(stream.chunks)
        sentinel = object()
        try:
            yield _sse("meta", {
                "conversation_id": payload.conversation_id,
                "model": request.app.state.ai_service.provider.model,
                "agent_intent": stream.agent_intent,
                "agent_stage": stream.agent_stage,
                "knowledge_domain": stream.rag_context.domain if stream.rag_context else None,
            })
            while True:
                content = await run_in_threadpool(next, chunks, sentinel)
                if content is sentinel:
                    break
                parts.append(content)
                yield _sse("delta", {"content": content})
            outcome = "completed"
        except Exception:
            outcome = "failed"
            logger.exception("AI provider stream was interrupted")
            yield _sse("error", {"message": "AI service stream was interrupted"})
        finally:
            # Shield the final write so a browser disconnect still archives partial output.
            with anyio.CancelScope(shield=True):
                try:
                    await run_in_threadpool(records.finish_chat, record_id, "".join(parts), outcome)
                except psycopg.Error:
                    logger.exception("Unable to archive AI stream")
                    outcome = "storage_failed"
                finally:
                    close = getattr(chunks, "close", None)
                    if close:
                        await run_in_threadpool(close)
        if outcome == "storage_failed":
            yield _sse("error", {"message": "Unable to save chat record"})
            return
        if outcome != "completed":
            return
        yield _sse("done", {})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
