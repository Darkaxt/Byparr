"""
Benchmark visual recognition worker and its effect on the core service.

Measures worker latency, start time, memory and CPU (R7.3) and core service
latency across off, busy and unavailable states against R5.3 tolerances.
"""

# ruff: noqa: INP001, T201

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import io
import json
import math
import os
import random
import socket
import struct
import subprocess
import sys
import threading
import time
import zipfile
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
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

Verdict = Literal["passed", "failed", "not decidable"]
State = Literal["off", "busy", "unavailable"]

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_NOT_DECIDABLE = 3
EXIT_REQUEST_FAILURE = 4

BUSY_MAX_INCREASE_PCT = 15.0
UNAVAILABLE_MAX_DIFF_PCT = 5.0
FAST_P95_LIMIT_MS = 100.0
WORKER_MEM_LIMIT_MIB = 1024.0
WORKER_MEM_MAX_PCT = 80.0
WORKER_MEM_MAX_MIB = WORKER_MEM_LIMIT_MIB * (WORKER_MEM_MAX_PCT / 100.0)
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
LARGE_WIDTH = 4000
LARGE_HEIGHT = 3990
MIN_SAMPLES_FOR_NOISE = 2
MIN_BUSY_JOBS_DEFAULT = 5
IDLE_WAIT_TIMEOUT_S = 10.0

WORKER_CASES = (
    "classify-4-small",
    "classify-32-small",
    "classify-32-large",
    "similarity-1-small",
    "similarity-16-small",
    "similarity-16-large",
)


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


@dataclass
class BusyStats:
    """Counters for background /v1/recognize load during busy turns."""

    completed: int = 0
    failures: int = 0
    active_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)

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


def median_noise_pct(
    samples: Sequence[float], *, seed: int = 0, resamples: int = 500
) -> float | None:
    """Return 95% bootstrap CI half-width (%) for the median of samples."""
    n = len(samples)
    if n < MIN_SAMPLES_FOR_NOISE:
        return None
    med = percentile(samples, 50.0)
    if med <= 0.0:
        return None
    if min(samples) == max(samples):
        return 0.0
    rng = random.Random(seed)  # noqa: S311
    boots = [
        percentile([samples[rng.randrange(n)] for _ in range(n)], 50.0)
        for _ in range(resamples)
    ]
    lo = percentile(boots, 2.5)
    hi = percentile(boots, 97.5)
    return ((hi - lo) / 2.0 / med) * 100.0


def off_spread_pct(off_samples: Sequence[float]) -> float | None:
    """Return the 95% bootstrap relative half-width (%) of off-vs-off noise."""
    return median_noise_pct(off_samples)


def required_repetitions(
    current_n: int, noise_pct: float, tolerance_pct: float
) -> int:
    """Estimate repetitions needed to bring noise below tolerance."""
    if tolerance_pct <= 0.0 or current_n < 1:
        return max(current_n + 1, 2)
    needed = math.ceil(current_n * (noise_pct / tolerance_pct) ** 2)
    return max(needed, current_n + 1)


