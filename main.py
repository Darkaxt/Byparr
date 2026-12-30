from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware

from src.consts import (
    ASSIST_ORIGIN,
    HOST,
    LOG_LEVEL,
    PORT,
    RECOGNITION_ADDRESS,
    RECOGNITION_BACKEND,
    RECOGNITION_MOCK,
    RECOGNITION_QUEUE,
    SHUTDOWN_CLEANUP_SECONDS,
    SHUTDOWN_GRACE_SECONDS,
    SHUTDOWN_HARD_SECONDS,
    VERSION,
)
from src.endpoints import health_check, router, set_recognition_probe
from src.errors import install
from src.http_transport import http_admission
from src.middlewares import LimitBody, LogRequest
from src.owui import router as owui_router
from src.relay import clearances, relay_admission
from src.relay import router as relay_router
from src.utils import browser_admission, get_browser_factory, logger

LOG_LEVEL_NAME = logging.getLevelName(LOG_LEVEL).lower()

logger.info("Using version %s", VERSION)
logger.info("Log level set to %s", LOG_LEVEL_NAME)

_ADMISSIONS = (browser_admission, http_admission, relay_admission)
_recognition_service = None
_hard_exit_timer: list[threading.Timer] = []


def _force_exit() -> None:
    """End the process if shutdown exceeds the hard budget."""
    logger.critical("Shutdown exceeded %ds hard limit; exiting", SHUTDOWN_HARD_SECONDS)
    os._exit(1)


def _cancel_hard_exit() -> None:
    """Disarm the hard-exit timer once shutdown finishes cleanly."""
    while _hard_exit_timer:
        _hard_exit_timer.pop().cancel()


def begin_shutdown(*, arm_hard_exit: bool = False) -> None:
    """Stop accepting new or queued work across all admissions."""
    if arm_hard_exit and not _hard_exit_timer:
        timer = threading.Timer(SHUTDOWN_HARD_SECONDS, _force_exit)
        timer.daemon = True
        timer.start()
        _hard_exit_timer.append(timer)
    for admission in _ADMISSIONS:
        admission.begin_shutdown()
    clearances.begin_shutdown()


def reset_shutdown() -> None:
    """Re-open all admissions after a finished lifespan or between tests."""
    _cancel_hard_exit()
    for admission in _ADMISSIONS:
        admission.reset()
    clearances.reset()


async def wait_for_cleanup(limit: float | None = None) -> None:
    """Wait for active requests to finish closing browsers and HTTP sessions."""
    budget = SHUTDOWN_CLEANUP_SECONDS if limit is None else limit
    try:
        async with asyncio.timeout(budget):
            for admission in _ADMISSIONS:
                await admission.wait_idle()
            if _recognition_service is not None:
                await _recognition_service.close()
    except TimeoutError:
        logger.warning("Timed out waiting for active work to finish closing")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Manage startup and graceful shutdown cleanup."""
    reset_shutdown()
    try:
        yield
    finally:
        server_shutdown = bool(_hard_exit_timer)
        begin_shutdown()
        await wait_for_cleanup()
        if not server_shutdown:
            reset_shutdown()


class GracefulServer(uvicorn.Server):
    """Drop queued work as soon as shutdown starts, before waiting on active tasks."""

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Close admissions immediately, then run uvicorn's graceful shutdown."""
        begin_shutdown(arm_hard_exit=True)
        await super().shutdown(sockets=sockets)


app = FastAPI(
    debug=LOG_LEVEL == logging.DEBUG,
    log_level=LOG_LEVEL,
    lifespan=lifespan,
)
app.add_middleware(GZipMiddleware)
app.add_middleware(LogRequest)
app.add_middleware(  # outermost: before anything reads the body
    LimitBody,
    # Its handler checks the timeout and admission before the size.
    admits_first="/v1/recognize" if RECOGNITION_BACKEND != "off" else None,
)
install(app)

app.include_router(router=router)
app.include_router(router=owui_router)
app.include_router(router=relay_router)

if RECOGNITION_BACKEND != "off":
    from src.recognition.api import build_router as build_recognition_router
    from src.recognition.api import document_requests
    from src.recognition.backends import create_backend
    from src.recognition.service import RecognitionService

    _recognition_backend = create_backend(
        RECOGNITION_BACKEND,
        address=RECOGNITION_ADDRESS,
        mock_path=RECOGNITION_MOCK,
    )
    if _recognition_backend is not None:
        _recognition_service = RecognitionService(
            _recognition_backend, queue_limit=RECOGNITION_QUEUE
        )
        _ADMISSIONS = (*_ADMISSIONS, _recognition_service)
        set_recognition_probe(_recognition_service.probe_status)
        app.include_router(router=build_recognition_router(_recognition_service))
        document_requests(app)

if ASSIST_ORIGIN is not None:
    from src.assist import install as install_assist

    install_assist(app)


async def init():
    """Initialize the application."""
    await health_check(await get_browser_factory())


def run_server() -> None:
    """Run the ASGI server with graceful shutdown enabled."""
    config = uvicorn.Config(
        app,
        host=HOST,
        port=PORT,
        log_level=LOG_LEVEL_NAME,
        timeout_graceful_shutdown=SHUTDOWN_GRACE_SECONDS,
    )
    GracefulServer(config).run()


if __name__ == "__main__":
    # Check for --init flag to run the app in development mode
    if "--init" in sys.argv:
        logger.info("Running initialization script...")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(init())
        logger.info("Initialization complete.")
    else:
        run_server()
