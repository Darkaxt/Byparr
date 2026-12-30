import asyncio
import logging
import os
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    contextmanager,
)
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Annotated, NamedTuple, cast

from fastapi import Header, Request
from invisible_playwright.async_api import InvisiblePlaywright
from playwright.async_api import Browser, BrowserContext, Page
from pydantic import BaseModel, Field

from src.admission import BrowserAdmission, uninterrupted_exit
from src.consts import (
    BROWSER_LOCALE,
    BROWSER_QUEUE_LIMIT,
    LOG_LEVEL,
)
from src.models import Challenge
from src.proxy import select_proxy

solver_logger = logging.getLogger("playwright_captcha")
solver_logger.handlers.clear()
if LOG_LEVEL == logging.DEBUG:
    solver_logger.addHandler(logging.StreamHandler())
    solver_logger.setLevel(LOG_LEVEL)
else:
    solver_logger.handlers.append(logging.NullHandler())

logger = logging.getLogger("uvicorn.error")
logger.setLevel(LOG_LEVEL)
if len(logger.handlers) == 0:
    logger.addHandler(logging.StreamHandler())

browser_admission = BrowserAdmission(BROWSER_QUEUE_LIMIT)


class TimeoutTimer(BaseModel):
    duration: int  # in seconds
    start_time: float = Field(default_factory=time.perf_counter)

    def remaining(self) -> float:
        """Get remaining time in seconds."""
        return max(0, self.duration - (time.perf_counter() - self.start_time))


MIN_WAIT_MS = 1.0
CLOSE_SECONDS = 60
# Two sequential guards (context close + browser exit) must fit inside the
# 45-second shutdown cleanup budget.
SHUTDOWN_CLOSE_SECONDS = 20


@contextmanager
def limited_close():
    """
    End the service if the browser does not close; Docker starts it again.

    Freeing the slot instead would let a second browser start beside the stuck
    one. Only a restart is sure to end every process it left behind.
    """

    def give_up() -> None:
        logger.critical("The browser did not close; restarting the service")
        os._exit(1)

    seconds = SHUTDOWN_CLOSE_SECONDS if browser_admission.closing else CLOSE_SECONDS
    timer = asyncio.get_running_loop().call_later(seconds, give_up)
    try:
        yield
    finally:
        timer.cancel()


def remaining_ms(timer: TimeoutTimer) -> float:
    """Milliseconds left, never 0 - Playwright reads that as no timeout at all."""
    return max(MIN_WAIT_MS, timer.remaining() * 1000)


@dataclass
class BrowserWork:
    """What one request's browser lease did, for the usage counters and its answer."""

    admitted: float | None = None
    challenged: bool = False
    report: bool = False  # say in the answer that a check is still there
    request_id: str | None = None
    check: Challenge | None = None  # last seen, as a deadline leaves no time to look


# Owned by the request, so a browser that never opens a page is timed too.
browser_work: ContextVar[BrowserWork | None] = ContextVar("browser_work", default=None)


class BrowserDepClass(NamedTuple):
    page: Page
    context: BrowserContext


# Keep the same proxy header contract for eager and deferred browser consumers.
ProxyServer = Annotated[
    str | None,
    Header(
        alias="X-Proxy-Server",
        description="Override proxy server for this request in protocol://host:port format.",
    ),
]
ProxyUsername = Annotated[str | None, Header(alias="X-Proxy-Username")]
ProxyPassword = Annotated[str | None, Header(alias="X-Proxy-Password")]
BrowserFactory = Callable[[], AbstractAsyncContextManager[BrowserDepClass]]


async def get_browser_factory(
    x_proxy_server: ProxyServer = None,
    x_proxy_username: ProxyUsername = None,
    x_proxy_password: ProxyPassword = None,
    http_request: Request = None,
) -> BrowserFactory:
    """Prepare a request-owned lease without entering admission or launching a browser."""
    return partial(
        asynccontextmanager(get_browser),
        x_proxy_server=x_proxy_server,
        x_proxy_username=x_proxy_username,
        x_proxy_password=x_proxy_password,
        http_request=http_request,
    )


async def get_browser(
    x_proxy_server: ProxyServer = None,
    x_proxy_username: ProxyUsername = None,
    x_proxy_password: ProxyPassword = None,
    http_request: Request = None,
) -> AsyncGenerator[BrowserDepClass]:
    """Get InvisiblePlaywright browser instance."""
    proxy_config = select_proxy(x_proxy_server, x_proxy_username, x_proxy_password)

    scripted = http_request is not None and getattr(
        http_request.state, "byparr_scripted", False
    )

    async with browser_admission.transaction(http_request):
        if (work := browser_work.get()) is not None:
            work.admitted = time.monotonic()
        # A deadline during close must not skip the driver and process cleanup.
        async with uninterrupted_exit(
            InvisiblePlaywright(
                headless=True,
                proxy=proxy_config,
                humanize=True,
                locale=BROWSER_LOCALE or "auto",
                extra_prefs={
                    "devtools.jsonview.enabled": False,
                    "browser.tabs.remote.useCrossOriginOpenerPolicy": False,
                    "browser.tabs.remote.useCrossOriginEmbedderPolicy": False,
                    "dom.security.https_first": False,
                },
            ),
            limited_close,
        ) as browser_raw:
            # InvisiblePlaywright yields a Browser instance
            browser = cast("Browser", browser_raw)
            context = (
                await browser.new_context(bypass_csp=True, service_workers="block")
                if scripted
                else await browser.new_context()
            )
            try:
                page = await context.new_page()
                yield BrowserDepClass(page, context)
            finally:
                with limited_close():
                    await context.close()
