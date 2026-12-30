import asyncio
import contextlib
import time
import warnings
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from playwright.async_api import Frame, Response, Route
from starlette.responses import JSONResponse

from src.admission import run_until_disconnect, wait_for_disconnect
from src.challenge import (
    answered_by_check,
    challenge_present,
    edgeone_verification_present,
    javascript_redirect_present,
    outlast_notice,
    solve_challenge,
    solve_edgeone,
)
from src.consts import VERSION
from src.content import build_response_content
from src.engine import Error as PlaywrightError
from src.engine import TimeoutError as PlaywrightTimeoutError
from src.epub import deliver
from src.http_policy import Deadline, Disposition, HTTPPolicyError
from src.http_transport import execute_http, http_admission
from src.models import (
    HealthcheckResponse,
    LinkRequest,
    LinkResponse,
    Solution,
)
from src.proxy import select_proxy
from src.relay import relay_status
from src.scripting import BrowserScript
from src.usage import usage
from src.utils import (
    BrowserDepClass,
    BrowserFactory,
    BrowserWork,
    TimeoutTimer,
    browser_admission,
    browser_work,
    get_browser_factory,
    logger,
    remaining_ms,
)

warnings.filterwarnings("ignore", category=SyntaxWarning)


# After maxTimeout, to read the settled page or fetch its PDF.
FINISH_SECONDS = 30
# For the browser to report a navigation that broke a page call.
COMMIT_SECONDS = 2
REPORT_SECONDS = 0.25

router = APIRouter()
router.post("/v1/epub")(deliver)

_recognition_probe: Callable[[], Awaitable[dict[str, object]]] | None = None


def set_recognition_probe(
    probe: Callable[[], Awaitable[dict[str, object]]] | None,
) -> None:
    """Register or clear the optional /ready recognition status hook."""
    global _recognition_probe  # noqa: PLW0603
    _recognition_probe = probe


BrowserFactoryDep = Annotated[BrowserFactory, Depends(get_browser_factory)]


@router.get("/ready")
async def readiness() -> dict[str, object]:
    """Report API readiness without browser launch or external traffic."""
    payload: dict[str, object] = {
        "status": "ok",
        "version": VERSION,
        "browser": browser_admission.status(),
        "http": http_admission.status(),
        "relay": relay_status(),
    }
    if _recognition_probe is not None:
        payload["recognition"] = await _recognition_probe()
    return payload


@router.get("/usage")
async def browser_usage() -> dict[str, object]:
    """Report browser work by site since the start, without paths or queries."""
    return usage.report()


@router.get("/queue/{request_id}")
async def queue_feedback(request_id: UUID) -> JSONResponse:
    """Return this live request's current position without using a browser."""
    feedback = browser_admission.feedback(str(request_id)) or http_admission.feedback(
        str(request_id)
    )
    headers = {"Cache-Control": "no-store"}
    if feedback is None:
        raise HTTPException(404, "Request not tracked", headers=headers)
    return JSONResponse(feedback, headers=headers)


@router.get("/", include_in_schema=False)
def read_root():
    """Redirect to /docs."""
    logger.debug("Redirecting to /docs")
    return RedirectResponse(url="/docs", status_code=301)


@router.get("/health")
async def health_check(browser: BrowserFactoryDep, http_request: Request = None):
    """Health check endpoint."""

    async def check() -> LinkResponse:
        async with browser() as dep:
            return await read_item(
                LinkRequest.model_construct(url="https://google.com"), dep
            )

    health_check_request = await run_until_disconnect(check(), http_request)

    if health_check_request.solution.status != HTTPStatus.OK:
        raise HTTPException(
            status_code=500,
            detail="Health check failed",
        )

    return HealthcheckResponse(user_agent=health_check_request.solution.user_agent)


