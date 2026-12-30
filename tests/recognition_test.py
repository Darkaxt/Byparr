"""End-to-end tests for the visual recognition contract, mock backend and endpoint."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.errors import install
from src.recognition.api import build_router
from src.recognition.backends import (
    BackendResult,
    BackendUnsupported,
    create_backend,
)
from src.recognition.contracts import (
    MAX_IMAGE_BYTES,
    MAX_RECOGNIZE_BODY_BYTES,
    decide,
)
from src.recognition.mock import MockBackend, image_key
from src.recognition.service import RecognitionService
from src.recognition.worker_client import WorkerClient

PNG_A = b"\x89PNG\r\n\x1a\n" + b"img-a-payload"
PNG_B = b"\x89PNG\r\n\x1a\n" + b"img-b-payload"
JPEG_A = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
WEBP_A = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-payload"
BAD_SIG = b"GIF89a\x01\x00\x01\x00"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _make_app(service: RecognitionService) -> FastAPI:
    app = FastAPI()
    install(app)
    app.include_router(build_router(service))
    return app


class _FakeWorker:
    """Minimal loopback TCP worker speaking version-1 recognition frames."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self._server: asyncio.Server | None = None
        self.address = ""

    async def __aenter__(self) -> _FakeWorker:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.address = f"tcp:127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.close()
            await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            (length,) = struct.unpack("!I", raw_len)
            frame = json.loads(
                (await asyncio.wait_for(reader.readexactly(length), timeout=2.0)).decode(
                    "utf-8"
                )
            )
            images: list[bytes] = []
            for size in frame.get("images", []):
                images.append(
                    await asyncio.wait_for(reader.readexactly(size), timeout=2.0)
                )
            reply = await self._handler(frame, images, reader, writer)
            if reply is not None:
                body = json.dumps(reply).encode("utf-8")
                writer.write(struct.pack("!I", len(body)) + body)
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with pytest.MonkeyPatch.context():
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                except Exception:
                    pass


def test_decide_thresholds_exact_and_validation() -> None:
    """R2.6: thresholds count as met when equal; invalid scores raise ValueError."""
    # Classify: exact minScore and exact minMargin
    exact = decide("classify", [0.6, 0.5], 2, min_score=0.6, min_margin=0.1)
    assert exact.outcome == "recognized"
    assert exact.matches == [0]
    assert exact.reason is None

    # Classify: just below minScore
    low = decide("classify", [0.59, 0.1], 2, min_score=0.6, min_margin=0.1)
    assert low.outcome == "uncertain"
    assert low.matches == []
    assert low.reason == "low_score"

    # Classify: meets minScore but below minMargin
    tight = decide("classify", [0.8, 0.71], 2, min_score=0.6, min_margin=0.1)
    assert tight.outcome == "uncertain"
    assert tight.matches == []
    assert tight.reason == "small_margin"

    # Label scores need not sum to 1
    non_unit = decide("classify", [0.95, 0.8], 2, min_score=0.6, min_margin=0.1)
    assert non_unit.outcome == "recognized"
    assert non_unit.matches == [0]

    # Similarity: exact minScore matches; none is uncertain
    sim_ok = decide("similarity", [0.6, 0.59, 0.9], 3, min_score=0.6)
    assert sim_ok.outcome == "recognized"
    assert sim_ok.matches == [0, 2]
    assert sim_ok.reason is None

    sim_low = decide("similarity", [0.59, 0.1], 2, min_score=0.6)
    assert sim_low.outcome == "uncertain"
    assert sim_low.matches == []
    assert sim_low.reason == "low_score"

    # Invalid scores
    for bad in ([0.5], [float("nan"), 0.1], [float("inf"), 0.1], [-0.1, 0.5], [1.1, 0.5], [True, 0.5]):
        with pytest.raises((TypeError, ValueError)):
            decide("classify", bad, 2)


