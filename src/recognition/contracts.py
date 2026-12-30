"""Recognition request/response models, validation helpers and decision logic."""

from __future__ import annotations

import base64
import binascii
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 4 * 1024 * 1024
MAX_RECOGNIZE_BODY_BYTES = 6 * 1024 * 1024

MIN_LABELS = 2
MAX_LABELS = 32
MAX_LABEL_LENGTH = 100

MIN_CANDIDATES = 1
MAX_CANDIDATES = 16

DEFAULT_MIN_SCORE = 0.6
DEFAULT_MIN_MARGIN = 0.1

MIN_TIMEOUT_MS = 1000
MAX_TIMEOUT_MS = 60_000
DEFAULT_TIMEOUT_MS = 10_000

Task = Literal["classify", "similarity"]
Outcome = Literal["recognized", "uncertain", "unsupported"]
Reason = Literal["low_score", "small_margin", "task", "format"]

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_WEBP_HEADER_LEN = 12
_TIMEOUT_RE = re.compile(r"^[0-9]{1,5}$")


class ContractError(Exception):
    """Safe validation error that names only the field and problem, never the value."""

    def __init__(self, status_code: int, field: str, message: str) -> None:
        """Store HTTP status, field name and redacted message."""
        super().__init__(message)
        self.status_code = status_code
        self.field = field
        self.message = message

    def to_detail(self) -> list[dict[str, object]]:
        """Format as a FastAPI-style validation detail without quoting input."""
        return [{"type": "value_error", "loc": ["body", self.field], "msg": self.message}]


class ClassifyRequest(BaseModel):
    """Classification request: one image scored against 2..32 distinct labels."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    task: Literal["classify"]
    image: str
    labels: list[str]
    min_score: float = Field(
        default=DEFAULT_MIN_SCORE, alias="minScore", ge=0.0, le=1.0
    )
    min_margin: float = Field(
        default=DEFAULT_MIN_MARGIN, alias="minMargin", ge=0.0, le=1.0
    )

    @field_validator("labels")
    @classmethod
    def _validate_labels(cls, value: list[str]) -> list[str]:
        if not (MIN_LABELS <= len(value) <= MAX_LABELS):
            msg = f"labels must contain between {MIN_LABELS} and {MAX_LABELS} items"
            raise ValueError(msg)
        if any(not item or len(item) > MAX_LABEL_LENGTH for item in value):
            msg = f"each label must be 1 to {MAX_LABEL_LENGTH} characters"
            raise ValueError(msg)
        if len(set(value)) != len(value):
            msg = "labels must be distinct"
            raise ValueError(msg)
        return value


class SimilarityRequest(BaseModel):
    """Similarity request: one query image compared against 1..16 candidates."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    task: Literal["similarity"]
    image: str
    candidates: list[str]
    min_score: float = Field(
        default=DEFAULT_MIN_SCORE, alias="minScore", ge=0.0, le=1.0
    )

    @field_validator("candidates")
    @classmethod
    def _validate_candidates(cls, value: list[str]) -> list[str]:
        if not (MIN_CANDIDATES <= len(value) <= MAX_CANDIDATES):
            msg = (
                f"candidates must contain between {MIN_CANDIDATES} "
                f"and {MAX_CANDIDATES} items"
            )
            raise ValueError(msg)
        return value


RecognizeRequest = Annotated[
    ClassifyRequest | SimilarityRequest, Field(discriminator="task")
]
RECOGNIZE_REQUEST_ADAPTER: TypeAdapter[ClassifyRequest | SimilarityRequest] = (
    TypeAdapter(RecognizeRequest)
)


class RecognizeResponse(BaseModel):
    """Structured recognition answer."""

    model_config = ConfigDict(populate_by_name=True)

    outcome: Outcome
    backend: str
    model: str
    elapsed_ms: int = Field(alias="elapsedMs", ge=0)
    scores: list[float] | None
    matches: list[int]
    reason: Reason | None = None

    def to_payload(self) -> dict[str, object]:
        """Serialize with scores always present and reason omitted when absent."""
        data = self.model_dump(by_alias=True)
        if data.get("reason") is None:
            data.pop("reason", None)
        return data


