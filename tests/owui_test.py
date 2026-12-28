import asyncio
from contextlib import asynccontextmanager
from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Request
from starlette.testclient import TestClient

from main import app
from src import owui
from src.engine import TimeoutError as PlaywrightTimeoutError
from src.owui import load_urls
from src.utils import BrowserDepClass, get_browser_factory
from tests.post_test import lease_for

client = TestClient(app)


def test_owui_load_basic():
    """/load returns one result per URL with the expected shape."""
    response = client.post("/load", json={"urls": ["https://example.com"]})
    assert response.status_code == HTTPStatus.OK
    results = response.json()
    assert len(results) == 1
    assert results[0]["page_content"]
    assert results[0]["metadata"] == {"source": "https://example.com"}


def test_owui_load_multiple_urls():
    """/load returns one result per URL, in order."""
    urls = ["https://example.com", "https://example.org"]
    response = client.post("/load", json={"urls": urls})
    assert response.status_code == HTTPStatus.OK
    results = response.json()
    assert [r["metadata"]["source"] for r in results] == urls


def test_owui_load_invalid_url_graceful():
    """Unreachable URLs yield empty page_content instead of an error."""
    response = client.post(
        "/load", json={"urls": ["https://this-domain-does-not-exist-12345.invalid"]}
    )
    assert response.status_code == HTTPStatus.OK
    results = response.json()
    assert len(results) == 1
    assert results[0]["page_content"] == ""


@pytest.mark.parametrize(
    "headers",
    [None, {"Authorization": "Bearer wrong-key"}],
)
def test_owui_load_rejects_missing_or_wrong_key(headers):
    """/load returns 401 without a valid bearer token when a key is set."""
    with patch("src.owui.OWUI_API_KEY", "test-secret-key"):
        response = client.post(
            "/load", json={"urls": ["https://example.com"]}, headers=headers
        )
        assert response.status_code == HTTPStatus.UNAUTHORIZED


def test_owui_load_accepts_valid_key():
    """/load succeeds with the configured bearer token."""
    with patch("src.owui.OWUI_API_KEY", "test-secret-key"):
        response = client.post(
            "/load",
            json={"urls": ["https://example.com"]},
            headers={"Authorization": "Bearer test-secret-key"},
        )
        assert response.status_code == HTTPStatus.OK


ARTICLE_HTML = """<html><head><title>Test</title></head><body>
<article><h1>Example Title</h1><p>This is the main article body with enough words for
trafilatura to consider it real content rather than boilerplate.</p></article>
<nav><a href="/x">nav link</a></nav>
</body></html>"""


def fake_dep(*, html: str = ARTICLE_HTML) -> BrowserDepClass:
    """Browser dependency whose page loads HTML but never reaches networkidle."""
    page = AsyncMock()
    page.goto.return_value = MagicMock()
    page.content.return_value = html
    page.on = MagicMock()
    page.remove_listener = MagicMock()
    page.locator = MagicMock()
    page.locator.return_value.inner_text = AsyncMock(
        return_value="line one\n\nline two"
    )

    def wait_for_load_state(state: str, **_kwargs: object) -> None:
        if state == "networkidle":
            message = "load state wait timed out"
            raise PlaywrightTimeoutError(message)

    page.wait_for_load_state.side_effect = wait_for_load_state
    return BrowserDepClass(page=page, context=AsyncMock())


@pytest.mark.asyncio
async def test_networkidle_timeout_still_extracts_content():
    """A page that never reaches networkidle still yields its article text."""
    results = await load_urls(["https://example.test"], fake_dep().page)
    assert results[0].page_content == (
        "Example TitleThis is the main article body with enough words for "
        "trafilatura to consider it real content rather than boilerplate."
    )


@pytest.mark.asyncio
async def test_extraction_falls_back_to_innertext():
    """Pages trafilatura cannot score fall back to the rendered innerText."""
    results = await load_urls(
        ["https://example.test"],
        fake_dep(html="<html><body></body></html>").page,
    )
    assert results[0].page_content == "line one\nline two"


def test_oversized_batch_never_reaches_the_browser():
    """Refuse the whole batch before a browser is taken."""
    lease = MagicMock()
    app.dependency_overrides[get_browser_factory] = lambda: lease
    try:
        urls = ["https://example.test"] * (owui.MAX_URLS + 1)
        response = client.post("/load", json={"urls": urls})
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    lease.assert_not_called()


def test_only_web_addresses_are_opened(caplog):
    """The browser could read the server's own files; failures log no address."""
    dep = fake_dep()
    dep.page.goto.side_effect = [RuntimeError("PRIVATE_MARKER"), MagicMock()]
    app.dependency_overrides[get_browser_factory] = lambda: lease_for(dep)
    urls = [
        "file:///etc/passwd",
        "about:config",
        "https://example.test/?grant=PRIVATE_MARKER",
        "HTTPS://example.test/second",
    ]
    try:
        response = client.post("/load", json={"urls": urls})
    finally:
        del app.dependency_overrides[get_browser_factory]
    texts = [result["page_content"] for result in response.json()]
    assert [bool(text) for text in texts] == [False, False, False, True]
    assert [call.args[0] for call in dep.page.goto.await_args_list] == urls[2:]
    assert "Failed to load a page: RuntimeError" in caplog.text
    assert "PRIVATE_MARKER" not in caplog.text


@pytest.mark.asyncio
async def test_batch_deadline_keeps_finished_pages(monkeypatch):
    """A stuck page ends the batch, not the pages before it."""
    dep = fake_dep()

    async def goto(url, **_kwargs):
        if url.endswith("stuck"):
            await asyncio.Event().wait()

    dep.page.goto.side_effect = goto
    monkeypatch.setattr(owui, "BATCH_SECONDS", 0.5)
    urls = [f"https://example.test/{name}" for name in ("first", "stuck", "last")]
    results = await load_urls(urls, dep.page)
    assert [bool(result.page_content) for result in results] == [True, False, False]
    assert [result.metadata["source"] for result in results] == urls


@pytest.mark.asyncio
async def test_batch_ends_with_its_client():
    """Free the browser as soon as nobody waits for the answer."""
    dep, gone, released = fake_dep(), asyncio.Event(), asyncio.Event()

    async def goto(_url, **_kwargs):
        gone.set()
        await asyncio.Event().wait()

    async def receive():
        await gone.wait()
        return {"type": "http.disconnect"}

    @asynccontextmanager
    async def lease():
        try:
            yield dep
        finally:
            released.set()

    dep.page.goto.side_effect = goto
    request = Request({"type": "http", "state": {}}, receive)
    with pytest.raises(HTTPException) as stopped:
        await asyncio.wait_for(
            owui.load(
                owui.LoadRequest(urls=["https://example.test"]), None, lease, request
            ),
            5,
        )
    assert stopped.value.status_code == 499  # noqa: PLR2004 - client closed request
    assert released.is_set()
