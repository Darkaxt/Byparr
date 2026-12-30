import base64
from http import HTTPStatus

from fastapi import HTTPException
from playwright.async_api import Page, Response

from src.challenge import BROWSER_NOTICE, note_check, unresolved
from src.engine import Error as PlaywrightError
from src.http_policy import is_pdf
from src.models import LinkRequest
from src.utils import logger

MAX_PDF_BYTES = 64 * 1024 * 1024


def refuse_unresolved(html: str) -> None:
    """Never pass a page's own browser check off as the page."""
    if unresolved(html):
        note_check(BROWSER_NOTICE)
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "Unresolved browser check")


async def build_response_content(
    page: Page,
    request: LinkRequest,
    page_request: Response | None,
    *,
    challenge_detected: bool,
    page_html: str | None,
) -> tuple[str, str]:
    """Build (content_type, response_content) from the settled page."""
    content_type = (
        page_request.headers.get("content-type", "text/html")
        if page_request
        else "text/html"
    )
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime == "text/html" and page_html is not None:
        refuse_unresolved(page_html)
    if request.return_only_cookies:
        return "text/html", ""

    if page_request and (
        mime == "application/json"
        or mime.endswith("+json")
        or (mime.startswith("text/") and mime != "text/html")
    ):
        return content_type, await page_request.text()

    if page_request and mime == "application/pdf":
        # Never send a POST again: its own response has the bytes.
        if request.cmd == "request.post":
            data = await page_request.body()
        else:
            data = await fetch_pdf_content(page, page_request)
        if not is_pdf(data):
            raise HTTPException(HTTPStatus.BAD_GATEWAY, "Could not retrieve the PDF")
        return content_type, base64.b64encode(data).decode("ascii")

    if mime in {"application/epub+zip", "application/octet-stream"}:
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "Unsupported binary response")

    response_content = (
        page_html
        if page_html is not None and not challenge_detected
        else await page.content()
    )
    if mime == "text/html":
        refuse_unresolved(response_content)
    return content_type, response_content


async def fetch_pdf_content(page: Page, shown: Response) -> bytes:
    """Fetch the PDF again: the browser keeps only its own viewer."""
    declared = shown.headers.get("content-length", "")
    if declared.isdecimal() and int(declared[:20]) > MAX_PDF_BYTES:
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "PDF is too large")
    try:
        fetched = await page.request.fetch(page.url)
        data = await fetched.body()
    except PlaywrightError as error:
        logger.error("Could not fetch the PDF: %s", type(error).__name__)
        raise HTTPException(
            HTTPStatus.BAD_GATEWAY, "Could not retrieve the PDF"
        ) from None
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "PDF is too large")
    if fetched.status != shown.status:
        raise HTTPException(HTTPStatus.BAD_GATEWAY, "Could not retrieve the PDF")
    return data
