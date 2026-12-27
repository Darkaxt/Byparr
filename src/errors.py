"""
Answer and log failures without repeating what the caller sent.

Validation errors quote the rejected input, and browser errors quote addresses.
Either can hold credentials or one-time links.
"""

import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

from src.engine import Error as PlaywrightError
from src.utils import logger


def describe(error: BaseException) -> str:
    """Name an error and where it happened, never its message."""
    frames = traceback.extract_tb(error.__traceback__)[-5:]
    places = " < ".join(f"{f.name}:{f.lineno}" for f in reversed(frames))
    return f"{type(error).__name__} at {places}"


async def invalid_request(_request: Request, error: Exception) -> JSONResponse:
    """Say what is wrong and where, without the value."""
    detail = [
        {key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()
    ]
    return JSONResponse({"detail": detail}, status_code=422)


async def browser_failure(_request: Request, error: Exception) -> JSONResponse:
    """Report a browser error that no endpoint handled itself."""
    logger.error("Browser operation failed: %s", describe(error))
    return JSONResponse({"detail": "Browser operation failed"}, status_code=502)


def without_query(record: logging.LogRecord) -> bool:
    """Keep the access log's path only; no endpoint has a query of its own."""
    client, method, path, *rest = record.args
    record.args = (client, method, path.partition("?")[0], *rest)
    return True


def install(app: FastAPI) -> None:
    """Use these answers on every endpoint and in the access log."""
    logging.getLogger("uvicorn.access").addFilter(without_query)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(PlaywrightError, browser_failure)
