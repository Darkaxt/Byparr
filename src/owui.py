"""Open WebUI external web loader endpoint: POST /load."""

from __future__ import annotations

import asyncio
import contextlib
from hmac import compare_digest
from typing import Annotated

import trafilatura
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from playwright.async_api import Frame, Page
from playwright.async_api import Request as PageRequest
from pydantic import BaseModel, Field

from src.admission import run_until_disconnect
from src.challenge import NOTICE_SECONDS, outlast_notice, unresolved
from src.consts import OWUI_API_KEY
from src.engine import Error as PlaywrightError
from src.engine import TimeoutError as PlaywrightTimeoutError
from src.errors import describe
from src.utils import BrowserFactory, get_browser_factory, logger

router = APIRouter(tags=["Open WebUI"])

# Open WebUI sends at most 20 addresses at a time.
MAX_URLS = 50
BATCH_SECONDS = 300
SETTLE_ATTEMPTS = 3


class LoadRequest(BaseModel):
    urls: list[str] = Field(max_length=MAX_URLS)


class LoadResult(BaseModel):
    page_content: str
    metadata: dict[str, str]


def require_auth(authorization: Annotated[str | None, Header()] = None) -> None:
    """Enforce a bearer token on /load when OWUI_API_KEY is set."""
    if not OWUI_API_KEY:
        return
    if authorization is None or not compare_digest(
        authorization.encode(), f"Bearer {OWUI_API_KEY}".encode()
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


async def _extract_content(page: Page, html: str) -> str:
    """Return the page's main article text, falling back to visible text."""
    # Parsing a large page would block every other request.
    article = await asyncio.to_thread(trafilatura.extract, html)
    if article:
        return article
    result = await page.locator("body").inner_text()
    return "\n".join(line.strip() for line in result.splitlines() if line.strip())


async def _settle(page: Page) -> str:
    """
    Read the document once it and, if it ever calms down, its network are ready.

    A page that keeps loading other documents gives "", which is unresolved.
    """
    moved, reloaded = asyncio.Event(), asyncio.Event()

    def navigated(frame: Frame) -> None:
        if frame == page.main_frame:
            moved.set()

    def requested(request: PageRequest) -> None:
        # Unlike a mere change of address, which is reported as navigation too.
        if request.is_navigation_request() and request.frame == page.main_frame:
            reloaded.set()

    page.on("framenavigated", navigated)
    page.on("request", requested)
    try:
        for _ in range(SETTLE_ATTEMPTS):
            moved.clear()
            await page.wait_for_load_state("domcontentloaded", timeout=30_000)
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=15_000)
            try:
                html = await page.content()
            except PlaywrightError:
                html = ""  # broken by a reload: unresolved until the next one comes
            if not moved.is_set():
                return html
            # What was read may be the first part of the next document.
        return "" if reloaded.is_set() else html
    finally:
        page.remove_listener("framenavigated", navigated)
        page.remove_listener("request", requested)


async def _load(url: str, page: Page) -> str:
    """Return one page's text."""
    if not url.lower().startswith(("http://", "https://")):
        # The browser would also open the server's own files.
        message = "Only web addresses can be loaded"
        raise ValueError(message)
    await page.goto(url, timeout=60_000)
    html = await _settle(page)
    if await outlast_notice(page, html, NOTICE_SECONDS):
        html = await _settle(page)
    if unresolved(html):
        message = "Unresolved browser check"
        raise RuntimeError(message)
    return await _extract_content(page, html)


async def load_urls(urls: list[str], page: Page) -> list[LoadResult]:
    """Load one page after another; what fails or comes too late stays empty."""
    texts = [""] * len(urls)
    try:
        async with asyncio.timeout(BATCH_SECONDS):
            for index, url in enumerate(urls):
                try:
                    texts[index] = await _load(url, page)
                except Exception as error:
                    logger.warning("Failed to load a page: %s", describe(error))
    except TimeoutError:
        logger.warning("Batch stopped after %d seconds", BATCH_SECONDS)
    return [
        LoadResult(page_content=text, metadata={"source": url})
        for text, url in zip(texts, urls, strict=True)
    ]


@router.post("/load", response_model=list[LoadResult])
async def load(
    request: LoadRequest,
    _auth: Annotated[None, Depends(require_auth)],
    browser: Annotated[BrowserFactory, Depends(get_browser_factory)],
    http_request: Request,
) -> list[LoadResult]:
    """
    Fetch URLs through the anti-bot browser and return their text content.

    A failing URL yields empty page_content so Open WebUI's RAG pipeline
    degrades gracefully. The batch ends with its client or its deadline.
    """

    async def batch() -> list[LoadResult]:
        async with browser() as dep:
            return await load_urls(request.urls, dep.page)

    return await run_until_disconnect(batch(), http_request)
