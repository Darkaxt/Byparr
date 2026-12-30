"""Actual browser proof: a person passes a check, by hand and through the view."""

import asyncio
import threading
import time
from contextlib import asynccontextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import uvicorn
from fastapi import FastAPI

from src import assist
from src.assist import AssistOutcome, operate
from src.utils import TimeoutTimer, get_browser

# Standalone wire fixture follows the existing integration-test conventions.
# ruff: noqa: ANN002, ANN003, ASYNC110, D102, D103, PLR2004, SLF001, T201

SITE = "http://127.0.0.1:18085"
VIEW = "http://127.0.0.1:18086"
ID = "6f1c1f0e-3f5b-4a57-9d9e-0c1d2e3f4a5b"
KEY = "fixture-key-0123456789abcdef"
WORD = "open sesame"
BUTTON = (360, 230)
CHECK = """<!doctype html><title>Check</title><body style="margin:0"><div id="check">
<button id="box" style="position:absolute;left:300px;top:200px;width:120px;height:60px">
I am here</button>
<input id="word" maxlength="500" style="position:absolute;left:300px;top:300px;width:300px">
</div><script>
const box = document.getElementById("box"), word = document.getElementById("word");
box.addEventListener("click", (event) => {
  if (event.isTrusted) { box.textContent = "Pressed"; word.focus(); }
});
word.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && box.textContent === "Pressed" && word.value === "WORD")
    location.href = "/app";
});
</script>""".replace("WORD", WORD)


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        page = CHECK if self.path == "/check" else "<title>App</title><p>passed</p>"
        body = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def jpeg_size(data: bytes) -> tuple[int, int]:
    """Read width and height from the frame header."""
    at = 2
    while data[at + 1] not in {0xC0, 0xC1, 0xC2}:
        at += 2 + int.from_bytes(data[at + 2 : at + 4])
    height, width = data[at + 5 : at + 7], data[at + 7 : at + 9]
    return int.from_bytes(width), int.from_bytes(height)


@asynccontextmanager
async def view_server():
    """Serve the assist view beside the browser, over plain loopback HTTP."""
    app = FastAPI()
    assist.install(app)
    config = uvicorn.Config(app, host="127.0.0.1", port=18086, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server._serve())
    try:
        async with asyncio.timeout(30):
            while not server.started:
                await asyncio.sleep(0.05)
        yield
    finally:
        server.should_exit = True
        async with asyncio.timeout(20):
            await task


@asynccontextmanager
async def held(page, seconds: int = 60, kind: str = "fixture"):
    """Hold a freshly loaded check open for a person."""
    await page.goto(SITE + "/check")

    async def cleared() -> bool:
        return await page.locator("#check").count() == 0

    task = asyncio.create_task(
        operate(
            page,
            request_id=ID,
            key=KEY,
            kind=kind,
            cleared=cleared,
            timer=TimeoutTimer(duration=seconds),
        )
    )
    try:
        async with asyncio.timeout(30):
            while ID not in assist._sessions:
                await asyncio.sleep(0.01)
        yield task
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def send(web: httpx.AsyncClient, **action) -> None:
    answer = await web.post(f"/assist/{ID}/input", json=action)
    assert answer.status_code == 202, answer.status_code


async def by_hand(page, web: httpx.AsyncClient) -> None:
    async with asyncio.timeout(60), held(page) as task:
        state = (await web.get(f"/assist/{ID}")).json()
        assert state["kind"] == "fixture"
        started = time.perf_counter()
        picture = (await web.get(f"/assist/{ID}/picture")).content
        took = time.perf_counter() - started
        assert jpeg_size(picture) == (state["width"], state["height"])
        print(f"PASS picture in viewport size, {len(picture)} bytes in {took:.2f}s")
        await send(web, type="click", x=BUTTON[0], y=BUTTON[1])
        await send(web, type="text", text=WORD)
        await send(web, type="key", key="Enter")
        # Pictures go on while the inputs run and while the page is replaced.
        while not task.done():
            answer = await web.get(f"/assist/{ID}/picture")
            assert answer.status_code in {200, 404}
        assert await task is AssistOutcome.CLEARED
        assert page.url == SITE + "/app"
        assert (await web.get(f"/assist/{ID}/picture")).status_code == 404
    print("PASS check passed by hand with pictures taken meanwhile", flush=True)


