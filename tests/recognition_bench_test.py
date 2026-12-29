"""Unit and local HTTP integration tests for tools/release/recognition_bench.py."""

# ruff: noqa: PLR2004

from __future__ import annotations

import asyncio
import struct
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
    """When combined bootstrap noise makes a diff above tolerance undecidable, return not decidable."""
    # Diff is +10% (above 5% tolerance), but off noise is ~40% -> diff - noise < 5% -> not decidable
    off = rb.SeriesSummary(samples_ms=[60.0, 100.0, 140.0, 100.0])
    unavail = rb.SeriesSummary(samples_ms=[110.0, 111.0, 109.0, 110.0])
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
    assert rb.verdict_exit_code("not decidable") == 3


def test_evaluate_relative_passed_and_failed_bounds() -> None:
    """Low-noise series passes when diff + noise <= tol and fails when diff - noise > tol."""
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
    assert rb.verdict_exit_code("passed") == 0
    assert rb.verdict_exit_code("failed") == 1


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


def test_largest_payloads_match_r24_and_r43_bounds() -> None:
    """Point 5: largest classify and similarity payloads fit R2.4 and R4.3 limits."""
    images, labels = rb.build_largest_classify_payload()
    assert len(images) == 1
    assert 1_500_000 <= len(images[0]) <= rb.MAX_IMAGE_BYTES
    w, h = struct.unpack(">II", images[0][16:24])
    assert w == rb.LARGE_WIDTH
    assert h == rb.LARGE_HEIGHT
    assert w * h <= 16_000_000
    assert len(labels) == 32
    assert len(set(labels)) == 32
    assert all(len(label) == 100 for label in labels)

    sim_images = rb.build_largest_similarity_payload()
    assert len(sim_images) == 17
    total_size = sum(len(img) for img in sim_images)
    assert 3_000_000 <= total_size <= rb.MAX_TOTAL_IMAGE_BYTES
    for img in sim_images:
        sw, sh = struct.unpack(">II", img[16:24])
        assert sw == rb.LARGE_WIDTH
        assert sh == rb.LARGE_HEIGHT


def test_validate_worker_scores_rejects_bad_results() -> None:
    """Point 6: wrong score count, non-finite or out-of-range scores must fail."""
    rb.validate_worker_scores([0.1, 0.9], 2)
    with pytest.raises(ValueError, match="Expected 2"):
        rb.validate_worker_scores([0.5], 2)
    with pytest.raises(ValueError, match="out of"):
        rb.validate_worker_scores([1.2, 0.1], 2)
    with pytest.raises(ValueError, match="out of"):
        rb.validate_worker_scores([float("nan"), 0.1], 2)


def test_evaluate_busy_stats_catches_failures_and_low_volume() -> None:
    """Point 7: busy loop failures or fewer than 5 completed jobs fail the run."""
    ok = rb.evaluate_busy_stats(rb.BusyStats(completed=5, failures=0))
    too_few = rb.evaluate_busy_stats(rb.BusyStats(completed=4, failures=0))
    had_err = rb.evaluate_busy_stats(
        rb.BusyStats(completed=10, failures=1, errors=["HTTP 503"])
    )
    assert ok.verdict == "passed"
    assert too_few.verdict == "failed"
    assert had_err.verdict == "failed"
    assert "HTTP 503" in had_err.note


def test_markdown_tables_render_three_decimal_cpu() -> None:
    """Worker table formats CPU s/job to 3 decimals and renders valid GFM."""
    w_table = rb.format_worker_table(
        [
            rb.WorkerRow(
                case="classify-4-small",
                threads=2,
                samples=5,
                failures=0,
                median_ms=12.3,
                p95_ms=18.9,
                cpu_sec_per_job=0.025,
                peak_mem_mib=210.5,
                mem_source="cgroup:memory.peak",
                verdict="passed",
            )
        ]
    )
    assert "| classify-4-small | 2 | 5 | 12.3 | 18.9 | 0.025 | 210.5 |" in w_table

    s_table = rb.format_service_table(
        [
            rb.ServiceRow(
                endpoint="/ready",
                state="unavailable",
                metric="median",
                value=2.21,
                off_value=2.14,
                diff_pct=3.3,
                off_noise_pct=1.2,
                tolerance="+/-5%",
                verdict="passed",
            )
        ]
    )
    assert "| /ready | unavailable | median | 2.21 | 2.14 | +3.3% |" in s_table


def test_interleaved_rotates_and_discards_warmup() -> None:
    """Interleaved runner rotates state order each round and discards warmup."""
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
        "busy",
        "unavailable",
        "off",
        "unavailable",
        "off",
        "busy",
    ]
    assert res["off"].samples_ms == [10.0, 10.0]
    assert res["busy"].samples_ms == [10.0, 10.0]


def test_paired_within_round_removes_machine_drift() -> None:
    """Paired within-round comparison removes shared host drift from noise."""
    # Host drifts from 100 ms to 200 ms across rounds, but unavailable is always +2%
    off = rb.SeriesSummary(samples_ms=[100.0, 125.0, 150.0, 175.0, 200.0])
    unavail = rb.SeriesSummary(samples_ms=[102.0, 127.5, 153.0, 178.5, 204.0])
    row = rb.evaluate_relative(
        endpoint="/v1/epub",
        state="unavailable",
        metric="median",
        series=unavail,
        off_series=off,
        tolerance_pct=5.0,
        symmetric=True,
    )
    assert row.verdict == "passed"
    assert row.diff_pct == pytest.approx(2.0)


def test_parse_rfc3339_started_at() -> None:
    """Docker State.StartedAt nanosecond timestamps parse cleanly."""
    ts = rb._parse_rfc3339_ts("2026-12-30T00:36:43.123456789Z")  # noqa: SLF001
    assert ts is not None
    assert ts > 1_700_000_000.0
    assert rb._parse_rfc3339_ts("0001-01-01T00:00:00Z") is None  # noqa: SLF001


def test_local_mock_benchmark_runs_over_real_http() -> None:
    """Point 8: local benchmark starts 3 uvicorn processes and runs over real HTTP."""
    result = asyncio.run(
        asyncio.wait_for(
            rb.run_local_mock_benchmark(rounds=3, warmup=1, min_busy_jobs=5),
            timeout=60.0,
        )
    )
    assert result["mode"] == "service-http"
    assert result["request_failures"] == 0
    assert result["busy_recognition_completed"] >= 5
    assert result["busy_recognition_failures"] == 0
    checks = {
        row["endpoint"]: row["verdict"]
        for row in result["service_rows"]
        if row["metric"] == "check"
    }
    assert checks["busy load (/v1/recognize)"] == "passed"
    assert checks["/ready idle (busy)"] == "passed"
    assert "| /ready |" in result["table"]
    assert "| /v1 (http) |" in result["table"]
    assert "| /v1/relay |" in result["table"]
    assert "| /ready idle (busy) |" in result["table"]
