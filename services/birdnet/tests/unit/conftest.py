"""Shared fixtures for BirdNET unit tests."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def model_registration() -> Iterator[AsyncMock]:
    """A unit test has no database: the worker's models are registered nowhere."""
    with patch("silvasonic.birdnet.service.register_models", new=AsyncMock()) as register:
        yield register
