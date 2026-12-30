"""Opt-in, one-origin EPUB delivery. Never navigate to an attachment."""

import asyncio
import base64
import os
import re
import struct
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, contextmanager
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from uuid import UUID
from zipfile import ZIP_STORED, ZipFile

from fastapi import Depends, HTTPException, Request
from playwright.async_api import Page, Route
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import StreamingResponse

from src.admission import run_until_disconnect
from src.utils import BrowserFactory, browser_admission, get_browser_factory

LIMIT = 32 << 20
CHUNK = 48 << 10
MIME = "application/epub+zip"


class Edition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    request_id: UUID | None = Field(None, alias="requestId")
    timeout: int = Field(60000, alias="maxTimeout", ge=1000, le=90000, strict=True)

    def origin(self) -> str:
        """Only a configured edition, never an arbitrary URL or a file link."""
        origin = os.getenv("BYPARR_EPUB_ORIGIN", "")
        if not re.fullmatch(r"https?://[a-z0-9.-]+(?::[0-9]{1,5})?", origin):
            raise HTTPException(503, "EPUB delivery disabled")
        if not self.url.startswith(origin) or not re.fullmatch(
            r"/book/[A-Za-z0-9_-]{1,128}/[A-Za-z0-9._~-]{1,512}\.html",
            self.url[len(origin) :],
        ):
            raise HTTPException(422, "Invalid edition")
        return origin


class Links(HTMLParser):
    def __init__(self):
        """Collect only explicit download anchors."""
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        """Reader and download controls can share the same button style."""
        fields = dict(attrs)
        if tag == "a" and "addDownloadedBook" in (fields.get("class") or "").split():
            self.links.append(fields.get("href") or "")


# The page contains only our inert document. No catalogue script runs in it.
# Fetch treats attachments like inline data, unlike navigation. Never follow a
# redirect, even to another path on the same origin. Pull one bounded slice at
# a time; don't serialize a complete file across the browser protocol.
_START = """async url => {
    const r = await fetch(url, {mode:'same-origin', redirect:'error', cache:'no-store'});
    if (r.status !== 200 || r.headers.has('content-range')) throw Error('status');
    const reader = r.body.getReader();
    let pending = new Uint8Array();
    window.pull = async limit => {
        while (!pending.length) {
            const {done, value} = await reader.read();
            if (done) return null;
            pending = value;
        }
        const part = pending.subarray(0, limit);
        pending = pending.subarray(limit);
        return btoa(String.fromCharCode(...part));
    };
    return [r.headers.get('content-type'), r.headers.get('content-length')];
}"""


async def _pull(page: Page, url: str, dest: Path, *, edition: bool) -> int:
    mime, length = await page.evaluate(_START, url)
    allowed = {"text/html"} if edition else {MIME, "application/octet-stream"}
    if mime.split(";")[0].strip().lower() not in allowed:
        raise ValueError
    cap = 2 << 20 if edition else LIMIT
    if not edition:
        if not length or not length.isdecimal() or not int(length):
            raise ValueError
        if int(length) > cap:
            raise HTTPException(413, "EPUB too large")
        cap = int(length)
    size = 0
    with dest.open("xb") as output:
        while (
            encoded := await page.evaluate("n => window.pull(n)", CHUNK)
        ) is not None:
            chunk = base64.b64decode(encoded, validate=True)
            if not 0 < len(chunk) <= CHUNK or size + len(chunk) > cap:
                raise ValueError
            size += output.write(chunk)
    if not edition and size != cap:
        raise ValueError
    return size


def _ordinary_extra(extra: bytes) -> None:
    pos = 0
    while pos < len(extra):
        tag, length = struct.unpack_from("<HH", extra, pos)
        pos += 4 + length
        if tag == 1 or pos > len(extra):
            raise ValueError


def _check_members(path: Path, offset: int, length: int, count: int) -> None:
    # ZipFile normalizes ZIP64 sentinels. Check the original metadata first,
    # including local-only ZIP64 extras written for seekable output streams.
    sentinel = 0xFFFFFFFF
    with path.open("rb") as stream:
        stream.seek(offset)
        directory = stream.read(length)
        pos = 0
        local_extras = 0
        for _ in range(count):
            if directory[pos : pos + 4] != b"PK\x01\x02":
                raise ValueError
            packed, plain, name, extra, comment, disk = struct.unpack_from(
                "<II4H", directory, pos + 20
            )
            (local,) = struct.unpack_from("<I", directory, pos + 42)
            if sentinel in (packed, plain, local) or disk or local >= offset:
                raise ValueError
            pos += 46 + name
            _ordinary_extra(directory[pos : pos + extra])
            pos += extra + comment
            stream.seek(local)
            header = stream.read(30)
            if not header.startswith(b"PK\x03\x04"):
                raise ValueError
            packed, plain, name, extra = struct.unpack_from("<IIHH", header, 18)
            local_extras += extra
            if (
                local_extras > offset
                or sentinel in (packed, plain)
                or local + 30 + name + extra + packed > offset
            ):
                raise ValueError
            stream.seek(name, 1)
            _ordinary_extra(stream.read(extra))
        if pos != length:
            raise ValueError