def test_r25_and_r27_through_mock(caplog: pytest.LogCaptureFixture) -> None:
    """Acceptance 1 & 6: all R2.5 outcomes, R2.7 statuses, no secret leakage in logs."""
    secret_label = "secret-label-token-xyz"
    table = {
        hashlib.sha256(PNG_A).hexdigest(): {"scores": [0.85, 0.2]},
        hashlib.sha256(JPEG_A).hexdigest(): {"scores": [0.7, 0.65]},
        hashlib.sha256(WEBP_A).hexdigest(): {"error": "unreadable"},
        image_key([PNG_A, PNG_B]): {"scores": [0.6]},
        image_key([PNG_B, PNG_A]): {"error": "malformed", "scores": [1.5]},
    }
    backend = MockBackend(table=table)
    service = RecognitionService(backend, queue_limit=1)
    client = TestClient(_make_app(service))

    with caplog.at_level(logging.DEBUG):
        # 1. recognized (classify) - reason must be absent
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(PNG_A), "labels": [secret_label, "other"]},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["outcome"] == "recognized"
        assert body["scores"] == [0.85, 0.2]
        assert body["matches"] == [0]
        assert "reason" not in body
        assert body["backend"] == "mock"
        assert body["model"] == "mock-v1"
        assert isinstance(body["elapsedMs"], int)

        # 2. uncertain (small_margin)
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(JPEG_A), "labels": ["a", "b"]},
        )
        assert r.status_code == 200
        assert r.json()["outcome"] == "uncertain"
        assert r.json()["matches"] == []
        assert r.json()["reason"] == "small_margin"

        # 3. uncertain (low_score - unknown image defaults to 0.0)
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(PNG_B), "labels": ["a", "b"]},
        )
        assert r.status_code == 200
        assert r.json()["outcome"] == "uncertain"
        assert r.json()["scores"] == [0.0, 0.0]
        assert r.json()["reason"] == "low_score"

        # 4. recognized (similarity, exact minScore=0.6)
        r = client.post(
            "/v1/recognize",
            json={"task": "similarity", "image": _b64(PNG_A), "candidates": [_b64(PNG_B)]},
        )
        assert r.status_code == 200
        assert r.json()["outcome"] == "recognized"
        assert r.json()["matches"] == [0]
        assert "reason" not in r.json()

        # 5. unsupported (format)
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(BAD_SIG), "labels": ["a", "b"]},
        )
        assert r.status_code == 200
        assert r.json()["outcome"] == "unsupported"
        assert r.json()["scores"] is None
        assert r.json()["matches"] == []
        assert r.json()["reason"] == "format"

        # 6. unsupported (task)
        limited_service = RecognitionService(
            MockBackend(tasks=frozenset({"classify"})), queue_limit=1
        )
        limited_client = TestClient(_make_app(limited_service))
        r = limited_client.post(
            "/v1/recognize",
            json={"task": "similarity", "image": _b64(PNG_A), "candidates": [_b64(PNG_B)]},
        )
        assert r.status_code == 200
        assert r.json()["outcome"] == "unsupported"
        assert r.json()["scores"] is None
        assert r.json()["reason"] == "task"

        # 7. 422 unreadable image from backend
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(WEBP_A), "labels": ["a", "b"]},
        )
        assert r.status_code == 422

        # 8. 502 malformed scores from backend
        r = client.post(
            "/v1/recognize",
            json={"task": "similarity", "image": _b64(PNG_B), "candidates": [_b64(PNG_A)]},
        )
        assert r.status_code == 502

        # 9. 422 validation errors never quote input
        bad_input = "not-base64-SECRET-VALUE-999!!!"
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": bad_input, "labels": ["a", "b"]},
        )
        assert r.status_code == 422
        assert bad_input not in r.text

        # Unknown field -> 422
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"], "extra": 1},
        )
        assert r.status_code == 422

        # 413 decoded image > 2 MiB
        big_png = b"\x89PNG\r\n\x1a\n" + (b"x" * MAX_IMAGE_BYTES)
        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(big_png), "labels": ["a", "b"]},
        )
        assert r.status_code == 413

        # 503 unavailable backend
        unavail_service = RecognitionService(MockBackend(state="unavailable"))
        unavail_client = TestClient(_make_app(unavail_service))
        r = unavail_client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]},
        )
        assert r.status_code == 503

    # Acceptance 6: logs contain no image, label, score or address
    log_text = caplog.text
    assert secret_label not in log_text
    assert _b64(PNG_A) not in log_text
    assert "0.85" not in log_text


