"""Offline tests for the assist view: its rules, limits and end, on a fake page."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware

from main import GracefulServer
from src import assist, errors
from src.assist import AssistOutcome, operate
from src.engine import Error as PlaywrightError
from src.middlewares import LimitBody, LogRequest
from src.models import LinkRequest
from src.utils import TimeoutTimer

# ruff: noqa: ANN002, ANN003, ANN202, ASYNC110, C901, D102, D103, D107, PLR0915, PLR2004, SLF001

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://assist.example"
HTTPS = {"Host": "assist.example", "X-Forwarded-Proto": "https"}
ID = "6f1c1f0e-3f5b-4a57-9d9e-0c1d2e3f4a5b"
KEY = "unit-test-key-0123456789abcdef"
OTHER_KEY = "unit-test-key-fedcba9876543210"
TEXT = "typed-by-a-person"
CLICK = {"type": "click", "x": 123.5, "y": 456.25}
JPEG = b"\xff\xd8\xff\xe0picture"
WIDTH, HEIGHT = 800, 600
TEST_SECONDS = 15


class FakePage:
    """Records what reaches the page; an operation can be made to hang."""

    def __init__(self) -> None:
        self.viewport_size = {"width": WIDTH, "height": HEIGHT}
        self.mouse = SimpleNamespace(
            move=self._operation("move"),
            down=self._operation("down"),
            up=self._operation("up"),
        )
        self.keyboard = SimpleNamespace(
            press=self._operation("press"), type=self._operation("type")
        )
        self.calls: list[tuple] = []
        self.times: list[float] = []
        self.qualities: list[int] = []
        self.pictures: list[bytes | Exception] = [JPEG]
        self.hanging: set[str] = set()
        self.running: set[str] = set()
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    async def _run(self, name: str) -> None:
        assert name not in self.running, "two at a time"
        self.running.add(name)
        try:
            await asyncio.sleep(0)
            if name in self.hanging:
                await asyncio.Event().wait()
        finally:
            self.running.discard(name)

    def _operation(self, name: str):
        async def operation(*args) -> None:
            self.calls.append((name, *args))
            await self._run(name)

        return operation

    async def screenshot(self, *, quality: int, **_options) -> bytes:
        self.calls.append(("screenshot",))
        self.times.append(asyncio.get_running_loop().time())
        self.qualities.append(quality)
        await self._run("screenshot")
        picture = self.pictures.pop(0) if len(self.pictures) > 1 else self.pictures[0]
        if isinstance(picture, Exception):
            raise picture
        return picture

    def inputs(self) -> list[tuple]:
        return [call for call in self.calls if call[0] != "screenshot"]


async def never() -> bool:
    return False


def make_app() -> FastAPI:
    """Wrap the view as main.py does."""
    app = FastAPI()
    app.add_middleware(GZipMiddleware)
    app.add_middleware(LogRequest)
    app.add_middleware(LimitBody)
    errors.install(app)
    assist.install(app)
    return app


def client(peer: str = "192.0.2.7", headers: dict | None = None) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=make_app(), client=(peer, 40000))
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://service",
        headers=HTTPS if headers is None else headers,
        timeout=TEST_SECONDS,
    )


def key(value: str = KEY) -> dict[str, str]:
    return {"X-Assist-Key": value}


def session_tasks() -> list[asyncio.Task]:
    """List the tasks that operate() creates."""
    names = ("Session.", "_until_cleared", "_open")
    return [t for t in asyncio.all_tasks() if any(n in repr(t) for n in names)]


@asynccontextmanager
async def running(
    page: FakePage, *, seconds: int = 60, cleared=never, **options
) -> AsyncIterator[asyncio.Task[AssistOutcome]]:
    """Run operate() like a request does, and leave nothing behind."""
    values = {"request_id": ID, "key": KEY, "kind": "fixture"} | options
    task = asyncio.create_task(
        operate(page, cleared=cleared, timer=TimeoutTimer(duration=seconds), **values)
    )
    await until(lambda: values["request_id"] in assist._sessions or task.done())
    try:
        yield task
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        assert not session_tasks()


async def until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def post(web: httpx.AsyncClient, body: object, value: str = KEY):
    return await web.post(f"/assist/{ID}/input", json=body, headers=key(value))


def visible(answer: httpx.Response) -> tuple:
    return answer.status_code, answer.content, sorted(answer.headers.items())


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assist, "ASSIST_ORIGIN", ORIGIN)


@pytest.fixture(autouse=True)
def _private_log() -> Iterator[None]:
    """Fail every test whose log holds an ID, a key, a text or a coordinate."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler(level=logging.DEBUG)
    handler.emit = records.append
    # The server's own loggers do not propagate to the root.
    names = ("", "uvicorn", "uvicorn.error", "uvicorn.access")
    loggers = [logging.getLogger(name) for name in names]
    before = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
    yield
    for logger, level in zip(loggers, before, strict=True):
        logger.removeHandler(handler)
        logger.setLevel(level)
    formatter = logging.Formatter()
    log = "\n".join(formatter.format(r) for r in records if r.name != "httpx")
    secrets = (ID, KEY, OTHER_KEY, TEXT, "123.5", "456.25")
    assert not [secret for secret in secrets if secret in log]