def paired_diff_and_noise(
    samples: Sequence[float],
    off_samples: Sequence[float],
    *,
    seed: int = 0,
    resamples: int = 500,
) -> tuple[float, float | None]:
    """Return (median paired relative diff %, 95% bootstrap CI half-width %)."""
    paired = [
        ((s - o) / o) * 100.0
        for s, o in zip(samples, off_samples, strict=True)
        if o > 0.0
    ]
    if not paired:
        return 0.0, None
    med = percentile(paired, 50.0)
    n = len(paired)
    if n < MIN_SAMPLES_FOR_NOISE:
        return med, None
    if min(paired) == max(paired):
        return med, 0.0
    rng = random.Random(seed)  # noqa: S311
    boots = [
        percentile([paired[rng.randrange(n)] for _ in range(n)], 50.0)
        for _ in range(resamples)
    ]
    lo = percentile(boots, 2.5)
    hi = percentile(boots, 97.5)
    return med, (hi - lo) / 2.0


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
    """Evaluate a relative-tolerance row using paired within-round bootstrap noise."""
    tol_label = f"+/-{tolerance_pct:.0f}%" if symmetric else f"<=+{tolerance_pct:.0f}%"
    val = series.median_ms if metric == "median" else series.p95_ms
    off_val = off_series.median_ms if metric == "median" else off_series.p95_ms
    off_noise = median_noise_pct(off_series.samples_ms)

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
            off_noise_pct=off_noise,
            tolerance=tol_label,
            verdict="failed",
            note="; ".join(reasons),
        )

    if metric == "median" and series.count == off_series.count:
        diff, combined_noise = paired_diff_and_noise(
            series.samples_ms, off_series.samples_ms
        )
    else:
        diff = ((val - off_val) / off_val * 100.0) if off_val > 0.0 else 0.0
        cur_noise = median_noise_pct(series.samples_ms)
        combined_noise = (
            math.hypot(off_noise, cur_noise)
            if off_noise is not None and cur_noise is not None
            else None
        )

    if combined_noise is None:
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=diff,
            off_noise_pct=off_noise,
            tolerance=tol_label,
            verdict="not decidable",
            note="need >=2 rounds to measure noise",
        )

    measure = abs(diff) if symmetric else diff
    if measure - combined_noise > tolerance_pct:
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=diff,
            off_noise_pct=off_noise,
            tolerance=tol_label,
            verdict="failed",
            note=f"diff {diff:+.1f}% +/-{combined_noise:.1f}% exceeds {tol_label}",
        )
    if measure + combined_noise <= tolerance_pct:
        return ServiceRow(
            endpoint=endpoint,
            state=state,
            metric=metric,
            value=val,
            off_value=off_val,
            diff_pct=diff,
            off_noise_pct=off_noise,
            tolerance=tol_label,
            verdict="passed",
        )

    needed = required_repetitions(
        min(series.count, off_series.count), combined_noise, tolerance_pct
    )
    return ServiceRow(
        endpoint=endpoint,
        state=state,
        metric=metric,
        value=val,
        off_value=off_val,
        diff_pct=diff,
        off_noise_pct=off_noise,
        tolerance=tol_label,
        verdict="not decidable",
        note=(
            f"diff {diff:+.1f}% with noise +/-{combined_noise:.1f}% "
            f"(tol {tol_label}); need ~{needed} reps"
        ),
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
    noise = median_noise_pct(off_series.samples_ms) if off_series else None

    if series.failures > 0 or val is None:
        note = f"{series.failures} failed" if series.failures > 0 else "empty series"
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
    """Build a pass/fail row for memory, restart, busy-load or idle-slot checks."""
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


def verdict_exit_code(verdict: Verdict) -> int:
    """Map run verdict to process exit code (0 passed, 1 failed, 3 not decidable)."""
    if verdict == "passed":
        return EXIT_PASSED
    if verdict == "not decidable":
        return EXIT_NOT_DECIDABLE
    return EXIT_FAILED


def _fmt_num(val: float | None, decimals: int | None = None) -> str:
    if val is None:
        return "-"
    if decimals is not None:
        return f"{val:.{decimals}f}"
    prec = 2 if abs(val) < 10.0 else 1  # noqa: PLR2004
    return f"{val:.{prec}f}"


def format_worker_table(rows: Sequence[WorkerRow]) -> str:
    """Format worker-alone measurements as a Markdown table."""
    lines = [
        "| Case | Threads | Samples | Median (ms) | P95 (ms) | CPU s/job | Peak Mem (MiB) | Mem Source | Verdict |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for r in rows:
        samples_str = (
            f"{r.samples}" if r.failures == 0 else f"{r.samples} ({r.failures} fail)"
        )
        lines.append(
            f"| {r.case} | {r.threads} | {samples_str} "
            f"| {_fmt_num(r.median_ms)} | {_fmt_num(r.p95_ms)} "
            f"| {_fmt_num(r.cpu_sec_per_job, decimals=3)} | {_fmt_num(r.peak_mem_mib)} "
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


async def measure_worker_cases(
    *,
    worker_address: str,
    threads: int,
    reps: int,
    warmup: int = 1,
    cases: Sequence[str] = WORKER_CASES,
    peak_mem_mib: float | None = None,
    mem_source: str = "unavailable",
    cpu_sec_per_job: float | None = None,
) -> list[WorkerRow]:
    """Measure worker latency per task directly over the worker socket."""
    from src.http_policy import Deadline  # noqa: PLC0415
    from src.recognition.worker_client import WorkerClient  # noqa: PLC0415

    prepared = [(name, *_prepare_worker_case(name)) for name in cases]
    client = WorkerClient(worker_address)
    rows: list[WorkerRow] = []
    try:
        for name, task, images, labels, expected in prepared:
            samples: list[float] = []
            failures = 0
            for idx in range(warmup + reps):
                start = time.perf_counter()
                try:
                    res = await client.recognize(task, images, labels, Deadline(60.0))
                    validate_worker_scores(res.scores, expected)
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
    samples: dict[State, list[float]] = {s: [] for s in states}
    failures: dict[State, int] = dict.fromkeys(states, 0)
    errors: dict[State, list[str]] = {s: [] for s in states}

    for r in range(warmup + rounds):
        for state in rotated_states(states, r):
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
                    stats.failures += 1
                    stats.errors.append(f"unexpected outcome: {body.get('outcome')}")
            else:
                stats.failures += 1
                stats.errors.append(f"HTTP {resp.status_code}")
        except Exception as exc:
            if not stop.is_set():
                stats.failures += 1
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


async def wait_busy_idle(
    client: httpx.AsyncClient, timeout_s: float = IDLE_WAIT_TIMEOUT_S
) -> tuple[bool, str]:
    """Poll /ready until active == 0 and queued == 0 across all subsystems."""
    deadline = time.perf_counter() + timeout_s
    last_state = "no /ready response"
    while time.perf_counter() < deadline:
        try:
            resp = await client.get("/ready", timeout=2.0)
            if resp.status_code == 200:  # noqa: PLR2004
                data = resp.json()
                browser = data.get("browser", {})
                http = data.get("http", {})
                relay = data.get("relay", {})
                rec = data.get("recognition") or {}
                busy_counts = (
                    int(bool(browser.get("active"))),
                    int(browser.get("queued", 0)),
                    int(http.get("active", 0)),
                    int(http.get("queued", 0)),
                    int(relay.get("active", 0)),
                    int(relay.get("queued", 0)),
                    int(rec.get("active", 0)),
                    int(rec.get("queued", 0)),
                )
                last_state = f"counts={busy_counts}"
                if sum(busy_counts) == 0:
                    return True, "all active=0 queued=0"
        except Exception as exc:
            last_state = f"{type(exc).__name__}: {exc}"
        await asyncio.sleep(0.1)
    return False, f"not idle after {timeout_s:.0f}s ({last_state})"


def evaluate_busy_stats(
    stats: BusyStats, *, min_completed: int = MIN_BUSY_JOBS_DEFAULT
) -> ServiceRow:
    """Check that busy load had zero failures and at least min_completed jobs."""
    passed = stats.failures == 0 and stats.completed >= min_completed
    rate = f"{stats.jobs_per_sec:.1f} jobs/s"
    if stats.failures > 0:
        sample_err = stats.errors[0] if stats.errors else "unknown"
        note = (
            f"{stats.failures} failures (e.g. {sample_err}); "
            f"completed={stats.completed} ({rate})"
        )
    elif stats.completed < min_completed:
        note = f"only {stats.completed} completed (< {min_completed}, {rate})"
    else:
        note = f"{stats.completed} completed ({rate}), 0 failed"
    return evaluate_check(
        name="busy load (/v1/recognize)",
        value=float(stats.completed),
        passed=passed,
        tolerance=f">={min_completed} ok, 0 fail",
        note=note,
    )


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


Suite = Literal["http", "browser", "v1", "epub", "load", "all"]


def _endpoint_specs(
    fixture_url: str, suite: Suite
) -> list[tuple[str, bool, Callable[[httpx.AsyncClient], Awaitable[None]]]]:
    """Return (name, is_fast_p95, call_fn) for the requested service suite."""
    http_specs: list[tuple[str, bool, Callable[[httpx.AsyncClient], Awaitable[None]]]] = [
        ("/ready", True, lambda c: _check_status_get(c, "/ready")),
        (
            "/v1 (http)",
            True,
            lambda c: _check_status_post(
                c,
                "/v1",
                {"url": f"{fixture_url}/json", "transport": "http", "maxTimeout": 30},
                budget_s=35.0,
            ),
        ),
        (
            "/v1/relay",
            True,
            lambda c: _check_status_post(
                c,
                "/v1/relay",
                {"url": f"{fixture_url}/relay", "maxTimeout": 30000},
                budget_s=35.0,
            ),
        ),
    ]
    v1_spec = (
        "/v1 (browser)",
        False,
        lambda c: _check_status_post(
            c,
            "/v1",
            {"url": f"{fixture_url}/page", "transport": "browser", "maxTimeout": 60},
            budget_s=65.0,
        ),
    )
    epub_spec = (
        "/v1/epub",
        False,
        lambda c: _check_status_post(
            c,
            "/v1/epub",
            {"url": f"{fixture_url}/book/bench/edition.html", "maxTimeout": 60000},
            budget_s=65.0,
        ),
    )
    load_spec = (
        "/load",
        False,
        lambda c: _check_status_post(
            c,
            "/load",
            {"urls": [f"{fixture_url}/article"]},
            budget_s=65.0,
        ),
    )
    by_suite: dict[
        Suite, list[tuple[str, bool, Callable[[httpx.AsyncClient], Awaitable[None]]]]
    ] = {
        "http": http_specs,
        "v1": [v1_spec],
        "epub": [epub_spec],
        "load": [load_spec],
        "browser": [v1_spec, epub_spec, load_spec],
        "all": [*http_specs, v1_spec, epub_spec, load_spec],
    }
    return by_suite[suite]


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


def _append_endpoint_rows(
    rows: list[ServiceRow],
    *,
    name: str,
    is_fast: bool,
    results: dict[State, SeriesSummary],
    quick: bool,
) -> None:
    if is_fast:
        rows.extend(
            evaluate_absolute_p95(
                endpoint=name,
                state=state,
                series=results[state],
                off_series=results["off"],
            )
            for state in ("off", "busy", "unavailable")
        )
        if not quick:
            rows.append(
                evaluate_relative(
                    endpoint=name,
                    state="unavailable",
                    metric="median",
                    series=results["unavailable"],
                    off_series=results["off"],
                    tolerance_pct=UNAVAILABLE_MAX_DIFF_PCT,
                    symmetric=True,
                )
            )
    else:
        rows.append(
            evaluate_relative(
                endpoint=name,
                state="busy",
                metric="median",
                series=results["busy"],
                off_series=results["off"],
                tolerance_pct=BUSY_MAX_INCREASE_PCT,
                symmetric=False,
            )
        )
        if not quick:
            rows.append(
                evaluate_relative(
                    endpoint=name,
                    state="unavailable",
                    metric="median",
                    series=results["unavailable"],
                    off_series=results["off"],
                    tolerance_pct=UNAVAILABLE_MAX_DIFF_PCT,
                    symmetric=True,
                )
            )


async def run_service_benchmark(
    *,
    urls: dict[State, str],
    fixture_url: str,
    suite: Suite,
    rounds: int = 3,
    warmup: int = 1,
    min_busy_jobs: int = MIN_BUSY_JOBS_DEFAULT,
    restarts: dict[str, int] | None = None,
    quick: bool = False,
    fixture_engine: bool = False,
) -> dict[str, Any]:
    """Measure core service endpoints over HTTP across off, busy and unavailable."""
    small_png = make_synthetic_png(64, 64, seed=7)
    rec_payload = {
        "task": "classify",
        "image": base64.b64encode(small_png).decode("ascii"),
        "labels": ["a", "b", "c", "d"],
    }
    busy_stats = BusyStats()
    specs = _endpoint_specs(fixture_url, suite)
    rows: list[ServiceRow] = []
    request_failures = 0

    clients = {
        state: httpx.AsyncClient(base_url=url, trust_env=False)
        for state, url in urls.items()
    }
    try:
        for name, is_fast, call_fn in specs:

            async def _measure(
                state: State,
                fn: Callable[[httpx.AsyncClient], Awaitable[None]] = call_fn,
            ) -> tuple[float | None, str | None]:
                return await _measure_with_optional_busy(
                    state=state,
                    client=clients[state],
                    busy_client=clients["busy"],
                    rec_payload=rec_payload,
                    busy_stats=busy_stats,
                    call_fn=fn,
                )

            results = await run_interleaved(
                states=("off", "busy", "unavailable"),
                rounds=rounds,
                warmup=warmup,
                measure_fn=_measure,
            )
            request_failures += sum(s.failures for s in results.values())
            _append_endpoint_rows(
                rows, name=name, is_fast=is_fast, results=results, quick=quick
            )

        idle_ok, idle_note = await wait_busy_idle(clients["busy"])
    finally:
        for client in clients.values():
            await client.aclose()

    request_failures += busy_stats.failures
    rows.append(evaluate_busy_stats(busy_stats, min_completed=min_busy_jobs))
    rows.append(
        evaluate_check(
            name="/ready idle (busy)",
            value=0.0 if idle_ok else 1.0,
            passed=idle_ok,
            tolerance="active=0, queued=0 <=10s",
            note=idle_note,
        )
    )
    if restarts:
        rows.extend(
            evaluate_check(
                name=f"restarts ({cname})",
                value=float(count),
                passed=count == 0,
                tolerance="0",
                note="" if count == 0 else f"RestartCount={count}",
            )
            for cname, count in restarts.items()
        )

    scored_rows = [
        r
        for r in rows
        if not (fixture_engine and r.state == "busy" and "failed" not in r.note)
    ]
    verdict = overall_verdict([], scored_rows)
    return {
        "mode": f"service-{suite}",
        "quick": quick,
        "fixture_engine": fixture_engine,
        "request_failures": request_failures,
        "busy_recognition_completed": busy_stats.completed,
        "busy_recognition_failures": busy_stats.failures,
        "busy_jobs_per_sec": round(busy_stats.jobs_per_sec, 1),
        "verdict": verdict,
        "service_rows": [asdict(r) for r in rows],
        "table": format_service_table(rows),
    }


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_http_ready(url: str, timeout_s: float = 25.0) -> None:
    deadline = time.perf_counter() + timeout_s
    async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
        while time.perf_counter() < deadline:
            with contextlib.suppress(Exception):
                resp = await client.get("/ready", timeout=2.0)
                if resp.status_code == 200:  # noqa: PLR2004
                    return
            await asyncio.sleep(0.1)
    msg = f"Service at {url} did not become ready within {timeout_s:.1f}s"
    raise TimeoutError(msg)


def _terminate_processes(procs: Sequence[subprocess.Popen[Any]]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)


def _spawn_local_services(
    env_map: dict[State, dict[str, str]],
) -> list[subprocess.Popen[Any]]:
    script = str(Path(__file__).resolve())
    return [
        subprocess.Popen(  # noqa: S603
            [sys.executable, script, "--serve"],
            env=env_map[state],
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for state in ("off", "busy", "unavailable")
    ]


async def run_local_mock_benchmark(
    rounds: int = 5, warmup: int = 1, min_busy_jobs: int = MIN_BUSY_JOBS_DEFAULT
) -> dict[str, Any]:
    """Start 3 real uvicorn processes on loopback and run the HTTP service driver."""
    ports: dict[State, int] = {
        "off": _free_loopback_port(),
        "busy": _free_loopback_port(),
        "unavailable": _free_loopback_port(),
    }
    closed_worker_port = _free_loopback_port()
    procs: list[subprocess.Popen[Any]] = []
    try:
        with LocalFixtureServer() as fixture:
            base_env = os.environ.copy()
            base_env["HOST"] = "127.0.0.1"
            base_env["BYPARR_EPUB_ORIGIN"] = fixture.base_url
            base_env["LOG_LEVEL"] = "WARNING"

            env_map: dict[State, dict[str, str]] = {
                "off": base_env | {"PORT": str(ports["off"]), "RECOGNITION_BACKEND": "off"},
                "busy": base_env
                | {"PORT": str(ports["busy"]), "RECOGNITION_BACKEND": "mock"},
                "unavailable": base_env
                | {
                    "PORT": str(ports["unavailable"]),
                    "RECOGNITION_BACKEND": "worker",
                    "RECOGNITION_ADDRESS": f"tcp:127.0.0.1:{closed_worker_port}",
                },
            }
            procs = _spawn_local_services(env_map)

            urls = {s: f"http://127.0.0.1:{p}" for s, p in ports.items()}
            await asyncio.gather(*(_wait_http_ready(u) for u in urls.values()))
            return await run_service_benchmark(
                urls=urls,
                fixture_url=fixture.base_url,
                suite="http",
                rounds=rounds,
                warmup=warmup,
                min_busy_jobs=min_busy_jobs,
            )
    finally:
        _terminate_processes(procs)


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
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--offline-browser-binary", type=Path, default=None)
    parser.add_argument(
        "--part",
        choices=("local-mock", "wait-ready", "worker", "format-worker", "service"),
        default="local-mock",
    )
    parser.add_argument("--worker-address", default="unix:/run/byparr-recognition/worker.sock")
    parser.add_argument("--started-at", default=None)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--case", choices=WORKER_CASES, default=None)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--peak-mem-mib", type=float, default=None)
    parser.add_argument("--mem-source", default="unavailable")
    parser.add_argument("--cpu-sec-per-job", type=float, default=None)
    parser.add_argument("--start-time-ms", type=float, default=None)
    parser.add_argument("--input-file", type=Path, default=None)
    parser.add_argument("--restarts", type=int, default=0)
    parser.add_argument("--url-off", default="http://127.0.0.1:18191")
    parser.add_argument("--url-busy", default="http://127.0.0.1:18192")
    parser.add_argument("--url-unavailable", default="http://127.0.0.1:18193")
    parser.add_argument("--fixture-port", type=int, default=18190)
    parser.add_argument(
        "--suite", choices=("http", "browser", "v1", "epub", "load", "all"), default="all"
    )
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--fixture-engine", action="store_true")
    parser.add_argument("--min-busy-jobs", type=int, default=MIN_BUSY_JOBS_DEFAULT)
    parser.add_argument("--restarts-json", default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser.parse_args(argv)


def _handle_format_worker(args: argparse.Namespace) -> int:
    raw = json.loads(args.input_file.read_text(encoding="utf-8"))
    worker_rows = [WorkerRow(**item) for item in raw]
    checks: list[ServiceRow] = []
    if args.start_time_ms is not None:
        checks.append(
            evaluate_check(
                name="worker start time (ms)",
                value=args.start_time_ms,
                passed=args.start_time_ms <= args.timeout * 1000.0,
                tolerance=f"<={args.timeout:.0f} s",
            )
        )
    if args.peak_mem_mib is not None:
        checks.append(
            evaluate_check(
                name=f"worker peak memory ({args.mem_source})",
                value=args.peak_mem_mib,
                passed=args.peak_mem_mib < WORKER_MEM_MAX_MIB,
                tolerance=f"<{WORKER_MEM_MAX_MIB:.1f} MiB (80% of 1 GiB)",
            )
        )
    checks.append(
        evaluate_check(
            name="restarts (worker)",
            value=float(args.restarts),
            passed=args.restarts == 0,
            tolerance="0",
        )
    )
    verdict = overall_verdict(worker_rows, checks)
    print(format_worker_table(worker_rows))
    print()
    print(format_service_table(checks))
    print(f"\nOverall: {verdict}")
    return verdict_exit_code(verdict)


def _print_service_result(result: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(result["table"])
        if result.get("quick"):
            print(
                "\nNote: +/-5% unavailable rows omitted in quick mode; "
                "run service-http, service-v1, service-epub or service-load to decide them."
            )
        if result.get("fixture_engine"):
            print(
                "Note: WORKER_ENGINE=fixture is not representative for busy load; "
                "busy rows are informational and do not fail the run."
            )
        print(
            f"\nOverall: {result['verdict']} "
            f"(busy /v1/recognize: {result['busy_recognition_completed']} ok, "
            f"{result['busy_recognition_failures']} failed, "
            f"{result['busy_jobs_per_sec']:.1f} jobs/s)"
        )
    if result.get("request_failures", 0) > 0:
        return EXIT_REQUEST_FAILURE
    return verdict_exit_code(result["verdict"])


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    if args.serve:
        return _serve_main(args.offline_browser_binary)

    if args.part == "wait-ready":
        elapsed_ms = asyncio.run(
            wait_worker_ready(
                args.worker_address,
                timeout_s=args.timeout,
                started_at=args.started_at,
            )
        )
        print(f"{elapsed_ms:.1f}")
        return EXIT_PASSED

    if args.part == "format-worker":
        return _handle_format_worker(args)

    if args.part == "worker":
        selected = (args.case,) if args.case else WORKER_CASES
        rows = asyncio.run(
            measure_worker_cases(
                worker_address=args.worker_address,
                threads=args.threads,
                reps=args.rounds,
                warmup=args.warmup,
                cases=selected,
                peak_mem_mib=args.peak_mem_mib,
                mem_source=args.mem_source,
                cpu_sec_per_job=args.cpu_sec_per_job,
            )
        )
        verdict = overall_verdict(rows, [])
        if args.as_json:
            print(json.dumps([asdict(r) for r in rows]))
        else:
            print(format_worker_table(rows))
            print(f"\nOverall: {verdict}")
        return verdict_exit_code(verdict)

    if args.part == "service":
        restarts = json.loads(args.restarts_json) if args.restarts_json else None
        fixture_eng = args.fixture_engine or os.getenv("WORKER_ENGINE") == "fixture"
        with LocalFixtureServer(port=args.fixture_port) as fixture:
            result = asyncio.run(
                run_service_benchmark(
                    urls={
                        "off": args.url_off,
                        "busy": args.url_busy,
                        "unavailable": args.url_unavailable,
                    },
                    fixture_url=fixture.base_url,
                    suite=args.suite,
                    rounds=args.rounds,
                    warmup=args.warmup,
                    min_busy_jobs=args.min_busy_jobs,
                    restarts=restarts,
                    quick=args.quick,
                    fixture_engine=fixture_eng,
                )
            )
    else:
        result = asyncio.run(
            run_local_mock_benchmark(
                rounds=args.rounds,
                warmup=args.warmup,
                min_busy_jobs=args.min_busy_jobs,
            )
        )
    return _print_service_result(result, as_json=args.as_json)


if __name__ == "__main__":
    raise SystemExit(main())
