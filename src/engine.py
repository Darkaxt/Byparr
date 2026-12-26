"""
The exception types the installed browser engine really raises.

Newer invisible-playwright releases bundle their own Playwright, whose errors
are unrelated to the standalone package's classes of the same name.
"""

try:
    from invisible_playwright._pw.async_api import Error, TimeoutError  # noqa: A004
except ImportError:
    from playwright.async_api import Error, TimeoutError  # noqa: A004

__all__ = ["Error", "TimeoutError"]
