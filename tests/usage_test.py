"""Only repeats that a reused clearance could have served are counted as savings."""

import pytest

from src import usage as module
from src.models import LinkRequest, LinkResponse, Solution


def answer(*cookies: str) -> LinkResponse:
    """Build a finished response holding these cookies."""
    return LinkResponse(
        message="Success",
        start_timestamp=0,
        solution=Solution(
            url="https://a.test/",
            status=200,
            cookies=[{"name": name, "value": "secret"} for name in cookies],
            headers={},
            response="",
            content_type="text/html",
            user_agent="x",
        ),
    )


def test_counts_only_what_reuse_could_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """Follow one site through a solve, repeats, expiry and other requests."""
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    usage = module.Usage()

    def visit(at: float, response: LinkResponse | None, **fields: object) -> None:
        clock[0] = 1000.0 + at + 10
        request = LinkRequest(url="https://a.test/private?q=secret", **fields)
        usage.record(request, response, 1000.0 + at)

    cleared = answer("cf_clearance", "other")
    visit(0, cleared)
    visit(60, cleared)
    visit(1700, cleared)
    visit(1900, cleared)  # the first clearance has expired: a new solve
    visit(2000, None)
    visit(2100, answer("other"))
    visit(2200, cleared, cmd="request.post", post_data="a=1")
    report = usage.report()
    assert report["sites"] == {
        "a.test": {
            "requests": 7,
            "failed": 1,
            "seconds": 70,
            "cleared": 4,
            "repeats": 2,
            "repeatSeconds": 20,
        }
    }
    assert "secret" not in str(report)


def test_number_of_sites_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget the site seen longest ago."""
    monkeypatch.setattr(module, "MAX_HOSTS", 2)
    usage = module.Usage()
    for host in ("a", "b", "a", "c"):
        usage.record(LinkRequest(url=f"https://{host}.test/"), None, 0)
    assert set(usage.report()["sites"]) == {"a.test", "c.test"}