# Access


@pytest.mark.asyncio
async def test_every_refusal_is_the_same_404() -> None:
    """No refusal tells which rule it broke, on any path."""
    good = HTTPS | key()
    cases: dict[str, tuple[str, list[tuple[str, str]]]] = {
        "missing key": (ID, list(HTTPS.items())),
        "empty key": (ID, list((HTTPS | key("")).items())),
        "wrong key": (ID, list((HTTPS | key(OTHER_KEY)).items())),
        "two keys": (ID, [*good.items(), ("X-Assist-Key", KEY)]),
        "unknown ID": (ID.replace("6", "7"), list(good.items())),
        "path as ID": ("..%2f..", list(good.items())),
        "malformed ID": (ID[:-1], list(good.items())),
        "malformed ID, wrong key": (ID + "0", list((HTTPS | key(OTHER_KEY)).items())),
        "other host": (ID, list((good | {"Host": "other.example"}).items())),
        "other port": (ID, list((good | {"Host": "assist.example:81"}).items())),
        "two hosts": (ID, [*good.items(), ("Host", "assist.example")]),
        "other origin": (ID, [*good.items(), ("Origin", "https://other.example")]),
        "null origin": (ID, [*good.items(), ("Origin", "null")]),
        "http origin": (ID, [*good.items(), ("Origin", "http://assist.example")]),
        "two origins": (ID, [*good.items(), ("Origin", ORIGIN), ("Origin", ORIGIN)]),
        "no proto": (ID, list(({"Host": HTTPS["Host"]} | key()).items())),
        "two protos": (ID, [*good.items(), ("X-Forwarded-Proto", "https")]),
        "joined protos": (
            ID,
            list((good | {"X-Forwarded-Proto": "https, https"}).items()),
        ),
        "http proto": (ID, list((good | {"X-Forwarded-Proto": "http"}).items())),
    }
    page = FakePage()
    async with asyncio.timeout(TEST_SECONDS), running(page), client(headers={}) as web:
        assert (await web.get(f"/assist/{ID}", headers=good)).status_code == 200
        reference = None
        for name, (request_id, headers) in cases.items():
            for method, path, body in (
                ("GET", "", None),
                ("GET", "/picture", None),
                ("POST", "/input", CLICK),
            ):
                answer = await web.request(
                    method,
                    f"/assist/{request_id}{path}",
                    # httpx adds its own Host unless one is given.
                    headers=httpx.Headers(headers),
                    json=body,
                )
                reference = reference or visible(answer)
                assert answer.status_code == 404, name
                assert visible(answer) == reference, name
        for method in ("POST", "PUT", "DELETE", "OPTIONS"):
            answer = await web.request(method, f"/assist/{ID}", headers=good)
            assert visible(answer) == reference
        for name in ("other host", "other origin", "no proto", "http proto"):
            answer = await web.get("/assist", headers=httpx.Headers(cases[name][1]))
            assert visible(answer) == reference, name
        assert page.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spelling",
    [ID.upper(), ID.replace("-", ""), f"{{{ID}}}", f"urn:uuid:{ID}"],
)
async def test_an_id_may_be_written_as_the_request_may_write_it(spelling) -> None:
    assert str(LinkRequest(url=ORIGIN, requestId=spelling).request_id) == ID
    page = FakePage()
    async with asyncio.timeout(TEST_SECONDS), running(page), client() as web:
        path = f"/assist/{spelling}"
        assert (await web.get(path, headers=key())).status_code == 200
        picture = await web.get(path + "/picture", headers=key())
        assert picture.content == JPEG
        sent = await web.post(path + "/input", json=CLICK, headers=key())
        assert sent.status_code == 202
        refused = await web.get(path, headers=key(OTHER_KEY))
        assert refused.status_code == 404


