"""Backend protocol, typed errors and factory for visual recognition."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from src.http_policy import Deadline

BackendState = Literal["ready", "busy", "starting", "unavailable"]


class BackendError(Exception):
    """Base class for recognition backend failures."""


class BackendUnavailable(BackendError):  # noqa: N818
    """Backend is unreachable, busy, starting or unhealthy (HTTP 503)."""


class BackendInvalid(BackendError):  # noqa: N818
    """Backend returned malformed, out-of-range or protocol-invalid data (HTTP 502)."""


class BackendBadImage(BackendError):  # noqa: N818
    """Backend could not decode a supplied image (HTTP 422)."""


class BackendUnsupported(BackendError):  # noqa: N818
    """Backend does not support the requested task or format (HTTP 200 unsupported)."""

    def __init__(self, reason: Literal["task", "format"] = "task") -> None:
        """Record whether task or format was unsupported."""
        super().__init__(f"Unsupported {reason}")
        self.reason: Literal["task", "format"] = reason


@dataclass(frozen=True)
class BackendResult:
    """Raw scores returned by a backend for a single job."""

    name: str
    model: str
    scores: list[float]


@dataclass(frozen=True)
class ProbeResult:
    """Health snapshot returned by a backend probe."""

    state: BackendState
    name: str
    model: str
    tasks: tuple[str, ...]


class Backend(Protocol):
    """Provider-independent interface implemented by every recognition backend."""

    name: str
    model: str
    tasks: frozenset[str]

    async def recognize(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        deadline: Deadline,
    ) -> BackendResult:
        """Score images for the requested task within the shared deadline."""
        ...

    async def probe(self, budget: float = 1.0) -> ProbeResult:
        """Return the backend's current health state within budget seconds."""
        ...

    async def close(self) -> None:
        """Release any open connections or background cleanup tasks."""
        ...


def create_backend(
    kind: str,
    *,
    address: str = "unix:/run/byparr-recognition/worker.sock",
    mock_path: str | None = None,
) -> Backend | None:
    """Instantiate the configured recognition backend, or None when off."""
    if kind == "off":
        return None
    if kind == "mock":
        from src.recognition.mock import MockBackend  # noqa: PLC0415

        return MockBackend.from_file(mock_path) if mock_path else MockBackend()
    if kind == "worker":
        from src.recognition.worker_client import WorkerClient  # noqa: PLC0415

        return WorkerClient(address)
    msg = f"Unknown recognition backend: {kind}"
    raise ValueError(msg)
