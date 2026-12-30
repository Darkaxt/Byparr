"""Tests for the recorded wire protocol of the recognition worker."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from recognition_worker.engines.fixture import (
    FIXTURE_CLASSIFY_BYTES,
    FIXTURE_SIMILARITY_MATCH_BYTES,
    FIXTURE_SIMILARITY_MISS_BYTES,
    FIXTURE_SIMILARITY_QUERY_BYTES,
)
from recognition_worker.protocol import (
    HEADER_STRUCT,
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
    MAX_TOTAL_IMAGE_BYTES,
    ProtocolError,
    UnsupportedVersionError,
    encode_frame,
    make_response,
    parse_request,
)

FRAMES_PATH = Path(__file__).parent / "fixtures" / "recognition" / "frames.json"


def test_recorded_frames_byte_for_byte() -> None:
    """Recorded request and response frames match encoder and parser byte for byte."""
    recorded = json.loads(FRAMES_PATH.read_text(encoding="utf-8"))

    assert encode_frame({"v": 1, "op": "probe"}).hex() == recorded["probe_request"]
    assert (
        encode_frame(
            make_response(
                "ok",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["probe_ok_response"]
    )
    assert (
        encode_frame(
            make_response(
                "busy",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["probe_busy_response"]
    )
    assert (
        encode_frame(make_response("starting")).hex()
        == recorded["probe_starting_response"]
    )
    assert (
        encode_frame(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["cat", "dog"],
                "images": [len(FIXTURE_CLASSIFY_BYTES)],
                "deadlineMs": 5000,
            }
        ).hex()
        == recorded["classify_request"]
    )
    assert (
        encode_frame(
            make_response(
                "ok",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
                scores=[0.91, 0.09],
            )
        ).hex()
        == recorded["classify_ok_response"]
    )
    assert (
        encode_frame(
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [
                    len(FIXTURE_SIMILARITY_QUERY_BYTES),
                    len(FIXTURE_SIMILARITY_MATCH_BYTES),
                    len(FIXTURE_SIMILARITY_MISS_BYTES),
                ],
                "deadlineMs": 5000,
            }
        ).hex()
        == recorded["similarity_request"]
    )
    assert (
        encode_frame(
            make_response(
                "ok",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
                scores=[0.88, 0.12],
            )
        ).hex()
        == recorded["similarity_ok_response"]
    )
    assert (
        encode_frame(
            make_response(
                "unsupported",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["unsupported_response"]
    )
    assert (
        encode_frame(
            make_response(
                "bad_image",
                name="fixture",
                model="fixture-v1",
                tasks=["classify", "similarity"],
            )
        ).hex()
        == recorded["bad_image_response"]
    )
    assert encode_frame(make_response("failed")).hex() == recorded["failed_response"]
    assert (
        encode_frame({"v": 2, "op": "probe"}).hex() == recorded["wrong_version_request"]
    )

    for key in ("probe_request", "classify_request", "similarity_request"):
        raw = bytes.fromhex(recorded[key])
        (length,) = HEADER_STRUCT.unpack(raw[:4])
        assert length == len(raw) - 4
        parse_request(raw[4:])

    wrong_ver = bytes.fromhex(recorded["wrong_version_request"])
    with pytest.raises(UnsupportedVersionError):
        parse_request(wrong_ver[4:])


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        b"[]",
        json.dumps({"op": "probe"}).encode(),
        json.dumps({"v": True, "op": "probe"}).encode(),
        json.dumps({"v": 1, "op": "unknown"}).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [-1],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [0],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [1.5],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [True],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [1] * (MAX_IMAGES + 1),
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [MAX_IMAGE_BYTES + 1],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "similarity",
                "labels": [],
                "images": [MAX_IMAGE_BYTES, MAX_IMAGE_BYTES, 1],
                "deadlineMs": 1000,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [10],
                "deadlineMs": 0,
            }
        ).encode(),
        json.dumps(
            {
                "v": 1,
                "op": "recognize",
                "task": "classify",
                "labels": ["a", "b"],
                "images": [10],
                "deadlineMs": 60_001,
            }
        ).encode(),
    ],
)
def test_parse_request_rejects_invalid_inputs(payload: bytes) -> None:
    """Invalid frames and out-of-bounds lengths fail validation before allocation."""
    assert MAX_TOTAL_IMAGE_BYTES == 4 * 1024 * 1024
    with pytest.raises(ProtocolError):
        parse_request(payload)
