"""Asyncio stream client for the isolated visual-recognition worker process."""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
from ipaddress import ip_address
from typing import Any, TypeGuard

from src.http_policy import Deadline
from src.recognition.backends import (
    BackendBadImage,
    BackendInvalid,
    BackendResult,
    BackendState,
    BackendUnavailable,
    BackendUnsupported,
    ProbeResult,
)

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 64 * 1024
CANCEL_GRACE_SECONDS = 5.0
_DEADLINE_EOF_WINDOW = 0.1
_CLOSE_GRACE_SECONDS = 0.2
_MAX_PORT = 65535
_HEADER = struct.Struct("!I")


class _EmptyEOFError(Exception):
    """Worker closed the connection before sending any response byte."""


def parse_address(address: str) -> tuple[str, str, int]:
    """Parse unix:/path or loopback tcp:host:port worker address."""
    if address.startswith("unix:"):
        path = address.removeprefix("unix:")
        if not path:
            msg = "Unix socket address must include a path"
            raise ValueError(msg)
        return ("unix", path, 0)
    if address.startswith("tcp:"):
        rest = address.removeprefix("tcp:")
        if rest.startswith("["):
            host, sep, port_str = rest[1:].partition("]:")
        else:
            host, sep, port_str = rest.rpartition(":")
        if not sep or not host or not port_str.isdigit():
            msg = "TCP worker address must be tcp:<loopback-ip>:<port>"
            raise ValueError(msg)
        try:
            parsed_ip = ip_address(host)
        except ValueError:
            msg = "TCP worker address must use a numeric loopback IP"
            raise ValueError(msg) from None
        if not parsed_ip.is_loopback:
            msg = "TCP worker address must be loopback only"
            raise ValueError(msg)
        port = int(port_str)
        if not (1 <= port <= _MAX_PORT):
            msg = "TCP worker port out of range"
            raise ValueError(msg)
        return ("tcp", parsed_ip.compressed, port)
    msg = "Worker address must start with unix: or tcp:"
    raise ValueError(msg)


def encode_frame(payload: dict[str, Any]) -> bytes:
    """Encode a JSON dict as a length-prefixed protocol frame."""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        msg = "Outgoing protocol frame exceeds 64 KiB"
        raise ValueError(msg)
    return _HEADER.pack(len(body)) + body


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    """Read and validate one length-prefixed JSON frame."""
    try:
        raw_len = await reader.readexactly(_HEADER.size)
    except asyncio.IncompleteReadError as error:
        if not error.partial:
            raise _EmptyEOFError from error
        raise BackendInvalid from error
    except OSError as error:
        raise BackendUnavailable from error
    (length,) = _HEADER.unpack(raw_len)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise BackendInvalid
    try:
        raw_body = await reader.readexactly(length)
    except asyncio.IncompleteReadError as error:
        raise BackendInvalid from error
    except OSError as error:
        raise BackendUnavailable from error
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as error:
        raise BackendInvalid from error
    if not isinstance(data, dict):
        raise BackendInvalid
    version = data.get("v")
    # true and 1.0 also equal 1.
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise BackendInvalid
    return data


def _is_text(value: object) -> TypeGuard[str]:
    """Accept a string that UTF-8 can carry; JSON also allows lone surrogates."""
    return isinstance(value, str) and not any(
        "\ud800" <= char <= "\udfff" for char in value
    )


async def _close_writer(
    writer: asyncio.StreamWriter, *, force: bool = False
) -> None:
    """Close a StreamWriter cleanly, aborting if forced or if close stalls."""
    if force:
        writer.transport.abort()
        return
    writer.close()
    try:
        async with asyncio.timeout(_CLOSE_GRACE_SECONDS):
            await writer.wait_closed()
    except TimeoutError:
        writer.transport.abort()
    except OSError:
        pass


