"""Socket server and non-blocking child supervisor for the recognition worker."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import signal
import socket
import stat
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
    MAX_FRAME_BYTES,
    VALID_STATUSES,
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
CHILD_START_TIMEOUT_SECONDS = 60.0
PIPE_CLOSE_SECONDS = 0.5
MODEL_ERROR_EXIT_CODE = 3
_MAX_PORT = 65535
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_VALID_CHILD_STATUSES = frozenset(
    {"ok", "bad_image", "unsupported", "failed", "cancelled"}
)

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
    """Remove a stale Unix socket file, or fail if a live server or file owns it."""
    sock_path = Path(path)
    try:
        st = sock_path.lstat()
    except FileNotFoundError:
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        return

    if not stat.S_ISSOCK(st.st_mode):
        raise RuntimeError("path_not_socket")

    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is None:
        raise RuntimeError("af_unix_unavailable")

    probe = socket.socket(af_unix, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        probe.connect(path)
    except OSError as exc:
        if exc.errno == errno.ECONNREFUSED:
            sock_path.unlink(missing_ok=True)
            return
        raise RuntimeError("socket_in_use") from exc
    else:
        raise RuntimeError("socket_in_use")
    finally:
        probe.close()


async def _read_pipe_message(reader: asyncio.StreamReader) -> dict[str, Any]:
    header = await reader.readexactly(HEADER_STRUCT.size)
    (length,) = HEADER_STRUCT.unpack(header)
    if length <= 0 or length > MAX_FRAME_BYTES:
        raise ProtocolError("child_frame_length")
    payload = await reader.readexactly(length)
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ProtocolError("invalid_child_json") from exc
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


async def _wait_child_end(proc: asyncio.subprocess.Process) -> None:
    """Wait for the exit of a child and for its pipes, which close a little later."""
    await proc.wait()
    assert proc.stdin is not None
    assert proc.stdout is not None
    proc.stdin.close()
    # The limit is for a pipe that a process of the engine still holds.
    with contextlib.suppress(OSError, TimeoutError):
        async with asyncio.timeout(PIPE_CLOSE_SECONDS):
            await proc.stdout.read()
            await proc.stdin.wait_closed()


def _parse_ready_message(msg: dict[str, Any]) -> tuple[int, EngineInfo]:
    if msg.get("op") != "ready":
        raise ProtocolError("missing_ready")
    info = EngineInfo(
        name=str(msg["name"]),
        model=str(msg["model"]),
        tasks=tuple(str(t) for t in msg["tasks"]),
    )
    # Every answer repeats these: refuse an engine that leaves no room for the
    # longest status.
    encode_frame(
        make_response(
            max(VALID_STATUSES, key=len),
            name=info.name,
            model=info.model,
            tasks=info.tasks,
        )
    )
    return int(msg["pid"]), info


def _parse_result_message(msg: dict[str, Any]) -> tuple[str, list[float] | None]:
    if msg.get("op") != "result":
        raise ProtocolError("invalid_child_op")
    status = msg.get("status")
    if not isinstance(status, str) or status not in _VALID_CHILD_STATUSES:
        raise ProtocolError("invalid_child_status")
    scores = msg.get("scores")
    if scores is not None:
        if not isinstance(scores, list) or not all(
            isinstance(x, (int, float)) and not isinstance(x, bool) for x in scores
        ):
            raise ProtocolError("invalid_child_scores")
        scores = [float(x) for x in scores]
    return status, scores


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
        child_command: list[str] | None = None,
    ) -> None:
        """Initialize the server configuration without binding yet."""
        self._address = address
        self._engine_name = engine_name
        self._frame_timeout = frame_timeout
        self._images_timeout = images_timeout
        self._cancel_grace = cancel_grace
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._child_command = child_command

        self._scheme, self._host_or_path, self._port = parse_address(address)
        self._server: asyncio.AbstractServer | None = None
        self._unix_socket_created = False

        self._state: str = "starting"
        self._child: _ChildProcess | None = None
        self._engine_info = EngineInfo(name="", model="", tasks=())
        self._backoff = initial_backoff

        self._active_connections = 0
        self._exit_code = 0
        self._shutdown_event = asyncio.Event()
        self._stop_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._restart_event = asyncio.Event()
        self._use_backoff_on_restart = False
        self._client_tasks: set[asyncio.Task[None]] = set()

    @property
    def exit_code(self) -> int:
        """Return the process exit code (3 on fatal model error, 0 otherwise)."""
        return self._exit_code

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
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._do_stop())
        await asyncio.shield(self._stop_task)

    async def _do_stop(self) -> None:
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

        if self._watch_task is not None:
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task

        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor_task

        await self._kill_child()

        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

        if self._unix_socket_created:
            _unlink_socket(self._host_or_path)
            self._unix_socket_created = False
        logger.info("worker_stopped")

    async def serve_forever(self) -> None:
        """Wait until stop() has completed."""
        await self._shutdown_event.wait()
        if self._stop_task is not None:
            await asyncio.shield(self._stop_task)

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
        cmd = (
            self._child_command
            if self._child_command is not None
            else [sys.executable, "-m", "recognition_worker.child", self._engine_name]
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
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
            if proc is not None:
                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except TimeoutError:
                        proc.kill()
                await _wait_child_end(proc)
                if proc.returncode == MODEL_ERROR_EXIT_CODE:
                    logger.error(  # noqa: TRY400
                        "worker_model_error exit_code=%d",
                        MODEL_ERROR_EXIT_CODE,
                    )
                    self._exit_code = MODEL_ERROR_EXIT_CODE
                    self._shutdown_event.set()
                    return False
            logger.error("child_start_failed type=%s", type(exc).__name__)  # noqa: TRY400
            return False
        except BaseException:
            if proc is not None:
                if proc.returncode is None:
                    proc.kill()
                await _wait_child_end(proc)
            raise

        child = _ChildProcess(proc=proc, pid=pid, info=info)
        self._child = child
        self._engine_info = info
        if not self._shutdown_event.is_set():
            self._state = "ready"
            self._watch_task = asyncio.create_task(self._watch_child_exit(child))
        logger.info("child_ready pid=%d", child.pid)
        return True

    async def _watch_child_exit(self, child: _ChildProcess) -> None:
        await child.proc.wait()
        if self._shutdown_event.is_set():
            return
        if self._child is child and self._state == "ready":
            self._child = None
            logger.info("child_crashed pid=%d", child.pid)
            self._schedule_restart(use_backoff=True)
            await _wait_child_end(child.proc)

    async def _kill_child(self, child: _ChildProcess | None = None) -> None:
        target = self._child if child is None else child
        if target is None:
            return
        if self._child is target:
            self._child = None
        if target.proc.returncode is None:
            target.proc.kill()
            logger.info("child_killed pid=%d", target.pid)
        await _wait_child_end(target.proc)

    async def _reap_dead_child(self, child: _ChildProcess) -> bool:
        if self._child is not child:
            return False
        self._child = None
        await _wait_child_end(child.proc)
        logger.info("child_crashed pid=%d", child.pid)
        return True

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

    def _encode_response(
        self, status: str, scores: list[float] | None = None
    ) -> bytes:
        return encode_frame(
            make_response(
                status,
                name=self._engine_info.name,
                model=self._engine_info.model,
                tasks=self._engine_info.tasks,
                scores=scores,
            )
        )

    async def _send_response(self, writer: asyncio.StreamWriter, status: str) -> None:
        writer.write(self._encode_response(status))
        await writer.drain()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                raw = await read_frame(reader, max_seconds=self._frame_timeout)
                request = parse_request(raw)
            except UnsupportedVersionError:
                with contextlib.suppress(OSError):
                    await self._send_response(writer, "failed")
                return
            except (
                ProtocolError,
                TimeoutError,
                asyncio.IncompleteReadError,
                ConnectionError,
                OSError,
            ):
                return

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
        child = self._child
        if self._state == "ready" and child is not None:
            if child.proc.returncode is not None:
                if await self._reap_dead_child(child):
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

        child = self._child
        if self._state == "busy":
            with contextlib.suppress(OSError):
                await self._send_response(writer, "busy")
            return
        if self._state != "ready" or child is None:
            with contextlib.suppress(OSError):
                await self._send_response(writer, "starting")
            return
        if child.proc.returncode is not None:
            if await self._reap_dead_child(child):
                self._schedule_restart(use_backoff=True)
            with contextlib.suppress(OSError):
                await self._send_response(writer, "starting")
            return

        self._state = "busy"
        await self._run_job(child, request, images, reader, writer, arrival=arrival)

    async def _watch_client_eof(self, reader: asyncio.StreamReader) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            await reader.read(1)

    async def _send_job_and_read(
        self,
        child: _ChildProcess,
        request: RecognizeRequest,
        images: list[bytes],
    ) -> tuple[str, list[float] | None]:
        assert child.proc.stdin is not None
        assert child.proc.stdout is not None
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
        msg = await _read_pipe_message(child.proc.stdout)
        return _parse_result_message(msg)

    async def _run_job(
        self,
        child: _ChildProcess,
        request: RecognizeRequest,
        images: list[bytes],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        arrival: float,
    ) -> None:
        logger.info("job_started task=%s", request.task)
        job_task = asyncio.create_task(self._send_job_and_read(child, request, images))
        eof_task = asyncio.create_task(self._watch_client_eof(reader))
        shutdown_task = asyncio.create_task(self._shutdown_event.wait())

        remaining = max(0.0, (arrival + request.deadline_ms / 1000.0) - time.monotonic())
        done, pending = await asyncio.wait(
            {job_task, eof_task, shutdown_task},
            timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in (eof_task, shutdown_task):
            if task in pending:
                task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(eof_task, shutdown_task, return_exceptions=True)

        if job_task in done:
            try:
                status, scores = job_task.result()
                # A reply that cannot be passed on is as corrupt as an unreadable one.
                response = self._encode_response(status, scores)
            except Exception as exc:
                logger.error("job_child_failed type=%s", type(exc).__name__)  # noqa: TRY400
                await self._kill_child(child)
                self._schedule_restart(use_backoff=True)
                with contextlib.suppress(OSError):
                    await self._send_response(writer, "failed")
                return

            if status in {"ok", "bad_image", "unsupported"}:
                self._backoff = self._initial_backoff
            if not self._shutdown_event.is_set():
                self._state = "ready"
            logger.info("job_finished status=%s", status)
            with contextlib.suppress(OSError):
                writer.write(response)
                await writer.drain()
            return

        logger.info("job_cancelled")
        await self._cancel_or_kill_child(child, job_task)

    async def _send_cancel_and_wait(
        self,
        child: _ChildProcess,
        job_task: asyncio.Task[tuple[str, list[float] | None]],
    ) -> None:
        if child.proc.stdin is not None and not child.proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                await _write_pipe_message(child.proc.stdin, {"op": "cancel"})
        await job_task

    async def _cancel_or_kill_child(
        self,
        child: _ChildProcess,
        job_task: asyncio.Task[tuple[str, list[float] | None]],
    ) -> None:
        try:
            await asyncio.wait_for(
                self._send_cancel_and_wait(child, job_task),
                timeout=self._cancel_grace,
            )
        except Exception:
            if not job_task.done():
                job_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job_task
            await self._kill_child(child)
            self._schedule_restart(use_backoff=False)
        else:
            if not self._shutdown_event.is_set():
                self._state = "ready"
            logger.info("job_cancel_completed")


async def run_server(address: str, engine_name: str) -> int:
    """Run the recognition worker server until SIGTERM, SIGINT, or fatal model error."""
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
    return server.exit_code
