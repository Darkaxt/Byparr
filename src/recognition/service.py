"""Recognition service: admission, bounded body read, deadline, cancel, probe."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from http import HTTPStatus

from fastapi import HTTPException, Request
from pydantic import ValidationError
from starlette.responses import JSONResponse

from src.http_policy import Deadline, ErrorKind, HTTPPolicyError
from src.http_transport import HTTPAdmission
from src.recognition.backends import (
    Backend,
    BackendBadImage,
    BackendInvalid,
    BackendResult,
    BackendUnavailable,
    BackendUnsupported,
    ProbeResult,
)
from src.recognition.contracts import (
    MAX_RECOGNIZE_BODY_BYTES,
    RECOGNIZE_REQUEST_ADAPTER,
    ClassifyRequest,
    ContractError,
    RecognizeResponse,
    SimilarityRequest,
    check_image_sizes,
    decide,
    decode_base64_image,
    has_supported_signature,
    parse_timeout_ms,
)

PROBE_TIMEOUT_SECONDS = 1.0
PROBE_CACHE_SECONDS = 10.0

_SAFE_VALIDATION_MESSAGES: dict[str, str] = {
    "union_tag_invalid": "Unsupported task",
    "union_tag_not_found": "Field required",
    "extra_forbidden": "Extra inputs are not permitted",
    "missing": "Field required",
    "string_type": "Input should be a valid string",
    "list_type": "Input should be a valid list",
    "float_type": "Input should be a valid number",
    "float_parsing": "Input should be a valid number",
    "greater_than_equal": "Value is below the allowed minimum",
    "less_than_equal": "Value exceeds the allowed maximum",
}


class _BodyTooLargeError(Exception):
    """Raised when the request body exceeds MAX_RECOGNIZE_BODY_BYTES."""


class _ClientDisconnectedError(Exception):
    """Raised when the ASGI client disconnects."""


class _RequestReceiver:
    """Single owner of request.receive(): reads body once, then watches disconnect."""

    def __init__(self, request: Request) -> None:
        """Initialize receiver state for one HTTP request."""
        self._request = request
        self.disconnected = asyncio.Event()
        self._body_done = asyncio.Event()
        self._body: bytes | None = None
        self._error: BaseException | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the single receive loop task."""
        self._request.state.byparr_watched = True
        self._task = asyncio.create_task(self._run())

    async def _read_chunks(self) -> bool:
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await self._request.receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                self._error = _ClientDisconnectedError()
                self.disconnected.set()
                self._body_done.set()
                return False
            if msg_type == "http.request":
                chunk = message.get("body", b"")
                total += len(chunk)
                if total > MAX_RECOGNIZE_BODY_BYTES:
                    self._error = _BodyTooLargeError()
                    self._body_done.set()
                    return False
                if chunk:
                    chunks.append(chunk)
                if not message.get("more_body", False):
                    self._body = b"".join(chunks)
                    self._body_done.set()
                    return True

    async def _run(self) -> None:
        try:
            if not await self._read_chunks():
                return
            while True:
                message = await self._request.receive()
                if message.get("type") == "http.disconnect":
                    self.disconnected.set()
                    return
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            self._error = error
            self._body_done.set()

    async def read_body(self, deadline: Deadline) -> bytes:
        """Wait for the complete body within deadline or fail on disconnect/size."""
        if self._task is None:
            self.start()
        async with asyncio.timeout(deadline.require()):
            await self._body_done.wait()
        if self._error is not None:
            raise self._error
        return self._body if self._body is not None else b""

    async def stop(self) -> None:
        """Cancel and await the receive loop task."""
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None


async def _release_after(
    cleanup: asyncio.Task[None], stack: AsyncExitStack
) -> None:
    """Hold the admission slot until background worker cleanup finishes."""
    try:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await cleanup
    finally:
        await stack.aclose()


