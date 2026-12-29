"""Integration tests: Collector against the real Station API and a seeded database.

Reproduces the Station API's 422 paths on ``GET /api/v1/stats/detections/timeline``
with the exact query ``Collector`` issues:
1. Two models of one analyzer in the 7-day rollup window (``refuse_mixed_models``).
2. A station in a non-whole-hour time zone (+05:30) and ``now`` carrying microseconds
   (``hour_aligned("from", ...)``).
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.models import (
    Detection,
    Microphone,
    Recording,
    SettingsSection,
    Species,
)
from silvasonic.core.database.rollups import store_detections
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo
from silvasonic.fleet_agent.collect import Collector
from silvasonic.test_utils.analysis_models import TEST_LABEL_SET, add_test_model, other_test_model
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.testing import capture_logs

#: Report time matching the observed incident window (2026-12-18 11:42 UTC).
NOW = datetime(2026, 12, 18, 11, 42, 15, 654321, tzinfo=UTC)


@dataclass
class _EmptyStatus:
    """Status source reporting no live heartbeats."""

    async def read(self) -> Heartbeats:
        return Heartbeats(True, {})

    async def close(self) -> None:
        pass


@dataclass
class _SeededStation:
    """Writes rows into the test's station database the same way the analyzers do."""

    engine: AsyncEngine

    async def identity(self, *, timezone: str = "UTC") -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            session.add(
                SettingsSection(
                    section="station",
                    value={"id": str(uuid7()), "name": "Test Station", "timezone": timezone},
                )
            )
            await session.commit()

    async def register_model(self, info: AnalysisModelInfo) -> str:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            model_id = await add_test_model(session, info)
            await session.commit()
        return model_id

    async def add(self, *rows: Any) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            session.add_all(rows)
            await session.commit()

    async def detect(self, *detections: Detection) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            await store_detections(session, list(detections))
            await session.commit()


def _microphone() -> Microphone:
    return Microphone(
        id=uuid7(),
        hardware_id="0869-0389-000000000001",
        name="Mic 1",
        serial_number="SN000001",
        model="UltraMic 384K EVO",
        connection_state="connected",
        enrollment_state="enrolled",
        enabled=True,
        first_seen_at=NOW - timedelta(days=10),
        last_seen_at=NOW,
        hardware={"usb_vendor_id": "0869", "alsa_name": "UltraMic384K"},
    )


def _species(scientific_name: str, common_name: str, *, analyzer: str = "birdnet") -> Species:
    slug = scientific_name.lower().replace(" ", "-")
    return Species(
        id=slug,
        analyzer=analyzer,
        label_set=TEST_LABEL_SET,
        label=f"{scientific_name}_{common_name}",
        scientific_name=scientific_name,
        common_names={"en": common_name},
        descriptions={},
        description_sources={},
        category="bat" if analyzer == "bats" else "bird",
    )


def _recording(mic: Microphone, started_at: datetime) -> Recording:
    rid = uuid7()
    return Recording(
        id=rid,
        started_at=started_at,
        microphone_id=mic.id,
        raw_path=f"{mic.hardware_id}/data/raw/{rid}.wav",
        processed_path=f"{mic.hardware_id}/data/processed/{rid}.wav",
        duration_s=10.0,
        sample_rate_hz=48_000,
        channels=1,
        raw_size_bytes=1000,
        processed_size_bytes=500,
        analysis_state={},
        clock_synced=True,
    )


def _detection(
    rec: Recording,
    sp: Species,
    *,
    model_id: str,
    offset_s: float = 1.0,
    analyzer: str | None = None,
) -> Detection:
    started_at = rec.started_at + timedelta(seconds=offset_s)
    return Detection(
        id=uuid7(),
        recording_id=rec.id,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=3),
        analyzer=analyzer or sp.analyzer,
        model_id=model_id,
        confidence=0.85,
        label=sp.label,
        species_id=sp.id,
        details={"sensitivity": 1.0},
    )


