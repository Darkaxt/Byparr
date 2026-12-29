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
    FIXTURE_NOISY_STDOUT_BYTES,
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


def _linux_pid_exists(pid: int) -> bool:
    try:
        status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return False
    for line in status_text.splitlines():
        if line.startswith("State:"):
            return not line.split()[1].startswith("Z")
    return True


def _win32_pid_exists(pid: int) -> bool:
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


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _win32_pid_exists(pid)
    if sys.platform == "linux":
        return _linux_pid_exists(pid)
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
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [10],
                "deadlineMs": 60_001,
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


@pytest.mark.asyncio
async def test_noisy_stdout_engine_does_not_corrupt_pipe() -> None:
    """An engine that prints and writes to fd 1 does not corrupt the protocol pipe."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture")
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)

        resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_NOISY_STDOUT_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_NOISY_STDOUT_BYTES],
        )
        assert resp["status"] == "ok"
        assert resp["scores"] == [0.75, 0.25]
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_bad_json_frames_do_not_leak_connection_slots() -> None:
    """Six deeply nested and six huge-integer frames do not exhaust the 4-slot cap."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture")
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)

        nested = (b"[" * 2000) + (b"]" * 2000)
        huge_int = b'{"v":1,"op":"probe","x":' + (b"9" * 5000) + b"}"

        for raw_body in (*([nested] * 6), *([huge_int] * 6)):
            reader, writer = await _open_tcp(addr)
            try:
                writer.write(HEADER_STRUCT.pack(len(raw_body)) + raw_body)
                await asyncio.wait_for(writer.drain(), timeout=2.0)
                assert await asyncio.wait_for(reader.read(16), timeout=2.0) == b""
            finally:
                writer.close()

        probe = await _send_and_read(addr, {"v": 1, "op": "probe"}, max_seconds=2.0)
        assert probe["status"] == "ok"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_blocked_stdin_child_ends_on_deadline_and_half_close() -> None:
    """A child that stops reading stdin is killed on deadline and half-close."""
    stub_code = (
        "import json, os, struct, sys, time; "
        "b = json.dumps({'op':'ready','pid':os.getpid(),'name':'stub',"
        "'model':'stub','tasks':['classify']}).encode(); "
        "sys.stdout.buffer.write(struct.pack('>I', len(b)) + b); "
        "sys.stdout.buffer.flush(); "
        "time.sleep(30)"
    )
    large_image = b"x" * (512 * 1024)
    server = WorkerServer(
        "tcp:127.0.0.1:0",
        "fixture",
        cancel_grace=0.3,
        child_command=[sys.executable, "-c", stub_code],
    )
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)

        # 1. Deadline ends a blocked stdin write and kills the child.
        pid1 = server.child_pid
        assert pid1 is not None
        reader, writer = await _open_tcp(addr)
        try:
            writer.write(
                encode_frame(
                    {
                        "v": 1,
                        "op": "recognize",
                        "task": "classify",
                        "labels": ["a", "b"],
                        "images": [len(large_image)],
                        "deadlineMs": 200,
                    }
                )
            )
            writer.write(large_image)
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            assert await asyncio.wait_for(reader.read(16), timeout=3.0) == b""
        finally:
            writer.close()
        assert not _pid_exists(pid1)

        # 2. Half-close ends a blocked stdin write and kills the child.
        await _wait_until_ready(addr, max_seconds=10.0)
        pid2 = server.child_pid
        assert pid2 is not None
        assert pid2 != pid1
        reader, writer = await _open_tcp(addr)
        try:
            writer.write(
                encode_frame(
                    {
                        "v": 1,
                        "op": "recognize",
                        "task": "classify",
                        "labels": ["a", "b"],
                        "images": [len(large_image)],
                        "deadlineMs": 5000,
                    }
                )
            )
            writer.write(large_image)
            await asyncio.wait_for(writer.drain(), timeout=2.0)
            await asyncio.sleep(0.05)
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(16), timeout=3.0) == b""
        finally:
            writer.close()
        assert not _pid_exists(pid2)

        await _wait_until_ready(addr, max_seconds=10.0)
        assert server.child_pid is not None
        assert server.child_pid != pid2
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_corrupt_child_reply_kills_child_and_recovers() -> None:
    """A child returning a malformed pipe message is killed, returns failed, and restarts."""
    bad_child = (
        "import json, os, struct, sys; "
        "b = json.dumps({'op':'ready','pid':os.getpid(),'name':'stub',"
        "'model':'stub','tasks':['classify']}).encode(); "
        "sys.stdout.buffer.write(struct.pack('>I', len(b)) + b); "
        "sys.stdout.buffer.flush(); "
        "hdr = sys.stdin.buffer.read(4); "
        "n = struct.unpack('>I', hdr)[0]; "
        "sys.stdin.buffer.read(n); "
        "bad = json.dumps({'op':'result','status':'bogus','scores':'nope'}).encode(); "
        "sys.stdout.buffer.write(struct.pack('>I', len(bad)) + bad); "
        "sys.stdout.buffer.flush()"
    )
    server = WorkerServer(
        "tcp:127.0.0.1:0",
        "fixture",
        initial_backoff=0.1,
        child_command=[sys.executable, "-c", bad_child],
    )
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)
        old_pid = server.child_pid
        assert old_pid is not None

        resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [4],
                "deadlineMs": 5000,
            },
            [b"abcd"],
            max_seconds=5.0,
        )
        assert resp["status"] == "failed"
        assert not _pid_exists(old_pid)

        await _wait_until_ready(addr, max_seconds=10.0)
        assert server.child_pid is not None
        assert server.child_pid != old_pid
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_stop_during_ignore_cancel_job_and_during_start() -> None:
    """stop() kills stuck child during a job and kills a child being spawned, under 5 s."""
    # 1. Stop during a running job that ignores cancellation.
    server = WorkerServer("tcp:127.0.0.1:0", "fixture", cancel_grace=0.4)
    await server.start()
    addr = server.bound_address
    await _wait_until_ready(addr)
    child_pid = server.child_pid
    assert child_pid is not None

    _reader, writer = await _open_tcp(addr)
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

        t0 = time.monotonic()
        await asyncio.wait_for(server.stop(), timeout=MAX_SIGTERM_SECONDS)
        assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
        assert not _pid_exists(child_pid)
    finally:
        writer.close()

    # 2. Stop while child is still starting.
    slow_start = "import time; time.sleep(30)"
    server2 = WorkerServer(
        "tcp:127.0.0.1:0",
        "fixture",
        child_command=[sys.executable, "-c", slow_start],
    )
    await server2.start()
    await asyncio.sleep(0.15)
    t0 = time.monotonic()
    await asyncio.wait_for(server2.stop(), timeout=MAX_SIGTERM_SECONDS)
    assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
    assert server2.child_pid is None


