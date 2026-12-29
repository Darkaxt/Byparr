"""Shared test fixtures."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from main import reset_shutdown


@pytest.fixture(autouse=True)
def _reset_admissions() -> Iterator[None]:
    """Ensure module-level admissions are open before and after every test."""
    reset_shutdown()
    yield
    reset_shutdown()
