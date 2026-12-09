"""Rows for the API's integration tests, written as the services write them.

Detections go through ``silvasonic.core.database.rollups.store_detections``,
the one write path every analyzer uses, so the hourly rollups the statistics
read are real.
"""

import itertools
import uuid
import wave
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from silvasonic.api.auth_crypto import generate_api_token
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.core.database.models import (
    ApiToken,
    Detection,
    Microphone,
    MicrophoneProfile,
    Module,
    Recording,
    SettingsSection,
    Species,
    Upload,
    User,
)
from silvasonic.core.database.rollups import store_detections
from silvasonic.core.heartbeat import HeartbeatPayload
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

    async def bearer_headers(
        self, role: str = "admin", *, username: str | None = None
    ) -> dict[str, str]:
        """Insert a user and Bearer API token for integration tests; return ``Authorization``."""
        user_id = uuid7()
        name = username or f"test-{role}-{next(_serial)}"
        raw_token, prefix, token_hash = generate_api_token()
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            session.add(
                User(
                    id=user_id,
                    username=name,
                    password_hash="test-fixture-not-a-login-hash",
                    active=True,
                    role=role,
                )
            )
            await session.flush()
            session.add(
                ApiToken(
                    id=uuid7(),
                    name=f"test-token-{name}",
                    token_hash=token_hash,
                    token_prefix=prefix,
                    owner_type="user",
                    user_id=user_id,
                    role=role,
                )
            )
            await session.commit()
        return {"Authorization": f"Bearer {raw_token}"}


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
    """A built-in microphone profile row, stored as the Controller's seeder stores it.

    ``slug``, ``name`` and ``description`` are columns; ``config`` holds only
    the sections.
    """
    config = {
        "audio": {"sample_rate_hz": 384000, "channels": 1, "sample_format": "S16LE", **audio},
        "stream": {"segment_duration_s": 10},
    }
    return MicrophoneProfile(
        slug=slug,
        name="UltraMic 384K EVO",
        description="A built-in profile",
        config=config,
        built_in=True,
    )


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


@dataclass
class StaticStatus:
    """A status source whose heartbeats the test sets (``StatusSource``)."""

    beats: list[HeartbeatPayload]
    available: bool = True

    async def read(self) -> Heartbeats:
        """The heartbeats set by the test."""
        if not self.available:
            return Heartbeats.unavailable()
        return Heartbeats(True, {beat.instance_id: beat for beat in self.beats})

    async def close(self) -> None:
        """Nothing to close."""


def heartbeat(
    service: str,
    instance_id: str | None = None,
    *,
    status: str = "ok",
    components: dict[str, Any] | None = None,
    at: datetime | None = None,
    **meta: Any,
) -> HeartbeatPayload:
    """A heartbeat as ``silvasonic.core.heartbeat`` publishes it."""
    return HeartbeatPayload(
        service=service,
        instance_id=instance_id or service,
        timestamp=(at or datetime.now(UTC)).timestamp(),
        health={"status": status, "live": True, "components": components or {}},
        activity="idle",
        meta={"resources": {}, **meta},
    )


def recorder_heartbeat(mic: Microphone, **recording: Any) -> HeartbeatPayload:
    """The heartbeat of the Recorder of ``mic``: recording, unless told otherwise."""
    values: dict[str, Any] = {
        "active": True,
        "segments_promoted": 42,
        "watchdog_restarts": 0,
        "watchdog_max_restarts": 5,
        "watchdog_giving_up": False,
        "watchdog_last_failure": None,
        "clock_synchronized": True,
        **recording,
    }
    return heartbeat("recorder", mic.hardware_id, recording=values)


def write_wav(path: Path, seconds: float = 0.1, rate: int = 48_000) -> bytes:
    """Write a short 16-bit mono WAV file, as a service would, and return its bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"\x00\x01" * int(seconds * rate))
    return path.read_bytes()


def upload(rec: Recording, at: datetime, *, success: bool = True, **values: Any) -> Upload:
    """One upload attempt of ``rec``, as the Upload Worker records it."""
    return Upload(
        id=uuid7(),
        recording_id=rec.id,
        attempted_at=at,
        filename=f"{rec.id}.flac",
        remote_path=values.pop("remote_path", f"silvasonic/garten/{rec.id}.flac"),
        size_bytes=values.pop("size_bytes", 3_000_000),
        success=success,
        error_message=values.pop("error_message", None if success else "connection refused"),
    )