async def done_too_early(page, web: httpx.AsyncClient) -> None:
    async with asyncio.timeout(60), held(page) as task:
        await send(web, type="click", x=BUTTON[0], y=BUTTON[1])
        await send(web, type="done")
        assert await task is AssistOutcome.DONE
        assert await page.locator("#check").count() == 1
        assert await page.locator("#box").text_content() == "Pressed"
    print("PASS Done ends the session, not the check", flush=True)


async def deadline(page) -> None:
    async with asyncio.timeout(60), held(page, seconds=5) as task:
        assert await task is AssistOutcome.EXPIRED
        assert await page.locator("#check").count() == 1
    print("PASS deadline", flush=True)


async def nothing_left(page, web: httpx.AsyncClient) -> None:
    async with asyncio.timeout(60), held(page) as task:
        await send(web, type="click", x=BUTTON[0], y=BUTTON[1])
        for _ in range(3):
            await send(web, type="text", text="x" * 150)
        word = page.locator("#word")
        while not await word.input_value():
            await asyncio.sleep(0.01)
        picture = asyncio.create_task(web.get(f"/assist/{ID}/picture"))
        await asyncio.sleep(0.02)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        typed = await word.input_value()
        assert len(typed) < 450, "the session ended after its inputs"
        await asyncio.sleep(1.5)
        assert await word.input_value() == typed
        await picture
    print(f"PASS typing stopped at {len(typed)} of 450 on cancellation", flush=True)


async def through_the_view(page, context) -> None:
    """Use the real page: its policy, hashes, link, scaling, inputs and patience."""
    view = await context.new_page()
    picture = view.locator("#picture")
    await view.goto(f"{VIEW}/assist#{ID.upper()}.{KEY}")
    early = view.locator("#status", has_text="No check to operate yet")
    await early.wait_for(timeout=30000)
    assert not await picture.is_visible()
    async with asyncio.timeout(90), held(page) as task:
        await picture.wait_for(state="visible", timeout=30000)
        assert await view.locator("#kind").text_content() == "Check: fixture"
        assert view.url == VIEW + "/assist", "the key stayed in the address bar"
        box = await picture.bounding_box()
        scale = box["width"] / page.viewport_size["width"]
        await picture.click(position={"x": BUTTON[0] * scale, "y": BUTTON[1] * scale})
        await view.locator("#text").fill(WORD)
        await view.get_by_role("button", name="Send", exact=True).click()
        await view.get_by_role("button", name="Enter", exact=True).click()
        assert await task is AssistOutcome.CLEARED
        ended = view.locator("#status", has_text="This check has ended")
        await ended.wait_for(timeout=30000)
        assert not await picture.is_visible()
    print("PASS check passed through the view in a real browser", flush=True)
    async with asyncio.timeout(60), held(page, kind="next") as task:
        await picture.wait_for(state="visible", timeout=30000)
        assert await view.locator("#kind").text_content() == "Check: next"
        await view.get_by_role("button", name="Done", exact=True).click()
        assert await task is AssistOutcome.DONE
        await ended.wait_for(timeout=30000)
        assert not await picture.is_visible()
    await view.close()
    print("PASS the open view waits for a check and shows the next one", flush=True)


async def verify():
    """Run every scenario in one browser."""
    headers = {"X-Assist-Key": KEY}
    async with (
        view_server(),
        httpx.AsyncClient(base_url=VIEW, headers=headers, timeout=30) as web,
    ):
        async for dep in get_browser():
            await by_hand(dep.page, web)
            await done_too_early(dep.page, web)
            await deadline(dep.page)
            await nothing_left(dep.page, web)
            await through_the_view(dep.page, dep.context)


if __name__ == "__main__":
    assist.ASSIST_ORIGIN = VIEW
    server = ThreadingHTTPServer(("127.0.0.1", 18085), Fixture)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        asyncio.run(verify())
    finally:
        server.shutdown()
        server.server_close()
