"""Offline regression tests for R1.3: cancelling unscripted browser work on disconnect."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.admission import BrowserAdmission, uninterrupted_exit
from src.endpoints import dispatch_item
from src.models import LinkRequest
from src.utils import BrowserDepClass, get_browser_factory


def _ok_response() -> SimpleNamespace:
    return SimpleNamespace(solution=SimpleNamespace(cookies=[]))


def _fake_request(disconnect_event: asyncio.Event) -> SimpleNamespace:
    async def receive() -> dict[str, str]:
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    return SimpleNamespace(
        receive=receive,
        state=SimpleNamespace(),
        headers={},
    )


@pytest.mark.asyncio
async def test_disconnect_during_page_work_cancels_and_waits_for_teardown() -> None:
    """Leaving during unscripted page work cancels it and finishes teardown before next."""
    admission = BrowserAdmission(limit=4)
    events: list[str] = []
    page_started = asyncio.Event()
    teardown_finished = asyncio.Event()
    disconnect_first = asyncio.Event()

    class FakeBrowser:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> MagicMock:
            events.append("enter")
            browser = MagicMock()
            context = MagicMock()
            page = MagicMock()
            context.new_page = AsyncMock(return_value=page)
            context.close = AsyncMock()
            browser.new_context = AsyncMock(return_value=context)
            return browser

        async def __aexit__(self, *_exc: object) -> None:
            events.append("teardown_start")
            await asyncio.sleep(0.05)
            events.append("teardown_end")
            teardown_finished.set()

    async def slow_read_item(
        request: LinkRequest,
        dep: BrowserDepClass,
        http_request=None,
        *,
        timer=None,
    ) -> SimpleNamespace:
        del dep, http_request, timer
        if request.url == "https://example.com/first":
            page_started.set()
            await asyncio.sleep(60)
        events.append("second_page_work")
        return _ok_response()

    req1 = _fake_request(disconnect_first)
    req2 = _fake_request(asyncio.Event())

    with (
        patch("src.utils.browser_admission", admission),
        patch("src.utils.InvisiblePlaywright", FakeBrowser),
        patch("src.endpoints.read_item", side_effect=slow_read_item),
    ):
        factory1 = await get_browser_factory(http_request=req1)  # type: ignore[arg-type]
        factory2 = await get_browser_factory(http_request=req2)  # type: ignore[arg-type]

        t1 = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/first", transport="browser"),
                factory1,
                req1,  # type: ignore[arg-type]
            )
        )
        await asyncio.wait_for(page_started.wait(), timeout=2.0)

        t2 = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/second", transport="browser"),
                factory2,
                req2,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.02)

        # First caller disconnects during page work.
        disconnect_first.set()

        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(t1, timeout=2.0)
        assert exc.value.status_code == 499  # noqa: PLR2004

        result2 = await asyncio.wait_for(t2, timeout=2.0)
        assert result2.solution.cookies == []
        assert teardown_finished.is_set()
        # Second browser must enter only AFTER first teardown finished.
        first_teardown_end = events.index("teardown_end")
        second_enter = events.index("enter", 1)
        assert first_teardown_end < second_enter


@pytest.mark.asyncio
async def test_disconnect_during_browser_start_cancels_before_successor() -> None:
    """Leaving during real get_browser launch cancels it and finishes teardown before next."""
    admission = BrowserAdmission(limit=4)
    events: list[str] = []
    launch_started = asyncio.Event()
    disconnect_first = asyncio.Event()
    call_count = 0

    class FakeBrowser:
        def __init__(self, **_kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            self.index = call_count

        async def __aenter__(self) -> MagicMock:
            events.append(f"start_{self.index}")
            if self.index == 1:
                launch_started.set()
                await asyncio.sleep(0.08)
            events.append(f"entered_{self.index}")
            browser = MagicMock()
            context = MagicMock()
            context.new_page = AsyncMock(return_value=MagicMock())
            context.close = AsyncMock()
            browser.new_context = AsyncMock(return_value=context)
            return browser

        async def __aexit__(self, *_exc: object) -> None:
            events.append(f"teardown_start_{self.index}")
            await asyncio.sleep(0.05)
            events.append(f"teardown_end_{self.index}")

    req1 = _fake_request(disconnect_first)
    req2 = _fake_request(asyncio.Event())

    async def ok_read(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return _ok_response()

    with (
        patch("src.utils.browser_admission", admission),
        patch("src.utils.InvisiblePlaywright", FakeBrowser),
        patch("src.endpoints.read_item", side_effect=ok_read),
    ):
        f1 = await get_browser_factory(http_request=req1)  # type: ignore[arg-type]
        f2 = await get_browser_factory(http_request=req2)  # type: ignore[arg-type]
        t1 = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/first", transport="browser"),
                f1,
                req1,  # type: ignore[arg-type]
            )
        )
        await asyncio.wait_for(launch_started.wait(), timeout=2.0)

        t2 = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/second", transport="browser"),
                f2,
                req2,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.02)

        disconnect_first.set()

        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(t1, timeout=2.0)
        assert exc.value.status_code == 499  # noqa: PLR2004

        assert (await asyncio.wait_for(t2, timeout=2.0)).solution.cookies == []
        assert events.index("teardown_end_1") < events.index("start_2")


@pytest.mark.asyncio
async def test_uninterrupted_exit_shields_cancelled_and_double_cancelled_start() -> None:
    """Cancelling __aenter__ once or twice still finishes start and runs __aexit__."""
    events: list[str] = []
    entered = asyncio.Event()

    class SlowStart:
        async def __aenter__(self) -> str:
            events.append("enter_start")
            entered.set()
            await asyncio.sleep(0.06)
            events.append("enter_done")
            return "res"

        async def __aexit__(self, *_exc: object) -> None:
            events.append("exit_start")
            await asyncio.sleep(0.04)
            events.append("exit_done")

    async def run() -> None:
        async with uninterrupted_exit(SlowStart()):
            events.append("body")

    task = asyncio.create_task(run())
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0.02)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    assert events == ["enter_start", "enter_done", "exit_start", "exit_done"]


@pytest.mark.asyncio
async def test_uninterrupted_exit_start_failure_after_cancel() -> None:
    """A start that fails after being cancelled does not call __aexit__."""
    events: list[str] = []
    entered = asyncio.Event()

    class FailingStart:
        async def __aenter__(self) -> str:
            events.append("enter_start")
            entered.set()
            await asyncio.sleep(0.05)
            events.append("enter_fail")
            raise RuntimeError("boom")

        async def __aexit__(self, *_exc: object) -> None:
            events.append("exit")

    async def run() -> None:
        async with uninterrupted_exit(FailingStart()):
            events.append("body")

    task = asyncio.create_task(run())
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    assert events == ["enter_start", "enter_fail"]


@pytest.mark.asyncio
async def test_disconnect_while_queued_does_not_block_successor() -> None:
    """Leaving while queued cancels only the waiter; successor runs after active."""
    admission = BrowserAdmission(limit=4)
    active_started = asyncio.Event()
    release_active = asyncio.Event()
    disconnect_queued = asyncio.Event()
    ran: list[str] = []

    async def fake_read(
        request: LinkRequest, *_args: object, **_kwargs: object
    ) -> SimpleNamespace:
        ran.append(request.url)
        if request.url.endswith("/active"):
            active_started.set()
            await release_active.wait()
        return _ok_response()

    @asynccontextmanager
    async def dummy_lease(req: SimpleNamespace) -> AsyncIterator[BrowserDepClass]:
        async with admission.transaction(req):  # type: ignore[arg-type]
            yield BrowserDepClass(MagicMock(), MagicMock())

    req_active = _fake_request(asyncio.Event())
    req_queued = _fake_request(disconnect_queued)
    req_next = _fake_request(asyncio.Event())

    with patch("src.endpoints.read_item", side_effect=fake_read):
        t_active = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/active", transport="browser"),
                lambda: dummy_lease(req_active),
                req_active,  # type: ignore[arg-type]
            )
        )
        await asyncio.wait_for(active_started.wait(), timeout=2.0)

        t_queued = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/queued", transport="browser"),
                lambda: dummy_lease(req_queued),
                req_queued,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.02)

        t_next = asyncio.create_task(
            dispatch_item(
                LinkRequest(url="https://example.com/next", transport="browser"),
                lambda: dummy_lease(req_next),
                req_next,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.02)

        disconnect_queued.set()
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(t_queued, timeout=2.0)
        assert exc.value.status_code == 499  # noqa: PLR2004

        release_active.set()
        assert (await asyncio.wait_for(t_active, timeout=2.0)).solution.cookies == []
        assert (await asyncio.wait_for(t_next, timeout=2.0)).solution.cookies == []
        assert ran == ["https://example.com/active", "https://example.com/next"]
