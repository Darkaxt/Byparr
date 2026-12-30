"""Recognition inside the whole application of main.py."""

# ruff: noqa: PLR2004

from __future__ import annotations

import asyncio
import importlib.util
import json
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from main import app as app_without_recognition
from src import consts, endpoints
from src.http_policy import Deadline

MAIN = Path(__file__).resolve().parents[1] / "main.py"
MIB = 1024 * 1024


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load main.py a second time, with the mock backend switched on."""
    monkeypatch.setattr(consts, "RECOGNITION_BACKEND", "mock")
    monkeypatch.setattr(consts, "RECOGNITION_QUEUE", 0)
    monkeypatch.setattr(endpoints, "_recognition_probe", None)
    spec = importlib.util.spec_from_file_location("main_with_recognition", MAIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _post(
    app: FastAPI,
    *,
    path: str = "/v1/recognize",
    headers: dict[str, str] | None = None,
    body: bytes = b"{}",
) -> tuple[int, dict[str, Any]]:
    """Send one raw ASGI request whose declared length need not be its real one."""
    sent: list[dict[str, Any]] = []
    messages = [{"type": "http.request", "body": body}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        await asyncio.wait_for(asyncio.Event().wait(), timeout=5.0)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=5.0)
    answer = b"".join(message.get("body", b"") for message in sent[1:])
    return sent[0]["status"], json.loads(answer)


@pytest.mark.asyncio
async def test_declared_size_is_judged_after_timeout_and_admission(
    enabled: ModuleType,
) -> None:
    """R2.4: a size above the service-wide limit does not jump the order."""
    large = {"content-length": str(9 * MIB)}
    status, _ = await _post(enabled.app, headers={**large, "x-timeout-ms": "99"})
    assert status == 422

    service = enabled._recognition_service  # noqa: SLF001
    async with service.admission.transaction(Deadline(5.0)):
        assert (await _post(enabled.app, headers=large))[0] == 503
    assert (await _post(enabled.app, headers=large))[0] == 413
    assert service.admission.active == 0

    # What really arrives is still counted, and nothing else has changed.
    assert (await _post(enabled.app, body=b"x" * (9 * MIB)))[0] == 413
    assert (await _post(enabled.app, path="/v1", headers=large))[0] == 413
    assert (await _post(app_without_recognition, headers=large))[0] == 413


def _references(node: object) -> Iterator[str]:
    """Yield every $ref and discriminator target of a document."""
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            yield node["$ref"]
        if "propertyName" in node and isinstance(node.get("mapping"), dict):
            yield from node["mapping"].values()
        for value in node.values():
            yield from _references(value)
    elif isinstance(node, list):
        for value in node:
            yield from _references(value)


def test_every_reference_in_the_document_resolves(enabled: ModuleType) -> None:
    """A schema reader finds both request types of /v1/recognize."""
    document = TestClient(enabled.app).get("/openapi.json").json()
    references = set(_references(document))
    for name in ("ClassifyRequest", "SimilarityRequest"):
        assert f"#/components/schemas/{name}" in references
    for reference in references:
        node = document
        for key in reference.removeprefix("#/").split("/"):
            assert key in node, reference
            node = node[key]
