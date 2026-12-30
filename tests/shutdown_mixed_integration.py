"""Real-process SIGTERM fixture with every kind of work running at once."""

# ruff: noqa: ANN002, ANN003, D102, D103, N802, PLR2004, T201 - standalone fixture conventions.

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from base64 import b64encode
from concurrent.futures import Future, ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer
from pathlib import Path

from recognition_worker.engines.fixture import (
    FIXTURE_CLASSIFY_BYTES,
    FIXTURE_SLEEP_BYTES,
)
from tests import challenge_report_integration as checks
from tests.shutdown_integration import (
    ROOT,
    browser_pids,
    free_port,
    post_v1,
    start_service,
    wait_ready,
)

ID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
KEY = "fixture-key-of-enough-length"
LEFT = {"kind": "interstitial", "state": "unresolved"}
# The assisted request started before SIGTERM, so its time is up within the grace.
# The rest of the grace is for a slow machine, which still has to close the browser.
ASSIST_SECONDS = 20
GRACE_SECONDS = 35
# What must still be running when the grace is over.
OUTLASTS_GRACE = 120
PICTURE_INTERVAL = 0.5


class Site(checks.Fixture):
    """The check pages, a page that never answers, and a record of what was asked."""

    asked: list[str]
    release: threading.Event

    def do_GET(self):
        self.asked.append(self.path)
        if self.path == "/slow":
            self.release.wait(OUTLASTS_GRACE)
        with contextlib.suppress(OSError):
            super().do_GET()