@router.post("/v1", name="read_item")
async def dispatch_item(
    request: LinkRequest, browser: BrowserFactoryDep, http_request: Request = None
) -> LinkResponse:
    """Select the requested transport before acquiring a browser lease."""
    if request.transport == "browser" or (
        request.transport == "auto"
        and (request.cmd != "request.get" or request.has_scripts)
    ):
        return await run_until_disconnect(
            _browse(request, browser, http_request), http_request
        )

    request_id = (
        getattr(http_request.state, "byparr_request_id", None)
        if http_request
        else request.request_id
    )
    headers = http_request.headers if http_request else {}
    proxy = select_proxy(
        headers.get("x-proxy-server"),
        headers.get("x-proxy-username"),
        headers.get("x-proxy-password"),
    )
    try:
        deadline = Deadline(request.max_timeout)
        result = await run_until_disconnect(
            execute_http(
                request, proxy=proxy, request_id=request_id, deadline=deadline
            ),
            http_request,
        )
        if (
            request.transport == "http"
            or result.disposition != Disposition.BROWSER_REQUIRED
        ):
            return result.response

        # Only an eligible GET reached this point. Keep the original URL and
        # selected proxy, but never transplant HTTP cookies into Firefox.
        # The HTTP queue, redirects and subsequent browser acquisition share
        # this one deadline; legacy browser-only queue timing is unchanged.
        async with asyncio.timeout(deadline.require()):
            response = await run_until_disconnect(
                _browse(request, browser, http_request, timer=deadline), http_request
            )
            response.start_timestamp = result.response.start_timestamp
            return response
    except HTTPPolicyError as error:
        raise HTTPException(error.status_code, str(error)) from None
    except TimeoutError:
        raise HTTPException(408, "HTTP-first operation exceeded maxTimeout") from None


async def _browse(
    request: LinkRequest,
    browser: BrowserFactory,
    http_request: Request | None,
    *,
    timer: Deadline | None = None,
) -> LinkResponse:
    """Run one request in its own browser and count it for its site."""
    work, finished = BrowserWork(), None
    token = browser_work.set(work)
    try:
        async with browser() as dep:
            response = await read_item(request, dep, http_request, timer=timer)
        # A deadline while closing still fails the request.
        finished = response
        return response
    finally:
        browser_work.reset(token)
        usage.record(request, finished, work)


async def read_item(
    request: LinkRequest,
    dep: BrowserDepClass,
    http_request: Request = None,
    *,
    timer: TimeoutTimer | Deadline | None = None,
) -> LinkResponse:
    """Execute a request in an acquired browser context."""
    request_id = (
        getattr(http_request.state, "byparr_request_id", None) if http_request else None
    )
    if request.has_scripts:
        result = await _run_scripted_request(request, dep, http_request)
        result.request_id = UUID(request_id) if request_id else None
        return result
    # Page calls have no limit of their own: a script that never yields would
    # hold the only browser for good.
    try:
        async with asyncio.timeout(request.max_timeout + FINISH_SECONDS):
            return await _read_page(request, dep, request_id, timer=timer)
    except TimeoutError:
        logger.error("The page did not respond in time")
        raise HTTPException(408, "The page did not respond in time") from None


async def _read_page(
    request: LinkRequest,
    dep: BrowserDepClass,
    request_id: str | None,
    *,
    timer: TimeoutTimer | Deadline | None,
) -> LinkResponse:
    """Navigate, solve and read one page without scripts."""
    start_time = int(time.time() * 1000)
    timer = timer or TimeoutTimer(duration=request.max_timeout)
    request.url = request.url.replace('"', "").strip()

    navigation_responses: list[Response] = []

    def capture_response(response: Response) -> None:
        if (
            response.request.is_navigation_request()
            and response.request.frame == dep.page.main_frame
        ):
            navigation_responses.append(response)

    dep.page.on("response", capture_response)
    try:
        challenge_detected, page_html, page_request = await _submit_navigation(
            dep, request, timer, navigation_responses
        )
        if navigation_responses:
            page_request = navigation_responses[-1]
    except (TimeoutError, PlaywrightTimeoutError) as e:
        logger.error("Timed out while loading the page or solving the challenge")
        raise HTTPException(
            status_code=408,
            detail="Timed out while loading the page or solving the challenge",
        ) from e
    except PlaywrightError:
        # Browser diagnostics can include the full temporary delivery URL.
        logger.error("Could not reach the target")
        raise HTTPException(
            status_code=502,
            detail="Could not reach the target",
        ) from None
    finally:
        dep.page.remove_listener("response", capture_response)
    if page_request is None:
        raise HTTPException(
            status_code=502, detail="Target navigation produced no HTTP response"
        )

    cookie_urls = [request.url]
    if dep.page.url and dep.page.url not in cookie_urls:
        cookie_urls.append(dep.page.url)
    cookies = await dep.context.cookies(cookie_urls)
    content_type, response_content = await build_response_content(
        dep.page,
        request,
        page_request,
        challenge_detected=challenge_detected,
        page_html=page_html,
    )

    user_agent = (
        page_request.request.headers.get("user-agent") or "" if page_request else ""
    )

    return LinkResponse(
        request_id=request_id,
        message="Success",
        solution=Solution(
            user_agent=user_agent,
            url=dep.page.url,
            status=page_request.status,
            cookies=cookies,
            headers=page_request.headers if page_request else {},
            response=response_content,
            content_type=content_type,
        ),
        start_timestamp=start_time,
    )


