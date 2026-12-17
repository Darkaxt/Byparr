"""Probe the candidate's content handler directly, without opening a browser."""

import asyncio
from types import SimpleNamespace

from fastapi import HTTPException

from src.content import build_response_content
from src.models import LinkRequest


async def verify():
    request = LinkRequest(url="https://example.invalid/")
    for mime in ("application/octet-stream", "application/epub+zip"):
        response = SimpleNamespace(headers={"content-type": mime})
        try:
            await build_response_content(
                None, request, response, challenge_detected=False, page_html="<p>stale</p>"
            )
        except HTTPException as error:
            if error.status_code != 502 or error.detail != "Unsupported binary response":
                raise
        else:
            raise SystemExit(f"Missing binary rejection: {mime}")
        print("handler verified:", mime)


asyncio.run(verify())
