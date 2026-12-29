"""Isolated async HTTP transport with independent admission."""

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from src.http_policy import (
    MAX_RESPONSE_BYTES,
    REDIRECTS,
    Deadline,
    Disposition,
    ErrorKind,
    HTTPPolicyError,
    RedirectChain,
    content_mime,
    format_response,
    header,
    read_bounded,
    response_disposition,
    scoped_cookies,
)
from src.models import LinkRequest, LinkResponse, Solution

HTTP_USER_AGENT = "Byparr-HTTP/1.0"
HTTP_CONCURRENCY = 4
HTTP_QUEUE_LIMIT = 16
_STREAM_BUFFER_CHUNKS = 8


class HTTPAdmission:
    """Independent bounded HTTP capacity; never reserve a browser slot."""

    def __init__(
        self, limit: int = HTTP_CONCURRENCY, queue_limit: int = HTTP_QUEUE_LIMIT
    ):
        """Set capacity for active requests and waiting tickets."""
        if limit < 1 or queue_limit < 0:
            message = "Invalid HTTP admission limits"
            raise ValueError(message)
        self.limit = limit
        self.queue_limit = queue_limit
        self._active: dict[asyncio.Future[None], str | None] = {}
        self._waiting: dict[asyncio.Future[None], str | None] = {}
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._closing = False
        self._idle = asyncio.Event()
        self._idle.set()

    def begin_shutdown(self) -> None:
        """Stop admitting HTTP work and reject every queued waiter immediately."""
        self._closing = True
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_exception(HTTPPolicyError(ErrorKind.BUSY))

    def reset(self) -> None:
        """Re-open admission for a fresh server lifespan."""
        self._closing = False

    async def wait_idle(self) -> None:
        """Wait until all active HTTP sessions have closed."""
        await self._idle.wait()

    @property
    def active(self) -> int:
        """Return the active transaction count."""
        return len(self._active)

    @property
    def waiting(self) -> int:
        """Return the waiting ticket count."""
        return len(self._waiting)

    def feedback(self, request_id: str) -> dict[str, str | int] | None:
        """Report an admitted HTTP operation without retaining history."""
        if request_id in self._active.values():
            state, position = "active", 0
        elif request_id in self._waiting.values():
            state, position = (
                "queued",
                list(self._waiting.values()).index(request_id) + 1,
            )
        else:
            return None
        return {
            "requestId": request_id,
            "state": state,
            "position": position,
            "total": self.waiting,
            "queueLimit": self.queue_limit,
            "transport": "http",
        }

    def _release(self, ticket: asyncio.Future[None]) -> None:
        """Free an active slot and wake the next waiter if not shutting down."""
        self._active.pop(ticket, None)
        if not self._closing:
            while self._waiters and len(self._active) < self.limit:
                next_ticket = self._waiters.popleft()
                if not next_ticket.done():
                    self._active[next_ticket] = self._waiting.get(next_ticket)
                    next_ticket.set_result(None)
                    break
        if not self._active:
            self._idle.set()

    def _discard_waiter(self, ticket: asyncio.Future[None]) -> None:
        """Clean up a queued ticket after timeout, cancellation or shutdown."""
        if ticket in self._waiters:
            self._waiters.remove(ticket)
        if ticket in self._active:
            self._release(ticket)
        elif not ticket.done():
            ticket.cancel()

    @asynccontextmanager
    async def transaction(self, deadline: Deadline, request_id: str | None = None):
        """Acquire and release one slot, bounded by the shared deadline."""
        if self._closing:
            raise HTTPPolicyError(ErrorKind.BUSY)
        ticket: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if len(self._active) < self.limit:
            self._active[ticket] = request_id
            self._idle.clear()
            ticket.set_result(None)
        else:
            if self.waiting >= self.queue_limit:
                raise HTTPPolicyError(ErrorKind.BUSY)
            self._waiting[ticket] = request_id
            self._waiters.append(ticket)
            try:
                async with asyncio.timeout(deadline.require()):
                    await asyncio.shield(ticket)
            except TimeoutError:
                self._discard_waiter(ticket)
                raise HTTPPolicyError(ErrorKind.DEADLINE) from None
            except BaseException:
                self._discard_waiter(ticket)
                raise
            finally:
                self._waiting.pop(ticket, None)
        try:
            yield
        finally:
            self._release(ticket)

    def status(self) -> dict[str, int]:
        """Report only the aggregate HTTP queue counts."""
        return {
            "active": self.active,
            "queued": self.waiting,
            "limit": self.limit,
            "queueLimit": self.queue_limit,
        }


http_admission = HTTPAdmission()


