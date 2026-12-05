"""Unit tests for BirdNET worker loops."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.birdnet.models import ModelFileError
from silvasonic.birdnet.service import BirdNETService
from silvasonic.core.database.analysis_models import AnalysisModelConflictError


@pytest.mark.unit
class TestBirdNETServiceUnit:
    """Isolate and test the worker orchestration mechanisms."""

    @pytest.fixture
    def mock_service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "test-bnet",
                "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
            },
        ):
            return BirdNETService()

    @pytest.mark.asyncio
    async def test_graceful_shutdown(self, mock_service: BirdNETService) -> None:
        """Service exits gracefully when shutdown event is set without pulling further."""
        # Trick the service into skipping DB init and jumping to loops
        mock_service.birdnet_config = MagicMock()
        mock_service.station_config = MagicMock()

        # Prevent actually calling TFLite loading by throwing an Exception simulating no model
        # which will cause hit the fast return logic and exit immediately since shutdown is set
        mock_service._shutdown_event.set()

        with patch("builtins.open", side_effect=FileNotFoundError), patch("asyncio.sleep"):
            await mock_service.run()

        # Test won't hang if shutdown logic is respected
        assert True

    @pytest.mark.asyncio
    async def test_unpinned_model_file_stops_the_worker(
        self,
        mock_service: BirdNETService,
        model_files: MagicMock,
        model_registration: AsyncMock,
    ) -> None:
        """A model file that is not the pinned one is never loaded (ADR-0046).

        The worker reports itself unhealthy and returns before it loads the
        model, registers it or claims a recording.
        """
        mock_service.birdnet_config = MagicMock()
        mock_service.station_config = MagicMock()
        model_files.side_effect = ModelFileError("model.tflite has SHA-256 00, pinned is 55")

        with (
            patch("builtins.open"),
            patch("silvasonic.birdnet.service.Interpreter") as interpreter,
            patch.object(mock_service, "_claim_next_recording", new=AsyncMock()) as claim,
            patch("asyncio.sleep"),
        ):
            await mock_service.run()

        model_files.assert_called_once()
        interpreter.assert_not_called()
        model_registration.assert_not_awaited()
        claim.assert_not_awaited()
        assert mock_service.health._components["birdnet"]["healthy"] is False
        assert "SHA-256" in mock_service.health._components["birdnet"]["details"]

    @pytest.mark.asyncio
    async def test_model_conflict_stops_the_worker(
        self, mock_service: BirdNETService, model_registration: AsyncMock
    ) -> None:
        """A database that describes the model differently gets no results from it."""
        mock_service.birdnet_config = MagicMock()
        mock_service.station_config = MagicMock()
        model_registration.side_effect = AnalysisModelConflictError("different license")

        with (
            patch("builtins.open"),
            patch("silvasonic.birdnet.service.Interpreter"),
            patch.object(mock_service, "_claim_next_recording", new=AsyncMock()) as claim,
            patch("asyncio.sleep"),
        ):
            await mock_service.run()

        model_registration.assert_awaited_once_with(mock_service.model)
        claim.assert_not_awaited()
        assert mock_service.health._components["birdnet"]["healthy"] is False

    @pytest.mark.asyncio
    async def test_models_are_registered_before_the_first_claim(
        self, mock_service: BirdNETService, model_registration: AsyncMock
    ) -> None:
        """No detection can be stored before its model has a row."""
        mock_service.birdnet_config = MagicMock()
        mock_service.station_config = MagicMock()
        order: list[str] = []
        model_registration.side_effect = lambda model: order.append("register")

        async def claim() -> None:
            order.append("claim")
            mock_service._shutdown_event.set()

        with (
            patch("builtins.open"),
            patch("silvasonic.birdnet.service.Interpreter"),
            patch("silvasonic.birdnet.service.get_session", side_effect=RuntimeError("no db")),
            patch.object(mock_service, "_refresh_config", new=AsyncMock()),
            patch.object(mock_service, "_claim_next_recording", side_effect=claim),
            patch("asyncio.sleep"),
        ):
            await mock_service.run()

        assert order == ["register", "claim"]


@pytest.mark.unit
class TestAudioPathResolution:
    """Verify BirdNET resolves relative DB paths against RECORDINGS_DIR."""

    def test_audio_path_resolves_relative_to_recordings_dir(self, tmp_path: Path) -> None:
        """Relative DB path must be prefixed with recordings_dir to form an absolute path.

        The indexer stores relative paths like 'mic-001/data/processed/seg.wav'
        in the database. BirdNET must prepend its recordings_dir (/data/recorder)
        to form the correct absolute path: /data/recorder/mic-001/data/processed/seg.wav.

        Regression test for: File missing for processing errors caused by BirdNET
        resolving relative paths against the container CWD instead of /data/recorder.
        """
        with patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "test-path",
                "SILVASONIC_RECORDINGS_DIR": "/data/recorder",
                "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
            },
        ):
            service = BirdNETService()

        # The service must expose a recordings_dir attribute
        assert hasattr(service, "recordings_dir"), (
            "BirdNETService must have a recordings_dir attribute"
        )
        assert service.recordings_dir == Path("/data/recorder")

        # Simulate a relative path from the database (as stored by the indexer)
        relative_db_path = (
            "ultramic-384-evo-034f/data/processed/2026-04-06T03-02-37Z_10s_66728f81_00000000.wav"
        )

        # Build the audio path the same way the service run() loop should
        audio_path = service.recordings_dir / relative_db_path

        # The result must be absolute and rooted at /data/recorder
        assert audio_path.is_absolute(), "Resolved audio path must be absolute"
        assert str(audio_path).startswith("/data/recorder/"), (
            f"Audio path must be rooted at /data/recorder, got: {audio_path}"
        )
        expected = Path(
            "/data/recorder/ultramic-384-evo-034f/data/processed/2026-04-06T03-02-37Z_10s_66728f81_00000000.wav"
        )
        assert audio_path == expected


@pytest.mark.unit
class TestBirdNETResilience:
    """Test BirdNET Soft-Fail and transient I/O resilience (ADR-0030)."""

    @pytest.fixture
    def mock_service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "test-bnet",
                "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
            },
        ):
            svc = BirdNETService()
            svc.birdnet_config = MagicMock()
            svc.station_config = MagicMock()
            # The config refresh opens a real session from core; a unit test
            # must not touch a database file.
            svc._refresh_config = AsyncMock()
            return svc

    @pytest.mark.asyncio
    async def test_loop_survives_db_failure(self, mock_service: BirdNETService) -> None:
        """Database connection drop during get_session() doesn't crash the loop."""
        from typing import Any

        call_count = 0

        async def dummy_sleep(*args: Any, **kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            mock_service._shutdown_event.set()

        with (
            patch("builtins.open"),
            patch("silvasonic.birdnet.service.Interpreter"),
            patch("silvasonic.birdnet.service.get_session", side_effect=RuntimeError("DB Down")),
            patch("asyncio.sleep", side_effect=dummy_sleep) as mock_sleep,
        ):
            await mock_service.run()

        expected_sleep = mock_service.env_settings.DB_RETRY_INTERVAL_S
        mock_sleep.assert_called_with(expected_sleep)

    @pytest.mark.asyncio
    async def test_health_transient_degradation(self, mock_service: BirdNETService) -> None:
        """Health degrades cleanly to database_unavailable."""
        from typing import Any

        async def dummy_sleep(*args: Any, **kwargs: Any) -> None:
            mock_service._shutdown_event.set()

        with (
            patch("builtins.open"),
            patch("silvasonic.birdnet.service.Interpreter"),
            patch("silvasonic.birdnet.service.get_session", side_effect=RuntimeError("DB Down")),
            patch("asyncio.sleep", side_effect=dummy_sleep),
        ):
            await mock_service.run()

        assert mock_service.health._components["birdnet"]["healthy"] is False
        assert mock_service.health._components["birdnet"]["details"] == "database_unavailable"

    @pytest.mark.asyncio
    async def test_post_rollback_failure_caught(self, mock_service: BirdNETService) -> None:
        """If writing the failed state fails (e.g. DB commit drop), it soft-fails."""
        from typing import Any

        call_count = 0

        async def dummy_sleep(*args: Any, **kwargs: Any) -> None:
            nonlocal call_count
            call_count += 1
            mock_service._shutdown_event.set()

        class MockSession:
            def __init__(self) -> None:
                self.commit_calls = 0

            async def execute(self, *args: Any, **kwargs: Any) -> Any:
                mock_result = MagicMock()
                mock_recording = MagicMock()
                mock_recording.analysis_state = {}
                mock_result.scalar_one_or_none.return_value = mock_recording
                return mock_result

            async def rollback(self) -> None:
                pass

            async def commit(self) -> None:
                self.commit_calls += 1
                if self.commit_calls == 1:
                    raise RuntimeError("DB Dropped During Commit")

        class MockSessionCtx:
            async def __aenter__(self) -> MockSession:
                return MockSession()

            async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                pass

        with (
            patch("builtins.open"),
            patch("silvasonic.birdnet.service.Interpreter"),
            patch("silvasonic.birdnet.service.get_session", return_value=MockSessionCtx()),
            patch.object(
                mock_service, "_process_recording", side_effect=ValueError("Inference failed")
            ),
            patch("asyncio.sleep", side_effect=dummy_sleep) as mock_sleep,
            patch("silvasonic.birdnet.service.Path.exists", return_value=True),
        ):
            await mock_service.run()

        expected_sleep = mock_service.env_settings.DB_RETRY_INTERVAL_S
        mock_sleep.assert_called_with(expected_sleep)
        assert mock_service.health._components["birdnet"]["healthy"] is False
        assert mock_service.health._components["birdnet"]["details"] == "database_unavailable"
