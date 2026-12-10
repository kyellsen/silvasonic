import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from silvasonic.birdnet.engine import LiteRtEngine
from silvasonic.birdnet.service import INPUT_SR, WINDOW_SAMPLES, BirdNETService


@pytest.fixture
def service(tmp_path: Path) -> BirdNETService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "birdnet-test",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
        },
    ):
        from silvasonic.birdnet.settings import BirdnetEnvSettings
        from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings

        env_settings = BirdnetEnvSettings()
        svc = BirdNETService()
        svc.env_settings = env_settings

        svc.clips_dir = tmp_path / "clips"
        svc.clips_dir.mkdir(exist_ok=True)

        svc.birdnet_config = BirdnetSettings(clip_padding_s=1.0)
        svc.station_config = StationSettings()

        return svc


@pytest.mark.unit
@pytest.mark.asyncio
class TestClipExtraction:
    """Test BirdNET extraction of 3-second padded WAV files."""

    async def test_clip_extraction_writes_wav(self, service: BirdNETService) -> None:
        """The loop should write bounded audio clips using Soundfile."""
        # Setup dummy audio (10 seconds)
        audio_length = 10 * INPUT_SR
        dummy_audio = np.ones(audio_length, dtype=np.float32)

        # Mock dependencies in run_in_executor
        mock_loop = MagicMock()

        def run_in_executor_mock(executor: Any, func: Any, *args: Any) -> asyncio.Task[Any]:
            return asyncio.create_task(self._sync_to_async(func, *args))

        mock_loop.run_in_executor.side_effect = run_in_executor_mock

        # Patch everything inside so we can call exactly the bounds logic
        # Actually it's easier to assert that slice is properly requested
        # without running the full massive run_loop.

        mock_interpreter = MagicMock()
        mock_interpreter.get_input_details.return_value = [{"index": 0}]
        mock_interpreter.get_output_details.return_value = [{"index": 0}]

        # Simulate an immediate positive hit for the first 3s
        def mock_infer() -> None:
            # Return high score array so index 0 is > threshold
            res = np.full((1, 2), -10.0, dtype=np.float32)
            res[0, 0] = 5.0
            mock_interpreter.get_tensor.return_value = res

        mock_interpreter.invoke.side_effect = mock_infer

        # To speed up test, stop processing immediately after first window iteration
        service._shutdown_event = MagicMock()
        service._shutdown_event.is_set.side_effect = [False, True]

        # Mock the recording object
        recording = MagicMock()
        recording.id = 42
        # Mock time
        from datetime import UTC, datetime

        recording.started_at = datetime(2024, 1, 1, tzinfo=UTC)

        labels = ["Turdus_merula"]
        allowed_mask = np.array([True, True])

        with (
            patch(
                "silvasonic.birdnet.service.sf.write",
                side_effect=lambda p, *_a, **_k: Path(p).touch(),
            ) as mock_sf_write,
            patch("silvasonic.birdnet.service.asyncio.get_running_loop", return_value=mock_loop),
            patch("silvasonic.birdnet.service.sf.read", return_value=(dummy_audio, INPUT_SR)),
        ):
            detections = await service._process_recording(
                recording,
                Path("/tmp/fake.wav"),
                LiteRtEngine(mock_interpreter, INPUT_SR, WINDOW_SAMPLES),
                labels,
                allowed_mask,
                loc_filter_active=False,
            )

        assert len(detections) == 1

        # 1. Assert Database payload path
        # 42_0_3000_Turdusmerula.wav
        assert detections[0].clip_path == "clips/42_0_3000_Turdusmerula.flac"

        # 2. Assert padding slice
        # First chunk starts at 0. Window is 3.0s (144000 samples). Padding is 1.0s (48000 samples)
        # Bounded between 0 and 10s. So start=0, end=144000+48000 = 192000
        mock_sf_write.assert_called_once()
        args, _ = mock_sf_write.call_args
        # Written beside the clip under a temporary name, then renamed into place
        assert args[0] == str(service.clips_dir / ".42_0_3000_Turdusmerula.part.flac")
        assert (service.clips_dir / "42_0_3000_Turdusmerula.flac").exists()
        assert len(args[1]) == int(4.0 * INPUT_SR)

    async def _sync_to_async(self, func: Any, *args: Any) -> Any:
        return func(*args)

    async def test_clip_extraction_soft_fails(self, service: BirdNETService) -> None:
        """If Soundfile fails, the detection should still persist but without clip_path."""
        dummy_audio = np.ones(10 * INPUT_SR, dtype=np.float32)
        mock_loop = MagicMock()

        def run_in_executor_mock(executor: Any, func: Any, *args: Any) -> asyncio.Task[Any]:
            return asyncio.create_task(self._sync_to_async(func, *args))

        mock_loop.run_in_executor.side_effect = run_in_executor_mock

        mock_interpreter = MagicMock()
        mock_interpreter.get_input_details.return_value = [{"index": 0}]
        mock_interpreter.get_output_details.return_value = [{"index": 0}]

        def mock_infer() -> None:
            res = np.full((1, 2), -10.0, dtype=np.float32)
            res[0, 0] = 5.0
            mock_interpreter.get_tensor.return_value = res

        mock_interpreter.invoke.side_effect = mock_infer
        service._shutdown_event = MagicMock()
        service._shutdown_event.is_set.side_effect = [False, True]

        recording = MagicMock()
        recording.id = 42
        from datetime import UTC, datetime

        recording.started_at = datetime(2024, 1, 1, tzinfo=UTC)

        labels = ["Corvus_corax"]
        allowed_mask = np.array([True, True])

        with (
            patch("silvasonic.birdnet.service.sf.write", side_effect=OSError("Disk Full")),
            patch("silvasonic.birdnet.service.asyncio.get_running_loop", return_value=mock_loop),
            patch("silvasonic.birdnet.service.sf.read", return_value=(dummy_audio, INPUT_SR)),
        ):
            detections = await service._process_recording(
                recording,
                Path("/tmp/fake.wav"),
                LiteRtEngine(mock_interpreter, INPUT_SR, WINDOW_SAMPLES),
                labels,
                allowed_mask,
                loc_filter_active=False,
            )

        # Detection should not crash, it should just lack clip path
        assert len(detections) == 1
        assert detections[0].clip_path is None


