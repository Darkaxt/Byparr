"""Exercise opt-in delivery without a live catalogue or browser."""

import base64
from http import HTTPStatus
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from main import app
from src.utils import get_browser
from tests.fixtures.responses.server import epub
from tests.main_test import fake_dep

ORIGIN = "https://catalogue.invalid"
URL = ORIGIN + "/book/edition/title.html"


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
    app.dependency_overrides[get_browser] = lambda: dep
    try:
        with TestClient(app) as client:
            reply = client.post("/v1/epub", json={"url": URL, "requestId": uid})
    finally:
        del app.dependency_overrides[get_browser]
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

    app.dependency_overrides[get_browser] = unexpected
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
        del app.dependency_overrides[get_browser]