class WorkerClient:
    """One-connection-per-job asyncio client for the recognition worker."""

    def __init__(
        self,
        address: str,
        *,
        cancel_grace: float = CANCEL_GRACE_SECONDS,
    ) -> None:
        """Validate worker address and initialize client state."""
        self._transport, self._host_or_path, self._port = parse_address(address)
        self._cancel_grace = cancel_grace
        self.name = "worker"
        self.model = "unknown"
        self.tasks: frozenset[str] = frozenset({"classify", "similarity"})
        self._unhealthy = False
        self._cleanup_task: asyncio.Task[None] | None = None
        self._open_writers: set[asyncio.StreamWriter] = set()

    @property
    def unhealthy(self) -> bool:
        """True after a worker failed to close on cancel until a fresh probe succeeds."""
        return self._unhealthy

    @property
    def active_cleanup(self) -> asyncio.Task[None] | None:
        """Return the running post-cancel cleanup task, if any."""
        if self._cleanup_task is not None and not self._cleanup_task.done():
            return self._cleanup_task
        return None

    async def _connect(
        self, budget: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Open a fresh stream connection to the worker within budget."""
        try:
            async with asyncio.timeout(budget):
                if self._transport == "unix":
                    reader, writer = await asyncio.open_unix_connection(
                        self._host_or_path
                    )
                else:
                    reader, writer = await asyncio.open_connection(
                        self._host_or_path, self._port
                    )
        except TimeoutError:
            raise
        except OSError as error:
            raise BackendUnavailable from error
        self._open_writers.add(writer)
        return reader, writer

    def _release_writer(self, writer: asyncio.StreamWriter) -> None:
        self._open_writers.discard(writer)

    async def _finish_cancel(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Half-close and wait up to cancel_grace for the worker to close."""
        force_abort = False
        try:
            async with asyncio.timeout(self._cancel_grace):
                if writer.can_write_eof():
                    with contextlib.suppress(OSError):
                        writer.write_eof()
                        await writer.drain()
                while await reader.read(4096):
                    pass
        except TimeoutError:
            self._unhealthy = True
            force_abort = True
        except OSError:
            force_abort = True
        finally:
            self._release_writer(writer)
            await _close_writer(writer, force=force_abort)

    def _schedule_cancel_cleanup(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(self._finish_cancel(reader, writer))
        self._cleanup_task = task
        return task

    async def probe(self, budget: float = 1.0) -> ProbeResult:
        """Query the worker's live state; a fresh 'ok' clears unhealthy state."""
        writer: asyncio.StreamWriter | None = None
        force_abort = False
        try:
            async with asyncio.timeout(budget):
                reader, writer = await self._connect(budget)
                writer.write(encode_frame({"v": PROTOCOL_VERSION, "op": "probe"}))
                await writer.drain()
                frame = await read_frame(reader)
        except (TimeoutError, OSError, _EmptyEOFError, BackendUnavailable, BackendInvalid):
            force_abort = True
            return ProbeResult(
                state="unavailable",
                name=self.name,
                model=self.model,
                tasks=tuple(sorted(self.tasks)),
            )
        finally:
            if writer is not None:
                self._release_writer(writer)
                await _close_writer(writer, force=force_abort)

        status = frame.get("status")
        state_map: dict[str, BackendState] = {
            "ok": "ready",
            "busy": "busy",
            "starting": "starting",
        }
        state = state_map.get(status) if isinstance(status, str) else None
        if state is None:
            return ProbeResult(
                state="unavailable",
                name=self.name,
                model=self.model,
                tasks=tuple(sorted(self.tasks)),
            )

        if status != "starting":
            self._learn_engine(frame)
        if status == "ok":
            self._unhealthy = False
        return ProbeResult(
            state=state,
            name=self.name,
            model=self.model,
            tasks=tuple(sorted(self.tasks)),
        )

    def _learn_engine(self, frame: dict[str, Any]) -> None:
        """Take over what a loaded engine says; a starting one does not know yet."""
        name = frame.get("name")
        if _is_text(name) and name:
            self.name = name
        model = frame.get("model")
        if _is_text(model) and model:
            self.model = model
        raw_tasks = frame.get("tasks")
        if isinstance(raw_tasks, list) and all(isinstance(t, str) for t in raw_tasks):
            self.tasks = frozenset(raw_tasks)

    async def recognize(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        deadline: Deadline,
    ) -> BackendResult:
        """Send one recognition job over a dedicated connection."""
        if self._unhealthy:
            probe_budget = min(1.0, deadline.require())
            probe_result = await self.probe(budget=probe_budget)
            if probe_result.state != "ready" or self._unhealthy:
                raise BackendUnavailable
        reader, writer = await self._connect(deadline.require())
        handed_off = False
        force_abort = False
        try:
            async with asyncio.timeout(deadline.require()):
                deadline_ms = max(1, int(deadline.require() * 1000))
                header = encode_frame(
                    {
                        "v": PROTOCOL_VERSION,
                        "op": "recognize",
                        "task": task,
                        "labels": labels,
                        "images": [len(img) for img in images],
                        "deadlineMs": deadline_ms,
                    }
                )
                writer.write(header)
                for image in images:
                    writer.write(image)
                await writer.drain()
                frame = await read_frame(reader)
        except (TimeoutError, asyncio.CancelledError):
            handed_off = True
            self._schedule_cancel_cleanup(reader, writer)
            raise
        except _EmptyEOFError:
            force_abort = True
            if deadline.remaining() <= _DEADLINE_EOF_WINDOW:
                raise TimeoutError from None
            raise BackendUnavailable from None
        except OSError as error:
            force_abort = True
            raise BackendUnavailable from error
        finally:
            if not handed_off:
                self._release_writer(writer)
                await _close_writer(writer, force=force_abort)

        return self._parse_result(frame)

    def _parse_result(self, frame: dict[str, Any]) -> BackendResult:
        status = frame.get("status")
        if status == "ok":
            name = frame.get("name")
            model = frame.get("model")
            scores = frame.get("scores")
            if (
                not _is_text(name)
                or not _is_text(model)
                or not isinstance(scores, list)
            ):
                raise BackendInvalid
            self.name = name
            self.model = model
            return BackendResult(name=name, model=model, scores=scores)
        if status == "unsupported":
            raise BackendUnsupported("task")
        if status == "bad_image":
            raise BackendBadImage
        # A tuple, not a set: a malformed status may be unhashable.
        if status in ("busy", "starting"):
            raise BackendUnavailable
        raise BackendInvalid

    async def close(self) -> None:
        """Abort all open connections and cancel any pending cancel cleanup."""
        writers = list(self._open_writers)
        self._open_writers.clear()
        for writer in writers:
            await _close_writer(writer, force=True)
        task = self._cleanup_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._cleanup_task = None
