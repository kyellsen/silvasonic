"""Integration tests for BirdNET Worker Pull."""

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from silvasonic.birdnet.labels import LabelTable
from silvasonic.birdnet.service import BirdNETService
from silvasonic.birdnet.species import ModelLabel
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.profiles import MicrophoneProfile
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import Microphone, SettingsSection
from silvasonic.core.database.session import get_session
from sqlalchemy import select


@pytest.fixture
async def seeded_db(station_db: Path) -> AsyncGenerator[None]:
    """Seed the database with a device, profile, and system config."""
    # Ensure DB is reachable
    await check_database_connection()

    async with get_session() as session:
        # 1. System Config
        session.add(
            SettingsSection(section="station", value={"latitude": 53.55, "longitude": 9.99})
        )
        session.add(
            SettingsSection(
                section="birdnet",
                value={
                    "min_confidence": 0.3,
                    "sensitivity": 1.0,
                    "overlap_s": 0.0,
                    "thread_count": 1,
                    "processing_order": "oldest_first",
                },
            )
        )

        # 2. Profile & Device
        prof = MicrophoneProfile(slug="test-prof", name="test-prof", config={"gain_adjust": 0})
        session.add(prof)
        dev = Microphone(
            hardware_id="test-mic",
            name="dummy",
            serial_number="1234",
            model="dummy",
            profile_slug="test-prof",
        )
        session.add(dev)
        await session.flush()

        # 3. Two pending recordings
        from datetime import UTC, datetime

        r1 = Recording(
            started_at=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
            microphone_id=dev.id,
            raw_path="/tmp/fake1.wav",
            processed_path="/tmp/fake1.wav",  # Make it exist
            duration_s=10.0,
            sample_rate_hz=48000,
            raw_size_bytes=100,
            analysis_state={},
        )
        r2 = Recording(
            started_at=datetime(2024, 1, 1, 12, 1, tzinfo=UTC),
            microphone_id=dev.id,
            raw_path="/tmp/fake2.wav",
            processed_path="/tmp/fake2.wav",
            duration_s=10.0,
            sample_rate_hz=48000,
            raw_size_bytes=100,
            analysis_state={},
        )
        session.add(r1)
        session.add(r2)
        await session.commit()

    yield


