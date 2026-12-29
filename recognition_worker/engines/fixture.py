"""Deterministic fixture engine for testing the recognition worker."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Final

from recognition_worker.engines import BadImageError, UnsupportedTaskError

# Well-known synthetic payloads for deterministic test behaviors.
FIXTURE_SLEEP_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-sleep"
FIXTURE_IGNORE_CANCEL_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-ignore-cancel"
FIXTURE_CRASH_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-crash"
FIXTURE_OOM_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-oom"
FIXTURE_BAD_IMAGE_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-bad-image"
FIXTURE_UNSUPPORTED_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-unsupported"
FIXTURE_MALFORMED_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-malformed"
FIXTURE_NOISY_STDOUT_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-noisy-stdout"
FIXTURE_CLASSIFY_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-classify"
FIXTURE_SIMILARITY_QUERY_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-sim-query"
FIXTURE_SIMILARITY_MATCH_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-sim-match"
FIXTURE_SIMILARITY_MISS_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-sim-miss"
FIXTURE_LOW_SCORE_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-low-score"
FIXTURE_SMALL_MARGIN_BYTES: Final[bytes] = b"\x89PNG\r\n\x1a\nfixture-small-margin"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_BEHAVIOR_TABLE: Final[dict[str, str]] = {
    _sha256(FIXTURE_SLEEP_BYTES): "sleep",
    _sha256(FIXTURE_IGNORE_CANCEL_BYTES): "ignore_cancel",
    _sha256(FIXTURE_CRASH_BYTES): "crash",
    _sha256(FIXTURE_OOM_BYTES): "oom",
    _sha256(FIXTURE_BAD_IMAGE_BYTES): "bad_image",
    _sha256(FIXTURE_UNSUPPORTED_BYTES): "unsupported",
    _sha256(FIXTURE_MALFORMED_BYTES): "malformed",
    _sha256(FIXTURE_NOISY_STDOUT_BYTES): "noisy_stdout",
}

_SCORE_TABLE: Final[dict[str, list[float]]] = {
    _sha256(FIXTURE_CLASSIFY_BYTES): [0.91, 0.09],
    _sha256(FIXTURE_SIMILARITY_QUERY_BYTES): [0.88, 0.12],
    _sha256(FIXTURE_LOW_SCORE_BYTES): [0.30, 0.10],
    _sha256(FIXTURE_SMALL_MARGIN_BYTES): [0.75, 0.70],
}

_SLEEP_SECONDS: Final[float] = 5.0
_IGNORE_CANCEL_SECONDS: Final[float] = 30.0
_POLL_STEP_SECONDS: Final[float] = 0.02


def _deterministic_score(seed_bytes: bytes, salt: bytes) -> float:
    digest = hashlib.sha256(seed_bytes + b":" + salt).digest()
    value = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF
    return round(value, 6)


def _sleep_until_cancelled(cancelled: threading.Event) -> list[float] | None:
    deadline = time.monotonic() + _SLEEP_SECONDS
    while time.monotonic() < deadline:
        if cancelled.wait(_POLL_STEP_SECONDS):
            return []
    return None


def _noisy_stdout_scores() -> list[float]:
    print("fixture_engine_stdout_noise")  # noqa: T201
    os.write(1, b"fixture_engine_fd1_noise\n")
    return [0.75, 0.25]


def _allocate_until_oom() -> None:
    chunks: list[bytes] = []
    while True:
        chunks.append(b"\x01" * (16 * 1024 * 1024))


def _apply_behavior(behavior: str | None, cancelled: threading.Event) -> list[float] | None:
    if behavior == "sleep":
        return _sleep_until_cancelled(cancelled)
    if behavior == "ignore_cancel":
        time.sleep(_IGNORE_CANCEL_SECONDS)
        return []
    if behavior == "crash":
        os._exit(137)
    if behavior == "oom":
        _allocate_until_oom()
        return []
    if behavior == "bad_image":
        raise BadImageError("fixture_bad_image")
    if behavior == "unsupported":
        raise UnsupportedTaskError("fixture_unsupported")
    if behavior == "malformed":
        return [1.5, -0.5]
    if behavior == "noisy_stdout":
        return _noisy_stdout_scores()
    return None


class FixtureEngine:
    """Deterministic fixture engine driven by image SHA-256 digests."""

    name: str = "fixture"
    model: str = "fixture-v1"
    tasks: tuple[str, ...] = ("classify", "similarity")

    def scores(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        cancelled: threading.Event,
    ) -> list[float]:
        """Return deterministic scores or trigger configured fault behaviors."""
        if not images:
            raise BadImageError("empty_images")

        primary_hash = _sha256(images[0])
        override = _apply_behavior(_BEHAVIOR_TABLE.get(primary_hash), cancelled)
        if override is not None:
            return override

        fixed = _SCORE_TABLE.get(primary_hash)
        if task == "classify":
            if fixed is not None and len(fixed) == len(labels):
                return list(fixed)
            return [
                _deterministic_score(images[0], label.encode("utf-8"))
                for label in labels
            ]
        if task == "similarity":
            candidates = images[1:]
            if fixed is not None and len(fixed) == len(candidates):
                return list(fixed)
            return [_deterministic_score(images[0], cand) for cand in candidates]

        raise UnsupportedTaskError("unknown_task")