@pytest.mark.unit
class TestWriteClipWholeOrNotAtAll:
    """A clip is renamed into place only when complete (bug hunt 2026-11-25)."""

    def test_a_written_clip_lands_under_its_name_and_no_temporary_file_stays(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.birdnet.service import write_clip

        dest = tmp_path / "rec_0_3000_Turdus.wav"
        assert write_clip(dest, np.zeros(INPUT_SR, dtype=np.float32), INPUT_SR) is True

        assert dest.stat().st_size > 0
        assert sorted(p.name for p in tmp_path.iterdir()) == [dest.name]

    def test_a_write_that_fails_half_way_leaves_no_file(self, tmp_path: Path) -> None:
        """The header is written first: a full disk used to leave a partial clip."""
        from silvasonic.birdnet import service as svc_module

        def full_disk(path: str, data: Any, samplerate: int) -> None:
            Path(path).write_bytes(b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 64)
            raise OSError(28, "No space left on device")

        dest = tmp_path / "rec_0_3000_Turdus.wav"
        with patch.object(svc_module.sf, "write", side_effect=full_disk):
            written = svc_module.write_clip(dest, np.zeros(10, dtype=np.float32), INPUT_SR)

        assert written is False
        assert list(tmp_path.iterdir()) == []

    def test_a_failed_rewrite_keeps_the_complete_clip_already_there(self, tmp_path: Path) -> None:
        from silvasonic.birdnet import service as svc_module

        dest = tmp_path / "rec_0_3000_Turdus.wav"
        dest.write_bytes(b"complete clip")
        with patch.object(
            svc_module.sf, "write", side_effect=OSError(28, "No space left on device")
        ):
            assert svc_module.write_clip(dest, np.zeros(10, dtype=np.float32), INPUT_SR) is False

        assert dest.read_bytes() == b"complete clip"
        assert sorted(p.name for p in tmp_path.iterdir()) == [dest.name]
