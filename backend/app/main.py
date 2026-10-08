import os
import logging
import asyncio
from contextlib import asynccontextmanager

import psycopg

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.ai import create_ai_service
from app.api import chat_router, contact_router, system_router
from app.extensions import limiter
from app.storage import RecordStore
from app.retention import retention_loop


def create_app(records=None) -> FastAPI:
    load_dotenv()

    record_store = records if records is not None else RecordStore()

    @asynccontextmanager
    async def lifespan(app):
        await run_in_threadpool(record_store.initialize)
        stop = asyncio.Event()
        cleanup_task = asyncio.create_task(retention_loop(record_store, stop))
        try:
            yield
        finally:
            stop.set()
            await cleanup_task

    app = FastAPI(
        title="Ausome Seals API",
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    frontend_origins = [
        origin.strip()
        for origin in os.getenv("FRONTEND_ORIGIN", "http://localhost:5173").split(",")
        if origin.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=frontend_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

    max_request_bytes = int(os.getenv("MAX_API_REQUEST_BYTES", "32768"))

    @app.middleware("http")
    async def reject_oversized_requests(request: Request, call_next):
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > max_request_bytes:
            return JSONResponse(
                status_code=413,
                content={"error": "request body is too large"},
            )
        return await call_next(request)

    app.state.limiter = limiter
    app.state.records = record_store
    app.state.ai_service = create_ai_service()
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.exception_handler(psycopg.Error)
    async def storage_unavailable(request, exc):
        logging.getLogger(__name__).error("Database operation failed: %s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"error": "record storage is temporarily unavailable"})

    app.include_router(system_router)
    app.include_router(contact_router)
    app.include_router(chat_router)
    return app


app = create_app()
