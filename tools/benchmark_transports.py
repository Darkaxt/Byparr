"""
Measure one Byparr transport in a fresh process against a local JSON fixture.

Run each mode in a separate process. Browser launches are real and counted;
the offline-only launcher disables public IP discovery. Linux RSS is a sampled
sum of the process tree, not unique/proportional memory or container RSS.
"""

# ruff: noqa: INP001, D107, D102, D105, D103, ANN002, ANN202, PT018, PLR2004, T201 - standalone fixture/operator conventions.

import argparse
import asyncio
import json
import os
import statistics
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

try:
    import httpx2
except ImportError:  # the runtime image carries only httpx
    import httpx as httpx2
from offline_browser import offline_browser

from main import app
from src import utils
from src.proxy import select_proxy


def process_tree_rss() -> int:
    """Read resident pages for the current process and its descendants."""
    processes = {}
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        try:
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            processes[int(path.name)] = (int(fields[1]), int(fields[21]))
        except OSError, ValueError, IndexError:
            continue
    members = {os.getpid()}
    while True:
        expanded = members | {
            pid for pid, (parent, _) in processes.items() if parent in members
        }
        if expanded == members:
            break
        members = expanded
    return sum(processes.get(pid, (0, 0))[1] for pid in members) * os.sysconf(
        "SC_PAGE_SIZE"
    )


class MemorySampler:
    """Sample peak summed process-tree RSS over a group of operations."""

    def __init__(self):
        self.baseline = process_tree_rss()
        self.peak = self.baseline
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.sample, daemon=True)

    def sample(self):
        while not self.stop.is_set():
            self.peak = max(self.peak, process_tree_rss())
            self.stop.wait(0.025)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()
        self.peak = max(self.peak, process_tree_rss())

    def report(self):
        return {
            "baseline_mib": round(self.baseline / 2**20, 1),
            "peak_mib": round(self.peak / 2**20, 1),
            "increase_mib": round((self.peak - self.baseline) / 2**20, 1),
        }


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        data = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


async def measure(mode: str, url: str, sequential: int, parallel: int, launches: list):
    """Measure first request, sequential requests and a simultaneous batch."""
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://benchmark"
    ) as client:

        async def call():
            start = time.perf_counter()
            result = await client.post(
                "/v1", json={"url": url, "transport": mode, "maxTimeout": 60}
            )
            result.raise_for_status()
            solution = result.json()["solution"]
            assert solution["status"] == 200 and json.loads(solution["response"]) == {
                "ok": True
            }
            return (time.perf_counter() - start) * 1000

        with MemorySampler() as cold_memory:
            cold = await call()
        with MemorySampler() as warm_memory:
            warm = [await call() for _ in range(sequential)]
        with MemorySampler() as parallel_memory:
            before = time.perf_counter()
            concurrent = await asyncio.gather(*(call() for _ in range(parallel)))
            wall = (time.perf_counter() - before) * 1000

        status = (await client.get("/ready")).json()
        assert not status["browser"]["active"] and status["browser"]["queued"] == 0
        assert status["http"]["active"] == status["http"]["queued"] == 0
        return {
            "transport": mode,
            "cold_ms": round(cold, 1),
            "warm_ms": [round(x, 1) for x in warm],
            "warm_median_ms": round(statistics.median(warm), 1),
            "concurrent_ms": [round(x, 1) for x in concurrent],
            "concurrent_wall_ms": round(wall, 1),
            "cold_rss": cold_memory.report(),
            "warm_rss": warm_memory.report(),
            "concurrent_rss": parallel_memory.report(),
            "browser_launches": len(launches),
            "requests": 1 + sequential + parallel,
        }


@contextmanager
def no_browser():
    """Never start a browser for the ordinary HTTP/auto fixture."""
    with patch.object(
        utils,
        "InvisiblePlaywright",
        side_effect=AssertionError("Unexpected browser launch"),
    ) as launcher:
        yield []
        launcher.assert_not_called()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["browser", "http", "auto"], required=True)
    parser.add_argument(
        "--binary",
        type=Path,
        help="Preinstalled reviewed Firefox binary",
    )
    parser.add_argument("--true-headless", action="store_true")
    parser.add_argument("--sequential", type=int, default=3)
    parser.add_argument("--parallel", type=int, default=4)
    args = parser.parse_args()
    if select_proxy() is not None:
        parser.error("Unset configured proxy for the local fixture")
    if args.mode == "browser" and args.binary is None:
        parser.error(
            "Browser mode requires a reviewed binary and an egress-isolated environment"
        )
    if args.sequential < 1 or args.parallel < 1:
        parser.error("Request counts must be positive")
    fixture = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    worker = threading.Thread(target=fixture.serve_forever, daemon=True)
    worker.start()
    try:
        with (
            offline_browser(args.binary, true_headless=args.true_headless)
            if args.mode == "browser"
            else no_browser()
        ) as launches:
            result = asyncio.run(
                measure(
                    args.mode,
                    f"http://127.0.0.1:{fixture.server_port}/",
                    args.sequential,
                    args.parallel,
                    launches,
                )
            )
        print(json.dumps(result, indent=2))
    finally:
        fixture.shutdown()
        fixture.server_close()
        worker.join()


if __name__ == "__main__":
    main()
