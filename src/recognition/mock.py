"""Deterministic in-process mock backend keyed by image SHA-256."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from src.http_policy import Deadline
from src.recognition.backends import (
    BackendBadImage,
    BackendInvalid,
    BackendResult,
    BackendState,
    BackendUnavailable,
    BackendUnsupported,
    ProbeResult,
)


def image_key(images: list[bytes]) -> str:
    """Compute the combined SHA-256 key for an image sequence."""
    return ":".join(hashlib.sha256(image).hexdigest() for image in images)


class MockBackend:
    """In-process deterministic backend for offline testing."""

    def __init__(
        self,
        table: Mapping[str, dict[str, Any]] | None = None,
        *,
        name: str = "mock",
        model: str = "mock-v1",
        tasks: frozenset[str] = frozenset({"classify", "similarity"}),
        state: BackendState = "ready",
    ) -> None:
        """Create a mock backend from an optional SHA-256 lookup table."""
        self.name = name
        self.model = model
        self.tasks = tasks
        self._table: dict[str, dict[str, Any]] = dict(table or {})
        self._state: BackendState = state

    @classmethod
    def from_file(cls, path: str | Path) -> MockBackend:
        """Load a mock lookup table from a JSON file."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            msg = "Mock table JSON must be an object"
            raise TypeError(msg)
        return cls(table=raw)

    def _lookup(self, images: list[bytes]) -> dict[str, Any] | None:
        combined = image_key(images)
        if combined in self._table:
            return self._table[combined]
        first = hashlib.sha256(images[0]).hexdigest()
        return self._table.get(first)

    async def recognize(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        deadline: Deadline,
    ) -> BackendResult:
        """Return deterministic scores or simulated errors for the given images."""
        if self._state == "unavailable":
            raise BackendUnavailable
        entry = self._lookup(images)
        if entry is None:
            expected = len(labels) if task == "classify" else len(images) - 1
            return BackendResult(self.name, self.model, [0.0] * expected)

        delay = entry.get("delay")
        if delay is not None:
            async with asyncio.timeout(deadline.require()):
                await asyncio.sleep(float(delay))

        error = entry.get("error")
        if error == "unreadable":
            raise BackendBadImage
        if error == "unsupported":
            reason = entry.get("reason", "task")
            raise BackendUnsupported("format" if reason == "format" else "task")
        if error == "unavailable":
            raise BackendUnavailable
        if error == "malformed":
            scores = entry.get("scores")
            if isinstance(scores, list):
                return BackendResult(self.name, self.model, scores)
            raise BackendInvalid

        scores = entry.get("scores", [])
        return BackendResult(self.name, self.model, list(scores))

    async def probe(self, budget: float = 1.0) -> ProbeResult:
        """Report the configured mock state."""
        _ = budget
        return ProbeResult(
            state=self._state,
            name=self.name,
            model=self.model,
            tasks=tuple(sorted(self.tasks)),
        )

    async def close(self) -> None:
        """No-op for the in-process mock."""
