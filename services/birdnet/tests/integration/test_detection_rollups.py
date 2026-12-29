"""Integration tests: BirdNET counts its detections in the hourly rollups (ADR-0037).

``_finish_recording`` writes the detections, their rollup rows and the
analysis result in one transaction.
"""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K
from silvasonic.birdnet.service import BirdNETService, register_models
from silvasonic.birdnet.species import ModelLabel, label_species_id, register_species
from silvasonic.core.database.models.detections import Detection, DetectionRollup
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.analysis import AnalysisClaim, AnalysisState
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

BLACKBIRD = "Turdus merula_Eurasian Blackbird"
GREAT_TIT = "Parus major_Great Tit"
# The recording starts on the hour, so its seam window reaches into the hour before
ONE_PM = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)


@pytest.fixture
def service(tmp_path: Path) -> BirdNETService:
    """A BirdNET service with its workspace in ``tmp_path``; it never runs."""
    with patch.dict(
        "os.environ",
        {"SILVASONIC_INSTANCE_ID": "rollups", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
    ):
        return BirdNETService()


@pytest.fixture
async def recording(station_db: Path, service: BirdNETService) -> Recording:
    """A claimed recording of one microphone, with the model and both species registered."""
    await register_models(service.model)
    await register_species(
        [
            ModelLabel(
                label=BLACKBIRD,
                scientific_name="Turdus merula",
                category="bird",
                common_names={"en": "Eurasian Blackbird"},
            ),
            ModelLabel(
                label=GREAT_TIT,
                scientific_name="Parus major",
                category="bird",
                common_names={"en": "Great Tit"},
            ),
        ],
        service.model.acoustic.label_set,
    )
    async with get_session() as session:
        microphone = Microphone(
            hardware_id="rollup-mic",
            name="Rollup",
            serial_number="rollup-1",
            model="Test",
            hardware={},
        )
        session.add(microphone)
        await session.flush()
        claimed = Recording(
            started_at=ONE_PM,
            microphone_id=microphone.id,
            raw_path="rollup-mic/data/raw/a.wav",
            duration_s=10.0,
            sample_rate_hz=48000,
            raw_size_bytes=1,
            analysis_state={"birdnet": AnalysisClaim.at(datetime.now(UTC)).to_json()},
        )
        session.add(claimed)
        await session.commit()
    return claimed


def _detection(recording_id: uuid.UUID, offset_s: float, label: str = BLACKBIRD) -> Detection:
    """A detection as ``_process_recording`` builds it, ``offset_s`` into the recording."""
    started_at = ONE_PM + timedelta(seconds=offset_s)
    return Detection(
        recording_id=recording_id,
        analyzer="birdnet",
        model_id=BIRDNET_PLUS_V3_0_12K.acoustic.id,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=3),
        label=label,
        species_id=label_species_id(label),
        confidence=0.8,
        details={},
    )


async def _rollups() -> list[tuple[datetime, uuid.UUID, str, int]]:
    async with get_session() as session:
        rows = await session.execute(
            select(DetectionRollup).order_by(
                DetectionRollup.hour_started_at, DetectionRollup.species_id
            )
        )
        return [
            (r.hour_started_at, r.microphone_id, r.species_id, r.detection_count)
            for r in rows.scalars()
        ]


@pytest.mark.integration
async def test_finish_recording_counts_its_detections(
    service: BirdNETService, recording: Recording
) -> None:
    """The detections of a recording land in the rollup of their hour and species."""
    detections = [
        _detection(recording.id, 0.0),
        _detection(recording.id, 3.0),
        _detection(recording.id, 6.0),
        _detection(recording.id, 3.0, GREAT_TIT),
    ]

    await service._finish_recording(recording, AnalysisState.done(len(detections)), detections)

    assert await _rollups() == [
        (ONE_PM, recording.microphone_id, "parus-major", 1),
        (ONE_PM, recording.microphone_id, "turdus-merula", 3),
    ]
    async with get_session() as session:
        stored = await session.get(Recording, recording.id)
    assert stored is not None
    assert stored.analysis_state["birdnet"]["state"] == "done"
    assert stored.analysis_state["birdnet"]["detection_count"] == 4


@pytest.mark.integration
async def test_seam_detection_counts_in_its_own_hour(
    service: BirdNETService, recording: Recording
) -> None:
    """The hour is the detection's, not the recording's.

    The seam window starts 1.5 s before a recording that begins on the hour,
    so its detection belongs to the hour before.
    """
    detections = [_detection(recording.id, -1.5), _detection(recording.id, 0.0)]

    await service._finish_recording(recording, AnalysisState.done(len(detections)), detections)

    assert await _rollups() == [
        (ONE_PM - timedelta(hours=1), recording.microphone_id, "turdus-merula", 1),
        (ONE_PM, recording.microphone_id, "turdus-merula", 1),
    ]


@pytest.mark.integration
async def test_finish_without_detections_writes_no_rollup(
    service: BirdNETService, recording: Recording
) -> None:
    """A silent recording is done and leaves the statistics alone."""
    await service._finish_recording(recording, AnalysisState.done(0), [])

    assert await _rollups() == []


@pytest.mark.integration
async def test_failed_detection_insert_leaves_no_rollup(
    service: BirdNETService, recording: Recording
) -> None:
    """One transaction: a refused detection takes detections, counts and result with it.

    The last detection names a species that was never registered, which the
    database refuses.  The recording stays claimed, to be analysed again.
    """
    detections = [
        _detection(recording.id, 0.0),
        _detection(recording.id, 3.0),
        _detection(recording.id, 6.0, "Nomen nescio_Unregistered"),
    ]

    with pytest.raises(IntegrityError):
        await service._finish_recording(recording, AnalysisState.done(len(detections)), detections)

    assert await _rollups() == []
    async with get_session() as session:
        count = (await session.execute(select(func.count()).select_from(Detection))).scalar_one()
        stored = await session.get(Recording, recording.id)
    assert count == 0
    assert stored is not None
    assert stored.analysis_state["birdnet"]["state"] == "running"


@pytest.mark.integration
async def test_failed_rollup_leaves_no_detection_and_no_result(
    service: BirdNETService, recording: Recording
) -> None:
    """One transaction: a refused count takes the detections and the result with it.

    The result is written first, under the claim, then the detections, then
    their rollup rows.  A trigger refuses the rollup row, the last write
    before the commit.  Were the result committed on its own, the recording
    would be done without its detections and never analysed again.
    """
    async with get_session() as session:
        await session.execute(
            text(
                "CREATE TRIGGER refuse_rollup BEFORE INSERT ON detection_rollups "
                "BEGIN SELECT RAISE(ABORT, 'rollup refused'); END"
            )
        )
        await session.commit()
    detections = [_detection(recording.id, 0.0), _detection(recording.id, 3.0)]

    try:
        with pytest.raises(IntegrityError, match="rollup refused"):
            await service._finish_recording(
                recording, AnalysisState.done(len(detections)), detections
            )
    finally:
        async with get_session() as session:
            await session.execute(text("DROP TRIGGER refuse_rollup"))
            await session.commit()

    assert await _rollups() == []
    async with get_session() as session:
        count = (await session.execute(select(func.count()).select_from(Detection))).scalar_one()
        stored = await session.get(Recording, recording.id)
    assert count == 0
    assert stored is not None
    assert stored.analysis_state["birdnet"]["state"] == "running"
