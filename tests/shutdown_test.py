"""Offline unit tests for clean shutdown on SIGTERM."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient

from main import (
    GracefulServer,
    _hard_exit_timer,
    app,
    begin_shutdown,
    lifespan,
    reset_shutdown,
    wait_for_cleanup,
)
from src.admission import BrowserAdmission, uninterrupted_exit
from src.consts import (
    SHUTDOWN_CLEANUP_SECONDS,
    SHUTDOWN_GRACE_SECONDS,
    SHUTDOWN_HARD_SECONDS,
)
from src.http_policy import Deadline, ErrorKind, HTTPPolicyError
from src.http_transport import HTTPAdmission, http_admission
from src.utils import CLOSE_SECONDS, SHUTDOWN_CLOSE_SECONDS, browser_admission

MAX_SHUTDOWN_GRACE = 120
EXPECTED_GRACE = 90
EXPECTED_CLEANUP = 45
EXPECTED_HARD = 150


@pytest.mark.asyncio
async def test_browser_admission_drops_waiters_and_waits_for_active() -> None:
    """Shutdown rejects queued browser waiters and waits for the active owner."""
    admission = BrowserAdmission(limit=4)
    started = asyncio.Event()
    release = asyncio.Event()
    waiter_started = False

    async def active_request() -> None:
        async with admission.transaction():
            started.set()
            await release.wait()

    async def queued_request() -> None:
        nonlocal waiter_started
        async with admission.transaction():
            waiter_started = True

    active_task = asyncio.create_task(active_request())
    await started.wait()
    queued_task = asyncio.create_task(queued_request())
    await asyncio.sleep(0)
    assert admission.status()["queued"] == 1

    admission.begin_shutdown()

    with pytest.raises(HTTPException) as exc:
        await queued_task
    assert exc.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert waiter_started is False

    # New requests are also refused immediately.
    with pytest.raises(HTTPException) as new_exc:
        admission.enter()
    assert new_exc.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE

    # wait_idle blocks until the active request finishes its cleanup.
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await admission.wait_idle()
    release.set()
    await active_task
    async with asyncio.timeout(1.0):
        await admission.wait_idle()
    assert admission.status()["active"] is False


@pytest.mark.asyncio
async def test_http_admission_drops_waiters_and_waits_for_active() -> None:
    """Shutdown rejects queued HTTP waiters and waits for active sessions."""
    admission = HTTPAdmission(limit=1, queue_limit=4)
    started = asyncio.Event()
    release = asyncio.Event()
    waiter_started = False

    async def active_request() -> None:
        async with admission.transaction(Deadline(5.0)):
            started.set()
            await release.wait()

    async def queued_request() -> None:
        nonlocal waiter_started
        async with admission.transaction(Deadline(5.0)):
            waiter_started = True

    active_task = asyncio.create_task(active_request())
    await started.wait()
    queued_task = asyncio.create_task(queued_request())
    await asyncio.sleep(0)
    assert admission.waiting == 1

    admission.begin_shutdown()

    with pytest.raises(HTTPPolicyError) as exc:
        await queued_task
    assert exc.value.kind is ErrorKind.BUSY
    assert waiter_started is False

    with pytest.raises(HTTPPolicyError) as new_exc:
        async with admission.transaction(Deadline(5.0)):
            pass
    assert new_exc.value.kind is ErrorKind.BUSY

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await admission.wait_idle()
    release.set()
    await active_task
    async with asyncio.timeout(1.0):
        await admission.wait_idle()
    assert admission.active == 0


@pytest.mark.asyncio
async def test_cancelled_browser_finishes_uninterrupted_exit_before_wait_idle() -> None:
    """A cancelled browser task still finishes closing before wait_for_cleanup returns."""
    admission = BrowserAdmission(limit=2)
    entered = asyncio.Event()
    closed = asyncio.Event()

    @asynccontextmanager
    async def fake_browser() -> AsyncIterator[str]:
        try:
            yield "browser"
        finally:
            await asyncio.sleep(0.1)
            closed.set()

    async def run_request() -> None:
        async with admission.transaction(), uninterrupted_exit(fake_browser()):
            entered.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(run_request())
    await entered.wait()
    admission.begin_shutdown()
    task.cancel()

    async with asyncio.timeout(2.0):
        await admission.wait_idle()
    assert closed.is_set()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_shutdown_configuration_and_server_hook() -> None:
    """App has a lifespan, shutdown budgets match R1.1, and GracefulServer exists."""
    assert SHUTDOWN_GRACE_SECONDS == EXPECTED_GRACE
    assert SHUTDOWN_CLEANUP_SECONDS == EXPECTED_CLEANUP
    assert SHUTDOWN_HARD_SECONDS == EXPECTED_HARD
    assert SHUTDOWN_CLOSE_SECONDS * 2 <= SHUTDOWN_CLEANUP_SECONDS < CLOSE_SECONDS
    assert callable(begin_shutdown)
    assert callable(wait_for_cleanup)
    assert hasattr(GracefulServer, "shutdown")
    assert app.router.lifespan_context is not None


@pytest.mark.asyncio
async def test_lifespan_exit_does_not_poison_admissions() -> None:
    """Leaving a TestClient(app) lifespan must not leave admissions closed."""
    with TestClient(app) as client:
        assert client.get("/ready").status_code == HTTPStatus.OK

    async with browser_admission.transaction():
        assert browser_admission.status()["active"] is True
    assert browser_admission.status()["active"] is False

    async with http_admission.transaction(Deadline(5.0)):
        assert http_admission.active == 1
    assert http_admission.active == 0
    reset_shutdown()


@pytest.mark.asyncio
async def test_server_shutdown_keeps_timer_armed_and_admissions_closed() -> None:
    """When GracefulServer armed the hard-exit timer, lifespan does not disarm it."""
    active_started = asyncio.Event()
    release = asyncio.Event()

    async def stuck_owner() -> None:
        async with browser_admission.transaction():
            active_started.set()
            await release.wait()

    task = asyncio.create_task(stuck_owner())
    await active_started.wait()
    try:
        with patch("main.SHUTDOWN_CLEANUP_SECONDS", 0.05):
            async with lifespan(app):
                begin_shutdown(arm_hard_exit=True)
        assert _hard_exit_timer
        assert _hard_exit_timer[0].is_alive()
        assert browser_admission.closing is True
    finally:
        release.set()
        await task
        reset_shutdown()


def test_hard_exit_timer_ends_blocked_subprocess() -> None:
    """A subprocess blocked by a non-daemon thread exits non-zero at the hard limit."""
    script = """
import asyncio, socket, threading, time, uvicorn
import main

blocker = threading.Thread(target=time.sleep, args=(60,), daemon=False)
blocker.start()

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", 0))
port = sock.getsockname()[1]
sock.close()

config = uvicorn.Config(
    main.app,
    host="127.0.0.1",
    port=port,
    log_level="warning",
    timeout_graceful_shutdown=1,
)
server = main.GracefulServer(config)

def trigger():
    time.sleep(0.3)
    server.should_exit = True

threading.Thread(target=trigger, daemon=True).start()
server.run()
"""
    env = os.environ.copy()
    env.update(
        {
            "SHUTDOWN_GRACE_SECONDS": "1",
            "SHUTDOWN_CLEANUP_SECONDS": "1",
            "SHUTDOWN_HARD_SECONDS": "2",
        }
    )
    started = time.monotonic()
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        timeout=40,
        check=False,
    )
    elapsed = time.monotonic() - started
    assert done.returncode == 1
    assert elapsed < 30.0  # noqa: PLR2004
