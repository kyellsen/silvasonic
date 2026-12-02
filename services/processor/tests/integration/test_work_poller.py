"""Integration tests for the upload work poller (bug hunt P-02).

- an attempt that never reached the remote does not count against the recording
- three failures at the recording hold it back, but only for the cool-down
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.session import create_station_engine
from silvasonic.processor.modules.audit_logger import log_upload_attempt
from silvasonic.processor.modules.work_poller import RETRY_COOLDOWN, find_pending_uploads
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = [pytest.mark.integration]

Factory = async_sessionmaker[Any]


@pytest.fixture
async def factory(station_db: Path) -> AsyncIterator[Factory]:
    """A station with one microphone and one recording not yet uploaded."""
    engine = create_station_engine(station_db)
    factory: Factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO microphones (hardware_id, name, serial_number, model, hardware, "
                "workspace_name) VALUES ('up-mic', 'm', 'sn-up', 'm', '{}', 'up-mic')"
            )
        )
        await session.execute(
            text(
                "INSERT INTO recordings (started_at, microphone_id, raw_path, duration_s, "
                "sample_rate_hz, raw_size_bytes) SELECT 0, id, 'up-mic/data/raw/a.wav', 10.0, "
                "48000, 960044 FROM microphones WHERE hardware_id = 'up-mic'"
            )
        )
        await session.commit()
    yield factory
    await engine.dispose()


async def _recording_id(factory: Factory) -> uuid.UUID:
    async with factory() as session:
        row = await session.execute(text("SELECT id FROM recordings"))
        return uuid.UUID(row.scalar_one())


async def _fail(
    factory: Factory, *, connection: bool, times: int, at: datetime | None = None
) -> None:
    """Record ``times`` failed attempts, optionally all at ``at``."""
    recording_id = await _recording_id(factory)
    async with factory() as session:
        for _ in range(times):
            await log_upload_attempt(
                session,
                recording_id,
                "a.flac",
                "remote/a.flac",
                100,
                False,
                "dial tcp: i/o timeout" if connection else "403 Forbidden",
                1.0,
                connection_error=connection,
            )
        await session.commit()
        if at is not None:
            await session.execute(
                text("UPDATE uploads SET attempted_at = :at"), {"at": int(at.timestamp() * 1e6)}
            )
            await session.commit()


async def _pending(factory: Factory, now: datetime | None = None) -> int:
    async with factory() as session:
        return len(await find_pending_uploads(session, Path("/data/recorder"), now=now))


class TestUploadRetries:
    """Who gets another attempt, and when."""

    async def test_connection_failures_do_not_count(self, factory: Factory) -> None:
        """Ten attempts while the network is down: the recording stays pending."""
        await _fail(factory, connection=True, times=10)

        assert await _pending(factory) == 1
        async with factory() as session:
            kinds = await session.execute(text("SELECT error_message FROM uploads"))
            assert {json.loads(row[0])["kind"] for row in kinds} == {"connection"}

    async def test_three_failures_hold_the_recording_back(self, factory: Factory) -> None:
        """Three failures at the recording itself: held back for now."""
        await _fail(factory, connection=False, times=3)

        assert await _pending(factory) == 0

    async def test_held_back_recording_is_tried_again_after_the_cool_down(
        self, factory: Factory
    ) -> None:
        """Once the cool-down has passed since the last failure, it is pending again."""
        failed_at = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
        await _fail(factory, connection=False, times=3, at=failed_at)

        assert await _pending(factory, now=failed_at + RETRY_COOLDOWN - timedelta(minutes=1)) == 0
        assert await _pending(factory, now=failed_at + RETRY_COOLDOWN) == 1
