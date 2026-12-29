"""FIFO ownership of the single browser, from admission through cleanup."""

import asyncio
import contextlib
import sys
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
)
from typing import Any

from fastapi import HTTPException, Request


async def wait_for_disconnect(request: Request) -> None:
    """Wait for the actual ASGI event without polling or a queue deadline."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def run_until_disconnect[T](
    operation: Coroutine[Any, Any, T], http_request: Request | None
) -> T:
    """Cancel HTTP work or active fallback if the ASGI client disconnects."""
    if http_request is None:
        return await operation
    # Two receivers would race for one event: admission must not watch as well.
    http_request.state.byparr_watched = True
    task = asyncio.create_task(operation)
    disconnect = asyncio.create_task(wait_for_disconnect(http_request))
    try:
        done, _ = await asyncio.wait(
            (task, disconnect), return_when=asyncio.FIRST_COMPLETED
        )
        if disconnect in done:
            disconnect.result()
            raise HTTPException(499, "Client disconnected from transport operation")
        return await task
    finally:
        for pending in (task, disconnect):
            if not pending.done():
                pending.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pending


async def _finish_shielded(
    task: asyncio.Future[Any],
    limit: Callable[[], AbstractContextManager[None]],
    cancelled: asyncio.CancelledError | None = None,
) -> asyncio.CancelledError | None:
    """Wait for a shielded startup/teardown task under limit(), recording cancellations."""
    with limit():
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                cancelled = error
            except Exception:  # noqa: S110 - caller inspects task result/exception
                pass
    return cancelled


@asynccontextmanager
async def uninterrupted_exit[T](
    manager: AbstractAsyncContextManager[T],
    limit: Callable[[], AbstractContextManager[None]] = contextlib.nullcontext,
):
    """Finish a cancelled start or exit, under its limit, before passing cancellation on."""
    startup = asyncio.ensure_future(manager.__aenter__())
    try:
        value = await asyncio.shield(startup)
    except asyncio.CancelledError as error:
        cancelled = await _finish_shielded(startup, limit, error)
        if startup.cancelled() or startup.exception() is not None:
            raise cancelled from None
        teardown = asyncio.ensure_future(
            manager.__aexit__(type(cancelled), cancelled, cancelled.__traceback__)
        )
        cancelled = await _finish_shielded(teardown, limit, cancelled)
        teardown.result()
        raise cancelled from None
    try:
        yield value
    finally:
        teardown = asyncio.ensure_future(manager.__aexit__(*sys.exc_info()))
        cancelled = await _finish_shielded(teardown, limit)
        teardown.result()
        if cancelled is not None:
            raise cancelled


class BrowserAdmission:
    """One event-loop owner and a bounded FIFO of unsubmitted requests."""

    def __init__(self, limit: int):
        """Set the pending bound; one active operation is counted separately."""
        self.limit = limit
        self.owner: asyncio.Future | None = None
        self.waiters: deque[asyncio.Future] = deque()
        self.requests: dict[str, asyncio.Future] = {}
        self._closing = False
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def closing(self) -> bool:
        """Whether shutdown has started and new admissions are refused."""
        return self._closing

    def begin_shutdown(self) -> None:
        """Stop admitting work and reject every queued waiter immediately."""
        self._closing = True
        while self.waiters:
            waiter = self.waiters.popleft()
            if not waiter.done():
                waiter.set_exception(HTTPException(503, "Service is shutting down"))

    def reset(self) -> None:
        """Re-open admission for a fresh server lifespan."""
        self._closing = False

    async def wait_idle(self) -> None:
        """Wait until the active browser owner has finished closing."""
        await self._idle.wait()

    def feedback(self, request_id: str) -> dict[str, str | int] | None:
        """Read current ownership/position atomically, with no browser or history."""
        ticket = self.requests.get(request_id)
        if ticket is None:
            return None
        active = ticket is self.owner
        if not active and ticket not in self.waiters:
            return None
        return {
            "requestId": request_id,
            "state": "active" if active else "queued",
            "position": 0 if active else self.waiters.index(ticket) + 1,
            "total": len(self.waiters),
            "queueLimit": self.limit,
        }

    def status(self) -> dict[str, bool | int]:
        """Expose counts, never target URLs, client identity or private output."""
        return {
            "active": self.owner is not None,
            "queued": len(self.waiters),
            "queueLimit": self.limit,
        }

    def enter(self, request_id: str | None = None) -> asyncio.Future:
        """Register atomically before yielding control to another request."""
        if self._closing:
            raise HTTPException(503, "Service is shutting down")
        if request_id is not None and request_id in self.requests:
            raise HTTPException(409, "Request ID already active or queued")
        if self.owner is not None and len(self.waiters) >= self.limit:
            raise HTTPException(
                503, "Browser queue full; no request was queued or submitted"
            )
        ticket = asyncio.get_running_loop().create_future()
        if self.owner is None:
            self.owner = ticket
            self._idle.clear()
            ticket.set_result(None)
        else:
            self.waiters.append(ticket)
        if request_id is not None:
            self.requests[request_id] = ticket
        return ticket

    def leave(self, ticket: asyncio.Future) -> None:
        """Remove a waiter or hand ownership directly to the oldest waiter."""
        if ticket is self.owner:
            if self._closing:
                self.owner = None
            else:
                self.owner = self.waiters.popleft() if self.waiters else None
            if self.owner is None:
                self._idle.set()
            else:
                self.owner.set_result(None)
        else:
            if ticket in self.waiters:
                self.waiters.remove(ticket)
            if not ticket.done():
                ticket.cancel()
        for request_id, tracked in self.requests.items():
            if tracked is ticket:
                del self.requests[request_id]
                break

    @asynccontextmanager
    async def transaction(self, request: Request | None = None):
        """Acquire once, drop disconnected waiters, and release after cleanup."""
        request_id = (
            getattr(request.state, "byparr_request_id", None) if request else None
        )
        ticket = self.enter(request_id)
        disconnect = None
        try:
            watched = request is None or getattr(request.state, "byparr_watched", False)
            if not ticket.done() and not watched:
                disconnect = asyncio.create_task(wait_for_disconnect(request))
                done, _ = await asyncio.wait(
                    (ticket, disconnect), return_when=asyncio.FIRST_COMPLETED
                )
                if disconnect in done:
                    # Inspect unexpected receive failures rather than calling
                    # every completed watcher a genuine disconnect.
                    disconnect.result()
                    raise HTTPException(499, "Client disconnected while queued")
                ticket.result()
            else:
                await asyncio.shield(ticket)
            if disconnect is not None:
                disconnect.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await disconnect
                disconnect = None
            yield
        finally:
            try:
                if disconnect is not None:
                    disconnect.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await disconnect
            finally:
                self.leave(ticket)
