"""Actual browser proof: which checks are reported, and a page passed by hand."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import uvicorn

from main import app
from src import assist, consts

# Standalone wire fixture follows the existing integration-test conventions.
# ruff: noqa: ANN002, ANN003, D102, PLR2004, T201

BASE = "http://127.0.0.1:18088"
VIEW = "http://127.0.0.1:18089"
ID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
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


@contextmanager
def served():
    """Run the service itself, reached over loopback like behind ASSIST_ORIGIN."""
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


def by_hand(client, path, action):
    """Send a request with a key, and one input as soon as its page is offered."""
    headers = {"X-Assist-Key": KEY}
    view = f"/assist/{ID}"
    with ThreadPoolExecutor(1) as pool:
        options = {"assistKey": KEY, "requestId": ID, "maxTimeout": 20}
        request = pool.submit(ask, client, path, **options)
        while (state := client.get(view, headers=headers)).status_code != 200:
            assert not request.done(), (path, request.result())
            time.sleep(0.05)
        assert client.get(view).status_code == 404, "no key"
        picture = client.get(view + "/picture", headers=headers)
        assert picture.headers["content-type"] == "image/jpeg"
        sent = client.post(view + "/input", headers=headers, json=action)
        assert sent.status_code == 202
        result = request.result(timeout=40)
    assert client.get(view, headers=headers).status_code == 404, "session left"
    return state.json()["kind"], *result


def ask(client, path, **options):
    """Send one request; give its status and what it reports."""
    job = {"url": BASE + path, "maxTimeout": 6, **options}
    answer = client.post("/v1", json=job)
    assert KEY not in answer.text
    if answer.status_code == 200 and path == "/interstitial":
        assert answer.json()["solution"]["url"] == BASE + "/plain"
    return answer.status_code, answer.json().get("challenge")


def verify(client):
    """Compare every fixture page with what must be reported."""
    with patch("src.endpoints.CHALLENGE_REPORT", new=True):
        for path, challenge in EXPECTED.items():
            result = ask(client, path)
            assert result == (200, challenge), (path, result)
        for path, (status, kind) in UNRESOLVED.items():
            result = ask(client, path, maxTimeout=4)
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
    assert ask(client, "/plain", assistKey=KEY) == (422, None)
    with (
        patch.object(consts, "ASSIST_ORIGIN", VIEW),
        patch.object(assist, "ASSIST_ORIGIN", VIEW),
    ):
        click, done = {"type": "click", "x": 100, "y": 100}, {"type": "done"}
        result = by_hand(client, "/interstitial", click)
        assert result == ("interstitial", 200, None), result
        result = by_hand(client, "/form", click)
        assert result == ("checkbox_widget", 200, None), result
        print("PASS a person passes a check through the assist routes", flush=True)
        left = {"kind": "interstitial", "state": "unresolved"}
        result = by_hand(client, "/interstitial", done)
        assert result == ("interstitial", 408, left), result
        result = by_hand(client, "/form", done)
        assert result == ("checkbox_widget", 200, WIDGET), result
        print("PASS Done alone passes nothing", flush=True)


if __name__ == "__main__":
    assist.install(app)
    server = ThreadingHTTPServer(("127.0.0.1", 18088), Fixture)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with served() as api:
            verify(api)
    finally:
        server.shutdown()
        server.server_close()
