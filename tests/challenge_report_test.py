"""Report a check that is still on the page, and hand it to a person (R6.1, R6.3, R6.6)."""

# ruff: noqa: ANN202, D107, FBT001, PLR2004 - standalone fixture conventions.

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from main import app
from src import assist as assist_view
from src import challenge, consts, endpoints
from src.assist import AssistOutcome as Outcome
from src.engine import Error as PlaywrightError
from src.engine import TimeoutError as PlaywrightTimeoutError
from src.http_policy import Disposition
from src.http_transport import HTTPExecution
from src.models import LinkRequest, LinkResponse, ScriptResult, Solution
from src.utils import get_browser_factory
from tests.post_test import dependency

KEY = "Sup3r-Secret_Assist-Key-0123456789"
URL = "https://example.test/post"
NOTICE = "<body>Wait a moment, checking your browser ...</body>"
WIDGET = {"kind": "checkbox_widget", "state": "unsupported"}
KNOWN = ["interstitial", "verification_page", "cookie_redirect", "browser_notice"]
TRANSPORTS = {
    "browser": {},
    "auto": {"transport": "auto"},
    "scripts": {"script": "() => 1"},
}


def unresolved(kind: str) -> dict[str, str]:
    """Give the report for a known check."""
    return {"kind": kind, "state": "unresolved"}


class Site:
    """A page showing one check, or none, that tests change while a request runs."""

    def __init__(self) -> None:
        self.shown: str | None = None
        self.passed = False  # the widget has filled in its response
        self.looks = 0
        self.dep = dependency()
        page = self.dep.page
        self.handlers: dict[str, Callable] = {}
        page.on = self.handlers.__setitem__
        page.locator = self.locator
        page.content = AsyncMock(
            side_effect=lambda: NOTICE if self.shown == "browser_notice" else "<p>x</p>"
        )

    def show(self, kind: str | None) -> None:
        """Commit another document."""
        self.shown = kind
        self.handlers["framenavigated"](self.dep.page.main_frame)

    async def present(self, kind: str) -> bool:
        """Stand for the page probe of one known check."""
        await asyncio.sleep(0)
        return self.shown == kind

    def locator(self, selector: str) -> MagicMock:
        """Match the one widget and its response field."""
        kinds = {
            variant[0]: kind
            for kind, rows in challenge.WIDGETS.items()
            for variant in rows
        }
        self.looks += selector in kinds
        is_field = selector.startswith("[name=")
        there = is_field or (
            selector == challenge.WIDGETS[self.shown][0][0]
            if self.shown in challenge.WIDGETS
            else False
        )
        match = MagicMock(count=AsyncMock(return_value=int(there)))
        box = {"x": 10, "y": 10, "width": 300, "height": 70}
        match.bounding_box = AsyncMock(return_value=box)
        match.filter.return_value.all = AsyncMock(return_value=[match])
        match.first.input_value = AsyncMock(
            side_effect=lambda **_: "token" if self.passed else ""
        )
        return match


