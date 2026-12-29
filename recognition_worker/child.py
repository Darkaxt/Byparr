"""Spawned child process that owns the recognition engine."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import signal
import struct
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO

import recognition_worker.engines as _engines
from recognition_worker.engines import (
    BadImageError,
    UnsupportedTaskError,
    create_engine,
)

HEADER_STRUCT = struct.Struct(">I")
_PR_SET_PDEATHSIG = 1
MODEL_ERROR_EXIT_CODE = 3

logger = logging.getLogger("recognition_worker.child")


def _set_parent_death_signal() -> None:
    """Ensure the child dies with its parent on Linux."""
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)
    except OSError:
        logger.warning("child_pdeathsig_failed")


def _raise_oom_score_adj() -> None:
    """Prefer killing the engine child over the supervisor on OOM."""
    if sys.platform != "linux":
        return
    try:
        Path("/proc/self/oom_score_adj").write_text("1000\n", encoding="utf-8")
    except OSError:
        logger.warning("child_oom_score_adj_failed")


def _read_exact(stream: BinaryIO, size: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _read_message(stream: BinaryIO) -> dict[str, Any] | None:
    header = _read_exact(stream, HEADER_STRUCT.size)
    if header is None:
        return None
    (length,) = HEADER_STRUCT.unpack(header)
    payload = _read_exact(stream, length)
    if payload is None:
        return None
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        return None
    return data


def _write_message(stream: BinaryIO, payload: dict[str, Any]) -> None:
    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    stream.write(HEADER_STRUCT.pack(len(body)) + body)
    stream.flush()


def _read_job_images(stdin: BinaryIO, lengths: list[int]) -> list[bytes] | None:
    images: list[bytes] = []
    for length in lengths:
        raw = _read_exact(stdin, int(length))
        if raw is None:
            return None
        images.append(raw)
    return images


def _signal_cancel(
    cancel_lock: threading.Lock,
    cancel_holder: list[threading.Event | None],
) -> None:
    with cancel_lock:
        if cancel_holder[0] is not None:
            cancel_holder[0].set()


def _stdin_reader(
    stdin: BinaryIO,
    job_queue: queue.Queue[
        tuple[str, list[str], list[bytes], threading.Event] | None
    ],
    cancel_lock: threading.Lock,
    cancel_holder: list[threading.Event | None],
) -> None:
    """Read job and cancel commands from supervisor stdin."""
    try:
        while True:
            msg = _read_message(stdin)
            if msg is None:
                _signal_cancel(cancel_lock, cancel_holder)
                job_queue.put(None)
                return

            op = msg.get("op")
            if op == "cancel":
                _signal_cancel(cancel_lock, cancel_holder)
            elif op == "job":
                images = _read_job_images(stdin, msg["images"])
                if images is None:
                    job_queue.put(None)
                    return
                cancelled = threading.Event()
                with cancel_lock:
                    cancel_holder[0] = cancelled
                job_queue.put((str(msg["task"]), list(msg["labels"]), images, cancelled))
    except Exception as exc:
        logger.error("child_stdin_error type=%s", type(exc).__name__)  # noqa: TRY400
        _signal_cancel(cancel_lock, cancel_holder)
        job_queue.put(None)


def _isolate_stdio() -> tuple[BinaryIO, BinaryIO]:
    """Move protocol pipes to private fds and point fd 1 to stderr, fd 0 to devnull."""
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    os.dup2(2, 1)
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)
    sys.stdout = sys.stderr
    return os.fdopen(proto_in_fd, "rb"), os.fdopen(proto_out_fd, "wb")


def _init_engine(engine_name: str) -> tuple[Any | None, int]:
    """Create the configured engine or return an exit code on failure."""
    model_error_cls = getattr(_engines, "ModelError", None)
    try:
        return create_engine(engine_name), 0
    except Exception as exc:
        if model_error_cls is not None and isinstance(exc, model_error_cls):
            logger.error("child_model_error type=%s", type(exc).__name__)  # noqa: TRY400
            return None, MODEL_ERROR_EXIT_CODE
        logger.error("child_engine_init_failed type=%s", type(exc).__name__)  # noqa: TRY400
        return None, 1


def main(argv: list[str] | None = None) -> int:
    """Run the engine child process loop."""
    stdin, stdout = _isolate_stdio()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    _set_parent_death_signal()
    _raise_oom_score_adj()

    args = sys.argv[1:] if argv is None else argv
    engine_name = args[0] if args else os.environ.get("WORKER_ENGINE", "fixture")

    engine, init_code = _init_engine(engine_name)
    if engine is None:
        return init_code

    _write_message(
        stdout,
        {
            "op": "ready",
            "pid": os.getpid(),
            "name": engine.name,
            "model": engine.model,
            "tasks": list(engine.tasks),
        },
    )

    job_queue: queue.Queue[
        tuple[str, list[str], list[bytes], threading.Event] | None
    ] = queue.Queue(maxsize=1)
    cancel_lock = threading.Lock()
    cancel_holder: list[threading.Event | None] = [None]

    reader_thread = threading.Thread(
        target=_stdin_reader,
        args=(stdin, job_queue, cancel_lock, cancel_holder),
        daemon=True,
    )
    reader_thread.start()

    while True:
        item = job_queue.get()
        if item is None:
            return 0
        task, labels, images, cancelled = item
        status = "ok"
        result_scores: list[float] | None = None
        try:
            result_scores = engine.scores(task, images, labels, cancelled)
            if cancelled.is_set():
                status = "cancelled"
                result_scores = None
        except BadImageError:
            status = "bad_image"
        except UnsupportedTaskError:
            status = "unsupported"
        except Exception as exc:
            logger.error(  # noqa: TRY400
                "child_job_error type=%s loc=child.main",
                type(exc).__name__,
            )
            status = "failed"
        finally:
            with cancel_lock:
                if cancel_holder[0] is cancelled:
                    cancel_holder[0] = None

        try:
            _write_message(
                stdout,
                {"op": "result", "status": status, "scores": result_scores},
            )
        except BrokenPipeError:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
