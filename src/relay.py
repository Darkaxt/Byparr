"""
Fetch pages and images through a clearance the browser already obtained.

One browser solve per site; the requests themselves use a native client with the
browser's TLS family, exit address, user agent and clearance cookie. Nothing is
written to disk, and URLs, cookies and bodies are never logged.
"""

import asyncio
import base64
import binascii
import json
import socket
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
)
from dataclasses import dataclass
from http import HTTPMethod, HTTPStatus
from http.cookiejar import Cookie
from http.cookies import CookieError, SimpleCookie
from ipaddress import ip_address, ip_network
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urljoin

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.responses import StreamingResponse

from src.admission import run_until_disconnect
from src.challenge import solve_challenge
from src.engine import Error as PlaywrightError
from src.engine import TimeoutError as PlaywrightTimeoutError
from src.http_policy import (
    REDIRECTS,
    Deadline,
    ErrorKind,
    HTTPPolicyError,
    ParsedURL,
    RedirectChain,
    RequestHop,
    content_mime,
    header,
    parse_url,
)
from src.http_transport import HTTPAdmission
from src.models import MAX_HEADER_BYTES, check_header
from src.proxy import select_proxy
from src.utils import TimeoutTimer, get_browser, remaining_ms

if TYPE_CHECKING:
    from curl_cffi.requests import AsyncSession, Response

CLEARANCE = "cf_clearance"
# Cloudflare compares the TLS/HTTP2 family with the user agent. The plain client
# is refused by some sites that accept this one with the same cookie.
IMPERSONATE = "firefox160"
SOLVE_SECONDS = 90
MAX_SITES = 64
MAX_WAITERS = 64
MAX_BODY = 1024 * 1024
MAX_RESPONSE = 64 * 1024 * 1024
MAX_COOKIE_PAIRS = 128
MAX_REPEATS = 2
IPV6 = 6
# Outside it, "global" forms can still embed a private IPv4 address (NAT64).
_IPV6_UNICAST = ip_network("2000::/3")
_NO_BODY = frozenset({204, 205, 304})
# Owned by the solver identity or by this hop's connection.
_IGNORED = frozenset(
    {
        "user-agent",
        "host",
        "content-length",
        "connection",
        "accept-encoding",
        "transfer-encoding",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "cookie",
    }
)
_REMOVED = frozenset({"content-encoding", "content-length", "transfer-encoding"})

router = APIRouter()
relay_admission = HTTPAdmission(8, 64)


class RelayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=16384)
    method: Literal["GET", "HEAD", "POST"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict, max_length=64)
    body: str | None = Field(None, max_length=4 * (MAX_BODY // 3 + 1))
    timeout: int = Field(60000, alias="maxTimeout", ge=1000, le=180000, strict=True)

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, value: dict[str, str]) -> dict[str, str]:
        """Bound and validate names and values before they reach the client."""
        if sum(len(k) + len(v.encode()) for k, v in value.items()) > MAX_HEADER_BYTES:
            message = "headers exceed 16 KiB"
            raise ValueError(message)
        for name, text in value.items():
            check_header(name, text)
        return value

    @model_validator(mode="after")
    def validate_body(self) -> RelayRequest:
        """Accept exact bytes, for POST only."""
        if self.body is not None and self.method != "POST":
            message = "body requires POST"
            raise ValueError(message)
        if len(self.content or b"") > MAX_BODY:
            message = "body exceeds 1 MiB"
            raise ValueError(message)
        return self

    @property
    def referer_origin(self) -> str | None:
        """Reduce the caller's Referer to its origin; ignore a malformed one."""
        try:
            return urljoin(parse_url(header(self.headers, "referer")).url, "/")
        except HTTPPolicyError:
            return None

    @property
    def content(self) -> bytes | None:
        """Decode the POST body; an omitted one is empty."""
        if self.method != "POST":
            return None
        try:
            return base64.b64decode(self.body or "", validate=True)
        except binascii.Error:
            message = "body must be base64"
            raise ValueError(message) from None


@dataclass(frozen=True, repr=False)
class Clearance:
    domain: str  # as the browser reports it: a leading dot includes subdomains
    value: str
    user_agent: str


async def browser_clearance(url: str) -> Clearance:
    """Solve one challenge in the shared browser and keep only its clearance."""
    try:
        async with asynccontextmanager(get_browser)() as dep:
            timer = TimeoutTimer(duration=SOLVE_SECONDS)
            async with asyncio.timeout(SOLVE_SECONDS):
                document = await dep.page.goto(
                    url, wait_until="domcontentloaded", timeout=remaining_ms(timer)
                )
                await solve_challenge(dep.page, timer)
                cookies = await dep.context.cookies([url])
                agent = document.request.headers.get("user-agent") if document else ""
    except TimeoutError, PlaywrightTimeoutError:
        raise HTTPPolicyError(ErrorKind.CHALLENGE) from None
    except PlaywrightError:
        # Browser diagnostics can include the target URL.
        raise HTTPPolicyError(ErrorKind.NETWORK) from None
    for cookie in cookies:
        if cookie["name"] == CLEARANCE and agent:
            return Clearance(cookie["domain"].lower(), cookie["value"], agent)
    raise HTTPPolicyError(ErrorKind.CHALLENGE)


@dataclass(eq=False)
class _Solve:
    task: asyncio.Task
    waiters: int = 0


class Clearances:
    """In-memory clearances by cookie domain, with one shared solve per host."""

    def __init__(self, solver: Callable[[str], Awaitable[Clearance]]):
        """Keep the solver replaceable; no browser is touched until it is needed."""
        self._solver = solver
        self._sites: OrderedDict[str, Clearance] = OrderedDict()
        self._solves: dict[str, _Solve] = {}
        self._tasks: set[asyncio.Task] = set()
        self._closing = False

    def begin_shutdown(self) -> None:
        """Stop starting or joining new clearance solves during shutdown."""
        self._closing = True

    def reset(self) -> None:
        """Re-open clearance solves for a fresh server lifespan."""
        self._closing = False

    def find(self, host: str) -> Clearance | None:
        """Return the most specific clearance whose cookie covers this host."""
        labels = host.split(".")
        parents = ("." + ".".join(labels[index:]) for index in range(len(labels)))
        for domain in (host, *parents):
            if domain in self._sites:
                self._sites.move_to_end(domain)
                return self._sites[domain]
        return None

    async def _run(self, url: str) -> None:
        clearance = await self._solver(url)
        self._sites[clearance.domain] = clearance
        # Older entries with a narrower scope would hide the new one.
        host = parse_url(url).origin[1]
        while (found := self.find(host)) is not None and found is not clearance:
            del self._sites[found.domain]
        self._sites.move_to_end(clearance.domain)
        while len(self._sites) > MAX_SITES:
            self._sites.popitem(last=False)

    def _start(self, host: str, url: str) -> _Solve:
        solve = _Solve(asyncio.create_task(self._run(url)))
        self._solves[host] = solve
        self._tasks.add(solve.task)

        def finished(task: asyncio.Task) -> None:
            self._tasks.discard(task)
            if self._solves.get(host) is solve:
                del self._solves[host]
            if not task.cancelled():
                task.exception()  # Every waiter may already have left.

        solve.task.add_done_callback(finished)
        return solve

    @property
    def waiting(self) -> int:
        """Count requests waiting for a solve; they hold no fetch slot."""
        return sum(solve.waiters for solve in self._solves.values())

    async def refresh(self, target: ParsedURL, deadline: Deadline) -> None:
        """Join or start this host's solve; stop it once nobody waits for it."""
        if self._closing or self.waiting >= MAX_WAITERS:
            raise HTTPPolicyError(ErrorKind.BUSY)
        host = target.origin[1]
        solve = self._solves.get(host) or self._start(host, target.url)
        solve.waiters += 1
        try:
            async with asyncio.timeout(deadline.require()):
                await asyncio.shield(solve.task)
        except TimeoutError:
            raise HTTPPolicyError(ErrorKind.CHALLENGE) from None
        finally:
            solve.waiters -= 1
            if not solve.waiters and not solve.task.done():
                solve.task.cancel()
                if self._solves.get(host) is solve:
                    del self._solves[host]


clearances = Clearances(browser_clearance)


def relay_status() -> dict[str, int]:
    """Report fetch slots and the requests waiting for a browser solve."""
    return relay_admission.status() | {
        "solving": clearances.waiting,
        "solvingLimit": MAX_WAITERS,
    }


async def _lookup(host: str, port: int) -> list[str]:
    records = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return [record[4][0] for record in records]


async def public_addresses(host: str, port: int) -> list[str]:
    """Resolve once and refuse any name that has a non-public address."""
    try:
        addresses = list(dict.fromkeys(await _lookup(host, port)))
    except OSError:
        raise HTTPPolicyError(ErrorKind.NETWORK) from None
    for address in addresses:
        ip = ip_address(address)
        if (
            not ip.is_global
            or ip.is_multicast
            or (ip.version == IPV6 and ip not in _IPV6_UNICAST)
        ):
            raise HTTPPolicyError(ErrorKind.NON_PUBLIC)
    return addresses


def create_session():
    """Open an operation-owned client; its cookie jar never outlives the request."""
    from curl_cffi.requests import AsyncSession  # noqa: PLC0415 - optional engine

    return AsyncSession(
        max_clients=1,
        trust_env=False,
        allow_redirects=False,
        retry=0,
        impersonate=IMPERSONATE,
    )


def _load_cookies(session: AsyncSession, job: RelayRequest, target: ParsedURL) -> None:
    """Give the caller's cookies to its own target host, never to its subdomains."""
    # Cookies.set() cannot say host-only: a domain includes the subdomains and an
    # empty one matches whichever host is asked next.
    from curl_cffi.requests.cookies import CurlMorsel  # noqa: PLC0415 - optional engine

    secure = target.origin[0] == "https"
    pairs = header(job.headers, "cookie").split(";")
    for pair in pairs[:MAX_COOKIE_PAIRS]:
        name, separator, value = pair.strip().partition("=")
        if separator and name and name != CLEARANCE:
            morsel = CurlMorsel(name, value, hostname=target.origin[1], secure=secure)
            session.cookies.update_cookies_from_curl([morsel])


def _load_clearance(session: AsyncSession, clearance: Clearance) -> None:
    """Hold exactly one clearance, scoped as the browser received it."""
    from curl_cffi.requests.cookies import CurlMorsel  # noqa: PLC0415 - optional engine

    jar = session.cookies.jar
    for cookie in [c for c in jar if c.name == CLEARANCE]:
        jar.clear(cookie.domain, cookie.path, cookie.name)
    morsel = CurlMorsel(
        CLEARANCE,
        clearance.value,
        hostname=clearance.domain,
        subdomains=clearance.domain.startswith("."),
        secure=True,
    )
    session.cookies.update_cookies_from_curl([morsel])


def _hop_headers(
    job: RelayRequest, hop: RequestHop, clearance: Clearance | None
) -> dict[str, str]:
    headers = {k: v for k, v in hop.headers.items() if k.lower() not in _IGNORED}
    # The redirect policy drops caller headers across origins. Image hosts check
    # the referring site, so send what a browser would: its origin only.
    if job.referer_origin and not header(headers, "referer"):
        headers["Referer"] = job.referer_origin
    if clearance is not None:
        headers["User-Agent"] = clearance.user_agent
    return headers


@dataclass(frozen=True, repr=False)
class Exchange:
    upstream: Response
    url: str
    headers: list[tuple[str, str]]
    length: int | None  # of the body that will really arrive, if declared
    deadline: Deadline


def _body_length(method: str, upstream: Response) -> int | None:
    """Read the declared body size; HEAD and 304 describe a body never sent."""
    if method == HTTPMethod.HEAD or upstream.status_code in _NO_BODY:
        return 0
    length = header(upstream.headers, "content-length")
    return int(length[:20]) if length.isdecimal() else None


def _is_clearance(value: str) -> bool:
    try:
        return CLEARANCE in SimpleCookie(value)
    except CookieError:
        return value.lstrip().startswith(CLEARANCE + "=")


@asynccontextmanager
async def _transfer(
    stream: AbstractAsyncContextManager[Response],
) -> AsyncIterator[Response]:
    """Close a transfer without repeating the cancellation that ended it."""
    upstream = await stream.__aenter__()
    try:
        yield upstream
    finally:
        try:
            await stream.__aexit__(None, None, None)
        except asyncio.CancelledError:
            # A client that left cancels curl-cffi's own task too; closing then
            # raises again although nobody is cancelling this request any more.
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise


def _relay_cookies(session: AsyncSession) -> list[Cookie]:
    """Exclude cf_clearance, which is owned by the challenge retry loop."""
    return [c for c in session.cookies.jar if c.name != CLEARANCE]


async def exchange(job: RelayRequest, stack: AsyncExitStack) -> Exchange:
    """Follow the operation to its final response; the stack owns what stays open."""
    deadline = Deadline(job.timeout / 1000)
    session = await stack.enter_async_context(create_session())
    _load_cookies(session, job, parse_url(job.url))
    chain = RedirectChain(
        job.url,
        job.method,
        job.headers,
        job.content,
        deadline,
        cookies=_relay_cookies(session),
    )
    from curl_cffi import CurlOpt  # noqa: PLC0415 - optional engine

    earlier: list[tuple[str, str]] = []  # (host, Set-Cookie) from redirects
    solved, repeats = False, 0
    while True:
        hop = chain.current
        _, host, port = hop.target.origin
        redirect: tuple[int, str | None] | None = None
        async with AsyncExitStack() as attempt:
            await attempt.enter_async_context(relay_admission.transaction(deadline))
            addresses = await _bounded(public_addresses(host, port), deadline)
            clearance = clearances.find(host)
            if clearance is not None:
                _load_clearance(session, clearance)
            # Pin the checked addresses: a second lookup could answer differently.
            literal = [f"[{a}]" if ":" in a else a for a in addresses]
            session.curl_options[CurlOpt.RESOLVE] = [
                f"{host}:{port}:{','.join(literal)}"
            ]
            upstream = await _bounded(
                attempt.enter_async_context(
                    _transfer(
                        session.stream(
                            hop.method,
                            hop.target.url,
                            data=hop.body,
                            headers=_hop_headers(job, hop, clearance),
                            timeout=deadline.require(),
                            allow_redirects=False,
                            quote=False,
                            stream_buffer_chunks=8,
                        )
                    )
                ),
                deadline,
            )
            challenged = (
                header(upstream.headers, "cf-mitigated").strip().lower() == "challenge"
            )
            if not challenged:
                received = [
                    (name, value)
                    for name, value in upstream.headers.multi_items()
                    if name.lower() not in _REMOVED
                    and not (name.lower() == "set-cookie" and _is_clearance(value))
                ]
                status = upstream.status_code
                location = header(upstream.headers, "location") or None
                if status not in REDIRECTS:
                    deadline.require()
                    length = _body_length(hop.method, upstream)
                    if length is not None and length > MAX_RESPONSE:
                        raise HTTPPolicyError(ErrorKind.BODY_LIMIT)
                    stack.push_async_exit(attempt.pop_all())
                    # A redirect's cookies belong to the caller's own jar too.
                    kept = [("set-cookie", v) for h, v in earlier if h == host]
                    return Exchange(
                        upstream, hop.target.url, kept + received, length, deadline
                    )
                earlier += [
                    (host, value)
                    for name, value in received
                    if name.lower() == "set-cookie"
                ]
                repeats = 0
                redirect = (status, location)
        if redirect is not None:
            chain.advance(redirect[0], redirect[1], cookies=_relay_cookies(session))
            continue
        # The site did not process a challenged request, so this hop alone is
        # sent again. Another request may have renewed the clearance meanwhile.
        # Count the sends themselves: a POST gets exactly one repeat.
        repeats += 1
        if repeats > (1 if hop.method == "POST" else MAX_REPEATS):
            raise HTTPPolicyError(ErrorKind.CHALLENGE)
        if clearances.find(host) is clearance:
            if solved:
                raise HTTPPolicyError(ErrorKind.CHALLENGE)
            solved = True
            await clearances.refresh(hop.target, deadline)


async def _bounded[T](operation: Awaitable[T], deadline: Deadline) -> T:
    """Apply the one deadline and keep native diagnostics out of errors."""
    limit = asyncio.timeout(deadline.remaining())
    try:
        async with limit:
            return await operation
    except TimeoutError:
        raise HTTPPolicyError(
            ErrorKind.DEADLINE if limit.expired() else ErrorKind.NETWORK
        ) from None
    except OSError, ValueError:
        raise HTTPPolicyError(ErrorKind.NETWORK) from None


async def _lifetime() -> AsyncIterator[AsyncExitStack]:
    async with AsyncExitStack() as stack:
        yield stack


async def _body(result: Exchange) -> AsyncIterator[bytes]:
    """Pass the body on; raising fails the connection, so a part never looks whole."""
    chunks = result.upstream.aiter_content()
    size = 0
    while (chunk := await _bounded(anext(chunks, None), result.deadline)) is not None:
        size += len(chunk)
        if size > MAX_RESPONSE:
            raise HTTPPolicyError(ErrorKind.BODY_LIMIT)
        yield chunk


def _compressible(mime: str) -> bool:
    return mime.startswith("text/") or mime.endswith(("json", "xml", "javascript"))


@router.post("/v1/relay", response_class=StreamingResponse)
async def relay(
    job: RelayRequest,
    request: Request,
    stack: Annotated[AsyncExitStack, Depends(_lifetime, scope="request")],
) -> StreamingResponse:
    """Return the target's exact bytes, with its status and headers alongside."""
    if any(name.lower().startswith("x-proxy-") for name in request.headers):
        # A clearance is only valid for the exit address that solved it.
        raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, "Invalid headers")
    if select_proxy() is not None:
        # The proxy would resolve names itself, past the public-address check.
        raise HTTPException(
            HTTPStatus.SERVICE_UNAVAILABLE, "Relay is unavailable with a proxy"
        )
    try:
        parse_url(job.url)
        result = await run_until_disconnect(exchange(job, stack), request)
    except HTTPPolicyError as error:
        raise HTTPException(error.status_code, str(error)) from None
    upstream = result.upstream
    metadata = json.dumps(result.headers, separators=(",", ":")).encode()
    headers = {
        "X-Relay-Status": str(upstream.status_code),
        "X-Relay-Url": result.url,
        "X-Relay-Headers": base64.b64encode(metadata).decode("ascii"),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if result.length is not None and not header(upstream.headers, "content-encoding"):
        headers["Content-Length"] = str(result.length)
    if not _compressible(content_mime(header(upstream.headers, "content-type"))):
        headers["Content-Encoding"] = "identity"
    # The target's own type is in X-Relay-Headers; its pages must not run here.
    return StreamingResponse(
        _body(result), media_type="application/octet-stream", headers=headers
    )