@pytest.fixture
async def seeded(tmp_path: Path) -> AsyncIterator[tuple[_SeededStation, httpx.AsyncClient]]:
    """A real Station API over a seeded SQLite database, accessed through ASGI."""
    db_path = tmp_path / "silvasonic.db"
    workspace = tmp_path / "workspace"
    for name in ("recorder", "birdnet"):
        (workspace / name).mkdir(parents=True)

    writer = create_station_engine(db_path)
    reader = create_station_engine(db_path, read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
        API_ANALYSIS_REFRESH_S=0,
    )
    app = create_app(settings, engine=reader, status_source=_EmptyStatus())
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as client:
            yield _SeededStation(writer), client
    finally:
        await reader.dispose()
        await writer.dispose()


@pytest.mark.integration
class TestCollectorAgainstRealStationApi:
    """End-to-end Collector reads against the real Station API timeline endpoint."""

    async def test_timeline_succeeds_after_model_switch_in_window(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """Two BirdNET models in the 7-day window: API refuses unfiltered, agent sends active."""
        station, client = seeded
        await station.identity(timezone="UTC")
        old_model = await station.register_model(
            other_test_model("2.4").model_copy(
                update={"name": "BirdNET", "weights_sha256": "a" * 64}
            )
        )
        new_model = await station.register_model(
            other_test_model("3.0").model_copy(
                update={"name": "BirdNET Global 12K", "weights_sha256": "b" * 64}
            )
        )
        bats_model = await station.register_model(
            other_test_model("0.21").model_copy(
                update={"analyzer": "bats", "name": "BSG-BAT", "weights_sha256": "c" * 64}
            )
        )

        mic = _microphone()
        blackbird = _species("Turdus merula", "Common Blackbird")
        robin = _species("Erithacus rubecula", "European Robin")
        pipistrelle = _species("Pipistrellus pipistrellus", "Common Pipistrelle", analyzer="bats")
        await station.add(mic, blackbird, robin, pipistrelle)

        # The earlier model ran until 2026-12-17 20:00 UTC; BirdNET+ 3.0 took over at 21:00 UTC.
        rec_old_day = _recording(mic, datetime(2026, 12, 16, 10, 0, tzinfo=UTC))
        rec_switch_old = _recording(mic, datetime(2026, 12, 17, 20, 0, tzinfo=UTC))
        rec_switch_new = _recording(mic, datetime(2026, 12, 17, 21, 0, tzinfo=UTC))
        rec_today_new = _recording(mic, datetime(2026, 12, 18, 9, 0, tzinfo=UTC))
        # Bats outside the 7-day window (until 12-10), as on the observed station.
        rec_bats = _recording(mic, datetime(2026, 12, 10, 22, 0, tzinfo=UTC))
        await station.add(rec_old_day, rec_switch_old, rec_switch_new, rec_today_new, rec_bats)

        await station.detect(
            _detection(rec_old_day, blackbird, model_id=old_model, offset_s=1.0),
            _detection(rec_old_day, robin, model_id=old_model, offset_s=5.0),
            _detection(rec_switch_old, blackbird, model_id=old_model, offset_s=1.0),
            _detection(rec_switch_new, blackbird, model_id=new_model, offset_s=1.0),
            _detection(rec_today_new, blackbird, model_id=new_model, offset_s=1.0),
            _detection(rec_today_new, robin, model_id=new_model, offset_s=5.0),
            _detection(rec_bats, pipistrelle, model_id=bats_model, offset_s=1.0, analyzer="bats"),
        )

        # The Station API itself MUST still refuse the unfiltered mixed-model request.
        unfiltered = await client.get(
            "/api/v1/stats/detections/timeline",
            params={"bucket": "day", "from": "2026-12-11T00:00:00Z"},
        )
        assert unfiltered.status_code == 422
        assert unfiltered.json()["errors"][0]["pointer"] == "model_id"
        assert unfiltered.json()["errors"][0]["code"] == "not_supported"

        parts = await Collector(client).collect(NOW)

        assert parts is not None
        timeline = parts["detection_timeline"]
        assert timeline is not None
        assert timeline["bucket"] == "day"
        assert timeline["timezone"] == "UTC"
        # Only the active model's (new_model) daily counts — never summed with old_model.
        assert timeline["items"] == [
            {
                "start": "2026-12-17T00:00:00Z",
                "detection_count": 1,
                "species_count": 1,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    }
                ],
            },
            {
                "start": "2026-12-18T00:00:00Z",
                "detection_count": 2,
                "species_count": 2,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 2,
                        "species_count": 2,
                    }
                ],
            },
        ]

    async def test_timeline_selects_most_recently_active_model_on_fallback(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """When a station falls back to an alphabetically earlier model, that model is sent."""
        station, client = seeded
        await station.identity(timezone="UTC")
        earlier_alpha = await station.register_model(
            other_test_model("2.4").model_copy(
                update={"name": "BirdNET", "weights_sha256": "d" * 64}
            )
        )
        later_alpha = await station.register_model(
            other_test_model("3.0").model_copy(
                update={"name": "BirdNET Global 12K", "weights_sha256": "e" * 64}
            )
        )
        assert earlier_alpha < later_alpha

        mic = _microphone()
        blackbird = _species("Turdus merula", "Common Blackbird")
        await station.add(mic, blackbird)

        # later_alpha ran two days ago; station fell back to earlier_alpha today.
        rec_earlier = _recording(mic, datetime(2026, 12, 16, 8, 0, tzinfo=UTC))
        rec_latest = _recording(mic, datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
        await station.add(rec_earlier, rec_latest)
        await station.detect(
            _detection(rec_earlier, blackbird, model_id=later_alpha, offset_s=1.0),
            _detection(rec_latest, blackbird, model_id=earlier_alpha, offset_s=1.0),
            _detection(rec_latest, blackbird, model_id=earlier_alpha, offset_s=5.0),
        )

        parts = await Collector(client).collect(NOW)

        assert parts is not None
        timeline = parts["detection_timeline"]
        assert timeline is not None
        assert timeline["items"] == [
            {
                "start": "2026-12-18T00:00:00Z",
                "detection_count": 2,
                "species_count": 1,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 2,
                        "species_count": 1,
                    }
                ],
            },
        ]

    async def test_half_hour_timezones_ceil_from_for_hour_alignment_and_log_local_hour_422(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """+05:30 passes ``hour_aligned('from')`` on empty rollups; rows hit ``local_hour`` 422."""
        station, client = seeded
        await station.identity(timezone="Asia/Kolkata")

        # On an empty database, local_hour does not run: only hour_aligned("from") is exercised.
        empty_parts = await Collector(client).collect(NOW)
        assert empty_parts is not None
        assert empty_parts["detection_timeline"] == {
            "bucket": "day",
            "timezone": "Asia/Kolkata",
            "items": [],
        }

        # Once rollups exist, the Station API refuses non-whole-hour zones at local_hour
        # (pointer="timezone", not pointer="from"); out of scope for fa1, logged once per cycle.
        model_id = await station.register_model(
            other_test_model("3.0").model_copy(
                update={"name": "BirdNET Global 12K", "weights_sha256": "2" * 64}
            )
        )
        mic = _microphone()
        blackbird = _species("Turdus merula", "Common Blackbird")
        rec = _recording(mic, datetime(2026, 12, 18, 9, 0, tzinfo=UTC))
        await station.add(mic, blackbird)
        await station.add(rec)
        await station.detect(_detection(rec, blackbird, model_id=model_id))

        direct = await client.get(
            "/api/v1/stats/detections/timeline",
            params={"bucket": "day", "from": "2026-12-10T19:00:00Z"},
        )
        assert direct.status_code == 422
        assert direct.json()["errors"][0]["pointer"] == "timezone"

        with capture_logs() as logs:
            populated_parts = await Collector(client).collect(NOW)
        assert populated_parts is not None
        assert populated_parts["detection_timeline"] is None
        failures = [e for e in logs if e["event"] == "fleet_agent.read_failed"]
        assert len(failures) == 1
        assert failures[0]["status"] == 422
        assert "Asia/Kolkata" in failures[0]["detail"]

    async def test_negative_half_hour_timezone_ceils_from_on_empty_rollups(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """A -03:30 station (America/St_Johns) passes ``hour_aligned('from')`` on empty rollups."""
        station, client = seeded
        await station.identity(timezone="America/St_Johns")

        parts = await Collector(client).collect(NOW)

        assert parts is not None
        assert parts["detection_timeline"] == {
            "bucket": "day",
            "timezone": "America/St_Johns",
            "items": [],
        }

    async def test_bats_in_window_survive_birdnet_switch(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """A second analyzer inside the window stays present when BirdNET's model changed."""
        station, client = seeded
        await station.identity(timezone="UTC")
        old_birdnet = await station.register_model(
            other_test_model("2.4").model_copy(
                update={"name": "BirdNET", "weights_sha256": "3" * 64}
            )
        )
        new_birdnet = await station.register_model(
            other_test_model("3.0").model_copy(
                update={"name": "BirdNET Global 12K", "weights_sha256": "4" * 64}
            )
        )
        bats_model = await station.register_model(
            other_test_model("0.21").model_copy(
                update={"analyzer": "bats", "name": "BSG-BAT", "weights_sha256": "5" * 64}
            )
        )

        mic = _microphone()
        blackbird = _species("Turdus merula", "Common Blackbird")
        pipistrelle = _species("Pipistrellus pipistrellus", "Common Pipistrelle", analyzer="bats")
        await station.add(mic, blackbird, pipistrelle)

        rec_old = _recording(mic, datetime(2026, 12, 16, 10, 0, tzinfo=UTC))
        rec_old_same_day = _recording(mic, datetime(2026, 12, 18, 8, 0, tzinfo=UTC))
        rec_new = _recording(mic, datetime(2026, 12, 18, 9, 0, tzinfo=UTC))
        rec_bat_only = _recording(mic, datetime(2026, 12, 15, 22, 0, tzinfo=UTC))
        rec_bat_shared_day = _recording(mic, datetime(2026, 12, 18, 2, 0, tzinfo=UTC))
        await station.add(rec_old, rec_old_same_day, rec_new, rec_bat_only, rec_bat_shared_day)
        await station.detect(
            _detection(rec_old, blackbird, model_id=old_birdnet, offset_s=1.0),
            _detection(rec_old_same_day, blackbird, model_id=old_birdnet, offset_s=1.0),
            _detection(rec_new, blackbird, model_id=new_birdnet, offset_s=1.0),
            _detection(rec_bat_only, pipistrelle, model_id=bats_model, analyzer="bats"),
            _detection(rec_bat_shared_day, pipistrelle, model_id=bats_model, analyzer="bats"),
        )

        parts = await Collector(client).collect(NOW)

        assert parts is not None
        timeline = parts["detection_timeline"]
        assert timeline is not None
        # 12-15 bat-only day is present; 12-16 old BirdNET is excluded;
        # 12-18 combines active BirdNET (1) + bats (1) without summing old BirdNET.
        assert timeline["items"] == [
            {
                "start": "2026-12-15T00:00:00Z",
                "detection_count": 1,
                "species_count": 1,
                "categories": [
                    {
                        "category": "bat",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    }
                ],
            },
            {
                "start": "2026-12-18T00:00:00Z",
                "detection_count": 2,
                "species_count": 2,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    },
                    {
                        "category": "bat",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    },
                ],
            },
        ]

    async def test_two_analyzers_both_switching_models_in_window(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """If both BirdNET and bats switched models in the window, each keeps its active model."""
        station, client = seeded
        await station.identity(timezone="UTC")
        bird_old = await station.register_model(
            other_test_model("2.4").model_copy(
                update={"name": "BirdNET", "weights_sha256": "6" * 64}
            )
        )
        bird_new = await station.register_model(
            other_test_model("3.0").model_copy(
                update={"name": "BirdNET Global 12K", "weights_sha256": "7" * 64}
            )
        )
        bat_old = await station.register_model(
            other_test_model("0.20").model_copy(
                update={"analyzer": "bats", "name": "BSG-BAT", "weights_sha256": "8" * 64}
            )
        )
        bat_new = await station.register_model(
            other_test_model("0.21").model_copy(
                update={"analyzer": "bats", "name": "BSG-BAT", "weights_sha256": "9" * 64}
            )
        )

        mic = _microphone()
        blackbird = _species("Turdus merula", "Common Blackbird")
        pipistrelle = _species("Pipistrellus pipistrellus", "Common Pipistrelle", analyzer="bats")
        await station.add(mic, blackbird, pipistrelle)

        r_b_old = _recording(mic, datetime(2026, 12, 14, 10, 0, tzinfo=UTC))
        r_b_new = _recording(mic, datetime(2026, 12, 18, 9, 0, tzinfo=UTC))
        r_bat_old = _recording(mic, datetime(2026, 12, 13, 22, 0, tzinfo=UTC))
        r_bat_new = _recording(mic, datetime(2026, 12, 17, 22, 0, tzinfo=UTC))
        await station.add(r_b_old, r_b_new, r_bat_old, r_bat_new)
        await station.detect(
            _detection(r_b_old, blackbird, model_id=bird_old),
            _detection(r_b_new, blackbird, model_id=bird_new),
            _detection(r_bat_old, pipistrelle, model_id=bat_old, analyzer="bats"),
            _detection(r_bat_new, pipistrelle, model_id=bat_new, analyzer="bats"),
        )

        parts = await Collector(client).collect(NOW)

        assert parts is not None
        timeline = parts["detection_timeline"]
        assert timeline is not None
        assert timeline["items"] == [
            {
                "start": "2026-12-17T00:00:00Z",
                "detection_count": 1,
                "species_count": 1,
                "categories": [
                    {
                        "category": "bat",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    }
                ],
            },
            {
                "start": "2026-12-18T00:00:00Z",
                "detection_count": 1,
                "species_count": 1,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    }
                ],
            },
        ]

    async def test_timeline_breaks_same_hour_tie_using_latest_detection(
        self, seeded: tuple[_SeededStation, httpx.AsyncClient]
    ) -> None:
        """When two models both ran in the latest UTC hour, the newest detection breaks the tie."""
        station, client = seeded
        await station.identity(timezone="UTC")
        old_model = await station.register_model(
            other_test_model("2.4").model_copy(
                update={"name": "BirdNET", "weights_sha256": "f" * 64}
            )
        )
        new_model = await station.register_model(
            other_test_model("3.0").model_copy(
                update={"name": "BirdNET Global 12K", "weights_sha256": "1" * 64}
            )
        )

        mic = _microphone()
        blackbird = _species("Turdus merula", "Common Blackbird")
        robin = _species("Erithacus rubecula", "European Robin")
        await station.add(mic, blackbird, robin)

        # Both models ran in the same hour (11:00 UTC); new_model ran later in that hour.
        rec_early = _recording(mic, datetime(2026, 12, 18, 11, 5, tzinfo=UTC))
        rec_late = _recording(mic, datetime(2026, 12, 18, 11, 25, tzinfo=UTC))
        await station.add(rec_early, rec_late)
        await station.detect(
            _detection(rec_early, blackbird, model_id=old_model, offset_s=1.0),
            _detection(rec_early, robin, model_id=old_model, offset_s=5.0),
            _detection(rec_late, blackbird, model_id=new_model, offset_s=1.0),
        )

        parts = await Collector(client).collect(NOW)

        assert parts is not None
        timeline = parts["detection_timeline"]
        assert timeline is not None
        assert timeline["items"] == [
            {
                "start": "2026-12-18T00:00:00Z",
                "detection_count": 1,
                "species_count": 1,
                "categories": [
                    {
                        "category": "bird",
                        "record_type": "species",
                        "detection_count": 1,
                        "species_count": 1,
                    }
                ],
            },
        ]
