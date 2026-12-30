"""API contracts and cancellation across opt-in and legacy transports."""

# ruff: noqa: D103, ANN202, ANN002, ANN003, F811, PLR2004, PT018, ASYNC110, PLC0415, ARG001 - standalone fixture/operator conventions.

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx2
import pytest
from fastapi import HTTPException, Request
from starlette.testclient import TestClient

from main import app
from src.admission import run_until_disconnect
from src.endpoints import dispatch_item
from src.http_policy import Disposition, ErrorKind, HTTPPolicyError
from src.http_transport import HTTPAdmission, HTTPExecution
from src.models import LinkRequest, LinkResponse, Solution
from src.utils import BrowserDepClass, browser_admission, get_browser_factory
from tests.http_transport_test import local_server  # noqa: F401 - pytest fixture


@pytest.fixture
def browser_probe():
    events = []
    dep = BrowserDepClass(MagicMock(), MagicMock())

    @asynccontextmanager
    async def lease():
        events.append("enter")
        try:
            yield dep
        finally:
            events.append("close")

    async def read(request, actual_dep, http_request, *, timer=None):
        assert actual_dep is dep
        events.append((request.cmd, request.has_scripts, timer))
        return LinkResponse(
            request_id=http_request.state.byparr_request_id,
            message="Success",
            solution=Solution(
                url=request.url, status=200, user_agent="fixture-browser"
            ),
            start_timestamp=99,
        )

    app.dependency_overrides[get_browser_factory] = lambda: lease
    try:
        with patch("src.endpoints.read_item", side_effect=read):
            yield events
    finally:
        del app.dependency_overrides[get_browser_factory]


@pytest.mark.parametrize("transport", ["http", "auto"])
def test_real_http_success_no_browser(local_server, browser_probe, transport):
    base, seen = local_server
    request_id = str(uuid4())
    with TestClient(app) as client:
        response = client.post(
            "/v1",
            json={
                "url": base + "/start",
                "transport": transport,
                "requestId": request_id,
            },
        )
        assert response.status_code == 200
        assert response.json()["solution"]["status"] == 201
        assert (
            response.json()["requestId"]
            == response.headers["x-request-id"]
            == request_id
        )
        assert client.get("/queue/" + request_id).status_code == 404
        assert client.get("/ready").json()["http"]["active"] == 0
    assert len(seen) == 2
    assert browser_probe == []


@pytest.mark.parametrize("path", ["/denied", "/limited"])
def test_denial_and_limit_are_not_fallback(local_server, browser_probe, path):
    base, seen = local_server
    with TestClient(app) as client:
        response = client.post("/v1", json={"url": base + path, "transport": "auto"})
    assert response.status_code == 200
    assert response.json()["solution"]["status"] in {403, 429}
    assert len(seen) == 1
    assert browser_probe == []


def test_positive_interstitial_only_auto_fallback(local_server, browser_probe):
    base, seen = local_server
    with TestClient(app) as client:
        explicit = client.post(
            "/v1", json={"url": base + "/challenge", "transport": "http"}
        )
        assert explicit.json()["solution"]["status"] == 403
        assert browser_probe == []
        automatic = client.post(
            "/v1", json={"url": base + "/challenge", "transport": "auto"}
        )
    assert automatic.status_code == 200
    assert automatic.json()["solution"]["userAgent"] == "fixture-browser"
    assert automatic.json()["startTimestamp"] != 99
    assert len(seen) == 2
    assert browser_probe[0] == "enter" and browser_probe[-1] == "close"
    assert 0 < browser_probe[1][2].remaining() <= 60


def test_explicit_and_auto_post_and_browser_options(local_server, browser_probe):
    base, seen = local_server
    with TestClient(app) as client:
        for payload in [
            {"transport": "unknown"},
            {"transport": "http", "script": "() => 1"},
            {
                "transport": "http",
                "cmd": "request.post",
                "preflightUrl": base + "/start",
            },
            {"transport": "http", "cmd": "request.post", "replayPostOnChallenge": True},
            {"transport": "http", "maxTimeout": 0},
        ]:
            assert (
                client.post("/v1", json={"url": base + "/final", **payload}).status_code
                == 422
            )
        assert browser_probe == []
        explicit = client.post(
            "/v1",
            json={
                "url": base + "/post307",
                "transport": "http",
                "cmd": "request.post",
                "postData": "x=1",
            },
        )
        assert explicit.json()["solution"]["status"] == 201
        for payload in [
            {"transport": "auto", "cmd": "request.post", "postData": "x=1"},
            {"transport": "auto", "script": "() => 1"},
            {},
        ]:
            assert (
                client.post("/v1", json={"url": base + "/final", **payload}).status_code
                == 200
            )
    assert len(seen) == 2  # only the explicit HTTP POST and its 307 redirect
    assert browser_probe.count("enter") == browser_probe.count("close") == 3