def _check_archive(path: Path, size: int) -> None:
    # Reject huge directories and ZIP64 before ZipFile builds its entry list.
    with path.open("rb") as stream:
        stream.seek(-22, 2)
        signature, disk, start, count, total, length, offset, comment = struct.unpack(
            "<4s4H2LH", stream.read(22)
        )
        if (
            signature != b"PK\x05\x06"
            or disk
            or start
            or comment
            or count != total
            or total > 8192  # noqa: PLR2004
            or length > 2 << 20
            or offset + length + 22 != size
        ):
            raise ValueError
        stream.seek(-42, 2)
        if stream.read(4) == b"PK\x06\x07":
            raise ValueError
    _check_members(path, offset, length, count)
    with ZipFile(path) as archive:
        info = archive.getinfo("mimetype")
        if (
            info.header_offset
            or info.compress_type != ZIP_STORED
            or info.file_size != len(MIME)
            or archive.read(info) != MIME.encode()
            or not archive.getinfo("META-INF/container.xml").file_size
        ):
            raise ValueError


async def _transfer(page: Page, edition: Edition, root: Path) -> int:
    origin = edition.origin()

    async def blank(route: Route) -> None:
        await route.fulfill(
            content_type="text/html",
            body="<title>Transfer</title>",
            headers={
                # Firefox implements evaluate via eval. Only our static shell
                # runs here; remote scripts and off-origin fetches stay blocked.
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-eval'; connect-src 'self'"
            },
        )

    await page.route(edition.url, blank, times=1)
    await page.goto(edition.url, wait_until="commit")
    await _pull(page, edition.url, root / "edition", edition=True)
    parser = Links()
    parser.feed((root / "edition").read_text("utf-8"))
    parser.close()
    (link,) = parser.links
    if not re.fullmatch(r"/dl/[A-Za-z0-9_-]{1,128}", link):
        raise ValueError
    path = root / "payload"
    size = await _pull(page, origin + link, path, edition=False)
    _check_archive(path, size)
    return size


# After browser release, slow readers may overlap the next transfer. Bound
# their combined scratch to three files plus one active edition page.
_STAGED: set[Path] = set()
_MAX_STAGED = 3


@contextmanager
def _scratch() -> Iterator[Path]:
    if browser_admission.closing:
        raise HTTPException(503, "Service is shutting down")
    if len(_STAGED) >= _MAX_STAGED:
        raise HTTPException(503, "EPUB staging busy")
    with TemporaryDirectory(prefix="epub-") as name:
        root = Path(name)
        _STAGED.add(root)
        try:
            yield root
        finally:
            _STAGED.remove(root)


async def _staging() -> AsyncIterator[ExitStack]:
    """Hold what the transfer staged until the response has ended."""
    with ExitStack() as files:
        yield files


async def _stage(
    browser: BrowserFactory, edition: Edition, files: ExitStack
) -> tuple[Path, int]:
    """Transfer the file in a browser of its own, closed again on return."""
    async with browser() as dep:
        # Only the browser's owner takes scratch, never a request in the queue.
        root = files.enter_context(_scratch())
        try:
            async with asyncio.timeout(edition.timeout / 1000):
                return root / "payload", await _transfer(dep.page, edition, root)
        except TimeoutError:
            raise HTTPException(408, "EPUB transfer timed out") from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "Invalid EPUB transfer") from None


async def deliver(
    edition: Edition,
    request: Request,
    browser: Annotated[BrowserFactory, Depends(get_browser_factory)],
    files: Annotated[ExitStack, Depends(_staging, scope="request")],
) -> StreamingResponse:
    """Release the browser before sending the verified staged file."""
    payload, size = await run_until_disconnect(_stage(browser, edition, files), request)

    # The generator may still be suspended at yield when the send is cancelled.
    # Close its handle before removing scratch, even on Windows.
    stream = files.enter_context(payload.open("rb"))

    async def chunks() -> AsyncIterator[bytes]:
        while chunk := stream.read(CHUNK):
            yield chunk

    return StreamingResponse(
        chunks(),
        media_type=MIME,
        headers={
            "Content-Encoding": "identity",
            "Content-Length": str(size),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
