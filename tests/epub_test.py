"""Exercise opt-in delivery without a live catalogue or browser."""

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from unittest.mock import AsyncMock
from uuid import uuid4
from zipfile import ZipFile

import pytest
from starlette.testclient import TestClient

from main import app
from src import epub as delivery
from src import middlewares
from src.utils import get_browser_factory
from tests.fixtures.responses.server import epub
from tests.main_test import fake_dep
from tests.post_test import lease_for

ORIGIN = "https://catalogue.invalid"
URL = ORIGIN + "/book/edition/title.html"


def test_zip64_member_without_archive_locator(tmp_path):
    """A tiny forced-ZIP64 member still requires ZIP64 support."""
    path = tmp_path / "sample.epub"
    for forced in (False, True):
        path.write_bytes(epub())
        with (
            ZipFile(path, "a") as archive,
            archive.open("extra", "w", force_zip64=forced) as entry,
        ):
            entry.write(b"small")
        if forced:
            with pytest.raises(ValueError, match=r"^$"):
                delivery._check_archive(path, path.stat().st_size)  # noqa: SLF001
        else:
            delivery._check_archive(path, path.stat().st_size)  # noqa: SLF001


@pytest.mark.asyncio
async def test_stalled_asgi_send_releases_browser_and_scratch(monkeypatch):
    """Block the actual server send, not the chunk producer inside middleware."""
    monkeypatch.setenv("BYPARR_EPUB_ORIGIN", ORIGIN)
    monkeypatch.setitem(middlewares.SEND_SECONDS, "/v1/epub", 0.1)
    released = asyncio.Event()
    stalled = asyncio.Event()
    roots = []
    starts = []

    @asynccontextmanager
    async def browser() -> AsyncIterator[object]:
        try:
            yield fake_dep()
        finally:
            released.set()

    async def stage(_page, _edition, root) -> int:
        roots.append(root)
        return (root / "payload").write_bytes(b"x" * (8 * delivery.CHUNK))

    used = False

    async def receive() -> dict:
        nonlocal used
        if not used:
            used = True
            return {"type": "http.request", "body": json.dumps({"url": URL}).encode()}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message) -> None:
        if message["type"] == "http.response.start":
            starts.append(message["status"])
        else:
            assert released.is_set()
            stalled.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(delivery, "_transfer", stage)
    app.dependency_overrides[get_browser_factory] = lambda: browser
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/epub",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    try:
        async with asyncio.timeout(2):
            await app(scope, receive, send)
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert stalled.is_set()
    assert starts == [HTTPStatus.OK]
    assert released.is_set()
    assert not roots[0].exists()


@pytest.mark.parametrize("partial", [True, False])
def test_only_complete_epub_leaves_staging(monkeypatch, partial):
    """Even a valid archive is not complete if the promised length differs."""
    monkeypatch.setenv("BYPARR_EPUB_ORIGIN", ORIGIN)
    dep = fake_dep()
    body = epub()
    dep.page.route = AsyncMock()
    dep.page.evaluate = AsyncMock(
        side_effect=[
            ["text/html", None],
            base64.b64encode(
                b'<a class="dlButton addDownloadedBook" href="/dl/temporary">Get</a>'
            ).decode(),
            None,
            ["application/octet-stream", str(len(body) + int(partial))],
            base64.b64encode(body).decode(),
            None,
        ]
    )
    uid = str(uuid4())
    app.dependency_overrides[get_browser_factory] = lambda: lease_for(dep)
    try:
        with TestClient(app) as client:
            reply = client.post("/v1/epub", json={"url": URL, "requestId": uid})
    finally:
        del app.dependency_overrides[get_browser_factory]
    if partial:
        assert reply.status_code == HTTPStatus.BAD_GATEWAY
        assert reply.json() == {"detail": "Invalid EPUB transfer"}
    else:
        assert reply.status_code == HTTPStatus.OK
        assert reply.content == body
        assert reply.headers["content-type"] == "application/epub+zip"
    assert reply.headers["x-request-id"] == uid
    assert "set-cookie" not in reply.headers
    assert dep.page.evaluate.await_count == 6  # noqa: PLR2004


def test_foreign_edition_never_enters_browser(monkeypatch):
    """The caller cannot supply a different origin or a transfer URL."""
    monkeypatch.setenv("BYPARR_EPUB_ORIGIN", ORIGIN)

    def unexpected() -> None:
        pytest.fail("unexpected browser admission")

    app.dependency_overrides[get_browser_factory] = lambda: unexpected
    try:
        with TestClient(app) as client:
            for url in (
                ORIGIN + "/dl/temporary",
                URL + "?x",
                URL.replace("catalogue", "other"),
            ):
                assert (
                    client.post("/v1/epub", json={"url": url}).status_code
                    == HTTPStatus.UNPROCESSABLE_ENTITY
                )
    finally:
        del app.dependency_overrides[get_browser_factory]
