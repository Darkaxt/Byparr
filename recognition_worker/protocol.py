"""Version 1 framing and validation for the recognition worker protocol."""

from __future__ import annotations

import asyncio
import json
import struct
import time
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = 1

MAX_FRAME_BYTES = 64 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGES = 17
MAX_CONNECTIONS = 4
MAX_DEADLINE_MS = 60_000

FRAME_TIMEOUT_SECONDS = 2.0
IMAGES_TIMEOUT_SECONDS = 5.0

VALID_TASKS = frozenset({"classify", "similarity"})
VALID_STATUSES = frozenset(
    {"ok", "unsupported", "bad_image", "busy", "starting", "failed"}
)

HEADER_STRUCT = struct.Struct(">I")


class ProtocolError(Exception):
    """Raised when a client frame violates the wire protocol or its limits."""


class UnsupportedVersionError(ProtocolError):
    """Raised when a client frame declares an unsupported protocol version."""


@dataclass(frozen=True, slots=True)
class ProbeRequest:
    """Health and readiness probe request."""

    v: int = PROTOCOL_VERSION


@dataclass(frozen=True, slots=True)
class RecognizeRequest:
    """Recognition job request header (images follow as raw bytes)."""

    task: str
    labels: tuple[str, ...]
    image_lengths: tuple[int, ...]
    deadline_ms: int
    v: int = PROTOCOL_VERSION


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def encode_frame(payload: dict[str, Any]) -> bytes:
    """Encode a JSON object as a length-prefixed version 1 frame."""
    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise ProtocolError("frame_too_large")
    return HEADER_STRUCT.pack(len(body)) + body


def make_response(
    status: str,
    *,
    name: str = "",
    model: str = "",
    tasks: tuple[str, ...] | list[str] = (),
    scores: list[float] | None = None,
) -> dict[str, Any]:
    """Build a version 1 response payload."""
    if status not in VALID_STATUSES:
        raise ValueError("invalid_status")
    return {
        "v": PROTOCOL_VERSION,
        "status": status,
        "name": name,
        "model": model,
        "tasks": list(tasks),
        "scores": scores,
    }


def decode_frame_length(header: bytes) -> int:
    """Validate and return the payload length from a 4-byte frame header."""
    if len(header) != HEADER_STRUCT.size:
        raise ProtocolError("incomplete_header")
    (length,) = HEADER_STRUCT.unpack(header)
    if length <= 0 or length > MAX_FRAME_BYTES:
        raise ProtocolError("frame_length")
    return length


def parse_request(raw: bytes) -> ProbeRequest | RecognizeRequest:
    """Parse and validate a raw UTF-8 JSON request frame."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ProtocolError("invalid_json") from exc

    if not isinstance(data, dict):
        raise ProtocolError("not_object")

    version = data.get("v")
    if not _is_strict_int(version):
        raise ProtocolError("invalid_version")
    if version != PROTOCOL_VERSION:
        raise UnsupportedVersionError("unsupported_version")

    op = data.get("op")
    if op == "probe":
        return ProbeRequest()
    if op != "recognize":
        raise ProtocolError("unknown_op")

    return _parse_recognize_request(data)


def _parse_recognize_request(data: dict[str, Any]) -> RecognizeRequest:
    task = data.get("task")
    if not isinstance(task, str) or task not in VALID_TASKS:
        raise ProtocolError("invalid_task")

    labels_raw = data.get("labels")
    if not isinstance(labels_raw, list) or not all(
        isinstance(item, str) for item in labels_raw
    ):
        raise ProtocolError("invalid_labels")

    images_raw = data.get("images")
    if not isinstance(images_raw, list) or not images_raw:
        raise ProtocolError("missing_images")
    if len(images_raw) > MAX_IMAGES:
        raise ProtocolError("too_many_images")

    lengths: list[int] = []
    total = 0
    for item in images_raw:
        if not _is_strict_int(item):
            raise ProtocolError("non_int_length")
        if item <= 0 or item > MAX_IMAGE_BYTES:
            raise ProtocolError("image_length")
        total += item
        if total > MAX_TOTAL_IMAGE_BYTES:
            raise ProtocolError("total_image_bytes")
        lengths.append(item)

    deadline_ms = data.get("deadlineMs")
    if not _is_strict_int(deadline_ms) or not (1 <= deadline_ms <= MAX_DEADLINE_MS):
        raise ProtocolError("invalid_deadline")

    return RecognizeRequest(
        task=task,
        labels=tuple(labels_raw),
        image_lengths=tuple(lengths),
        deadline_ms=deadline_ms,
    )


async def _read_exact_until(
    reader: asyncio.StreamReader,
    size: int,
    deadline: float,
) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("deadline_exceeded")
    return await asyncio.wait_for(reader.readexactly(size), timeout=remaining)


async def read_frame(
    reader: asyncio.StreamReader,
    *,
    max_seconds: float = FRAME_TIMEOUT_SECONDS,
) -> bytes:
    """Read a complete length-prefixed frame within max_seconds without over-allocating."""
    deadline = time.monotonic() + max_seconds
    header = await _read_exact_until(reader, HEADER_STRUCT.size, deadline)
    length = decode_frame_length(header)
    return await _read_exact_until(reader, length, deadline)


async def read_images(
    reader: asyncio.StreamReader,
    lengths: tuple[int, ...],
    *,
    max_seconds: float = IMAGES_TIMEOUT_SECONDS,
) -> list[bytes]:
    """Read raw image payloads matching validated lengths within max_seconds."""
    deadline = time.monotonic() + max_seconds
    return [await _read_exact_until(reader, length, deadline) for length in lengths]
