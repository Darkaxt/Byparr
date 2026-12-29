"""Unit and local mock integration tests for tools/release/recognition_bench.py."""

# ruff: noqa: PLR2004

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools" / "release") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools" / "release"))

import recognition_bench as rb  # noqa: E402


def test_percentile_empty_raises() -> None:
    """Empty series must raise ValueError rather than silently returning 0."""
    with pytest.raises(ValueError, match="empty"):
        rb.percentile([], 50.0)


def test_percentile_values() -> None:
    """Median and p95 use linear interpolation on sorted values."""
    assert rb.percentile([10.0], 50.0) == 10.0
    assert rb.percentile([10.0, 20.0, 30.0, 40.0], 50.0) == 25.0
    assert rb.percentile([0.0, 100.0], 95.0) == 95.0


def test_evaluate_relative_empty_series_fails() -> None:
    """An empty series always produces a failed verdict."""
    row = rb.evaluate_relative(
        endpoint="/v1 (browser)",
        state="busy",
        metric="median",
        series=rb.SeriesSummary(samples_ms=[]),
        off_series=rb.SeriesSummary(samples_ms=[100.0, 101.0, 99.0]),
        tolerance_pct=15.0,
        symmetric=False,
    )
    assert row.verdict == "failed"
    assert "empty" in row.note


def test_evaluate_relative_failed_request_fails() -> None:
    """Any failed request causes the row and overall run to fail."""
    row = rb.evaluate_relative(
        endpoint="/v1 (browser)",
        state="busy",
        metric="median",
        series=rb.SeriesSummary(samples_ms=[100.0, 101.0], failures=1),
        off_series=rb.SeriesSummary(samples_ms=[100.0, 101.0, 99.0]),
        tolerance_pct=15.0,
        symmetric=False,
    )
    assert row.verdict == "failed"
    assert "1 failed" in row.note
    assert rb.overall_verdict([], [row]) == "failed"


def test_evaluate_relative_noise_above_tolerance_is_not_decidable() -> None:
    """When off-vs-off noise exceeds tolerance, verdict is 'not decidable' with needed reps."""
    # High variance off series: median 100, stdev ~40 -> 95% half-width >> 5%
    off = rb.SeriesSummary(samples_ms=[60.0, 100.0, 140.0, 100.0])
    unavail = rb.SeriesSummary(samples_ms=[101.0, 102.0, 100.0, 101.0])
    row = rb.evaluate_relative(
        endpoint="/v1 (browser)",
        state="unavailable",
        metric="median",
        series=unavail,
        off_series=off,
        tolerance_pct=5.0,
        symmetric=True,
    )
    assert row.verdict == "not decidable"
    assert row.off_noise_pct is not None
    assert row.off_noise_pct > 5.0
    assert "need ~" in row.note
    assert rb.overall_verdict([], [row]) == "not decidable"


def test_evaluate_relative_passed_and_failed_bounds() -> None:
    """Low-noise series passes within tolerance and fails above it."""
    off = rb.SeriesSummary(samples_ms=[100.0, 100.5, 99.5, 100.0, 100.2])
    busy_ok = rb.SeriesSummary(samples_ms=[110.0, 111.0, 109.0, 110.5, 110.0])
    busy_bad = rb.SeriesSummary(samples_ms=[120.0, 121.0, 119.0, 120.5, 120.0])

    ok_row = rb.evaluate_relative(
        endpoint="/v1/epub",
        state="busy",
        metric="median",
        series=busy_ok,
        off_series=off,
        tolerance_pct=15.0,
        symmetric=False,
    )
    bad_row = rb.evaluate_relative(
        endpoint="/v1/epub",
        state="busy",
        metric="median",
        series=busy_bad,
        off_series=off,
        tolerance_pct=15.0,
        symmetric=False,
    )
    assert ok_row.verdict == "passed"
    assert bad_row.verdict == "failed"


def test_evaluate_absolute_p95() -> None:
    """Fast endpoints pass under 100 ms p95 and fail at/above 100 ms or on error."""
    ok = rb.evaluate_absolute_p95(
        endpoint="/ready",
        state="busy",
        series=rb.SeriesSummary(samples_ms=[5.0, 10.0, 15.0]),
    )
    slow = rb.evaluate_absolute_p95(
        endpoint="/ready",
        state="busy",
        series=rb.SeriesSummary(samples_ms=[50.0, 105.0]),
    )
    errored = rb.evaluate_absolute_p95(
        endpoint="/ready",
        state="busy",
        series=rb.SeriesSummary(samples_ms=[5.0], failures=1),
    )
    assert ok.verdict == "passed"
    assert slow.verdict == "failed"
    assert errored.verdict == "failed"


def test_markdown_tables_render() -> None:
    """Worker and service tables produce valid GFM Markdown."""
    w_table = rb.format_worker_table(
        [
            rb.WorkerRow(
                case="classify-4-small",
                threads=2,
                samples=5,
                failures=0,
                median_ms=12.3,
                p95_ms=18.9,
                cpu_sec_per_job=0.02,
                peak_mem_mib=210.5,
                mem_source="cgroup:memory.peak",
                verdict="passed",
            )
        ]
    )
    assert "| classify-4-small | 2 | 5 | 12.3 | 18.9 |" in w_table

    s_table = rb.format_service_table(
        [
            rb.ServiceRow(
                endpoint="/ready",
                state="busy",
                metric="p95",
                value=4.2,
                off_value=3.8,
                diff_pct=None,
                off_noise_pct=1.2,
                tolerance="<100 ms",
                verdict="passed",
            )
        ]
    )
    assert "| /ready | busy | p95 | 4.2 | 3.8 |" in s_table


def test_interleaved_discards_warmup() -> None:
    """Interleaved runner executes states in turn and discards warmup rounds."""
    order: list[str] = []

    async def fake_measure(state: rb.State) -> tuple[float | None, str | None]:
        order.append(state)
        return (10.0 if len(order) > 3 else 999.0), None

    res = asyncio.run(
        rb.run_interleaved(
            states=("off", "busy", "unavailable"),
            rounds=2,
            warmup=1,
            measure_fn=fake_measure,
        )
    )
    assert order == [
        "off",
        "busy",
        "unavailable",
        "off",
        "busy",
        "unavailable",
        "off",
        "busy",
        "unavailable",
    ]
    assert res["off"].samples_ms == [10.0, 10.0]
    assert res["busy"].samples_ms == [10.0, 10.0]


def test_local_mock_benchmark_runs_over_http() -> None:
    """Local mock benchmark runs fixture server, load loop and timing without a browser."""
    result = asyncio.run(
        asyncio.wait_for(rb.run_local_mock_benchmark(rounds=3, warmup=1), timeout=30.0)
    )
    assert result["mode"] == "local-mock"
    assert result["busy_recognition_requests"] >= 1
    assert result["verdict"] == "passed"
    assert "| /ready |" in result["table"]
    assert "| /v1 (http) |" in result["table"]