async def _run_scripted_request(
    request: LinkRequest, dep: BrowserDepClass, http_request: Request | None
) -> LinkResponse:
    """Enforce the API budget and react to client cancellation from the host."""
    operation = asyncio.create_task(_read_scripted_item(request, dep))
    disconnect = None
    try:
        async with asyncio.timeout(request.max_timeout):
            watched = http_request is not None and getattr(
                http_request.state, "byparr_watched", False
            )
            if http_request is not None and not watched:
                disconnect = asyncio.create_task(wait_for_disconnect(http_request))
                done, _ = await asyncio.wait(
                    (operation, disconnect), return_when=asyncio.FIRST_COMPLETED
                )
                if disconnect in done:
                    raise HTTPException(
                        499, "Client disconnected from browser operation"
                    )
            return await operation
    except TimeoutError as error:
        raise HTTPException(408, "Browser operation exceeded maxTimeout") from error
    finally:
        for task in (operation, disconnect):
            if task is not None:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


async def _read_scripted_item(
    request: LinkRequest, dep: BrowserDepClass
) -> LinkResponse:
    """Navigate, execute the supplied recipe and keep output distinct from HTML."""
    start_time = int(time.time() * 1000)
    timer = TimeoutTimer(duration=request.max_timeout)
    session = BrowserScript(dep, request, timer)
    responses: list[Response] = []

    def capture_navigation(response: Response) -> None:
        if (
            response.request.is_navigation_request()
            and response.request.frame == dep.page.main_frame
        ):
            responses.append(response)

    dep.page.on("response", capture_navigation)
    try:
        await session.install()
        challenged, html, target = await _submit_navigation(
            dep, request, timer, responses
        )
        target = responses[-1] if responses else target
        if target is None:
            raise HTTPException(502, "Target navigation produced no HTTP response")
        page_url = dep.page.url
        content_type, content = await build_response_content(
            dep.page, request, target, challenge_detected=challenged, page_html=html
        )
        result = await session.run()
        cookie_urls = [
            page_url,
            *(record["url"] for record in result.captures.values()),
        ]
        cookies = await dep.context.cookies(cookie_urls)
        user_agent = target.request.headers.get("user-agent", "")
        session.check_size(
            {
                "scriptResult": result.model_dump(by_alias=True),
                "cookies": cookies,
                "userAgent": user_agent,
            }
        )
        return LinkResponse(
            message="Success",
            start_timestamp=start_time,
            solution=Solution(
                url=page_url,
                status=target.status,
                headers=target.headers,
                response=content,
                content_type=content_type,
                user_agent=user_agent,
                cookies=cookies,
            ),
            scriptResult=result,
        )
    except PlaywrightTimeoutError as error:
        raise HTTPException(408, "Browser operation exceeded maxTimeout") from error
    except PlaywrightError as error:
        raise HTTPException(
            502, "Browser navigation or scripting initialization failed"
        ) from error
    finally:
        dep.page.remove_listener("response", capture_navigation)
        await session.close()


async def _submit_navigation(
    dep: BrowserDepClass,
    request: LinkRequest,
    timer: TimeoutTimer,
    navigation_responses: list[Response],
) -> tuple[bool, str | None, object]:
    """Perform preflight and at most one explicitly authorized POST replay."""

    async def submit() -> tuple[bool, str | None, object]:
        challenged, html, answer = await _navigate_and_solve(dep, request, timer)
        if (
            request.cmd == "request.post"
            and not challenged
            and answer
            and navigation_responses
            and navigation_responses[-1] is not answer
        ):
            # A check can move on unseen; the page it leads to is not the answer.
            challenged = await answered_by_check(answer, timer)
        return challenged, html, answer

    if request.preflight_url:
        preflight = LinkRequest(
            url=request.preflight_url,
            max_timeout=request.max_timeout,
            block_media=request.block_media,
        )
        await setup_routes(preflight, dep)
        await _navigate_and_solve(dep, preflight, timer)
        navigation_responses.clear()
    await setup_routes(request, dep)
    result = await submit()
    if request.cmd != "request.post" or not result[0]:
        return result
    if not request.replay_post_on_challenge:
        raise HTTPException(
            status_code=409,
            detail="POST encountered a challenge; it was not resubmitted. Use a preflightUrl or explicitly permit replayPostOnChallenge for a replay-safe operation.",
        )
    navigation_responses.clear()
    await setup_routes(request, dep)
    result = await submit()
    if result[0]:
        raise HTTPException(
            status_code=409,
            detail="POST was challenged again after the single permitted replay; no further submission was made.",
        )
    return result


