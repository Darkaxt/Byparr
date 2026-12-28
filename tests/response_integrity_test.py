"""A document snapshot is not proof of a successful file transfer."""

import asyncio
from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from src.engine import Error as PlaywrightError
from starlette.testclient import TestClient

from main import app
from src import challenge, owui
from src.endpoints import read_item
from src.models import LinkRequest
from src.utils import get_browser_factory
from tests.main_test import fake_dep
from tests.owui_test import fake_dep as batch_dep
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
def test_browser_check_is_not_success_or_a_reason_to_replay(notice, monkeypatch):
    """An unresolved 200 notice must not trigger another submission."""
    monkeypatch.setattr(challenge, "NOTICE_SECONDS", 0.3)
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
            result = client.post(
                "/v1", json={"url": dep.page.url + "?grant=PRIVATE_MARKER"}
            )
    finally:
        del app.dependency_overrides[get_browser_factory]
    assert result.status_code == HTTPStatus.BAD_GATEWAY
    assert "PRIVATE_MARKER" not in result.text + caplog.text


NOTICE = "<body>Wait a moment, checking your browser ...</body>"
REAL = "<body><p>The real page</p></body>"


@pytest.mark.asyncio
async def test_page_that_passes_its_own_check_is_read_afterwards():
    """The notice goes away by itself; nothing is submitted again."""
    dep = fake_dep()
    # The reload can also break the page call in between.
    broken = PlaywrightError("context destroyed")
    answers = [NOTICE, NOTICE, broken, "", REAL, REAL, REAL]
    dep.page.content.side_effect = answers
    result = await read_item(LinkRequest(url=dep.page.url), dep)
    assert result.solution.response == REAL
    dep.page.goto.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("arrives", [True, False])
async def test_missing_document_during_a_reload_is_not_a_page(arrives, monkeypatch):
    """Firefox has no document for a moment, but still reports it as loaded."""
    monkeypatch.setattr(challenge, "NOTICE_SECONDS", 1)
    dep, reads = fake_dep(), []

    async def content():
        reads.append(1)
        return REAL if arrives and len(reads) > 1 else ""

    dep.page.content.side_effect = content
    job = read_item(LinkRequest(url=dep.page.url), dep)
    if arrives:
        assert (await job).solution.response == REAL
    else:
        with pytest.raises(HTTPException) as error:
            await job
        assert error.value.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [NOTICE, "", PlaywrightError("context destroyed")])
async def test_batch_reads_the_page_after_its_own_check(first):
    """/load must not return the notice as the text of the page."""
    dep = batch_dep()
    article = dep.page.content.return_value
    dep.page.content.side_effect = [first, NOTICE, "", article, article]
    (result,) = await owui.load_urls(["https://example.test"], dep.page)
    assert "main article body" in result.page_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moves", "document", "expected"),
    [(1, True, "main article body"), (99, True, ""), (99, False, "first part")],
)
async def test_batch_returns_no_part_of_a_changing_page(
    moves, document, expected, monkeypatch
):
    """A reload before the read shows a part; a mere address change does not."""
    monkeypatch.setattr(challenge, "NOTICE_SECONDS", 0.3)
    dep = batch_dep()
    page, article = dep.page, dep.page.content.return_value
    listeners = {}
    page.on = listeners.__setitem__
    page.remove_listener = lambda event, _listener: listeners.pop(event)
    request = MagicMock(frame=page.main_frame)
    request.is_navigation_request.return_value = document
    reads = 0

    async def content():
        nonlocal reads
        reads += 1
        if reads > moves:
            return article
        if listeners:
            listeners["request"](request)
            listeners["framenavigated"](page.main_frame)
        return "<p>first part</p>"

    page.content = content
    page.locator.return_value.inner_text = AsyncMock(return_value="first part")
    (result,) = await owui.load_urls(["https://example.test"], page)
    assert expected in result.page_content
    assert bool(result.page_content) is bool(expected)
    assert not listeners


@pytest.mark.asyncio
async def test_batch_reads_an_ordinary_page_once():
    """A page that breaks after it was read still counts."""
    dep = batch_dep()
    article = dep.page.content.return_value
    dep.page.content.side_effect = [article, PlaywrightError("closed")]
    (result,) = await owui.load_urls(["https://example.test"], dep.page)
    assert "main article body" in result.page_content


@pytest.mark.asyncio
@pytest.mark.parametrize("html", [NOTICE, ""])
async def test_unresolved_page_is_no_result_anywhere(html, monkeypatch):
    """Neither the text of a batch nor cookies alone make it a success."""
    monkeypatch.setattr(challenge, "NOTICE_SECONDS", 0.3)
    dep, batch = fake_dep(), batch_dep()
    dep.page.content.return_value = batch.page.content.return_value = html
    (result,) = await owui.load_urls(["https://example.test"], batch.page)
    assert result.page_content == ""
    with pytest.raises(HTTPException) as error:
        await read_item(LinkRequest(url=dep.page.url, returnOnlyCookies=True), dep)
    assert error.value.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.asyncio
@pytest.mark.parametrize("scripted", [True, False])
async def test_known_page_error_beats_a_short_deadline(scripted):
    """Waiting for a reload must not turn a 502 into a 408."""
    dep = fake_dep()
    dep.page.title.side_effect = PlaywrightError("broken page")
    dep.context.on = dep.context.remove_listener = MagicMock()
    script = {"script": "() => 1"} if scripted else {}
    request = LinkRequest(url=dep.page.url, maxTimeout=1000, **script)
    with pytest.raises(HTTPException) as error:
        await read_item(request, dep)
    assert error.value.status_code == HTTPStatus.BAD_GATEWAY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reloads", "after", "budget"), [(True, 0.1, 60), (True, 1.3, 2), (False, 0, 60)]
)
async def test_page_call_broken_by_a_reload_is_followed(reloads, after, budget):
    """The browser reports the navigation only after the failed call."""
    dep, handlers, broken = fake_dep(), {}, []
    dep.page.on.side_effect = handlers.__setitem__

    async def content():
        if broken:
            return REAL
        broken.append(1)
        if reloads:
            report = handlers["framenavigated"]
            asyncio.get_running_loop().call_later(after, report, dep.page.main_frame)
        message = "Execution context was destroyed"
        raise PlaywrightError(message)

    dep.page.content.side_effect = content
    job = read_item(LinkRequest(url=dep.page.url, maxTimeout=budget), dep)
    if reloads:
        assert (await job).solution.response == REAL
    else:
        with pytest.raises(HTTPException) as error:
            await job
        assert error.value.status_code == HTTPStatus.BAD_GATEWAY
