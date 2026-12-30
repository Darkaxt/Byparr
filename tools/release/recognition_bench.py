"""
Measure the recognition worker and its effect on the core service (R7.3).

It only measures: latency per task, the worker's start time, and the latency of
the core endpoints while the worker is off, busy and unavailable. Nothing here
judges a figure; the exit status is 1 only when a request failed.
"""

# ruff: noqa: INP001, T201

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import io
import math
import random
import struct
import sys
import threading
import time
import zipfile
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal, Self

try:
    import httpx2 as httpx
except ImportError:  # runtime image carries httpx
    import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

State = Literal["off", "busy", "unavailable"]
STATES: tuple[State, ...] = ("off", "busy", "unavailable")
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
LARGE_WIDTH = 4000
LARGE_HEIGHT = 3990

WORKER_CASES = (
    "classify-4-small",
    "classify-32-small",
    "classify-32-large",
    "similarity-1-small",
    "similarity-16-small",
    "similarity-16-large",
)

EndpointCall = Callable[[httpx.AsyncClient], Awaitable[None]]


@dataclass
class SeriesSummary:
    """Latencies and errors of one measured series."""

    samples_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add(self, elapsed_ms: float | None, error: str | None) -> None:
        """Record one call, either its time or its error."""
        if elapsed_ms is None:
            self.errors.append(error or "unknown error")
        else:
            self.samples_ms.append(elapsed_ms)

    @property
    def failures(self) -> int:
        """Number of failed calls."""
        return len(self.errors)

    @property
    def count(self) -> int:
        """Number of successful measured samples."""
        return len(self.samples_ms)

    @property
    def median_ms(self) -> float | None:
        """Median latency in milliseconds, or None when empty."""
        return percentile(self.samples_ms, 50.0) if self.samples_ms else None

    @property
    def p95_ms(self) -> float | None:
        """95th-percentile latency in milliseconds, or None when empty."""
        return percentile(self.samples_ms, 95.0) if self.samples_ms else None


@dataclass
class BusyStats:
    """Counters for background /v1/recognize load during busy turns."""

    completed: int = 0
    active_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)

    @property
    def failures(self) -> int:
        """Number of failed jobs."""
        return len(self.errors)

    @property
    def jobs_per_sec(self) -> float:
        """Completed jobs per second of active busy load."""
        return self.completed / self.active_seconds if self.active_seconds > 0.0 else 0.0


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute a linearly interpolated percentile in [0, 100]."""
    if not values:
        msg = "Cannot compute percentile of an empty series"
        raise ValueError(msg)
    if not (0.0 <= pct <= 100.0):  # noqa: PLR2004
        msg = "Percentile must be between 0 and 100"
        raise ValueError(msg)
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def make_synthetic_png(
    width: int, height: int, *, seed: int = 0, random_rows: int | None = None
) -> bytes:
    """Generate a valid RGB PNG with plain rows plus optional random rows."""
    rng = random.Random(seed)  # noqa: S311
    n_random = height if random_rows is None else max(0, min(height, random_rows))
    row_bytes = width * 3
    zero_row = b"\x00" + (b"\x00" * row_bytes)
    comp = zlib.compressobj(level=6)
    chunks = [
        comp.compress(b"\x00" + rng.randbytes(row_bytes)) for _ in range(n_random)
    ]
    chunks.extend(comp.compress(zero_row) for _ in range(height - n_random))
    chunks.append(comp.flush())
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", b"".join(chunks))
        + _png_chunk(b"IEND", b"")
    )


def make_sized_png(
    width: int,
    height: int,
    *,
    target_bytes: int,
    max_bytes: int,
    seed: int = 0,
) -> bytes:
    """Generate a valid RGB PNG near target_bytes and strictly <= max_bytes."""
    row_bytes = width * 3
    base = make_synthetic_png(width, height, seed=seed, random_rows=0)
    if len(base) >= target_bytes:
        return base
    est_rows = max(1, (target_bytes - len(base)) // max(row_bytes, 1))
    est_rows = min(est_rows, height)
    png = make_synthetic_png(width, height, seed=seed, random_rows=est_rows)
    while len(png) > max_bytes and est_rows > 0:
        est_rows = max(0, est_rows - max(1, (len(png) - max_bytes) // row_bytes + 1))
        png = make_synthetic_png(width, height, seed=seed, random_rows=est_rows)
    return png


def build_largest_classify_payload() -> tuple[list[bytes], list[str]]:
    """Build largest allowed classify request: ~16 MP, <2 MiB, 32 x 100-char labels."""
    image = make_sized_png(
        LARGE_WIDTH,
        LARGE_HEIGHT,
        target_bytes=int(MAX_IMAGE_BYTES * 0.94),
        max_bytes=MAX_IMAGE_BYTES - 1024,
        seed=101,
    )
    labels = [f"label-{i:02d}-" + ("x" * (100 - len(f"label-{i:02d}-"))) for i in range(32)]
    return [image], labels


def build_largest_similarity_payload() -> list[bytes]:
    """Build largest allowed similarity request: 17 x ~16 MP PNGs, <4 MiB total."""
    per_image_cap = (MAX_TOTAL_IMAGE_BYTES - 16 * 1024) // 17
    per_image_target = int(per_image_cap * 0.95)
    return [
        make_sized_png(
            LARGE_WIDTH,
            LARGE_HEIGHT,
            target_bytes=per_image_target,
            max_bytes=per_image_cap,
            seed=200 + i,
        )
        for i in range(17)
    ]


def build_small_epub() -> bytes:
    """Build a minimal valid EPUB archive matching src/epub.py checks."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
            'version="1.0"><rootfiles><rootfile full-path="book.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
            'unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Fixture</dc:title><dc:identifier id="id">fixture</dc:identifier>'
            "<dc:language>en</dc:language></metadata><manifest>"
            '<item id="p" href="p.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="p"/></spine></package>',
        )
        archive.writestr(
            "p.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Fixture</title>'
            "</head><body>Fixture</body></html>",
        )
    return stream.getvalue()


