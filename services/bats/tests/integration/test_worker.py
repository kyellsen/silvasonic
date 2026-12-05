"""Integration tests: the bat worker from claim to stored detection.

A real station database and real 384 kHz files; only the model is a fake
(``FakeClassifier``), and no Redis: ``run()`` is called without the service's
setup, as the BirdNET tests do.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import soundfile as sf
from silvasonic.bats.service import BatsService
from silvasonic.bats.species import register_species
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import SettingsSection
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.bats import BatsDetectionDetails, BatsSettings
from sqlalchemy import select, update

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

        # ... with the model's provenance (ADR-0046)
        details = BatsDetectionDetails.model_validate(detection.details)
        assert details.model_name == "FAKE-BAT"
        assert details.model_version == "0.0"
        assert details.model_sha256 == "ab" * 32
        assert details.model_licence == "CC0-1.0"
        assert details.min_confidence == 0.5

        # ... with its clip, cut from the raw file at its own rate
        assert detection.clip_path is not None
        clip = sf.info(str(tmp_path / "bats" / detection.clip_path))
        assert clip.samplerate == 384_000
        assert clip.frames / 384_000 == pytest.approx(end_s - start_s + 0.5, abs=0.001)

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
        assert service.stats.total_silent == 1
        assert model.windows == service.stats.total_windows_analysed
        assert 0 < model.windows < 19

        # 3. The bird microphone's recording: skipped, with the reason
        entry = (await station.state(bird))["bats"]
        assert (entry["state"], entry["reason"]) == ("skipped", "sample_rate_unsupported")
        assert service.stats.total_skipped == 1

        assert service.stats.total_analyzed == 2
        assert service.stats.total_errors == 0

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

    async def test_no_labels_no_statement(self) -> None:
        await register_species(set())
        async with get_session() as session:
            assert (await session.execute(select(Species))).first() is None