@pytest.mark.asyncio
async def test_r25_and_r27_through_fake_worker() -> None:
    """Acceptance 1: same contract verified through WorkerClient + fake TCP worker."""

    async def handler(frame: dict[str, Any], images: list[bytes], _r, _w):
        if frame["op"] == "probe":
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "tasks": ["classify", "similarity"]}
        if images[0] == WEBP_A:
            return {"v": 1, "status": "bad_image"}
        if images[0] == PNG_B:
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [0.9, 0.85]}
        return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [0.9, 0.1]}

    async with _FakeWorker(handler) as worker:
        client_backend = WorkerClient(worker.address)
        service = RecognitionService(client_backend, queue_limit=1)
        app = _make_app(service)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post(
                "/v1/recognize",
                json={"task": "classify", "image": _b64(PNG_A), "labels": ["cat", "dog"]},
            )
            assert r.status_code == 200
            assert r.json()["outcome"] == "recognized"
            assert r.json()["backend"] == "fake"

            r = await client.post(
                "/v1/recognize",
                json={"task": "classify", "image": _b64(PNG_B), "labels": ["cat", "dog"]},
            )
            assert r.status_code == 200
            assert r.json()["outcome"] == "uncertain"
            assert r.json()["reason"] == "small_margin"

            r = await client.post(
                "/v1/recognize",
                json={"task": "classify", "image": _b64(WEBP_A), "labels": ["cat", "dog"]},
            )
            assert r.status_code == 422

        await service.close()


