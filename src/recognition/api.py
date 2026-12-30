"""FastAPI router for POST /v1/recognize."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI, Request
from starlette.responses import JSONResponse

from src.recognition.contracts import (
    RECOGNIZE_REQUEST_ADAPTER,
    RecognizeResponse,
)
from src.recognition.service import RecognitionService


def _request_schema() -> dict[str, object]:
    """Describe both request types, which refer to the document's components."""
    return RECOGNIZE_REQUEST_ADAPTER.json_schema(
        ref_template="#/components/schemas/{model}"
    )


def document_requests(app: FastAPI) -> None:
    """Add both request types to the document: the route reads its body itself."""
    definitions = _request_schema()["$defs"]
    generate = app.openapi

    def openapi() -> dict[str, object]:
        document = generate()
        document["components"]["schemas"].update(definitions)
        return document

    app.openapi = openapi


def build_router(service: RecognitionService) -> APIRouter:
    """Create the recognition router bound to the given service instance."""
    router = APIRouter()
    request_schema = _request_schema()
    del request_schema["$defs"]
    openapi_extra = {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": request_schema}},
        }
    }

    @router.post(
        "/v1/recognize",
        response_model=RecognizeResponse,
        openapi_extra=openapi_extra,
    )
    async def recognize(request: Request) -> JSONResponse:
        """Classify an image against labels or compare it to candidate images."""
        return await service.handle(request)

    return router
