"""Unit tests for BirdNET worker loops."""

import asyncio
import contextlib
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from silvasonic.birdnet.labels import LabelTable
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_10K_BNL, ModelFileError
from silvasonic.birdnet.service import BirdNETService
from silvasonic.birdnet.species import ModelLabel
from silvasonic.core.database.analysis_models import AnalysisModelConflictError
from silvasonic.core.database.pull import MAX_ATTEMPTS, ClaimLostError
from silvasonic.core.schemas.analysis import REASON_ATTEMPTS_EXHAUSTED
from silvasonic.core.schemas.settings import BirdnetSettings
from silvasonic.test_utils.loops import budgeted
from sqlalchemy.exc import OperationalError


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
    async def test_graceful_shutdown(
        self, mock_service: BirdNETService, model_runtime: SimpleNamespace
    ) -> None:
        """Service ends when the shutdown event is set, without pulling further."""
        # Trick the service into skipping DB init and jumping to loops
        mock_service.birdnet_config = BirdnetSettings()
        mock_service.station_config = MagicMock()

        # No model loads: the worker holds, and the shutdown is already set
        mock_service._shutdown_event.set()
        model_runtime.load_engine.side_effect = FileNotFoundError

        await mock_service.run()

        assert mock_service.health._components["birdnet"]["healthy"] is False

    @pytest.mark.asyncio
    async def test_unpinned_model_file_holds_the_worker(
        self,
        mock_service: BirdNETService,
        model_files: MagicMock,
        model_registration: AsyncMock,
        model_runtime: SimpleNamespace,
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        """A model file that is not the pinned one is never loaded (ADR-0046).

        The worker reports itself unhealthy and holds, before it loads the
        model, registers it or claims a recording, until it is stopped: a
        return would end the container, and the Controller would create it
        again within seconds.
        """
        mock_service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        mock_service.station_config = MagicMock()
        model_files.side_effect = ModelFileError("model.onnx has SHA-256 00, pinned is 55")
        stop_soon(mock_service)

        with patch.object(mock_service, "_claim_next_recording", new=AsyncMock()) as claim:
            await mock_service.run()

        assert mock_service._shutdown_event.is_set(), "run() returned before it was stopped"

        model_files.assert_called_once()
        model_runtime.load_engine.assert_not_called()
        model_registration.assert_not_awaited()
        claim.assert_not_awaited()
        assert mock_service.health._components["birdnet"]["healthy"] is False
        assert "SHA-256" in mock_service.health._components["birdnet"]["details"]

    @pytest.mark.asyncio
    async def test_model_conflict_holds_the_worker(
        self,
        mock_service: BirdNETService,
        model_registration: AsyncMock,
        stop_soon: Callable[[BirdNETService], None],
    ) -> None:
        """A database that describes the model differently gets no results from it."""
        mock_service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        mock_service.station_config = MagicMock()
        model_registration.side_effect = AnalysisModelConflictError("different license")
        stop_soon(mock_service)

        with patch.object(mock_service, "_claim_next_recording", new=AsyncMock()) as claim:
            await mock_service.run()

        assert mock_service._shutdown_event.is_set(), "run() returned before it was stopped"

        model_registration.assert_awaited_once_with(BIRDNET_PLUS_V3_0_10K_BNL)
        claim.assert_not_awaited()
        assert mock_service.health._components["birdnet"]["healthy"] is False

    @pytest.mark.asyncio
    async def test_models_are_registered_before_the_first_claim(
        self,
        mock_service: BirdNETService,
        model_registration: AsyncMock,
        loop_wait: Callable[..., AsyncMock],
    ) -> None:
        """No detection can be stored before its model has a row."""
        mock_service.birdnet_config = BirdnetSettings()
        mock_service.station_config = MagicMock()
        order: list[str] = []
        model_registration.side_effect = lambda model: order.append("register")

        async def claim() -> None:
            order.append("claim")
            mock_service._shutdown_event.set()

        with (
            patch("silvasonic.birdnet.service.get_session", side_effect=RuntimeError("no db")),
            patch.object(mock_service, "_refresh_config", new=AsyncMock()),
            patch.object(mock_service, "_claim_next_recording", side_effect=claim),
        ):
            loop_wait(mock_service)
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
            svc.birdnet_config = BirdnetSettings()
            svc.station_config = MagicMock()
            # The config refresh opens a real session from core; a unit test
            # must not touch a database file.
            svc._refresh_config = AsyncMock()
            return svc

    @pytest.mark.asyncio
    async def test_loop_survives_db_failure(self, mock_service: BirdNETService) -> None:
        """Database connection drop during get_session() doesn't crash the loop."""
        call_count = 0

        async def dummy_wait(*args: Any, **kwargs: Any) -> bool:
            nonlocal call_count
            call_count += 1
            mock_service._shutdown_event.set()
            return True

        with (
            patch("silvasonic.birdnet.service.get_session", side_effect=RuntimeError("DB Down")),
            patch(
                "silvasonic.birdnet.service.wait_or_shutdown", side_effect=dummy_wait
            ) as mock_wait,
        ):
            await mock_service.run()

        expected_sleep = mock_service.env_settings.DB_RETRY_INTERVAL_S
        mock_wait.assert_called_with(mock_service._shutdown_event, expected_sleep)

    @pytest.mark.asyncio
    async def test_health_transient_degradation(self, mock_service: BirdNETService) -> None:
        """Health degrades cleanly to database_unavailable."""

        async def dummy_wait(*args: Any, **kwargs: Any) -> bool:
            mock_service._shutdown_event.set()
            return True

        with (
            patch("silvasonic.birdnet.service.get_session", side_effect=RuntimeError("DB Down")),
            patch("silvasonic.birdnet.service.wait_or_shutdown", side_effect=dummy_wait),
        ):
            await mock_service.run()

        assert mock_service.health._components["birdnet"]["healthy"] is False
        assert mock_service.health._components["birdnet"]["details"] == "database_unavailable"

    @pytest.mark.asyncio
    async def test_post_rollback_failure_caught(self, mock_service: BirdNETService) -> None:
        """If writing the failed state fails (e.g. DB commit drop), it soft-fails."""
        call_count = 0

        async def dummy_wait(*args: Any, **kwargs: Any) -> bool:
            nonlocal call_count
            call_count += 1
            mock_service._shutdown_event.set()
            return True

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
            patch("silvasonic.birdnet.service.get_session", return_value=MockSessionCtx()),
            patch.object(
                mock_service, "_process_recording", side_effect=ValueError("Inference failed")
            ),
            patch(
                "silvasonic.birdnet.service.wait_or_shutdown", side_effect=dummy_wait
            ) as mock_wait,
            patch("silvasonic.birdnet.service.Path.exists", return_value=True),
        ):
            await mock_service.run()

        expected_sleep = mock_service.env_settings.DB_RETRY_INTERVAL_S
        mock_wait.assert_called_with(mock_service._shutdown_event, expected_sleep)
        assert mock_service.health._components["birdnet"]["healthy"] is False
        assert mock_service.health._components["birdnet"]["details"] == "database_unavailable"


