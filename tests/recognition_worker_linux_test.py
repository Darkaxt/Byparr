"""Tests for the recognition worker's Unix sockets, signals and memory limit on Linux."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

import pytest

from recognition_worker.engines.fixture import (
    FIXTURE_CLASSIFY_BYTES,
    FIXTURE_IGNORE_CANCEL_BYTES,
)
from recognition_worker.protocol import encode_frame, read_frame
from recognition_worker.server import WorkerServer
from tests.recognition_worker_test import (
    MAX_SIGTERM_SECONDS,
    _pid_exists,
    _send_and_read,
    _wait_until_ready,
)


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Unix sockets and SIGTERM lifecycle tests run in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_stale_socket_and_sigterm(tmp_path: Path) -> None:
    """Stale Unix socket is replaced; live socket is not; SIGTERM exits within 5 s."""
    sock_path = tmp_path / "worker.sock"

    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(sock_path))
    stale.close()
    assert sock_path.exists()

    env = dict(os.environ)
    env["WORKER_ADDRESS"] = f"unix:{sock_path}"
    env["WORKER_ENGINE"] = "fixture"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "recognition_worker",
        env=env,
    )
    try:
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(sock_path)),
                    timeout=1.0,
                )
                writer.write(encode_frame({"v": 1, "op": "probe"}))
                await writer.drain()
                raw = await read_frame(reader, max_seconds=1.0)
                writer.close()
                await writer.wait_closed()
                if json.loads(raw.decode("utf-8"))["status"] == "ok":
                    ready = True
                    break
            except OSError:
                await asyncio.sleep(0.05)
        assert ready

        second = WorkerServer(f"unix:{sock_path}", "fixture")
        with pytest.raises(RuntimeError, match="socket_in_use"):
            await second.start()

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), timeout=MAX_SIGTERM_SECONDS)
        assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
        assert not sock_path.exists()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Unix socket backlog test runs in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_full_backlog_and_regular_file_not_removed(tmp_path: Path) -> None:
    """Regular file and live Unix socket with full backlog are not removed."""
    reg_file = tmp_path / "not-a-socket"
    reg_file.write_text("keep", encoding="utf-8")
    with pytest.raises(RuntimeError, match="path_not_socket"):
        await WorkerServer(f"unix:{reg_file}", "fixture").start()
    assert reg_file.exists()

    busy_sock_path = tmp_path / "backlog.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(busy_sock_path))
    listener.listen(1)
    fillers: list[socket.socket] = []
    try:
        for _ in range(16):
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(0.0)
            with contextlib.suppress(BlockingIOError, OSError):
                cli.connect(str(busy_sock_path))
            fillers.append(cli)
        with pytest.raises(RuntimeError, match="socket_in_use"):
            await WorkerServer(f"unix:{busy_sock_path}", "fixture").start()
        assert busy_sock_path.exists()
    finally:
        for cli in fillers:
            cli.close()
        listener.close()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="SIGTERM lifecycle test runs in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_sigterm_during_ignore_cancel_job(tmp_path: Path) -> None:
    """SIGTERM during a stuck job exits within 5 s and removes the socket."""
    sock_path = tmp_path / "sigterm.sock"
    env = dict(os.environ)
    env["WORKER_ADDRESS"] = f"unix:{sock_path}"
    env["WORKER_ENGINE"] = "fixture"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "recognition_worker",
        env=env,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                r, w = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(sock_path)),
                    timeout=1.0,
                )
                w.write(encode_frame({"v": 1, "op": "probe"}))
                await w.drain()
                raw = await read_frame(r, max_seconds=1.0)
                w.close()
                await w.wait_closed()
                if json.loads(raw.decode("utf-8"))["status"] == "ok":
                    break
            except OSError:
                await asyncio.sleep(0.05)

        _r_job, w_job = await asyncio.wait_for(
            asyncio.open_unix_connection(str(sock_path)),
            timeout=2.0,
        )
        w_job.write(
            encode_frame(
                {
                    "v": 1,
                    "op": "recognize",
                    "task": "classify",
                    "labels": ["a", "b"],
                    "images": [len(FIXTURE_IGNORE_CANCEL_BYTES)],
                    "deadlineMs": 30000,
                }
            )
        )
        w_job.write(FIXTURE_IGNORE_CANCEL_BYTES)
        await w_job.drain()
        await asyncio.sleep(0.1)

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), timeout=MAX_SIGTERM_SECONDS)
        assert time.monotonic() - t0 < MAX_SIGTERM_SECONDS
        assert not sock_path.exists()
        w_job.close()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="SIGKILL PDEATHSIG test runs in the Linux container",
)
@pytest.mark.asyncio
async def test_linux_sigkill_kills_child(tmp_path: Path) -> None:
    """SIGKILL of the main process kills the child within 2 s."""
    sock_kill = tmp_path / "sigkill.sock"
    env = dict(os.environ)
    env["WORKER_ADDRESS"] = f"unix:{sock_kill}"
    env["WORKER_ENGINE"] = "fixture"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "recognition_worker",
        env=env,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stderr is not None
        child_pid = 0
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and child_pid == 0:
            line = await asyncio.wait_for(proc.stderr.readline(), timeout=2.0)
            text = line.decode("utf-8", errors="ignore")
            if "child_ready pid=" in text:
                child_pid = int(text.split("child_ready pid=")[1].split()[0])
        assert child_pid > 0

        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline and _pid_exists(child_pid):  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        assert not _pid_exists(child_pid)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def _has_bounded_cgroup_memory(max_bytes: int = 2 * 1024 * 1024 * 1024) -> bool:
    """Return True only on Linux when cgroup memory.max is a finite limit <= max_bytes."""
    if sys.platform != "linux":
        return False
    try:
        raw = Path("/sys/fs/cgroup/memory.max").read_text(encoding="utf-8").strip()
        limit = int(raw)
    except (OSError, ValueError):
        return False
    return 0 < limit <= max_bytes


@pytest.mark.skipif(
    not _has_bounded_cgroup_memory(),
    reason="OOM killer test requires Linux cgroup memory.max <= 2 GiB",
)
@pytest.mark.asyncio
async def test_linux_oom_kills_child_supervisor_survives() -> None:
    """Unbounded allocation kills only the child; supervisor answers probes and recovers."""
    from recognition_worker.engines.fixture import FIXTURE_OOM_BYTES  # noqa: PLC0415

    server = WorkerServer("tcp:127.0.0.1:0", "fixture", initial_backoff=0.1)
    await server.start()
    try:
        addr = server.bound_address
        await _wait_until_ready(addr, max_seconds=10.0)
        old_pid = server.child_pid
        assert old_pid is not None

        oom_resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [len(FIXTURE_OOM_BYTES)],
                "deadlineMs": 30000,
            },
            [FIXTURE_OOM_BYTES],
            max_seconds=30.0,
        )
        assert oom_resp["status"] == "failed"
        assert not _pid_exists(old_pid)

        probe = await _send_and_read(addr, {"v": 1, "op": "probe"}, max_seconds=2.0)
        assert probe["status"] in {"starting", "ok"}

        await _wait_until_ready(addr, max_seconds=10.0)
        assert server.child_pid is not None
        assert server.child_pid != old_pid

        ok_resp = await _send_and_read(
            addr,
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["cat", "dog"],
                "images": [len(FIXTURE_CLASSIFY_BYTES)],
                "deadlineMs": 5000,
            },
            [FIXTURE_CLASSIFY_BYTES],
            max_seconds=5.0,
        )
        assert ok_resp["status"] == "ok"
        assert ok_resp["scores"] == [0.91, 0.09]
    finally:
        await server.stop()
