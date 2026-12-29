"""A swap that fails or is interrupted must leave the old version running."""

import json
import sys
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip("runs on the server only", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).parents[1] / "tools" / "release"))
import swap

OLD, NEW = "sha256:old", "sha256:new"
COMPOSE = f"""services:
  byparr:
    image: {OLD}
    environment:
      VERSION: before
    labels:
      io.darkaxt.byparr.source: "git:before"
"""


class Server:
    """Stand in for Docker: starting the Compose file runs the image it names."""

    def __init__(self, folder: Path):
        """Prepare a qualified build next to a running old version."""
        self.active, self.running = folder / "compose.yaml", OLD
        self.broken: set[str] = set()
        self.interrupt: BaseException | None = None
        self.active.write_text(COMPOSE)
        (folder / "QUALIFIED").write_text(f"abcdef1234 {NEW}\n")
        (folder / "REVISION").write_text("abcdef1234\n")

    def docker(self, *args: str) -> str:
        """Answer the few commands swap.py uses."""
        if args[0] == "compose":
            self.running = NEW if NEW in self.active.read_text() else OLD
            if self.running == NEW and self.interrupt:
                raise self.interrupt
            return ""
        if args[0] == "image":
            return NEW
        health = "unhealthy" if self.running in self.broken else "healthy"
        config = {
            "Image": self.running,
            "State": {"Health": {"Status": health}},
            "HostConfig": dict.fromkeys(swap.SAME, 1),
            "Config": {"Env": [f"VERSION={self.running}"]},
        }
        return json.dumps([config])


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Server:
    """Run swap.py against the stand-in, without waiting."""
    fake = Server(tmp_path)
    monkeypatch.setattr(swap, "ACTIVE", fake.active)
    monkeypatch.setattr(swap, "BUILD", tmp_path)
    monkeypatch.setattr(swap, "docker", fake.docker)
    monkeypatch.setattr(swap, "idle", lambda: True)
    monkeypatch.setattr(swap, "ready", lambda: {"status": "ok"})
    monkeypatch.setattr(swap.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(swap.signal, "signal", lambda *_args: None)
    return fake


def test_success_keeps_the_old_file_as_rollback(server: Server) -> None:
    """Name the new version, set stop_grace_period, and keep the way back."""
    swap.main()
    text = server.active.read_text()
    assert NEW in text
    assert "stop_grace_period: 165s" in text
    assert "custom-post-relay-abcdef1" in text
    assert '"git:abcdef1"' in text
    (backup,) = server.active.parent.glob("compose.rollback-pre-*.yaml")
    assert backup.read_text() == COMPOSE


def test_swap_updates_existing_stop_grace_period(server: Server) -> None:
    """Replace an older stop_grace_period while keeping the exact old rollback."""
    before = COMPOSE.replace(f"image: {OLD}\n", f"image: {OLD}\n    stop_grace_period: 90s\n")
    server.active.write_text(before)
    swap.main()
    text = server.active.read_text()
    assert "stop_grace_period: 165s" in text
    assert "stop_grace_period: 90s" not in text
    (backup,) = server.active.parent.glob("compose.rollback-pre-*.yaml")
    assert backup.read_text() == before


def test_idle_counts_recognition_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recognition active or queued work blocks idle() when /ready reports it."""
    base = {
        "browser": {"active": False, "queued": 0},
        "http": {"active": 0, "queued": 0},
        "relay": {"active": 0, "queued": 0, "solving": 0},
    }
    monkeypatch.setattr(swap, "docker", lambda *_args: "sl local_address st\n")
    monkeypatch.setattr(swap, "ready", lambda: base)
    assert swap.idle() is True

    monkeypatch.setattr(
        swap, "ready", lambda: base | {"recognition": {"active": 1, "queued": 0}}
    )
    assert swap.idle() is False

    monkeypatch.setattr(
        swap, "ready", lambda: base | {"recognition": {"active": 0, "queued": 2}}
    )
    assert swap.idle() is False

    monkeypatch.setattr(
        swap, "ready", lambda: base | {"recognition": {"active": 0, "queued": 0}}
    )
    assert swap.idle() is True

    # Missing required sections must never be treated as idle.
    for missing in ("browser", "http", "relay"):
        incomplete = {k: v for k, v in base.items() if k != missing}
        monkeypatch.setattr(swap, "ready", lambda data=incomplete: data)
        assert swap.idle() is False


@pytest.mark.parametrize("cause", ["unhealthy", "interrupted"])
def test_failure_restores_the_old_version(server: Server, cause: str) -> None:
    """Restore the file and the container, and say so."""
    if cause == "unhealthy":
        server.broken = {NEW}
    else:
        server.interrupt = KeyboardInterrupt()
    with pytest.raises(SystemExit) as stopped:
        swap.main()
    assert "old version is back" in str(stopped.value)
    assert (server.active.read_text(), server.running) == (COMPOSE, OLD)


def test_failed_restore_is_not_called_a_rollback(server: Server) -> None:
    """Use the exit status that asks for attention."""
    server.broken = {NEW, OLD}
    with pytest.raises(SystemExit) as stopped:
        swap.main()
    assert stopped.value.code == 1 + 1


def test_other_source_than_the_qualified_one_is_refused(server: Server) -> None:
    """Change nothing when the build folder was staged again."""
    (server.active.parent / "REVISION").write_text("fedcba\n")
    with pytest.raises(SystemExit, match="nothing changed"):
        swap.main()
    assert (server.active.read_text(), server.running) == (COMPOSE, OLD)
