"""
Let a person operate the page of a request that is held at a check.

A session belongs to the one running request that opened it: operate() creates
it, owns its tasks and ends both before the request goes on. The service itself
decides nothing here.
"""

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
from base64 import b64encode
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from enum import Enum, auto
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request
from playwright.async_api import Page
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import HTMLResponse, JSONResponse, Response

from src.admission import uninterrupted_exit
from src.consts import ASSIST_ORIGIN, is_loopback
from src.engine import Error as PlaywrightError
from src.utils import TimeoutTimer, logger

__all__ = ["AssistOutcome", "enabled", "install", "operate", "transport_allowed"]

POLL_SECONDS = 0.5
PICTURE_INTERVAL = 0.5
PICTURE_SECONDS = 5
MAX_PICTURE_BYTES = 2 * 1024 * 1024
QUALITY = 70
LOW_QUALITY = 30
MAX_WAITING_INPUTS = 8
INPUT_SECONDS = 5
RELEASE_SECONDS = 1
# What runs when a session ends may finish by itself this long. A cancelled
# Playwright call can still take effect in the browser, a finished one cannot.
END_SECONDS = 1
MAX_TEXT = 200
# Room for 200 characters escaped as surrogate pairs.
MAX_INPUT_BYTES = 4096


class AssistOutcome(Enum):
    """Why a session ended."""

    CLEARED = auto()
    DONE = auto()
    EXPIRED = auto()


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Click(_Input):
    type: Literal["click"]
    x: float = Field(ge=0)
    y: float = Field(ge=0)


class Text(_Input):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)


class Key(_Input):
    type: Literal["key"]
    key: Literal[
        "Enter",
        "Tab",
        "Shift+Tab",
        "Escape",
        "Backspace",
        "Delete",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Space",
        "PageUp",
        "PageDown",
    ]


class Done(_Input):
    type: Literal["done"]


PersonInput = Click | Text | Key | Done
REQUEST_ID = TypeAdapter(UUID)
INPUT = TypeAdapter(Annotated[PersonInput, Field(discriminator="type")])


class Session:
    """The page of one request, with the bounds on reading and operating it."""

    def __init__(self, page: Page, key: str, kind: str, timer: TimeoutTimer):
        """Keep the key's hash only."""
        self.page = page
        self.key_hash = _hash(key)
        self.kind = kind
        self.timer = timer
        self.viewport = page.viewport_size
        self.closed = False
        self._finishing = False
        self._inputs: asyncio.Queue[PersonInput] = asyncio.Queue()
        self._picture: bytes | None = None
        self._taken = float("-inf")
        self._quality = QUALITY
        self._wanted = asyncio.Event()
        self._next: asyncio.Future[None] | None = None

    def contains(self, click: Click) -> bool:
        """Tell whether a click lies on the page's visible part."""
        return click.x < self.viewport["width"] and click.y < self.viewport["height"]

    def close(self) -> None:
        """Accept nothing more and wake whoever waits."""
        self.closed = True
        self._wanted.set()
        self._inputs.put_nowait(Done(type="done"))
        self._answer_readers()

    async def picture(self) -> bytes | None:
        """Share the last picture, or the next one once that is old enough."""
        if self.closed:
            return None
        if asyncio.get_running_loop().time() - self._taken >= PICTURE_INTERVAL:
            if self._next is None:
                self._next = asyncio.get_running_loop().create_future()
                self._wanted.set()
            await asyncio.shield(self._next)
        return self._picture

    def _answer_readers(self) -> None:
        if self._next is not None:
            self._next.set_result(None)
            self._next = None

    async def take_pictures(self) -> None:
        """Take one picture at a time, only when somebody waits for it."""
        while True:
            await self._wanted.wait()
            self._wanted.clear()
            if self.closed:
                return
            with suppress(PlaywrightError, TimeoutError):  # keep the last one
                await self._take_picture()
            self._answer_readers()

    async def _take_picture(self) -> None:
        """Lower the quality once, for good, when a picture is too large."""
        picture = await self._screenshot()
        if len(picture) > MAX_PICTURE_BYTES and self._quality != LOW_QUALITY:
            self._quality = LOW_QUALITY
            await asyncio.sleep(
                self._taken + PICTURE_INTERVAL - asyncio.get_running_loop().time()
            )
            if self.closed:
                return
            picture = await self._screenshot()
        self._picture = picture if len(picture) <= MAX_PICTURE_BYTES else None

    async def _screenshot(self) -> bytes:
        self._taken = asyncio.get_running_loop().time()
        async with asyncio.timeout(PICTURE_SECONDS):
            return await self.page.screenshot(
                type="jpeg",
                quality=self._quality,
                scale="css",
                caret="initial",
                timeout=PICTURE_SECONDS * 1000,
            )

    def submit(self, action: PersonInput) -> int:
        """Queue an input and give the status to answer with."""
        if self.closed or self._finishing:
            return 404
        if isinstance(action, Done):
            self._finishing = True  # after what was sent before it
        elif self._inputs.qsize() >= MAX_WAITING_INPUTS:
            return 429
        self._inputs.put_nowait(action)
        return 202

    async def perform_inputs(self) -> None:
        """Perform inputs in order until the person is done or the session ends."""
        while True:
            action = await self._inputs.get()
            if self.closed or isinstance(action, Done):
                return
            # A navigation can take the page away under an input.
            with suppress(PlaywrightError, TimeoutError):
                async with asyncio.timeout(INPUT_SECONDS):
                    await self._perform(action)

    async def _perform(self, action: Click | Text | Key) -> None:
        if isinstance(action, Click):
            await self._click(action)
        elif isinstance(action, Key):
            await self.page.keyboard.press(action.key)
        else:
            # One call per character, so that ending the session ends the typing.
            for character in action.text:
                if self.closed:
                    return
                await self.page.keyboard.type(character)

    async def _click(self, click: Click) -> None:
        """Never leave the button pressed, nor press it on what came after a check."""
        mouse = self.page.mouse
        await mouse.move(click.x, click.y)
        if self.closed:
            return
        try:
            await mouse.down()
        finally:
            async with asyncio.timeout(RELEASE_SECONDS):
                await mouse.up()