@pytest.mark.asyncio
async def test_timeout_header_and_refused_reads_no_body() -> None:
    """Acceptance 2: X-Timeout-Ms validation, queue timeout, mid-upload timeout, no body read on refusal."""
    backend = MockBackend(
        table={hashlib.sha256(PNG_A).hexdigest(): {"delay": 5.0, "scores": [0.9, 0.1]}}
    )
    service = RecognitionService(backend, queue_limit=0)
    app = _make_app(service)

    # 1. Invalid X-Timeout-Ms reads no body
    receive_calls = 0

    async def counting_receive():
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"{}", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/recognize",
        "headers": [(b"x-timeout-ms", b"500")],
        "query_string": b"",
    }
    await asyncio.wait_for(app(scope, counting_receive, send), timeout=2.0)
    assert sent[0]["status"] == 422
    assert receive_calls == 0

    # 2. Refused by queue full (503) reads no body
    # Hold the single slot
    gate = asyncio.Event()
    started = asyncio.Event()

    class _BlockingBackend(MockBackend):
        async def recognize(self, task, images, labels, deadline):
            started.set()
            await gate.wait()
            return await super().recognize(task, images, labels, deadline)

    blocking_service = RecognitionService(_BlockingBackend(), queue_limit=0)
    blocking_app = _make_app(blocking_service)

    payload = json.dumps(
        {"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]}
    ).encode("utf-8")

    req1_sent = False

    async def req1_receive():
        nonlocal req1_sent
        if not req1_sent:
            req1_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    sent1: list[dict[str, Any]] = []
    t1 = asyncio.create_task(
        blocking_app(
            {"type": "http", "method": "POST", "path": "/v1/recognize", "headers": [], "query_string": b""},
            req1_receive,
            lambda m: asyncio.sleep(0, result=sent1.append(m)),
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

    receive_calls = 0
    sent2: list[dict[str, Any]] = []
    await asyncio.wait_for(
        blocking_app(
            {"type": "http", "method": "POST", "path": "/v1/recognize", "headers": [], "query_string": b""},
            counting_receive,
            lambda m: asyncio.sleep(0, result=sent2.append(m)),
        ),
        timeout=2.0,
    )
    assert sent2[0]["status"] == 503
    assert receive_calls == 0

    # 3. Short timeout in mid-upload -> 408
    gate.set()
    await asyncio.wait_for(t1, timeout=2.0)

    chunk_sent = False

    async def stalled_upload_receive():
        nonlocal chunk_sent
        if not chunk_sent:
            chunk_sent = True
            return {"type": "http.request", "body": b'{"task":', "more_body": True}
        await asyncio.sleep(10.0)
        return {"type": "http.request", "body": b"", "more_body": False}

    sent3: list[dict[str, Any]] = []
    await asyncio.wait_for(
        blocking_app(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/recognize",
                "headers": [(b"x-timeout-ms", b"1000")],
                "query_string": b"",
            },
            stalled_upload_receive,
            lambda m: asyncio.sleep(0, result=sent3.append(m)),
        ),
        timeout=3.0,
    )
    assert sent3[0]["status"] == 408
    assert blocking_service.admission.active == 0


@pytest.mark.asyncio
async def test_caller_disconnect_releases_slot() -> None:
    """Acceptance 3: caller leaves while queued, in mid-upload and while running; slot is free after."""
    started = asyncio.Event()
    release = asyncio.Event()

    class _ControllableBackend(MockBackend):
        async def recognize(self, task, images, labels, deadline):
            started.set()
            await release.wait()
            return await super().recognize(task, images, labels, deadline)

    service = RecognitionService(_ControllableBackend(), queue_limit=2)
    app = _make_app(service)
    payload = json.dumps(
        {"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]}
    ).encode("utf-8")

    # 1. Disconnect while running
    body_sent = False
    disconnect_now = asyncio.Event()

    async def running_disconnect_receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect_now.wait()
        return {"type": "http.disconnect"}

    sent_run: list[dict[str, Any]] = []
    t_run = asyncio.create_task(
        app(
            {"type": "http", "method": "POST", "path": "/v1/recognize", "headers": [], "query_string": b""},
            running_disconnect_receive,
            lambda m: asyncio.sleep(0, result=sent_run.append(m)),
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert service.admission.active == 1

    # 2. Queue a second request and cancel it while queued
    async def queued_receive():
        return {"type": "http.disconnect"}

    sent_q: list[dict[str, Any]] = []
    t_q = asyncio.create_task(
        app(
            {"type": "http", "method": "POST", "path": "/v1/recognize", "headers": [], "query_string": b""},
            queued_receive,
            lambda m: asyncio.sleep(0, result=sent_q.append(m)),
        )
    )
    await asyncio.sleep(0.05)
    assert service.admission.waiting == 1
    t_q.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_q, timeout=2.0)
    assert service.admission.waiting == 0

    # Now disconnect the running request
    disconnect_now.set()
    await asyncio.wait_for(t_run, timeout=2.0)
    assert sent_run[0]["status"] == 499
    assert service.admission.active == 0

    # 3. Disconnect in mid-upload
    first_chunk = False

    async def mid_upload_disconnect():
        nonlocal first_chunk
        if not first_chunk:
            first_chunk = True
            return {"type": "http.request", "body": b'{"task":', "more_body": True}
        return {"type": "http.disconnect"}

    sent_mid: list[dict[str, Any]] = []
    await asyncio.wait_for(
        app(
            {"type": "http", "method": "POST", "path": "/v1/recognize", "headers": [], "query_string": b""},
            mid_upload_disconnect,
            lambda m: asyncio.sleep(0, result=sent_mid.append(m)),
        ),
        timeout=2.0,
    )
    assert sent_mid[0]["status"] == 499
    assert service.admission.active == 0

    # 4. Next request succeeds
    release.set()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]},
        )
        assert r.status_code == 200
        assert service.admission.active == 0


def test_when_off_no_route_no_import_and_baseline_unchanged() -> None:
    """Acceptance 5: with RECOGNITION_BACKEND=off, no route, no import, OpenAPI & /ready match baseline."""
    script = (
        "import json, sys; "
        "from fastapi.testclient import TestClient; "
        "import main; "
        "assert 'src.recognition' not in sys.modules, 'src.recognition was imported'; "
        "c = TestClient(main.app); "
        "assert c.post('/v1/recognize', json={}).status_code == 404; "
        "ready = c.get('/ready').json(); "
        "assert 'recognition' not in ready; "
        "openapi = c.get('/openapi.json').json(); "
        "assert '/v1/recognize' not in openapi['paths']; "
        "print(json.dumps({'openapi': openapi, 'ready': ready}, sort_keys=True))"
    )
    env = {**os.environ, "RECOGNITION_BACKEND": "off"}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env=env,
    )
    current = json.loads(proc.stdout)
    baseline_env = os.environ.get("BYPARR_OFF_BASELINE")
    if baseline_env and Path(baseline_env).exists():
        baseline = json.loads(Path(baseline_env).read_text(encoding="utf-8"))
        current["openapi"]["info"]["version"] = "NORM"
        baseline["openapi"]["info"]["version"] = "NORM"
        current["ready"]["version"] = "NORM"
        baseline["ready"]["version"] = "NORM"
        assert current["openapi"] == baseline["openapi"]
        assert current["ready"] == baseline["ready"]


