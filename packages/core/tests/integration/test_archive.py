"""What the archive's budget counts as used, read from a real database (ADR-0040 §2.4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from silvasonic.core.archive import archived_bytes
from silvasonic.core.database.schema import migrate
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.test_utils.schema import connect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

START = datetime(2026, 12, 1, tzinfo=UTC)
END = datetime(2026, 12, 31, tzinfo=UTC)
TICK = timedelta(microseconds=1)


@pytest.mark.integration
async def test_archived_bytes_counts_successes_from_start_up_to_end(tmp_path: Path) -> None:
    """A failed upload does not count, nor one on ``end`` or before ``start``."""
    path = tmp_path / "silvasonic.db"
    connection = connect(path)  # foreign keys off: the uploads need no recording here
    migrate(connection)
    connection.executemany(
        "INSERT INTO uploads (recording_id, attempted_at, filename, size_bytes, success) "
        "VALUES ('019ad5c0000070008000000000000001', ?, 'seg.flac', ?, ?)",
        [
            (to_epoch_us(START - TICK), 1, 1),  # before the period
            (to_epoch_us(START), 10, 1),  # on its start: counts
            (to_epoch_us(START + timedelta(days=3)), 100, 0),  # failed
            (to_epoch_us(END - TICK), 1000, 1),  # last microsecond: counts
            (to_epoch_us(END), 10000, 1),  # on its end: the next period's
        ],
    )
    connection.close()

    engine = create_station_engine(path)
    try:
        async with async_sessionmaker(engine, class_=AsyncSession)() as session:
            assert await archived_bytes(session, START, END) == 1010
            assert await archived_bytes(session, END, END + timedelta(days=1)) == 10000
    finally:
        await engine.dispose()
