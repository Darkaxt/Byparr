"""Real-process SIGTERM shutdown fixture with an active and queued browser request."""

# ruff: noqa: D103, ANN002, PLR2004, T201, S603, TRY003 - standalone fixture conventions.

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_ready(port: int, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/ready"
    while time.monotonic() < deadline:
        with (
            contextlib.suppress(OSError, ValueError),
            urllib.request.urlopen(url, timeout=2) as reply,
        ):
            return json.load(reply)
        time.sleep(0.1)
    message = f"Service on port {port} did not become ready within {timeout}s"
    raise AssertionError(message)


def firefox_pids() -> list[int]:
    """List any surviving Firefox processes from /proc (Linux container)."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    found: list[int] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
            if "firefox" in comm.lower():
                found.append(int(entry.name))
    return found


def start_service(port: int, grace_seconds: int = 2) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env.update(
        {
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "LOG_LEVEL": "INFO",
            "SHUTDOWN_GRACE_SECONDS": str(grace_seconds),
        }
    )
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--serve"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def post_v1(port: int, payload: dict) -> tuple[int | None, str]:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as reply:  # noqa: S310
            return reply.status, reply.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", errors="replace")
    except OSError as error:
        return None, repr(error)


def test_idle_shutdown() -> None:
    port = free_port()
    proc = start_service(port, grace_seconds=2)
    try:
        wait_ready(port)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=5)
        elapsed = time.monotonic() - started
        assert code == 0, f"Idle SIGTERM exited with {code}"
        assert elapsed <= 2.0, f"Idle SIGTERM took {elapsed:.2f}s (> 2.0s)"
        print(f"PASS idle SIGTERM exited in {elapsed:.2f}s with code 0")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def make_fixture_server(
    slow_hit: threading.Event, release_slow: threading.Event, queued_hits: list[str]
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/slow":
                slow_hit.set()
                release_slow.wait(30)
                data = b"<html><body>slow done</body></html>"
            else:
                queued_hits.append(self.path)
                data = b"<html><body>queued</body></html>"
            with contextlib.suppress(OSError):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server, worker, f"http://127.0.0.1:{server.server_port}"


def test_active_and_queued_shutdown() -> None:
    slow_hit = threading.Event()
    release_slow = threading.Event()
    queued_hits: list[str] = []
    server, worker, base = make_fixture_server(slow_hit, release_slow, queued_hits)
    port = free_port()
    proc = start_service(port, grace_seconds=2)
    active_result: list[tuple[int | None, str]] = []
    queued_result: list[tuple[int | None, str]] = []

    try:
        wait_ready(port)

        t_active = threading.Thread(
            target=lambda: active_result.append(
                post_v1(
                    port,
                    {
                        "url": base + "/slow",
                        "transport": "browser",
                        "maxTimeout": 60000,
                    },
                )
            ),
            daemon=True,
        )
        t_active.start()
        assert slow_hit.wait(30), "Active browser request never reached /slow"

        t_queued = threading.Thread(
            target=lambda: queued_result.append(
                post_v1(
                    port,
                    {
                        "url": base + "/queued",
                        "transport": "browser",
                        "maxTimeout": 60000,
                    },
                )
            ),
            daemon=True,
        )
        t_queued.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            status = wait_ready(port, timeout=2.0)
            if status["browser"]["queued"] == 1:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Second request did not appear in browser queue")

        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=30)
        elapsed = time.monotonic() - started

        release_slow.set()
        t_queued.join(timeout=5)
        t_active.join(timeout=5)

        output = proc.stdout.read() if proc.stdout else ""
        assert code == 0, f"Busy SIGTERM exited with {code}\n{output}"
        assert elapsed >= 1.5, f"Exited too early ({elapsed:.2f}s); grace period skipped"
        assert elapsed < 25.0, f"Shutdown took {elapsed:.2f}s"
        assert not queued_hits, f"Queued request started a browser: {queued_hits}"
        assert queued_result, "Queued request did not return"
        assert queued_result[0][0] == 503, (
            f"Expected 503 for queued request, got {queued_result}"
        )
        survivors = firefox_pids()
        assert not survivors, f"Firefox processes survived shutdown: {survivors}"
        print(
            f"PASS busy+queued SIGTERM exited in {elapsed:.2f}s, "
            "queued got 503, 0 firefox processes left"
        )
    finally:
        release_slow.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def test_disconnect_cancels_active_browser_for_successor() -> None:
    """Real-browser R1.3: disconnecting client frees browser for successor."""
    slow_hit = threading.Event()
    release_slow = threading.Event()
    queued_hits: list[str] = []
    server, worker, base = make_fixture_server(slow_hit, release_slow, queued_hits)
    port = free_port()
    proc = start_service(port, grace_seconds=2)

    try:
        wait_ready(port)
        # Open raw HTTP socket for the first request so we can drop it cleanly.
        payload = json.dumps(
            {"url": base + "/slow", "transport": "browser", "maxTimeout": 60000}
        ).encode()
        raw = socket.create_connection(("127.0.0.1", port), timeout=5)
        raw.sendall(
            (
                f"POST /v1 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode()
            + payload
        )
        assert slow_hit.wait(30), "First browser request never reached /slow"

        next_result: list[tuple[int | None, str]] = []
        t_next = threading.Thread(
            target=lambda: next_result.append(
                post_v1(
                    port,
                    {"url": base + "/next", "transport": "browser", "maxTimeout": 30000},
                )
            ),
            daemon=True,
        )
        t_next.start()

        # Drop the first caller's socket while Firefox is still waiting on /slow.
        raw.close()
        t_next.join(timeout=30)
        assert next_result, "Successor did not return after caller disconnect"
        assert next_result[0][0] == 200, (
            f"Successor did not succeed after caller disconnect: {next_result}"
        )
        assert "/next" in queued_hits
        print("PASS real-browser disconnect cancelled active request for successor")
    finally:
        release_slow.set()
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=10)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def serve() -> None:
    """Run the real service under the offline browser launcher."""
    sys.path.insert(0, str(ROOT))
    from main import run_server  # noqa: PLC0415
    from tools.offline_browser import offline_browser  # noqa: PLC0415

    binary = Path(os.environ["BYPARR_OFFLINE_BINARY"])
    true_headless = os.environ.get("BYPARR_OFFLINE_TRUE_HEADLESS") == "1"
    with offline_browser(binary, true_headless=true_headless):
        run_server()


if __name__ == "__main__":
    if "--serve" in sys.argv:
        serve()
    else:
        test_idle_shutdown()
        test_active_and_queued_shutdown()
        test_disconnect_cancels_active_browser_for_successor()
