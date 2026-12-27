"""The daily check must never be silent unless the whole check really ran."""

# ruff: noqa: ANN002, ANN003, ANN202 - fixture conventions.

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
import check_production


@pytest.mark.parametrize(
    ("code", "output", "problem"),
    [
        (0, "checked\n", None),
        (0, "banner\n", "PROBLEM-check"),
        (0, "", "PROBLEM-check"),
        (255, "banner\n", "PROBLEM-check"),
        (0, "PROBLEM-relay HTTP 502\nchecked\n", "PROBLEM-relay"),
        (None, "", "PROBLEM-check"),
    ],
)
def test_only_a_complete_clean_check_is_silent(
    monkeypatch, capsys, code, output, problem
):
    """Report every incomplete run, including one that could not start."""

    def run(*_args, **_kwargs):
        if code is None:
            raise RuntimeError
        return subprocess.CompletedProcess([], code, output, "")

    monkeypatch.setattr(check_production, "run", run)
    monkeypatch.setattr(sys, "argv", ["check", "--host", "h", "--site", "https://x"])
    monkeypatch.setenv("BYPARR_PROXMOX_HOST", "h")
    check_production.main()
    printed = capsys.readouterr().out
    assert printed.startswith(problem) if problem else not printed
