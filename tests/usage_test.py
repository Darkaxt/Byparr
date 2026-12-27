"""Only repeats that a reused clearance could have served are counted as savings."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import endpoints, utils
from src import usage as module
from src.models import LinkRequest, LinkResponse, Solution
from src.utils import BrowserDepClass, BrowserWork


def answer(*cookies: str) -> LinkResponse:
    """Build a finished response holding these cookies."""
    return LinkResponse(
        message="Success",
        start_timestamp=0,
        solution=Solution(
            url="https://a.test/",
            status=200,
            cookies=[{"name": name, "value": "secret"} for name in cookies],
            headers={},
            response="",
            content_type="text/html",
            user_agent="x",
        ),
    )


def test_counts_only_what_reuse_could_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """Follow one site through a solve, repeats, expiry and other requests."""
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    usage = module.Usage()

    def visit(at: float, response: LinkResponse | None, **fields: object) -> None:
        clock[0] = 1000.0 + at + 10
        request = LinkRequest(url="https://a.test/private?q=secret", **fields)
        usage.record(request, response, BrowserWork(1000.0 + at, at == 0))

    cleared = answer("cf_clearance", "other")
    visit(0, cleared)
    visit(60, cleared)
    visit(1700, cleared)
    visit(1900, cleared)  # the first clearance has expired: a new solve
    visit(2000, None)
    visit(2100, answer("other"))
    visit(2200, cleared, cmd="request.post", post_data="a=1")
    report = usage.report()
    assert report["sites"] == {
        "a.test": {
            "requests": 7,
            "failed": 1,
            "seconds": 70,
            "challenged": 1,
            "cleared": 4,
            "repeats": 2,
            "repeat_seconds": 20,
        }
    }
    assert "secret" not in str(report)


def test_number_of_sites_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unlist the site seen longest ago, but keep its totals."""
    monkeypatch.setattr(module, "MAX_HOSTS", 2)
    usage = module.Usage()
    for host in ("a", "b", "a", "c"):
        usage.record(LinkRequest(url=f"https://{host}.test/"), None, BrowserWork())
    assert set(usage.report()["sites"]) == {"a.test", "c.test"}
    unlisted = usage.report()["unlisted"]
    assert (unlisted["sites"], unlisted["requests"], unlisted["failed"]) == (1, 1, 1)


@pytest.mark.asyncio
async def test_only_a_completed_lease_counts_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadline while the browser closes fails the request, and the count."""
    counted = module.Usage()
    monkeypatch.setattr(endpoints, "usage", counted)
    monkeypatch.setattr(endpoints, "read_item", AsyncMock(return_value=answer()))
    closing: list[Exception] = [TimeoutError()]

    @asynccontextmanager
    async def browser() -> AsyncIterator[BrowserDepClass]:
        yield BrowserDepClass(MagicMock(), MagicMock())
        if closing:
            raise closing.pop()

    request = LinkRequest(url="https://a.test/")
    with pytest.raises(TimeoutError):
        await endpoints.dispatch_item(request, browser)
    await endpoints.dispatch_item(request, browser)
    site = counted.report()["sites"]["a.test"]
    assert (site["requests"], site["failed"]) == (2, 1)


@pytest.mark.asyncio
async def test_a_browser_that_never_opens_is_timed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Count the time from admission, not from the first page."""
    counted, clock = module.Usage(), [100.0]
    monkeypatch.setattr(endpoints, "usage", counted)
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    class Broken:
        def __init__(self, **_options: object) -> None:
            """Accept the launch options."""

        async def __aenter__(self) -> None:
            clock[0] += 7
            raise OSError

        async def __aexit__(self, *_error: object) -> None:
            """Never reached."""

    monkeypatch.setattr(utils, "InvisiblePlaywright", Broken)
    with pytest.raises(OSError):  # noqa: PT011 - raised without a message
        await endpoints.dispatch_item(
            LinkRequest(url="https://a.test/"), asynccontextmanager(utils.get_browser)
        )
    site = counted.report()["sites"]["a.test"]
    assert (site["requests"], site["failed"], site["seconds"]) == (1, 1, 7)
    assert utils.browser_work.get() is None
