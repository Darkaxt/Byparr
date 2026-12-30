"""Actual browser proof: a request held at a check, operated through the assist routes."""

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from main import app
from src import assist, consts
from tests.challenge_report_integration import BASE, VIEW, WIDGET, Fixture, served

# Standalone wire fixture follows the existing integration-test conventions.
# ruff: noqa: ANN003, PLR2004, T201

ID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
KEY = "fixture-key-of-enough-length"
HEADERS = {"X-Assist-Key": KEY}
LEFT = {"kind": "interstitial", "state": "unresolved"}
# For an answer on a busy machine; a request ends by its own time long before.
PATIENCE = 180
CLICK, DONE = {"type": "click", "x": 100, "y": 100}, {"type": "done"}


def ask(client, path, seconds=60, **options):
    """Send one request with a key."""
    job = {"url": BASE + path, "maxTimeout": seconds, "assistKey": KEY, "requestId": ID}
    job |= options
    answer = client.post("/v1", json=job, timeout=PATIENCE)
    assert KEY not in answer.text, path
    return answer


def by_hand(client, path, expected, action=None, seconds=60, **options):
    """Hold a request at its check, send one input or none, and compare the answer."""
    view = f"/assist/{ID}"
    with ThreadPoolExecutor(1) as pool:
        request = pool.submit(ask, client, path, seconds, **options)
        while (state := client.get(view, headers=HEADERS)).status_code != 200:
            assert not request.done(), (path, request.result().text)
            time.sleep(0.05)
        keyless = client.get(view).status_code
        assert keyless == 404, (path, "without a key", keyless)
        picture = client.get(view + "/picture", headers=HEADERS)
        shown = picture.status_code, picture.headers["content-type"]
        assert shown == (200, "image/jpeg"), (path, shown)
        if action is not None:
            sent = client.post(view + "/input", headers=HEADERS, json=action)
            assert sent.status_code == 202, (path, action, sent.status_code, sent.text)
        answer = request.result(timeout=PATIENCE)
    body = answer.json()
    result = state.json()["kind"], answer.status_code, body.get("challenge")
    assert result == expected, (path, action, result, body.get("detail"))
    after = client.get(view, headers=HEADERS).status_code
    assert after == 404, (path, "after the session", after)
    return body


def verify(client):
    """Pass checks, and fail to pass them, as their person would."""
    refused = ask(client, "/plain").status_code
    assert refused == 422, ("/plain", "assist is off", refused)
    with (
        patch.object(consts, "ASSIST_ORIGIN", VIEW),
        patch.object(assist, "ASSIST_ORIGIN", VIEW),
    ):
        passed = by_hand(client, "/interstitial", ("interstitial", 200, None), CLICK)
        url = passed["solution"]["url"]
        assert url == BASE + "/plain", ("/interstitial", url)
        by_hand(client, "/form", ("checkbox_widget", 200, None), CLICK)
        print("PASS a person passes a check through the assist routes", flush=True)
        by_hand(client, "/interstitial", ("interstitial", 408, LEFT), DONE)
        by_hand(client, "/form", ("checkbox_widget", 200, WIDGET), DONE)
        print("PASS Done alone passes nothing", flush=True)
        # The answer to the POST shows a widget too, which nobody passes.
        job = {"cmd": "request.post", "postData": "a=1", "preflightUrl": BASE + "/form"}
        by_hand(client, "/x", ("checkbox_widget", 408, WIDGET), DONE, **job)
        assert Fixture.posts == [], Fixture.posts
        expected = "checkbox_widget", 200, WIDGET
        by_hand(client, "/x", expected, CLICK, seconds=20, **job)
        assert Fixture.posts == ["/x"], Fixture.posts
        print("PASS a POST goes only past a preflight that was passed", flush=True)
        by_hand(client, "/interstitial", ("interstitial", 408, LEFT), seconds=15)
        by_hand(client, "/checkbox", ("checkbox_widget", 200, WIDGET), seconds=15)
        print("PASS what is left when time is up is reported", flush=True)


if __name__ == "__main__":
    assist.install(app)
    with served() as api:
        verify(api)
