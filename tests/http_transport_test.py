"""Real curl-cffi requests against an isolated, local fixture."""

# ruff: noqa: C901, D103, ANN202, ANN002, SIM105, PLR0912, PLR2004 - standalone fixture/operator conventions.

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.http_policy import Deadline, Disposition, ErrorKind, HTTPPolicyError
from src.http_transport import HTTP_USER_AGENT, HTTPAdmission, execute_http
from src.models import LinkRequest


@pytest.fixture
def local_server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.serve()

        def do_POST(self):
            self.serve()

        def serve(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append((self.command, self.path, dict(self.headers), body))
            status, data, extra = 201, b'{"ok":true}', {}
            if self.path == "/start":
                status, data, extra = (
                    302,
                    b"",
                    {
                        "Location": "/final?x=%2F",
                        "Set-Cookie": "sid=one; Path=/; HttpOnly",
                    },
                )
            elif self.path == "/post307":
                status, data, extra = 307, b"", {"Location": "/final"}
            elif self.path == "/post303":
                status, data, extra = 303, b"", {"Location": "/final"}
            elif self.path == "/denied":
                status = 403
            elif self.path == "/limited":
                status = 429
            elif self.path == "/challenge":
                status, data, extra = (
                    403,
                    b"<html>fixture</html>",
                    {"cf-mitigated": "challenge", "Content-Type": "text/html"},
                )
            elif self.path == "/large":
                data = b"x" * 1024
            elif self.path == "/slow":
                threading.Event().wait(1)
            elif self.path == "/cookie-gate":
                if "gate=ok" in self.headers.get("Cookie", ""):
                    status, data = 200, b'{"passed":true}'
                else:
                    status, data, extra = (
                        307,
                        b"",
                        {
                            "Location": "/cookie-gate",
                            "Set-Cookie": "gate=ok; Path=/",
                        },
                    )
            elif self.path == "/loop-plain":
                status, data, extra = 307, b"", {"Location": "/loop-plain"}
            elif self.path == "/loop-a":
                status, data, extra = 302, b"", {"Location": "/loop-b"}
            elif self.path == "/loop-b":
                status, data, extra = 302, b"", {"Location": "/loop-a"}
            elif self.path == "/loop-same-cookie":
                status, data, extra = (
                    307,
                    b"",
                    {
                        "Location": "/loop-same-cookie",
                        "Set-Cookie": "gate=same; Path=/",
                    },
                )
            elif self.path == "/loop-new-cookie":
                status, data, extra = (
                    307,
                    b"",
                    {
                        "Location": "/loop-new-cookie",
                        "Set-Cookie": f"gate={len(seen)}; Path=/",
                    },
                )
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            if "Content-Type" not in extra:
                self.send_header("Content-Type", "application/json")
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


@pytest.mark.asyncio
async def test_real_redirect_cookie_status(local_server, monkeypatch):
    base, seen = local_server
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    result = await execute_http(LinkRequest(url=base + "/start"))
    solution = result.response.solution
    assert (solution.url, solution.status, solution.response) == (
        base + "/final?x=%2F",
        201,
        '{"ok":true}',
    )
    assert solution.user_agent == HTTP_USER_AGENT
    assert solution.cookies[0]["httpOnly"] is True
    assert seen[-1][2]["Cookie"] == "sid=one"
    assert seen[-1][2]["User-Agent"] == HTTP_USER_AGENT
    await execute_http(LinkRequest(url=base + "/final"))
    assert "Cookie" not in seen[-1][2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "method"), [("/post307", "POST"), ("/post303", "GET")]
)
async def test_real_post_redirect(local_server, path, method):
    base, seen = local_server
    await execute_http(
        LinkRequest(url=base + path, cmd="request.post", post_data="x=é")
    )
    assert seen[0][3] == "x=é".encode()
    assert seen[-1][0] == method
    assert seen[-1][3] == ("x=é".encode() if method == "POST" else b"")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "disposition"),
    [
        ("/denied", Disposition.DENIED),
        ("/limited", Disposition.RATE_LIMITED),
        ("/challenge", Disposition.BROWSER_REQUIRED),
    ],
)
async def test_real_dispositions(local_server, path, disposition):
    base, seen = local_server
    result = await execute_http(LinkRequest(url=base + path))
    assert result.disposition == disposition
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_real_size_timeout_and_cleanup(local_server):
    base, _ = local_server
    admission = HTTPAdmission(1, 1)
    with pytest.raises(HTTPPolicyError) as error:
        await execute_http(
            LinkRequest(url=base + "/large"), body_limit=16, admission=admission
        )
    assert error.value.kind is ErrorKind.BODY_LIMIT
    with pytest.raises(HTTPPolicyError) as error:
        await execute_http(
            LinkRequest(url=base + "/slow"), deadline=Deadline(0.1), admission=admission
        )
    assert error.value.kind is ErrorKind.DEADLINE
    assert admission.active == admission.waiting == 0
    await execute_http(LinkRequest(url=base + "/final"), admission=admission)


@pytest.mark.asyncio
async def test_admission_bound_and_cancel():
    admission = HTTPAdmission(1, 1)
    async with admission.transaction(Deadline(5)):

        async def queued():
            async with admission.transaction(Deadline(5)):
                pass

        task = asyncio.create_task(queued())
        await asyncio.sleep(0)
        assert admission.waiting == 1
        with pytest.raises(HTTPPolicyError) as error:
            async with admission.transaction(Deadline(5)):
                pass
        assert error.value.kind is ErrorKind.BUSY
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert admission.waiting == 0
    assert admission.active == 0


@pytest.mark.asyncio
async def test_real_same_url_redirect_with_new_cookie(local_server):
    base, seen = local_server
    result = await execute_http(LinkRequest(url=base + "/cookie-gate"))
    solution = result.response.solution
    assert (solution.url, solution.status, solution.response) == (
        base + "/cookie-gate",
        200,
        '{"passed":true}',
    )
    assert len(seen) == 2
    assert seen[-1][2]["Cookie"] == "gate=ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/loop-plain", "/loop-a", "/loop-same-cookie", "/loop-new-cookie"],
)
async def test_real_redirect_loops_still_fail(local_server, path):
    base, seen = local_server
    with pytest.raises(HTTPPolicyError) as error:
        await execute_http(LinkRequest(url=base + path))
    assert error.value.kind is ErrorKind.REDIRECT_LOOP
    assert "gate=" not in str(error.value)
    assert len(seen) <= 5
