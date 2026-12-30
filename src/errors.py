"""
Answer and log failures without repeating what the caller sent.

Validation errors quote the rejected input, and browser errors quote addresses.
Either can hold credentials or one-time links.
"""

import logging
import traceback
from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

from src.engine import Error as PlaywrightError
from src.models import Challenge
from src.utils import BrowserWork, logger


class ChallengeRemains(HTTPException):
    """A failure of a request whose page still showed a check."""

    def __init__(self, error: HTTPException, challenge: Challenge):
        """Keep the status and detail of the failure itself."""
        super().__init__(error.status_code, error.detail, error.headers)
        self.challenge = challenge


def with_challenge(error: HTTPException, work: BrowserWork) -> HTTPException:
    """Name the check that is left, for a request that reports it."""
    if work.report and work.check and error.status_code in {408, 502}:
        return ChallengeRemains(error, work.check)
    return error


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


async def challenge_remains(_request: Request, error: Exception) -> JSONResponse:
    """Answer like any other failure, with the check beside the detail."""
    return JSONResponse(
        {"detail": error.detail, "challenge": asdict(error.challenge)},
        status_code=error.status_code,
        headers=error.headers,
    )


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
    app.add_exception_handler(ChallengeRemains, challenge_remains)
