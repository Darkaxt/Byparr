"""End-to-end tests: real Byparr service against real recognition_worker process."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from recognition_worker.engines.fixture import (
    FIXTURE_BAD_IMAGE_BYTES,
    FIXTURE_CLASSIFY_BYTES,
    FIXTURE_CRASH_BYTES,
    FIXTURE_IGNORE_CANCEL_BYTES,
    FIXTURE_LOW_SCORE_BYTES,
    FIXTURE_MALFORMED_BYTES,
    FIXTURE_SIMILARITY_MATCH_BYTES,
    FIXTURE_SIMILARITY_MISS_BYTES,
    FIXTURE_SIMILARITY_QUERY_BYTES,
    FIXTURE_SLEEP_BYTES,
    FIXTURE_SMALL_MARGIN_BYTES,
    FIXTURE_UNSUPPORTED_BYTES,
)
from src.recognition.worker_client import WorkerClient

_HTTP_OK = 200
_HTTP_TIMEOUT = 408
_HTTP_UNPROCESSABLE = 422
_HTTP_BAD_GATEWAY = 502
_HTTP_UNAVAILABLE = 503
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_TIMEOUT_408_BUDGET = 1.5
_DISCONNECT_RECOVERY_BUDGET = 2.5
_SIGTERM_QUEUE_BUDGET = 2.0
_PROBE_CACHE_WAIT = 10.2
_KILL_FAST_BUDGET = 5.0
_PRIVATE_LABEL = "e2e-private-label-99"
_BAD_SIG = b"GIF89a\x01\x00\x01\x00"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _worker_address(tmp_path: Path) -> str:
    if sys.platform == "win32":
        return f"tcp:127.0.0.1:{_free_port()}"
    return f"unix:{tmp_path / 'worker.sock'}"


class _ManagedProcess:
    """Subprocess writing combined output to a file, always cleaned up on stop."""

    def __init__(self, args: list[str], env: dict[str, str], log_path: Path) -> None:
        self.log_path = log_path
        self._file = log_path.open("wb")
        self.proc = subprocess.Popen(  # noqa: S603
            args,
            env=env,
            stdout=self._file,
            stderr=subprocess.STDOUT,
        )

    def kill_now(self) -> None:
        """Terminate the process immediately (SIGKILL on POSIX, TerminateProcess on Windows)."""
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5.0)

    def stop(self) -> None:
        """Stop the process cleanly if still running and close its log file."""
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5.0)
        finally:
            self._file.close()


def _wait_ready(
    base_url: str,
    *,
    expected_state: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_data: dict[str, Any] = {}
    with httpx.Client(timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = client.get(f"{base_url}/ready")
                if resp.status_code == _HTTP_OK:
                    last_data = resp.json()
                    rec = last_data.get("recognition")
                    if isinstance(rec, dict) and (
                        expected_state is None or rec.get("state") == expected_state
                    ):
                        return last_data
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
    msg = f"Service did not reach expected state {expected_state!r}; last={last_data!r}"
    raise AssertionError(msg)


@dataclass
class _E2EStack:
    base_url: str
    port: int
    worker_address: str
    service: _ManagedProcess
    worker: _ManagedProcess
    pre_worker_ready: dict[str, Any]
    tmp_path: Path
    ready_cached_at: float
    log_counter: int = 0

    def start_worker(self) -> _ManagedProcess:
        self.log_counter += 1
        env = {
            **os.environ,
            "WORKER_ADDRESS": self.worker_address,
            "WORKER_ENGINE": "fixture",
        }
        self.worker = _ManagedProcess(
            [sys.executable, "-m", "recognition_worker"],
            env,
            self.tmp_path / f"worker-{self.log_counter}.log",
        )
        return self.worker


@pytest.fixture(scope="module")
def e2e_stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_E2EStack]:
    """Start one real Byparr service and one real recognition_worker for the module."""
    tmp_path = tmp_path_factory.mktemp("recognition_e2e")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    worker_addr = _worker_address(tmp_path)

    service_env = {
        **os.environ,
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "RECOGNITION_BACKEND": "worker",
        "RECOGNITION_ADDRESS": worker_addr,
        "RECOGNITION_QUEUE": "2",
    }
    service = _ManagedProcess(
        [sys.executable, "main.py"],
        service_env,
        tmp_path / "service.log",
    )
    worker: _ManagedProcess | None = None
    try:
        pre_ready = _wait_ready(base_url, timeout=20.0)
        worker_env = {
            **os.environ,
            "WORKER_ADDRESS": worker_addr,
            "WORKER_ENGINE": "fixture",
        }
        worker = _ManagedProcess(
            [sys.executable, "-m", "recognition_worker"],
            worker_env,
            tmp_path / "worker-0.log",
        )
        _wait_ready(base_url, expected_state="ready", timeout=15.0)
        stack = _E2EStack(
            base_url=base_url,
            port=port,
            worker_address=worker_addr,
            service=service,
            worker=worker,
            pre_worker_ready=pre_ready,
            tmp_path=tmp_path,
            ready_cached_at=time.monotonic(),
        )
        yield stack
    finally:
        if worker is not None:
            stack_worker = locals().get("stack")
            if isinstance(stack_worker, _E2EStack):
                stack_worker.worker.stop()
            else:
                worker.stop()
        service.stop()

    # Case 10: verify no label, image base64, score or socket path in logs.
    combined_logs = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in tmp_path.glob("*.log")
    )
    forbidden_items = (
        _PRIVATE_LABEL,
        worker_addr,
        "0.91",
        "0.88",
        "0.75",
        _b64(FIXTURE_CLASSIFY_BYTES),
        _b64(FIXTURE_SIMILARITY_QUERY_BYTES),
        _b64(FIXTURE_SIMILARITY_MATCH_BYTES),
        _b64(FIXTURE_SIMILARITY_MISS_BYTES),
        _b64(FIXTURE_LOW_SCORE_BYTES),
        _b64(FIXTURE_SMALL_MARGIN_BYTES),
        _b64(FIXTURE_SLEEP_BYTES),
        _b64(FIXTURE_BAD_IMAGE_BYTES),
        _b64(FIXTURE_MALFORMED_BYTES),
    )
    for forbidden in forbidden_items:
        assert forbidden not in combined_logs


def test_e2e_contract_outcomes_and_errors(e2e_stack: _E2EStack) -> None:
    """Case 1 & 2: both tasks, all R2.5 outcomes, 422 bad image, 502 malformed, /ready states."""
    pre_rec = e2e_stack.pre_worker_ready["recognition"]
    assert pre_rec["state"] in {"unavailable", "starting"}
    assert isinstance(pre_rec["active"], int)
    assert isinstance(pre_rec["queued"], int)

    with httpx.Client(base_url=e2e_stack.base_url, timeout=10.0) as client:
        # Classify recognized
        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_CLASSIFY_BYTES),
                "labels": [_PRIVATE_LABEL, "other"],
            },
        )
        assert r.status_code == _HTTP_OK
        body = r.json()
        assert body["outcome"] == "recognized"
        assert body["matches"] == [0]
        assert "reason" not in body

        # Similarity recognized
        r = client.post(
            "/v1/recognize",
            json={
                "task": "similarity",
                "image": _b64(FIXTURE_SIMILARITY_QUERY_BYTES),
                "candidates": [
                    _b64(FIXTURE_SIMILARITY_MATCH_BYTES),
                    _b64(FIXTURE_SIMILARITY_MISS_BYTES),
                ],
            },
        )
        assert r.status_code == _HTTP_OK
        assert r.json()["outcome"] == "recognized"
        assert r.json()["matches"] == [0]

        # Uncertain: low_score and small_margin
        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_LOW_SCORE_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code == _HTTP_OK
        assert r.json()["outcome"] == "uncertain"
        assert r.json()["reason"] == "low_score"

        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_SMALL_MARGIN_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code == _HTTP_OK
        assert r.json()["outcome"] == "uncertain"
        assert r.json()["reason"] == "small_margin"

        # Unsupported: task (from worker) and format (from service)
        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_UNSUPPORTED_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code == _HTTP_OK
        assert r.json()["outcome"] == "unsupported"
        assert r.json()["scores"] is None
        assert r.json()["reason"] == "task"

        r = client.post(
            "/v1/recognize",
            json={"task": "classify", "image": _b64(_BAD_SIG), "labels": ["a", "b"]},
        )
        assert r.status_code == _HTTP_OK
        assert r.json()["outcome"] == "unsupported"
        assert r.json()["reason"] == "format"

        # 422 bad image & 502 malformed scores
        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_BAD_IMAGE_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code == _HTTP_UNPROCESSABLE

        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_MALFORMED_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code == _HTTP_BAD_GATEWAY


def test_e2e_max_payload_and_concurrent_ready(e2e_stack: _E2EStack) -> None:
    """Case 2 & 9: 2x2 MiB request works; 10 concurrent /ready during a job never fail it."""
    big_png = b"\x89PNG\r\n\x1a\n" + (b"0" * (_MAX_IMAGE_BYTES - 8))
    with httpx.Client(base_url=e2e_stack.base_url, timeout=15.0) as client:
        r = client.post(
            "/v1/recognize",
            json={
                "task": "similarity",
                "image": _b64(big_png),
                "candidates": [_b64(big_png)],
            },
        )
        assert r.status_code == _HTTP_OK

        def run_job() -> int:
            with httpx.Client(base_url=e2e_stack.base_url, timeout=15.0) as c:
                resp = c.post(
                    "/v1/recognize",
                    json={
                        "task": "classify",
                        "image": _b64(FIXTURE_SLEEP_BYTES),
                        "labels": ["a", "b"],
                    },
                )
                return resp.status_code

        def poll_ready() -> dict[str, Any]:
            with httpx.Client(base_url=e2e_stack.base_url, timeout=5.0) as c:
                return c.get("/ready").json()

        # Wait for the 10 s /ready probe cache to expire so /ready observes 'busy'.
        wait_cache = _PROBE_CACHE_WAIT - (time.monotonic() - e2e_stack.ready_cached_at)
        if wait_cache > 0:
            time.sleep(wait_cache)

        with concurrent.futures.ThreadPoolExecutor(max_workers=11) as pool:
            job_fut = pool.submit(run_job)
            time.sleep(0.4)
            ready_futs = [pool.submit(poll_ready) for _ in range(10)]
            ready_results = [f.result(timeout=5.0) for f in ready_futs]
            assert job_fut.result(timeout=15.0) == _HTTP_OK
            assert any(
                res["recognition"]["active"] == 1
                and res["recognition"]["state"] == "busy"
                for res in ready_results
            )


def test_e2e_ignore_cancel_timeout_and_self_recovery(e2e_stack: _E2EStack) -> None:
    """Case 3: ignore-cancel with X-Timeout-Ms=1000 -> 408 <= 1.5s, self-recovers without /ready."""
    with httpx.Client(base_url=e2e_stack.base_url, timeout=10.0) as client:
        started = time.monotonic()
        r = client.post(
            "/v1/recognize",
            headers={"X-Timeout-Ms": "1000"},
            json={
                "task": "classify",
                "image": _b64(FIXTURE_IGNORE_CANCEL_BYTES),
                "labels": ["a", "b"],
            },
        )
        elapsed = time.monotonic() - started
        assert r.status_code == _HTTP_TIMEOUT
        assert elapsed <= _TIMEOUT_408_BUDGET, f"408 took {elapsed:.2f}s"

        # Recover without calling /ready (worker kills child after 2s grace and restarts)
        deadline = time.monotonic() + 10.0
        recovered = False
        while time.monotonic() < deadline:
            r2 = client.post(
                "/v1/recognize",
                json={
                    "task": "classify",
                    "image": _b64(FIXTURE_CLASSIFY_BYTES),
                    "labels": ["a", "b"],
                },
            )
            if r2.status_code == _HTTP_OK and r2.json()["outcome"] == "recognized":
                recovered = True
                break
            time.sleep(0.3)
        assert recovered


def test_e2e_caller_disconnect_and_queue_overflow(e2e_stack: _E2EStack) -> None:
    """Case 4 & 7: disconnect while running/queued frees slot; overflow gets 503 before body."""
    sleep_body = json.dumps(
        {"task": "classify", "image": _b64(FIXTURE_SLEEP_BYTES), "labels": ["a", "b"]}
    ).encode("utf-8")

    # Case 4a: disconnect while running -> next normal request succeeds within 2.5 s
    with socket.create_connection(("127.0.0.1", e2e_stack.port), timeout=3.0) as sock:
        req = (
            f"POST /v1/recognize HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{e2e_stack.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(sleep_body)}\r\n\r\n"
        ).encode("ascii") + sleep_body
        sock.sendall(req)
        time.sleep(0.3)

    t0 = time.monotonic()
    with httpx.Client(base_url=e2e_stack.base_url, timeout=5.0) as client:
        r_after = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_CLASSIFY_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r_after.status_code == _HTTP_OK
        assert time.monotonic() - t0 <= _DISCONNECT_RECOVERY_BUDGET

    # Case 4b: caller leaves while queued -> does not run and does not block successor
    def send_short_sleep() -> int:
        with httpx.Client(base_url=e2e_stack.base_url, timeout=10.0) as c:
            return c.post(
                "/v1/recognize",
                headers={"X-Timeout-Ms": "1500"},
                json={
                    "task": "classify",
                    "image": _b64(FIXTURE_SLEEP_BYTES),
                    "labels": ["a", "b"],
                },
            ).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        holder = pool.submit(send_short_sleep)
        time.sleep(0.3)
        # Connect a queued caller and disconnect it immediately
        with socket.create_connection(("127.0.0.1", e2e_stack.port), timeout=3.0) as qsock:
            qreq = (
                f"POST /v1/recognize HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{e2e_stack.port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(sleep_body)}\r\n\r\n"
            ).encode("ascii") + sleep_body
            qsock.sendall(qreq)
            time.sleep(0.2)
        # Successor behind the disconnected queued caller finishes promptly
        t_succ = time.monotonic()
        with httpx.Client(base_url=e2e_stack.base_url, timeout=10.0) as client:
            r_succ = client.post(
                "/v1/recognize",
                json={
                    "task": "classify",
                    "image": _b64(FIXTURE_CLASSIFY_BYTES),
                    "labels": ["a", "b"],
                },
            )
            assert r_succ.status_code == _HTTP_OK
            assert time.monotonic() - t_succ < _KILL_FAST_BUDGET
        holder.result(timeout=5.0)

    # Case 7: 1 running + 2 queued -> 4th gets 503 before sending body
    def send_sleep() -> int:
        with httpx.Client(base_url=e2e_stack.base_url, timeout=15.0) as c:
            try:
                return c.post(
                    "/v1/recognize",
                    headers={"X-Timeout-Ms": "2000"},
                    json={
                        "task": "classify",
                        "image": _b64(FIXTURE_SLEEP_BYTES),
                        "labels": ["a", "b"],
                    },
                ).status_code
            except httpx.HTTPError:
                return 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(send_sleep) for _ in range(3)]
        time.sleep(0.5)
        with socket.create_connection(("127.0.0.1", e2e_stack.port), timeout=3.0) as sock:
            sock.settimeout(3.0)
            headers_only = (
                f"POST /v1/recognize HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{e2e_stack.port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 1048576\r\n\r\n"
            ).encode("ascii")
            sock.sendall(headers_only)
            first_line = sock.recv(256).decode("ascii", errors="replace")
            assert "503" in first_line
        for fut in futs:
            fut.result(timeout=10.0)

    # Next request works
    with httpx.Client(base_url=e2e_stack.base_url, timeout=10.0) as client:
        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_CLASSIFY_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code == _HTTP_OK


def test_e2e_engine_crash_and_worker_kill_restart(e2e_stack: _E2EStack) -> None:
    """Case 5 & 6: engine crash -> 502/503 + recovery; worker kill -> 503 fast + restart recovery."""
    with httpx.Client(base_url=e2e_stack.base_url, timeout=10.0) as client:
        # Case 6: engine crash
        r = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_CRASH_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r.status_code in {_HTTP_BAD_GATEWAY, _HTTP_UNAVAILABLE}

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            r2 = client.post(
                "/v1/recognize",
                json={
                    "task": "classify",
                    "image": _b64(FIXTURE_CLASSIFY_BYTES),
                    "labels": ["a", "b"],
                },
            )
            if r2.status_code == _HTTP_OK:
                break
            time.sleep(0.25)
        assert r2.status_code == _HTTP_OK

        # Case 5a: kill worker during a job -> 503 well before 10s deadline
        def run_sleep() -> tuple[int, float]:
            t0 = time.monotonic()
            with httpx.Client(base_url=e2e_stack.base_url, timeout=12.0) as c:
                resp = c.post(
                    "/v1/recognize",
                    headers={"X-Timeout-Ms": "10000"},
                    json={
                        "task": "classify",
                        "image": _b64(FIXTURE_SLEEP_BYTES),
                        "labels": ["a", "b"],
                    },
                )
                return resp.status_code, time.monotonic() - t0

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(run_sleep)
            time.sleep(0.4)
            e2e_stack.worker.kill_now()
            status, elapsed = fut.result(timeout=8.0)
            assert status == _HTTP_UNAVAILABLE
            assert elapsed < _KILL_FAST_BUDGET

        # Case 5b: restart worker, probe ok, kill between probe and job -> 503
        e2e_stack.start_worker()
        _wait_ready(e2e_stack.base_url, expected_state="ready", timeout=15.0)
        e2e_stack.worker.kill_now()
        r3 = client.post(
            "/v1/recognize",
            headers={"X-Timeout-Ms": "5000"},
            json={
                "task": "classify",
                "image": _b64(FIXTURE_CLASSIFY_BYTES),
                "labels": ["a", "b"],
            },
        )
        assert r3.status_code == _HTTP_UNAVAILABLE

        # Case 5c: restart worker -> service recovers without restarting service
        e2e_stack.start_worker()
        deadline = time.monotonic() + 10.0
        r4 = client.post(
            "/v1/recognize",
            json={
                "task": "classify",
                "image": _b64(FIXTURE_CLASSIFY_BYTES),
                "labels": ["a", "b"],
            },
        )
        while r4.status_code == _HTTP_UNAVAILABLE and time.monotonic() < deadline:
            time.sleep(0.25)
            r4 = client.post(
                "/v1/recognize",
                json={
                    "task": "classify",
                    "image": _b64(FIXTURE_CLASSIFY_BYTES),
                    "labels": ["a", "b"],
                },
            )
        assert r4.status_code == _HTTP_OK
        assert r4.json()["outcome"] == "recognized"


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM graceful shutdown is Linux-only")
def test_e2e_service_sigterm_linux(tmp_path: Path) -> None:
    """Case 8: SIGTERM on Linux rejects queued with 503, lets running finish, worker stays ready."""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    worker_addr = _worker_address(tmp_path)
    worker = _ManagedProcess(
        [sys.executable, "-m", "recognition_worker"],
        {**os.environ, "WORKER_ADDRESS": worker_addr, "WORKER_ENGINE": "fixture"},
        tmp_path / "worker.log",
    )
    service = _ManagedProcess(
        [sys.executable, "main.py"],
        {
            **os.environ,
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "RECOGNITION_BACKEND": "worker",
            "RECOGNITION_ADDRESS": worker_addr,
            "RECOGNITION_QUEUE": "2",
        },
        tmp_path / "service.log",
    )
    try:
        _wait_ready(base_url, expected_state="ready", timeout=15.0)

        def send_sleep() -> int:
            with httpx.Client(base_url=base_url, timeout=15.0) as c:
                return c.post(
                    "/v1/recognize",
                    json={
                        "task": "classify",
                        "image": _b64(FIXTURE_SLEEP_BYTES),
                        "labels": ["a", "b"],
                    },
                ).status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(send_sleep)
            time.sleep(0.3)
            f2 = pool.submit(send_sleep)
            time.sleep(0.3)
            t_sig = time.monotonic()
            service.proc.send_signal(signal.SIGTERM)
            assert f2.result(timeout=5.0) == _HTTP_UNAVAILABLE
            assert time.monotonic() - t_sig <= _SIGTERM_QUEUE_BUDGET
            assert f1.result(timeout=15.0) == _HTTP_OK
        exit_code = service.proc.wait(timeout=15.0)
        assert exit_code in {0, -signal.SIGTERM}
        # Worker is still ready for new work afterwards
        probe = asyncio.run(WorkerClient(worker_addr).probe(budget=2.0))
        assert probe.state == "ready"
    finally:
        service.stop()
        worker.stop()

    combined = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in (tmp_path / "service.log", tmp_path / "worker.log")
    )
    assert worker_addr not in combined
    assert _b64(FIXTURE_SLEEP_BYTES) not in combined
