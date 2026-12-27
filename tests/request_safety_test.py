"""Oversized, invalid and stuck requests must not harm the service or leak."""

import asyncio
import io
import logging
from http import HTTPStatus

import pytest
import uvicorn
from fastapi import HTTPException
from starlette.testclient import TestClient

from main import app
from src import endpoints, utils
from src.admission import uninterrupted_exit
from src.content import MAX_PDF_BYTES, build_response_content
from src.engine import Error as PlaywrightError
from src.middlewares import MAX_REQUEST_BYTES
from src.models import LinkRequest
from src.utils import get_browser_factory
from tests.post_test import dependency, lease_for

client = TestClient(app)
PATHS = ["/v1", "/v1/epub", "/v1/relay", "/load"]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_body_is_refused(path, chunked):
    """Count what arrives: chunked requests declare no size."""
    piece, sent = b" " * 65536, []

    def pieces():
        for _ in range(MAX_REQUEST_BYTES // len(piece) + 1):
            sent.append(1)
            yield piece

    body = pieces() if chunked else b" " * (MAX_REQUEST_BYTES + 1)
    response = client.post(
        path, content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.json() == {"detail": "Request body is too large"}


def test_largest_valid_post_still_passes():
    """Escaped characters take six bytes each on the wire."""
    dep = dependency()
    app.dependency_overrides[get_browser_factory] = lambda: lease_for(dep)
    data = "\x01" * (1024 * 1024)
    job = {"cmd": "request.post", "url": "https://example.test", "postData": data}
    try:
        response = client.post("/v1", json=job)
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert response.status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    ("path", "job"),
    [
        ("/v1/relay", {"body": "x", "method": "POST"}),
        ("/v1/relay", {"timeout": "PRIVATE_MARKER"}),
        ("/load", {"urls": {"token": "PRIVATE_MARKER"}}),
        ("/v1", {"cmd": "PRIVATE_MARKER"}),
    ],
)
def test_validation_never_repeats_the_input(path, job):
    """Name the field and the problem, not the value."""
    secret = {
        "url": "https://example.test/?grant=PRIVATE_MARKER",
        "headers": {"Authorization": "PRIVATE_MARKER"},
    }
    response = client.post(path, json=secret | job)
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["detail"]
    assert "PRIVATE_MARKER" not in response.text


def test_late_browser_error_is_reported_without_its_message(caplog):
    """An error after navigation is a 502, not a logged address."""
    dep = dependency()
    dep.context.cookies.side_effect = PlaywrightError("PRIVATE_MARKER")
    app.dependency_overrides[get_browser_factory] = lambda: lease_for(dep)
    try:
        response = client.post("/v1", json={"url": "https://example.test"})
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert response.status_code == HTTPStatus.BAD_GATEWAY
    assert "Browser operation failed: Error at" in caplog.text
    assert "PRIVATE_MARKER" not in response.text + caplog.text


def test_access_log_has_no_query():
    """A caller's mistake must not put an address in the log."""
    output = io.StringIO()
    uvicorn.Config(app)  # sets up logging as at the real start
    access = logging.getLogger("uvicorn.access")
    handler = access.handlers[0]
    original = handler.setStream(output)
    try:
        path = "/v1?url=PRIVATE_MARKER"
        access.info('%s - "%s %s HTTP/%s" %d', "client:1", "GET", path, "1.1", 405)
    finally:
        handler.setStream(original)
    assert "GET /v1 HTTP/1.1" in output.getvalue()
    assert "PRIVATE_MARKER" not in output.getvalue()


async def pdf(
    first=200,
    second=200,
    body=b"%PDF-1.7 x",
    length="10",
    mime="application/pdf",
    cmd="request.get",
):
    """Read a page the browser shows as PDF; the file itself is fetched again."""
    dep = dependency(first, mime, body)
    shown = dep.page.goto.return_value
    shown.headers["content-length"] = length
    fetched = dep.page.request.fetch.return_value
    fetched.status, fetched.body.return_value = second, body
    return await build_response_content(
        dep.page,
        LinkRequest(url="https://example.test/file.pdf", cmd=cmd),
        shown,
        challenge_detected=False,
        page_html=None,
    )


@pytest.mark.asyncio
async def test_pdf_is_returned_with_its_own_status():
    """A real PDF passes, also one behind an error status or a short preamble."""
    assert await pdf() == ("application/pdf", "JVBERi0xLjcgeA==")
    assert (await pdf(mime="Application/PDF"))[1] == "JVBERi0xLjcgeA=="
    assert (await pdf(first=404, second=404))[0] == "application/pdf"
    assert (await pdf(body=b"\r\n%PDF-1.4"))[0] == "application/pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"second": 403, "body": b"<html>Access denied</html>"},
        {"second": 403},
        {"body": b"<html>Sign in</html>"},
        {"body": b""},
        {"body": b"<html>Sign in</html>", "cmd": "request.post"},
        {"body": b"<html>Sign in</html>", "mime": "Application/PDF"},
        {"length": str(MAX_PDF_BYTES + 1)},
    ],
)
async def test_anything_else_is_not_a_pdf(answer):
    """Never deliver an error page as a successful document."""
    with pytest.raises(HTTPException) as failure:
        await pdf(**answer)
    assert failure.value.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.asyncio
async def test_unresponsive_page_gives_the_browser_back(monkeypatch):
    """A page script that never yields blocks every later page call."""
    dep = dependency()
    dep.page.content.side_effect = asyncio.Event().wait
    monkeypatch.setattr(endpoints, "FINISH_SECONDS", -0.5)
    with pytest.raises(HTTPException) as failure:
        await asyncio.wait_for(
            endpoints.read_item(
                LinkRequest(url="https://example.test", maxTimeout=1), dep
            ),
            5,
        )
    assert failure.value.status_code == HTTPStatus.REQUEST_TIMEOUT


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck", [False, True])
async def test_only_a_stuck_close_restarts_the_service(monkeypatch, stuck):
    """Closing in time changes nothing; otherwise the process has to end."""
    ended, closing = [], asyncio.Event()

    class Browser:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            if stuck:
                await closing.wait()

    def end(code):
        ended.append(code)
        closing.set()

    monkeypatch.setattr(utils, "CLOSE_SECONDS", 0.05)
    monkeypatch.setattr(utils.os, "_exit", end)
    async with uninterrupted_exit(Browser(), utils.limited_close):
        await asyncio.sleep(0.1)  # time in use does not count
    await asyncio.sleep(0.1)
    assert ended == ([1] if stuck else [])
