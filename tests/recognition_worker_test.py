"""Tests for the standalone recognition worker process."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from recognition_worker.engines.fixture import (
    FIXTURE_BAD_IMAGE_BYTES,
    FIXTURE_CLASSIFY_BYTES,
    FIXTURE_CRASH_BYTES,
    FIXTURE_IGNORE_CANCEL_BYTES,
    FIXTURE_MALFORMED_BYTES,
    FIXTURE_SIMILARITY_MATCH_BYTES,
    FIXTURE_SIMILARITY_MISS_BYTES,
    FIXTURE_SIMILARITY_QUERY_BYTES,
    FIXTURE_SLEEP_BYTES,
    FIXTURE_UNSUPPORTED_BYTES,
)
from recognition_worker.protocol import (
    HEADER_STRUCT,
    MAX_FRAME_BYTES,
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
    MAX_TOTAL_IMAGE_BYTES,
    ProtocolError,
    UnsupportedVersionError,
    encode_frame,
    make_response,
    parse_request,
    read_frame,
)
from recognition_worker.server import WorkerServer, parse_address

FRAMES_PATH = Path(__file__).parent / "fixtures" / "recognition" / "frames.json"
MAX_PROBE_MS = 200.0
MAX_SIGTERM_SECONDS = 5.0


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            process_query_limited_information,
            0,
            pid,
        )
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(
            handle,
            ctypes.byref(exit_code),
        )
        ctypes.windll.kernel32.CloseHandle(handle)
        still_active = 259
        return bool(ok and exit_code.value == still_active)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _open_tcp(address: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    scheme, host, port = parse_address(address)
    assert scheme == "tcp"
    return await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)


async def _send_and_read(
    address: str,
    payload: dict[str, Any],
    images: list[bytes] | None = None,
    *,
    max_seconds: float = 5.0,
) -> dict[str, Any]:
    reader, writer = await _open_tcp(address)
    try:
        writer.write(encode_frame(payload))
        if images:
            for img in images:
                writer.write(img)
        await asyncio.wait_for(writer.drain(), timeout=max_seconds)
        raw = await read_frame(reader, max_seconds=max_seconds)
        return json.loads(raw.decode("utf-8"))
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await asyncio.wait_for(writer.wait_closed(), timeout=2.0)


async def _wait_until_ready(
    address: str,
    *,
    max_seconds: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + max_seconds
    while time.monotonic() < deadline:
        resp = await _send_and_read(address, {"v": 1, "op": "probe"}, max_seconds=2.0)
        if resp["status"] == "ok":
            return resp
        await asyncio.sleep(0.05)
    raise AssertionError("not_ready")


def test_recorded_frames_byte_for_byte() -> None:
    """Recorded request and response frames match encoder and parser byte for byte."""
    recorded = json.loads(FRAMES_PATH.read_text(encoding="utf-8"))

    assert encode_frame({"v": 1, "op": "probe"}).hex() == recorded["probe_request"]
    assert (
        encode_frame(
            make_response(
                "ok",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["probe_ok_response"]
    )
    assert (
        encode_frame(
            make_response(
                "busy",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["probe_busy_response"]
    )
    assert (
        encode_frame(make_response("starting")).hex()
        == recorded["probe_starting_response"]
    )
    assert (
        encode_frame(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["cat", "dog"],
                "images": [len(FIXTURE_CLASSIFY_BYTES)],
                "deadlineMs": 5000,
            }
        ).hex()
        == recorded["classify_request"]
    )
    assert (
        encode_frame(
            make_response(
                "ok",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
                scores=[0.91, 0.09],
            )
        ).hex()
        == recorded["classify_ok_response"]
    )
    assert (
        encode_frame(
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [
                    len(FIXTURE_SIMILARITY_QUERY_BYTES),
                    len(FIXTURE_SIMILARITY_MATCH_BYTES),
                    len(FIXTURE_SIMILARITY_MISS_BYTES),
                ],
                "deadlineMs": 5000,
            }
        ).hex()
        == recorded["similarity_request"]
    )
    assert (
        encode_frame(
            make_response(
                "ok",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
                scores=[0.88, 0.12],
            )
        ).hex()
        == recorded["similarity_ok_response"]
    )
    assert (
        encode_frame(
            make_response(
                "unsupported",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["unsupported_response"]
    )
    assert (
        encode_frame(
            make_response(
                "bad_image",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["bad_image_response"]
    )
    assert (
        encode_frame(make_response("failed")).hex() == recorded["failed_response"]
    )
    assert (
        encode_frame({"v": 2, "op": "probe"}).hex()
        == recorded["wrong_version_request"]
    )

    for key in ("probe_request", "classify_request", "similarity_request"):
        raw = bytes.fromhex(recorded[key])
        (length,) = HEADER_STRUCT.unpack(raw[:4])
        assert length == len(raw) - 4
        parse_request(raw[4:])

    wrong_ver = bytes.fromhex(recorded["wrong_version_request"])
    with pytest.raises(UnsupportedVersionError):
        parse_request(wrong_ver[4:])


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        b"[]",
        json.dumps({"op": "probe"}).encode(),
        json.dumps({"v": True, "op": "probe"}).encode(),
        json.dumps({"v": 1, "op": "unknown"}).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [-1],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [0],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [1.5],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [True],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [1] * (MAX_IMAGES + 1),
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [MAX_IMAGE_BYTES + 1],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [MAX_IMAGE_BYTES, MAX_IMAGE_BYTES, 1],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [10],
                "deadlineMs": 0,
            }
        ).encode(),
    ],
)
def test_parse_request_rejects_invalid_inputs(payload: bytes) -> None:
    """Invalid frames and out-of-bounds lengths fail validation before allocation."""
    assert MAX_TOTAL_IMAGE_BYTES == 4 * 1024 * 1024
    with pytest.raises(ProtocolError):
        parse_request(payload)


def test_parse_address_loopback_only() -> None:
    """TCP addresses must be loopback; non-loopback is rejected."""
    assert parse_address("tcp:127.0.0.1:0") == ("tcp", "127.0.0.1", 0)
    assert parse_address("unix:/run/byparr-recognition/w.sock") == (
        "unix",
        "/run/byparr-recognition/w.sock",
        0,
    )
    with pytest.raises(ValueError, match="loopback_required"):
        parse_address("tcp:0.0.0.0:9000")


@pytest.mark.asyncio
async def test_tasks_statuses_and_malformed_passthrough() -> None:
    """Both tasks, all fixture statuses, and malformed score passthrough work."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture")
    await server.start()
    try:
        addr = server.bound_address
        probe = await _wait_until_ready(addr)
        assert probe["status"] == "ok"
        assert probe["name"] == "fixture"
        assert probe["model"] == "fixture-v1"
        assert probe["tasks"] == ["classify", "similarity"]

        classify = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["cat", "dog"],
                "images": [len(FIXTURE_CLASSIFY_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_CLASSIFY_BYTES],
        )
        assert classify["status"] == "ok"
        assert classify["scores"] == [0.91, 0.09]

        similarity = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [
                    len(FIXTURE_SIMILARITY_QUERY_BYTES),
                    len(FIXTURE_SIMILARITY_MATCH_BYTES),
                    len(FIXTURE_SIMILARITY_MISS_BYTES),
                ],
                "deadlineMs": 5000,
            },
            [
                FIXTURE_SIMILARITY_QUERY_BYTES,
                FIXTURE_SIMILARITY_MATCH_BYTES,
                FIXTURE_SIMILARITY_MISS_BYTES,
            ],
        )
        assert similarity["status"] == "ok"
        assert similarity["scores"] == [0.88, 0.12]

        bad = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_BAD_IMAGE_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_BAD_IMAGE_BYTES],
        )
        assert bad["status"] == "bad_image"

        unsup = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_UNSUPPORTED_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_UNSUPPORTED_BYTES],
        )
        assert unsup["status"] == "unsupported"

        malformed = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_MALFORMED_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_MALFORMED_BYTES],
        )
        assert malformed["status"] == "ok"
        assert malformed["scores"] == [1.5, -0.5]

        wrong_ver = await _send_and_read(addr, {"v": 2, "op": "probe"})
        assert wrong_ver["status"] == "failed"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_limits_and_timeouts() -> None:
    """Oversized header, partial frame, and slow images are closed cleanly."""
    server = WorkerServer(
        "tcp:127.0.0.1:0",
        "fixture",
        frame_timeout=0.3,
        images_timeout=0.3,
    )
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)

        reader, writer = await _open_tcp(addr)
        try:
            writer.write(HEADER_STRUCT.pack(MAX_FRAME_BYTES + 1))
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            assert await asyncio.wait_for(reader.read(16), timeout=2.0) == b""
        finally:
            writer.close()

        reader, writer = await _open_tcp(addr)
        try:
            writer.write(HEADER_STRUCT.pack(20) + b"{")
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            assert await asyncio.wait_for(reader.read(16), timeout=2.0) == b""
        finally:
            writer.close()

        reader, writer = await _open_tcp(addr)
        try:
            writer.write(
                encode_frame(
                    {
                        "v": 1,
                        "op": "recognize",
                        "task": "classify",
                        "labels": ["a", "b"],
                        "images": [100],
                        "deadlineMs": 5000,
                    }
                )
            )
            writer.write(b"12345")
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            assert await asyncio.wait_for(reader.read(16), timeout=2.0) == b""
        finally:
            writer.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_fifth_connection_rejected() -> None:
    """A fifth concurrent connection is closed immediately."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture", frame_timeout=1.0)
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)

        held = [await _open_tcp(addr) for _ in range(4)]
        try:
            await asyncio.sleep(0.05)
            r5, w5 = await _open_tcp(addr)
            try:
                w5.write(encode_frame({"v": 1, "op": "probe"}))
                with contextlib.suppress(OSError):
                    await asyncio.wait_for(w5.drain(), timeout=1.0)
                assert await asyncio.wait_for(r5.read(16), timeout=2.0) == b""
            finally:
                w5.close()
        finally:
            for _, w in held:
                w.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_probe_fast_while_busy_and_cooperative_cancel() -> None:
    """Probe answers within 200 ms while a job blocks; half-close cancels cleanly."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture")
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)
        first_pid = server.child_pid
        assert first_pid is not None

        reader, writer = await _open_tcp(addr)
        try:
            writer.write(
                encode_frame(
                    {
                        "v": 1,
                        "op": "recognize",
                        "task": "classify",
                        "labels": ["a", "b"],
                        "images": [len(FIXTURE_SLEEP_BYTES)],
                        "deadlineMs": 5000,
                    }
                )
            )
            writer.write(FIXTURE_SLEEP_BYTES)
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            await asyncio.sleep(0.1)

            t0 = time.monotonic()
            probe = await _send_and_read(addr, {"v": 1, "op": "probe"}, max_seconds=1.0)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            assert probe["status"] == "busy"
            assert elapsed_ms < MAX_PROBE_MS

            busy_resp = await _send_and_read(
                addr,
                {
                    "v": 1,
                    "op": "recognize",
                    "task": "classify",
                    "labels": ["a", "b"],
                    "images": [len(FIXTURE_CLASSIFY_BYTES)],
                    "deadlineMs": 5000,
                },
                [FIXTURE_CLASSIFY_BYTES],
                max_seconds=1.0,
            )
            assert busy_resp["status"] == "busy"

            writer.write_eof()
            assert await asyncio.wait_for(reader.read(16), timeout=2.0) == b""
        finally:
            writer.close()

        assert server.child_pid == first_pid
        after = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["cat", "dog"],
                "images": [len(FIXTURE_CLASSIFY_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_CLASSIFY_BYTES],
            max_seconds=2.0,
        )
        assert after["status"] == "ok"
        assert after["scores"] == [0.91, 0.09]
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_ignore_cancel_killed_and_replaced_by_pid() -> None:
    """An engine that ignores cancel is killed after grace and replaced before next job."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture", cancel_grace=0.5)
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)
        old_pid = server.child_pid
        assert old_pid is not None

        reader, writer = await _open_tcp(addr)
        try:
            writer.write(
                encode_frame(
                    {
                        "v": 1,
                        "op": "recognize",
                        "task": "classify",
                        "labels": ["a", "b"],
                        "images": [len(FIXTURE_IGNORE_CANCEL_BYTES)],
                        "deadlineMs": 5000,
                    }
                )
            )
            writer.write(FIXTURE_IGNORE_CANCEL_BYTES)
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            await asyncio.sleep(0.1)

            writer.write_eof()
            assert await asyncio.wait_for(reader.read(16), timeout=3.0) == b""
        finally:
            writer.close()

        assert not _pid_exists(old_pid)

        await _wait_until_ready(addr, max_seconds=10.0)
        new_pid = server.child_pid
        assert new_pid is not None
        assert new_pid != old_pid

        resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["cat", "dog"],
                "images": [len(FIXTURE_CLASSIFY_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_CLASSIFY_BYTES],
            max_seconds=2.0,
        )
        assert resp["status"] == "ok"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_deadline_and_crash_recovery() -> None:
    """Deadline kills stuck child; crash returns failed and restarts child."""
    server = WorkerServer(
        "tcp:127.0.0.1:0",
        "fixture",
        cancel_grace=0.3,
        initial_backoff=0.1,
    )
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)
        pid_before_deadline = server.child_pid
        assert pid_before_deadline is not None

        reader, writer = await _open_tcp(addr)
        try:
            writer.write(
                encode_frame(
                    {
                        "v": 1,
                        "op": "recognize",
                        "task": "classify",
                        "labels": ["a", "b"],
                        "images": [len(FIXTURE_IGNORE_CANCEL_BYTES)],
                        "deadlineMs": 200,
                    }
                )
            )
            writer.write(FIXTURE_IGNORE_CANCEL_BYTES)
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            assert await asyncio.wait_for(reader.read(16), timeout=3.0) == b""
        finally:
            writer.close()

        assert not _pid_exists(pid_before_deadline)
        await _wait_until_ready(addr, max_seconds=10.0)
        pid_before_crash = server.child_pid
        assert pid_before_crash is not None
        assert pid_before_crash != pid_before_deadline

        crash_resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_CRASH_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_CRASH_BYTES],
            max_seconds=5.0,
        )
        assert crash_resp["status"] == "failed"
        assert not _pid_exists(pid_before_crash)

        await _wait_until_ready(addr, max_seconds=10.0)
        assert server.child_pid is not None
        assert server.child_pid != pid_before_crash
    finally:
        await server.stop()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Unix sockets and SIGTERM lifecycle tests run in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_stale_socket_and_sigterm(tmp_path: Path) -> None:
    """Stale Unix socket is replaced; live socket is not; SIGTERM exits within 5 s."""
    sock_path = tmp_path / "worker.sock"

    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(sock_path))
    stale.close()
    assert sock_path.exists()

    env = dict(os.environ)
    env["WORKER_ADDRESS"] = f"unix:{sock_path}"
    env["WORKER_ENGINE"] = "fixture"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "recognition_worker",
        env=env,
    )
    try:
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(sock_path)),
                    timeout=1.0,
                )
                writer.write(encode_frame({"v": 1, "op": "probe"}))
                await writer.drain()
                raw = await read_frame(reader, max_seconds=1.0)
                writer.close()
                await writer.wait_closed()
                if json.loads(raw.decode("utf-8"))["status"] == "ok":
                    ready = True
                    break
            except OSError:
                await asyncio.sleep(0.05)
        assert ready

        second = WorkerServer(f"unix:{sock_path}", "fixture")
        with pytest.raises(RuntimeError, match="socket_in_use"):
            await second.start()

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), timeout=MAX_SIGTERM_SECONDS)
        assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
        assert not sock_path.exists()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