def test_mock_backend_from_file(tmp_path: Path) -> None:
    """Mock table can be loaded from RECOGNITION_MOCK JSON file."""
    table_file = tmp_path / "mock.json"
    table_file.write_text(
        json.dumps({hashlib.sha256(PNG_A).hexdigest(): {"scores": [0.9, 0.1]}}),
        encoding="utf-8",
    )
    backend = create_backend("mock", mock_path=str(table_file))
    assert backend is not None
    service = RecognitionService(backend)
    client = TestClient(_make_app(service))
    r = client.post(
        "/v1/recognize",
        json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]},
    )
    assert r.status_code == 200
    assert r.json()["outcome"] == "recognized"
    assert MAX_RECOGNIZE_BODY_BYTES < 8 * 1024 * 1024


def test_malformed_json_and_secret_redaction() -> None:
    """Items 6, 7, 8: deep JSON, huge int, unicode superscript timeout, and no secret in 422s."""
    service = RecognitionService(MockBackend())
    client = TestClient(_make_app(service))

    # Item 8: unicode digit and huge digit string -> 422, never 500
    from src.recognition.contracts import ContractError, parse_timeout_ms

    with pytest.raises(ContractError) as exc_info:
        parse_timeout_ms("²")
    assert exc_info.value.status_code == 422

    for bad_timeout in ("9" * 5000, "-1", "1000.5"):
        r = client.post(
            "/v1/recognize",
            headers={"X-Timeout-Ms": bad_timeout},
            json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]},
        )
        assert r.status_code == 422

    # Item 6: deep nesting (RecursionError) and >4300-digit int (ValueError) -> 422
    deep = "[" * 2000 + "]" * 2000
    r = client.post("/v1/recognize", content=deep.encode("utf-8"))
    assert r.status_code == 422

    huge_int = '{"task":"classify","minScore":' + ("9" * 5000) + "}"
    r = client.post("/v1/recognize", content=huge_int.encode("utf-8"))
    assert r.status_code == 422

    # Item 7: secret in any invalid field must never appear in 422 response
    secret = "TOP-SECRET-VALUE-42"
    cases = [
        {"task": secret, "image": _b64(PNG_A), "labels": ["a", "b"]},
        {"task": "classify", "image": _b64(PNG_A), "labels": [secret * 10, "b"]},
        {"task": "classify", "image": _b64(PNG_A), "labels": [secret, secret]},
        {"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"], "minScore": secret},
        {"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"], secret: 1},
    ]
    for body in cases:
        r = client.post("/v1/recognize", json=body)
        assert r.status_code == 422
        assert secret not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["mock", "worker"])
