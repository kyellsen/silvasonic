"""Integration tests: the bat worker from claim to stored detection.

A real station database and real 384 kHz files; only the model is a fake
(``FakeClassifier``), and no Redis: ``run()`` is called without the service's
setup, as the BirdNET tests do.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import soundfile as sf
from silvasonic.analysis import worker as worker_module
from silvasonic.bats import service as service_module
from silvasonic.bats.service import BatsService
from silvasonic.bats.species import register_species
from silvasonic.core.database.analysis_models import model_row
from silvasonic.core.database.models.analysis import AnalysisModel
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import SettingsSection
from silvasonic.core.database.pull import claim_attempt, claim_next
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.analysis import CLAIM_LEASE, AnalysisClaim, AnalysisState
from silvasonic.core.schemas.bats import BatsAnalysisState, BatsDetectionDetails, BatsSettings
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from structlog.testing import CapturingLogger

PIPISTRELLE = "Pipistrellus pipistrellus"
NOCTULE = "Nyctalus noctula"


def _service(tmp_path: Path, model: Any, instance: str = "bats") -> BatsService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": instance,
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "bats"),
            "SILVASONIC_RECORDINGS_DIR": str(tmp_path / "recorder"),
            "SILVASONIC_POLLING_INTERVAL_S": "0.02",
            "SILVASONIC_DB_RETRY_INTERVAL_S": "0.02",
        },
    ):
        return BatsService(model=model)


async def _run_until(
    services: list[BatsService], done: Callable[[], Awaitable[bool]], timeout_s: float = 20.0
) -> None:
    """Run the workers until ``done`` holds, then shut them down."""
    tasks = [asyncio.create_task(service.run()) for service in services]
    deadline = time.monotonic() + timeout_s
    try:
        while not await done():
            if time.monotonic() > deadline:
                raise AssertionError("the worker did not finish in time")
            for task in tasks:
                if task.done():
                    task.result()  # surface a crash instead of waiting for the timeout
            await asyncio.sleep(0.05)
    finally:
        for service in services:
            service._shutdown_event.set()
        await asyncio.gather(*tasks)


async def _pending() -> int:
    """Recordings on disk without a finished ``bats`` entry."""
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Recording.analysis_state).where(Recording.deleted_at.is_(None))
            )
        ).scalars()
        return sum(1 for state in rows if state.get("bats", {}).get("state") in (None, "running"))


async def _all_handled() -> bool:
    return await _pending() == 0


async def _expire_claim(recording_id: uuid.UUID) -> None:
    """Age the recording's ``bats`` claim past the lease."""
    async with get_session() as session:
        row = await session.get(Recording, recording_id)
        assert row is not None
        entry = dict(row.analysis_state["bats"])
        stale = datetime.now(UTC) - CLAIM_LEASE - timedelta(minutes=1)
        entry["claimed_at"] = AnalysisClaim.timestamp(stale)
        row.analysis_state = {**row.analysis_state, "bats": entry}
        await session.commit()


async def _detections() -> list[Detection]:
    async with get_session() as session:
        rows = await session.execute(select(Detection).order_by(Detection.started_at))
        return list(rows.scalars())