def _claimed(attempt: int | None) -> MagicMock:
    """A claimed recording whose claim is the ``attempt``-th (``None``: not counted)."""
    claim: dict[str, Any] = {"state": "running", "claimed_at": "2026-06-15T06:00:11.000000Z"}
    if attempt is not None:
        claim["attempt"] = attempt
    recording = MagicMock()
    recording.id = "rec"
    recording.started_at = datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC)
    recording.processed_path = "mic/data/processed/seg.wav"
    recording.analysis_state = {"birdnet": claim}
    return recording


@pytest.mark.unit
@pytest.mark.asyncio
class TestLoopPacing:
    """The loop never goes round without either analysing or waiting a real interval."""

    @pytest.fixture
    def service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {"SILVASONIC_INSTANCE_ID": "test-bnet", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
        ):
            svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = MagicMock()
        svc._refresh_config = AsyncMock()
        return svc

    async def test_an_empty_queue_waits_the_polling_interval(
        self, service: BirdNETService, loop_wait: Callable[..., AsyncMock]
    ) -> None:
        """Nothing to claim, three times: three waits of the polling interval."""
        with patch.object(service, "_claim_next_recording", new=AsyncMock(side_effect=budgeted())):
            wait = loop_wait(service, shutdown_after=3)
            await service.run()

        interval = service.env_settings.POLLING_INTERVAL_S
        assert interval > 0
        assert [c.args for c in wait.await_args_list] == [(service._shutdown_event, interval)] * 3

    async def test_a_database_error_waits_the_retry_interval(
        self, service: BirdNETService, loop_wait: Callable[..., AsyncMock]
    ) -> None:
        """Every failed cycle waits the retry interval before the next."""
        with patch.object(
            service,
            "_claim_next_recording",
            new=AsyncMock(side_effect=budgeted(RuntimeError("locked"))),
        ):
            wait = loop_wait(service, shutdown_after=3)
            await service.run()

        interval = service.env_settings.DB_RETRY_INTERVAL_S
        assert interval > 0
        assert [c.args for c in wait.await_args_list] == [(service._shutdown_event, interval)] * 3


