"""Tests for the recognition worker image, Compose overlay, and container isolation."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = ROOT / "Dockerfile.recognition"
COMPOSE_BASE_PATH = ROOT / "compose.yaml"
COMPOSE_OVERLAY_PATH = ROOT / "compose.recognition.yaml"
EXPECTED_CPUS = 2.0
EXPECTED_CPU_SHARES = 256
EXPECTED_PIDS_LIMIT = 64
EXPECTED_UID = 1000
TMP_MOUNT_PREFIX = "/tmp:"  # noqa: S108 - container tmpfs mount specification

_DIGEST_RE = re.compile(
    r"^FROM\s+python:3\.14-slim@sha256:[0-9a-f]{64}\s*$",
    re.MULTILINE,
)


def _in_worker_container() -> bool:
    """Return True when running inside the Linux recognition worker container."""
    return (
        sys.platform == "linux"
        and Path("/app/recognition_worker").is_dir()
        and Path("/proc/self/status").is_file()
        and os.environ.get("WORKER_ADDRESS", "").startswith("unix:")
    )


def test_dockerfile_recognition_pinned_and_offline() -> None:
    """Dockerfile.recognition pins python:3.14-slim by digest and installs offline."""
    if not DOCKERFILE_PATH.is_file():
        pytest.skip("Dockerfile.recognition not mounted in container")
    text = DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert _DIGEST_RE.search(text), "Base image must be python:3.14-slim pinned by sha256"
    assert "--no-index" in text
    assert "--require-hashes" in text
    assert "--only-binary=:all:" in text
    assert "USER 1000" in text
    assert "HOME=/tmp" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text
    assert "PYTHONUNBUFFERED=1" in text
    assert "HEALTHCHECK NONE" in text
    assert "COPY recognition_worker/ /app/recognition_worker/" in text
    assert 'ENTRYPOINT ["python", "-m", "recognition_worker"]' in text
    assert "COPY tests" not in text
    assert "COPY models" not in text


def test_compose_overlay_isolation_and_minimal_diff() -> None:
    """compose.recognition.yaml enforces R4.1 isolation and touches only expected keys."""
    if not COMPOSE_OVERLAY_PATH.is_file() or not COMPOSE_BASE_PATH.is_file():
        pytest.skip("Compose files not mounted in container")
    yaml = pytest.importorskip("yaml")

    base = yaml.safe_load(COMPOSE_BASE_PATH.read_text(encoding="utf-8"))
    overlay = yaml.safe_load(COMPOSE_OVERLAY_PATH.read_text(encoding="utf-8"))

    assert set(base["services"]) == {"byparr"}
    assert set(overlay["services"]) == {"byparr", "byparr-recognition"}

    # Overlay changes only environment, volumes, and depends_on on byparr.
    byparr_overlay = overlay["services"]["byparr"]
    assert set(byparr_overlay) == {"environment", "volumes", "depends_on"}
    assert byparr_overlay["environment"] == {
        "RECOGNITION_BACKEND": "worker",
        "RECOGNITION_ADDRESS": "unix:/run/byparr-recognition/worker.sock",
    }
    assert byparr_overlay["volumes"] == [
        "recognition-socket:/run/byparr-recognition:ro"
    ]
    assert byparr_overlay["depends_on"] == {
        "byparr-recognition": {"condition": "service_started"}
    }

    # Worker service enforces every R4.1 isolation and resource property.
    worker = overlay["services"]["byparr-recognition"]
    assert "${RECOGNITION_IMAGE:?" in worker["image"]
    assert worker["network_mode"] == "none"
    assert worker["read_only"] is True
    assert worker["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in worker["security_opt"]
    assert worker["user"] == "1000:1000"
    assert float(worker["cpus"]) == EXPECTED_CPUS
    assert worker["cpu_shares"] == EXPECTED_CPU_SHARES
    assert worker["mem_limit"] == "1g"
    assert worker["memswap_limit"] == "1g"
    assert worker["pids_limit"] == EXPECTED_PIDS_LIMIT
    assert worker["restart"] == "unless-stopped"
    assert worker["stop_grace_period"] == "10s"
    assert worker["logging"]["driver"] == "json-file"
    assert "max-size" in worker["logging"]["options"]
    assert "max-file" in worker["logging"]["options"]
    assert any(entry.startswith(TMP_MOUNT_PREFIX) for entry in worker["tmpfs"])

    worker_vols = worker["volumes"]
    assert "recognition-socket:/run/byparr-recognition" in worker_vols
    assert any(
        "${RECOGNITION_MODELS:?" in vol and vol.endswith(":/models:ro")
        for vol in worker_vols
    )

    # Socket volume is local tmpfs owned by 1000:1000 with mode 0700.
    sock_vol = overlay["volumes"]["recognition-socket"]
    assert sock_vol["driver"] == "local"
    opts = sock_vol["driver_opts"]
    assert opts["type"] == "tmpfs"
    assert opts["device"] == "tmpfs"
    opt_parts = set(opts["o"].split(","))
    assert {"uid=1000", "gid=1000", "mode=0700", "size=1m"}.issubset(opt_parts)


@pytest.mark.skipif(
    not _in_worker_container(),
    reason="Runs only inside the Linux recognition worker container",
)
def test_container_isolation_from_inside() -> None:
    """Inside the worker container: lo-only network, ro rootfs, no caps, uid 1000."""
    # Network interfaces: only lo.
    net_ifaces = sorted(p.name for p in Path("/sys/class/net").iterdir())
    assert net_ifaces == ["lo"]

    # Root filesystem is not writable.
    with pytest.raises(OSError, match=r"Read-only|Permission"):
        Path("/app/recognition_worker/.write-probe").write_text("x", encoding="utf-8")

    # Effective capabilities are 0 and NoNewPrivs is 1.
    status_lines = Path("/proc/self/status").read_text(encoding="utf-8").splitlines()
    status = {}
    for line in status_lines:
        if ":" in line:
            key, _, val = line.partition(":")
            status[key.strip()] = val.strip()
    assert int(status["CapEff"], 16) == 0
    assert status["NoNewPrivs"] == "1"

    # Running as uid 1000.
    assert os.getuid() == EXPECTED_UID

    # Models directory, when mounted, is not writable.
    models_dir = Path(os.environ.get("WORKER_MODEL_DIR", "/models"))
    if models_dir.exists():
        with pytest.raises(OSError, match=r"Read-only|Permission"):
            (models_dir / ".write-probe").write_text("x", encoding="utf-8")
