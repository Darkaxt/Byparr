"""
Transport-independent HTTP request, redirect and bounded-response rules.

No network client, browser, global session or service-specific solver is used
here. The caller owns transport I/O and must apply the remaining deadline to
all awaits, including response acquisition and cancellation.
"""

import asyncio
import base64
import hashlib
import math
import re
import time
from collections.abc import AsyncIterable, Callable, Iterable, Mapping
from dataclasses import dataclass
from email.message import Message
from enum import StrEnum
from html.parser import HTMLParser
from http import HTTPStatus
from http.cookiejar import Cookie
from ipaddress import ip_address
from types import MappingProxyType
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

MAX_DNS_NAME_LENGTH = 253
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_COOKIE_RETURNS = 3
REDIRECTS = frozenset({301, 302, 303, 307, 308})
_BODY_HEADERS = frozenset(
    {
        "content-type",
        "content-length",
        "content-encoding",
        "content-language",
        "content-location",
        "content-md5",
        "transfer-encoding",
        "digest",
        "expect",
    }
)
# An arbitrary caller-defined header (e.g. X-API-Key) may also carry secrets.
# Retain only clearly non-credential-bearing negotiation headers cross-origin.
_CROSS_ORIGIN_HEADERS = frozenset({"accept", "accept-language", "cache-control"})


class ErrorKind(StrEnum):
    INVALID_URL = "invalid_url"
    INVALID_REDIRECT = "invalid_redirect"
    REDIRECT_LOOP = "redirect_loop"
    DOWNGRADE = "https_downgrade"
    CROSS_ORIGIN_POST = "cross_origin_post"
    DEADLINE = "deadline"
    BODY_LIMIT = "body_limit"
    UNSUPPORTED_CONTENT = "unsupported_content"
    NETWORK = "network"
    BUSY = "http_busy"
    UNAVAILABLE = "http_unavailable"
    UNSUPPORTED_REQUEST = "unsupported_http_request"
    INVALID_PROXY = "invalid_http_proxy"
    NON_PUBLIC = "non_public_target"
    CHALLENGE = "challenge"


_ERRORS = {
    ErrorKind.INVALID_URL: (HTTPStatus.UNPROCESSABLE_ENTITY, "Invalid HTTP(S) URL"),
    ErrorKind.INVALID_REDIRECT: (HTTPStatus.BAD_GATEWAY, "Invalid HTTP redirect"),
    ErrorKind.REDIRECT_LOOP: (HTTPStatus.BAD_GATEWAY, "HTTP redirect loop"),
    ErrorKind.DOWNGRADE: (HTTPStatus.BAD_GATEWAY, "HTTPS downgrade refused"),
    ErrorKind.CROSS_ORIGIN_POST: (
        HTTPStatus.BAD_GATEWAY,
        "Cross-origin POST redirect requires browser transport",
    ),
    ErrorKind.DEADLINE: (
        HTTPStatus.REQUEST_TIMEOUT,
        "HTTP operation exceeded maxTimeout",
    ),
    ErrorKind.BODY_LIMIT: (
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        "HTTP response exceeds size limit",
    ),
    ErrorKind.UNSUPPORTED_CONTENT: (
        HTTPStatus.BAD_GATEWAY,
        "Unsupported binary response",
    ),
    ErrorKind.NETWORK: (
        HTTPStatus.BAD_GATEWAY,
        "HTTP transport could not reach the target",
    ),
    ErrorKind.BUSY: (
        HTTPStatus.SERVICE_UNAVAILABLE,
        "HTTP queue full; no request submitted",
    ),
    ErrorKind.UNAVAILABLE: (
        HTTPStatus.SERVICE_UNAVAILABLE,
        "HTTP transport dependency unavailable",
    ),
    ErrorKind.UNSUPPORTED_REQUEST: (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "Operation requires browser transport",
    ),
    ErrorKind.INVALID_PROXY: (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "Invalid HTTP transport proxy",
    ),
    ErrorKind.NON_PUBLIC: (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "Target address is not public",
    ),
    ErrorKind.CHALLENGE: (
        HTTPStatus.REQUEST_TIMEOUT,
        "Challenge not solved in time",
    ),
}


