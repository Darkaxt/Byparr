"""Socket server and non-blocking child supervisor for the recognition worker."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import socket
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from recognition_worker.protocol import (
    FRAME_TIMEOUT_SECONDS,
    IMAGES_TIMEOUT_SECONDS,
    MAX_CONNECTIONS,
    ProbeRequest,
    ProtocolError,
    RecognizeRequest,
    UnsupportedVersionError,
    encode_frame,
    make_response,
    parse_request,
    read_frame,
    read_images,
)

HEADER_STRUCT = struct.Struct(">I")
CANCEL_GRACE_SECONDS = 2.0
INITIAL_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 30.0
CHILD_START_TIMEOUT_SECONDS = 15.0
_MAX_PORT = 65535
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

logger = logging.getLogger("recognition_worker.server")


@dataclass(frozen=True, slots=True)
class EngineInfo:
    """Metadata reported by the spawned engine child."""

    name: str
    model: str
    tasks: tuple[str, ...]


@dataclass(slots=True)
class _ChildProcess:
    proc: asyncio.subprocess.Process
    pid: int
    info: EngineInfo


def parse_address(address: str) -> tuple[str, str, int]:
    """Parse WORKER_ADDRESS into ('unix', path, 0) or ('tcp', host, port)."""
    if address.startswith("unix:"):
        path = address[5:]
        if not path:
            raise ValueError("empty_unix_path")
        return ("unix", path, 0)
    if address.startswith("tcp:"):
        rest = address[4:]
        if rest.startswith("["):
            end = rest.find("]")
            if end == -1 or end + 2 > len(rest) or rest[end + 1] != ":":
                raise ValueError("invalid_tcp_address")
            host = rest[1:end]
            port_str = rest[end + 2 :]
        else:
            host, sep, port_str = rest.rpartition(":")
            if not sep:
                raise ValueError("invalid_tcp_address")
        if host not in _LOOPBACK_HOSTS:
            raise ValueError("loopback_required")
        port = int(port_str)
        if not (0 <= port <= _MAX_PORT):
            raise ValueError("invalid_tcp_port")
        return ("tcp", host, port)
    raise ValueError("unsupported_scheme")


def _unlink_socket(path: str) -> None:
    Path(path).unlink(missing_ok=True)


def _prepare_unix_socket_path(path: str) -> None:
    """Remove a stale Unix socket file, or fail if a live server owns it."""
    sock_path = Path(path)
    if not sock_path.exists():
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        return

    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        raise RuntimeError("af_unix_unavailable")

    probe = socket.socket(af_unix, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(path)
    except OSError:
        sock_path.unlink(missing_ok=True)
    else:
        raise RuntimeError("socket_in_use")
    finally:
        probe.close()


async def _read_pipe_message(reader: asyncio.StreamReader) -> dict[str, Any]:
    header = await reader.readexactly(HEADER_STRUCT.size)
    (length,) = HEADER_STRUCT.unpack(header)
    payload = await reader.readexactly(length)
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ProtocolError("invalid_child_message")
    return data


async def _write_pipe_message(
    writer: asyncio.StreamWriter,
    payload: dict[str, Any],
    extra: list[bytes] | None = None,
) -> None:
    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    writer.write(HEADER_STRUCT.pack(len(body)) + body)
    if extra:
        for chunk in extra:
            writer.write(chunk)
    await writer.drain()


def _parse_ready_message(msg: dict[str, Any]) -> tuple[int, EngineInfo]:
    if msg.get("op") != "ready":
        raise ProtocolError("missing_ready")
    info = EngineInfo(
        name=str(msg["name"]),
        model=str(msg["model"]),
        tasks=tuple(str(t) for t in msg["tasks"]),
    )
    return int(msg["pid"]), info


class WorkerServer:
    """Asyncio socket server supervising a single killable engine child."""

    def __init__(
        self,
        address: str,
        engine_name: str = "fixture",
        *,
        frame_timeout: float = FRAME_TIMEOUT_SECONDS,
        images_timeout: float = IMAGES_TIMEOUT_SECONDS,
        cancel_grace: float = CANCEL_GRACE_SECONDS,
        initial_backoff: float = INITIAL_BACKOFF_SECONDS,
        max_backoff: float = MAX_BACKOFF_SECONDS,
    ) -> None:
        """Initialize the server configuration without binding yet."""
        self._address = address
        self._engine_name = engine_name
        self._frame_timeout = frame_timeout
        self._images_timeout = images_timeout
        self._cancel_grace = cancel_grace
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff

        self._scheme, self._host_or_path, self._port = parse_address(address)
        self._server: asyncio.AbstractServer | None = None
        self._unix_socket_created = False

        self._state: str = "starting"
        self._child: _ChildProcess | None = None
        self._engine_info = EngineInfo(name="", model="", tasks=())
        self._backoff = initial_backoff

        self._active_connections = 0
        self._shutdown_event = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._restart_event = asyncio.Event()
        self._use_backoff_on_restart = False
        self._client_tasks: set[asyncio.Task[None]] = set()

    @property
    def child_pid(self) -> int | None:
        """Return the active child process ID, or None if not running."""
        return self._child.pid if self._child is not None else None

    @property
    def bound_address(self) -> str:
        """Return the actual bound address (resolving ephemeral TCP port 0)."""
        if self._scheme == "unix":
            return f"unix:{self._host_or_path}"
        if self._server is not None and self._server.sockets:
            sockname = self._server.sockets[0].getsockname()
            return f"tcp:{sockname[0]}:{sockname[1]}"
        return self._address

    async def start(self) -> None:
        """Bind the listening socket and start the child supervisor."""
        logger.info("worker_starting scheme=%s", self._scheme)
        if self._scheme == "unix":
            _prepare_unix_socket_path(self._host_or_path)
            self._server = await asyncio.start_unix_server(
                self._on_connect,
                path=self._host_or_path,
            )
            self._unix_socket_created = True
        else:
            self._server = await asyncio.start_server(
                self._on_connect,
                host=self._host_or_path,
                port=self._port,
            )

        self._supervisor_task = asyncio.create_task(self._supervise_child())
        self._restart_event.set()

    async def stop(self) -> None:
        """Stop accepting, cancel active job, kill child, and remove socket file."""
        if self._shutdown_event.is_set():
            return
        logger.info("worker_stopping")
        self._state = "stopping"
        self._shutdown_event.set()
        self._restart_event.set()

        if self._server is not None:
            self._server.close()

        if self._client_tasks:
            await asyncio.wait(self._client_tasks, timeout=self._cancel_grace + 1.0)
            for task in list(self._client_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._client_tasks, return_exceptions=True)

        await self._kill_child()

        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor_task

        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

        if self._unix_socket_created:
            _unlink_socket(self._host_or_path)
            self._unix_socket_created = False
        logger.info("worker_stopped")

    async def serve_forever(self) -> None:
        """Wait until stop() is triggered."""
        await self._shutdown_event.wait()

    async def _supervise_child(self) -> None:
        while not self._shutdown_event.is_set():
            await self._restart_event.wait()
            if self._shutdown_event.is_set():
                return
            self._restart_event.clear()

            if self._use_backoff_on_restart:
                delay = self._backoff
                self._backoff = min(self._backoff * 2.0, self._max_backoff)
                logger.info("child_restart_backoff seconds=%.2f", delay)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=delay)
                if self._shutdown_event.is_set():
                    return

            if self._child is not None:
                continue

            self._state = "starting"
            started = await self._spawn_child()
            if not started and not self._shutdown_event.is_set():
                self._use_backoff_on_restart = True
                self._restart_event.set()

    async def _spawn_child(self) -> bool:
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "recognition_worker.child",
                self._engine_name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=None,
            )
            assert proc.stdout is not None
            msg = await asyncio.wait_for(
                _read_pipe_message(proc.stdout),
                timeout=CHILD_START_TIMEOUT_SECONDS,
            )
            pid, info = _parse_ready_message(msg)
        except Exception as exc:
            logger.error("child_start_failed type=%s", type(exc).__name__)  # noqa: TRY400
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            return False

        self._child = _ChildProcess(proc=proc, pid=pid, info=info)
        self._engine_info = info
        if not self._shutdown_event.is_set():
            self._state = "ready"
        logger.info("child_ready pid=%d", self._child.pid)
        return True

    async def _kill_child(self) -> None:
        child = self._child
        self._child = None
        if child is None:
            return
        if child.proc.returncode is None:
            child.proc.kill()
            logger.info("child_killed pid=%d", child.pid)
        await child.proc.wait()

    async def _reap_dead_child(self) -> None:
        child = self._child
        self._child = None
        if child is None:
            return
        await child.proc.wait()
        logger.info("child_crashed pid=%d", child.pid)

    def _schedule_restart(self, *, use_backoff: bool) -> None:
        if self._shutdown_event.is_set():
            return
        self._state = "starting"
        self._use_backoff_on_restart = use_backoff
        self._restart_event.set()

    def _on_connect(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._shutdown_event.is_set() or self._active_connections >= MAX_CONNECTIONS:
            writer.close()
            return
        self._active_connections += 1
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: str,
        scores: list[float] | None = None,
    ) -> None:
        payload = make_response(
            status,
            name=self._engine_info.name,
            model=self._engine_info.model,
            tasks=self._engine_info.tasks,
            scores=scores,
        )
        writer.write(encode_frame(payload))
        await writer.drain()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw = await read_frame(reader, max_seconds=self._frame_timeout)
            request = parse_request(raw)
        except UnsupportedVersionError:
            with contextlib.suppress(OSError):
                await self._send_response(writer, "failed")
            await self._close_writer(writer)
            self._active_connections -= 1
            return
        except (
            ProtocolError,
            TimeoutError,
            asyncio.IncompleteReadError,
            ConnectionError,
            OSError,
        ):
            await self._close_writer(writer)
            self._active_connections -= 1
            return

        try:
            if isinstance(request, ProbeRequest):
                await self._handle_probe(writer)
            else:
                await self._handle_recognize(request, reader, writer)
        finally:
            await self._close_writer(writer)
            self._active_connections -= 1

    async def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        if not writer.is_closing():
            writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()

    async def _handle_probe(self, writer: asyncio.StreamWriter) -> None:
        if self._state == "ready" and self._child is not None:
            if self._child.proc.returncode is not None:
                await self._reap_dead_child()
                self._schedule_restart(use_backoff=True)
                status = "starting"
            else:
                status = "ok"
        elif self._state == "busy":
            status = "busy"
        else:
            status = "starting"
        with contextlib.suppress(OSError):
            await self._send_response(writer, status)

    async def _handle_recognize(
        self,
        request: RecognizeRequest,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        arrival = time.monotonic()
        try:
            images = await read_images(
                reader,
                request.image_lengths,
                max_seconds=self._images_timeout,
            )
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            return

        if self._state == "busy":
            with contextlib.suppress(OSError):
                await self._send_response(writer, "busy")
            return
        if self._state != "ready" or self._child is None:
            with contextlib.suppress(OSError):
                await self._send_response(writer, "starting")
            return
        if self._child.proc.returncode is not None:
            await self._reap_dead_child()
            self._schedule_restart(use_backoff=True)
            with contextlib.suppress(OSError):
                await self._send_response(writer, "starting")
            return

        self._state = "busy"
        await self._run_job(request, images, reader, writer, arrival)

    async def _watch_client_eof(self, reader: asyncio.StreamReader) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            await reader.read(1)

    async def _run_job(
        self,
        request: RecognizeRequest,
        images: list[bytes],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        arrival: float,
    ) -> None:
        child = self._child
        assert child is not None
        assert child.proc.stdin is not None
        assert child.proc.stdout is not None

        logger.info("job_started task=%s", request.task)
        try:
            await _write_pipe_message(
                child.proc.stdin,
                {
                    "op": "job",
                    "task": request.task,
                    "labels": list(request.labels),
                    "images": list(request.image_lengths),
                },
                extra=images,
            )
        except OSError:
            await self._reap_dead_child()
            with contextlib.suppress(OSError):
                await self._send_response(writer, "failed")
            self._schedule_restart(use_backoff=True)
            return

        read_task = asyncio.create_task(_read_pipe_message(child.proc.stdout))
        eof_task = asyncio.create_task(self._watch_client_eof(reader))
        shutdown_task = asyncio.create_task(self._shutdown_event.wait())

        remaining = max(0.0, (arrival + request.deadline_ms / 1000.0) - time.monotonic())
        done, pending = await asyncio.wait(
            {read_task, eof_task, shutdown_task},
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in (eof_task, shutdown_task):
            if task in pending:
                task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(eof_task, shutdown_task, return_exceptions=True)

        if read_task in done:
            try:
                result = read_task.result()
            except (
                asyncio.IncompleteReadError,
                ConnectionError,
                OSError,
                ProtocolError,
            ):
                await self._reap_dead_child()
                with contextlib.suppress(OSError):
                    await self._send_response(writer, "failed")
                self._schedule_restart(use_backoff=True)
                return

            status = str(result.get("status", "failed"))
            scores = result.get("scores")
            if status in {"ok", "bad_image", "unsupported"}:
                self._backoff = self._initial_backoff
            if not self._shutdown_event.is_set():
                self._state = "ready"
            logger.info("job_finished status=%s", status)
            with contextlib.suppress(OSError):
                await self._send_response(writer, status, scores=scores)
            return

        logger.info("job_cancelled")
        await self._cancel_or_kill_child(child, read_task)

    async def _cancel_or_kill_child(
        self,
        child: _ChildProcess,
        read_task: asyncio.Task[dict[str, Any]],
    ) -> None:
        if child.proc.stdin is not None and not child.proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                await _write_pipe_message(child.proc.stdin, {"op": "cancel"})

        try:
            await asyncio.wait_for(read_task, timeout=self._cancel_grace)
        except (
            TimeoutError,
            asyncio.IncompleteReadError,
            ConnectionError,
            OSError,
            ProtocolError,
        ):
            if not read_task.done():
                read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await read_task
            await self._kill_child()
            self._schedule_restart(use_backoff=False)
        else:
            if not self._shutdown_event.is_set():
                self._state = "ready"
            logger.info("job_cancel_completed")


async def run_server(address: str, engine_name: str) -> None:
    """Run the recognition worker server until SIGTERM or SIGINT."""
    server = WorkerServer(address=address, engine_name=engine_name)
    await server.start()

    loop = asyncio.get_running_loop()
    stop_task: asyncio.Task[None] | None = None

    def _request_stop() -> None:
        nonlocal stop_task
        if stop_task is None:
            stop_task = loop.create_task(server.stop())

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, ValueError):
            loop.add_signal_handler(sig, _request_stop)

    try:
        await server.serve_forever()
    finally:
        await server.stop()
