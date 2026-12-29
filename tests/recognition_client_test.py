"""Tests for WorkerClient framing, cancellation, late/never close and error handling."""

from __future__ import annotations

import asyncio
import json
import struct
import time
from typing import Any

import pytest

from src.http_policy import Deadline
from src.recognition.backends import (
    BackendBadImage,
    BackendInvalid,
    BackendUnavailable,
    BackendUnsupported,
)
from src.recognition.service import RecognitionService
from src.recognition.worker_client import (
    MAX_FRAME_BYTES,
    WorkerClient,
    parse_address,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"test-image"


async def _start_server(handler) -> tuple[asyncio.Server, str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"tcp:127.0.0.1:{port}"


def _pack(obj: dict[str, Any]) -> bytes:
    body = json.dumps(obj).encode("utf-8")
    return struct.pack("!I", len(body)) + body


def test_parse_address_loopback_and_unix() -> None:
    """Loopback TCP and unix: addresses are accepted; non-loopback is refused."""
    assert parse_address("unix:/run/byparr-recognition/worker.sock") == (
        "unix",
        "/run/byparr-recognition/worker.sock",
        0,
    )
    assert parse_address("tcp:127.0.0.1:9123") == ("tcp", "127.0.0.1", 9123)
    assert parse_address("tcp:[::1]:9123") == ("tcp", "::1", 9123)

    for bad in (
        "tcp:192.168.1.10:9123",
        "tcp:0.0.0.0:9123",
        "tcp:localhost:9123",
        "http://127.0.0.1:9123",
        "unix:",
        "tcp:127.0.0.1:0",
    ):
        with pytest.raises(ValueError):
            parse_address(bad)


@pytest.mark.asyncio
async def test_half_close_on_timeout_and_408_does_not_wait() -> None:
    """Acceptance 4: half-close on timeout; caller gets timeout promptly; slot held until worker closes."""
    saw_eof = asyncio.Event()
    allow_worker_close = asyncio.Event()

    async def slow_worker(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            frame = json.loads((await reader.readexactly(length)).decode("utf-8"))
            for size in frame.get("images", []):
                await reader.readexactly(size)
            # Wait for client half-close (EOF)
            rest = await asyncio.wait_for(reader.read(), timeout=2.0)
            if rest == b"":
                saw_eof.set()
            await asyncio.wait_for(allow_worker_close.wait(), timeout=2.0)
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(slow_worker)
    client = WorkerClient(address, cancel_grace=2.0)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(0.15))
        elapsed = time.monotonic() - started
        assert elapsed < 0.8, f"Timed out too slowly: {elapsed:.2f}s"

        await asyncio.wait_for(saw_eof.wait(), timeout=1.0)
        assert client.active_cleanup is not None
        assert not client.unhealthy

        allow_worker_close.set()
        await asyncio.wait_for(client.active_cleanup, timeout=1.0)
        assert not client.unhealthy
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_worker_never_closes_marks_unavailable_until_fresh_probe() -> None:
    """Acceptance 4: worker that never closes -> unavailable until a fresh probe answers ok."""
    never_close_gate = asyncio.Event()
    probe_count = 0

    async def worker_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal probe_count
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            frame = json.loads((await reader.readexactly(length)).decode("utf-8"))
            if frame["op"] == "probe":
                probe_count += 1
                writer.write(
                    _pack(
                        {
                            "v": 1,
                            "status": "ok",
                            "name": "w",
                            "model": "m1",
                            "tasks": ["classify"],
                        }
                    )
                )
                await writer.drain()
                return
            for size in frame.get("images", []):
                await reader.readexactly(size)
            # Never close until test teardown
            await asyncio.wait_for(never_close_gate.wait(), timeout=5.0)
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(worker_handler)
    client = WorkerClient(address, cancel_grace=0.15)
    service = RecognitionService(client)
    try:
        # Warm probe cache
        status1 = await service.probe_status()
        assert status1["state"] == "ready"
        assert probe_count == 1

        # Trigger timeout; worker never closes -> cancel_grace expires -> unhealthy
        with pytest.raises(TimeoutError):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(0.1))
        assert client.active_cleanup is not None
        await asyncio.wait_for(client.active_cleanup, timeout=1.0)
        assert client.unhealthy

        # Next recognize is rejected immediately as unavailable
        with pytest.raises(BackendUnavailable):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(1.0))

        # Fresh probe (not cached!) clears unhealthy and returns ready
        status2 = await service.probe_status()
        assert probe_count == 2
        assert status2["state"] == "ready"
        assert not client.unhealthy
    finally:
        never_close_gate.set()
        await service.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_reply", "expected_exc"),
    [
        (b"\x00\x00", BackendInvalid),  # partial length
        (struct.pack("!I", MAX_FRAME_BYTES + 1), BackendInvalid),  # oversized frame
        (_pack({"v": 2, "status": "ok", "name": "w", "model": "m", "scores": [0.9]}), BackendInvalid),  # wrong version
        (_pack({"v": 1, "status": "busy"}), BackendUnavailable),
        (_pack({"v": 1, "status": "starting"}), BackendUnavailable),
        (_pack({"v": 1, "status": "bad_image"}), BackendBadImage),
        (_pack({"v": 1, "status": "unsupported"}), BackendUnsupported),
        (_pack({"v": 1, "status": "failed"}), BackendInvalid),
    ],
)
async def test_worker_protocol_edge_cases(
    raw_reply: bytes, expected_exc: type[Exception]
) -> None:
    """Acceptance 4: partial/oversized frame, wrong version, busy, starting, bad_image, unsupported, failed."""

    async def responder(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            frame = json.loads((await reader.readexactly(length)).decode("utf-8"))
            for size in frame.get("images", []):
                await reader.readexactly(size)
            writer.write(raw_reply)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(responder)
    client = WorkerClient(address)
    try:
        with pytest.raises(expected_exc):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(2.0))
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_worker_vanishes_between_probe_and_job() -> None:
    """Acceptance 4: worker answers probe ok, then stops before job -> BackendUnavailable (503)."""

    async def ok_probe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            await reader.readexactly(length)
            writer.write(
                _pack({"v": 1, "status": "ok", "name": "w", "model": "m", "tasks": ["classify"]})
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(ok_probe)
    client = WorkerClient(address)
    try:
        probe = await client.probe(budget=1.0)
        assert probe.state == "ready"

        server.close()
        await server.wait_closed()

        with pytest.raises(BackendUnavailable):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(1.0))
    finally:
        await client.close()
