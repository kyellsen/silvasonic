"""``release_exhausted`` never walks the same step twice."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.core.database.pull import release_exhausted


def _session(boundary: Any) -> Any:
    """A session whose every step ends at ``boundary`` and releases nothing."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = boundary
    result.scalars.return_value.all.return_value = []
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()

    @asynccontextmanager
    async def get_session() -> AsyncGenerator[Any]:
        yield session

    return get_session


@pytest.mark.unit
@pytest.mark.asyncio
class TestProgress:
    async def test_a_step_that_does_not_move_on_raises(self) -> None:
        """A boundary that stays put would loop for ever: it raises instead."""
        stuck = datetime(2026, 6, 1, tzinfo=UTC)
        with (
            patch("silvasonic.core.database.pull.get_read_session", new=_session(stuck)),
            pytest.raises(RuntimeError, match="no progress"),
        ):
            await release_exhausted("birdnet", "b", legacy_model="a")

    async def test_a_boundary_that_is_no_time_raises(self) -> None:
        """A faked session's MagicMock is no step's end either."""
        with (
            patch("silvasonic.core.database.pull.get_read_session", new=_session(MagicMock())),
            pytest.raises(RuntimeError, match="no progress"),
        ):
            await release_exhausted("birdnet", "b", legacy_model="a")