@pytest.mark.asyncio
async def test_idle_child_death_restarts_automatically() -> None:
    """A child that dies while idle is restarted by the watcher without a probe."""
    server = WorkerServer("tcp:127.0.0.1:0", "fixture", initial_backoff=0.1)
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr)
        old_pid = server.child_pid
        assert old_pid is not None

        # Kill the idle child directly.
        if sys.platform == "win32":
            os.kill(old_pid, signal.SIGTERM)
        else:
            os.kill(old_pid, signal.SIGKILL)

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if server.child_pid is not None and server.child_pid != old_pid:
                break
            await asyncio.sleep(0.05)
        assert server.child_pid is not None
        assert server.child_pid != old_pid
    finally:
        await server.stop()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Unix socket backlog test runs in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_full_backlog_and_regular_file_not_removed(tmp_path: Path) -> None:
    """Regular file and live Unix socket with full backlog are not removed."""
    reg_file = tmp_path / "not-a-socket"
    reg_file.write_text("keep", encoding="utf-8")
    with pytest.raises(RuntimeError, match="path_not_socket"):
        await WorkerServer(f"unix:{reg_file}", "fixture").start()
    assert reg_file.exists()

    busy_sock_path = tmp_path / "backlog.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(busy_sock_path))
    listener.listen(1)
    fillers: list[socket.socket] = []
    try:
        for _ in range(16):
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(0.0)
            with contextlib.suppress(BlockingIOError, OSError):
                cli.connect(str(busy_sock_path))
            fillers.append(cli)
        with pytest.raises(RuntimeError, match="socket_in_use"):
            await WorkerServer(f"unix:{busy_sock_path}", "fixture").start()
        assert busy_sock_path.exists()
    finally:
        for cli in fillers:
            cli.close()
        listener.close()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="SIGTERM lifecycle test runs in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_sigterm_during_ignore_cancel_job(tmp_path: Path) -> None:
    """SIGTERM during a stuck job exits within 5 s and removes the socket."""
    sock_path = tmp_path / "sigterm.sock"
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
        while time.monotonic() < deadline:
            try:
                r, w = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(sock_path)),
                    timeout=1.0,
                )
                w.write(encode_frame({"v": 1, "op": "probe"}))
                await w.drain()
                raw = await read_frame(r, max_seconds=1.0)
                w.close()
                await w.wait_closed()
                if json.loads(raw.decode("utf-8"))["status"] == "ok":
                    break
            except OSError:
                await asyncio.sleep(0.05)

        _r_job, w_job = await asyncio.wait_for(
            asyncio.open_unix_connection(str(sock_path)),
            timeout=2.0,
        )
        w_job.write(
            encode_frame(
                {
                    "v": 1,
                    "op": "recognize",
                    "task": "classify",
                    "labels": ["a", "b"],
                    "images": [len(FIXTURE_IGNORE_CANCEL_BYTES)],
                    "deadlineMs": 30000,
                }
            )
        )
        w_job.write(FIXTURE_IGNORE_CANCEL_BYTES)
        await w_job.drain()
        await asyncio.sleep(0.1)

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), timeout=MAX_SIGTERM_SECONDS)
        assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
        assert not sock_path.exists()
        w_job.close()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="SIGKILL PDEATHSIG test runs in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_sigkill_kills_child(tmp_path: Path) -> None:
    """SIGKILL of the main process kills the child within 2 s."""
    sock_kill = tmp_path / "sigkill.sock"
    env = dict(os.environ)
    env["WORKER_ADDRESS"] = f"unix:{sock_kill}"
    env["WORKER_ENGINE"] = "fixture"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "recognition_worker",
        env=env,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stderr is not None
        child_pid = 0
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and child_pid == 0:
            line = await asyncio.wait_for(proc.stderr.readline(), timeout=2.0)
            text = line.decode("utf-8", errors="ignore")
            if "child_ready pid=" in text:
                child_pid = int(text.split("child_ready pid=")[1].split()[0])
        assert child_pid > 0

        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline and _pid_exists(child_pid):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        assert not _pid_exists(child_pid)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.asyncio
