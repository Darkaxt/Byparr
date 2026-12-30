"""Tests for WorkerClient framing, cancellation, late/never close and error handling."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from src.errors import install
from src.http_policy import Deadline
from src.recognition.api import build_router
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
    probe_status_val = "ok"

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
                            "status": probe_status_val,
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

        # While worker probe says busy, recognize() self-probes and raises BackendUnavailable
        probe_status_val = "busy"
        with pytest.raises(BackendUnavailable):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(1.0))
        assert probe_count == 2
        assert client.unhealthy

        # Fresh probe returning ok clears unhealthy and returns ready
        probe_status_val = "ok"
        status2 = await service.probe_status()
        assert probe_count == 3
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
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(5.0))
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_worker_never_reads_4mib_and_probe_never_hangs() -> None:
    """Item 1: worker accepts and never reads 4 MiB; 408 on time, slot free after grace, close() fast."""
    hold = asyncio.Event()

    async def silent_acceptor(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            await asyncio.wait_for(hold.wait(), timeout=5.0)
        finally:
            writer.transport.abort()

    server, address = await _start_server(silent_acceptor)
    client = WorkerClient(address, cancel_grace=0.2)
    try:
        big_img = b"\x89PNG\r\n\x1a\n" + (b"a" * (2 * 1024 * 1024 - 8))
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await client.recognize("similarity", [big_img, big_img], [], Deadline(0.15))
        assert time.monotonic() - started < 0.8

        assert client.active_cleanup is not None
        await asyncio.wait_for(client.active_cleanup, timeout=1.0)
        assert client.unhealthy

        # Probe against silent peer also returns unavailable within budget
        p_start = time.monotonic()
        probe = await client.probe(budget=0.15)
        assert probe.state == "unavailable"
        assert time.monotonic() - p_start < 0.8

        c_start = time.monotonic()
        await asyncio.wait_for(client.close(), timeout=0.5)
        assert time.monotonic() - c_start < 0.5
    finally:
        hold.set()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_empty_eof_vs_deadline_race_vs_reset() -> None:
    """Item 3: empty EOF early -> 503, empty EOF at deadlineMs -> 408, reset -> 503."""
    mode = "early_eof"

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            frame = json.loads((await reader.readexactly(length)).decode("utf-8"))
            for size in frame.get("images", []):
                await reader.readexactly(size)
            if mode == "deadline_eof":
                await asyncio.sleep(frame["deadlineMs"] / 1000.0)
                writer.close()
                await writer.wait_closed()
            elif mode == "reset":
                writer.transport.abort()
            else:
                writer.close()
                await writer.wait_closed()
        except Exception:
            writer.transport.abort()

    server, address = await _start_server(handler)
    client = WorkerClient(address)
    try:
        mode = "early_eof"
        with pytest.raises(BackendUnavailable):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(2.0))

        mode = "deadline_eof"
        with pytest.raises(TimeoutError):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(0.15))

        mode = "reset"
        with pytest.raises(BackendUnavailable):
            await client.recognize("classify", [PNG], ["a", "b"], Deadline(2.0))
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_unhealthy_recognize_self_probes_and_recovers() -> None:
    """Item 4: when unhealthy, recognize() runs a fresh probe itself and proceeds if ok."""
    probe_calls = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal probe_calls
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            frame = json.loads((await reader.readexactly(length)).decode("utf-8"))
            if frame["op"] == "probe":
                probe_calls += 1
                writer.write(_pack({"v": 1, "status": "ok", "name": "w", "model": "m", "tasks": ["classify"]}))
            else:
                for size in frame.get("images", []):
                    await reader.readexactly(size)
                writer.write(_pack({"v": 1, "status": "ok", "name": "w", "model": "m", "scores": [0.9, 0.1]}))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(handler)
    client = WorkerClient(address)
    try:
        client._unhealthy = True  # noqa: SLF001
        res = await client.recognize("classify", [PNG], ["a", "b"], Deadline(2.0))
        assert probe_calls == 1
        assert not client.unhealthy
        assert res.scores == [0.9, 0.1]
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_probe_status_single_flight_and_unhealthy_caching() -> None:
    """Item 5: concurrent /ready calls share one probe; cancelling one waiter doesn't cancel it."""
    probe_calls = 0
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal probe_calls
        try:
            probe_calls += 1
            probe_started.set()
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            await reader.readexactly(length)
            await asyncio.wait_for(release_probe.wait(), timeout=2.0)
            writer.write(_pack({"v": 1, "status": "ok", "name": "w", "model": "m", "tasks": ["classify"]}))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(handler)
    client = WorkerClient(address)
    service = RecognitionService(client)
    try:
        t1 = asyncio.create_task(service.probe_status())
        t2 = asyncio.create_task(service.probe_status())
        await asyncio.wait_for(probe_started.wait(), timeout=2.0)
        # Cancel first waiter; second waiter must still get the result
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        release_probe.set()
        res = await asyncio.wait_for(t2, timeout=2.0)
        assert res["state"] == "ready"
        assert probe_calls == 1
    finally:
        await service.close()
        server.close()
        await server.wait_closed()