@pytest.mark.unit
@pytest.mark.asyncio
class TestAttempts:
    """A recording that never finishes is given up after MAX_ATTEMPTS claims."""

    @pytest.fixture
    def service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {"SILVASONIC_INSTANCE_ID": "test-bnet", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
        ):
            svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = MagicMock()
        svc._refresh_config = AsyncMock()
        return svc

    async def _run(
        self, service: BirdNETService, recording: MagicMock, loop_wait: Callable[..., AsyncMock]
    ) -> tuple[AsyncMock, AsyncMock]:
        """Claim ``recording`` once, then find the queue empty; return process and finish."""
        process = AsyncMock(return_value=[])
        finish = AsyncMock()
        with (
            patch.object(
                service,
                "_claim_next_recording",
                new=AsyncMock(side_effect=budgeted([recording, None])),
            ),
            patch.object(service, "_process_recording", new=process),
            patch.object(service, "_finish_recording", new=finish),
            patch.object(service, "_previous_segment_path", new=AsyncMock(return_value=None)),
            patch.object(service, "_get_allowed_species_mask", return_value=(MagicMock(), False)),
            patch("silvasonic.birdnet.service.Path.exists", return_value=True),
        ):
            loop_wait(service)
            await service.run()
        return process, finish

    async def test_the_claim_after_the_last_attempt_gives_up(
        self, service: BirdNETService, loop_wait: Callable[..., AsyncMock]
    ) -> None:
        """Not analysed again: ``failed`` with ``attempts_exhausted``, counted as an error."""
        process, finish = await self._run(service, _claimed(MAX_ATTEMPTS + 1), loop_wait)

        process.assert_not_awaited()
        [call] = finish.await_args_list
        assert call.args[1].state == "failed"
        assert call.args[1].reason == REASON_ATTEMPTS_EXHAUSTED
        assert service.stats.total_errors == 1

    @pytest.mark.parametrize("attempt", [None, 1, MAX_ATTEMPTS])
    async def test_a_claim_within_the_attempts_is_analysed(
        self,
        service: BirdNETService,
        loop_wait: Callable[..., AsyncMock],
        attempt: int | None,
    ) -> None:
        """Up to the last attempt, a taken-over claim is analysed like a new one."""
        process, finish = await self._run(service, _claimed(attempt), loop_wait)

        process.assert_awaited_once()
        [call] = finish.await_args_list
        assert call.args[1].state == "done"


@pytest.mark.unit
@pytest.mark.asyncio
class TestOrderlyStop:
    """A stop in the middle of an analysis gives the claim back without counting it."""

    @pytest.fixture
    def service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {"SILVASONIC_INSTANCE_ID": "test-bnet", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
        ):
            svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = MagicMock()
        svc._refresh_config = AsyncMock()
        return svc

    async def test_a_cancelled_analysis_releases_its_claim(self, service: BirdNETService) -> None:
        """The cancel reaches run() unchanged; the claim is released, nothing is finished."""
        recording = _claimed(2)
        release = AsyncMock()
        finish = AsyncMock()
        with (
            patch.object(
                service, "_claim_next_recording", new=AsyncMock(side_effect=budgeted([recording]))
            ),
            patch.object(
                service, "_process_recording", new=AsyncMock(side_effect=asyncio.CancelledError)
            ),
            patch.object(service, "_finish_recording", new=finish),
            patch.object(service, "_previous_segment_path", new=AsyncMock(return_value=None)),
            patch.object(service, "_get_allowed_species_mask", return_value=(MagicMock(), False)),
            patch("silvasonic.birdnet.service.Path.exists", return_value=True),
            patch("silvasonic.birdnet.service.release", new=release),
            pytest.raises(asyncio.CancelledError),
        ):
            await service.run()

        release.assert_awaited_once_with("birdnet", "rec", claimed_at="2026-06-15T06:00:11.000000Z")
        finish.assert_not_awaited()

    async def test_a_failed_release_still_stops(self, service: BirdNETService) -> None:
        """A locked database at the stop: the claim stays and counts, the stop goes on."""
        with (
            patch("silvasonic.birdnet.service.release", new=AsyncMock(side_effect=OSError("io"))),
            patch("silvasonic.birdnet.service.log") as log,
        ):
            await service._release_claim(MagicMock())

        assert log.warning.call_args.args[0] == "birdnet.claim_release_failed"

    async def test_a_claim_lost_by_the_stop_is_left_to_its_holder(
        self, service: BirdNETService
    ) -> None:
        """Another worker holds the recording by now: its claim stays, the stop goes on."""
        lost = ClaimLostError("birdnet", uuid.UUID(int=1))
        with (
            patch("silvasonic.birdnet.service.release", new=AsyncMock(side_effect=lost)),
            patch("silvasonic.birdnet.service.log") as log,
        ):
            await service._release_claim(_claimed(1))

        assert log.warning.call_args.args[0] == "birdnet.claim_lost"


