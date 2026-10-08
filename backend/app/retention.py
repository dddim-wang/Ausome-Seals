"""Application-owned daily retention task, active while the backend is running."""

import asyncio
import logging

from fastapi.concurrency import run_in_threadpool


logger = logging.getLogger(__name__)
CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60


async def retention_loop(records, stop, interval=CLEANUP_INTERVAL_SECONDS):
    while not stop.is_set():
        try:
            await run_in_threadpool(records.cleanup_expired)
        except Exception as exc:
            # Avoid connection credentials or customer content in error logs.
            logger.error("Record retention failed; will retry next run: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
