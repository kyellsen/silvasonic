"""Shared fixtures for the bat worker's integration tests: a real station database."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import create_station_engine, get_session
from silvasonic.test_utils.containers import station_db as station_db
from silvasonic.test_utils.helpers import clean_database
from sqlalchemy import select

#: A night in April: the first recording of every test starts here.
NIGHT = datetime(2027, 4, 12, 20, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
async def _clean_db_tables(station_db: Path) -> AsyncIterator[None]:
    """Point the worker at the test database and empty it around each test.

    Tests on one xdist worker share one session-scoped database file.
    """
    import os

    from silvasonic.core.database.session import override_engine, reset_engine

    os.environ["SILVASONIC_DB_PATH"] = str(station_db)
    engine = create_station_engine(station_db)
    override_engine(engine)

    try:
        await clean_database(station_db)
        yield
    finally:
        reset_engine()
        await engine.dispose()
        await clean_database(station_db)


class Station:
    """Rows a station would hold, written straight into the database."""

    def __init__(self) -> None:
        """Start with no recordings."""
        self._count = 0

    async def microphone(self, name: str) -> uuid.UUID:
        """Add a microphone; ``name`` is also its workspace directory."""
        async with get_session() as session:
            microphone = Microphone(
                hardware_id=f"hw-{name}",
                name=name,
                serial_number=f"sn-{name}",
                model="Test",
                hardware={},
                workspace_name=name,
            )
            session.add(microphone)
            await session.commit()
            return microphone.id

    async def recording(
        self,
        microphone_id: uuid.UUID,
        *,
        sample_rate_hz: int = 384_000,
        raw_path: str | None = None,
        offset_s: float | None = None,
        analysis_state: dict[str, Any] | None = None,
        deleted: bool = False,
    ) -> uuid.UUID:
        """Add a recording; by default ten seconds after the previous one."""
        self._count += 1
        started_at = NIGHT + timedelta(
            seconds=offset_s if offset_s is not None else 10.0 * (self._count - 1)
        )
        async with get_session() as session:
            recording = Recording(
                started_at=started_at,
                microphone_id=microphone_id,
                raw_path=raw_path or f"mic/data/raw/seg_{self._count:04d}.wav",
                duration_s=10.0,
                sample_rate_hz=sample_rate_hz,
                raw_size_bytes=1,
                analysis_state=analysis_state or {},
                deleted_at=datetime.now(UTC) if deleted else None,
                deletion_reason="retention" if deleted else None,
            )
            session.add(recording)
            await session.commit()
            return recording.id

    async def state(self, recording_id: uuid.UUID) -> dict[str, Any]:
        """Return the ``analysis_state`` of a recording as stored."""
        async with get_session() as session:
            result = await session.execute(
                select(Recording.analysis_state).where(Recording.id == recording_id)
            )
            return dict(result.scalar_one())


@pytest.fixture
def station() -> Station:
    """Helper to seed microphones and recordings."""
    return Station()