class HTTPPolicyError(Exception):
    """Stable redacted errors; exception strings never contain target URLs."""

    def __init__(self, kind: ErrorKind):
        """Map the typed failure to a safe status and public message."""
        self.kind = kind
        self.status_code, message = _ERRORS[kind]
        super().__init__(message)


class Disposition(StrEnum):
    RESPONSE = "response"
    BROWSER_REQUIRED = "browser_required"
    DENIED = "denied"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True, repr=False)
class ParsedURL:
    url: str
    origin: tuple[str, str, int]
    path: str


def _host(value: str) -> str:
    """Normalize DNS names and IP literals for origin and cookie comparisons."""
    if "%" in value:
        raise ValueError
    try:
        return ip_address(value).compressed
    except ValueError:
        # Percent-encoded hostnames, raw zone IDs and ambiguous separators are
        # not passed to another URL parser with potentially different semantics.
        if any(c in value for c in "%[]:/\\"):
            raise ValueError from None
        encoded = value.encode("idna").decode("ascii").lower()
        labels = encoded.removesuffix(".").split(".")
        if len(encoded.removesuffix(".")) > MAX_DNS_NAME_LENGTH or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels
        ):
            raise ValueError from None
        # Avoid ambiguous numeric hosts that curl/browser parsers can treat as IPs.
        if all(
            label.isdecimal() or re.fullmatch(r"0x[0-9a-f]+", label) for label in labels
        ):
            raise ValueError from None
        return encoded