def proxy_options(proxy: Mapping[str, str | None] | None) -> dict[str, Any]:
    """Validate one selected proxy and map it to native client options."""
    if proxy is None:
        return {}
    server = proxy.get("server")
    try:
        if not server or re.search(r"[\x00-\x20\x7f\\]", server):
            raise ValueError  # noqa: TRY301 - redact proxy details below
        parsed = urlsplit(server)
        if (
            parsed.scheme
            not in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError  # noqa: TRY301 - redact proxy details below
    except ValueError:
        raise HTTPPolicyError(ErrorKind.INVALID_PROXY) from None
    result: dict[str, Any] = {"proxy": server}
    username, password = proxy.get("username"), proxy.get("password")
    if username is not None or password is not None:
        result["proxy_auth"] = (username or "", password or "")
    return result


def create_session(proxy: Mapping[str, str | None] | None):
    """Create a fresh curl_cffi session per operation, with no ambient proxies or retries."""
    try:
        # Load the optional engine lazily.
        from curl_cffi.requests import AsyncSession  # noqa: PLC0415
    except ImportError:
        raise HTTPPolicyError(ErrorKind.UNAVAILABLE) from None
    # The HTTP transport is a distinct, honest client identity. No browser
    # clearance is transplanted between its jar and Firefox's context.
    return AsyncSession(
        max_clients=1,
        trust_env=False,
        allow_redirects=False,
        retry=0,
        verify=True,
        raise_for_status=False,
        default_headers=False,
        headers={"User-Agent": HTTP_USER_AGENT},
        **proxy_options(proxy),
    )


@dataclass(frozen=True, repr=False)
class HTTPExecution:
    disposition: Disposition
    response: LinkResponse


async def execute_http(
    request: LinkRequest,
    *,
    proxy: Mapping[str, str | None] | None = None,
    request_id: UUID | str | None = None,
    deadline: Deadline | None = None,
    admission: HTTPAdmission | None = None,
    session_factory: Callable | None = None,
    body_limit: int = MAX_RESPONSE_BYTES,
) -> HTTPExecution:
    """
    Execute one explicit GET/POST using the same response contract as Byparr.

    No browser acquisition, fallback, clearance replay, persistent shared jar or
    application-level retry. The caller decides whether a positive interstitial
    disposition can be handled by another transport; it cannot replay POST here.
    """
    if request.has_scripts or request.preflight_url or request.replay_post_on_challenge:
        raise HTTPPolicyError(ErrorKind.UNSUPPORTED_REQUEST)
    start = int(time.time() * 1000)
    deadline = deadline or Deadline(request.max_timeout)
    admission = admission or http_admission
    session_factory = session_factory or create_session
    method = "POST" if request.cmd == "request.post" else "GET"
    headers = dict(request.headers)
    body = (request.post_data or "").encode("utf-8") if method == "POST" else None
    if method == "POST" and not header(headers, "content-type"):
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    chain = RedirectChain(request.url, method, headers, body, deadline)
    initial = chain.current.target.url
    # Reject bad proxy options before admitting or constructing the session.
    proxy_options(proxy)
    async with admission.transaction(
        deadline,
        str(request_id or request.request_id)
        if (request_id or request.request_id)
        else None,
    ):
        timeout = asyncio.timeout(deadline.require())
        try:
            async with timeout, session_factory(proxy) as session:
                while True:
                    hop = chain.current
                    async with session.stream(
                        hop.method,
                        hop.target.url,
                        data=hop.body,
                        headers=dict(hop.headers),
                        timeout=deadline.require(),
                        allow_redirects=False,
                        quote=False,
                        stream_buffer_chunks=_STREAM_BUFFER_CHUNKS,
                    ) as upstream:
                        chain.observe_url(upstream.url, cookies=session.cookies.jar)
                        status = upstream.status_code
                        target_headers = dict(upstream.headers)
                        if status in REDIRECTS:
                            location = header(target_headers, "location") or None
                        else:
                            location = None
                            media = content_mime(
                                header(target_headers, "content-type", "text/html")
                            )
                            if request.return_only_cookies and media != "text/html":
                                data = b""
                            else:
                                if not request.return_only_cookies and media in {
                                    "application/octet-stream",
                                    "application/epub+zip",
                                }:
                                    raise HTTPPolicyError(ErrorKind.UNSUPPORTED_CONTENT)
                                data = await read_bounded(
                                    upstream.aiter_content(),
                                    deadline,
                                    limit=body_limit,
                                    content_length=header(
                                        target_headers, "content-length"
                                    ),
                                )
                            disposition = response_disposition(
                                status, target_headers, body=data
                            )
                            content_type, content = format_response(
                                data,
                                target_headers,
                                cookies_only=request.return_only_cookies,
                            )
                    if status in REDIRECTS:
                        # Advance after closing the redirect stream so accepted
                        # cookie changes from the hop have settled in the jar.
                        chain.advance(status, location, cookies=session.cookies.jar)
                        continue
                    # Snapshot cookies after the streaming response is closed so
                    # all accepted cookie changes from the hop have settled.
                    final = chain.current.target.url
                    cookies = scoped_cookies(session.cookies.jar, (initial, final))
                    result = LinkResponse(
                        request_id=request_id or request.request_id,
                        start_timestamp=start,
                        message="Success",
                        solution=Solution(
                            url=final,
                            status=status,
                            headers=target_headers,
                            user_agent=HTTP_USER_AGENT,
                            response=content,
                            cookies=cookies,
                            content_type=content_type,
                        ),
                    )
                    deadline.require()
                    return HTTPExecution(disposition, result)
        except TimeoutError:
            raise HTTPPolicyError(
                ErrorKind.DEADLINE if timeout.expired() else ErrorKind.NETWORK
            ) from None
        except OSError, ValueError:
            # Native client exceptions can contain target URLs, cookies, or
            # proxy credentials. Never expose or log their raw diagnostic.
            raise HTTPPolicyError(ErrorKind.NETWORK) from None