def test_no_fallback_on_network_failure_and_proxy_precedence(browser_probe):
    with (
        patch("src.endpoints.execute_http", new_callable=AsyncMock) as http,
        TestClient(app) as client,
    ):
        http.side_effect = HTTPPolicyError(ErrorKind.NETWORK)
        response = client.post(
            "/v1",
            json={"url": "https://example.test/", "transport": "auto"},
            headers={
                "X-Proxy-Server": "http://proxy.test:8080",
                "X-Proxy-Username": "fixture",
                "X-Proxy-Password": "example",
            },
        )
    assert response.status_code == 502
    assert browser_probe == []
    assert http.call_args.kwargs["proxy"] == {
        "server": "http://proxy.test:8080",
        "username": "fixture",
        "password": "example",
    }


@pytest.mark.asyncio
async def test_duplicate_and_queue_feedback_across_transports(browser_probe):
    admission = HTTPAdmission(1, 1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(request, *, request_id, deadline, **_):
        async with admission.transaction(deadline, request_id):
            entered.set()
            await release.wait()
            return HTTPExecution(
                Disposition.RESPONSE,
                LinkResponse(
                    request_id=request_id,
                    message="Success",
                    solution=Solution(url=request.url, status=200),
                    start_timestamp=1,
                ),
            )

    first, second = str(uuid4()), str(uuid4())

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        with (
            patch("src.endpoints.execute_http", side_effect=hold),
            patch("src.endpoints.http_admission", admission),
        ):
            payload = {
                "url": "https://example.test/",
                "transport": "http",
                "requestId": first,
            }
            one = asyncio.create_task(client.post("/v1", json=payload))
            await asyncio.wait_for(entered.wait(), 2)
            two = asyncio.create_task(
                client.post("/v1", json={**payload, "requestId": second})
            )
            try:
                async with asyncio.timeout(2):
                    while admission.waiting != 1:
                        await asyncio.sleep(0)
                assert (await client.get("/queue/" + first)).json()["state"] == "active"
                assert (await client.get("/queue/" + second)).json()["position"] == 1
                duplicate = await client.post(
                    "/v1", json={**payload, "transport": "browser"}
                )
                assert duplicate.status_code == 409
                assert (
                    await client.post(
                        "/v1", json={**payload, "requestId": str(uuid4())}
                    )
                ).status_code == 503
                assert browser_probe == []
            finally:
                release.set()
                results = await asyncio.gather(one, two)
            assert all(response.status_code == 200 for response in results)
            assert (await client.get("/queue/" + first)).status_code == 404
            assert (
                await client.post("/v1", json={**payload, "transport": "browser"})
            ).status_code == 200


@pytest.mark.asyncio
async def test_disconnect_cancels_operation_and_releases_admission():
    ready, disconnect = asyncio.Event(), asyncio.Event()
    admission = HTTPAdmission(1, 0)
    from src.http_policy import Deadline

    async def operation():
        async with admission.transaction(Deadline(5), "fixture"):
            ready.set()
            await asyncio.Event().wait()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    request = Request({"type": "http"}, receive=receive)
    task = asyncio.create_task(run_until_disconnect(operation(), request))
    await ready.wait()
    disconnect.set()
    with pytest.raises(HTTPException) as error:
        await task
    assert error.value.status_code == 499
    assert admission.active == admission.waiting == 0
    assert admission.feedback("fixture") is None


def test_shared_deadline_includes_fallback_cleanup(browser_probe):
    async def delayed(request, *, deadline, **_):
        await asyncio.sleep(0.6)
        return HTTPExecution(
            Disposition.BROWSER_REQUIRED,
            LinkResponse(
                message="Success",
                solution=Solution(url=request.url, status=403),
                start_timestamp=1,
            ),
        )

    async def browser_slow(*_, timer):
        assert timer.remaining() < 0.5
        await asyncio.sleep(1)

    with (
        patch("src.endpoints.execute_http", side_effect=delayed),
        patch("src.endpoints.read_item", side_effect=browser_slow),
        TestClient(app) as client,
    ):
        result = client.post(
            "/v1",
            json={"url": "https://example.test/", "transport": "auto", "maxTimeout": 1},
        )
    assert result.status_code == 408
    assert browser_probe == ["enter", "close"]


def test_real_explicit_proxy_auth_not_bypassed(
    local_server, browser_probe, monkeypatch
):
    proxy, seen = local_server
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    # The fixture handles the absolute-form HTTP request itself; it never
    # forwards traffic or resolves this reserved hostname.
    with TestClient(app) as client:
        response = client.post(
            "/v1",
            json={"url": "http://proxy-fixture.invalid/document", "transport": "http"},
            headers={
                "X-Proxy-Server": proxy,
                "X-Proxy-Username": "fixture",
                "X-Proxy-Password": "example",
            },
        )
    assert response.status_code == 200
    assert response.json()["solution"]["status"] == 201
    assert len(seen) == 1
    assert seen[0][1] == "http://proxy-fixture.invalid/document"
    assert seen[0][2]["Proxy-Authorization"] == "Basic Zml4dHVyZTpleGFtcGxl"
    assert browser_probe == []


class _SlowManager:
    """Installed-manager shape: close, then stop the driver, on one exit path."""

    def __init__(self, *, start=0.0, close=0.0):
        self.delays, self.events = (start, close), []

    async def __aenter__(self):
        self.events.append("start")
        await asyncio.sleep(self.delays[0])
        context = MagicMock(close=AsyncMock(), new_page=AsyncMock())
        return MagicMock(new_context=AsyncMock(return_value=context))

    async def __aexit__(self, *_):
        self.events.append("close")
        await asyncio.sleep(self.delays[1])
        self.events.append("driver stopped")


async def _interstitial(request, **_):
    return HTTPExecution(
        Disposition.BROWSER_REQUIRED,
        LinkResponse(
            message="Success",
            solution=Solution(url=request.url, status=403),
            start_timestamp=1,
        ),
    )


async def _read(request, *_, **__):
    return LinkResponse(
        message="Success",
        solution=Solution(url=request.url, status=200),
        start_timestamp=1,
    )


def test_deadline_during_close_finishes_teardown_before_handoff():
    slow, following = _SlowManager(close=1.6), _SlowManager()
    managers = iter([slow, following])

    def launch(**_):
        if following is (manager := next(managers)):
            assert slow.events[-1] == "driver stopped"
        return manager

    job = {"url": "https://example.test/", "maxTimeout": 1}
    with (
        patch("src.endpoints.execute_http", side_effect=_interstitial),
        patch("src.endpoints.read_item", side_effect=_read),
        patch("src.utils.InvisiblePlaywright", side_effect=launch),
        TestClient(app) as client,
    ):
        assert client.post("/v1", json=job | {"transport": "auto"}).status_code == 408
        assert slow.events == ["start", "close", "driver stopped"]
        assert not client.get("/ready").json()["browser"]["active"]
        assert client.post("/v1", json=job).status_code == 200


@pytest.mark.asyncio
async def test_disconnect_during_browser_startup_releases_the_slot():
    manager, gone, read = _SlowManager(start=0.1), asyncio.Event(), AsyncMock()

    async def receive():
        await gone.wait()
        return {"type": "http.disconnect"}

    request = Request({"type": "http", "headers": [], "state": {}}, receive=receive)
    factory = await get_browser_factory(http_request=request)
    with (
        patch("src.endpoints.execute_http", side_effect=_interstitial),
        patch("src.endpoints.read_item", read),
        patch("src.utils.InvisiblePlaywright", return_value=manager),
    ):
        job = LinkRequest(url="https://example.test/", transport="auto")
        task = asyncio.create_task(dispatch_item(job, factory, request))
        while not manager.events:
            await asyncio.sleep(0.01)
        gone.set()
        with pytest.raises(HTTPException) as error:
            await asyncio.wait_for(task, 2)
    assert error.value.status_code == 499
    assert not browser_admission.status()["active"]
    read.assert_not_called()
