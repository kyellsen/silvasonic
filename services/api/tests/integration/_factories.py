"""Rows for the API's integration tests, written as the services write them.

Detections go through ``silvasonic.core.database.rollups.store_detections``,
the one write path every analyzer uses, so the hourly rollups the statistics
read are real.
"""

import itertools
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from silvasonic.core.database.models import (
    Detection,
    Microphone,
    MicrophoneProfile,
    Module,
    Recording,
    SettingsSection,
    Species,
)
from silvasonic.core.database.rollups import store_detections
from silvasonic.core.ids import uuid7
from silvasonic.test_utils.analysis_models import TEST_LABEL_SET, TEST_MODEL_ID, add_test_model
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

#: A Monday in November: whole UTC hours, no daylight-saving switch nearby.
T0 = datetime(2026, 11, 9, 6, tzinfo=UTC)

_serial = itertools.count(1)


@dataclass
class Station:
    """Writes rows into the test's station database."""

    engine: AsyncEngine

    async def add(self, *rows: Any) -> None:
        """Insert ``rows`` in one transaction; the test model is there for them."""
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            await add_test_model(session)
            session.add_all(rows)
            await session.commit()

    async def detect(self, *detections: Detection) -> None:
        """Insert detections and count them in the rollups, as an analyzer does."""
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            await add_test_model(session)
            await store_detections(session, list(detections))
            await session.commit()

    async def identity(self, **values: Any) -> uuid.UUID:
        """Write the ``station`` settings section the Controller seeds."""
        station_id = uuid7()
        value = {"id": str(station_id), "name": "Garten Nord", **values}
        await self.add(SettingsSection(section="station", value=value))
        return station_id

    async def modules(self, **enabled: bool) -> None:
        """Write ``modules`` rows, e.g. ``birdnet=True``."""
        await self.add(*(Module(id=name, enabled=on) for name, on in enabled.items()))


def microphone(**values: Any) -> Microphone:
    """A microphone row with distinct identifiers."""
    number = next(_serial)
    defaults: dict[str, Any] = {
        "id": uuid7(),
        "hardware_id": f"0869-0389-{number:012d}",
        "name": f"Mic {number}",
        "serial_number": f"SN{number:06d}",
        "model": "UltraMic 384K EVO",
        "connection_state": "connected",
        "enrollment_state": "enrolled",
        "enabled": True,
        "first_seen_at": T0 - timedelta(days=1),
        "last_seen_at": T0,
        "hardware": {"usb_vendor_id": "0869", "alsa_name": "UltraMic384K"},
    }
    return Microphone(**{**defaults, **values})


def profile(slug: str = "ultramic_384_evo", **audio: Any) -> MicrophoneProfile:
    """A built-in microphone profile row."""
    config = {
        "slug": slug,
        "name": "UltraMic 384K EVO",
        "audio": {"sample_rate_hz": 384000, "channels": 1, "sample_format": "S16LE", **audio},
        "stream": {"segment_duration_s": 10},
    }
    return MicrophoneProfile(slug=slug, name=config["name"], config=config, built_in=True)


def recording(mic: Microphone, started_at: datetime = T0, **values: Any) -> Recording:
    """A 10-second recording of ``mic`` with both streams."""
    rid = values.pop("id", uuid7())
    defaults: dict[str, Any] = {
        "id": rid,
        "started_at": started_at,
        "microphone_id": mic.id,
        "raw_path": f"{mic.hardware_id}/data/raw/{rid}.wav",
        "processed_path": f"{mic.hardware_id}/data/processed/{rid}.wav",
        "duration_s": 10.0,
        "sample_rate_hz": 384000,
        "channels": 1,
        "raw_size_bytes": 7_680_044,
        "processed_size_bytes": 960_044,
        "analysis_state": {},
        "clock_synced": True,
    }
    return Recording(**{**defaults, **values})


def species(
    scientific_name: str,
    common_names: dict[str, str],
    *,
    analyzer: str = "birdnet",
    **values: Any,
) -> Species:
    """A species row whose id is the slug of its scientific name."""
    slug = scientific_name.lower().replace(" ", "-")
    return Species(
        id=slug,
        analyzer=analyzer,
        label_set=values.pop("label_set", TEST_LABEL_SET),
        label=f"{scientific_name}_{common_names.get('en', slug)}",
        scientific_name=scientific_name,
        common_names=common_names,
        descriptions=values.pop("descriptions", {}),
        description_sources=values.pop("description_sources", {}),
        category=values.pop("category", "bird"),
        **values,
    )


def detection(
    rec: Recording,
    sp: Species | None,
    offset_s: float = 0.0,
    confidence: float = 0.8,
    **values: Any,
) -> Detection:
    """A 3-second detection in ``rec``, ``offset_s`` after its start."""
    started_at = rec.started_at + timedelta(seconds=offset_s)
    return Detection(
        id=values.pop("id", uuid7()),
        recording_id=rec.id,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=3),
        analyzer=values.pop("analyzer", sp.analyzer if sp is not None else "birdnet"),
        model_id=values.pop("model_id", TEST_MODEL_ID),
        confidence=confidence,
        label=sp.label if sp is not None else "Unknown_unknown",
        species_id=sp.id if sp is not None else None,
        details=values.pop("details", {"sensitivity": 1.0}),
        **values,
    )
