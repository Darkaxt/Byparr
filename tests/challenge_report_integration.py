"""Actual browser proof: which checks an answer reports."""

import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from unittest.mock import patch

import httpx
import uvicorn

from main import app

# Standalone wire fixture follows the existing integration-test conventions.
# ruff: noqa: ANN002, ANN003, D102, T201

BASE = "http://127.0.0.1:18088"
VIEW = "http://127.0.0.1:18089"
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
    posts: ClassVar[list[str]] = []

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
        self.posts.append(self.path)
        self.path = "/checkbox"
        self.do_GET()


@contextmanager
def served():
    """Run the fixture pages and the service itself, both reached over loopback."""
    site = ThreadingHTTPServer(("127.0.0.1", 18088), Fixture)
    site.daemon_threads = True
    threading.Thread(target=site.serve_forever, daemon=True).start()
    config = uvicorn.Config(app, host="127.0.0.1", port=18089, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        with httpx.Client(base_url=VIEW, timeout=60) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(30)
        site.shutdown()
        site.server_close()


def ask(client, path, **options):
    """Send one request; give its status and what it reports."""
    job = {"url": BASE + path, "maxTimeout": 6, **options}
    answer = client.post("/v1", json=job)
    return answer.status_code, answer.json().get("challenge")


def expect(client, path, expected, **options):
    """Compare one answer, and show it when it differs."""
    result = ask(client, path, **options)
    assert result == expected, (path, result)


def verify(client):
    """Compare every fixture page with what must be reported."""
    with patch("src.endpoints.CHALLENGE_REPORT", new=True):
        for path, challenge in EXPECTED.items():
            expect(client, path, (200, challenge))
        for path, (status, kind) in UNRESOLVED.items():
            challenge = {"kind": kind, "state": "unresolved"}
            expect(client, path, (status, challenge), maxTimeout=4)
        print("PASS every check is reported, and only checks", flush=True)
        expect(client, "/checkbox", (200, WIDGET), script="() => 1")
        remove = "() => { document.querySelector('iframe').remove(); return 1; }"
        expect(client, "/checkbox", (200, None), script=remove)
        expect(client, "/x", (200, WIDGET), cmd="request.post", postData="a=1")
        print("PASS scripts and POST report what is left", flush=True)
    expect(client, "/checkbox", (200, None))
    expect(client, "/verification", (408, None), maxTimeout=2)
    print("PASS nothing is reported without the setting", flush=True)


if __name__ == "__main__":
    with served() as api:
        verify(api)