@pytest.mark.integration
@pytest.mark.asyncio
async def test_worker_pull_concurrency(
    station_db: Path, seeded_db: None, model_runtime: SimpleNamespace
) -> None:
    """Test that multiple workers can pull recordings simultaneously without lock collisions."""
    blackbird = ModelLabel(
        label="Turdus merula_Common Blackbird",
        scientific_name="Turdus merula",
        category="bird",
        common_names={"en": "Common Blackbird"},
    )
    model_runtime.read_label_table.return_value = LabelTable(
        labels=(blackbird,), geo_index=np.array([0], dtype=np.int64)
    )
    # Create two service instances with mocked Redis config
    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        w1 = BirdNETService()
    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w2", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        w2 = BirdNETService()

    await w1.load_config()
    await w2.load_config()

    # Mock OS Path existence check so they process the fake recordings
    with patch("silvasonic.birdnet.service.Path.exists", return_value=True):
        started = 0
        both_started = asyncio.Event()
        finished = 0
        both_finished = asyncio.Event()
        claimed_ids: list[Any] = []
        real_finish = BirdNETService._finish_recording

        # Mock the entire _process_recording function strictly to return 1 dummy Detection
        async def mock_process(
            self: Any, recording: Recording, *args: list[Any], **kwargs: dict[str, Any]
        ) -> list[Detection]:
            nonlocal started
            from silvasonic.core.schemas.detections import BirdnetDetectionDetails

            # Hold the first worker until the second has also claimed a recording
            claimed_ids.append(recording.id)
            started += 1
            if started >= 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2.0)
            details = BirdnetDetectionDetails(
                sensitivity=1.0,
                overlap_s=0.0,
                min_confidence=0.3,
                location_filter_active=False,
            )
            from datetime import timedelta

            return [
                Detection(
                    recording_id=recording.id,
                    analyzer="birdnet",
                    model_id=self.model_id,
                    started_at=recording.started_at,
                    ended_at=recording.started_at + timedelta(seconds=3),
                    label="Turdus merula_Common Blackbird",
                    species_id="turdus-merula",
                    confidence=0.99,
                    details=details.model_dump(),
                )
            ]

        async def track_finish(self: BirdNETService, *args: Any, **kwargs: Any) -> None:
            nonlocal finished
            await real_finish(self, *args, **kwargs)
            finished += 1
            if finished >= 2:
                both_finished.set()

        with (
            patch.object(BirdNETService, "_process_recording", new=mock_process),
            patch.object(BirdNETService, "_finish_recording", new=track_finish),
            patch.object(BirdNETService, "_get_allowed_species_mask", return_value=(None, False)),
            patch("builtins.open"),
        ):
            task1 = asyncio.create_task(w1.run())
            task2 = asyncio.create_task(w2.run())

            try:
                await asyncio.wait_for(both_finished.wait(), timeout=5.0)
            finally:
                w1._shutdown_event.set()
                w2._shutdown_event.set()
                await asyncio.gather(task1, task2)

    assert len(claimed_ids) == 2, f"Expected 2 claims, got {len(claimed_ids)}"
    assert len(set(claimed_ids)) == 2, "Concurrent workers claimed the same recording"

    # Verification: Both recordings must be done, exactly 2 detections inserted
    async with get_session() as session:
        recs = (await session.execute(select(Recording))).scalars().all()
        assert len(recs) == 2
        for r in recs:
            entry = r.analysis_state.get("birdnet")
            assert entry is not None, "Recording not analysed"
            assert entry["state"] == "done", "Recording not marked done"
            assert entry["detection_count"] == 1

        dets = (await session.execute(select(Detection))).scalars().all()
        assert len(dets) == 2, "Each recording should have exactly 1 detection"
        assert {d.species_id for d in dets} == {"turdus-merula"}

        # The first detection of a label registered its species
        species = (await session.execute(select(Species))).scalars().all()
        assert [(s.id, s.label, s.category) for s in species] == [
            ("turdus-merula", "Turdus merula_Common Blackbird", "bird")
        ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_worker_resolves_relative_db_paths(
    station_db: Path,
    tmp_path: Path,
) -> None:
    """BirdNET must prefix relative DB paths with recordings_dir to find audio files.

    Regression test for: 'File missing for processing' errors caused by BirdNET
    resolving relative paths (stored by the indexer) against the container CWD
    instead of the configured RECORDINGS_DIR mount point.
    """
    import numpy as np
    import soundfile as sf

    # Create a real WAV in the correct directory structure
    workspace = "test-mic-001"
    stream = "data/processed"
    filename = "2024-01-01T12-00-00Z_10s_aabbccdd_00000000.wav"
    relative_path = f"{workspace}/{stream}/{filename}"

    wav_dir = tmp_path / workspace / stream
    wav_dir.mkdir(parents=True)
    wav_path = wav_dir / filename

    sr = 48000
    duration_s = 3.0
    n_samples = int(sr * duration_s)
    samples = np.zeros(n_samples, dtype=np.float32)
    sf.write(str(wav_path), samples, sr, subtype="FLOAT")

    # Seed DB with relative path (as real indexer stores it)
    async with get_session() as session:
        session.add(
            SettingsSection(section="station", value={"latitude": 53.55, "longitude": 9.99})
        )
        session.add(
            SettingsSection(
                section="birdnet",
                value={
                    "min_confidence": 0.3,
                    "sensitivity": 1.0,
                    "overlap_s": 0.0,
                    "thread_count": 1,
                    "processing_order": "oldest_first",
                },
            )
        )
        prof = MicrophoneProfile(slug="test-prof", name="test-prof", config={"gain_adjust": 0})
        session.add(prof)
        dev = Microphone(
            hardware_id="test-mic",
            name="dummy",
            serial_number="1234",
            model="dummy",
            profile_slug="test-prof",
        )
        session.add(dev)
        await session.flush()

        from datetime import UTC, datetime

        rec = Recording(
            started_at=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
            microphone_id=dev.id,
            raw_path=relative_path,
            processed_path=relative_path,
            duration_s=duration_s,
            sample_rate_hz=sr,
            raw_size_bytes=wav_path.stat().st_size,
            analysis_state={},
        )
        session.add(rec)
        await session.commit()

    # Create service with RECORDINGS_DIR pointing at tmp_path
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "test-rel",
            "SILVASONIC_RECORDINGS_DIR": str(tmp_path),
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
        },
    ):
        svc = BirdNETService()

    await svc.load_config()

    # Run one iteration with real path resolution but mocked inference
    finished = asyncio.Event()
    real_finish = svc._finish_recording

    async def mock_process(
        self: Any, recording: Recording, *args: list[Any], **kwargs: dict[str, Any]
    ) -> list[Detection]:
        return []

    async def finish_and_signal(*args: Any, **kwargs: Any) -> None:
        await real_finish(*args, **kwargs)
        finished.set()

    with (
        patch.object(BirdNETService, "_process_recording", new=mock_process),
        patch.object(svc, "_finish_recording", side_effect=finish_and_signal),
        patch.object(BirdNETService, "_get_allowed_species_mask", return_value=(None, False)),
        patch("builtins.open"),
    ):
        task = asyncio.create_task(svc.run())
        try:
            await asyncio.wait_for(finished.wait(), timeout=5.0)
        finally:
            svc._shutdown_event.set()
            await task

    # Verify: recording was processed, NOT marked as failed for a missing file
    async with get_session() as session:
        rec = (
            await session.execute(
                select(Recording).where(Recording.processed_path == relative_path)
            )
        ).scalar_one()
        entry = rec.analysis_state.get("birdnet", {})
        assert entry.get("reason") != "file_missing", (
            f"BirdNET failed to find file with relative path. "
            f"Expected 'done', got analysis_state={rec.analysis_state}"
        )
        assert entry.get("state") == "done", (
            f"Recording should be marked as done, got analysis_state={rec.analysis_state}"
        )
        assert entry["detection_count"] == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stale_claim_is_taken_over_fresh_one_is_not(
    station_db: Path, seeded_db: None
) -> None:
    """A claim older than the lease belongs to a dead worker; a fresh one is respected.

    Claiming and finishing change only this analyzer's entry (ADR-0037).
    """
    from datetime import UTC, datetime, timedelta

    from silvasonic.core.schemas.analysis import CLAIM_LEASE, AnalysisClaim, AnalysisState

    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        svc = BirdNETService()
    await svc.load_config()

    now = datetime.now(UTC)
    other = {"state": "done", "reason": None, "finished_at": "2026-01-01T00:00:00Z"}
    async with get_session() as session:
        recs = (
            (await session.execute(select(Recording).order_by(Recording.started_at)))
            .scalars()
            .all()
        )
        recs[0].analysis_state = {"birdnet": AnalysisClaim.at(now).to_json()}  # worker alive
        recs[1].analysis_state = {
            "birdnet": AnalysisClaim.at(now - CLAIM_LEASE - timedelta(minutes=1)).to_json(),
            "bats": other,  # worker died; another analyzer is done
        }
        await session.commit()
        alive_id, stale_id = recs[0].id, recs[1].id

    claimed = await svc._claim_next_recording()
    assert claimed is not None
    assert claimed.id == stale_id
    assert await svc._claim_next_recording() is None, "the fresh claim must not be taken"

    await svc._finish_recording(claimed, AnalysisState.done(0))
    async with get_session() as session:
        stale = await session.get(Recording, stale_id)
        alive = await session.get(Recording, alive_id)
    assert stale is not None
    assert alive is not None
    assert stale.analysis_state["bats"] == other
    assert stale.analysis_state["birdnet"]["state"] == "done"
    assert alive.analysis_state["birdnet"]["state"] == "running"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_each_takeover_counts_as_an_attempt(station_db: Path, seeded_db: None) -> None:
    """A claim that ran out is the next attempt; the worker gives up after the last one."""
    from datetime import UTC, datetime, timedelta

    from silvasonic.core.database.pull import MAX_ATTEMPTS, claim_attempt
    from silvasonic.core.schemas.analysis import CLAIM_LEASE, AnalysisClaim

    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        svc = BirdNETService()
    await svc.load_config()

    async def expire(recording_id: Any) -> None:
        """Age the claim past the lease, as if its worker had died."""
        async with get_session() as session:
            rec = await session.get(Recording, recording_id)
            assert rec is not None
            stale = AnalysisClaim.at(datetime.now(UTC) - CLAIM_LEASE - timedelta(minutes=1))
            entry = {**rec.analysis_state["birdnet"], **stale.to_json()}
            rec.analysis_state = {**rec.analysis_state, "birdnet": entry}
            await session.commit()

    first = await svc._claim_next_recording()
    assert first is not None
    attempts = [claim_attempt(first.analysis_state, "birdnet")]
    for _ in range(MAX_ATTEMPTS):
        await expire(first.id)
        again = await svc._claim_next_recording()
        assert again is not None
        assert again.id == first.id, "the oldest recording is taken over first"
        attempts.append(claim_attempt(again.analysis_state, "birdnet"))

    assert attempts == list(range(1, MAX_ATTEMPTS + 2))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_released_claim_is_taken_again_at_the_same_attempt(
    station_db: Path, seeded_db: None
) -> None:
    """An orderly stop gives the claim back: retaken at once, the attempt not counted."""
    from silvasonic.core.database.pull import claim_attempt, claim_stamp, release

    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        svc = BirdNETService()
    await svc.load_config()

    first = await svc._claim_next_recording()
    assert first is not None
    await release("birdnet", first.id, claimed_at=claim_stamp(first.analysis_state, "birdnet"))
    again = await svc._claim_next_recording()

    assert again is not None
    assert again.id == first.id, "a released claim is taken again at once"
    assert claim_attempt(again.analysis_state, "birdnet") == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_only_the_first_release_is_uncounted(station_db: Path, seeded_db: None) -> None:
    """Two releases of one recording give the attempt back once."""
    from silvasonic.core.database.pull import claim_attempt, claim_stamp, release

    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        svc = BirdNETService()
    await svc.load_config()

    first = await svc._claim_next_recording()
    assert first is not None
    await release("birdnet", first.id, claimed_at=claim_stamp(first.analysis_state, "birdnet"))
    again = await svc._claim_next_recording()
    assert again is not None and again.id == first.id
    assert again.analysis_state["birdnet"]["released"] is True, "the claim keeps the mark"
    await release("birdnet", again.id, claimed_at=claim_stamp(again.analysis_state, "birdnet"))
    third = await svc._claim_next_recording()

    assert third is not None and third.id == first.id, "released at once, all the same"
    assert claim_attempt(third.analysis_state, "birdnet") == 2


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_recording_that_freezes_the_worker_is_given_up(
    station_db: Path, seeded_db: None
) -> None:
    """Stopped on it again and again, the worker gives it up after the third counted attempt.

    Each cycle is what a recording whose inference never returns does: the
    worker claims it, the Controller stops the stuck worker, and the
    cancelled analysis releases the claim (``_release_claim``).
    """
    from silvasonic.core.database.pull import MAX_ATTEMPTS, claim_attempt
    from silvasonic.core.schemas.analysis import REASON_ATTEMPTS_EXHAUSTED

    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        svc = BirdNETService()
    await svc.load_config()

    attempts: list[int] = []
    for _ in range(MAX_ATTEMPTS + 1):
        claimed = await svc._claim_next_recording()
        assert claimed is not None
        attempts.append(claim_attempt(claimed.analysis_state, "birdnet"))
        frozen = claimed.id
        await svc._release_claim(claimed)
    claimed = await svc._claim_next_recording()
    assert claimed is not None and claimed.id == frozen

    assert attempts == [1, 1, 2, 3], "only the first stop is uncounted"
    assert await svc._give_up_if_exhausted(claimed)
    async with get_session() as session:
        rec = await session.get(Recording, frozen)
    assert rec is not None
    assert rec.analysis_state["birdnet"]["state"] == "failed"
    assert rec.analysis_state["birdnet"]["reason"] == REASON_ATTEMPTS_EXHAUSTED


@pytest.mark.integration
@pytest.mark.asyncio
async def test_release_leaves_a_stored_result(station_db: Path, seeded_db: None) -> None:
    """Only a claim is given back: a result stored before the release stays.

    The release finds no claim of the caller's to give back, and says so.
    """
    from silvasonic.core.database.pull import ClaimLostError, claim_stamp, release
    from silvasonic.core.schemas.analysis import AnalysisState

    with patch.dict(
        "os.environ", {"SILVASONIC_INSTANCE_ID": "w1", "SILVASONIC_WORKSPACE_DIR": "/tmp"}
    ):
        svc = BirdNETService()
    await svc.load_config()

    claimed = await svc._claim_next_recording()
    assert claimed is not None
    await svc._finish_recording(claimed, AnalysisState.done(0))
    with pytest.raises(ClaimLostError):
        await release(
            "birdnet", claimed.id, claimed_at=claim_stamp(claimed.analysis_state, "birdnet")
        )

    async with get_session() as session:
        rec = await session.get(Recording, claimed.id)
    assert rec is not None
    assert rec.analysis_state["birdnet"]["state"] == "done"
