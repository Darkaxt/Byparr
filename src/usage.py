"""
Count, in memory, how much browser work a reused clearance could have saved.

Site names are visible to the service's own callers through /usage. Nothing is
written to disk or logged, and no path, query, cookie or body is kept.
"""

import time
from collections import OrderedDict
from dataclasses import dataclass, fields
from urllib.parse import urlsplit

from src.models import LinkRequest, LinkResponse
from src.utils import BrowserWork

CLEARANCE = "cf_clearance"
# Cloudflare's default clearance lifetime.
WINDOW = 30 * 60
MAX_HOSTS = 200


@dataclass
class Site:
    requests: int = 0
    failed: int = 0
    seconds: float = 0  # holding the browser, from admission until it closed
    challenged: int = 0  # a Cloudflare challenge was really seen
    cleared: int = 0  # plain GETs answered with a clearance cookie
    repeats: int = 0  # of those, within one clearance's lifetime
    repeat_seconds: float = 0
    solved_at: float | None = None

    def add(self, other: Site) -> None:
        """Keep the totals of a site that is no longer listed."""
        for name in _TOTALS:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def totals(self) -> dict[str, float]:
        """Return the counters without the internal timestamp."""
        return {name: round(getattr(self, name), 1) for name in _TOTALS}


_TOTALS = tuple(field.name for field in fields(Site) if field.name != "solved_at")


class Usage:
    """Bounded per-site totals since the service started."""

    def __init__(self):
        """Start empty; a restart starts a new measurement."""
        self._started = time.monotonic()
        self._sites: OrderedDict[str, Site] = OrderedDict()
        self._unlisted, self._unlisted_sites = Site(), 0

    def record(
        self,
        request: LinkRequest,
        response: LinkResponse | None,
        work: BrowserWork | None,
    ) -> None:
        """
        Add one finished browser request; no response means it failed.

        Without work it never got a page, so it counts no browser time.
        """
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
            self._unlisted.add(self._sites.popitem(last=False)[1])
            self._unlisted_sites += 1
        started = work.admitted if work else now
        site.requests += 1
        site.seconds += now - started
        site.challenged += bool(work and work.challenged)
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
            "sites": {host: site.totals() for host, site in sites},
            # The least recent sites leave the list, never the totals.
            "unlisted": {"sites": self._unlisted_sites, **self._unlisted.totals()},
        }


usage = Usage()