OK_REPLY = {"v": 1, "status": "ok", "name": "w", "model": "m", "scores": [0.9, 0.1]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrong",
    [
        {"v": True},
        {"v": 1.0},
        {"status": ["leak-7f3a"]},
        {"status": {"leak-7f3a": 1}},
        {"status": None},
        {"status": 7},
        {"scores": [10**400, 0.1]},
        {"scores": [float("nan"), 0.1]},
        {"scores": ["leak-7f3a", 0.1]},
        {"scores": [True, 0.1]},
        {"scores": [0.9]},
        {"name": 7},
        {"name": "leak-7f3a\ud800"},
        {"model": "leak-7f3a\ud800"},
    ],
    ids=[
        "version-true",
        "version-float",
        "status-array",
        "status-object",
        "status-missing",
        "status-number",
        "score-huge",
        "score-nan",
        "score-string",
        "score-true",
        "score-count",
        "name-number",
        "name-surrogate",
        "model-surrogate",
    ],
)
async def test_malformed_answer_is_502(
    wrong: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Whatever nonsense the worker answers: 502, a free slot and a silent log."""
    reply = {k: v for k, v in {**OK_REPLY, **wrong}.items() if v is not None}

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            (length,) = struct.unpack("!I", await reader.readexactly(4))
            frame = json.loads(await reader.readexactly(length))
            for size in frame["images"]:
                await reader.readexactly(size)
            writer.write(_pack(reply))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(handler)
    service = RecognitionService(WorkerClient(address), queue_limit=0)
    app = FastAPI()
    install(app)
    app.include_router(build_router(service))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    body = {
        "task": "classify",
        "image": base64.b64encode(PNG).decode("ascii"),
        "labels": ["a", "b"],
    }
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            with caplog.at_level(logging.DEBUG):
                answer = await http.post("/v1/recognize", json=body)
            assert (answer.status_code, answer.json()) == (
                502,
                {"detail": "Recognition backend returned an invalid response"},
            )
            assert service.admission.active == 0
            for leak in ("leak-7f3a", "ud800", "0" * 50):
                assert leak not in caplog.text

            reply = OK_REPLY
            answer = await http.post("/v1/recognize", json=body)
            assert (answer.status_code, answer.json()["outcome"]) == (200, "recognized")
    finally:
        await service.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"v": True}, ("unavailable", "worker", "unknown")),
        ({"v": 1.0}, ("unavailable", "worker", "unknown")),
        ({"name": "w\ud800", "model": "m\udfff"}, ("ready", "worker", "unknown")),
    ],
    ids=["version-true", "version-float", "surrogates"],
)
async def test_probe_refuses_nonsense(
    answer: dict[str, Any], expected: tuple[str, str, str]
) -> None:
    """A wrong version is no ready worker; unusable names must not break /ready."""

    async def handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            (length,) = struct.unpack("!I", await reader.readexactly(4))
            await reader.readexactly(length)
            writer.write(_pack({**OK_REPLY, **answer}))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, address = await _start_server(handler)
    client = WorkerClient(address)
    try:
        probe = await client.probe()
        assert (probe.state, probe.name, probe.model) == expected
    finally:
        await client.close()
        server.close()
        await server.wait_closed()