@pytest.mark.unit
@pytest.mark.asyncio
class TestLostClaim:
    """A claim taken over meanwhile: the result is dropped and the loop goes on."""

    @pytest.fixture
    def service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {"SILVASONIC_INSTANCE_ID": "test-bnet", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
        ):
            svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = MagicMock()
        svc._refresh_config = AsyncMock()
        return svc

    async def test_the_result_is_dropped_and_the_next_claim_follows(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        loop_wait: Callable[..., AsyncMock],
    ) -> None:
        """Not counted, no error, nothing handed on, no wait for the database."""
        model_runtime.read_label_table.return_value = LabelTable(
            labels=(
                ModelLabel(
                    label="Turdus merula_Eurasian Blackbird",
                    scientific_name="Turdus merula",
                    category="bird",
                    common_names={"en": "Eurasian Blackbird"},
                ),
            ),
            geo_index=np.array([0], dtype=np.int64),
        )
        detection = SimpleNamespace(label="Turdus merula_Eurasian Blackbird")
        claim = AsyncMock(side_effect=budgeted([_claimed(1), None]))
        finish = AsyncMock(side_effect=ClaimLostError("birdnet", uuid.UUID(int=1)))
        with (
            patch.object(service, "_claim_next_recording", new=claim),
            patch.object(service, "_process_recording", new=AsyncMock(return_value=[detection])),
            patch.object(service, "_finish_recording", new=finish),
            patch.object(service, "_previous_segment_path", new=AsyncMock(return_value=None)),
            patch.object(service, "_get_allowed_species_mask", return_value=(MagicMock(), False)),
            patch("silvasonic.birdnet.service.register_species", new=AsyncMock()),
            patch("silvasonic.birdnet.service.Path.exists", return_value=True),
            patch("silvasonic.birdnet.service.log") as log,
        ):
            wait = loop_wait(service)
            await service.run()

        finish.assert_awaited_once()
        assert claim.await_count == 2
        assert (service.stats.total_analyzed, service.stats.total_errors) == (0, 0)
        warnings = [call.args[0] for call in log.warning.call_args_list]
        assert "birdnet.claim_lost" in warnings
        assert "birdnet.db_cycle_failed" not in warnings
        polling = service.env_settings.POLLING_INTERVAL_S
        assert [call.args for call in wait.await_args_list] == [(service._shutdown_event, polling)]


def _locked() -> OperationalError:
    """What a write against a locked SQLite file raises."""
    return OperationalError("UPDATE recordings", {}, Exception("database is locked"))


