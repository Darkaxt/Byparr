"""Actual browser proof: which checks are reported, and a page passed by hand."""

import sys
import threading
from contextlib import contextmanager
from enum import Enum, auto
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from unittest.mock import patch

from starlette.testclient import TestClient

from main import app
from src import consts

# Standalone wire fixture follows the existing integration-test conventions.
# ruff: noqa: ANN002, ANN003, ANN202, D102, T201

BASE = "http://127.0.0.1:18088"
KEY = "fixture-key-of-enough-length"
ANCHOR = "/recaptcha/api2/anchor?size=normal"
SIZE = 'width="304" height="78"'
TURN = 'type="hidden" name="cf-turnstile-response" id="cf-chl-widget-ab_response"'
SHADOW = """<script>document.currentScript.parentNode.attachShadow({mode:'closed'})
.innerHTML='<iframe src="/frame" width="300" height="65"></iframe>'</script>"""
WIDGET = {"kind": "checkbox_widget", "state": "unsupported"}
PUZZLE = {"kind": "puzzle_widget", "state": "unsupported"}
PAGES = {
    "/plain": "<p>text</p>",
    "/checkbox": f'<iframe src="{ANCHOR}" {SIZE}></iframe>',
    "/other": f'<iframe src="/hcaptcha.html#frame=checkbox&id=1" {SIZE}></iframe>',
    "/puzzle": '<iframe src="/recaptcha/api2/bframe" width="400" height="580"></iframe>',
    "/host": f"<div>{SHADOW}<input {TURN}></div>",
    "/host-passed": f'<div>{SHADOW}<input {TURN} value="token"></div>',
    "/passed": f"""<iframe src="{ANCHOR}" {SIZE}></iframe>
        <textarea name="g-recaptcha-response" style="display:none">token</textarea>""",
    "/badge": """<iframe src="/recaptcha/api2/anchor?size=invisible"
        width="256" height="60"></iframe>""",
    "/hidden": f'<div style="visibility:hidden"><iframe src="{ANCHOR}" {SIZE}></iframe></div>',
    "/tiny": f'<iframe src="{ANCHOR}" width="1" height="1"></iframe>',
    "/away": f"""<div style="position:absolute;top:-10000px">
        <iframe src="{ANCHOR}" {SIZE}></iframe></div>""",
    "/script-only": '<script src="/recaptcha/api.js"></script><p>text</p>',
    "/busy": f"""<iframe src="{ANCHOR}" {SIZE}></iframe>
        <script>setInterval(() => fetch('/frame?' + Math.random()), 100)</script>""",
    "/interstitial": """<script src="/cdn-cgi/challenge-platform/h/b/orchestrate"></script>
        <button style="position:absolute;left:0;top:0;width:200px;height:200px"
        onclick="if (event.isTrusted) location.href='/plain'">Check</button>""",
    "/verification": """<title>Security Verification</title><div id="captcha"></div>
        <p>Protected by Tencent Cloud EdgeOne</p>""",
    "/redirect": """<html><head><script>'__tst_status EO_Bot_Ssid';
        if (0) setTimeout(() => location.reload())</script></head><body></body></html>""",
    "/notice": "<p>Wait a moment, checking your browser ...</p>",
    "/form": f"""<iframe src="{ANCHOR}" {SIZE} style="position:absolute;top:300px"></iframe>
        <button style="position:absolute;left:0;top:0;width:200px;height:200px"
        onclick="if (event.isTrusted) document.querySelector('iframe').remove()">Go</button>""",
}
EXPECTED = {
    "/plain": None,
    "/checkbox": WIDGET,
    "/other": WIDGET,
    "/puzzle": PUZZLE,
    "/host": WIDGET,
    "/host-passed": None,
    "/passed": None,
    "/badge": None,
    "/hidden": None,
    "/tiny": None,
    "/away": None,
    "/script-only": None,
    "/busy": WIDGET,
}
UNRESOLVED = {
    "/interstitial": (408, "interstitial"),
    "/verification": (408, "verification_page"),
    "/redirect": (408, "cookie_redirect"),
    "/notice": (502, "browser_notice"),
}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        body = PAGES.get(self.path, "").encode()
        script = self.path.startswith("/cdn-cgi/") or self.path.endswith(".js")
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript" if script else "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.path = "/checkbox"
        self.do_GET()


class Outcome(Enum):
    CLEARED = auto()
    DONE = auto()


@contextmanager
def person(*, clicks: bool):
    """Stand for the assist view: one trusted click, or none, and then "Done"."""

    async def operate(page, *, cleared, **_options):
        if clicks:
            await page.mouse.click(100, 100)
            for _ in range(20):
                if await cleared():
                    return Outcome.CLEARED
        return Outcome.DONE

    module = ModuleType("src.assist")
    module.AssistOutcome, module.operate = Outcome, operate
    module.transport_allowed = lambda _request: True
    with (
        patch.dict(sys.modules, {"src.assist": module}),
        patch.object(consts, "ASSIST_ORIGIN", "http://localhost", create=True),
    ):
        yield


def ask(client, path, **options):
    """Send one request; give its status and what it reports."""
    job = {"url": BASE + path, "maxTimeout": 6, **options}
    answer = client.post("/v1", json=job)
    return answer.status_code, answer.json().get("challenge")


def verify(client):
    """Compare every fixture page with what must be reported."""
    with patch("src.endpoints.CHALLENGE_REPORT", new=True):
        for path, challenge in EXPECTED.items():
            result = ask(client, path)
            assert result == (200, challenge), (path, result)
        for path, (status, kind) in UNRESOLVED.items():
            result = ask(client, path)
            expected = (status, {"kind": kind, "state": "unresolved"})
            assert result == expected, (path, result)
        print("PASS every check is reported, and only checks", flush=True)
        assert ask(client, "/checkbox", script="() => 1") == (200, WIDGET)
        remove = "() => document.querySelector('iframe').remove()"
        assert ask(client, "/checkbox", script=remove) == (200, None)
        assert ask(client, "/x", cmd="request.post", postData="a=1") == (200, WIDGET)
        print("PASS scripts and POST report what is left", flush=True)
    assert ask(client, "/checkbox") == (200, None)
    assert ask(client, "/verification", maxTimeout=2) == (408, None)
    print("PASS nothing is reported without the setting", flush=True)
    with person(clicks=True):
        assert ask(client, "/interstitial", assistKey=KEY) == (200, None)
        assert ask(client, "/form", assistKey=KEY) == (200, None)
    with person(clicks=False):
        left = {"kind": "interstitial", "state": "unresolved"}
        assert ask(client, "/interstitial", assistKey=KEY) == (408, left)
        assert ask(client, "/form", assistKey=KEY) == (200, WIDGET)
    print("PASS a person passes a check, and Done alone does not", flush=True)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 18088), Fixture)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with TestClient(app) as api:
            verify(api)
    finally:
        server.shutdown()
        server.server_close()