def parse_url(value: str) -> ParsedURL:
    """Canonicalize the actual HTTP request target; fragments are never sent."""
    if (
        not isinstance(value, str)
        or not value
        or re.search(r"[\x00-\x20\x7f\\]", value)
    ):
        raise HTTPPolicyError(ErrorKind.INVALID_URL)
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if (
            scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError  # noqa: TRY301 - redact invalid target details below
        authority = (
            r"\[[^\]]+\](?::[0-9]{1,5})?"
            if parsed.netloc.startswith("[")
            else r"[^:]+(?::[0-9]{1,5})?"
        )
        if not re.fullmatch(authority, parsed.netloc):
            raise ValueError  # noqa: TRY301 - redact invalid target details below
        host = _host(parsed.hostname)
        supplied_port = parsed.port
        if supplied_port == 0:
            raise ValueError  # noqa: TRY301 - redact invalid target details below
        default_port = 443 if scheme == "https" else 80
        port = supplied_port if supplied_port is not None else default_port
        netloc = f"[{host}]" if ":" in host else host
        if port != default_port:
            netloc = f"{netloc}:{port}"
        # Encode non-ASCII URI components without rewriting existing escapes or
        # query delimiters; signed query strings keep their original ordering.
        path = quote(parsed.path or "/", safe="/:@!$&'()*+,;=-._~%[]")
        query = quote(parsed.query, safe="/?:@!$&'()*+,;=-._~%[]")
        url = urlunsplit((scheme, netloc, path, query, ""))
    except ValueError, UnicodeError:
        raise HTTPPolicyError(ErrorKind.INVALID_URL) from None
    return ParsedURL(url, (scheme, host, port), path)


class Deadline:
    """One execution budget for the entire chain, not one timeout per hop."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic):
        """Set a single monotonic deadline."""
        if not math.isfinite(seconds) or seconds <= 0:
            raise HTTPPolicyError(ErrorKind.DEADLINE)
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        """Return the remaining seconds, clamped to zero."""
        return max(0.0, self._end - self._clock())

    def require(self) -> float:
        """Return the remaining seconds or reject an exhausted operation."""
        seconds = self.remaining()
        if seconds <= 0:
            raise HTTPPolicyError(ErrorKind.DEADLINE)
        return seconds


@dataclass(frozen=True, repr=False)
class RequestHop:
    target: ParsedURL
    method: str
    headers: Mapping[str, str]
    body: bytes | None


class RedirectChain:
    """Track one operation. Follow explicit redirects, never retry a response."""

    def __init__(
        self,
        url: str,
        method: str,
        headers: Mapping[str, str],
        body: bytes | None,
        deadline: Deadline,
        *,
        cookies: Iterable[Cookie] = (),
        now: float | None = None,
    ):
        """Start tracking the normalized original request."""
        if method not in {"GET", "HEAD", "POST"} or (
            method != "POST" and body is not None
        ):
            message = "Invalid HTTP method or body"
            raise ValueError(message)
        self.deadline = deadline
        self.deadline.require()
        self.current = RequestHop(
            parse_url(url), method, MappingProxyType(dict(headers)), body
        )
        initial = _cookie_digest(cookies, self.current.target, now)
        self._visited: dict[tuple[str, str], set[bytes]] = {
            (method, self.current.target.url): {initial}
        }

    def _record_visit(
        self,
        method: str,
        target: ParsedURL,
        cookies: Iterable[Cookie],
        now: float | None,
    ) -> None:
        key = method, target.url
        digest = _cookie_digest(cookies, target, now)
        seen = self._visited.get(key)
        if seen is None:
            self._visited[key] = {digest}
            return
        if digest in seen or len(seen) > MAX_COOKIE_RETURNS:
            raise HTTPPolicyError(ErrorKind.REDIRECT_LOOP)
        seen.add(digest)

    def observe_url(
        self,
        url: str,
        *,
        cookies: Iterable[Cookie] = (),
        now: float | None = None,
    ) -> None:
        """Use the effective URL for relative redirects, without implicit origin changes."""
        target = parse_url(url)
        current = self.current
        if target.origin != current.target.origin:
            raise HTTPPolicyError(ErrorKind.INVALID_REDIRECT)
        if target.url != current.target.url:
            self._record_visit(current.method, target, cookies, now)
            self.current = RequestHop(
                target, current.method, current.headers, current.body
            )

    def advance(
        self,
        status: int,
        location: str | None,
        *,
        cookies: Iterable[Cookie] = (),
        now: float | None = None,
    ) -> RequestHop | None:
        """Return the next hop only for an actual HTTP redirect response."""
        self.deadline.require()
        if status not in REDIRECTS:
            return None
        # urljoin may silently trim malformed location text. Validate before it.
        if (
            not isinstance(location, str)
            or not location
            or re.search(r"[\x00-\x20\x7f\\]", location)
        ):
            raise HTTPPolicyError(ErrorKind.INVALID_REDIRECT)
        current = self.current
        try:
            target = parse_url(urljoin(current.target.url, location))
        except ValueError, HTTPPolicyError:
            raise HTTPPolicyError(ErrorKind.INVALID_REDIRECT) from None
        if current.target.origin[0] == "https" and target.origin[0] != "https":
            raise HTTPPolicyError(ErrorKind.DOWNGRADE)
        method, body = current.method, current.body
        headers = dict(current.headers)
        if method == "POST" and status in {301, 302, 303}:
            method, body = "GET", None
            headers = {
                k: v for k, v in headers.items() if k.lower() not in _BODY_HEADERS
            }
        if target.origin != current.target.origin:
            if method == "POST":
                # Explicit same-origin 307/308 redirects preserve a POST body.
                # Never forward a non-idempotent HTTP-mode body to another origin.
                # The existing default browser mode retains its prior contract.
                raise HTTPPolicyError(ErrorKind.CROSS_ORIGIN_POST)
            headers = {
                k: v for k, v in headers.items() if k.lower() in _CROSS_ORIGIN_HEADERS
            }
        self._record_visit(method, target, cookies, now)
        self.current = RequestHop(target, method, MappingProxyType(headers), body)
        return self.current


def header(headers: Mapping[str, str], name: str, default: str = "") -> str:
    """Read a header case-insensitively without logging its value."""
    return next((v for k, v in headers.items() if k.lower() == name.lower()), default)


async def read_bounded(
    chunks: AsyncIterable[bytes],
    deadline: Deadline,
    *,
    limit: int = MAX_RESPONSE_BYTES,
    content_length: str = "",
) -> bytes:
    """Read at most limit decoded bytes within the same operation deadline."""
    if limit < 0:
        message = "Invalid response size limit"
        raise ValueError(message)
    # Compare digit count first to avoid int() resource costs on huge headers.
    if re.fullmatch(r"[0-9]+", content_length):
        digits = content_length.lstrip("0") or "0"
        if len(digits) > len(str(limit)) or int(digits) > limit:
            raise HTTPPolicyError(ErrorKind.BODY_LIMIT)
    data = bytearray()
    timeout = asyncio.timeout(deadline.require())
    try:
        async with timeout:
            async for chunk in chunks:
                deadline.require()
                if len(chunk) > limit - len(data):
                    raise HTTPPolicyError(ErrorKind.BODY_LIMIT)
                data.extend(chunk)
    except TimeoutError:
        raise HTTPPolicyError(
            ErrorKind.DEADLINE if timeout.expired() else ErrorKind.NETWORK
        ) from None
    deadline.require()
    return bytes(data)


def content_mime(content_type: str) -> str:
    """Normalize MIME type without parameters."""
    return content_type.split(";", 1)[0].strip().lower()


class _NoticeText(HTMLParser):
    """Read document text, excluding page metadata and embedded code."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    _hidden_tags = frozenset(
        {"head", "title", "script", "style", "noscript", "template"}
    )

    _breaks = frozenset(
        {
            "address",
            "article",
            "aside",
            "br",
            "div",
            "footer",
            "header",
            "hr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "li",
            "main",
            "nav",
            "p",
            "pre",
            "section",
            "td",
            "th",
            "tr",
        }
    )

    def _boundary(self, tag: str) -> None:
        if self.hidden:
            return
        if tag in self._breaks:
            self.parts.append(" ")
        elif tag in {"q", "blockquote"}:
            self.parts.append('"')

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002 - HTMLParser callback
        if tag in self._hidden_tags:
            self.hidden += 1
        self._boundary(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._hidden_tags:
            self.hidden = max(0, self.hidden - 1)
        self._boundary(tag)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def browser_notice(html: str) -> bool:
    """Identify only the exact existing browser notice text."""
    parser = _NoticeText()
    parser.feed(html)
    parser.close()
    text = " ".join("".join(parser.parts).lower().split()).rstrip(" .…")
    return text == "wait a moment, checking your browser"


def response_disposition(
    status: int, headers: Mapping[str, str], *, body: bytes | None = None
) -> Disposition:
    """
    Only a positive browser-interstitial signal may propose browser fallback.

    Use the same exact unresolved-browser notice recognizer as the browser
    content path. A generic 403,
    429, network error or unrelated background script is not a fallback signal.
    """
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return Disposition.RATE_LIMITED
    if status in {401, 407, 451}:
        return Disposition.DENIED
    media = content_mime(header(headers, "content-type", "text/html"))
    if (
        media == "text/html"
        and status in {200, 403, 503}
        and (
            header(headers, "cf-mitigated").strip().casefold() == "challenge"
            or (body is not None and browser_notice(format_response(body, headers)[1]))
        )
    ):
        return Disposition.BROWSER_REQUIRED
    if status == HTTPStatus.FORBIDDEN:
        return Disposition.DENIED
    return Disposition.RESPONSE


def is_pdf(body: bytes) -> bool:
    """Recognize a PDF as readers do: its signature starts in the first 1 KiB."""
    return b"%PDF-" in body[:1024]


def format_response(
    body: bytes, headers: Mapping[str, str], *, cookies_only: bool = False
) -> tuple[str, str]:
    """Build the existing solution contentType/response fields from bounded bytes."""
    if cookies_only:
        return "text/html", ""
    content_type = header(headers, "content-type", "text/html")
    mime = content_mime(content_type)
    if mime == "application/pdf":
        # An error page under this type must not be saved as a document.
        if not is_pdf(body):
            raise HTTPPolicyError(ErrorKind.UNSUPPORTED_CONTENT)
        return content_type, base64.b64encode(body).decode("ascii")
    if mime.startswith("text/") or mime == "application/json" or mime.endswith("+json"):
        msg = Message()
        msg["content-type"] = content_type
        charset = msg.get_content_charset() or "utf-8"
        try:
            return content_type, body.decode(charset, errors="replace")
        except LookupError, UnicodeError:
            return content_type, body.decode("utf-8", errors="replace")
    if not body and mime not in {"application/epub+zip", "application/octet-stream"}:
        return content_type, ""
    raise HTTPPolicyError(ErrorKind.UNSUPPORTED_CONTENT)


def _cookie_digest(
    cookies: Iterable[Cookie], target: ParsedURL, now: float | None = None
) -> bytes:
    """Hash the cookies that would be sent to target, never retaining values."""
    at = time.time() if now is None else now
    pairs = sorted(
        (cookie.name, cookie.value or "")
        for cookie in cookies
        if _cookie_matches(cookie, target, at)
    )
    digest = hashlib.sha256()
    for name, value in pairs:
        name_bytes = name.encode("utf-8", "surrogateescape")
        value_bytes = value.encode("utf-8", "surrogateescape")
        digest.update(f"{len(name_bytes)}:{len(value_bytes)}:".encode("ascii"))
        digest.update(name_bytes)
        digest.update(value_bytes)
    return digest.digest()


def _cookie_matches(cookie: Cookie, target: ParsedURL, now: float) -> bool:
    if cookie.is_expired(now) or (cookie.secure and target.origin[0] != "https"):
        return False
    try:
        domain = _host(cookie.domain.lstrip("."))
    except ValueError, UnicodeError:
        return False
    host = target.origin[1]
    if host != domain:
        if not cookie.domain_specified or not host.endswith("." + domain):
            return False
        # IP addresses cannot own subdomain cookies.
        try:
            ip_address(domain)
        except ValueError:
            pass
        else:
            return False
    path = cookie.path or "/"
    return target.path == path or (
        target.path.startswith(path)
        and (path.endswith("/") or target.path[len(path) :].startswith("/"))
    )


def scoped_cookies(
    cookies: Iterable[Cookie], urls: Iterable[str], *, now: float | None = None
) -> list[dict[str, object]]:
    """
    Return only cookies applicable to the selected initial/final URLs.

    This is response serialization, not the transport cookie jar's send policy;
    preserve host-only/domain, path, secure and expiry scope when sending too.
    """
    targets = tuple(parse_url(url) for url in urls)
    now = time.time() if now is None else now
    records = []
    for cookie in cookies:
        if not any(_cookie_matches(cookie, target, now) for target in targets):
            continue
        record = {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "expires": cookie.expires if cookie.expires is not None else -1,
            "httpOnly": any(
                cookie.has_nonstandard_attr(k)
                for k in ("HttpOnly", "httponly", "HTTPOnly")
            )
            or str(cookie.get_nonstandard_attr("http_only", default=False)).casefold()
            == "true",
            "secure": cookie.secure,
        }
        same_site = next(
            (
                cookie.get_nonstandard_attr(k)
                for k in ("SameSite", "samesite", "sameSite")
                if cookie.has_nonstandard_attr(k)
            ),
            None,
        )
        if isinstance(same_site, str) and same_site.casefold() in {
            "strict",
            "lax",
            "none",
        }:
            record["sameSite"] = same_site.capitalize()
        records.append(record)
    return records