@pytest.mark.asyncio
async def test_a_key_ends_with_its_request() -> None:
    """An old key opens neither the ended session nor a later one with its ID."""
    async with asyncio.timeout(TEST_SECONDS), client() as web:
        async with running(FakePage()):
            assert (await web.get(f"/assist/{ID}", headers=key())).status_code == 200
        stale = await web.get(f"/assist/{ID}", headers=key())
        async with running(FakePage(), key=OTHER_KEY):
            reused = await web.get(f"/assist/{ID}", headers=key())
            assert visible(reused) == visible(stale)
            assert stale.status_code == 404
            assert (
                await web.get(f"/assist/{ID}", headers=key(OTHER_KEY))
            ).status_code == 200


@pytest.mark.asyncio
async def test_only_the_hash_of_a_key_is_kept() -> None:
    async with asyncio.timeout(TEST_SECONDS), running(FakePage()):
        session = assist._sessions[ID]
        assert KEY not in repr(vars(session))
        assert session.key_hash == hashlib.sha256(KEY.encode()).digest()


@pytest.mark.asyncio
async def test_a_second_session_for_an_id_is_an_error() -> None:
    async with asyncio.timeout(TEST_SECONDS), client() as web, running(FakePage()):
        with pytest.raises(RuntimeError):
            await operate(
                FakePage(),
                request_id=ID,
                key=OTHER_KEY,
                kind="fixture",
                cleared=never,
                timer=TimeoutTimer(duration=5),
            )
        assert (await web.get(f"/assist/{ID}", headers=key())).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer", "extra", "status"),
    [
        ("127.0.0.1", {}, 200),
        ("::1", {}, 200),
        ("::ffff:127.0.0.1", {}, 200),
        ("192.0.2.7", {}, 404),
        ("::ffff:192.0.2.7", {}, 404),
        ("192.0.2.7", {"X-Forwarded-Proto": "https"}, 404),
        ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}, 404),
        ("127.0.0.1", {"Host": "other.example"}, 404),
        ("127.0.0.1", {"Origin": "http://localhost:8191"}, 200),
        ("127.0.0.1", {"Origin": "http://localhost"}, 404),
    ],
)
async def test_loopback_origin(monkeypatch, peer, extra, status) -> None:
    """Over plain http only this machine itself gets in."""
    monkeypatch.setattr(assist, "ASSIST_ORIGIN", "http://localhost:8191")
    headers = {"Host": "localhost:8191"} | key() | extra
    async with (
        asyncio.timeout(TEST_SECONDS),
        running(FakePage()),
        client(peer, headers) as web,
    ):
        assert (await web.get(f"/assist/{ID}")).status_code == status


@pytest.mark.asyncio
async def test_a_default_port_may_be_written_out() -> None:
    async with asyncio.timeout(TEST_SECONDS), running(FakePage()), client() as web:
        headers = key() | {"Host": "Assist.Example:443", "Origin": ORIGIN}
        assert (await web.get(f"/assist/{ID}", headers=headers)).status_code == 200


@asynccontextmanager
async def served(app: FastAPI, server_type=uvicorn.Server, **options):
    """Serve on a free loopback port with uvicorn's real proxy handling."""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, **options)
    server = server_type(config)
    # The embedded server must not take over the test run's signals.
    task = asyncio.create_task(server._serve())
    try:
        await until(lambda: server.started or task.done())
        port = server.servers[0].sockets[0].getsockname()[1]
        yield server, task, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        async with asyncio.timeout(10):
            await task


