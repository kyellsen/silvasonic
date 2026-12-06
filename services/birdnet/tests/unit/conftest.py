"""Shared fixtures for BirdNET unit tests."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.test_utils.loops import loop_sleep as loop_sleep
from silvasonic.test_utils.loops import stop_soon as stop_soon


@pytest.fixture(autouse=True)
def model_registration() -> Iterator[AsyncMock]:
    """A unit test has no database: the worker's models are registered nowhere."""
    with patch("silvasonic.birdnet.service.register_models", new=AsyncMock()) as register:
        yield register


@pytest.fixture(autouse=True)
def pull_session() -> Iterator[None]:
    """The Worker Pull statements open their sessions as the service module does.

    Claim, finish, backlog count and the release of what another model gave
    up run in ``silvasonic.core.database.pull``, reads and writes alike;
    a test fakes or fails the database by patching
    ``silvasonic.birdnet.service.get_session``, and the statements follow
    that patch, or the real function where there is none.
    """
    from silvasonic.birdnet import service

    with (
        patch("silvasonic.core.database.pull.get_session", new=lambda: service.get_session()),
        patch("silvasonic.core.database.pull.get_read_session", new=lambda: service.get_session()),
    ):
        yield