@pytest.mark.unit
@pytest.mark.asyncio
class TestDatabaseErrorsDuringAnAnalysis:
    """A database error after the claim is no analysis error: a soft fail, never ``failed``."""

    @pytest.fixture
    def service(self, tmp_path: Path) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {"SILVASONIC_INSTANCE_ID": "test-bnet", "SILVASONIC_WORKSPACE_DIR": str(tmp_path)},
        ):
            svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = MagicMock()
        svc._refresh_config = AsyncMock()
        return svc

    async def _run(
        self,
        service: BirdNETService,
        loop_wait: Callable[..., AsyncMock],
        *,
        process: AsyncMock,
        finish: AsyncMock,
        register: AsyncMock | None = None,
    ) -> AsyncMock:
        """Claim one recording, then find the queue empty; return the wait mock."""
        with (
            patch.object(
                service,
                "_claim_next_recording",
                new=AsyncMock(side_effect=budgeted([_claimed(1), None])),
            ),
            patch.object(service, "_process_recording", new=process),
            patch.object(service, "_finish_recording", new=finish),
            patch.object(service, "_previous_segment_path", new=AsyncMock(return_value=None)),
            patch.object(service, "_get_allowed_species_mask", return_value=(MagicMock(), False)),
            patch("silvasonic.birdnet.service.register_species", new=register or AsyncMock()),
            patch("silvasonic.birdnet.service.Path.exists", return_value=True),
        ):
            wait = loop_wait(service)
            await service.run()
        return wait

    def _assert_soft_fail(self, service: BirdNETService, wait: AsyncMock) -> None:
        assert [c.args for c in wait.await_args_list] == [
            (service._shutdown_event, service.env_settings.DB_RETRY_INTERVAL_S)
        ]
        assert service.health._components["birdnet"]["healthy"] is False
        assert service.health._components["birdnet"]["details"] == "database_unavailable"
        assert service.stats.total_errors == 0, "not counted as an analysis error"

    async def test_storing_the_result_fails(
        self, service: BirdNETService, loop_wait: Callable[..., AsyncMock]
    ) -> None:
        """The result is tried once; no second write stores ``failed`` over the claim."""
        finish = AsyncMock(side_effect=_locked())
        wait = await self._run(
            service, loop_wait, process=AsyncMock(return_value=[]), finish=finish
        )

        [call] = finish.await_args_list
        assert call.args[1].state == "done"
        self._assert_soft_fail(service, wait)

    async def test_registering_the_species_fails(
        self,
        service: BirdNETService,
        model_runtime: SimpleNamespace,
        loop_wait: Callable[..., AsyncMock],
    ) -> None:
        """Nothing is stored: the claim stays ``running`` for the next attempt."""
        model_runtime.read_label_table.return_value = LabelTable(
            labels=(
                ModelLabel(
                    label="Turdus merula_Eurasian Blackbird",
                    scientific_name="Turdus merula",
                    category="bird",
                    common_names={"en": "Eurasian Blackbird"},
                ),
            ),
            geo_index=np.array([0], dtype=np.int64),
        )
        detection = MagicMock(label="Turdus merula_Eurasian Blackbird")
        finish = AsyncMock()
        wait = await self._run(
            service,
            loop_wait,
            process=AsyncMock(return_value=[detection]),
            finish=finish,
            register=AsyncMock(side_effect=_locked()),
        )

        finish.assert_not_awaited()
        self._assert_soft_fail(service, wait)

    async def test_an_analysis_error_is_still_stored_as_failed(
        self, service: BirdNETService, loop_wait: Callable[..., AsyncMock]
    ) -> None:
        """The contrast: an error of the analysis itself ends the recording ``failed``."""
        finish = AsyncMock()
        await self._run(
            service,
            loop_wait,
            process=AsyncMock(side_effect=ValueError("bad frame")),
            finish=finish,
        )

        [call] = finish.await_args_list
        assert call.args[1].state == "failed"
        assert service.stats.total_errors == 1


