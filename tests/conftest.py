"""Shared pytest fixtures for Rosetta tests."""

from __future__ import annotations

import pytest


@pytest.fixture
def anyio_backend() -> str:
    """Run all @pytest.mark.anyio tests on asyncio only."""
    return "asyncio"
