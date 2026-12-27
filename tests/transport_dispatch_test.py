"""Offline browser dispatch contracts; no browser, target or proxy is contacted."""

# ruff: noqa: PT009, PT027, D102, ANN202, ANN003 - standalone fixture/operator conventions.

import asyncio
from contextlib import asynccontextmanager
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException, Request
from starlette.testclient import TestClient

from main import app
from src.admission import BrowserAdmission
from src.models import LinkResponse, Solution
from src.utils import BrowserDepClass, get_browser_factory


class BrowserLeaseTests(IsolatedAsyncioTestCase):
    async def test_factory_is_inert_until_entered(self):
        admission = BrowserAdmission(2)
        request_id = str(uuid4())
        request = Request(
            {
                "type": "http",
                "state": {
                    "byparr_request_id": request_id,
                    "byparr_scripted": True,
                },
            }
        )
        browser = AsyncMock()
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=browser)
        manager.__aexit__ = AsyncMock(return_value=False)
        with (
            patch("src.utils.browser_admission", admission),
            patch("src.utils.InvisiblePlaywright", return_value=manager) as launch,
        ):
            factory = await get_browser_factory(
                "http://proxy.test:8080",
                "example",
                "fixture",
                request,
            )
            lease = factory()
            launch.assert_not_called()
            self.assertFalse(admission.status()["active"])
            self.assertIsNone(admission.feedback(request_id))
            async with lease as dep:
                self.assertIsInstance(dep, BrowserDepClass)
                self.assertTrue(admission.status()["active"])
                self.assertEqual(admission.feedback(request_id)["state"], "active")
                launch.assert_called_once()
                self.assertEqual(
                    launch.call_args.kwargs["proxy"],
                    {
                        "server": "http://proxy.test:8080",
                        "username": "example",
                        "password": "fixture",
                    },
                )
                browser.new_context.assert_awaited_once_with(
                    bypass_csp=True, service_workers="block"
                )
            browser.new_context.return_value.close.assert_awaited_once()
            manager.__aexit__.assert_awaited_once()
            self.assertFalse(admission.status()["active"])
            self.assertIsNone(admission.feedback(request_id))

    async def test_cancellation_releases_context_and_admission(self):
        admission = BrowserAdmission(1)
        browser = AsyncMock()
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=browser)
        manager.__aexit__ = AsyncMock(return_value=False)
        entered = asyncio.Event()

        async def operate():
            factory = await get_browser_factory()
            async with factory():
                entered.set()
                await asyncio.Event().wait()

        with (
            patch("src.utils.browser_admission", admission),
            patch("src.utils.InvisiblePlaywright", return_value=manager),
        ):
            task = asyncio.create_task(operate())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            browser.new_context.return_value.close.assert_awaited_once()
            manager.__aexit__.assert_awaited_once()
            self.assertFalse(admission.status()["active"])


