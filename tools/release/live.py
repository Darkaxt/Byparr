"""Live acceptance on the server: Prowlarr's proxy test and the relay on real sites."""

# ruff: noqa: INP001, T201, S310, S314, S607, PLR2004, D103, ANN003, ANN202, FBT003 - standalone operator script

import argparse
import base64
import copy
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--candidate", action="store_true", help="test byparr-cand")
CANDIDATE = parser.parse_args().candidate
FAILURES = []
API = f"http://127.0.0.1:{8193 if CANDIDATE else 8191}"


def check(passed, text):
    print("ok" if passed else "FAILED", text, flush=True)
    if not passed:
        FAILURES.append(text)


def post(url, body, headers=None, timeout=100):
    data = {"Content-Type": "application/json"} | (headers or {})
    request = urllib.request.Request(url, json.dumps(body).encode(), data)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return reply.status, reply.headers, reply.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def relay(url, **job):
    start = time.monotonic()
    status, headers, body = post(API + "/v1/relay", {"url": url} | job)
    status = int(headers["X-Relay-Status"]) if status == 200 else -status
    return status, body, time.monotonic() - start


def is_image(body):
    return (
        body[:3] == b"\xff\xd8\xff"
        or body[:4] in {b"RIFF", b"\x89PNG", b"GIF8"}
        or body[4:8] == b"ftyp"
    )


def prowlarr():
    """Run its own proxy test; a candidate address is never saved."""
    config = subprocess.check_output(
        ["docker", "exec", "prowlarr", "cat", "/config/config.xml"], text=True
    )
    key = {"X-Api-Key": ET.fromstring(config).findtext("ApiKey")}
    base = "http://127.0.0.1:9696/api/v1/indexerproxy"

    def saved():
        with urllib.request.urlopen(urllib.request.Request(base, headers=key)) as r:
            return json.load(r)

    before = saved()
    proxy = copy.deepcopy(
        next(p for p in before if p["implementation"] == "FlareSolverr")
    )
    if CANDIDATE:
        host = next(field for field in proxy["fields"] if field["name"] == "host")
        host["value"] = "http://byparr-cand:8191/"
    status = post(base + "/test", proxy, key)[0]
    check(status == 200, f"prowlarr proxy test {status}")
    check(saved() == before, "prowlarr settings unchanged")


def basics():
    form = {
        "method": "POST",
        "body": base64.b64encode(b"a=1&b=%C3%A9").decode(),
        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
    }
    private = "https://postman-echo.com/redirect-to?url=https://127.0.0.1/"
    for name, expected, url, job in (
        ("text", 200, "https://www.cloudflare.com/cdn-cgi/trace", {}),
        ("html", 200, "https://example.com/", {}),
        ("form", 200, "https://postman-echo.com/post", form),
        ("404", 404, "https://postman-echo.com/status/404", {}),
        ("private", -422, "http://192.168.1.1/", {}),
        ("redirect to private", -422, private, {}),
    ):
        status = relay(url, **job)[0]
        check(status == expected, f"{name} {status}")


def chapter(start, chapters, images):
    """Solve one site, then load a chapter's images together."""
    site = "/".join(start.split("/")[:3])
    status, body, seconds = relay(start, maxTimeout=90000)
    host = urlsplit(site).hostname
    check(status == 200, f"{host}: first page {status} in {seconds:.1f}s")
    best = []
    for url in list(dict.fromkeys(re.findall(chapters, body.decode())))[:8]:
        page = relay(url)[1].decode("utf-8", "replace")
        best = max(best, list(dict.fromkeys(re.findall(images, page))), key=len)
        if len(best) >= 30:
            break
    begin = time.monotonic()
    with ThreadPoolExecutor(30) as pool:
        job = {"headers": {"Referer": site + "/"}}
        found = list(pool.map(lambda url: relay(url, **job), best[:30]))
    valid = sum(status == 200 and is_image(body) for status, body, _ in found)
    seconds = time.monotonic() - begin
    check(
        found and valid == len(found),
        f"{host}: images {valid}/{len(found)} in {seconds:.2f}s",
    )


def challenged():
    kind = r"\.(?:webp|jpe?g|png))"
    chapter(
        "https://www.webtoon.xyz",
        r'href="(https://www\.webtoon\.xyz/read/[^"]+/chapter-[^"]+)"',
        rf'<img[^>]+?(?:data-src|src)="\s*(https?://[^"]*?/(?:WP-manga|manga)[^"]+?{kind}',
    )
    chapter(
        "https://www.natomanga.com/manga/the-chaebeols-youngest-son",
        r'(https://www\.(?:natomanga|saiyanmanga)\.com/manga/[^"]+/chapter-[^"]+)"',
        rf'<img[^>]+?src="(https?://img[^"]+?{kind}',
    )


def guarded(part):
    try:
        part()
    except Exception as error:
        check(False, f"{part.__name__} stopped: {type(error).__name__}")


with ThreadPoolExecutor(3) as workers:
    list(workers.map(guarded, (prowlarr, basics, challenged)))
sys.exit(1 if FAILURES else 0)
