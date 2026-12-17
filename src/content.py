import base64
from html.parser import HTMLParser
from http import HTTPStatus

from fastapi import HTTPException
from playwright.async_api import Page, Response

from src.models import LinkRequest
from src.utils import logger


class _NoticeText(HTMLParser):
    """Read document text, excluding page metadata and embedded code."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    _hidden_tags = frozenset({"head", "script", "style", "noscript", "template"})

    _breaks = frozenset({
        "address", "article", "aside", "br", "div", "footer", "header", "hr",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "main", "nav", "p", "pre",
        "section", "td", "th", "tr",
    })

    def _boundary(self, tag: str) -> None:
        if self.hidden:
            return
        if tag in self._breaks:
            self.parts.append(" ")
        elif tag in {"q", "blockquote"}:
            self.parts.append('"')

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002 - HTMLParser callback
        if tag in self._hidden_tags:
            self.hidden += 1
        self._boundary(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._hidden_tags:
            self.hidden = max(0, self.hidden - 1)
        self._boundary(tag)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _browser_notice(html: str) -> bool:
    parser = _NoticeText()
    parser.feed(html)
    parser.close()
    text = " ".join("".join(parser.parts).lower().split()).rstrip(" .…")
    return text == "wait a moment, checking your browser"


async def build_response_content(
    page: Page,
    request: LinkRequest,
    page_request: Response | None,
    *,
    challenge_detected: bool,
    page_html: str | None,
) -> tuple[str, str]:
    """Build (content_type, response_content) from the settled page."""
    if request.return_only_cookies:
        return "text/html", ""

    content_type = (
        page_request.headers.get("content-type", "text/html")
        if page_request
        else "text/html"
    )
    mime = content_type.split(";", 1)[0].strip().lower()
    if page_request and (
        mime == "application/json"
        or mime.endswith("+json")
        or (mime.startswith("text/") and mime != "text/html")
    ):
        return content_type, await page_request.text()

    if page_request and page_request.headers.get("content-type", "").startswith(
        "application/pdf"
    ):
        if request.cmd == "request.post":
            return content_type, base64.b64encode(await page_request.body()).decode(
                "ascii"
            )
        return await fetch_pdf_content(page)

    if mime in {"application/epub+zip", "application/octet-stream"}:
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "Unsupported binary response")

    response_content = (
        page_html
        if page_html is not None and not challenge_detected
        else await page.content()
    )
    if mime == "text/html" and _browser_notice(response_content):
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "Unresolved browser check")
    return content_type, response_content


async def fetch_pdf_content(page: Page) -> tuple[str, str]:
    """Fetch raw PDF bytes as base64, falling back to viewer HTML on failure."""
    try:
        fetch_response = await page.request.fetch(page.url)
        response_content = base64.b64encode(await fetch_response.body()).decode("ascii")
    except Exception:
        logger.exception("Failed to fetch PDF bytes, falling back to viewer HTML")
        return "text/html", await page.content()
    return "application/pdf", response_content