_sessions: dict[str, Session] = {}


def _hash(key: str) -> bytes:
    """Hash a key as its header carries it."""
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()


# Compared for an unknown ID, so that it takes the same steps as a wrong key.
_NO_KEY = secrets.token_bytes(hashlib.sha256().digest_size)


@asynccontextmanager
async def _open(
    page: Page,
    request_id: str,
    session: Session,
    cleared: Callable[[], Awaitable[bool]],
) -> AsyncIterator[tuple[asyncio.Task[None], ...]]:
    """Run a session's tasks; on leaving, end them before anything else goes on."""
    if request_id in _sessions:
        message = "The request already has an assist session"
        raise RuntimeError(message)
    _sessions[request_id] = session
    logger.info("Assist session opened: %s", session.kind)
    watch = asyncio.create_task(_until_cleared(page, cleared))
    tasks = (
        watch,
        asyncio.create_task(session.perform_inputs()),
        asyncio.create_task(session.take_pictures()),
    )
    try:
        yield tasks
    finally:
        del _sessions[request_id]
        session.close()
        watch.cancel()
        _, running = await asyncio.wait(tasks, timeout=END_SECONDS)
        for task in running:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Assist session ended: %s", session.kind)


async def _until_cleared(page: Page, cleared: Callable[[], Awaitable[bool]]) -> None:
    """Ask until the check is gone; a page between two documents has not cleared."""
    while True:
        try:
            if await cleared():
                return
        except PlaywrightError:
            if page.is_closed():
                raise
        await asyncio.sleep(POLL_SECONDS)


