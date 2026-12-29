"""Relay contract against a local site that challenges like Cloudflare does."""

# ruff: noqa: PLR0912, PLR0915, N815, ARG001, C901, D102, D103, D107, ANN202, ANN002, ANN003, PLR2004, PT018 - standalone fixture/operator conventions.

import asyncio
import base64
import gzip
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import invisible_playwright.async_api as launcher
import pytest
import uvicorn
from fastapi import HTTPException

from main import app
from src import engine, middlewares, relay
from src.http_policy import Deadline, ErrorKind, HTTPPolicyError, parse_url

IMAGE = bytes(range(256)) * 512
AGENT = "Mozilla/5.0 fixture Firefox/151.0"


class Site:
    """Record requests and the clearance value the site currently accepts."""

    def __init__(self):
        self.seen, self.solves, self.accepted = [], 0, "none"
        self.solve_error, self.solve_delay = None, 0.2
        self.cancelled = threading.Event()

    async def solve(self, url):
        self.solves += 1
        try:
            await asyncio.sleep(self.solve_delay)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        if self.solve_error:
            raise self.solve_error
        self.accepted = f"pass{self.solves}"
        host = parse_url(url).origin[1]
        return relay.Clearance(host, self.accepted, AGENT)


@pytest.fixture
def site(monkeypatch):
    state = Site()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def reply(self, status, data, *headers):
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            if not any(name == "Content-Length" for name, _ in headers):
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def serve(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            cookie = self.headers.get("Cookie", "")
            state.seen.append((self.command, self.path, dict(self.headers), body))
            path = self.path
            if path.startswith("/cf/") and (
                f"cf_clearance={state.accepted}" not in cookie
                or self.headers["User-Agent"] != AGENT
            ):
                self.reply(403, b"challenge", ("cf-mitigated", "challenge"))
            elif path.startswith("/cf/image"):
                self.reply(200, IMAGE, ("Content-Type", "image/webp"))
            elif path == "/hop":
                self.reply(302, b"", ("Location", "/cf/page"), ("Set-Cookie", "a=1"))
            elif path == "/posted":
                self.reply(303, b"", ("Location", "/cf/page"))
            elif path.startswith("/to/"):
                self.reply(302, b"", ("Location", path.removeprefix("/to/")))
            elif path == "/private":
                self.reply(302, b"", ("Location", "http://private.test/x"))
            elif path == "/gzip":
                self.reply(
                    404,
                    gzip.compress(b'{"n": 1}'),
                    ("Content-Type", "application/json"),
                    ("Content-Encoding", "gzip"),
                )
            elif path == "/big":
                self.send_response(200)
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for _ in range(64):
                        self.wfile.write(b"x" * 65536)
                except OSError:
                    pass
            elif path == "/cached":
                self.send_response(304)
                self.send_header("Content-Length", "128")
                self.end_headers()
            elif path == "/drip":
                self.send_response(200)
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for _ in range(30):
                        self.wfile.write(b"x" * 10)
                        self.wfile.flush()
                        time.sleep(0.1)
                except OSError:
                    pass
            elif path == "/declared":
                self.reply(200, b"x", ("Content-Length", str(relay.MAX_RESPONSE + 1)))
            elif path == "/cookie-gate":
                if "gate=ok" in cookie:
                    self.reply(200, b"passed", ("Content-Type", "text/plain"))
                else:
                    self.reply(
                        307,
                        b"",
                        ("Location", "/cookie-gate"),
                        ("Set-Cookie", "gate=ok; Path=/"),
                    )
            elif path == "/loop-plain":
                self.reply(307, b"", ("Location", "/loop-plain"))
            elif path == "/loop-a":
                self.reply(302, b"", ("Location", "/loop-b"))
            elif path == "/loop-b":
                self.reply(302, b"", ("Location", "/loop-a"))
            elif path == "/loop-same-cookie":
                self.reply(
                    307,
                    b"",
                    ("Location", "/loop-same-cookie"),
                    ("Set-Cookie", "gate=same; Path=/"),
                )
            elif path == "/loop-new-cookie":
                self.reply(
                    307,
                    b"",
                    ("Location", "/loop-new-cookie"),
                    ("Set-Cookie", f"gate={len(state.seen)}; Path=/"),
                )
            else:
                self.reply(
                    200,
                    b"echo:" + body,
                    ("Content-Type", "text/plain"),
                    ("Set-Cookie", "b=2; Path=/"),
                    ("Set-Cookie", "c=3; Path=/"),
                    ("Set-Cookie", "cf_clearance=secret; Path=/"),
                )

        do_GET = do_POST = do_HEAD = serve

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.base = f"http://127.0.0.1:{server.server_port}"
    lookup = relay.public_addresses

    async def addresses(host, port):
        return ["127.0.0.1"] if host == "127.0.0.1" else await lookup(host, port)

    monkeypatch.setattr(relay, "public_addresses", addresses)
    monkeypatch.setattr(relay, "clearances", relay.Clearances(state.solve))
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def api():
    """Serve through the real server: truncation and disconnects need sockets."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, "127.0.0.1", port, log_level="error"))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    while not server.started:
        time.sleep(0.01)
    with httpx2.Client(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
        yield client
    server.should_exit = True
    worker.join()


def call(api, url, **job):
    return api.post("/v1/relay", json={"url": url} | job)


def metadata(response):
    return json.loads(base64.b64decode(response.headers["x-relay-headers"]))


def wait_idle(api):
    limit = time.monotonic() + 5
    while (status := api.get("/ready").json()["relay"])["active"] + status["queued"]:
        assert time.monotonic() < limit, status
        time.sleep(0.02)


def test_exact_bytes_status_and_headers(api, site):
    result = call(
        api,
        site.base + "/echo",
        method="POST",
        body=base64.b64encode(b"\x00form=1").decode(),
        headers={
            "Cookie": "own=x; cf_clearance=forged",
            "User-Agent": "mine",
            "X-A": "1",
        },
    )
    assert result.status_code == 200 and result.content == b"echo:\x00form=1"
    assert result.headers["x-relay-status"] == "200"
    assert result.headers["x-relay-url"] == site.base + "/echo"
    assert result.headers["content-type"] == "application/octet-stream"
    cookies = [v for k, v in metadata(result) if k.lower() == "set-cookie"]
    assert cookies == ["b=2; Path=/", "c=3; Path=/"]
    sent = site.seen[-1][2]
    assert sent["Cookie"] == "own=x" and sent["X-A"] == "1"
    assert "Firefox" in sent["User-Agent"]
    result = call(api, site.base + "/gzip")
    assert result.json() == {"n": 1} and result.headers["x-relay-status"] == "404"
    assert "content-encoding" not in {k.lower() for k, _ in metadata(result)}
    result = call(api, site.base + "/cf-free", method="HEAD")
    assert result.status_code == 200 and result.content == b""
    assert site.solves == 0


def test_one_solve_serves_thirty_images(api, site):
    with ThreadPoolExecutor(30) as pool:
        results = list(
            pool.map(lambda n: call(api, f"{site.base}/cf/image{n}"), range(30))
        )
    assert all(r.status_code == 200 and r.content == IMAGE for r in results)
    assert site.solves == 1
    site.accepted = "expired elsewhere"
    assert call(api, site.base + "/cf/image").content == IMAGE
    assert site.solves == 2
    wait_idle(api)


def test_challenged_hop_alone_is_repeated(api, site):
    body = base64.b64encode(b"q=1").decode()
    result = call(api, site.base + "/cf/form", method="POST", body=body)
    assert result.content == b"echo:q=1"
    assert [r[0] for r in site.seen] == ["POST", "POST"]
    site.accepted, site.seen = "stale", []
    result = call(api, site.base + "/posted", method="POST", body=body)
    assert result.headers["x-relay-url"] == site.base + "/cf/page"
    # The form itself was processed; only the challenged page may be repeated.
    assert [r[:2] for r in site.seen] == [
        ("POST", "/posted"),
        ("GET", "/cf/page"),
        ("GET", "/cf/page"),
    ]


def test_redirect_cookies_reach_target_and_caller(api, site):
    result = call(api, site.base + "/hop")
    assert "a=1" in site.seen[-1][2]["Cookie"]
    assert ["set-cookie", "a=1"] in metadata(result)


@pytest.mark.parametrize(
    ("target", "sent"),
    [("example.test", True), ("sub.example.test", False), ("other.test", False)],
)
def test_caller_cookie_stays_on_its_host(api, site, monkeypatch, target, sent):
    async def addresses(host, port):
        return ["127.0.0.1"]

    monkeypatch.setattr(relay, "public_addresses", addresses)
    port = site.base.rsplit(":", 1)[1]
    result = call(
        api,
        f"http://example.test:{port}/to/http://{target}:{port}/echo",
        headers={"Cookie": "token=caller-secret"},
    )
    assert result.status_code == 200, result.text
    first, last = (seen[2].get("Cookie", "") for seen in site.seen)
    assert "caller-secret" in first
    assert ("caller-secret" in last) is sent


def test_configured_proxy_is_refused(api, site, monkeypatch):
    monkeypatch.setattr("src.proxy.PROXY_SERVER", "http://127.0.0.1:9")
    result = call(api, site.base + "/echo")
    assert result.status_code == 503 and "proxy" in result.json()["detail"]
    assert not site.seen


def test_unsolved_challenge_and_failed_solve(api, site):
    site.solve_error = HTTPPolicyError(ErrorKind.CHALLENGE)
    assert call(api, site.base + "/cf/page").status_code == 408
    site.solve_error = HTTPException(503, "Browser queue full")
    assert call(api, site.base + "/cf/page").status_code == 503
    site.solve_error, site.solve_delay = None, 30
    assert call(api, site.base + "/cf/page", maxTimeout=1000).status_code == 408
    assert site.cancelled.wait(5), "nobody waits: the browser must be released"
    wait_idle(api)


def test_a_waiter_leaving_does_not_stop_a_shared_solve(api, site):
    site.solve_delay = 2
    with ThreadPoolExecutor(2) as pool:
        early = pool.submit(call, api, site.base + "/cf/image1", maxTimeout=1000)
        late = pool.submit(call, api, site.base + "/cf/image2")
        assert early.result().status_code == 408
        assert late.result().content == IMAGE
    assert site.solves == 1 and not site.cancelled.is_set()


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.2/",
        "http://10.0.0.1/",
        "http://100.64.0.1/",
        "http://169.254.169.254/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://224.0.0.1/",
        "http://[64:ff9b::a00:1]/",
        "http://[::10.0.0.1]/",
        "http://[fec0::1]/",
        "http://[2002:a00:1::]/",
        "ftp://example.com/",
        "http://user@example.com/",
    ],
)
def test_non_public_or_invalid_target(api, site, url):
    result = call(api, url)
    assert result.status_code == 422, result.text
    assert not site.seen


def test_redirect_to_private_and_mixed_dns(api, site, monkeypatch):
    async def resolve(host, _port):
        assert host == "private.test"
        return ["93.184.215.14", "10.1.2.3"]

    monkeypatch.setattr(relay, "_lookup", resolve)
    result = call(api, site.base + "/private")
    assert result.status_code == 422 and "not public" in result.json()["detail"]


def test_checked_address_is_the_one_used(api, site, monkeypatch):
    async def addresses(host, port):
        return ["127.0.0.1"]

    monkeypatch.setattr(relay, "public_addresses", addresses)
    port = site.base.rsplit(":", 1)[1]
    result = call(api, f"http://no-such-name.invalid:{port}/echo")
    assert result.status_code == 200, result.text


@pytest.mark.parametrize(
    "job",
    [
        {"body": "YQ=="},
        {"method": "POST", "body": "***"},
        {"method": "PUT"},
        {"headers": {"X": "a\r\nb"}},
        {"maxTimeout": 5},
        {"extra": 1},
    ],
)
def test_invalid_jobs(api, site, job):
    assert call(api, site.base + "/echo", **job).status_code == 422
    assert not site.seen


def test_size_limit_never_looks_complete(api, site, monkeypatch):
    assert call(api, site.base + "/declared").status_code == 413
    monkeypatch.setattr(relay, "MAX_RESPONSE", 100_000)
    with pytest.raises(httpx2.RemoteProtocolError):
        call(api, site.base + "/big")
    wait_idle(api)


def test_stalled_reader_releases_its_slot(api, site, monkeypatch):
    monkeypatch.setitem(middlewares.SEND_SECONDS, "/v1/relay", 0.5)
    with api.stream("POST", "/v1/relay", json={"url": site.base + "/big"}) as result:
        assert result.status_code == 200
        wait_idle(api)


def test_client_leaving_midway_is_not_an_error(api, site, caplog):
    for _ in range(5):
        with api.stream("POST", "/v1/relay", json={"url": site.base + "/drip"}) as r:
            next(r.iter_raw(1))
    wait_idle(api)
    time.sleep(0.2)
    assert not [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]


def test_disconnect_while_waiting_cancels_the_solve(api, site):
    site.solve_delay = 30
    with pytest.raises(httpx2.TimeoutException):
        api.post("/v1/relay", json={"url": site.base + "/cf/page"}, timeout=1)
    assert site.cancelled.wait(5)
    wait_idle(api)


@pytest.mark.asyncio
async def test_clearance_scope_and_bound(monkeypatch):
    async def solver(url):
        host = parse_url(url).origin[1]
        return relay.Clearance("." + host.removeprefix("www."), "v", AGENT)

    store = relay.Clearances(solver)
    await store.refresh(parse_url("https://www.a.test/x"), Deadline(5))
    assert store.find("img.a.test") and store.find("a.test")
    assert store.find("ba.test") is None and store.find("test") is None
    monkeypatch.setattr(relay, "MAX_SITES", 1)
    await store.refresh(parse_url("https://b.test/"), Deadline(5))
    assert store.find("a.test") is None and store.find("b.test")


@pytest.mark.asyncio
async def test_host_only_clearance_stays_on_its_host():
    scopes = iter(
        ["a.test", ".a.test", "a.test", "sub.a.test", ".sub.a.test", ".a.test"]
    )

    async def solver(_url):
        return relay.Clearance(next(scopes), "v", AGENT)

    store = relay.Clearances(solver)
    target = parse_url("https://a.test/x")
    await store.refresh(target, Deadline(5))
    assert store.find("a.test") and store.find("sub.a.test") is None
    await store.refresh(target, Deadline(5))
    assert store.find("a.test").domain == ".a.test", "a renewal must not stay hidden"
    await store.refresh(target, Deadline(5))
    assert store.find("a.test").domain == "a.test"
    assert store.find("sub.a.test").domain == ".a.test"
    child = parse_url("https://sub.a.test/")
    await store.refresh(child, Deadline(5))
    assert store.find("sub.a.test").domain == "sub.a.test"
    await store.refresh(child, Deadline(5))
    assert store.find("sub.a.test").domain == ".sub.a.test"
    await store.refresh(child, Deadline(5))
    assert store.find("sub.a.test").domain == ".a.test"
    assert store.find("a.test").domain == "a.test", "another host keeps its own"


def test_a_renewed_clearance_replaces_the_old_one(api, site):
    """Send only the new value, never both."""
    assert call(api, site.base + "/cf/page").status_code == 200
    site.accepted = "expired"
    assert call(api, site.base + "/cf/page").status_code == 200
    assert site.seen[-1][2]["Cookie"] == "cf_clearance=pass2"


def test_requests_waiting_for_a_solve_are_counted_and_limited(api, site, monkeypatch):
    monkeypatch.setattr(relay, "MAX_WAITERS", 2)
    site.solve_delay = 2
    with ThreadPoolExecutor(2) as pool:
        waiting = [pool.submit(call, api, f"{site.base}/cf/image{n}") for n in range(2)]
        limit = time.monotonic() + 1.5
        while (status := api.get("/ready").json()["relay"])["solving"] < 2:
            assert time.monotonic() < limit, status
            time.sleep(0.02)
        assert (status["active"], status["queued"]) == (0, 0)
        assert call(api, site.base + "/cf/image3").status_code == 503
        assert call(api, site.base + "/echo").status_code == 200
        assert [w.result().content for w in waiting] == [IMAGE, IMAGE]
    assert site.solves == 1
    assert api.get("/ready").json()["relay"]["solving"] == 0


def test_bodyless_answers_keep_their_status(api, site):
    result = call(api, site.base + "/cached", headers={"If-None-Match": "x"})
    assert (result.status_code, result.content) == (200, b"")
    assert result.headers["x-relay-status"] == "304"
    result = call(api, site.base + "/declared", method="HEAD")
    assert (result.status_code, result.content) == (200, b"")


def test_steady_slow_body_stops_at_the_deadline(api, site):
    start = time.monotonic()
    with pytest.raises(httpx2.RemoteProtocolError):
        call(api, site.base + "/drip", maxTimeout=1000)
    assert time.monotonic() - start < 2.5
    wait_idle(api)


def test_post_is_never_sent_three_times(api, site, monkeypatch):
    """Another request renews the clearance while each answer is in flight."""
    renewals = iter(relay.Clearance("127.0.0.1", str(n), AGENT) for n in range(20))
    monkeypatch.setattr(relay.clearances, "find", lambda _host: next(renewals))
    result = call(api, site.base + "/cf/form", method="POST", body="YQ==")
    assert result.status_code == 408
    assert len(site.seen) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status"), [(engine.TimeoutError, 408), (engine.Error, 502)]
)
async def test_real_engine_errors_are_redacted(monkeypatch, error, status):
    async def broken():
        raise error("https://secret.test/path")
        yield

    monkeypatch.setattr(relay, "get_browser", broken)
    with pytest.raises(HTTPPolicyError) as caught:
        await relay.browser_clearance("https://secret.test/path")
    assert caught.value.status_code == status and "secret" not in str(caught.value)


def test_engine_errors_come_from_the_launched_browser():
    def package(kind):
        return kind.__module__.split("._impl")[0].split(".async_api")[0]

    assert package(engine.Error) == package(launcher.Browser)


def test_relay_same_url_redirect_with_new_cookie(api, site):
    result = call(api, site.base + "/cookie-gate")
    assert result.status_code == 200
    assert result.content == b"passed"
    assert result.headers["x-relay-status"] == "200"
    assert result.headers["x-relay-url"] == site.base + "/cookie-gate"
    assert ["set-cookie", "gate=ok; Path=/"] in metadata(result)
    assert len(site.seen) == 2


@pytest.mark.parametrize(
    "path",
    ["/loop-plain", "/loop-a", "/loop-same-cookie", "/loop-new-cookie"],
)
def test_relay_redirect_loops_still_fail(api, site, path):
    result = call(api, site.base + path)
    assert result.status_code == 502
    assert result.json()["detail"] == "HTTP redirect loop"
    assert len(site.seen) <= 5