async def setup_routes(request: LinkRequest, dep: BrowserDepClass) -> None:
    """Override only the next main-frame navigation; keep challenge traffic intact."""
    if not (request.block_media or request.cmd == "request.post" or request.headers):
        return
    pending_navigation = True

    async def handle_route(route: Route) -> None:
        nonlocal pending_navigation
        if request.block_media and route.request.resource_type in (
            "image",
            "media",
            "font",
        ):
            await route.abort()
            return
        if (
            pending_navigation
            and route.request.is_navigation_request()
            and route.request.frame == dep.page.main_frame
        ):
            pending_navigation = False
            headers = {
                **route.request.headers,
                **{k.lower(): v for k, v in request.headers.items()},
            }
            if request.cmd == "request.post":
                headers.setdefault("content-type", "application/x-www-form-urlencoded")
                await route.continue_(
                    method="POST", post_data=request.post_data or "", headers=headers
                )
                return
            if request.headers:
                await route.continue_(headers=headers)
                return
        if request.has_scripts:
            await route.fallback()
        else:
            await route.continue_()

    await dep.page.route("**/*", handle_route)


async def _navigate_and_solve(
    dep: BrowserDepClass,
    request: LinkRequest,
    timer: TimeoutTimer,
) -> tuple[bool, str | None, object]:
    """Return the completed document, following recognized challenge transitions."""
    page_request = await dep.page.goto(
        request.url,
        timeout=remaining_ms(timer),
        **({"wait_until": "domcontentloaded"} if request.has_scripts else {}),
    )
    challenged = False
    edgeone_attempted = False
    committed = asyncio.Event()

    def document_committed(frame: Frame) -> None:
        if frame == dep.page.main_frame:
            committed.set()

    # Observe before inspecting markup: same-URL reloads are transitions too.
    dep.page.on("framenavigated", document_committed)
    try:
        while True:
            committed.clear()
            try:
                if await edgeone_verification_present(dep.page):
                    if edgeone_attempted:
                        raise HTTPException(
                            408,
                            "EdgeOne challenge unresolved after one verification attempt",
                        )
                    edgeone_attempted = True
                    challenged = True
                    await solve_edgeone(dep.page, timer, committed)
                    continue
                detected, page_html = await _settle_document(
                    dep, request, timer, committed
                )
            except PlaywrightError:
                # A page call can break just before its reload is reported.
                # Without one, leave time to report the error itself.
                grace = min(timer.remaining() - REPORT_SECONDS, COMMIT_SECONDS)
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(grace):
                        await committed.wait()
                if not committed.is_set():
                    raise
                continue
            challenged |= detected
            if page_html is not None:
                return challenged, page_html, page_request
    finally:
        dep.page.remove_listener("framenavigated", document_committed)


async def _settle_document(
    dep: BrowserDepClass,
    request: LinkRequest,
    timer: TimeoutTimer,
    committed: asyncio.Event,
) -> tuple[bool, str | None]:
    """Inspect one document; None means its transition must be inspected again."""
    await dep.page.wait_for_load_state(
        state="domcontentloaded", timeout=remaining_ms(timer)
    )
    if await javascript_redirect_present(dep.page):
        logger.info("JavaScript cookie interstitial; awaiting its navigation")
        await asyncio.wait_for(committed.wait(), timeout=timer.remaining())
        return True, None
    challenged = await challenge_present(dep.page)
    if challenged:
        if (work := browser_work.get()) is not None:
            work.challenged = True
        await solve_challenge(dep.page, timer)
    if not request.has_scripts:
        await _wait_for_networkidle(dep, timer)
    if (
        committed.is_set()
        or await javascript_redirect_present(dep.page)
        or await challenge_present(dep.page)
        or await edgeone_verification_present(dep.page)
    ):
        return challenged, None
    page_html = await dep.page.content()
    if await outlast_notice(dep.page, page_html, timer.remaining()):
        return True, None
    return challenged, None if committed.is_set() else page_html


async def _wait_for_networkidle(dep: BrowserDepClass, timer: TimeoutTimer) -> None:
    """Wait for network idle, tolerating post-DOM-load stalls."""
    try:
        await dep.page.wait_for_load_state("networkidle", timeout=remaining_ms(timer))
    except PlaywrightTimeoutError:
        logger.info(
            "networkidle timed out after domcontentloaded; continuing with loaded page"
        )
