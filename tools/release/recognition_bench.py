"""
Benchmark visual recognition worker and its effect on the core service.

Measures worker latency, memory and CPU (R7.3) and core service latency
across off, busy and unavailable states against R5.3 tolerances.
"""

# ruff: noqa: INP001, T201

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import random
import statistics
import struct
import sys
import threading
import time
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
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

Verdict = Literal["passed", "failed", "not decidable"]
State = Literal["off", "busy", "unavailable"]

BUSY_MAX_INCREASE_PCT = 15.0
UNAVAILABLE_MAX_DIFF_PCT = 5.0
FAST_P95_LIMIT_MS = 100.0
WORKER_MEM_LIMIT_MIB = 1024.0
WORKER_MEM_MAX_PCT = 80.0
WORKER_MEM_MAX_MIB = WORKER_MEM_LIMIT_MIB * (WORKER_MEM_MAX_PCT / 100.0)
Z_95 = 1.96
MIN_OFF_SAMPLES_FOR_NOISE = 2


@dataclass(frozen=True)
class SeriesSummary:
    """Summary statistics for one measured series of latencies."""

    samples_ms: list[float]
    failures: int = 0
    errors: list[str] = field(default_factory=list)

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


@dataclass(frozen=True)
class WorkerRow:
    """One row of the worker-alone benchmark table (part a)."""

    case: str
    threads: int
    samples: int
    failures: int
    median_ms: float | None
    p95_ms: float | None
    cpu_sec_per_job: float | None
    peak_mem_mib: float | None
    mem_source: str
    verdict: Verdict
    note: str = ""


@dataclass(frozen=True)
class ServiceRow:
    """One row of the service-effect benchmark table (part b)."""

    endpoint: str
    state: str
    metric: str
    value: float | None
    off_value: float | None
    diff_pct: float | None
    off_noise_pct: float | None
    tolerance: str
    verdict: Verdict
    note: str = ""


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


def off_spread_pct(off_samples: Sequence[float]) -> float | None:
    """Return the 95% relative half-width (%) of off-vs-off noise."""
    if len(off_samples) < MIN_OFF_SAMPLES_FOR_NOISE:
        return None
    med = percentile(off_samples, 50.0)
    if med <= 0.0:
        return None
    stdev = statistics.stdev(off_samples)
    half_width = Z_95 * stdev / math.sqrt(len(off_samples))
    return (half_width / med) * 100.0


def required_repetitions(
    current_n: int, noise_pct: float, tolerance_pct: float
) -> int:
    """Estimate repetitions needed to bring noise below tolerance."""
    if tolerance_pct <= 0.0 or current_n < 1:
        return max(current_n + 1, 2)
    needed = math.ceil(current_n * (noise_pct / tolerance_pct) ** 2)
    return max(needed, current_n + 1)


def evaluate_relative(
    *,
    endpoint: str,
    state: State,
    metric: Literal["median", "p95"],
    series: SeriesSummary,
    off_series: SeriesSummary,
    tolerance_pct: float,
    symmetric: bool,
) -> ServiceRow:
    """Evaluate a relative-tolerance row (busy <= +15% or unavailable +-5%)."""
    tol_label = f"+/-{tolerance_pct:.0f}%" if symmetric else f"<=+{tolerance_pct:.0f}%"
    val = series.median_ms if metric == "median" else series.p95_ms
    off_val = off_series.median_ms if metric == "median" else off_series.p95_ms
    noise = off_spread_pct(off_series.samples_ms)

    if series.failures > 0 or off_series.failures > 0 or val is None or off_val is None:
        reasons: list[str] = []
        if series.failures > 0:
            reasons.append(f"{series.failures} failed")
        if off_series.failures > 0:
            reasons.append(f"{off_series.failures} off failed")
        if val is None or off_val is None:
            reasons.append("empty series")
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=None,
            off_noise_pct=noise,
            tolerance=tol_label,
            verdict="failed",
            note="; ".join(reasons),
        )

    diff = ((val - off_val) / off_val * 100.0) if off_val > 0.0 else 0.0
    exceeded = abs(diff) > tolerance_pct if symmetric else diff > tolerance_pct
    if exceeded:
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=diff,
            off_noise_pct=noise,
            tolerance=tol_label,
            verdict="failed",
            note=f"diff {diff:+.1f}% exceeds {tol_label}",
        )

    if noise is None:
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=diff,
            off_noise_pct=None,
            tolerance=tol_label,
            verdict="not decidable",
            note="need >=2 off samples to measure noise",
        )

    if noise > tolerance_pct:
        needed = required_repetitions(off_series.count, noise, tolerance_pct)
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=diff,
            off_noise_pct=noise,
            tolerance=tol_label,
            verdict="not decidable",
            note=f"noise {noise:.1f}% > {tolerance_pct:.0f}%; need ~{needed} reps",
        )

    return ServiceRow(
        endpoint=endpoint,
        state=state,
        metric=metric,
        value=val,
        off_value=off_val,
        diff_pct=diff,
        off_noise_pct=noise,
        tolerance=tol_label,
        verdict="passed",
    )