@pytest.mark.integration
class TestSettings:
    """The ``bats`` section of the settings table."""

    async def test_defaults_without_a_section(self, tmp_path: Path, fake_classifier: Any) -> None:
        service = _service(tmp_path, fake_classifier())
        await service.load_config()
        assert service.bats_config == BatsSettings()

    async def test_section_is_read(self, tmp_path: Path, fake_classifier: Any) -> None:
        async with get_session() as session:
            session.add(
                SettingsSection(
                    section="bats",
                    value={"min_confidence": 0.8, "processing_order": "newest_first"},
                )
            )
            await session.commit()

        service = _service(tmp_path, fake_classifier())
        await service.load_config()
        assert service.bats_config.min_confidence == 0.8
        assert service.bats_config.processing_order == "newest_first"
        assert service.bats_config.clip_padding_s == BatsSettings().clip_padding_s

    async def test_a_rejected_value_costs_only_its_field(
        self, tmp_path: Path, fake_classifier: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A value outside its bound keeps the value in use; the others apply."""
        logged = CapturingLogger()
        monkeypatch.setattr(service_module, "log", logged)
        async with get_session() as session:
            session.add(
                SettingsSection(section="bats", value={"min_confidence": 0.8, "thread_count": 0})
            )
            await session.commit()
        service = _service(tmp_path, fake_classifier())
        service.bats_config = BatsSettings(thread_count=2)

        await service.load_config()

        assert service.bats_config == BatsSettings(min_confidence=0.8, thread_count=2)
        [call] = [call for call in logged.calls if call.args == ("bats.settings_invalid",)]
        assert call.kwargs == {
            "errors": [
                {"field": "thread_count", "error": "Input should be greater than or equal to 1"}
            ],
            "replaced": "fields",
        }

    async def test_change_is_picked_up_by_the_snapshot_refresh(
        self, tmp_path: Path, fake_classifier: Any
    ) -> None:
        async with get_session() as session:
            session.add(SettingsSection(section="bats", value={"min_confidence": 0.5}))
            await session.commit()
        service = _service(tmp_path, fake_classifier())
        await service._refresh_config()
        assert service.bats_config.min_confidence == 0.5

        async with get_session() as session:
            await session.execute(
                update(SettingsSection)
                .where(SettingsSection.section == "bats")
                .values(value={"min_confidence": 0.9})
            )
            await session.commit()
        await service._refresh_config()
        assert service.bats_config.min_confidence == 0.9


@pytest.mark.integration
class TestIdleRound:
    """A worker with nothing to do waits for no writer and holds none up."""

    async def test_an_idle_round_opens_no_write_transaction(
        self, tmp_path: Path, station: Any, station_db: Path, fake_classifier: Any
    ) -> None:
        """Settings check, housekeeping and claim all pass a write lock held by another.

        Any of them in a write transaction would wait out the busy timeout
        (5 s) behind that writer.
        """
        ultra = await station.microphone("ultra")
        await station.recording(ultra, analysis_state={"bats": AnalysisState.done(0).to_json()})
        async with get_session() as session:
            session.add(SettingsSection(section="bats", value={"min_confidence": 0.5}))
            await session.commit()
        service = _service(tmp_path, fake_classifier())
        rounds = 0

        async def counted_claim(*args: Any, **kwargs: Any) -> Recording | None:
            nonlocal rounds
            rounds += 1
            return await claim_next(*args, **kwargs)

        async def until(count: int, timeout_s: float) -> None:
            deadline = time.monotonic() + timeout_s
            while rounds < count:
                if task.done():
                    task.result()
                assert time.monotonic() < deadline, f"{rounds} rounds, waited for {count}"
                await asyncio.sleep(0.01)

        writer: sqlite3.Connection | None = None
        with patch.object(worker_module, "claim_next", new=counted_claim):
            task = asyncio.create_task(service.run())
            try:
                # The model is registered and the settings loaded: both write or may
                await until(1, 20.0)
                writer = sqlite3.connect(station_db, isolation_level=None, timeout=0)
                writer.execute("BEGIN IMMEDIATE")
                service._housekeeping_due = 0.0
                await until(rounds + 3, 2.0)
            finally:
                if writer is not None:
                    writer.execute("ROLLBACK")
                    writer.close()
                service._shutdown_event.set()
                await task

        assert service.bats_config.min_confidence == 0.5
        assert service.health.get_status()["components"]["bats"]["healthy"] is True


@pytest.mark.integration
class TestWorker:
    """One night at a station with a bird and an ultrasonic microphone."""

    async def test_pass_no_activity_and_unsupported_rate(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        recorder = tmp_path / "recorder"
        ultra = await station.microphone("ultra")
        birds = await station.microphone("birds")

        calls = await station.recording(ultra, raw_path="ultra/data/raw/calls.wav")
        synth.write_wav(
            recorder / "ultra/data/raw/calls.wav", synth.with_calls(10.0, [3.0, 3.1, 3.2, 3.3])
        )
        silent = await station.recording(ultra, raw_path="ultra/data/raw/silent.wav")
        synth.write_wav(recorder / "ultra/data/raw/silent.wav", synth.noise(10.0, seed=4))
        # The bird microphone's file is never opened: it does not even exist
        bird = await station.recording(
            birds, sample_rate_hz=48_000, raw_path="birds/data/raw/a.wav"
        )

        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model)
        await _run_until([service], _all_handled)

        # 1. The recording with calls: one pass, one detection
        entry = (await station.state(calls))["bats"]
        assert (entry["state"], entry["detection_count"]) == ("done", 1)
        activity = BatsAnalysisState.model_validate(entry)
        assert activity.ultrasonic_activity is True
        assert activity.windows == 19
        assert 0 < activity.windows_active < 19
        assert activity.activity_db >= BatsSettings().trigger_threshold_db
        assert entry["trigger_min_frequency_hz"] == 15000.0
        assert entry["trigger_rule"] == 3
        (detection,) = await _detections()
        assert detection.recording_id == calls
        assert detection.analyzer == "bats"
        assert detection.label == PIPISTRELLE
        assert detection.species_id == "pipistrellus-pipistrellus"
        assert detection.confidence == pytest.approx(0.9)
        assert detection.review_state == "unreviewed"

        # ... inside the recording, around the calls at 3.0 to 3.3 s
        async with get_session() as session:
            recording = (
                await session.execute(select(Recording).where(Recording.id == calls))
            ).scalar_one()
        start_s = (detection.started_at - recording.started_at).total_seconds()
        end_s = (detection.ended_at - recording.started_at).total_seconds()
        assert 0.0 <= start_s <= 3.0
        assert 3.3 <= end_s <= 10.0

        # ... naming the model that found it (ADR-0046)
        assert detection.model_id == "fake-bat-0-0-abababab"
        async with get_session() as session:
            stored = (await session.execute(select(AnalysisModel))).scalar_one()
        assert (stored.id, stored.analyzer, stored.name) == (detection.model_id, "bats", "FAKE-BAT")
        assert (stored.weights_sha256, stored.license) == ("ab" * 32, "CC0-1.0")
        assert stored.label_set == "bsg-bat-0-21"
        details = BatsDetectionDetails.model_validate(detection.details)
        assert details.min_confidence == 0.5

        # ... with its clip, cut from the raw file at its own rate: the pass's
        # strongest window with the default padding on both sides
        assert detection.clip_path is not None
        clip = sf.info(str(tmp_path / "bats" / detection.clip_path))
        assert clip.samplerate == 384_000
        assert clip.frames / 384_000 == pytest.approx(1.024 + 0.5, abs=0.001)
        # ... an excerpt of the pass, which the details place in the recording
        assert details.clip_start_s is not None and details.clip_end_s is not None
        assert details.clip_end_s - details.clip_start_s == pytest.approx(
            clip.frames / 384_000, abs=1e-5
        )
        assert start_s - 0.25 <= details.clip_start_s < details.clip_end_s <= end_s + 0.25

        # ... with its species registered as a bat
        async with get_session() as session:
            species = (await session.execute(select(Species))).scalar_one()
        assert (species.id, species.analyzer, species.category) == (
            "pipistrellus-pipistrellus",
            "bats",
            "bat",
        )
        assert species.common_names == {"en": "Common pipistrelle", "de": "Zwergfledermaus"}

        # ... and counted in the hourly rollup of its microphone
        async with get_session() as session:
            rollup = (await session.execute(select(DetectionRollup))).scalar_one()
        assert (rollup.microphone_id, rollup.species_id, rollup.detection_count) == (
            ultra,
            "pipistrellus-pipistrellus",
            1,
        )

        # 2. The recording without activity: analysed, nothing found, no inference
        entry = (await station.state(silent))["bats"]
        assert (entry["state"], entry["detection_count"]) == ("done", 0)
        activity = BatsAnalysisState.model_validate(entry)
        assert activity.ultrasonic_activity is False
        assert (activity.windows, activity.windows_active) == (19, 0)
        assert activity.activity_db < BatsSettings().trigger_threshold_db
        assert service.stats.total_silent == 1
        assert model.windows == service.stats.total_windows_active
        assert 0 < model.windows < 19

        # 3. The bird microphone's recording: skipped, with the reason
        entry = (await station.state(bird))["bats"]
        assert (entry["state"], entry["reason"]) == ("skipped", "sample_rate_unsupported")
        assert "ultrasonic_activity" not in entry
        assert service.stats.total_skipped == 1

        assert service.stats.total_analyzed == 2
        assert service.stats.total_errors == 0

    async def test_activity_is_recorded_apart_from_the_models_result(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        """What the storage rule reads (ADR-0040) and what a night's count reads.

        Three recordings of one night: calls the model names, calls it
        rejects as background, and noise. The trigger fired on the first two.
        """
        recorder = tmp_path / "recorder"
        ultra = await station.microphone("ultra")
        named = await station.recording(ultra, raw_path="ultra/data/raw/named.wav", offset_s=0)
        synth.write_wav(recorder / "ultra/data/raw/named.wav", synth.with_calls(4.0, [1.0, 1.1]))
        rejected = await station.recording(
            ultra, raw_path="ultra/data/raw/rejected.wav", offset_s=10
        )
        synth.write_wav(recorder / "ultra/data/raw/rejected.wav", synth.with_calls(4.0, [2.0, 2.1]))
        silent = await station.recording(ultra, raw_path="ultra/data/raw/silent.wav", offset_s=20)
        synth.write_wav(recorder / "ultra/data/raw/silent.wav", synth.noise(4.0, seed=6))

        class NamesTheFirstOnly:
            """Pipistrelle in the first recording it sees, background afterwards."""

            def __init__(self) -> None:
                self.bat = fake_classifier({PIPISTRELLE: 0.9})
                self.background = fake_classifier({"Background": 0.99})
                self.provenance = self.bat.provenance
                self.calls = 0

            def probabilities(self, segments: Any) -> Any:
                self.calls += 1
                return (self.bat if self.calls == 1 else self.background).probabilities(segments)

        await _run_until([_service(tmp_path, NamesTheFirstOnly())], _all_handled)

        states = {
            name: (await station.state(recording))["bats"]
            for name, recording in (("named", named), ("rejected", rejected), ("silent", silent))
        }
        assert [states[name]["detection_count"] for name in states] == [1, 0, 0]
        assert [states[name]["ultrasonic_activity"] for name in states] == [True, True, False]

        # The storage rule's read: one JSON path, no schema of the worker needed
        async with get_session() as session:
            kept = (
                await session.execute(
                    text(
                        "SELECT raw_path FROM recordings "
                        "WHERE json_extract(analysis_state, '$.bats.ultrasonic_activity') "
                        "ORDER BY started_at"
                    )
                )
            ).scalars()
            assert list(kept) == ["ultra/data/raw/named.wav", "ultra/data/raw/rejected.wav"]

            # The trigger rate of a night, and what a stricter threshold would keep
            analysed, triggered, windows_active, above_40_db = (
                await session.execute(
                    text(
                        "SELECT count(*), "
                        "sum(json_extract(analysis_state, '$.bats.ultrasonic_activity')), "
                        "sum(json_extract(analysis_state, '$.bats.windows_active')), "
                        "sum(json_extract(analysis_state, '$.bats.activity_db') >= 40.0) "
                        "FROM recordings "
                        "WHERE json_extract(analysis_state, '$.bats.state') = 'done'"
                    )
                )
            ).one()
        assert (analysed, triggered) == (3, 2)
        assert windows_active > 0
        assert above_40_db == 0

        # Every reader of the general entry still reads it (the Station API does)
        general = AnalysisState.model_validate(states["rejected"])
        assert (general.state, general.detection_count) == ("done", 0)

    async def test_a_database_error_on_the_result_leaves_the_claim(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        """A locked database: no ``failed``; the claim runs out and the next attempt counts."""
        ultra = await station.microphone("ultra")
        calls = await station.recording(ultra, raw_path="ultra/data/raw/calls.wav")
        synth.write_wav(
            tmp_path / "recorder/ultra/data/raw/calls.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        model = fake_classifier({PIPISTRELLE: 0.9})
        refused: list[object] = []
        real_finish = worker_module.finish

        async def locked(
            analyzer: str, recording_id: Any, state: Any, *rest: Any, **claim: Any
        ) -> None:
            """The result's transaction is refused; a short write would still pass."""
            if state.state != "done":
                return await real_finish(analyzer, recording_id, state, *rest, **claim)
            refused.append(recording_id)
            raise OperationalError("INSERT INTO detections", {}, Exception("database is locked"))

        async def was_refused() -> bool:
            return bool(refused)

        service = _service(tmp_path, model)
        with patch.object(worker_module, "finish", new=locked):
            await _run_until([service], was_refused)

        entry = (await station.state(calls))["bats"]
        assert (entry["state"], entry["attempt"]) == ("running", 1)
        assert await _detections() == []

        # Its lease runs out; the next attempt analyses it again and counts as one
        await _expire_claim(calls)
        claimed = await claim_next("bats")
        assert claimed is not None and claimed.id == calls
        assert claim_attempt(claimed.analysis_state, "bats") == 2
        await service._handle(claimed, model)

        entry = (await station.state(calls))["bats"]
        assert (entry["state"], entry["detection_count"]) == ("done", 1)
        assert len(await _detections()) == 1

    async def test_other_analyzers_entries_are_kept(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        birdnet = {
            "birdnet": {
                "state": "done",
                "reason": None,
                "finished_at": "2027-04-12T20:00:11Z",
                "detection_count": 4,
            }
        }
        ultra = await station.microphone("ultra")
        recording = await station.recording(
            ultra, raw_path="ultra/data/raw/a.wav", analysis_state=birdnet
        )
        synth.write_wav(tmp_path / "recorder/ultra/data/raw/a.wav", synth.noise(2.0))

        await _run_until([_service(tmp_path, fake_classifier())], _all_handled)

        state = await station.state(recording)
        assert state["birdnet"] == birdnet["birdnet"]
        assert state["bats"]["state"] == "done"

    async def test_missing_file_is_failed(
        self, tmp_path: Path, station: Any, fake_classifier: Any
    ) -> None:
        ultra = await station.microphone("ultra")
        recording = await station.recording(ultra, raw_path="ultra/data/raw/gone.wav")

        service = _service(tmp_path, fake_classifier())
        await _run_until([service], _all_handled)

        entry = (await station.state(recording))["bats"]
        assert (entry["state"], entry["reason"]) == ("failed", "file_missing")

    async def test_two_species_in_one_recording(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        """The model is multi-label: both species get their detection."""
        ultra = await station.microphone("ultra")
        recording = await station.recording(ultra, raw_path="ultra/data/raw/two.wav")
        synth.write_wav(
            tmp_path / "recorder/ultra/data/raw/two.wav", synth.with_calls(4.0, [1.0, 1.1, 1.2])
        )

        model = fake_classifier({PIPISTRELLE: 0.9, NOCTULE: 0.7})
        await _run_until([_service(tmp_path, model)], _all_handled)

        detections = await _detections()
        assert sorted(d.label for d in detections) == [NOCTULE, PIPISTRELLE]
        assert (await station.state(recording))["bats"]["detection_count"] == 2
        assert len({d.clip_path for d in detections}) == 2

    async def test_two_workers_share_the_work(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        """Every recording is analysed exactly once."""
        ultra = await station.microphone("ultra")
        samples = synth.with_calls(2.0, [1.0, 1.1])
        recordings = []
        for i in range(6):
            raw_path = f"ultra/data/raw/{i}.wav"
            recordings.append(await station.recording(ultra, raw_path=raw_path))
            synth.write_wav(tmp_path / "recorder" / raw_path, samples)

        first = _service(tmp_path, fake_classifier({PIPISTRELLE: 0.9}), "w1")
        second = _service(tmp_path, fake_classifier({PIPISTRELLE: 0.9}), "w2")
        await _run_until([first, second], _all_handled)

        detections = await _detections()
        assert sorted(d.recording_id for d in detections) == sorted(recordings)
        assert first.stats.total_analyzed + second.stats.total_analyzed == 6
        async with get_session() as session:
            rollup = (await session.execute(select(DetectionRollup))).scalar_one()
        assert rollup.detection_count == 6

    async def test_backlog_in_the_heartbeat(
        self, tmp_path: Path, station: Any, fake_classifier: Any
    ) -> None:
        """The backlog counts what the worker will analyse, not the bird recordings."""
        ultra = await station.microphone("ultra")
        birds = await station.microphone("birds")
        for _ in range(3):
            await station.recording(ultra)
        for _ in range(4):
            await station.recording(birds, sample_rate_hz=48_000)

        service = _service(tmp_path, fake_classifier())
        await service._housekeeping()

        assert service.get_extra_meta()["analysis"]["backlog_pending"] == 3
        assert service.get_extra_meta()["analysis"]["total_skipped"] == 4


@pytest.mark.integration
class TestModelRow:
    """The model's row in ``analysis_models`` (ADR-0046)."""

    async def test_a_restart_changes_nothing(self, tmp_path: Path, fake_classifier: Any) -> None:
        """Every start registers the model again; the first row stays as it is."""
        for _ in range(2):
            service = _service(tmp_path, fake_classifier())
            service._shutdown_event.set()
            await service.run()
        async with get_session() as session:
            rows = list((await session.execute(select(AnalysisModel))).scalars())
        assert [row.id for row in rows] == ["fake-bat-0-0-abababab"]

    async def test_a_conflicting_row_holds_the_worker_before_it_claims(
        self, tmp_path: Path, station: Any, synth: Any, fake_classifier: Any
    ) -> None:
        """A row that says another licence: no recording is claimed, no result stored.

        The worker holds unhealthy until it is stopped; the stop is requested first.
        """
        model = fake_classifier({PIPISTRELLE: 0.9})
        async with get_session() as session:
            session.add(AnalysisModel(**{**model_row(model.provenance), "license": "Apache-2.0"}))
            await session.commit()
        ultra = await station.microphone("ultra")
        calls = await station.recording(ultra, raw_path="ultra/data/raw/calls.wav")
        synth.write_wav(
            tmp_path / "recorder/ultra/data/raw/calls.wav", synth.with_calls(4.0, [1.0, 1.1])
        )

        service = _service(tmp_path, model)
        service._shutdown_event.set()
        await service.run()

        assert "bats" not in await station.state(calls)
        assert await _detections() == []
        assert service.health.get_status()["components"]["bats"]["healthy"] is False


@pytest.mark.integration
class TestSpecies:
    """Species rows of the bat model."""

    async def test_existing_row_is_never_touched(self) -> None:
        """Curated names survive the next detection of the species."""
        await register_species({PIPISTRELLE})
        async with get_session() as session:
            await session.execute(
                update(Species)
                .where(Species.id == "pipistrellus-pipistrellus")
                .values(common_names={"en": "Pip", "de": "Zwerg"}, watched=True)
            )
            await session.commit()

        await register_species({PIPISTRELLE, NOCTULE})

        async with get_session() as session:
            rows = {row.id: row for row in (await session.execute(select(Species))).scalars()}
        assert set(rows) == {"pipistrellus-pipistrellus", "nyctalus-noctula"}
        assert rows["pipistrellus-pipistrellus"].common_names == {"en": "Pip", "de": "Zwerg"}
        assert rows["pipistrellus-pipistrellus"].watched is True
        assert rows["nyctalus-noctula"].category == "bat"
        assert rows["nyctalus-noctula"].label_set == "bsg-bat-0-21"
        assert rows["nyctalus-noctula"].record_type == "species"

    async def test_no_labels_no_statement(self) -> None:
        await register_species(set())
        async with get_session() as session:
            assert (await session.execute(select(Species))).first() is None