_SMALL_EPUB_BYTES = build_small_epub()


class _FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        pass

    def _reply(self, body: bytes, ctype: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/json":
            self._reply(b'{"ok":true}', "application/json")
        elif self.path == "/relay":
            self._reply(b"relay-fixture-ok", "text/plain; charset=utf-8")
        elif self.path == "/book/bench/edition.html":
            html = (
                b"<!doctype html><html><body>"
                b'<a class="addDownloadedBook" href="/dl/sample">Download</a>'
                b"</body></html>"
            )
            self._reply(html, "text/html; charset=utf-8")
        elif self.path == "/dl/sample":
            self._reply(_SMALL_EPUB_BYTES, "application/epub+zip")
        else:
            body = (
                b"<!doctype html><html><head><title>Fixture</title></head>"
                b"<body><article><h1>Fixture Page</h1>"
                b"<p>Local benchmark fixture content for offline measurement.</p>"
                b"</article></body></html>"
            )
            self._reply(body, "text/html; charset=utf-8")


class LocalFixtureServer:
    """Loopback HTTP server serving HTML, JSON, relay and EPUB fixtures."""

    def __init__(self, port: int = 0) -> None:
        """Bind a loopback port (0 for ephemeral)."""
        self._server = ThreadingHTTPServer(("127.0.0.1", port), _FixtureHandler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )

    @property
    def port(self) -> int:
        """Listening TCP port."""
        return int(self._server.server_port)

    @property
    def base_url(self) -> str:
        """Base URL of the local fixture server."""
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> Self:
        """Start the fixture server thread."""
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Shut down and close the fixture server."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def validate_worker_scores(scores: Sequence[object], expected_count: int) -> None:
    """Raise ValueError if worker scores have wrong length or non-finite values."""
    if len(scores) != expected_count:
        msg = f"Expected {expected_count} scores, got {len(scores)}"
        raise ValueError(msg)
    for item in scores:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            msg = "Non-numeric score returned by worker"
            raise TypeError(msg)
        val = float(item)
        if not math.isfinite(val) or not (0.0 <= val <= 1.0):
            msg = f"Score out of [0, 1] range: {val}"
            raise ValueError(msg)


def _parse_rfc3339_ts(raw: str) -> float | None:
    """Parse Docker State.StartedAt (RFC3339 with optional nanoseconds) to epoch seconds."""
    text = raw.strip()
    if not text or text.startswith("0001-01-01"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, tail = text.split(".", 1)
        frac = "".join(ch for ch in tail if ch.isdigit())[:6].ljust(6, "0")
        tz = tail[len("".join(ch for ch in tail if ch.isdigit())) :]
        text = f"{head}.{frac}{tz}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


async def wait_worker_ready(
    worker_address: str,
    timeout_s: float = 90.0,
    *,
    started_at: str | None = None,
) -> float:
    """Poll worker probe until state == 'ready' within timeout_s; return elapsed ms."""
    from src.recognition.worker_client import WorkerClient  # noqa: PLC0415

    started_ts = _parse_rfc3339_ts(started_at) if started_at else None
    client = WorkerClient(worker_address)
    start = time.perf_counter()
    deadline = start + timeout_s
    try:
        while time.perf_counter() < deadline:
            remaining = max(0.2, min(1.0, deadline - time.perf_counter()))
            try:
                probe = await client.probe(budget=remaining)
                if probe.state == "ready":
                    if started_ts is not None:
                        return max(0.0, (time.time() - started_ts) * 1000.0)
                    return (time.perf_counter() - start) * 1000.0
            except Exception:  # noqa: S110
                pass
            await asyncio.sleep(0.1)
    finally:
        await client.close()
    msg = f"Worker did not become ready within {timeout_s:.1f}s"
    raise TimeoutError(msg)


def _prepare_worker_case(case: str) -> tuple[str, list[bytes], list[str], int]:
    """Generate inputs for one worker benchmark case before timing."""
    small_png = make_synthetic_png(64, 64, seed=1)
    if case == "classify-4-small":
        return "classify", [small_png], [f"l{i}" for i in range(4)], 4
    if case == "classify-32-small":
        return "classify", [small_png], [f"l{i}" for i in range(32)], 32
    if case == "classify-32-large":
        images, labels = build_largest_classify_payload()
        return "classify", images, labels, len(labels)
    if case == "similarity-1-small":
        return "similarity", [small_png, small_png], [], 1
    if case == "similarity-16-small":
        return "similarity", [small_png] + [small_png] * 16, [], 16
    if case == "similarity-16-large":
        images = build_largest_similarity_payload()
        return "similarity", images, [], 16
    msg = f"Unknown worker case: {case}"
    raise ValueError(msg)


async def time_call(
    fn: Callable[[], Awaitable[None]],
) -> tuple[float | None, str | None]:
    """Time one async call; return (elapsed_ms, None) or (None, error)."""
    start = time.perf_counter()
    try:
        await fn()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return (time.perf_counter() - start) * 1000.0, None


async def measure_worker_case(
    worker_address: str, case: str, *, rounds: int, warmup: int
) -> SeriesSummary:
    """Measure one task directly over the worker socket."""
    from src.http_policy import Deadline  # noqa: PLC0415
    from src.recognition.worker_client import WorkerClient  # noqa: PLC0415

    task, images, labels, expected = _prepare_worker_case(case)
    client = WorkerClient(worker_address)

    async def job() -> None:
        result = await client.recognize(task, images, labels, Deadline(60.0))
        validate_worker_scores(result.scores, expected)

    summary = SeriesSummary()
    try:
        for idx in range(warmup + rounds):
            elapsed, error = await time_call(job)
            if idx >= warmup:
                summary.add(elapsed, error)
    finally:
        await client.close()
    return summary


def rotated_states(states: Sequence[State], round_idx: int) -> tuple[State, ...]:
    """Rotate state order each round so host drift does not favour one state."""
    if not states:
        return ()
    shift = round_idx % len(states)
    return tuple(states[shift:]) + tuple(states[:shift])


async def run_interleaved(
    *,
    states: Sequence[State],
    rounds: int,
    warmup: int,
    measure_fn: Callable[[State], Awaitable[tuple[float | None, str | None]]],
) -> dict[State, SeriesSummary]:
    """Run states in rotating interleaved rounds, discarding warmup calls per state."""
    series: dict[State, SeriesSummary] = {s: SeriesSummary() for s in states}
    for r in range(warmup + rounds):
        for state in rotated_states(states, r):
            elapsed, error = await measure_fn(state)
            if r >= warmup:
                series[state].add(elapsed, error)
    return series


async def _busy_loop(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    stop: asyncio.Event,
    started: asyncio.Event,
    stats: BusyStats,
) -> None:
    """Send back-to-back /v1/recognize requests until stop is set, counting failures."""
    while not stop.is_set():
        started.set()
        try:
            resp = await client.post(
                "/v1/recognize",
                json=payload,
                headers={"X-Timeout-Ms": "15000"},
                timeout=20.0,
            )
            if resp.status_code == 200:  # noqa: PLR2004
                body = resp.json()
                if body.get("outcome") in {"recognized", "uncertain"}:
                    stats.completed += 1
                else:
                    stats.errors.append(f"unexpected outcome: {body.get('outcome')}")
            else:
                stats.errors.append(f"HTTP {resp.status_code}")
        except Exception as exc:
            if not stop.is_set():
                stats.errors.append(f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(0.05)


async def _wait_until_busy(
    client: httpx.AsyncClient,
    started: asyncio.Event,
    stats: BusyStats,
    timeout_s: float = 5.0,
) -> None:
    """Wait until background load is actively hitting the worker or completed a job."""
    deadline = time.perf_counter() + timeout_s
    await asyncio.wait_for(started.wait(), timeout=timeout_s)
    initial_done = stats.completed
    while time.perf_counter() < deadline:
        if stats.completed > initial_done:
            return
        with contextlib.suppress(Exception):
            resp = await client.get("/ready", timeout=2.0)
            if resp.status_code == 200:  # noqa: PLR2004
                rec = resp.json().get("recognition") or {}
                if rec.get("active", 0) >= 1:
                    return
        await asyncio.sleep(0.02)


async def _check_status_get(client: httpx.AsyncClient, path: str) -> None:
    resp = await client.get(path, timeout=5.0)
    if resp.status_code != 200:  # noqa: PLR2004
        msg = f"HTTP {resp.status_code}"
        raise RuntimeError(msg)


async def _check_status_post(
    client: httpx.AsyncClient,
    path: str,
    payload: dict[str, Any],
    *,
    budget_s: float = 30.0,
) -> None:
    resp = await client.post(path, json=payload, timeout=budget_s)
    if resp.status_code != 200:  # noqa: PLR2004
        msg = f"HTTP {resp.status_code}"
        raise RuntimeError(msg)




def _endpoint_calls(fixture_url: str) -> dict[str, EndpointCall]:
    """Return one call for every endpoint of the core service."""

    def post(path: str, payload: dict[str, Any], budget_s: float) -> EndpointCall:
        return lambda client: _check_status_post(
            client, path, payload, budget_s=budget_s
        )

    http = {"url": f"{fixture_url}/json", "transport": "http", "maxTimeout": 30}
    browser = {"url": f"{fixture_url}/page", "transport": "browser", "maxTimeout": 60}
    relay = {"url": f"{fixture_url}/relay", "maxTimeout": 30000}
    epub = {"url": f"{fixture_url}/book/bench/edition.html", "maxTimeout": 60000}
    return {
        "/ready": lambda client: _check_status_get(client, "/ready"),
        "/v1 (http)": post("/v1", http, 35.0),
        "/v1/relay": post("/v1/relay", relay, 35.0),
        "/v1 (browser)": post("/v1", browser, 65.0),
        "/v1/epub": post("/v1/epub", epub, 65.0),
        "/load": post("/load", {"urls": [f"{fixture_url}/article"]}, 65.0),
    }


async def _measure_with_optional_busy(
    *,
    state: State,
    client: httpx.AsyncClient,
    busy_client: httpx.AsyncClient,
    rec_payload: dict[str, Any],
    busy_stats: BusyStats,
    call_fn: Callable[[httpx.AsyncClient], Awaitable[None]],
) -> tuple[float | None, str | None]:
    """Run one timed call, keeping the worker busy ONLY during a busy turn."""
    if state != "busy":
        return await time_call(lambda: call_fn(client))

    stop = asyncio.Event()
    started = asyncio.Event()
    turn_start = time.perf_counter()
    workers = [
        asyncio.create_task(
            _busy_loop(busy_client, rec_payload, stop, started, busy_stats)
        )
        for _ in range(2)
    ]
    try:
        await _wait_until_busy(busy_client, started, busy_stats)
        return await time_call(lambda: call_fn(client))
    finally:
        stop.set()
        await asyncio.gather(*workers, return_exceptions=True)
        busy_stats.active_seconds += time.perf_counter() - turn_start


async def measure_service(
    *,
    urls: dict[State, str],
    calls: dict[str, EndpointCall],
    rounds: int,
    warmup: int,
) -> tuple[dict[str, dict[State, SeriesSummary]], BusyStats]:
    """Measure the endpoints of three services: worker off, busy and unavailable."""
    rec_payload = {
        "task": "classify",
        "image": base64.b64encode(make_synthetic_png(64, 64, seed=7)).decode("ascii"),
        "labels": ["a", "b", "c", "d"],
    }
    busy_stats = BusyStats()
    results: dict[str, dict[State, SeriesSummary]] = {}
    clients = {
        state: httpx.AsyncClient(base_url=url, trust_env=False)
        for state, url in urls.items()
    }
    try:
        for name, call in calls.items():

            async def measure(
                state: State, call_fn: EndpointCall = call
            ) -> tuple[float | None, str | None]:
                return await _measure_with_optional_busy(
                    state=state,
                    client=clients[state],
                    busy_client=clients["busy"],
                    rec_payload=rec_payload,
                    busy_stats=busy_stats,
                    call_fn=call_fn,
                )

            results[name] = await run_interleaved(
                states=STATES, rounds=rounds, warmup=warmup, measure_fn=measure
            )
    finally:
        for client in clients.values():
            await client.aclose()
    return results, busy_stats


def format_row(name: str, summary: SeriesSummary) -> str:
    """Format one series as a Markdown table row."""
    median, p95 = (
        "-" if value is None else f"{value:.2f}"
        for value in (summary.median_ms, summary.p95_ms)
    )
    return f"| {name} | {summary.count} | {summary.failures} | {median} | {p95} |"


def print_service_table(
    results: dict[str, dict[State, SeriesSummary]], busy: BusyStats
) -> None:
    """Print every endpoint and state, then the recognition load of the busy turns."""
    print("| Endpoint | State | Samples | Failed | Median (ms) | P95 (ms) |")
    print("| --- | --- | ---: | ---: | ---: | ---: |")
    for endpoint, by_state in results.items():
        for state, summary in by_state.items():
            print(format_row(f"{endpoint} | {state}", summary))
    print(
        f"\nRecognition while busy: {busy.completed} jobs, {busy.failures} failed, "
        f"{busy.jobs_per_sec:.1f} jobs/s"
    )


def _report_errors(name: str, errors: Sequence[str]) -> bool:
    """Print the first error of a series; tell whether there was one."""
    if errors:
        print(f"FAILED: {name}: {len(errors)} requests, first: {errors[0]}", file=sys.stderr)
    return bool(errors)


def _serve_main(offline_browser_binary: Path | None) -> int:
    """Run main.run_server() with loopback relay allowance for benchmark fixtures."""
    import main as byparr_main  # noqa: PLC0415
    from src import relay  # noqa: PLC0415

    orig_public = relay.public_addresses

    async def _allow_loopback(host: str, port: int) -> list[str]:
        if host == "127.0.0.1":
            return ["127.0.0.1"]
        return await orig_public(host, port)

    relay.public_addresses = _allow_loopback  # type: ignore[assignment]
    if offline_browser_binary is not None:
        sys.path.insert(0, str(ROOT / "tools"))
        from offline_browser import offline_browser  # noqa: PLC0415

        with offline_browser(offline_browser_binary):
            byparr_main.run_server()
    else:
        byparr_main.run_server()
    return 0


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--serve", action="store_true")
    mode.add_argument("--part", choices=("wait-ready", "worker", "service"))
    parser.add_argument("--offline-browser-binary", type=Path, default=None)
    parser.add_argument("--worker-address", default="unix:/run/byparr-recognition/worker.sock")
    parser.add_argument("--started-at", default=None)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--case", choices=WORKER_CASES, default=WORKER_CASES[0])
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--url-off", default="http://127.0.0.1:18191")
    parser.add_argument("--url-busy", default="http://127.0.0.1:18192")
    parser.add_argument("--url-unavailable", default="http://127.0.0.1:18193")
    parser.add_argument("--fixture-port", type=int, default=18190)
    return parser.parse_args(argv)


def _run_worker(args: argparse.Namespace) -> int:
    summary = asyncio.run(
        measure_worker_case(
            args.worker_address, args.case, rounds=args.rounds, warmup=args.warmup
        )
    )
    print(format_row(args.case, summary))
    return int(_report_errors(args.case, summary.errors))


def _run_service(args: argparse.Namespace) -> int:
    with LocalFixtureServer(port=args.fixture_port) as fixture:
        results, busy = asyncio.run(
            measure_service(
                urls={
                    "off": args.url_off,
                    "busy": args.url_busy,
                    "unavailable": args.url_unavailable,
                },
                calls=_endpoint_calls(fixture.base_url),
                rounds=args.rounds,
                warmup=args.warmup,
            )
        )
    print_service_table(results, busy)
    failed = _report_errors("recognition while busy", busy.errors)
    for endpoint, by_state in results.items():
        for state, summary in by_state.items():
            failed |= _report_errors(f"{endpoint} ({state})", summary.errors)
    return int(failed)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; exits 1 when a request failed."""
    args = _parse_args(argv)
    if args.serve:
        return _serve_main(args.offline_browser_binary)
    if args.part == "worker":
        return _run_worker(args)
    if args.part == "service":
        return _run_service(args)
    elapsed_ms = asyncio.run(
        wait_worker_ready(
            args.worker_address, timeout_s=args.timeout, started_at=args.started_at
        )
    )
    print(f"{elapsed_ms:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