def evaluate_absolute_p95(
    *,
    endpoint: str,
    state: State,
    series: SeriesSummary,
    off_series: SeriesSummary | None = None,
    limit_ms: float = FAST_P95_LIMIT_MS,
) -> ServiceRow:
    """Evaluate a p95 latency row against an absolute millisecond ceiling."""
    tol_label = f"<{limit_ms:.0f} ms"
    val = series.p95_ms
    off_val = off_series.p95_ms if off_series else None
    noise = off_spread_pct(off_series.samples_ms) if off_series else None

    if series.failures > 0 or val is None:
        note = (
            f"{series.failures} failed" if series.failures > 0 else "empty series"
        )
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric="p95",
            value=val,
            off_value=off_val,
            diff_pct=None,
            off_noise_pct=noise,
            tolerance=tol_label,
            verdict="failed",
            note=note,
        )

    verdict: Verdict = "passed" if val < limit_ms else "failed"
    note = "" if verdict == "passed" else f"p95 {val:.1f} ms >= {limit_ms:.0f} ms"
    return ServiceRow(
        endpoint=endpoint,
        state=state,
        metric="p95",
        value=val,
        off_value=off_val,
        diff_pct=None,
        off_noise_pct=noise,
        tolerance=tol_label,
        verdict=verdict,
        note=note,
    )


def evaluate_check(
    *,
    name: str,
    value: float | None,
    passed: bool,
    tolerance: str,
    note: str = "",
) -> ServiceRow:
    """Build a pass/fail row for memory, restart or idle-slot checks."""
    return ServiceRow(
        endpoint=name,
        state="-",
        metric="check",
        value=value,
        off_value=None,
        diff_pct=None,
        off_noise_pct=None,
        tolerance=tolerance,
        verdict="passed" if passed else "failed",
        note=note,
    )


def overall_verdict(
    worker_rows: Sequence[WorkerRow], service_rows: Sequence[ServiceRow]
) -> Verdict:
    """Aggregate row verdicts into one overall run verdict."""
    verdicts = [row.verdict for row in worker_rows] + [
        row.verdict for row in service_rows
    ]
    if not verdicts or any(v == "failed" for v in verdicts):
        return "failed"
    if any(v == "not decidable" for v in verdicts):
        return "not decidable"
    return "passed"


def _fmt_num(val: float | None, suffix: str = "") -> str:
    if val is None:
        return "-"
    return f"{val:.1f}{suffix}"