@pytest.fixture(autouse=True)
def _no_key_in_logs(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """No test may leave the key in any log line."""
    caplog.set_level(logging.DEBUG)
    yield
    for when in ("setup", "call"):
        for record in caplog.get_records(when):
            assert KEY not in record.getMessage() + str(record.exc_text or "")


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """Serve one fake page through the real /v1 endpoint."""
    site = Site()

    async def interstitial(_page: object) -> bool:
        return await site.present("interstitial")

    async def verification(_page: object) -> bool:
        return await site.present("verification_page")

    async def redirect(_page: object) -> bool:
        return await site.present("cookie_redirect")

    monkeypatch.setattr(challenge, "_interstitial_shown", interstitial)
    monkeypatch.setattr(challenge, "NOTICE_SECONDS", 0.3)
    monkeypatch.setattr(challenge, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(challenge, "CLICK_SETTLE", 0)
    monkeypatch.setattr(challenge, "checkbox_already_answered", AsyncMock())
    monkeypatch.setattr(challenge, "click_checkbox", AsyncMock(return_value=False))
    for module in (challenge, endpoints):
        monkeypatch.setattr(module, "edgeone_verification_present", verification)
        monkeypatch.setattr(module, "javascript_redirect_present", redirect)
    site.dep.page.frame_locator = MagicMock(
        return_value=MagicMock(
            locator=MagicMock(return_value=MagicMock(click=AsyncMock()))
        )
    )

    script = SimpleNamespace(
        install=AsyncMock(),
        run=AsyncMock(return_value=ScriptResult(value=1)),
        check_size=MagicMock(),
        close=AsyncMock(),
    )
    monkeypatch.setattr(endpoints, "BrowserScript", lambda *_: script)
    site.script = script

    async def blocked(request: LinkRequest, **_: object) -> HTTPExecution:
        return HTTPExecution(
            Disposition.BROWSER_REQUIRED,
            LinkResponse(
                message="Success",
                solution=Solution(url=request.url, status=403),
                start_timestamp=1,
            ),
        )

    monkeypatch.setattr(endpoints, "execute_http", blocked)
    site.leases = 0

    @asynccontextmanager
    async def lease():
        site.leases += 1
        yield site.dep

    app.dependency_overrides[get_browser_factory] = lambda: lease
    yield site
    del app.dependency_overrides[get_browser_factory]


@pytest.fixture
def report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the setting on."""
    monkeypatch.setattr(endpoints, "CHALLENGE_REPORT", True)


@pytest.fixture
def assist(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stand in for the person: each session runs the next planned action."""
    state = SimpleNamespace(allowed=True, actions=[], kinds=[], calls=[])

    async def operate(_page: object, *, cleared: Callable, **options: object):
        state.calls.append(options)
        state.kinds.append(options["kind"])
        outcome = state.actions.pop(0)()
        if outcome is Outcome.CLEARED:
            assert await asyncio.wait_for(cleared(), 2)
        return outcome

    monkeypatch.setattr(assist_view, "operate", operate)
    monkeypatch.setattr(
        assist_view, "transport_allowed", lambda _request: state.allowed
    )
    monkeypatch.setattr(consts, "ASSIST_ORIGIN", "http://localhost")
    return state


def watch_posts(site: Site, answer_shows: str | None = None) -> list[str]:
    """Record each address that is really requested by POST, and show its answer."""
    page, submitted = site.dep.page, []
    answer = page.goto.return_value
    routes: list[Callable] = []

    async def route(_pattern: str, handler: Callable) -> None:
        routes.append(handler)

    async def goto(url: str, **_: object):
        navigation = MagicMock(continue_=AsyncMock())
        navigation.request.is_navigation_request.return_value = True
        navigation.request.frame = page.main_frame
        navigation.request.headers = {}
        for handler in routes[-1:]:
            await handler(navigation)
        if any(
            call.kwargs.get("method") == "POST"
            for call in navigation.continue_.await_args_list
        ):
            submitted.append(url)
            site.shown = answer_shows
        return answer

    page.route, page.goto = route, AsyncMock(side_effect=goto)
    return submitted


def post(**options: object):
    """Send one request with a short budget."""
    with TestClient(app) as client:
        answer = client.post("/v1", json={"url": URL, "maxTimeout": 1, **options})
    assert KEY not in answer.text
    return answer


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("kind", KNOWN)
def test_failure_names_the_check_that_is_left(site: Site, kind: str, transport: str):
    """408 and 502 keep their status; the check stands beside the detail."""
    site.shown = kind
    answer = post(**TRANSPORTS[transport])
    assert answer.status_code == (502 if kind == "browser_notice" else 408)
    assert answer.json()["challenge"] == unresolved(kind)
    assert set(answer.json()) == {"detail", "challenge"}


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("kind", KNOWN)
def test_failure_is_unchanged_without_the_setting(
    site: Site, kind: str, transport: str
):
    """Nothing is added while report and assist are off."""
    site.shown = kind
    answer = post(**TRANSPORTS[transport])
    assert answer.status_code == (502 if kind == "browser_notice" else 408)
    assert set(answer.json()) == {"detail"}


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_page_with_a_widget_is_reported(site: Site, transport: str):
    """A page the service cannot finish is still answered with 200."""
    site.shown = "checkbox_widget"
    answer = post(**TRANSPORTS[transport])
    assert answer.status_code == 200
    assert answer.json()["challenge"] == WIDGET


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_no_look_for_widgets_without_the_setting(site: Site, transport: str):
    """Off means not one page probe more."""
    site.shown = "checkbox_widget"
    answer = post(**TRANSPORTS[transport])
    assert answer.status_code == 200
    assert "challenge" not in answer.json()
    assert site.looks == 0


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_ordinary_and_passed_pages_report_nothing(site: Site, transport: str):
    """Neither a page without a check nor a passed widget is a check."""
    assert "challenge" not in post(**TRANSPORTS[transport]).json()
    site.shown, site.passed = "checkbox_widget", True
    assert "challenge" not in post(**TRANSPORTS[transport]).json()


@pytest.mark.usefixtures("report")
def test_http_answer_never_reports(site: Site, monkeypatch: pytest.MonkeyPatch):
    """The HTTP transport has no page."""

    async def answered(request: LinkRequest, **_: object) -> HTTPExecution:
        response = LinkResponse(
            message="Success",
            solution=Solution(url=request.url, status=403),
            start_timestamp=1,
        )
        return HTTPExecution(Disposition.RESPONSE, response)

    monkeypatch.setattr(endpoints, "execute_http", answered)
    for transport in ("http", "auto"):
        answer = post(transport=transport)
        assert answer.status_code == 200
        assert "challenge" not in answer.json()
    assert site.leases == 0


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("key", [None, KEY])
def test_challenged_post_stays_a_bare_409(
    site: Site,
    assist: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    key: str | None,
):
    """A POST is never sent again by itself, whoever passed the check."""
    site.shown = "interstitial"

    def pass_it() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    async def solve(*_: object) -> None:
        pass_it()

    assist.actions = [pass_it]
    monkeypatch.setattr(endpoints, "solve_challenge", solve)
    answer = post(cmd="request.post", postData="x=1", assistKey=key)
    assert answer.status_code == 409
    assert set(answer.json()) == {"detail"}
    assert site.dep.page.goto.await_count == 1


@pytest.mark.usefixtures("report")
def test_script_leaves_what_counts(site: Site):
    """A script operates the page itself, so it is looked at afterwards."""
    site.shown = "checkbox_widget"

    async def run() -> ScriptResult:
        site.shown = "verification_page"
        return ScriptResult(value=1)

    site.script.run = run
    assert post(script="() => 1").json()["challenge"] == unresolved("verification_page")

    async def finish() -> ScriptResult:
        site.shown = None
        return ScriptResult(value=1)

    site.shown, site.script.run = "checkbox_widget", finish
    assert "challenge" not in post(script="() => 1").json()


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_timeout_during_navigation_saw_no_check(site: Site, transport: str):
    """Nothing is claimed about a page that never came."""
    site.dep.page.goto = AsyncMock(side_effect=PlaywrightTimeoutError("slow"))
    answer = post(**TRANSPORTS[transport])
    assert answer.status_code == 408
    assert set(answer.json()) == {"detail"}


@pytest.mark.usefixtures("report")
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("gone", [False, True])
def test_outer_deadline_reports_what_was_last_seen(
    site: Site, monkeypatch: pytest.MonkeyPatch, transport: str, gone: bool
):
    """The deadline that ends the work can only repeat what the work saw."""
    monkeypatch.setattr(endpoints, "FINISH_SECONDS", 0)
    site.shown = "interstitial"

    async def hang(*_: object) -> None:
        await asyncio.sleep(30)

    async def solve(*_: object) -> None:
        if gone:
            site.shown = None
            site.dep.page.content = hang
        else:
            await hang()

    monkeypatch.setattr(endpoints, "solve_challenge", solve)
    answer = post(**TRANSPORTS[transport])
    assert answer.status_code == 408
    expected = None if gone else unresolved("interstitial")
    assert answer.json().get("challenge") == expected


@pytest.mark.usefixtures("report")
def test_page_after_a_check_does_not_inherit_it(site: Site):
    """An error of the next document is not an unresolved check."""
    site.shown = "verification_page"

    async def click(**_: object) -> None:
        site.show(None)
        site.dep.page.content = AsyncMock(side_effect=PlaywrightError("broken"))

    site.dep.page.frame_locator.return_value.locator.return_value.click = click
    answer = post()
    assert answer.status_code == 502
    assert set(answer.json()) == {"detail"}


@pytest.mark.usefixtures("report")
def test_unanswered_probe_does_not_fail_the_page(site: Site):
    """The report is an addition: a page that does not answer it is still delivered."""
    site.dep.page.locator = MagicMock(side_effect=PlaywrightError("busy"))
    answer = post()
    assert answer.status_code == 200
    assert "challenge" not in answer.json()


@pytest.mark.parametrize("kind", ["interstitial", "verification_page"])
def test_person_passes_a_known_check(site: Site, assist: SimpleNamespace, kind: str):
    """The service does not click itself, and goes on when the check has gone."""
    site.shown = kind

    def pass_it() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    assist.actions = [pass_it]
    answer = post(assistKey=KEY, requestId="3f2504e0-4f89-41d3-9a0c-0305e82c3301")
    assert answer.status_code == 200
    assert "challenge" not in answer.json()
    (call,) = assist.calls
    assert call["request_id"] == "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
    assert (call["key"], call["kind"]) == (KEY, kind)
    challenge.click_checkbox.assert_not_awaited()
    site.dep.page.frame_locator.assert_not_called()


def test_person_may_try_a_verification_again(site: Site, assist: SimpleNamespace):
    """Only the service's own attempt is limited to one."""
    site.shown = "verification_page"

    def fail() -> Outcome:
        site.show("verification_page")
        return Outcome.DONE

    def between_documents() -> Outcome:
        site.show(None)
        asyncio.get_running_loop().call_later(0.05, site.show, "verification_page")
        return Outcome.CLEARED

    def finish() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    async def load(*_: object, **__: object) -> None:
        await asyncio.sleep(0.1)

    site.dep.page.wait_for_load_state = load
    assist.actions = [between_documents, finish]
    assert post(assistKey=KEY).status_code == 200
    assert assist.kinds == ["verification_page"] * 2
    site.shown, assist.actions = "verification_page", [fail]
    assert post(assistKey=KEY).status_code == 408


@pytest.mark.parametrize("outcome", ["DONE", "EXPIRED"])
@pytest.mark.parametrize("kind", ["interstitial", "verification_page"])
def test_done_is_not_believed(
    site: Site, assist: SimpleNamespace, kind: str, outcome: str
):
    """A known check that is still there fails the request and is named."""
    site.shown = kind
    assist.actions = [lambda: Outcome[outcome]]
    answer = post(assistKey=KEY)
    assert answer.status_code == 408
    assert answer.json()["challenge"] == unresolved(kind)
    assert len(assist.calls) == 1


@pytest.mark.parametrize("outcome", ["DONE", "EXPIRED"])
def test_widget_left_after_done_is_reported(
    site: Site, assist: SimpleNamespace, outcome: str
):
    """One session per document; then the page is delivered as it is."""
    site.shown = "checkbox_widget"
    assist.actions = [lambda: Outcome[outcome]]
    answer = post(assistKey=KEY)
    assert answer.status_code == 200
    assert answer.json()["challenge"] == WIDGET
    assert assist.kinds == ["checkbox_widget"]


@pytest.mark.parametrize(("passed", "status"), [(False, 200), (True, 409)])
def test_widget_after_a_post(
    site: Site, assist: SimpleNamespace, passed: bool, status: int
):
    """Only a widget that was really passed makes it a challenged POST."""
    site.shown = "checkbox_widget"

    def done() -> Outcome:
        site.passed = passed
        return Outcome.DONE

    assist.actions = [done]
    answer = post(cmd="request.post", postData="x=1", assistKey=KEY)
    assert answer.status_code == status
    assert answer.json().get("challenge") == (WIDGET if status == 200 else None)
    assert site.dep.page.goto.await_count == 1


@pytest.mark.parametrize("outcome", ["DONE", "EXPIRED"])
def test_known_check_left_after_a_post(
    site: Site, assist: SimpleNamespace, outcome: str
):
    """The POST was sent, so its answer is the page that is named."""
    site.shown = "interstitial"
    assist.actions = [lambda: Outcome[outcome]]
    answer = post(cmd="request.post", postData="x=1", assistKey=KEY)
    assert (answer.status_code, answer.json()) == (
        408,
        {
            "detail": "The check is still on the page",
            "challenge": unresolved("interstitial"),
        },
    )
    assert site.dep.page.goto.await_count == 1


@pytest.mark.parametrize(("again", "status"), [(False, 200), (True, 409)])
def test_permitted_replay_after_a_person_passed_the_check(
    site: Site, assist: SimpleNamespace, again: bool, status: int
):
    """One more POST, and none after that."""
    site.shown = "interstitial"

    def pass_it() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    def pass_and_meet_another() -> Outcome:
        pass_it()
        if again:
            site.dep.page.goto.side_effect = lambda *_, **__: (
                setattr(site, "shown", "interstitial")
                or site.dep.page.goto.return_value
            )
        return Outcome.CLEARED

    assist.actions = [pass_and_meet_another, pass_it]
    job = {"cmd": "request.post", "postData": "x=1", "replayPostOnChallenge": True}
    assert post(**job, assistKey=KEY).status_code == status
    assert site.dep.page.goto.await_count == 2


def test_every_document_can_be_handed_over(site: Site, assist: SimpleNamespace):
    """A widget can lead to the next one."""
    site.shown = "checkbox_widget"

    def move_on() -> Outcome:
        site.show("puzzle_widget")
        return Outcome.DONE

    def finish() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    assist.actions = [move_on, finish]
    answer = post(assistKey=KEY)
    assert answer.status_code == 200
    assert "challenge" not in answer.json()
    assert assist.kinds == ["checkbox_widget", "puzzle_widget"]


def test_preflight_page_can_be_handed_over(site: Site, assist: SimpleNamespace):
    """The preflight is where a POST's check is meant to be passed."""
    site.shown = "interstitial"

    def finish() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    assist.actions = [finish]
    job = {"cmd": "request.post", "postData": "x=1", "preflightUrl": URL}
    assert post(**job, assistKey=KEY).status_code == 200
    assert assist.kinds == ["interstitial"]


@pytest.mark.parametrize("outcome", ["DONE", "EXPIRED"])
@pytest.mark.parametrize("kind", ["checkbox_widget", "interstitial"])
def test_check_left_on_the_preflight_stops_the_post(
    site: Site, assist: SimpleNamespace, kind: str, outcome: str
):
    """The destination has no check, so only the preflight can report one."""
    site.shown = kind
    submitted = watch_posts(site)
    assist.actions = [lambda: Outcome[outcome]]
    job = {"cmd": "request.post", "postData": "x=1", "preflightUrl": URL + "/first"}
    answer = post(**job, assistKey=KEY)
    left = WIDGET if kind == "checkbox_widget" else unresolved(kind)
    detail = "The check is still on the preflight page; the POST was not sent"
    assert (answer.status_code, answer.json()) == (
        408,
        {"detail": detail, "challenge": left},
    )
    assert submitted == []
    assert site.dep.page.goto.await_count == 1


TIMED_OUT = "Timed out while loading the page or solving the challenge"
NOT_SENT = "The check is still on the preflight page; the POST was not sent"
UNATTENDED = {
    ("browser_notice", "page"): (502, "Unresolved browser check"),
    ("browser_notice", "answer"): (502, "Unresolved browser check"),
    ("browser_notice", "preflight"): (408, NOT_SENT),
    ("cookie_redirect", "page"): (408, TIMED_OUT),
    ("cookie_redirect", "answer"): (408, TIMED_OUT),
    ("cookie_redirect", "preflight"): (408, TIMED_OUT),
}


@pytest.mark.parametrize(("kind", "place"), UNATTENDED)
def test_check_without_anything_to_operate(
    site: Site, assist: SimpleNamespace, kind: str, place: str
):
    """Nobody is asked; only a preflight's own detail tells that no POST went out."""
    site.shown = None if place == "answer" else kind
    submitted = watch_posts(site, answer_shows=kind if place == "answer" else None)
    job = {} if place == "page" else {"cmd": "request.post", "postData": "x=1"}
    if place == "preflight":
        job["preflightUrl"] = URL + "/first"
    answer = post(**job, assistKey=KEY)
    status, detail = UNATTENDED[kind, place]
    assert (answer.status_code, answer.json()) == (
        status,
        {"detail": detail, "challenge": unresolved(kind)},
    )
    assert submitted == ([URL] if place == "answer" else [])
    assert assist.calls == []


def test_widget_passed_on_the_preflight_lets_the_post_go_once(
    site: Site, assist: SimpleNamespace
):
    """What a person passed there is no challenged POST."""
    site.shown = "checkbox_widget"
    submitted = watch_posts(site)

    def finish() -> Outcome:
        site.show(None)
        return Outcome.CLEARED

    assist.actions = [finish]
    job = {"cmd": "request.post", "postData": "x=1", "preflightUrl": URL + "/first"}
    answer = post(**job, assistKey=KEY)
    assert answer.status_code == 200
    assert "challenge" not in answer.json()
    assert submitted == [URL]


@pytest.mark.usefixtures("report")
def test_widget_on_the_preflight_stops_nothing_without_a_key(site: Site):
    """Nobody was asked to pass it."""
    site.shown = "checkbox_widget"
    submitted = watch_posts(site)
    job = {"cmd": "request.post", "postData": "x=1", "preflightUrl": URL + "/first"}
    assert post(**job).status_code == 200
    assert submitted == [URL]


def test_person_does_not_wait_for_an_idle_network(site: Site, assist: SimpleNamespace):
    """A page that never stops loading must not use up the person's time."""
    waits = []

    async def wait(state: str, *, timeout: float) -> None:  # noqa: ASYNC109
        waits.append((state, timeout))

    site.dep.page.wait_for_load_state = wait
    assert post(assistKey=KEY, maxTimeout=600).status_code == 200
    assert max(limit for state, limit in waits if state == "networkidle") <= 15000
    waits.clear()
    assert post(maxTimeout=600).status_code == 200
    assert max(limit for state, limit in waits if state == "networkidle") > 15000
    assert assist.calls == []


REFUSED = [
    {"transport": "http"},
    {"transport": "auto"},
    {"script": "() => 1"},
    {"initScript": "1"},
    {"maxTimeout": 0},
    {"maxTimeout": 601},
    {"maxTimeout": 601000},
    {"assistKey": KEY[:21]},
    {"assistKey": KEY * 4},
    {"assistKey": KEY + "\n"},
    {"assistKey": KEY + "é"},
    {"assistKey": [KEY]},
]


@pytest.mark.parametrize("options", REFUSED)
def test_refusals_come_before_a_browser(
    site: Site, assist: SimpleNamespace, options: dict
):
    """A key that cannot be used fails the request instead of being ignored."""
    answer = post(**{"assistKey": KEY, **options})
    assert answer.status_code == 422
    assert KEY[:21] not in answer.text
    assert (site.leases, assist.calls) == (0, [])


def test_key_is_refused_while_assist_is_off(site: Site):
    """Off means refused, not ignored."""
    assert post(assistKey=KEY).status_code == 422
    assert site.leases == 0
    assert post(assistKey=None).status_code == 200


def test_key_over_another_transport_is_refused(site: Site, assist: SimpleNamespace):
    """The key must come the way the assist view is used."""
    assist.allowed = False
    assert post(assistKey=KEY).status_code == 422
    assert site.leases == 0
    assert post().status_code == 200


@pytest.mark.usefixtures("assist")
def test_model_never_shows_the_key():
    """Neither a repr nor a validation error may repeat it."""
    request = LinkRequest(url=URL, assistKey=KEY, maxTimeout=600)
    assert KEY not in repr(request) + str(request) + request.model_dump_json()
    for options in (*REFUSED[:7], {"url": "ftp://x"}):
        with pytest.raises(ValidationError) as error:
            LinkRequest(**{"url": URL, "assistKey": KEY, **options})
        assert KEY not in str(error.value) + repr(error.value)


def test_schema_has_the_key_only_with_assist(monkeypatch: pytest.MonkeyPatch):
    """The document of an installation without assist does not change."""
    assert "Challenge" not in app.openapi()["components"]["schemas"]
    assert "assistKey" not in LinkRequest.model_json_schema()["properties"]
    monkeypatch.setattr(consts, "ASSIST_ORIGIN", "http://localhost")
    assert "assistKey" in LinkRequest.model_json_schema()["properties"]