class DispatchAPITests(TestCase):
    def test_api_contract_and_cleanup_for_legacy_get_post_and_script(self):
        events = []
        dep = BrowserDepClass(MagicMock(), MagicMock())

        @asynccontextmanager
        async def lease():
            events.append("enter")
            try:
                yield dep
            finally:
                events.append("close")

        async def execute(request, actual_dep, http_request, **_options):
            self.assertIs(actual_dep, dep)
            events.append((request.cmd, request.has_scripts, request.post_data))
            return LinkResponse(
                requestId=http_request.state.byparr_request_id,
                message="Success",
                solution=Solution(url=request.url, status=200),
                startTimestamp=1,
            )

        app.dependency_overrides[get_browser_factory] = lambda: lease
        try:
            with (
                patch("src.endpoints.read_item", side_effect=execute),
                TestClient(app) as client,
            ):
                for data in (
                    {},
                    {"cmd": "request.post", "postData": "x=1"},
                    {"script": "() => null"},
                ):
                    request_id = str(uuid4())
                    response = client.post(
                        "/v1",
                        json={
                            "url": "https://example.test/",
                            "requestId": request_id,
                            **data,
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["requestId"], request_id)
                    self.assertEqual(response.headers["x-request-id"], request_id)
                    self.assertEqual(events[-1], "close")
        finally:
            del app.dependency_overrides[get_browser_factory]
        self.assertEqual(
            events,
            [
                "enter",
                ("request.get", False, None),
                "close",
                "enter",
                ("request.post", False, "x=1"),
                "close",
                "enter",
                ("request.get", True, None),
                "close",
            ],
        )

    def test_invalid_request_never_enters_lease_and_failure_closes_it(self):
        events = []

        @asynccontextmanager
        async def lease():
            events.append("enter")
            try:
                yield BrowserDepClass(MagicMock(), MagicMock())
            finally:
                events.append("close")

        app.dependency_overrides[get_browser_factory] = lambda: lease
        try:
            with (
                patch(
                    "src.endpoints.read_item",
                    side_effect=HTTPException(502, "Fixture error"),
                ),
                TestClient(app) as client,
            ):
                invalid = client.post(
                    "/v1", json={"url": "https://example.test/", "cmd": "invalid"}
                )
                self.assertEqual(invalid.status_code, 422)
                self.assertEqual(events, [])
                failure = client.post("/v1", json={"url": "https://example.test/"})
                self.assertEqual(failure.status_code, 502)
                self.assertEqual(events, ["enter", "close"])
        finally:
            del app.dependency_overrides[get_browser_factory]

    def test_actual_browser_response_handler_and_proxy_headers_through_dispatch(self):
        page, context = AsyncMock(), AsyncMock()
        page.url = "https://example.test/actual"
        page.on = MagicMock()
        page.remove_listener = MagicMock()
        context.cookies.return_value = []
        response = MagicMock(status=201, headers={"content-type": "application/json"})
        response.request.headers = {"user-agent": "Fixture Browser"}
        response.text = AsyncMock(return_value='{"created":true}')
        dep = BrowserDepClass(page, context)
        captured = []

        async def fake_browser(**options):
            captured.append(options)
            try:
                yield dep
            finally:
                captured.append("closed")

        request_id = str(uuid4())
        with (
            patch("src.utils.get_browser", fake_browser),
            patch(
                "src.endpoints._submit_navigation",
                AsyncMock(return_value=(False, None, response)),
            ),
            TestClient(app) as client,
        ):
            result = client.post(
                "/v1",
                json={
                    "url": page.url,
                    "cmd": "request.post",
                    "postData": "x=1",
                    "requestId": request_id,
                },
                headers={
                    "X-Proxy-Server": "http://proxy.test:8080",
                    "X-Proxy-Username": "fixture",
                    "X-Proxy-Password": "example",
                },
            )
        self.assertEqual(result.status_code, 200, result.text)
        solution = result.json()["solution"]
        self.assertEqual(solution["status"], 201)
        self.assertEqual(solution["response"], '{"created":true}')
        self.assertEqual(solution["userAgent"], "Fixture Browser")
        self.assertEqual(result.json()["requestId"], request_id)
        self.assertEqual(captured[0]["x_proxy_server"], "http://proxy.test:8080")
        self.assertEqual(captured[0]["x_proxy_username"], "fixture")
        self.assertEqual(captured[0]["x_proxy_password"], "example")
        self.assertEqual(
            captured[0]["http_request"].state.byparr_request_id, request_id
        )
        self.assertEqual(captured[1:], ["closed"])

    def test_openapi_preserves_operation_and_proxy_parameters(self):
        operation = app.openapi()["paths"]["/v1"]["post"]
        self.assertEqual(operation["operationId"], "read_item_v1_post")
        self.assertEqual(
            {p["name"] for p in operation["parameters"]},
            {
                "X-Proxy-Server",
                "X-Proxy-Username",
                "X-Proxy-Password",
            },
        )