async def test_child_exit_3_stops_worker_within_5s(tmp_path: Path) -> None:
    """Child exit code 3 (ModelError) ends the worker with code 3 within 5 s."""
    addr = (
        f"unix:{tmp_path / 'exit3.sock'}"
        if sys.platform == "linux"
        else "tcp:127.0.0.1:0"
    )
    server = WorkerServer(
        addr,
        "fixture",
        child_command=[sys.executable, "-c", "import sys; sys.exit(3)"],
    )
    t0 = time.monotonic()
    await server.start()
    try:
        await asyncio.wait_for(server.serve_forever(), timeout=MAX_SIGTERM_SECONDS)
    finally:
        await server.stop()
    expected_exit_code = 3
    assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
    assert server.exit_code == expected_exit_code
    if sys.platform == "linux":
        assert not (tmp_path / "exit3.sock").exists()


@pytest.mark.asyncio
async def test_child_exit_1_restarts_with_growing_backoff() -> None:
    """Child exit code 1 keeps restarting with a growing backoff instead of exiting."""
    initial_backoff = 0.05
    server = WorkerServer(
        "tcp:127.0.0.1:0",
        "fixture",
        initial_backoff=initial_backoff,
        max_backoff=0.4,
        child_command=[sys.executable, "-c", "import sys; sys.exit(1)"],
    )
    await server.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and server._backoff <= initial_backoff:  # noqa: ASYNC110, SLF001
            await asyncio.sleep(0.05)
        assert server.exit_code == 0
        assert server._backoff > initial_backoff  # noqa: SLF001
    finally:
        await server.stop()


def _has_bounded_cgroup_memory(max_bytes: int = 2 * 1024 * 1024 * 1024) -> bool:
    """Return True only on Linux when cgroup memory.max is a finite limit <= max_bytes."""
    if sys.platform != "linux":
        return False
    try:
        raw = Path("/sys/fs/cgroup/memory.max").read_text(encoding="utf-8").strip()
        limit = int(raw)
    except (OSError, ValueError):
        return False
    return 0 < limit <= max_bytes


@pytest.mark.skipif(
    not _has_bounded_cgroup_memory(),
    reason="OOM killer test requires Linux cgroup memory.max <= 2 GiB",
)
@pytest.mark.asyncio
async def test_linux_oom_kills_child_supervisor_survives() -> None:
    """Unbounded allocation kills only the child; supervisor answers probes and recovers."""
    from recognition_worker.engines.fixture import FIXTURE_OOM_BYTES  # noqa: PLC0415

    server = WorkerServer("tcp:127.0.0.1:0", "fixture", initial_backoff=0.1)
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr, max_seconds=10.0)
        old_pid = server.child_pid
        assert old_pid is not None

        oom_resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_OOM_BYTES)],
                "deadlineMs": 30000,
            },
            [FIXTURE_OOM_BYTES],
            max_seconds=30.0,
        )
        assert oom_resp["status"] == "failed"
        assert not _pid_exists(old_pid)

        probe = await _send_and_read(addr, {"v": 1, "op": "probe"}, max_seconds=2.0)
        assert probe["status"] in {"starting", "ok"}

        await _wait_until_ready(addr, max_seconds=10.0)
        assert server.child_pid is not None
        assert server.child_pid != old_pid

        ok_resp = await _send_and_read(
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
            max_seconds=5.0,
        )
        assert ok_resp["status"] == "ok"
        assert ok_resp["scores"] == [0.91, 0.09]
    finally:
        await server.stop()
