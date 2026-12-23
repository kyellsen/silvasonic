"""Turn the filler of a stand-in station into finished recordings with rows in its database.

Runs in the guest with the station's own interpreter, as the station's user. The files keep
their extents: a rename moves none. With them the thinning before the shrink (ADR-0044 §5.6)
finds behind the new end what it finds on a station: recordings the Janitor may remove.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

DATA_ROOT = Path("/var/lib/silvasonic")
WORKSPACE = "standin-mic"
FIRST_SEGMENT = datetime(2026, 11, 1, tzinfo=UTC)
SEGMENT_S = 60


def segment_name(index: int) -> str:
    """Name segment *index* as the Recorder names one (ADR-0011)."""
    start = FIRST_SEGMENT + timedelta(seconds=SEGMENT_S * index)
    return f"{start:%Y-%m-%dT%H-%M-%SZ}_{SEGMENT_S}s_{index:08x}_{index:08d}.wav"


async def register(data_root: Path = DATA_ROOT) -> int:
    """Move every filler chunk into one microphone's workspace and register it."""
    from silvasonic.core.database.models.recordings import Recording
    from silvasonic.core.database.models.system import Microphone
    from silvasonic.core.database.session import create_station_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker

    raw = data_root / "recorder" / WORKSPACE / "data" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    chunks = sorted((data_root / "vm-fill").glob("chunk-*.bin"))
    engine = create_station_engine(data_root / "database" / "silvasonic.db")
    try:
        async with async_sessionmaker(engine)() as session:
            microphone = Microphone(
                hardware_id="standin",
                name="Stand-in",
                serial_number="standin",
                model="Stand-in",
                workspace_name=WORKSPACE,
            )
            session.add(microphone)
            await session.flush()
            for index, chunk in enumerate(chunks):
                segment = raw / segment_name(index)
                size = chunk.stat().st_size
                chunk.rename(segment)
                session.add(
                    Recording(
                        started_at=FIRST_SEGMENT + timedelta(seconds=SEGMENT_S * index),
                        microphone_id=microphone.id,
                        raw_path=segment.relative_to(data_root / "recorder").as_posix(),
                        duration_s=float(SEGMENT_S),
                        sample_rate_hz=48000,
                        raw_size_bytes=size,
                    )
                )
            await session.commit()
    finally:
        await engine.dispose()
    return len(chunks)


if __name__ == "__main__":
    print(f"registered {asyncio.run(register())}")
