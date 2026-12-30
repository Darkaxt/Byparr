"""Unit and local HTTP integration tests for tools/release/recognition_bench.py."""

# ruff: noqa: PLR2004

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import struct
import subprocess
import sys
from collections.abc import Iterator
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


def test_failed_calls_are_counted_and_shown() -> None:
    """A series keeps its good samples beside its errors; an empty one has no figures."""
    series = rb.SeriesSummary()
    assert rb.format_row("/ready | off", series) == "| /ready | off | 0 | 0 | - | - |"
    series.add(10.0, None)
    series.add(20.0, None)
    series.add(None, "HTTP 503")
    assert rb.format_row("/ready | off", series) == (
        "| /ready | off | 2 | 1 | 15.00 | 19.50 |"
    )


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


def test_parse_rfc3339_started_at() -> None:
    """Docker State.StartedAt nanosecond timestamps parse cleanly."""
    ts = rb._parse_rfc3339_ts("2026-12-30T00:36:43.123456789Z")  # noqa: SLF001
    assert ts is not None
    assert ts > 1_700_000_000.0
    assert rb._parse_rfc3339_ts("0001-01-01T00:00:00Z") is None  # noqa: SLF001


async def _wait_http_ready(url: str) -> None:
    async with asyncio.timeout(30), rb.httpx.AsyncClient(trust_env=False) as client:
        while True:
            with contextlib.suppress(rb.httpx.HTTPError):
                if (await client.get(f"{url}/ready", timeout=2)).status_code == 200:
                    return
            await asyncio.sleep(0.1)


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


@pytest.fixture
def services() -> Iterator[dict[str, str]]:
    """Serve main.py three times on loopback: worker off, mock and unreachable."""
    ports = {state: _free_port() for state in rb.STATES}
    settings = {
        "off": {"RECOGNITION_BACKEND": "off"},
        "busy": {"RECOGNITION_BACKEND": "mock"},
        "unavailable": {
            "RECOGNITION_BACKEND": "worker",
            "RECOGNITION_ADDRESS": f"tcp:127.0.0.1:{_free_port()}",
        },
    }
    common = {**os.environ, "HOST": "127.0.0.1", "LOG_LEVEL": "WARNING"}
    processes = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, rb.__file__, "--serve"],
            env={**common, "PORT": str(ports[state]), **settings[state]},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for state in rb.STATES
    ]
    try:
        yield {state: f"http://127.0.0.1:{port}" for state, port in ports.items()}
    finally:
        for process in processes:
            process.kill()
        for process in processes:
            process.wait(timeout=5)


def test_service_measurement_over_real_http(
    services: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    """The endpoints without a browser are measured in all three states."""

    async def measure(fixture_url: str) -> tuple:
        await asyncio.gather(*map(_wait_http_ready, services.values()))
        calls = rb._endpoint_calls(fixture_url)  # noqa: SLF001
        fast = {name: calls[name] for name in ("/ready", "/v1 (http)", "/v1/relay")}
        return await rb.measure_service(urls=services, calls=fast, rounds=3, warmup=1)

    with rb.LocalFixtureServer() as fixture:
        results, busy = asyncio.run(
            asyncio.wait_for(measure(fixture.base_url), timeout=50)
        )
    for by_state in results.values():
        for series in by_state.values():
            assert (series.count, series.errors) == (3, [])
    assert busy.completed
    assert not busy.errors
    rb.print_service_table(results, busy)
    table = capsys.readouterr().out
    assert "| /v1/relay | unavailable | 3 | 0 |" in table
    assert f"Recognition while busy: {busy.completed} jobs, 0 failed" in table


@pytest.mark.parametrize("errors", [["HTTP 503"], []])
def test_exit_status_tells_only_whether_a_request_failed(
    errors: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Slow figures are no failure; a failed request is exit status 1."""

    async def measured(*_args: object, **_kwargs: object) -> rb.SeriesSummary:
        return rb.SeriesSummary([90_000.0], errors)

    monkeypatch.setattr(rb, "measure_worker_case", measured)
    assert rb.main(["--part", "worker"]) == len(errors)
    assert f"| 1 | {len(errors)} | 90000.00 |" in capsys.readouterr().out