async def test_full_r25_and_r27_matrix_both_backends(mode: str) -> None:
    """Item 9: full R2.5 and R2.7 matrix (408, 413, 422, 499, 502, 503) over mock and worker."""
    slow_started = asyncio.Event()
    slow_release = asyncio.Event()

    async def worker_handler(frame: dict[str, Any], images: list[bytes], reader, _writer):
        if frame["op"] == "probe":
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "tasks": ["classify", "similarity"]}
        img = images[0]
        if img == PNG_A and frame["task"] == "classify":
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [0.85, 0.2]}
        if img == PNG_A and frame["task"] == "similarity":
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [0.6]}
        if img == JPEG_A:
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [0.7, 0.65]}
        if img == WEBP_A:
            return {"v": 1, "status": "bad_image"}
        if img == PNG_B and frame["labels"] == ["slow", "b"]:
            slow_started.set()
            await asyncio.wait_for(reader.read(), timeout=3.0)
            return None
        if img == PNG_B and frame["labels"] == ["bad", "b"]:
            return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [1.5, 0.0]}
        if img == PNG_B and frame["labels"] == ["busy", "b"]:
            return {"v": 1, "status": "busy"}
        return {"v": 1, "status": "ok", "name": "fake", "model": "f1", "scores": [0.0, 0.0]}

    class _SlowMock(MockBackend):
        async def recognize(self, task, images, labels, deadline):
            if images[0] == PNG_B and labels == ["slow", "b"]:
                slow_started.set()
                async with asyncio.timeout(deadline.require()):
                    await slow_release.wait()
            if images[0] == PNG_B and labels == ["bad", "b"]:
                return await super().recognize(task, [PNG_B, PNG_A], labels, deadline)
            if images[0] == PNG_B and labels == ["busy", "b"]:
                raise BackendUnavailable
            return await super().recognize(task, images, labels, deadline)

    from src.recognition.backends import BackendUnavailable

    worker_ctx = _FakeWorker(worker_handler) if mode == "worker" else None
    if worker_ctx is not None:
        worker = await worker_ctx.__aenter__()
        backend = WorkerClient(worker.address, cancel_grace=1.0)
    else:
        table = {
            hashlib.sha256(PNG_A).hexdigest(): {"scores": [0.85, 0.2]},
            hashlib.sha256(JPEG_A).hexdigest(): {"scores": [0.7, 0.65]},
            hashlib.sha256(WEBP_A).hexdigest(): {"error": "unreadable"},
            image_key([PNG_A, PNG_B]): {"scores": [0.6]},
            image_key([PNG_B, PNG_A]): {"error": "malformed", "scores": [1.5, 0.0]},
        }
        backend = _SlowMock(table=table)

    service = RecognitionService(backend, queue_limit=1)
    app = _make_app(service)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 200 recognized, uncertain, unsupported(format)
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]})).json()["outcome"] == "recognized"
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(JPEG_A), "labels": ["a", "b"]})).json()["reason"] == "small_margin"
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(BAD_SIG), "labels": ["a", "b"]})).json()["reason"] == "format"
            # 422 bad image, 502 malformed scores, 503 busy/unavailable, 413 too large
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(WEBP_A), "labels": ["a", "b"]})).status_code == 422
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(PNG_B), "labels": ["bad", "b"]})).status_code == 502
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(PNG_B), "labels": ["busy", "b"]})).status_code == 503
            big_png = b"\x89PNG\r\n\x1a\n" + (b"x" * MAX_IMAGE_BYTES)
            assert (await client.post("/v1/recognize", json={"task": "classify", "image": _b64(big_png), "labels": ["a", "b"]})).status_code == 413
            # 408 deadline
            r408 = await client.post(
                "/v1/recognize",
                headers={"X-Timeout-Ms": "1000"},
                json={"task": "classify", "image": _b64(PNG_B), "labels": ["slow", "b"]},
            )
            assert r408.status_code == 408
            await asyncio.wait_for(service.wait_idle(), timeout=2.0)

        # 499 caller disconnects while running -> slot free -> next request works
        slow_started.clear()
        payload = json.dumps({"task": "classify", "image": _b64(PNG_B), "labels": ["slow", "b"]}).encode("utf-8")
        sent_body = False
        disconnect_now = asyncio.Event()

        async def disconnect_receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await disconnect_now.wait()
            return {"type": "http.disconnect"}

        sent_msgs: list[dict[str, Any]] = []
        task = asyncio.create_task(
            app(
                {"type": "http", "method": "POST", "path": "/v1/recognize", "headers": [], "query_string": b""},
                disconnect_receive,
                lambda m: asyncio.sleep(0, result=sent_msgs.append(m)),
            )
        )
        await asyncio.wait_for(slow_started.wait(), timeout=2.0)
        disconnect_now.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert sent_msgs[0]["status"] == 499
        await asyncio.wait_for(service.wait_idle(), timeout=2.0)
        assert service.admission.active == 0

        # Next request works
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_next = await client.post("/v1/recognize", json={"task": "classify", "image": _b64(PNG_A), "labels": ["a", "b"]})
            assert r_next.status_code == 200
            assert r_next.json()["outcome"] == "recognized"
    finally:
        slow_release.set()
        await service.close()
        if worker_ctx is not None:
            await worker_ctx.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_cold_probe_does_not_take_the_tasks_away() -> None:
    """R2.7: a starting worker answers 503, before and after /ready asked it."""
    starting = {"v": 1, "status": "starting", "name": "", "model": "", "tasks": []}
    ready = {"v": 1, "status": "ok", "name": "fake", "model": "f1"}
    state = {"answer": starting, "probes": 0}

    async def handler(frame, images, _reader, _writer) -> dict[str, Any]:
        if frame["op"] == "probe":
            state["probes"] += 1
            return state["answer"]
        scores = [0.9] * (len(frame["labels"]) or len(images) - 1)
        return {**state["answer"], "scores": scores}

    async with _FakeWorker(handler) as worker:
        service = RecognitionService(WorkerClient(worker.address))
        transport = httpx.ASGITransport(app=_make_app(service))
        image = _b64(PNG_A)
        requests = (
            {"task": "classify", "image": image, "labels": ["a", "b"]},
            {"task": "similarity", "image": image, "candidates": [image]},
        )

        async def both() -> list[int]:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", timeout=5.0
            ) as client:
                return [
                    (await client.post("/v1/recognize", json=body)).status_code
                    for body in requests
                ]

        try:
            assert await both() == [503, 503]
            status = await asyncio.wait_for(service.probe_status(), timeout=2.0)
            assert (status["backend"], status["state"]) == ("worker", "starting")
            assert await both() == [503, 503]
            state["answer"] = ready
            assert await both() == [200, 200]
            assert state["probes"] == 1
        finally:
            await asyncio.wait_for(service.close(), timeout=2.0)


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