def format_worker_table(rows: Sequence[WorkerRow]) -> str:
    """Format worker-alone measurements as a Markdown table."""
    lines = [
        "| Case | Threads | Samples | Median (ms) | P95 (ms) | CPU s/job | Peak Mem (MiB) | Mem Source | Verdict |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for r in rows:
        samples_str = f"{r.samples}" if r.failures == 0 else f"{r.samples} ({r.failures} fail)"
        lines.append(
            f"| {r.case} | {r.threads} | {samples_str} "
            f"| {_fmt_num(r.median_ms)} | {_fmt_num(r.p95_ms)} "
            f"| {_fmt_num(r.cpu_sec_per_job)} | {_fmt_num(r.peak_mem_mib)} "
            f"| {r.mem_source} | {r.verdict} |"
        )
    return "\n".join(lines)


def format_service_table(rows: Sequence[ServiceRow]) -> str:
    """Format service-effect and check results as a Markdown table."""
    lines = [
        "| Endpoint | State | Metric | Value | Off | Diff | Off Noise | Tolerance | Verdict | Note |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |",
    ]
    for r in rows:
        diff_str = f"{r.diff_pct:+.1f}%" if r.diff_pct is not None else "-"
        noise_str = f"{r.off_noise_pct:.1f}%" if r.off_noise_pct is not None else "-"
        lines.append(
            f"| {r.endpoint} | {r.state} | {r.metric} "
            f"| {_fmt_num(r.value)} | {_fmt_num(r.off_value)} "
            f"| {diff_str} | {noise_str} | {r.tolerance} "
            f"| {r.verdict} | {r.note} |"
        )
    return "\n".join(lines)


def make_synthetic_png(width: int, height: int, *, seed: int = 0) -> bytes:
    """Generate a valid RGB PNG using only the Python standard library."""
    rng = random.Random(seed)  # noqa: S311
    raw = bytearray()
    row_bytes = width * 3
    for _ in range(height):
        raw.append(0)  # filter type None
        raw.extend(rng.randbytes(row_bytes))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=1)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