@dataclass(frozen=True)
class Decision:
    """Outcome of applying score and margin thresholds."""

    outcome: Literal["recognized", "uncertain"]
    matches: list[int]
    reason: Literal["low_score", "small_margin"] | None


def parse_timeout_ms(raw: str | None) -> int:
    """Parse X-Timeout-Ms header (1000..60000, default 10000)."""
    if raw is None:
        return DEFAULT_TIMEOUT_MS
    stripped = raw.strip()
    if not _TIMEOUT_RE.fullmatch(stripped):
        msg = f"X-Timeout-Ms must be an integer between {MIN_TIMEOUT_MS} and {MAX_TIMEOUT_MS}"
        raise ContractError(422, "X-Timeout-Ms", msg)
    value = int(stripped)
    if not (MIN_TIMEOUT_MS <= value <= MAX_TIMEOUT_MS):
        msg = f"X-Timeout-Ms must be between {MIN_TIMEOUT_MS} and {MAX_TIMEOUT_MS}"
        raise ContractError(422, "X-Timeout-Ms", msg)
    return value


def decode_base64_image(raw: str, field: str) -> bytes:
    """Decode one base64-encoded image without quoting the input on failure."""
    if not raw:
        raise ContractError(422, field, "Image must not be empty")
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True)
    except UnicodeEncodeError, binascii.Error, ValueError:
        raise ContractError(422, field, "Image is not valid base64") from None


def check_image_sizes(images: Sequence[bytes]) -> None:
    """Enforce per-image (2 MiB) and total (4 MiB) decoded size limits."""
    total = 0
    for image in images:
        size = len(image)
        if size > MAX_IMAGE_BYTES:
            raise ContractError(413, "image", "Image exceeds 2 MiB decoded limit")
        total += size
        if total > MAX_TOTAL_IMAGE_BYTES:
            raise ContractError(
                413, "image", "Total decoded images exceed 4 MiB limit"
            )


def has_supported_signature(data: bytes) -> bool:
    """Return True if data starts with a PNG, JPEG or WebP signature."""
    if data.startswith((_PNG_MAGIC, _JPEG_MAGIC)):
        return True
    return (
        len(data) >= _WEBP_HEADER_LEN
        and data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
    )


def decide(
    task: Task,
    scores: Sequence[float],
    expected_count: int,
    *,
    min_score: float = DEFAULT_MIN_SCORE,
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> Decision:
    """Validate backend scores and apply recognition thresholds."""
    if len(scores) != expected_count:
        msg = "Score count does not match request"
        raise ValueError(msg)
    validated: list[float] = []
    for score in scores:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            msg = "Score must be a finite number"
            raise TypeError(msg)
        # Compared before float(), which fails on a huge integer; NaN fails here too.
        if not (0.0 <= score <= 1.0):
            msg = "Score must be finite and between 0 and 1"
            raise ValueError(msg)
        validated.append(float(score))

    if task == "classify":
        ranked = sorted(enumerate(validated), key=lambda pair: pair[1], reverse=True)
        best_idx, best = ranked[0]
        second = ranked[1][1]
        if best < min_score and not math.isclose(best, min_score, rel_tol=0.0, abs_tol=1e-12):
            return Decision("uncertain", [], "low_score")
        margin = best - second
        if margin < min_margin and not math.isclose(
            margin, min_margin, rel_tol=0.0, abs_tol=1e-12
        ):
            return Decision("uncertain", [], "small_margin")
        return Decision("recognized", [best_idx], None)

    matches = [
        index
        for index, value in enumerate(validated)
        if value >= min_score
        or math.isclose(value, min_score, rel_tol=0.0, abs_tol=1e-12)
    ]
    if matches:
        return Decision("recognized", matches, None)
    return Decision("uncertain", [], "low_score")