class RecognitionService:
    """Coordinates admission, validation, deadlines, cancellation and health."""

    def __init__(
        self,
        backend: Backend,
        *,
        queue_limit: int = 4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a service around a configured backend."""
        self.backend = backend
        self.admission = HTTPAdmission(limit=1, queue_limit=queue_limit)
        self._clock = clock
        self._probe_cache: tuple[float, bool, ProbeResult] | None = None
        self._probe_task: asyncio.Task[ProbeResult] | None = None
        self._release_tasks: set[asyncio.Task[None]] = set()

    def begin_shutdown(self) -> None:
        """Stop admitting new recognition requests and reject queued ones."""
        self.admission.begin_shutdown()

    def reset(self) -> None:
        """Re-open admission for a fresh server lifespan."""
        self.admission.reset()
        self._probe_cache = None

    async def wait_idle(self) -> None:
        """Wait for active recognition work and deferred cleanups to finish."""
        await self.admission.wait_idle()
        if self._release_tasks:
            await asyncio.gather(*self._release_tasks, return_exceptions=True)

    async def close(self) -> None:
        """Close backend connections and any pending cleanup tasks."""
        await self.backend.close()
        if self._release_tasks:
            await asyncio.gather(*self._release_tasks, return_exceptions=True)

    async def probe_status(self) -> dict[str, object]:
        """Return /ready recognition block using a single-flight 1s probe cached for 10s."""
        now = self._clock()
        unhealthy = bool(getattr(self.backend, "unhealthy", False))
        if (
            self._probe_cache is not None
            and (now - self._probe_cache[0]) < PROBE_CACHE_SECONDS
            and (not unhealthy or self._probe_cache[1])
        ):
            result = self._probe_cache[2]
        else:
            if self._probe_task is None or self._probe_task.done():
                self._probe_task = asyncio.create_task(
                    self.backend.probe(budget=PROBE_TIMEOUT_SECONDS)
                )
            result = await asyncio.shield(self._probe_task)
            still_unhealthy = bool(getattr(self.backend, "unhealthy", False))
            self._probe_cache = (self._clock(), still_unhealthy, result)
        return {
            "backend": result.name,
            "state": result.state,
            "active": self.admission.active,
            "queued": self.admission.waiting,
            "queueLimit": self.admission.queue_limit,
        }

    async def handle(self, request: Request) -> JSONResponse:
        """Process POST /v1/recognize in strict R2.4 order."""
        started = self._clock()
        try:
            timeout_ms = parse_timeout_ms(request.headers.get("x-timeout-ms"))
        except ContractError as error:
            return JSONResponse({"detail": error.to_detail()}, status_code=422)
        deadline = Deadline(timeout_ms / 1000.0, clock=self._clock)

        stack = AsyncExitStack()
        handed_off = False
        receiver: _RequestReceiver | None = None
        try:
            await self._admit(stack, request, deadline)
        except HTTPException as error:
            await stack.aclose()
            return JSONResponse({"detail": error.detail}, status_code=error.status_code)

        try:
            declared = request.headers.get("content-length", "")
            if declared.isdecimal() and int(declared[:20]) > MAX_RECOGNIZE_BODY_BYTES:
                return JSONResponse(
                    {"detail": "Request body is too large"}, status_code=413
                )
            receiver = _RequestReceiver(request)
            receiver.start()
            return await self._execute_admitted(receiver, deadline, started)
        except Exception as error:
            return self._error_response(error)
        finally:
            if receiver is not None:
                await receiver.stop()
            cleanup = getattr(self.backend, "active_cleanup", None)
            if cleanup is not None and not cleanup.done():
                handed_off = True
                self._probe_cache = None
                task = asyncio.create_task(_release_after(cleanup, stack))
                self._release_tasks.add(task)
                task.add_done_callback(self._release_tasks.discard)
            if not handed_off:
                await stack.aclose()

    async def _execute_admitted(
        self, receiver: _RequestReceiver, deadline: Deadline, started: float
    ) -> JSONResponse:
        raw_body = await receiver.read_body(deadline)
        parsed = self._parse_request(raw_body)
        deadline.require()
        images, labels = self._decode_images(parsed)
        check_image_sizes(images)
        if not all(has_supported_signature(img) for img in images):
            return self._unsupported("format", started, deadline)
        if parsed.task not in self.backend.tasks:
            return self._unsupported("task", started, deadline)

        try:
            result = await self._run_backend(
                parsed.task, images, labels, deadline, receiver
            )
        except BackendUnsupported as error:
            return self._unsupported(error.reason, started, deadline)
        expected = len(labels) if parsed.task == "classify" else len(images) - 1
        min_margin = (
            parsed.min_margin if isinstance(parsed, ClassifyRequest) else 0.0
        )
        try:
            decision = decide(
                parsed.task,
                result.scores,
                expected,
                min_score=parsed.min_score,
                min_margin=min_margin,
            )
        except (TypeError, ValueError):
            return JSONResponse(
                {"detail": "Recognition backend returned invalid scores"},
                status_code=502,
            )
        response = RecognizeResponse(
            outcome=decision.outcome,
            backend=result.name,
            model=result.model,
            elapsed_ms=self._elapsed_ms(started, deadline),
            scores=list(result.scores),
            matches=decision.matches,
            reason=decision.reason,
        )
        return JSONResponse(response.to_payload(), status_code=200)

    def _error_response(self, error: Exception) -> JSONResponse:
        if isinstance(error, ContractError):
            if error.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
                return JSONResponse({"detail": error.message}, status_code=413)
            return JSONResponse(
                {"detail": error.to_detail()}, status_code=error.status_code
            )
        if isinstance(error, BackendBadImage):
            detail = [
                {
                    "type": "value_error",
                    "loc": ["body", "image"],
                    "msg": "Image could not be decoded",
                }
            ]
            return JSONResponse({"detail": detail}, status_code=422)
        if isinstance(error, HTTPPolicyError) and error.kind == ErrorKind.BUSY:
            return JSONResponse({"detail": "Recognition queue full"}, status_code=503)
        mapped: dict[type[Exception], tuple[int, str]] = {
            _BodyTooLargeError: (413, "Request body is too large"),
            _ClientDisconnectedError: (499, "Client disconnected from recognition request"),
            BackendInvalid: (502, "Recognition backend returned an invalid response"),
            BackendUnavailable: (503, "Recognition backend is unavailable"),
            TimeoutError: (408, "Recognition request exceeded timeout"),
            HTTPPolicyError: (408, "Recognition request exceeded timeout"),
        }
        for exc_type, (status, detail_msg) in mapped.items():
            if isinstance(error, exc_type):
                return JSONResponse({"detail": detail_msg}, status_code=status)
        raise error

    async def _admit(
        self, stack: AsyncExitStack, _request: Request, deadline: Deadline
    ) -> None:
        """Acquire the single recognition slot without reading the body."""
        try:
            await stack.enter_async_context(self.admission.transaction(deadline))
        except HTTPPolicyError as error:
            if error.kind == ErrorKind.DEADLINE:
                raise HTTPException(
                    408, "Recognition request exceeded timeout"
                ) from None
            raise HTTPException(503, "Recognition queue full") from None

    def _parse_request(
        self, raw_body: bytes
    ) -> ClassifyRequest | SimilarityRequest:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            raise ContractError(422, "body", "Request body must be valid JSON") from None
        if not isinstance(payload, dict):
            raise ContractError(422, "body", "Request body must be a JSON object")
        try:
            return RECOGNIZE_REQUEST_ADAPTER.validate_python(payload)
        except ValidationError as error:
            first = error.errors()[0]
            raw_loc = first.get("loc", ("body",))
            loc = ".".join(
                str(part)
                for part in raw_loc
                if isinstance(part, int) or part in {"task", "image", "labels", "candidates", "minScore", "minMargin", "body"}
            ) or "body"
            err_type = str(first.get("type", ""))
            if err_type == "value_error":
                msg = str(first.get("msg", "Invalid field")).removeprefix("Value error, ")
            else:
                msg = _SAFE_VALIDATION_MESSAGES.get(err_type, "Invalid field")
            raise ContractError(422, loc, msg) from None

    def _decode_images(
        self, parsed: ClassifyRequest | object
    ) -> tuple[list[bytes], list[str]]:
        if isinstance(parsed, ClassifyRequest):
            return [decode_base64_image(parsed.image, "image")], list(parsed.labels)
        query = decode_base64_image(parsed.image, "image")
        candidates = [
            decode_base64_image(item, f"candidates.{idx}")
            for idx, item in enumerate(parsed.candidates)
        ]
        return [query, *candidates], []

    async def _run_backend(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        deadline: Deadline,
        receiver: _RequestReceiver,
    ) -> BackendResult:
        if receiver.disconnected.is_set():
            raise _ClientDisconnectedError
        job = asyncio.create_task(
            self.backend.recognize(task, images, labels, deadline)
        )
        disconnect = asyncio.create_task(receiver.disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                (job, disconnect),
                timeout=deadline.require(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError
            if disconnect in done:
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job
                raise _ClientDisconnectedError
            return await job
        finally:
            for pending in (job, disconnect):
                if not pending.done():
                    pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pending

    def _elapsed_ms(self, started: float, deadline: Deadline) -> int:
        """Time a successful answer, refused once the deadline has passed."""
        deadline.require()
        return max(0, int((self._clock() - started) * 1000))

    def _unsupported(
        self, reason: str, started: float, deadline: Deadline
    ) -> JSONResponse:
        response = RecognizeResponse(
            outcome="unsupported",
            backend=self.backend.name,
            model=self.backend.model,
            elapsed_ms=self._elapsed_ms(started, deadline),
            scores=None,
            matches=[],
            reason="format" if reason == "format" else "task",
        )
        return JSONResponse(response.to_payload(), status_code=200)
