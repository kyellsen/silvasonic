"""Integration tests for BirdNET clip extraction pipeline."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import sqlalchemy as sa
from silvasonic.birdnet.engine import OnnxEngine
from silvasonic.birdnet.labels import LabelTable
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K
from silvasonic.birdnet.service import INPUT_SR, WINDOW_SAMPLES, BirdNETService
from silvasonic.birdnet.species import ModelLabel
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.models.analysis import AnalysisModel
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.profiles import MicrophoneProfile
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.species import Species
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import get_session


@pytest.fixture
async def seeded_clip_db(station_db: Path, tmp_path: Path) -> AsyncGenerator[Path]:
    """Seed the database with a pending recording and return the workspace path."""
    await check_database_connection()

    # Create dummy wav file
    dummy_wav = tmp_path / "dummy.wav"
    dummy_wav.write_bytes(
        b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x44\xac\x00\x00\x88\x58"
        b"\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )

    async with get_session() as session:
        prof = MicrophoneProfile(slug="test-prof-clip", name="test-prof", config={"gain_adjust": 0})
        session.add(prof)
        dev = Microphone(
            hardware_id="test-mic-clip",
            name="dummy",
            serial_number="9999",
            model="dummy",
            profile_slug="test-prof-clip",
        )
        session.add(dev)
        await session.flush()

        # Pending recording pointing to dummy file
        r1 = Recording(
            started_at=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
            microphone_id=dev.id,
            raw_path="dummy.wav",
            processed_path="dummy.wav",
            duration_s=10.0,
            sample_rate_hz=48000,
            raw_size_bytes=100,
            analysis_state={},
        )
        session.add(r1)
        await session.commit()

    yield tmp_path


@pytest.mark.integration
@pytest.mark.asyncio
class TestClipPipeline:
    """Verify that end-to-end BirdNET inference extracts audio clips and sets database path."""

    async def test_successful_clip_extraction(self, station_db: Path, seeded_clip_db: Path) -> None:
        """Integration test for full clip generation pipeline to DB update."""
        with patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "w-test-clip",
                "SILVASONIC_WORKSPACE_DIR": str(seeded_clip_db),
                "SILVASONIC_RECORDINGS_DIR": str(seeded_clip_db),
            },
        ):
            svc = BirdNETService()

        # Mock the event loop executor to run inline
        mock_loop = MagicMock()

        async def _sync_to_async(func: Any, *args: Any) -> Any:
            return func(*args)

        def run_in_executor_mock(executor: Any, func: Any, *args: Any) -> Any:
            import asyncio

            return asyncio.create_task(_sync_to_async(func, *args))

        mock_loop.run_in_executor.side_effect = run_in_executor_mock

        # Setup mocked ONNX session returning a hit on Erithacus_rubecula
        mock_session = MagicMock()
        mock_session.get_inputs.return_value = [SimpleNamespace(name="audio")]
        mock_session.run.return_value = [np.array([[0.01, 0.99]], dtype=np.float32)]

        real_claim = svc._claim_next_recording

        async def claim_until_empty() -> Recording | None:
            recording = await real_claim()
            if recording is None:
                svc._shutdown_event.set()
            return recording

        with (
            patch(
                "silvasonic.birdnet.service.load_engine",
                return_value=OnnxEngine(mock_session, INPUT_SR, WINDOW_SAMPLES),
            ),
            patch("silvasonic.birdnet.service.asyncio.get_running_loop", return_value=mock_loop),
            patch.object(svc, "_claim_next_recording", side_effect=claim_until_empty),
            patch.object(
                svc, "_get_allowed_species_mask", return_value=(np.array([True, True]), False)
            ),
            patch(
                "silvasonic.birdnet.service.read_label_table",
                return_value=LabelTable(
                    labels=(
                        ModelLabel(
                            label="Dummy_label",
                            scientific_name="Dummy",
                            category="other",
                            common_names={"en": "label"},
                        ),
                        ModelLabel(
                            label="Erithacus_rubecula",
                            scientific_name="Erithacus",
                            category="bird",
                            common_names={"en": "rubecula"},
                        ),
                    ),
                    geo_index=np.arange(2),
                ),
            ),
            patch.object(svc, "load_config"),
            patch.object(svc, "_refresh_config"),
            patch.object(svc, "birdnet_config"),
            patch.object(svc, "station_config"),
            patch(
                "silvasonic.birdnet.service.sf.read",
                return_value=(np.ones(5 * INPUT_SR, dtype=np.float32), INPUT_SR),
            ),
            patch(
                "silvasonic.birdnet.service.sf.write",
                side_effect=lambda p, *_a, **_k: Path(p).touch(),
            ) as mock_sf_write,
        ):
            assert svc.birdnet_config is not None
            svc.birdnet_config.model = "birdnet-plus-3.0-12k"
            assert svc.station_config is not None
            svc.birdnet_config.processing_order = "oldest_first"
            svc.birdnet_config.thread_count = 1
            svc.birdnet_config.overlap_s = 0.0
            svc.birdnet_config.sensitivity = 1.0
            svc.birdnet_config.min_confidence = 0.1
            svc.birdnet_config.clip_padding_s = 3.0

            svc.station_config.latitude = 0.0
            svc.station_config.longitude = 0.0

            await svc.run()

        # Assert SF write was called at least once
        mock_sf_write.assert_called()

        # Query Database
        async with get_session() as session:
            stmt = sa.select(Detection).where(Detection.analyzer == "birdnet")
            result = await session.execute(stmt)
            detections = result.scalars().all()
            species = await session.get(Species, "erithacus")

        assert len(detections) > 0
        det = detections[0]

        # The detection names the model that made it, and the model has its row
        assert det.model_id == BIRDNET_PLUS_V3_0_12K.acoustic.id
        async with get_session() as session:
            model = await session.get(AnalysisModel, det.model_id)
            geo_model = await session.get(AnalysisModel, BIRDNET_PLUS_V3_0_12K.geo.id)
        assert model is not None
        assert model.weights_sha256 == BIRDNET_PLUS_V3_0_12K.acoustic.weights.sha256
        assert model.license == "Apache-2.0"
        assert geo_model is not None
        assert species is not None
        assert species.label_set == model.label_set == BIRDNET_PLUS_V3_0_12K.acoustic.label_set
        # The location filter was off: no range model had a say
        assert det.details["geo_model_id"] is None

        # The raw label is kept; its meaning is the species row
        assert det.label == "Erithacus_rubecula"
        assert det.species_id == "erithacus"
        assert species is not None
        assert species.label == "Erithacus_rubecula"
        assert species.common_names == {"en": "rubecula"}
        assert det.clip_path is not None
        assert det.clip_path.startswith("clips/")
        assert det.clip_path.endswith("Erithacusrubecula.flac")
