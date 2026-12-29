"""Engine interface and registry for the recognition worker."""

from __future__ import annotations

import threading
from typing import Protocol


class BadImageError(Exception):
    """Raised by an engine when an image cannot be decoded or validated."""


class UnsupportedTaskError(Exception):
    """Raised by an engine when the requested task or format is unsupported."""


class ModelError(Exception):
    """Raised at construction when a model file is missing, altered or unusable."""


class Engine(Protocol):
    """Protocol implemented by recognition worker engines."""

    name: str
    model: str
    tasks: tuple[str, ...]

    def scores(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        cancelled: threading.Event,
    ) -> list[float]:
        """Compute scores for the given task and images."""
        ...


def create_engine(name: str) -> Engine:
    """Instantiate a recognition engine by configured name."""
    if name == "fixture":
        from recognition_worker.engines.fixture import FixtureEngine  # noqa: PLC0415

        return FixtureEngine()
    if name == "onnx":
        from recognition_worker.engines.onnx_embedding import (  # noqa: PLC0415
            OnnxEmbeddingEngine,
        )

        return OnnxEmbeddingEngine.from_environment()
    raise ValueError("unknown_engine")