async def operate(
    page: Page,
    *,
    request_id: str,
    key: str,
    kind: str,
    cleared: Callable[[], Awaitable[bool]],
    timer: TimeoutTimer,
) -> AssistOutcome:
    """Let the key's owner operate the page until the check ends or time is up."""
    session = Session(page, key, kind, timer)
    async with uninterrupted_exit(_open(page, request_id, session, cleared)) as tasks:
        done, _ = await asyncio.wait(
            tasks, timeout=timer.remaining(), return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
        watch, inputs, _ = tasks
        if watch in done:
            return AssistOutcome.CLEARED
        return AssistOutcome.DONE if inputs in done else AssistOutcome.EXPIRED


def enabled() -> bool:
    """Tell whether the assist view has an address."""
    return ASSIST_ORIGIN is not None


def _loopback_peer(request: Request) -> bool:
    """
    Tell whether the caller is on this machine.

    The server replaces the peer by X-Forwarded-For when it trusts the sender, so
    with that header the address may be anybody's claim.
    """
    if request.client is None or "x-forwarded-for" in request.headers:
        return False
    return is_loopback(request.client.host)


def transport_allowed(request: Request) -> bool:
    """Accept only requests that came to ASSIST_ORIGIN, over its transport."""
    if ASSIST_ORIGIN is None:
        return False
    scheme, _, address = ASSIST_ORIGIN.partition("://")
    default_port = ":443" if scheme == "https" else ":80"
    hosts = request.headers.getlist("host")
    if [host.lower().removesuffix(default_port) for host in hosts] != [address]:
        return False
    if request.headers.getlist("origin") not in ([], [ASSIST_ORIGIN]):
        return False
    if scheme == "https":
        return request.headers.getlist("x-forwarded-proto") == ["https"]
    return _loopback_peer(request)


def _source_hash(tag: str) -> str:
    """Give the policy source for the page's one inline element of this kind."""
    (content,) = re.findall(f"<{tag}>(.*?)</{tag}>", PAGE, re.DOTALL)
    return f"'sha256-{b64encode(hashlib.sha256(content.encode()).digest()).decode()}'"


PAGE = Path(__file__).with_name("assist_page.html").read_text(encoding="utf-8")
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
SUBMITTED = {
    202: {"status": "queued"},
    429: {"detail": "Too many inputs are waiting"},
}
PAGE_HEADERS = HEADERS | {
    "Content-Security-Policy": (
        f"default-src 'none'; script-src {_source_hash('script')}; "
        f"style-src {_source_hash('style')}; img-src blob:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Frame-Options": "DENY",
}

router = APIRouter(include_in_schema=False)


def _answer(content: dict, status: int = 200) -> Response:
    return JSONResponse(content, status, headers=HEADERS)


def _refused() -> Response:
    """Give one answer for every reason, so that it tells nothing."""
    return _answer({"detail": "Not Found"}, 404)


def _canonical(request_id: str) -> str | None:
    """Write an ID as its request does; /v1 accepts the same spellings."""
    try:
        return str(REQUEST_ID.validate_python(request_id))
    except ValidationError:
        return None


def _session(request: Request, request_id: str) -> Session | None:
    """Find the session that this request may use."""
    if not transport_allowed(request):
        return None
    keys = request.headers.getlist("x-assist-key")
    session = _sessions.get(_canonical(request_id))
    # Header values arrive decoded as Latin-1; a key is ASCII.
    given = _hash(keys[0] if len(keys) == 1 else "")
    expected = _NO_KEY if session is None else session.key_hash
    return session if hmac.compare_digest(given, expected) else None


@router.get("/assist")
async def assist_page(request: Request) -> Response:
    """Serve the fixed page; the ID and key stay behind the link's fragment."""
    if not transport_allowed(request):
        return _refused()
    return HTMLResponse(PAGE, headers=PAGE_HEADERS)


@router.get("/assist/{request_id}")
async def assist_state(request: Request, request_id: str) -> Response:
    """Describe the check and the time left."""
    session = _session(request, request_id)
    if session is None:
        return _refused()
    return _answer(
        {
            "kind": session.kind,
            "width": session.viewport["width"],
            "height": session.viewport["height"],
            "secondsLeft": int(session.timer.remaining()),
        }
    )


@router.get("/assist/{request_id}/picture")
async def assist_picture(request: Request, request_id: str) -> Response:
    """Show the page as it is now."""
    session = _session(request, request_id)
    if session is None:
        return _refused()
    picture = await session.picture()
    if session.closed:
        return _refused()
    if picture is None:
        return _answer({"detail": "No picture available"}, 503)
    # One check can follow another between two readings of the state.
    return Response(
        picture,
        media_type="image/jpeg",
        headers=HEADERS | {"X-Assist-Kind": session.kind},
    )


async def _read_input(request: Request) -> PersonInput | None:
    """Parse a small body; None stands for anything invalid."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_INPUT_BYTES:
            return None
    try:
        return INPUT.validate_json(body)
    except ValidationError:
        return None


@router.post("/assist/{request_id}/input")
async def assist_input(request: Request, request_id: str) -> Response:
    """Queue one input of the person."""
    session = _session(request, request_id)
    if session is None:
        return _refused()
    content_type = request.headers.get("content-type", "")
    if content_type.partition(";")[0].strip().lower() != "application/json":
        return _answer({"detail": "Content-Type must be application/json"}, 415)
    try:
        action = await _read_input(request)
    except ClientDisconnect:
        return _refused()
    if action is None or (isinstance(action, Click) and not session.contains(action)):
        return _answer({"detail": "Invalid input"}, 422)
    status = session.submit(action)
    # Without an entry the session ended while the body arrived.
    return _answer(SUBMITTED[status], status) if status in SUBMITTED else _refused()


@router.api_route(
    "/assist/{rest:path}",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
async def assist_unknown() -> Response:
    """Answer malformed IDs and other methods like an unknown ID."""
    return _refused()


def _not_assist(record: logging.LogRecord) -> bool:
    """Keep IDs out of the access log, and two pictures a second with them."""
    return not str(record.args[2]).startswith("/assist/")


def install(app: FastAPI) -> None:
    """Serve the assist view."""
    logging.getLogger("uvicorn.access").addFilter(_not_assist)
    app.include_router(router)