async def _classify_within_a_second(
    service: RecognitionService, image: str
) -> httpx.Response:
    transport = httpx.ASGITransport(app=_make_app(service))
    async with (
        asyncio.timeout(2.0),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        return await client.post(
            "/v1/recognize",
            headers={"X-Timeout-Ms": "1000"},
            json={"task": "classify", "image": image, "labels": ["a", "b"]},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("parsing", "expected"), [(0.01, 200), (0.1, 408)])
@pytest.mark.parametrize(
    "case", ["recognized", "uncertain", "format", "task", "backend unsupported"]
)
async def test_deadline_covers_parsing_for_every_outcome(
    case: str, parsing: float, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5.2: the body is complete at 950 of 1000 ms; parsing must fit in the rest."""
    clock = _Clock()
    entry = {"error": "unsupported"} if case.startswith("backend") else {"scores": [0.9, 0]}
    backend = MockBackend(
        table={} if case == "uncertain" else {hashlib.sha256(PNG_A).hexdigest(): entry},
        tasks=frozenset({"similarity"} if case == "task" else {"classify"}),
    )
    service = RecognitionService(backend, clock=clock)
    parse = service._parse_request  # noqa: SLF001

    def slow_parse(raw: bytes) -> object:
        clock.now = 0.95 + parsing
        return parse(raw)

    monkeypatch.setattr(service, "_parse_request", slow_parse)
    image = _b64(BAD_SIG if case == "format" else PNG_A)
    answer = await _classify_within_a_second(service, image)
    assert answer.status_code == expected, answer.text
    if expected == 200:  # noqa: PLR2004
        assert answer.json()["outcome"] in {case, "unsupported"}
        assert answer.json()["elapsedMs"] == 960  # noqa: PLR2004
    assert service.admission.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("late", ["scores", "unsupported", "never"])
async def test_deadline_covers_any_backend(late: str) -> None:
    """R5.2: an answer after the deadline is a 408, and no backend is waited for longer."""
    clock = _Clock()

    class LateBackend(MockBackend):
        async def recognize(self, *_args: object) -> BackendResult:
            if late == "never":
                await asyncio.sleep(3)
            clock.now += 2
            if late == "unsupported":
                raise BackendUnsupported
            return BackendResult("late", "late", [0.9, 0.1])

    service = RecognitionService(LateBackend(), clock=clock)
    answer = await _classify_within_a_second(service, _b64(PNG_A))
    assert answer.status_code == 408  # noqa: PLR2004
    assert service.admission.active == 0