@pytest.mark.asyncio
async def test_a_forged_peer_does_not_pass_the_real_server(monkeypatch) -> None:
    """A server that trusts every sender takes the peer from a header."""
    monkeypatch.setattr(assist, "ASSIST_ORIGIN", "http://localhost:8191")
    seen = []
    app = make_app()

    @app.get("/peer")
    async def peer(request: assist.Request) -> None:
        seen.append(request.client.host)

    headers = {"Host": "localhost:8191"} | key()
    forged = headers | {"X-Forwarded-For": "127.0.0.9"}
    async with (
        asyncio.timeout(TEST_SECONDS),
        running(FakePage()),
        served(app, forwarded_allow_ips="*") as (_, _, address),
        httpx.AsyncClient(base_url=address, timeout=5) as web,
    ):
        await web.get("/peer", headers=forged)
        assert seen == ["127.0.0.9"]  # the header alone decided
        assert (await web.get(f"/assist/{ID}", headers=forged)).status_code == 404
        assert (await web.get(f"/assist/{ID}", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_access_log_leaves_out_sessions_only(monkeypatch, caplog) -> None:
    monkeypatch.setattr(assist, "ASSIST_ORIGIN", "http://localhost:8191")
    headers = {"Host": "localhost:8191"} | key()
    async with (
        asyncio.timeout(TEST_SECONDS),
        running(FakePage()),
        served(make_app()) as (_, _, address),
        httpx.AsyncClient(base_url=address, timeout=5) as web,
    ):
        access = logging.getLogger("uvicorn.access")
        access.addHandler(caplog.handler)
        try:
            await web.get(f"/assist/{ID}", headers=headers)
            await web.get(f"/assist/{ID}/picture?{KEY}", headers=headers)
            await web.get("/assist", headers=headers)
            await web.get("/elsewhere", headers=headers)
        finally:
            access.removeHandler(caplog.handler)
    paths = [r.args[2] for r in caplog.records if r.name == "uvicorn.access"]
    assert paths == ["/assist", "/elsewhere"]


# Reading


@pytest.mark.asyncio
async def test_state_and_picture() -> None:
    page = FakePage()
    async with (
        asyncio.timeout(TEST_SECONDS),
        running(page, seconds=60),
        client() as web,
    ):
        state = await web.get(f"/assist/{ID}", headers=key())
        assert state.json() | {"secondsLeft": 0} == {
            "kind": "fixture",
            "width": WIDTH,
            "height": HEIGHT,
            "secondsLeft": 0,
        }
        assert 55 <= state.json()["secondsLeft"] <= 60
        picture = await web.get(f"/assist/{ID}/picture", headers=key())
        assert picture.content == JPEG
        assert picture.headers["content-type"] == "image/jpeg"
        assert picture.headers["x-assist-kind"] == state.json()["kind"]
        for answer in (state, picture):
            assert answer.headers["cache-control"] == "no-store"
            assert answer.headers["x-content-type-options"] == "nosniff"
            assert answer.headers["referrer-policy"] == "no-referrer"
            assert "access-control-allow-origin" not in answer.headers


@pytest.mark.asyncio
async def test_a_picture_names_its_own_check() -> None:
    """A reader that never saw the first check end still names the second one."""
    async with asyncio.timeout(TEST_SECONDS), client() as web:
        for kind in ("first", "second"):
            async with running(FakePage(), kind=kind):
                picture = await web.get(f"/assist/{ID}/picture", headers=key())
                assert picture.headers["x-assist-kind"] == kind
        refused = await web.get(f"/assist/{ID}/picture", headers=key())
        assert "x-assist-kind" not in refused.headers


@pytest.mark.asyncio
async def test_readers_share_two_pictures_a_second() -> None:
    page = FakePage()
    async with asyncio.timeout(TEST_SECONDS), running(page), client() as web:

        async def read_for(seconds: float) -> int:
            end, count = asyncio.get_running_loop().time() + seconds, 0
            while asyncio.get_running_loop().time() < end:
                answer = await web.get(f"/assist/{ID}/picture", headers=key())
                assert answer.status_code == 200
                count += 1
            return count

        reads = sum(await asyncio.gather(*(read_for(1.6) for _ in range(4))))
    assert reads > 8
    assert 2 <= len(page.times) <= 5
    gaps = [b - a for a, b in zip(page.times, page.times[1:], strict=False)]
    assert min(gaps) >= 0.45  # the clock ticks in steps


@pytest.mark.asyncio
async def test_no_picture_without_a_reader() -> None:
    page = FakePage()
    async with asyncio.timeout(TEST_SECONDS), running(page):
        await asyncio.sleep(0.7)
    assert page.calls == []


@pytest.mark.asyncio
async def test_quality_is_lowered_once_and_then_refused() -> None:
    page = FakePage()
    limit = b"x" * (2 * 1024 * 1024)
    page.pictures = [limit + b"x", limit, limit + b"x"]
    async with asyncio.timeout(TEST_SECONDS), running(page), client() as web:
        fits = await web.get(f"/assist/{ID}/picture", headers=key())
        assert (fits.status_code, len(fits.content)) == (200, len(limit))
        await asyncio.sleep(0.55)
        large = await web.get(f"/assist/{ID}/picture", headers=key())
        assert large.status_code == 503
        assert large.json() == {"detail": "No picture available"}
    assert page.qualities == [70, 30, 30]
    assert page.times[1] - page.times[0] >= 0.45


@pytest.mark.asyncio
async def test_navigation_keeps_the_last_picture() -> None:
    page = FakePage()
    gone = PlaywrightError("navigated")
    page.pictures = [gone, JPEG, gone]
    async with asyncio.timeout(TEST_SECONDS), running(page) as task, client() as web:
        statuses = []
        for _ in range(3):
            answer = await web.get(f"/assist/{ID}/picture", headers=key())
            statuses.append((answer.status_code, answer.content == JPEG))
            await asyncio.sleep(0.55)
        assert statuses == [(503, False), (200, True), (200, True)]
        assert len(page.times) == 3
        assert not task.done()


# Operating


@pytest.mark.asyncio
async def test_inputs_reach_the_page_in_order() -> None:
    page = FakePage()
    async with asyncio.timeout(TEST_SECONDS), running(page) as task, client() as web:
        for body in (
            CLICK,
            {"type": "text", "text": "ab"},
            {"type": "key", "key": "Shift+Tab"},
            {"type": "done"},
        ):
            assert (await post(web, body)).status_code == 202
        assert await task is AssistOutcome.DONE
    assert page.calls == [
        ("move", 123.5, 456.25),
        ("down",),
        ("up",),
        ("type", "a"),
        ("type", "b"),
        ("press", "Shift+Tab"),
    ]


@pytest.mark.asyncio
async def test_invalid_inputs_are_refused_without_their_value() -> None:
    page = FakePage()
    text = {"type": "text", "text": TEXT}
    invalid = [
        {},
        [],
        {"type": TEXT},
        text | {"extra": 1},
        text | {"text": TEXT * 20},
        text | {"text": "x" * 201},
        text | {"text": ""},
        text | {"text": 5},
        {"type": "key", "key": TEXT},
        {"type": "key", "key": "F12"},
        {"type": "key", "key": "enter"},
        CLICK | {"x": WIDTH},
        CLICK | {"y": HEIGHT},
        CLICK | {"x": -1},
        CLICK | {"x": "123.5"},
        CLICK | {"x": True},
        CLICK | {"x": None},
        {"type": "click", "x": 1},
        {"type": "done", "text": TEXT},
    ]
    raw = [
        b"",
        b"{",
        b"\xff",
        b'{"type":"click","x":NaN,"y":1}',
        b'{"type":"click","x":1e999,"y":1}',
        json.dumps(text).encode().ljust(5000),
    ]
    bodies = [json.dumps(value).encode() for value in invalid] + raw
    json_type = {"Content-Type": "application/json"}
    async with asyncio.timeout(TEST_SECONDS), running(page), client() as web:
        for body in bodies:
            answer = await web.post(
                f"/assist/{ID}/input", content=body, headers=key() | json_type
            )
            assert (answer.status_code, answer.json()) == (
                422,
                {"detail": "Invalid input"},
            ), body
        for wrong in ({}, {"Content-Type": "text/plain"}):
            answer = await web.post(
                f"/assist/{ID}/input", content=json.dumps(CLICK), headers=key() | wrong
            )
            assert answer.status_code == 415
        assert page.calls == []
        # The longest text, in its longest spelling, still fits.
        longest = {"type": "text", "text": "\U0001f600" * 200}
        assert (await post(web, longest)).status_code == 202
        await until(lambda: len(page.calls) == 200)


@pytest.mark.asyncio
async def test_eight_inputs_wait_and_one_runs() -> None:
    page = FakePage()
    page.hanging = {"press"}
    enter = {"type": "key", "key": "Enter"}
    async with asyncio.timeout(TEST_SECONDS), running(page), client() as web:
        assert (await post(web, enter)).status_code == 202
        await until(lambda: page.running == {"press"})
        statuses = [(await post(web, enter)).status_code for _ in range(10)]
        assert statuses == [202] * 8 + [429] * 2
        # Done is never lost to a full queue, and nothing follows it.
        assert (await post(web, {"type": "done"})).status_code == 202
        assert (await post(web, enter)).status_code == 404


@pytest.mark.asyncio
async def test_a_hanging_or_failing_input_gives_way(monkeypatch) -> None:
    monkeypatch.setattr(assist, "INPUT_SECONDS", 0.2)
    page = FakePage()
    page.hanging = {"down"}

    async def fail(_key: str) -> None:
        raise PlaywrightError(TEXT)

    page.keyboard.press = fail
    async with asyncio.timeout(TEST_SECONDS), running(page) as task, client() as web:
        for body in (
            CLICK,
            {"type": "key", "key": "Enter"},
            {"type": "text", "text": "a"},
            {"type": "done"},
        ):
            await post(web, body)
        assert await task is AssistOutcome.DONE
    assert [call[0] for call in page.calls] == ["move", "down", "up", "type"]


@pytest.mark.asyncio
async def test_a_page_without_document_has_not_cleared() -> None:
    answers = [PlaywrightError("navigated"), False, True]

    async def cleared() -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async with (
        asyncio.timeout(TEST_SECONDS),
        running(FakePage(), cleared=cleared) as task,
    ):
        assert await task is AssistOutcome.CLEARED
    assert answers == []


@pytest.mark.asyncio
async def test_a_closed_page_ends_the_session() -> None:
    page = FakePage()
    page.closed = True

    async def cleared() -> bool:
        message = "closed"
        raise PlaywrightError(message)

    async with asyncio.timeout(TEST_SECONDS), running(page, cleared=cleared) as task:
        with pytest.raises(PlaywrightError):
            await task
        assert ID not in assist._sessions


# The end


@pytest.mark.asyncio
@pytest.mark.parametrize("hanging", [True, False])
@pytest.mark.parametrize("how", ["cleared", "done", "expired", "cancelled"])
async def test_nothing_is_left_when_a_session_ends(monkeypatch, how, hanging) -> None:
    """Each end comes while a picture and an input run and another input waits."""
    monkeypatch.setattr(assist, "END_SECONDS", 0.3)
    if how == "done":  # the hanging input must give way before Done counts
        monkeypatch.setattr(assist, "INPUT_SECONDS", 1)
    page = FakePage()
    # A slow operation gets the time to finish, a hanging one is cancelled.
    page.hanging = {"type", "screenshot"} if hanging else set()
    release = asyncio.Event()
    if not hanging:
        original = page._run

        async def slow(name: str) -> None:
            if name in {"type", "screenshot"}:
                page.running.add(name)
                await release.wait()
                page.running.discard(name)
            else:
                await original(name)

        page._run = slow
    gone = False

    async def cleared() -> bool:
        return gone

    async with (
        asyncio.timeout(TEST_SECONDS),
        running(page, seconds=2 if how == "expired" else 60, cleared=cleared) as task,
        client() as web,
    ):
        reader = asyncio.create_task(web.get(f"/assist/{ID}/picture", headers=key()))
        await post(web, {"type": "text", "text": "ab"})
        await until(lambda: page.running == {"type", "screenshot"})
        if how != "done":
            await post(web, CLICK)
        if how == "cleared":
            gone = True
        elif how == "done":
            await post(web, {"type": "done"})
        elif how == "cancelled":
            task.cancel()
            await asyncio.sleep(0.05)
            task.cancel()  # a second one must not cut the cleanup short
        if not hanging:
            if how == "done":
                release.set()
            else:
                await until(lambda: ID not in assist._sessions)
                assert page.running == {"type", "screenshot"}
                assert not task.done()
                release.set()
        if how == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task is AssistOutcome[how.upper()]
        # At this moment, not a little later, the caller may use the page.
        assert page.running == set()
        assert not session_tasks()
        assert ID not in assist._sessions
        calls = list(page.calls)
        # After Done the text is finished first; otherwise the session's end stops it.
        typed = 2 if how == "done" and not hanging else 1
        assert [c[0] for c in page.inputs()] == ["type"] * typed
        assert (await reader).status_code in ({404} if how != "done" else {200, 404})
        assert (await post(web, CLICK)).status_code == 404
        assert (
            await web.get(f"/assist/{ID}/picture", headers=key())
        ).status_code == 404
        await asyncio.sleep(0.6)
        assert page.calls == calls


@pytest.mark.asyncio
async def test_no_press_on_the_page_that_followed_the_check(monkeypatch) -> None:
    """The pointer's way to a click may outlast the check."""
    page = FakePage()
    moving, arrive, gone = asyncio.Event(), asyncio.Event(), False

    async def move(*_place) -> None:
        moving.set()
        await arrive.wait()

    async def cleared() -> bool:
        return gone

    monkeypatch.setattr(page.mouse, "move", move)
    async with (
        asyncio.timeout(TEST_SECONDS),
        running(page, cleared=cleared) as task,
        client() as web,
    ):
        await post(web, CLICK)
        await moving.wait()
        gone = True
        await until(lambda: ID not in assist._sessions)
        arrive.set()
        assert await task is AssistOutcome.CLEARED
    assert page.calls == []


@pytest.mark.asyncio
async def test_shutdown_cancels_an_assisted_request_cleanly() -> None:
    """A request with a session is an ordinary running one when the server stops."""
    page = FakePage()
    page.hanging = {"press"}
    app = make_app()
    ended = []

    @app.get("/request")
    async def request() -> None:
        try:
            await operate(
                page,
                request_id=ID,
                key=KEY,
                kind="fixture",
                cleared=never,
                timer=TimeoutTimer(duration=600),
            )
        finally:
            ended.append((ID in assist._sessions, set(page.running), session_tasks()))

    async with (
        asyncio.timeout(TEST_SECONDS),
        served(app, GracefulServer, timeout_graceful_shutdown=1) as (server, task, url),
        httpx.AsyncClient(base_url=url, timeout=10) as web,
        client() as person,
    ):
        waiting = asyncio.create_task(web.get("/request"))
        await until(lambda: ID in assist._sessions)
        await post(person, {"type": "key", "key": "Enter"})
        await until(lambda: page.running == {"press"})
        server.should_exit = True
        await task
        await until(lambda: ended)
        with suppress(httpx.HTTPError):
            await waiting
    assert ended == [(False, set(), [])]


# The page and the setting


@pytest.mark.asyncio
async def test_page_and_policy() -> None:
    async with asyncio.timeout(TEST_SECONDS), client() as web:
        answer = await web.get("/assist")
    assert answer.status_code == 200
    assert answer.headers["x-frame-options"] == "DENY"
    assert answer.headers["cache-control"] == "no-store"
    assert answer.headers["referrer-policy"] == "no-referrer"
    policy = dict(
        part.split(" ", 1)
        for part in answer.headers["content-security-policy"].split("; ")
    )
    for tag in ("script", "style"):
        (content,) = re.findall(f"<{tag}>(.*?)</{tag}>", answer.text, re.DOTALL)
        digest = base64.b64encode(hashlib.sha256(content.encode()).digest()).decode()
        assert policy.pop(f"{tag}-src") == f"'sha256-{digest}'"
    assert policy == {
        "default-src": "'none'",
        "img-src": "blob:",
        "connect-src": "'self'",
        "frame-ancestors": "'none'",
        "base-uri": "'none'",
        "form-action": "'none'",
    }


def test_page_reaches_only_its_own_paths() -> None:
    page = assist.PAGE
    assert not re.findall(r"https?:|//[a-z]|\b(?:src|href|style|on\w+)=", page)
    assert re.findall(r"\bfetch\(([^,]+),", page) == [
        '"/assist/" + current.id + path',
    ]
    for word in ("localStorage", "sessionStorage", "cookie", "XMLHttpRequest", "eval"):
        assert word not in page
    offered = set(re.findall(r'"([^"]+)":', page.split("const KEYS")[1].split("};")[0]))
    assert offered == set(assist.Key.model_fields["key"].annotation.__args__)


STATE = """
import json, sys, main
main.app.openapi()
print(json.dumps({
    "assist": "src.assist" in sys.modules,
    "same": "/assist" not in json.dumps(main.app.openapi()),
    "origin": main.ASSIST_ORIGIN,
}))
"""


def start(origin: str | None) -> subprocess.CompletedProcess:
    """Import main.py in a process of its own with this setting."""
    environment = {k: v for k, v in os.environ.items() if k != "ASSIST_ORIGIN"}
    if origin is not None:
        environment["ASSIST_ORIGIN"] = origin
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", STATE],
        cwd=ROOT,
        env=environment | {"PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("origin", [None, "", ORIGIN])
def test_the_view_exists_only_with_an_address(origin) -> None:
    result = start(origin)
    assert result.returncode == 0, result.stderr
    state = json.loads(result.stdout.splitlines()[-1])
    assert state == {"assist": bool(origin), "same": True, "origin": origin or None}


@pytest.mark.asyncio
async def test_without_an_address_there_is_no_route() -> None:
    from main import app  # noqa: PLC0415 - as it starts without the setting

    transport = httpx.ASGITransport(app=app)
    async with (
        asyncio.timeout(TEST_SECONDS),
        httpx.AsyncClient(transport=transport, base_url=ORIGIN, headers=HTTPS) as web,
    ):
        for path in ("/assist", f"/assist/{ID}", f"/assist/{ID}/picture"):
            answer = await web.get(path, headers=key())
            assert visible(answer) == visible(await web.get("/no-such-path"))


def test_invalid_address_stops_the_start() -> None:
    result = start("http://assist.example")
    assert result.returncode != 0
    assert "ASSIST_ORIGIN must use https, or http for a loopback" in result.stderr


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://Assist.Example", "https://assist.example"),
        ("https://assist.example:443", "https://assist.example"),
        ("https://assist.example:8443", "https://assist.example:8443"),
        ("http://localhost:80", "http://localhost"),
        ("http://127.0.0.1:8191", "http://127.0.0.1:8191"),
        ("http://[0:0::1]:8191", "http://[::1]:8191"),
        ("http://192.0.2.7", None),
        ("http://127.0.0.1.example", None),
        ("https://assist.example/", None),
        ("https://assist.example/view", None),
        ("https://assist.example?a", None),
        ("https://assist.example#a", None),
        ("https://user@assist.example", None),
        ("https://user:word@assist.example", None),
        ("https://assist.example:0", None),
        ("https://assist.example:65536", None),
        ("https://[::zz]", None),
        ("https://[1::2::3]", None),
        ("https://assist.example\n", None),
        ("https://", None),
        ("ftp://assist.example", None),
        ("assist.example", None),
        ("*", None),
    ],
)
def test_address_rules(value, expected) -> None:
    from src.consts import Settings  # noqa: PLC0415

    if expected is None:
        with pytest.raises(ValueError, match="assist_origin"):
            Settings(assist_origin=value)
    else:
        assert Settings(assist_origin=value).assist_origin == expected