class _FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/json":
            body = b'{"ok":true}'
            ctype = "application/json"
        else:
            body = (
                b"<!doctype html><html><head><title>Fixture</title></head>"
                b"<body><article><h1>Fixture Page</h1>"
                b"<p>Local benchmark fixture content for offline measurement.</p>"
                b"</article></body></html>"
            )
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalFixtureServer:
    """Loopback HTTP server serving deterministic HTML and JSON fixtures."""

    def __init__(self) -> None:
        """Bind an ephemeral loopback port."""
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )

    @property
    def base_url(self) -> str:
        """Base URL of the local fixture server."""
        return f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self) -> Self:
        """Start the fixture server thread."""
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Shut down and close the fixture server."""
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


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


async def run_interleaved(
    *,
    states: Sequence[State],
    rounds: int,
    warmup: int,
    measure_fn: Callable[[State], Awaitable[tuple[float | None, str | None]]],
) -> dict[State, SeriesSummary]:
    """Run states in interleaved rounds, discarding the first warmup calls per state."""
    samples: dict[State, list[float]] = {s: [] for s in states}
    failures: dict[State, int] = dict.fromkeys(states, 0)
    errors: dict[State, list[str]] = {s: [] for s in states}

    for r in range(warmup + rounds):
        for state in states:
            elapsed, err = await measure_fn(state)
            if r < warmup:
                continue
            if err is not None or elapsed is None:
                failures[state] += 1
                if err is not None:
                    errors[state].append(err)
            else:
                samples[state].append(elapsed)

    return {
        s: SeriesSummary(
            samples_ms=samples[s], failures=failures[s], errors=errors[s]
        )
        for s in states
    }


async def _busy_loop(
    client: httpx.AsyncClient,
    payload: dict[str, Any],
    stop: asyncio.Event,
) -> int:
    """Send back-to-back /v1/recognize requests until stop is set."""
    completed = 0
    while not stop.is_set():
        try:
            resp = await client.post(
                "/v1/recognize",
                json=payload,
                headers={"X-Timeout-Ms": "15000"},
                timeout=20.0,
            )
            if resp.status_code == 200:  # noqa: PLR2004
                completed += 1
        except Exception:
            await asyncio.sleep(0.05)
    return completed


async def measure_worker_cases(
    *,
    worker_address: str,
    threads: int,
    reps: int,
    warmup: int = 1,
    peak_mem_mib: float | None = None,
    mem_source: str = "unavailable",
    cpu_sec_per_job: float | None = None,
) -> list[WorkerRow]:
    """Measure worker latency per task directly over the worker socket."""
    from src.http_policy import Deadline  # noqa: PLC0415
    from src.recognition.worker_client import WorkerClient  # noqa: PLC0415

    small_png = make_synthetic_png(64, 64, seed=1)
    large_single_png = make_synthetic_png(768, 768, seed=2)
    large_cand_png = make_synthetic_png(256, 256, seed=3)

    cases: list[tuple[str, str, list[bytes], list[str]]] = [
        ("classify-4-small", "classify", [small_png], [f"l{i}" for i in range(4)]),
        ("classify-32-small", "classify", [small_png], [f"l{i}" for i in range(32)]),
        (
            "classify-32-large",
            "classify",
            [large_single_png],
            [f"l{i}" for i in range(32)],
        ),
        ("similarity-1-small", "similarity", [small_png, small_png], []),
        (
            "similarity-16-small",
            "similarity",
            [small_png] + [small_png] * 16,
            [],
        ),
        (
            "similarity-16-large",
            "similarity",
            [large_cand_png] + [large_cand_png] * 16,
            [],
        ),
    ]

    client = WorkerClient(worker_address)
    rows: list[WorkerRow] = []
    try:
        for name, task, images, labels in cases:
            samples: list[float] = []
            failures = 0
            for idx in range(warmup + reps):
                start = time.perf_counter()
                try:
                    await client.recognize(task, images, labels, Deadline(30.0))
                except Exception:
                    if idx >= warmup:
                        failures += 1
                    continue
                elapsed = (time.perf_counter() - start) * 1000.0
                if idx >= warmup:
                    samples.append(elapsed)
            summary = SeriesSummary(samples_ms=samples, failures=failures)
            verdict: Verdict = (
                "passed" if failures == 0 and summary.count > 0 else "failed"
            )
            rows.append(
                WorkerRow(
                    case=name,
                    threads=threads,
                    samples=summary.count,
                    failures=failures,
                    median_ms=summary.median_ms,
                    p95_ms=summary.p95_ms,
                    cpu_sec_per_job=cpu_sec_per_job,
                    peak_mem_mib=peak_mem_mib,
                    mem_source=mem_source,
                    verdict=verdict,
                )
            )
    finally:
        await client.close()
    return rows


def _build_mock_app(state: State) -> tuple[Any, Any]:
    """Create a FastAPI app configured for off, busy or unavailable mock state."""
    from fastapi import FastAPI  # noqa: PLC0415

    from src.endpoints import router as core_router  # noqa: PLC0415
    from src.endpoints import set_recognition_probe  # noqa: PLC0415
    from src.recognition.api import build_router  # noqa: PLC0415
    from src.recognition.mock import MockBackend  # noqa: PLC0415
    from src.recognition.service import RecognitionService  # noqa: PLC0415

    sub = FastAPI()
    sub.include_router(core_router)
    if state == "off":
        set_recognition_probe(None)
        return sub, None
    backend = MockBackend(state="ready" if state == "busy" else "unavailable")
    svc = RecognitionService(backend, queue_limit=4)
    sub.include_router(build_router(svc))
    return sub, svc


async def _check_status(resp: httpx.Response) -> None:
    if resp.status_code != 200:  # noqa: PLR2004
        msg = f"HTTP {resp.status_code}"
        raise RuntimeError(msg)


async def run_local_mock_benchmark(rounds: int = 5, warmup: int = 1) -> dict[str, Any]:
    """Run the fixture server, load loop and timing locally against MockBackend."""
    small_png = make_synthetic_png(32, 32, seed=7)
    rec_payload = {
        "task": "classify",
        "image": base64.b64encode(small_png).decode("ascii"),
        "labels": ["a", "b", "c", "d"],
    }

    with LocalFixtureServer() as fixture:
        app_off, _ = _build_mock_app("off")
        app_busy, svc_busy = _build_mock_app("busy")
        app_unavail, svc_unavail = _build_mock_app("unavailable")
        clients: dict[State, httpx.AsyncClient] = {
            "off": httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_off),
                base_url="http://bench-off",
            ),
            "busy": httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_busy),
                base_url="http://bench-busy",
            ),
            "unavailable": httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_unavail),
                base_url="http://bench-unavail",
            ),
        }

        stop_busy = asyncio.Event()
        busy_task = asyncio.create_task(
            _busy_loop(clients["busy"], rec_payload, stop_busy)
        )
        try:
            async def call_ready(state: State) -> tuple[float | None, str | None]:
                return await time_call(
                    lambda: _check_status_get(clients[state], "/ready")
                )

            async def call_v1_http(state: State) -> tuple[float | None, str | None]:
                return await time_call(
                    lambda: _check_status_post(
                        clients[state],
                        "/v1",
                        {
                            "url": f"{fixture.base_url}/json",
                            "transport": "http",
                            "maxTimeout": 30,
                        },
                    )
                )

            ready_res = await run_interleaved(
                states=("off", "busy", "unavailable"),
                rounds=rounds,
                warmup=warmup,
                measure_fn=call_ready,
            )
            http_res = await run_interleaved(
                states=("off", "busy", "unavailable"),
                rounds=rounds,
                warmup=warmup,
                measure_fn=call_v1_http,
            )
        finally:
            stop_busy.set()
            busy_completed = await busy_task
            for svc in (svc_busy, svc_unavail):
                if svc is not None:
                    await svc.close()
            for client in clients.values():
                await client.aclose()

    rows = [
        row
        for state in ("off", "busy", "unavailable")
        for row in (
            evaluate_absolute_p95(
                endpoint="/ready",
                state=state,
                series=ready_res[state],
                off_series=ready_res["off"],
            ),
            evaluate_absolute_p95(
                endpoint="/v1 (http)",
                state=state,
                series=http_res[state],
                off_series=http_res["off"],
            ),
        )
    ]
    verdict = overall_verdict([], rows)
    return {
        "mode": "local-mock",
        "busy_recognition_requests": busy_completed,
        "verdict": verdict,
        "service_rows": [asdict(r) for r in rows],
        "table": format_service_table(rows),
    }


async def _check_status_get(client: httpx.AsyncClient, path: str) -> None:
    await _check_status(await client.get(path, timeout=5.0))


async def _check_status_post(
    client: httpx.AsyncClient, path: str, payload: dict[str, Any]
) -> None:
    await _check_status(await client.post(path, json=payload, timeout=15.0))


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--part",
        choices=("local-mock", "worker", "service-http"),
        default="local-mock",
    )
    parser.add_argument("--worker-address", default="unix:/run/byparr-recognition/worker.sock")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--peak-mem-mib", type=float, default=None)
    parser.add_argument("--mem-source", default="unavailable")
    parser.add_argument("--cpu-sec-per-job", type=float, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    if args.part == "local-mock":
        result = asyncio.run(
            run_local_mock_benchmark(rounds=args.rounds, warmup=args.warmup)
        )
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            print(result["table"])
            print(
                f"\nOverall: {result['verdict']} "
                f"(background /v1/recognize requests: {result['busy_recognition_requests']})"
            )
        return 0 if result["verdict"] != "failed" else 1

    if args.part == "worker":
        rows = asyncio.run(
            measure_worker_cases(
                worker_address=args.worker_address,
                threads=args.threads,
                reps=args.rounds,
                warmup=args.warmup,
                peak_mem_mib=args.peak_mem_mib,
                mem_source=args.mem_source,
                cpu_sec_per_job=args.cpu_sec_per_job,
            )
        )
        verdict = overall_verdict(rows, [])
        if args.as_json:
            print(
                json.dumps(
                    {
                        "part": "worker",
                        "verdict": verdict,
                        "rows": [asdict(r) for r in rows],
                    },
                    indent=2,
                )
            )
        else:
            print(format_worker_table(rows))
            print(f"\nOverall: {verdict}")
        return 0 if verdict != "failed" else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
