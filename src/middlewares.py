import asyncio
import time
from http import HTTPStatus
from json import JSONDecodeError
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import ValidationError
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.epub import Edition
from src.models import LinkRequest
from src.utils import logger

# Streamed deliveries: a stalled reader must not hold its slot or scratch.
SEND_SECONDS = {"/v1/epub": 30, "/v1/relay": 120}
# Room for every valid request, even 1 MiB of postData escaped as \uXXXX.
MAX_REQUEST_BYTES = 8 * 1024 * 1024


class LimitBody:
    """Refuse an oversized request while it arrives, before anything parses it."""

    def __init__(self, app: ASGIApp, admits_first: str | None = None):
        """Wrap the application; one POST path judges its declared size itself."""
        self.app = app
        self.admits_first = admits_first

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Check the declared size first, then count what really arrives."""
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        refusal = JSONResponse({"detail": "Request body is too large"}, 413)
        declared = Headers(scope=scope).get("content-length", "")
        deferred = scope["method"] == "POST" and scope["path"] == self.admits_first
        if (
            not deferred
            and declared.isdecimal()
            and int(declared[:20]) > MAX_REQUEST_BYTES
        ):
            return await refusal(scope, receive, send)
        received, started = 0, False

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_REQUEST_BYTES:
                raise HTTPException(413)  # stops whoever reads the body
            return message

        async def answer(message: Message) -> None:
            nonlocal started
            if received <= MAX_REQUEST_BYTES or started:
                started = True
                await send(message)

        # Readers report the stop in different ways, so the answer is given here.
        try:
            await self.app(scope, counted, answer)
        except Exception:
            if received <= MAX_REQUEST_BYTES or started:
                raise
        if received > MAX_REQUEST_BYTES and not started:
            await refusal(scope, receive, send)
        return None


class LogRequest(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp):
        """Own canonical IDs for the lifetime of an ASGI request."""
        super().__init__(app)
        self._request_ids: set[str] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Release the reserved ID on every response or cancellation."""
        # Keep the canonical ID reserved across either transport, including the
        # whole EPUB response stream and all cancellation/cleanup paths.
        try:
            return await self._call_with_send_deadline(scope, receive, send)
        finally:
            tracked = scope.get("state", {}).pop("byparr_registered_request_id", None)
            if tracked is not None:
                self._request_ids.discard(tracked)

    async def _call_with_send_deadline(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Bound the actual downstream send outside BaseHTTPMiddleware's bridge."""
        if scope["type"] != "http" or scope["path"] not in SEND_SECONDS:
            return await super().__call__(scope, receive, send)
        deadline = asyncio.timeout(None)
        limit = SEND_SECONDS[scope["path"]]

        async def bounded(message) -> None:
            if (
                message["type"] == "http.response.start"
                and message["status"] == HTTPStatus.OK
            ):
                deadline.reschedule(asyncio.get_running_loop().time() + limit)
            await send(message)

        try:
            async with deadline:
                if scope["path"] == "/v1/relay":
                    # BaseHTTPMiddleware ends a failed stream as if it were
                    # complete. The relay needs neither its log nor its ID.
                    await self.app(scope, receive, bounded)
                else:
                    await super().__call__(scope, receive, bounded)
        except TimeoutError:
            if not deadline.expired():
                raise
            # Return with an incomplete response: the server closes the socket.
            # Never attempt a second status or terminate a partial file as success.
            logger.warning("Response send deadline exceeded")

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint):
        """Log requests."""
        if request.url.path not in {"/v1", "/v1/epub"} or request.method != "POST":
            return await call_next(request)

        start_time = time.perf_counter()
        try:
            if request.url.path == "/v1/epub":
                if any(k.lower().startswith("x-proxy-") for k in request.headers):
                    return JSONResponse({"detail": "Invalid headers"}, status_code=422)
                request_body = Edition.model_validate(await request.json())
                request_body.origin()
            else:
                request_body = LinkRequest.model_validate(await request.json())
                request.state.byparr_scripted = request_body.has_scripts
        except HTTPException as error:
            return JSONResponse({"detail": error.detail}, status_code=error.status_code)
        except ValidationError, JSONDecodeError, UnicodeDecodeError:
            return JSONResponse(
                status_code=422, content={"detail": "Invalid Byparr request"}
            )
        request.state.byparr_request_id = str(request_body.request_id or uuid4())
        request_id = request.state.byparr_request_id
        if request_id in self._request_ids:
            return JSONResponse(
                {"detail": "Request ID already active or queued"},
                status_code=409,
                headers={"X-Request-ID": request_id},
            )
        self._request_ids.add(request_id)
        request.state.byparr_registered_request_id = request_id
        logger.info("Starting request %s", request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.byparr_request_id
        process_time = time.perf_counter() - start_time

        if response.status_code == HTTPStatus.OK:
            logger.info(f"Done {request_id} in {process_time:.2f}s")
        else:
            logger.warning(f"Failed {request_id} in {process_time:.2f}s")

        return response
