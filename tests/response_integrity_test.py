"""A document snapshot is not proof of a successful file transfer."""

from http import HTTPStatus

import pytest
from fastapi import HTTPException
from playwright.async_api import Error as PlaywrightError
from starlette.testclient import TestClient

from main import app
from src.endpoints import read_item
from src.models import LinkRequest
from src.utils import get_browser_factory
from tests.main_test import fake_dep
from tests.post_test import lease_for


@pytest.mark.parametrize(
    "notice",
    [
        "Wait a moment,\n checking your browser ...",
        "Wait a <strong>moment</strong>, checking your browser ...",
        "Wait a moment, <em>check</em>ing your browser ...",
        "Wait a moment,<br>checking your browser ...",
        "<p>Wait a moment,</p><p>checking your browser ...</p>",
    ],
)
def test_browser_check_is_not_success_or_a_reason_to_replay(notice):
    """An unresolved 200 notice must not trigger another submission."""
    dep = fake_dep()
    dep.page.content.return_value = (
        "<html><head><title>Please wait</title></head><body><script>noise()</script>"
        f"{notice}</body></html>"
    )
    app.dependency_overrides[get_browser_factory] = lambda: lease_for(dep)
    try:
        with TestClient(app) as client:
            result = client.post("/v1", json={"url": dep.page.url})
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert result.status_code == HTTPStatus.BAD_GATEWAY
    assert result.json() == {"detail": "Unresolved browser check"}
    dep.page.goto.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "html",
    [
        "<body><h1>Help</h1><p>Wait a moment, checking your browser ...</p></body>",
        "<article><q>Wait a moment, checking your browser ...</q></article>",
        "<blockquote>Wait a moment, checking your browser ...</blockquote>",
        "<body>Wait a moment, checking your<span>browser</span> ...</body>",
    ],
)
async def test_article_quoting_browser_notice_is_preserved(html):
    """A quotation or a near match is not itself a browser check."""
    dep = fake_dep()
    dep.page.content.return_value = html
    result = await read_item(LinkRequest(url=dep.page.url), dep)
    assert result.solution.response == html


@pytest.mark.asyncio
@pytest.mark.parametrize("mime", ["application/epub+zip", "application/octet-stream"])
async def test_binary_response_does_not_inherit_the_previous_dom(mime):
    """The browser can leave its previous document visible on a download."""
    dep = fake_dep()
    dep.page.goto.return_value.headers = {"content-type": mime}
    with pytest.raises(HTTPException) as error:
        await read_item(LinkRequest(url=dep.page.url), dep)
    assert error.value.status_code == HTTPStatus.BAD_GATEWAY
    assert "binary" in error.value.detail
    dep.page.goto.assert_awaited_once()
    dep.page.request.fetch.assert_not_awaited()


def test_navigation_error_does_not_disclose_a_temporary_link(caplog):
    """Neither middleware nor browser diagnostics should echo a delivery URL."""
    dep = fake_dep()
    dep.page.goto.side_effect = PlaywrightError("download failed: PRIVATE_MARKER")
    app.dependency_overrides[get_browser_factory] = lambda: lease_for(dep)
    try:
        with TestClient(app) as client:
            result = client.post("/v1", json={"url": dep.page.url + "?grant=PRIVATE_MARKER"})
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert result.status_code == HTTPStatus.BAD_GATEWAY
    assert "PRIVATE_MARKER" not in result.text + caplog.text
