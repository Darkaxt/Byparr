"""
Count, in memory, how much browser work a reused clearance could have saved.

Site names are visible to the service's own callers through /usage. Nothing is
written to disk or logged, and no path, query, cookie or body is kept.
"""

import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

from src.models import LinkRequest, LinkResponse

CLEARANCE = "cf_clearance"
# Cloudflare's default clearance lifetime.
WINDOW = 30 * 60
MAX_HOSTS = 200


@dataclass
class Site:
    requests: int = 0
    failed: int = 0
    seconds: float = 0
    cleared: int = 0  # plain GETs answered with a clearance cookie
    repeats: int = 0  # of those, within one clearance's lifetime
    repeat_seconds: float = 0
    solved_at: float | None = None


class Usage:
    """Bounded per-site totals since the service started."""

    def __init__(self):
        """Start empty; a restart starts a new measurement."""
        self._started = time.monotonic()
        self._sites: OrderedDict[str, Site] = OrderedDict()

    def record(
        self, request: LinkRequest, response: LinkResponse | None, started: float
    ) -> None:
        """Add one finished browser request; None means it failed."""
        try:
            host = urlsplit(request.url).hostname
        except ValueError:
            host = None
        if not host:
            return
        now = time.monotonic()
        site = self._sites.setdefault(host, Site())
        self._sites.move_to_end(host)
        if len(self._sites) > MAX_HOSTS:
            self._sites.popitem(last=False)
        site.requests += 1
        site.seconds += now - started
        if response is None:
            site.failed += 1
            return
        if (
            request.cmd != "request.get"
            or request.has_scripts
            or all(c["name"] != CLEARANCE for c in response.solution.cookies)
        ):
            return
        site.cleared += 1
        # With reuse, only the first solve of each lifetime needs the browser.
        if site.solved_at is not None and started - site.solved_at < WINDOW:
            site.repeats += 1
            site.repeat_seconds += now - started
        else:
            site.solved_at = now

    def report(self) -> dict[str, object]:
        """Return totals by site, busiest first."""
        sites = sorted(self._sites.items(), key=lambda item: -item[1].seconds)
        return {
            "sinceSeconds": round(time.monotonic() - self._started),
            "sites": {
                host: {
                    "requests": site.requests,
                    "failed": site.failed,
                    "seconds": round(site.seconds, 1),
                    "cleared": site.cleared,
                    "repeats": site.repeats,
                    "repeatSeconds": round(site.repeat_seconds, 1),
                }
                for host, site in sites
            },
        }


usage = Usage()