@pytest.mark.unit
@pytest.mark.asyncio
class TestShutdownInterruptsWaits:
    """Shutdown requested mid-wait ends run() at once instead of waiting out the interval."""

    @staticmethod
    def _service(
        tmp_path: Path,
        *,
        polling_interval_s: float = 30.0,
        db_retry_interval_s: float = 30.0,
    ) -> BirdNETService:
        with patch.dict(
            "os.environ",
            {
                "SILVASONIC_INSTANCE_ID": "test-bnet",
                "SILVASONIC_WORKSPACE_DIR": str(tmp_path),
                "SILVASONIC_POLLING_INTERVAL_S": str(polling_interval_s),
                "SILVASONIC_DB_RETRY_INTERVAL_S": str(db_retry_interval_s),
            },
        ):
            svc = BirdNETService()
        svc.birdnet_config = BirdnetSettings()
        svc.station_config = MagicMock()
        svc._refresh_config = AsyncMock()
        return svc

    async def test_shutdown_during_idle_wait_ends_run_within_half_second(
        self, tmp_path: Path
    ) -> None:
        service = self._service(tmp_path, polling_interval_s=30.0)
        assert service.env_settings.POLLING_INTERVAL_S == 30.0
        polled = asyncio.Event()

        async def claim_none() -> None:
            polled.set()
            return None

        with patch.object(service, "_claim_next_recording", side_effect=claim_none):
            task = asyncio.create_task(service.run())
            try:
                await asyncio.wait_for(polled.wait(), timeout=2.0)
                await asyncio.sleep(0.02)
                assert not task.done(), "run() should still be waiting in the idle poll"
                started = time.monotonic()
                service._shutdown_event.set()
                await asyncio.wait_for(task, timeout=0.5)
                assert time.monotonic() - started < 0.5
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def test_shutdown_during_db_retry_wait_ends_run_within_half_second(
        self, tmp_path: Path
    ) -> None:
        service = self._service(tmp_path, db_retry_interval_s=30.0)
        assert service.env_settings.DB_RETRY_INTERVAL_S == 30.0
        failed = asyncio.Event()

        async def fail_claim() -> None:
            failed.set()
            raise _locked()

        with patch.object(service, "_claim_next_recording", side_effect=fail_claim):
            task = asyncio.create_task(service.run())
            try:
                await asyncio.wait_for(failed.wait(), timeout=2.0)
                await asyncio.sleep(0.02)
                assert not task.done(), "run() should still be waiting in the DB retry"
                assert service.health.get_status()["components"]["birdnet"]["healthy"] is False
                started = time.monotonic()
                service._shutdown_event.set()
                await asyncio.wait_for(task, timeout=0.5)
                assert time.monotonic() - started < 0.5
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    async def test_shutdown_during_model_registration_retry_ends_run_within_half_second(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        model_registration: AsyncMock,
    ) -> None:
        service = self._service(tmp_path, db_retry_interval_s=30.0)
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")
        assert service.env_settings.DB_RETRY_INTERVAL_S == 30.0
        failed = asyncio.Event()

        async def fail_register(_model: Any) -> None:
            failed.set()
            raise _locked()

        model_registration.side_effect = fail_register

        task = asyncio.create_task(service.run())
        try:
            await asyncio.wait_for(failed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            assert not task.done(), "run() should still be waiting to retry model registration"
            assert service.health.get_status()["components"]["birdnet"]["healthy"] is False
            started = time.monotonic()
            service._shutdown_event.set()
            await asyncio.wait_for(task, timeout=0.5)
            assert time.monotonic() - started < 0.5
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert model_registration.await_count == 1
        assert model_runtime.load_engine.call_count == 1

    async def test_shutdown_while_registration_attempt_fails_skips_fallback(
        self,
        tmp_path: Path,
        model_runtime: SimpleNamespace,
        model_registration: AsyncMock,
    ) -> None:
        """Shutdown arriving during a failing DB registration exits without fallback."""
        service = self._service(tmp_path, db_retry_interval_s=30.0)
        service.birdnet_config = BirdnetSettings(model="birdnet-plus-3.0-10k-bnl")

        async def fail_during_shutdown(_model: Any) -> None:
            service._shutdown_event.set()
            raise _locked()

        model_registration.side_effect = fail_during_shutdown
        with patch("silvasonic.birdnet.service.log") as log:
            await asyncio.wait_for(service.run(), timeout=0.5)

        assert model_registration.await_count == 1
        assert model_runtime.load_engine.call_count == 1
        error_events = [call.args[0] for call in log.error.call_args_list]
        assert "birdnet.init_failed" not in error_events

    async def test_without_shutdown_the_idle_wait_lasts_the_full_interval(
        self, tmp_path: Path
    ) -> None:
        service = self._service(tmp_path, polling_interval_s=0.15)
        timestamps: list[float] = []

        async def claim_twice() -> None:
            timestamps.append(time.monotonic())
            if len(timestamps) >= 2:
                service._shutdown_event.set()
            return None

        with patch.object(service, "_claim_next_recording", side_effect=claim_twice):
            await asyncio.wait_for(service.run(), timeout=2.0)

        assert len(timestamps) == 2
        assert timestamps[1] - timestamps[0] >= 0.14