@contextlib.contextmanager
def served_site():
    """Run the pages on a port of their own."""
    Site.asked, Site.release = [], threading.Event()
    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    site.daemon_threads = True
    thread = threading.Thread(target=site.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{site.server_port}"
    finally:
        Site.release.set()
        site.shutdown()
        site.server_close()
        thread.join(5)


def processes() -> dict[int, str]:
    """List every live process that this one can see."""
    found = {}
    for entry in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            state = (entry / "stat").read_text().rpartition(")")[2].split()[0]
            if state != "Z":
                command = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
                found[int(entry.name)] = command.decode(errors="replace")
    return found


def listeners() -> set[str]:
    """List the addresses on which anything listens for TCP."""
    found = set()
    for table in ("tcp", "tcp6"):
        with contextlib.suppress(OSError):
            rows = Path("/proc/net", table).read_text().splitlines()[1:]
            found |= {row.split()[1] for row in rows if row.split()[3] == "0A"}
    return found


def leftovers(
    before: tuple[dict[int, str], set[str]],
) -> tuple[dict[int, str], set[str]]:
    """Give what is there now and was not before; what is just ending gets a moment."""
    deadline = time.monotonic() + 15
    while True:
        new = {pid: name for pid, name in processes().items() if pid not in before[0]}
        ports = listeners() - before[1]
        if not (new or ports) or time.monotonic() > deadline:
            return new, ports
        time.sleep(0.1)


def start_worker(address: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "recognition_worker"],
        cwd=ROOT,
        env=os.environ | {"WORKER_ADDRESS": address, "WORKER_ENGINE": "fixture"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def recognize(port: int, image: bytes) -> tuple[int, dict]:
    job = {
        "task": "classify",
        "image": b64encode(image).decode(),
        "labels": ["one", "two"],
    }
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/recognize", json.dumps(job).encode()
    )
    with urllib.request.urlopen(request, timeout=15) as reply:  # noqa: S310
        return reply.status, json.load(reply)


def view(port: int, path: str = "") -> int | None:
    """Read from the assist view; None means that nothing answered."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/assist/{ID}{path}", headers={"X-Assist-Key": KEY}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:  # noqa: S310
            reply.read()
            return reply.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return None


def read_picture(port: int, pool: ThreadPoolExecutor) -> Future:
    """Start reading a new picture; return once the service is at it."""
    connection = HTTPConnection("127.0.0.1", port, timeout=30)

    def status() -> int | None:
        with contextlib.closing(connection):
            try:
                reply = connection.getresponse()
                reply.read()
            except OSError, HTTPException:
                return None
            return reply.status

    connection.request("GET", f"/assist/{ID}/picture", headers={"X-Assist-Key": KEY})
    reading = pool.submit(timed, status)
    # The service takes requests in turn, so with this answer it has the other one.
    assert view(port) == 200
    return reading


def wait_until(condition, what: str, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"Never happened: {what}"
        time.sleep(0.05)


def timed(call, *args) -> tuple[object, float]:
    """Give a call's result and when it was there."""
    result = call(*args)
    return result, time.monotonic()


def start_everything(
    port: int, site: str, pool: ThreadPoolExecutor
) -> dict[str, Future]:
    """Hold the browser at a check, then start one piece of every other kind of work."""

    def ready() -> dict:
        return wait_ready(port, timeout=30)

    def browse(path: str, **options) -> Future:
        job = {"url": site + path, **options}
        return pool.submit(timed, post_v1, port, job, OUTLASTS_GRACE)

    held = browse(
        "/interstitial", maxTimeout=ASSIST_SECONDS, assistKey=KEY, requestId=ID
    )
    wait_until(lambda: held.done() or view(port) == 200, "session")
    assert not held.done(), held.result()

    # Recognition needs no browser, and leaves no slot taken.
    status, answer = recognize(port, FIXTURE_CLASSIFY_BYTES)
    assert (status, answer["outcome"], answer["matches"]) == (200, "recognized", [0])
    state = ready()
    assert state["browser"]["active"], state
    recognition = state["recognition"]
    assert (recognition["backend"], recognition["state"]) == ("fixture", "ready")
    assert (recognition["active"], recognition["queued"]) == (0, 0), state
    print("PASS recognition answered while a check held the browser", flush=True)

    work = {
        "held": held,
        "queued": browse("/plain", transport="browser", maxTimeout=60),
        "http": browse("/slow", transport="http", maxTimeout=OUTLASTS_GRACE),
    }
    wait_until(
        lambda: ready()["browser"]["queued"] == 1 and "/slow" in Site.asked,
        "queued and HTTP request",
    )
    # A picture that is not older than the interval is given at once.
    assert view(port, "/picture") == 200
    # The recognition lasts five seconds, so it comes last.
    work["recognition"] = pool.submit(timed, recognize, port, FIXTURE_SLEEP_BYTES)
    wait_until(lambda: ready()["recognition"]["active"] == 1, "recognition")
    time.sleep(PICTURE_INTERVAL + 0.1)
    work["picture"] = read_picture(port, pool)
    assert not any(each.done() for each in work.values()), work
    return work


def check_answers(work: dict[str, Future], port: int, signalled: float) -> None:
    """Compare what every request got, and when, counted from SIGTERM."""
    # The browser was busy all the time, so the queued one got no turn.
    (status, body), at = work["queued"].result(timeout=5)
    assert (status, "shutting down" in body) == (503, True), (status, body)
    assert at - signalled < 3, f"The queued request waited {at - signalled:.1f}s"
    assert "/plain" not in Site.asked, Site.asked

    status, at = work["picture"].result(timeout=15)
    assert (status, at > signalled) == (200, True), (status, at - signalled)

    (status, answer), at = work["recognition"].result(timeout=15)
    assert (status, len(answer["scores"]), at > signalled) == (200, 2, True), answer

    (status, body), at = work["held"].result(timeout=GRACE_SECONDS)
    assert (status, json.loads(body).get("challenge")) == (408, LEFT), (status, body)
    assert signalled < at < signalled + GRACE_SECONDS, at - signalled
    assert KEY not in body
    after = view(port)
    assert after in (None, 404), f"The assist view still answers {after}"


def test_mixed_shutdown() -> None:
    """At SIGTERM a check is held, and a request queued, fetched and recognized."""
    before = processes(), listeners()
    with (
        tempfile.TemporaryDirectory() as folder,
        served_site() as site,
        ThreadPoolExecutor(5) as pool,
    ):
        address = Path(folder, "worker.sock")
        port = free_port()
        worker = start_worker(f"unix:{address}")
        service = None
        try:
            wait_until(address.exists, "worker socket")
            service = start_service(
                port,
                GRACE_SECONDS,
                RECOGNITION_BACKEND="worker",
                RECOGNITION_ADDRESS=f"unix:{address}",
                ASSIST_ORIGIN=f"http://127.0.0.1:{port}",
            )
            wait_until(
                lambda: wait_ready(port, 60)["recognition"]["state"] == "ready",
                "worker ready",
            )
            work = start_everything(port, site, pool)
            assert browser_pids(), "Positive control: no browser before SIGTERM"

            signalled = time.monotonic()
            service.send_signal(signal.SIGTERM)
            check_answers(work, port, signalled)
            code = service.wait(timeout=GRACE_SECONDS + 60)
            elapsed = time.monotonic() - signalled

            assert code == -signal.SIGTERM, f"Exited with {code}"
            assert elapsed >= GRACE_SECONDS - 0.5, f"No full grace: {elapsed:.1f}s"
            assert not browser_pids(), "A browser or driver process is left"
            output = service.stdout.read()
            # Only the HTTP request was still running when the grace was over.
            assert "Cancel 1 running task(s)" in output, output
            assert KEY not in output
            (status, body), _ = work["http"].result(timeout=5)
            assert status in (None, 500), (status, body)

            # The worker is a service of its own: it goes on, and ends when told to.
            assert worker.poll() is None, "The worker ended with the service"
            worker.send_signal(signal.SIGTERM)
            assert worker.wait(timeout=30) == 0, worker.returncode
            assert not address.exists(), "The worker's socket is left"
        finally:
            Site.release.set()
            for process in filter(None, (service, worker)):
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
    left = leftovers(before)
    assert left == ({}, set()), f"Left behind: {left}"
    print(
        f"PASS mixed SIGTERM exited in {elapsed:.1f}s with code {code}: queued got 503, "
        "the check, its picture and the recognition were answered, the HTTP request "
        "was cancelled, no process or socket left"
    )


if __name__ == "__main__":
    test_mixed_shutdown()
