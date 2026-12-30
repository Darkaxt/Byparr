"""
Test-only launcher for controlled loopback fixtures, without public IP discovery.

The production launcher is deliberately not changed. The caller must provide an
already installed, reviewed Firefox binary and independently enforce egress
isolation. This guard suppresses the known Python IP discovery route; it is not
a network sandbox for the browser or its helpers.
"""

# ruff: noqa: INP001, ANN202, ANN003, TRY003, T201 - standalone fixture/operator conventions.

import argparse
import os
import runpy
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from invisible_core import _geo  # noqa: E402

from src import utils  # noqa: E402

FIXTURES = (
    "browser_integration",
    "redirect_integration",
    "script_integration",
    "challenge_classification_integration",
    "challenge_report_integration",
    "challenge_assist_integration",
    "javascript_interstitial_integration",
    "transport_modes_integration",
    "shutdown_integration",
    "shutdown_mixed_integration",
    "assist_integration",
)


def active_interfaces(root: Path = Path("/sys/class/net")) -> set[str]:
    """List interfaces that are up; sysfs also holds control files and idle tunnels."""
    return {
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and int((entry / "flags").read_text(), 16) & 1
    }


@contextmanager
def offline_browser(binary: Path, *, true_headless: bool = False):
    """Use real Firefox with fixture locale/timezone; require isolated networking."""
    # Refuse to launch in an ordinary network namespace. The Python guard
    # alone cannot constrain native browser/helper traffic.
    if active_interfaces() - {"lo"}:
        message = (
            "Offline browser fixtures require a loopback-only Linux network namespace"
        )
        raise RuntimeError(message)
    binary = binary.resolve(strict=True)
    actual_launcher = utils.InvisiblePlaywright
    launches = []

    def fixture_launcher(**options):
        if options.get("proxy"):
            raise AssertionError("Offline browser fixture must not use a proxy")
        launches.append(1)
        return actual_launcher(
            **(
                options
                | {"timezone": "UTC", "locale": "en-US", "binary_path": str(binary)}
            )
        )

    with (
        patch.object(utils, "InvisiblePlaywright", side_effect=fixture_launcher),
        patch.object(
            _geo,
            "discover_egress_ip",
            side_effect=AssertionError("External IP discovery forbidden"),
        ) as discovery,
        patch.dict(
            os.environ,
            {
                "INVPW_TRUE_HEADLESS": "1" if true_headless else "0",
                "BYPARR_OFFLINE_BINARY": str(binary),
                "BYPARR_OFFLINE_TRUE_HEADLESS": "1" if true_headless else "0",
            },
        ),
    ):
        try:
            yield launches
        finally:
            discovery.assert_not_called()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument(
        "--true-headless",
        action="store_true",
        help="Use native headless if Xvfb is unavailable",
    )
    parser.add_argument("fixture", choices=FIXTURES)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "tests"))
    with offline_browser(args.binary, true_headless=args.true_headless) as launches:
        runpy.run_path(
            str(ROOT / "tests" / (args.fixture + ".py")), run_name="__main__"
        )
    print("Actual browser launches:", len(launches))
