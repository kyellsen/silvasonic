"""Unit tests for the bat worker's loop; database and model are faked."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import itertools
import os
import time
import uuid
import weakref
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from silvasonic.analysis import worker as worker_module
from silvasonic.bats import service as service_module
from silvasonic.bats.model import ModelFileError
from silvasonic.bats.selftest import SelfTestError, SelfTestResult
from silvasonic.bats.service import HOUSEKEEPING_INTERVAL_S, SKIP_BATCH, BatsService
from silvasonic.bats.spectrogram import SAMPLE_RATE
from silvasonic.core.database.analysis_models import AnalysisModelConflictError
from silvasonic.core.database.pull import MAX_ATTEMPTS, ClaimLostError
from silvasonic.core.schemas.analysis import CLAIM_LEASE
from silvasonic.core.schemas.bats import BatsDetectionDetails, BatsSettings
from sqlalchemy.exc import OperationalError

PIPISTRELLE = "Pipistrellus pipistrellus"
#: What the self-test returns for the real weights on a sound machine.
PASSED = SelfTestResult(segment_deviation=3e-6, logit_deviation=5e-6, blas_core="Haswell")


def _service(tmp_path: Path, model: Any = None) -> BatsService:
    with patch.dict(
        "os.environ",
        {
            "SILVASONIC_INSTANCE_ID": "test-bats",
            "SILVASONIC_WORKSPACE_DIR": str(tmp_path / "bats"),
            "SILVASONIC_RECORDINGS_DIR": str(tmp_path / "recorder"),
            "SILVASONIC_BATS_MODEL_DIR": str(tmp_path / "models"),
            "SILVASONIC_POLLING_INTERVAL_S": "0",
            "SILVASONIC_DB_RETRY_INTERVAL_S": "0",
        },
    ):
        service = BatsService(model=model)
    # The config refresh opens a real session; a unit test touches no database
    service._refresh_config = AsyncMock()
    return service


def _recording(raw_path: str = "mic/data/raw/seg.wav", attempt: int = 1) -> Any:
    return SimpleNamespace(
        id=uuid.UUID(int=42),
        raw_path=raw_path,
        started_at=datetime(2027, 4, 12, 20, 30, 0, tzinfo=UTC),
        sample_rate_hz=SAMPLE_RATE,
        analysis_state={
            "bats": {"state": "running", "claimed_at": "2027-04-12T20:40:00Z", "attempt": attempt}
        },
    )


@pytest.fixture
def pull() -> Iterator[SimpleNamespace]:
    """The database statements of the worker, faked."""
    with (
        patch.object(worker_module, "claim_next", new=AsyncMock(return_value=None)) as claim,
        patch.object(worker_module, "finish", new=AsyncMock()) as finish,
        patch.object(service_module, "mark_skipped", new=AsyncMock(return_value=0)) as skip,
        patch.object(service_module, "count_pending", new=AsyncMock(return_value=0)) as count,
        patch.object(service_module, "register_species", new=AsyncMock()) as species,
        patch.object(
            service_module, "register_model", new=AsyncMock(return_value="fake-bat-0-0-abababab")
        ) as model,
    ):
        yield SimpleNamespace(
            claim=claim, finish=finish, skip=skip, count=count, species=species, model=model
        )


def _stop_after(service: BatsService, mock: AsyncMock, calls: int, result: Any = None) -> None:
    """Let ``mock`` answer ``calls`` times, then request shutdown."""
    seen = 0

    async def side_effect(*args: Any, **kwargs: Any) -> Any:
        nonlocal seen
        seen += 1
        if seen >= calls:
            service._shutdown_event.set()
        return result(seen) if callable(result) else result

    mock.side_effect = side_effect


@pytest.mark.unit
class TestIdentity:
    """Names the rest of the system relies on (ADR-0010)."""

    def test_names(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        assert service.service_name == "bats"
        assert service.service_port == 9500
        assert service._config_sections == ["bats"]

    def test_paths(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        assert service.recordings_dir == tmp_path / "recorder"
        assert service.model_dir == tmp_path / "models"
        assert service.clips_dir == tmp_path / "bats" / "clips"
        assert service.clips_dir.is_dir()

    def test_defaults_before_the_database_answers(self, tmp_path: Path) -> None:
        """A station without a ``bats`` settings section runs on the defaults."""
        assert _service(tmp_path).bats_config == BatsSettings()


@pytest.mark.unit
class TestHeartbeat:
    """What the worker adds to its heartbeat."""

    def test_analysis_counters(self, tmp_path: Path) -> None:
        service = _service(tmp_path)
        service._backlog_pending = 42
        service.stats.total_analyzed = 10
        service.stats.total_hits = 15
        service.stats.total_errors = 2
        service.stats.total_duration_s = 5.0
        service.stats.total_silent = 6
        service.stats.total_skipped = 300
        service.stats.total_windows = 190
        service.stats.total_windows_active = 31

        analysis = service.get_extra_meta()["analysis"]
        assert analysis == {
            "backlog_pending": 42,
            "total_analyzed": 10,
            "total_detections": 15,
            "total_errors": 2,
            "avg_inference_ms": 500.0,
            "total_silent": 6,
            "total_skipped": 300,
            "windows_total": 190,
            "windows_active": 31,
        }

    def test_no_division_by_zero(self, tmp_path: Path) -> None:
        assert _service(tmp_path).get_extra_meta()["analysis"]["avg_inference_ms"] == 0.0

    def test_model_provenance_once_the_model_is_open(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        model = fake_classifier()
        service = _service(tmp_path, model=model)
        assert service.get_extra_meta()["model"] is None

        service._shutdown_event.set()
        asyncio.run(service.run())

        pull.model.assert_awaited_once_with(model.provenance)
        assert service.get_extra_meta()["model"] == {
            "id": "fake-bat-0-0-abababab",
            "name": "FAKE-BAT",
            "version": "0.0",
            "weights_sha256": "ab" * 32,
            "license": "CC0-1.0",
        }


@pytest.mark.unit
class TestModelStart:
    """Opening the model."""

    async def test_missing_weights_hold_the_worker(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """No model, nothing to do: report unhealthy and hold until stopped."""
        service = _service(tmp_path)
        service._shutdown_event.set()
        await service.run()

        pull.claim.assert_not_called()
        status = service.health.get_status()
        assert status["components"]["bats"]["healthy"] is False
        assert "not found" in status["components"]["bats"]["details"]

    async def test_model_is_opened_with_the_configured_threads(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path)
        service.bats_config = BatsSettings(thread_count=3)
        service._shutdown_event.set()
        with (
            patch.object(
                service_module, "BsgBatModel", return_value=fake_classifier()
            ) as open_model,
            patch.object(service_module, "self_test", return_value=PASSED),
        ):
            await service.run()
        open_model.assert_called_once_with(tmp_path / "models", 3)

    async def test_the_opened_model_is_self_tested_before_it_is_registered(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        model = fake_classifier()
        service = _service(tmp_path)
        service._shutdown_event.set()
        with (
            patch.object(service_module, "BsgBatModel", return_value=model),
            patch.object(service_module, "self_test", return_value=PASSED) as check,
        ):
            await service.run()
        check.assert_called_once_with(model)
        pull.model.assert_awaited_once_with(model.provenance)

    async def test_a_failed_self_test_holds_the_worker(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """Wrong arithmetic holds the worker as wrong weights do: no row, no claim."""
        service = _service(tmp_path)
        service._shutdown_event.set()
        # The fake's answers are not the golden logits: the real self-test refuses them
        with patch.object(service_module, "BsgBatModel", return_value=fake_classifier()):
            await service.run()

        pull.model.assert_not_called()
        pull.claim.assert_not_called()
        status = service.health.get_status()
        assert status["components"]["bats"]["healthy"] is False
        assert "self-test" in status["components"]["bats"]["details"]
        assert service.get_extra_meta()["model"] is None

    async def test_partial_clips_are_removed_before_the_first_claim(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        old = time.time() - 2 * CLAIM_LEASE.total_seconds()
        part = service.clips_dir / f".{uuid.uuid4()}_0_1024_Nyctalusnoctula.part.wav"
        orphan = service.clips_dir / f"{uuid.uuid4()}_0_1024_Nyctalusnoctula.wav"
        for path in (part, orphan):
            path.write_bytes(b"RIFF")
            os.utime(path, (old, old))
        left: list[bool] = []
        _stop_after(service, pull.claim, 1, result=lambda _: left.append(part.exists()))
        await service.run()
        assert left == [False]
        assert orphan.exists(), "a finished clip is the Janitor's, row or no row"

    async def test_a_failed_cleanup_does_not_stop_the_worker(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        _stop_after(service, pull.claim, 1)
        with patch.object(
            service_module, "remove_partial_clips", side_effect=OSError("read-only file system")
        ):
            await service.run()
        pull.claim.assert_awaited()

    async def test_a_given_classifier_is_not_self_tested(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        service._shutdown_event.set()
        with patch.object(service_module, "self_test") as check:
            await service.run()
        check.assert_not_called()

    async def test_wrong_weights_hold_the_worker(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path)
        service._shutdown_event.set()
        with patch.object(service_module, "BsgBatModel", side_effect=ModelFileError("wrong hash")):
            await service.run()
        pull.claim.assert_not_called()
        pull.model.assert_not_called()
        assert service.health.get_status()["components"]["bats"]["healthy"] is False

    async def test_a_conflicting_model_row_holds_the_worker(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """No result is stored under a row that describes another model (ADR-0046)."""
        pull.model.side_effect = AnalysisModelConflictError("recorded with a different license")
        service = _service(tmp_path, model=fake_classifier())
        service._shutdown_event.set()
        await service.run()

        pull.claim.assert_not_called()
        status = service.health.get_status()
        assert status["components"]["bats"]["healthy"] is False
        assert "different license" in status["components"]["bats"]["details"]
        assert service.get_extra_meta()["model"] is None

    @pytest.mark.parametrize(
        ("cause", "waits_in"), [("self-test", "hold"), ("model row", "hold"), ("runtime", "retry")]
    )
    async def test_a_waiting_worker_keeps_no_reference_to_the_failed_model(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, cause: str, waits_in: str
    ) -> None:
        """Its ONNX session would take up to 300 MB of the 512 MB for as long as it waits."""
        refs: list[weakref.ref[Any]] = []

        def open_model(*_: Any) -> Any:
            model = fake_classifier()
            refs.append(weakref.ref(model))
            return model

        def check(model: Any) -> SelfTestResult:
            if cause == "self-test":
                raise SelfTestError("the logits miss the golden values")
            if cause == "runtime":
                raise RuntimeError("ONNX Runtime could not allocate the arena")
            return PASSED

        alive: dict[str, bool] = {}

        async def still_alive() -> bool:
            """Whether a model outlives the first turns of the wait.

            The executor thread drops its finished task, which holds the
            model, only after it has woken the event loop, and the loop lets
            go of the failed future only once the step that raised has ended.
            """
            deadline = time.monotonic() + 2.0
            while any(ref() is not None for ref in refs):
                if time.monotonic() > deadline:
                    return True
                await asyncio.sleep(0.001)
            return False

        async def hold(component: str, details: str) -> None:
            alive["hold"] = await still_alive()

        async def wait(seconds: float) -> None:
            alive["retry"] = await still_alive()
            service._shutdown_event.set()

        if cause == "model row":
            pull.model.side_effect = AnalysisModelConflictError("recorded with a different license")
        service = _service(tmp_path)
        # The collector is off throughout: a model kept only by a reference
        # cycle would go in a collection the polling sets off, while a
        # waiting worker would keep it until the next one
        collecting = gc.isenabled()
        gc.disable()
        try:
            # Plain functions, not mocks: a mock would keep the model in its call list
            with (
                patch.object(service_module, "BsgBatModel", new=open_model),
                patch.object(service_module, "self_test", new=check),
                patch.object(service, "hold_unhealthy", new=hold),
                patch.object(service, "_wait_or_stop", new=wait),
            ):
                await service.run()
        finally:
            if collecting:
                gc.enable()
        assert len(refs) == 1
        assert alive == {waits_in: False}
        pull.claim.assert_not_called()

    async def test_a_start_error_that_is_not_permanent_is_tried_again(
        self,
        tmp_path: Path,
        fake_classifier: Any,
        pull: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A read error of the weights at boot does not keep the worker down."""
        monkeypatch.setattr(service_module, "INIT_RETRY_INTERVAL_S", 0.01)
        service = _service(tmp_path)
        _stop_after(service, pull.claim, 1)
        with (
            patch.object(
                service_module,
                "BsgBatModel",
                side_effect=[OSError(5, "Input/output error"), fake_classifier()],
            ) as open_model,
            patch.object(service_module, "self_test", return_value=PASSED),
        ):
            await service.run()
        assert open_model.call_count == 2
        pull.model.assert_awaited_once()
        pull.claim.assert_awaited()

    async def test_a_retrying_worker_reports_the_error_and_stops_when_asked(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path)
        with patch.object(
            service_module, "BsgBatModel", side_effect=OSError(5, "Input/output error")
        ) as open_model:
            task = asyncio.create_task(service.run())
            for _ in range(500):
                status = service.health.get_status()["components"].get("bats", {})
                if status.get("healthy") is False:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            assert not task.done()
            assert (
                "Input/output error" in service.health.get_status()["components"]["bats"]["details"]
            )
            assert open_model.call_count == 1, "the next attempt waits INIT_RETRY_INTERVAL_S"

            service._shutdown_event.set()
            await asyncio.wait_for(task, 5)
        pull.model.assert_not_called()
        pull.claim.assert_not_called()

    async def test_the_retry_wait_touches_the_watchdog_and_ends_on_a_stop(
        self, tmp_path: Path
    ) -> None:
        service = _service(tmp_path)
        with patch.object(service.health, "touch") as touch:
            started = time.monotonic()
            await service._wait_or_stop(0.05)
            assert time.monotonic() - started >= 0.05
            touch.assert_called()
            service._shutdown_event.set()
            started = time.monotonic()
            await service._wait_or_stop(60.0)
            assert time.monotonic() - started < 1.0

    async def test_a_held_worker_stays_until_it_is_stopped(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """Ending would make the Controller start it into the same failure, again and again."""
        service = _service(tmp_path)
        task = asyncio.create_task(service.run())
        for _ in range(500):
            if service.health.get_status()["components"].get("bats", {}).get("healthy") is False:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert not task.done()
        assert "not found" in service.health.get_status()["components"]["bats"]["details"]

        service._shutdown_event.set()
        await asyncio.wait_for(task, 5)
        pull.claim.assert_not_called()

    async def test_a_database_error_while_registering_is_waited_out(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """A locked database says nothing about the model: retried, never held."""
        pull.model.side_effect = [
            OperationalError("INSERT INTO analysis_models", {}, Exception("database is locked")),
            "fake-bat-0-0-abababab",
        ]
        service = _service(tmp_path, model=fake_classifier())
        _stop_after(service, pull.claim, 1)
        await service.run()
        assert pull.model.await_count == 2
        pull.claim.assert_awaited()

    async def test_shutdown_during_model_registration_retry_ends_run_within_half_second(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """Shutdown requested during the DB retry wait ends run() at once."""
        failed = asyncio.Event()

        async def fail_register(_info: Any) -> str:
            failed.set()
            raise OperationalError(
                "INSERT INTO analysis_models", {}, Exception("database is locked")
            )

        pull.model.side_effect = fail_register
        service = _service(tmp_path, model=fake_classifier())
        service.env_settings.DB_RETRY_INTERVAL_S = 30.0

        task = asyncio.create_task(service.run())
        try:
            await asyncio.wait_for(failed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            assert not task.done(), "run() should still be waiting to retry model registration"
            started = time.monotonic()
            service._shutdown_event.set()
            await asyncio.wait_for(task, timeout=0.5)
            assert time.monotonic() - started < 0.5
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert pull.model.await_count == 1
        pull.claim.assert_not_called()


@pytest.mark.unit
class TestLoop:
    """The worker's loop."""

    async def test_graceful_shutdown(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        service._shutdown_event.set()
        await service.run()
        pull.claim.assert_not_called()

    async def test_idle_poll_claims_384_khz_recordings_only(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        _stop_after(service, pull.claim, 2)
        await service.run()

        assert pull.claim.await_count == 2
        call = pull.claim.await_args
        assert call.args == ("bats",)
        assert call.kwargs["newest_first"] is False
        (condition,) = call.kwargs["where"]
        assert str(condition.compile(compile_kwargs={"literal_binds": True})) == (
            "recordings.sample_rate_hz = 384000"
        )

    async def test_processing_order(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        service.bats_config = BatsSettings(processing_order="newest_first")
        _stop_after(service, pull.claim, 1)
        await service.run()
        assert pull.claim.await_args.kwargs["newest_first"] is True

    async def test_loop_survives_a_database_error(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """Soft-fail (ADR-0030): degrade health, retry, recover."""
        service = _service(tmp_path, model=fake_classifier())
        seen_unhealthy: list[bool] = []

        def claim(attempt: int) -> None:
            if attempt == 1:
                raise RuntimeError("database is locked")
            seen_unhealthy.append(
                service.health.get_status()["components"]["bats"]["healthy"] is False
            )

        _stop_after(service, pull.claim, 2, result=claim)
        await service.run()

        assert pull.claim.await_count == 2
        assert seen_unhealthy == [False], "health recovers before the next claim"

    async def test_health_is_degraded_after_a_database_error(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())

        async def claim(*args: Any, **kwargs: Any) -> None:
            service._shutdown_event.set()
            raise RuntimeError("database is locked")

        pull.claim.side_effect = claim
        await service.run()

        component = service.health.get_status()["components"]["bats"]
        assert component["healthy"] is False
        assert component["details"] == "database_unavailable"


@pytest.mark.unit
class TestHousekeeping:
    """Skipping what cannot be analysed, counting what waits."""

    async def test_other_sample_rates_are_marked_skipped(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path, model=fake_classifier())
        pull.skip.return_value = 7
        pull.count.return_value = 12
        await service._housekeeping()

        call = pull.skip.await_args
        assert call.args == ("bats", "sample_rate_unsupported")
        assert call.kwargs["limit"] == SKIP_BATCH
        (condition,) = call.kwargs["where"]
        assert str(condition.compile(compile_kwargs={"literal_binds": True})) == (
            "recordings.sample_rate_hz != 384000"
        )
        assert service.stats.total_skipped == 7
        assert service._backlog_pending == 12

    async def test_backlog_counts_384_khz_recordings_only(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        service = _service(tmp_path)
        await service._housekeeping()
        (condition,) = pull.count.await_args.kwargs["where"]
        assert "= 384000" in str(condition.compile(compile_kwargs={"literal_binds": True}))

    async def test_runs_on_a_timer_not_in_every_poll(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """Both statements read every recording without an entry."""
        service = _service(tmp_path)
        with patch.object(service_module.time, "monotonic", return_value=1000.0):
            await service._housekeeping()
            await service._housekeeping()
        assert pull.skip.await_count == 1

        with patch.object(
            service_module.time, "monotonic", return_value=1000.0 + HOUSEKEEPING_INTERVAL_S
        ):
            await service._housekeeping()
        assert pull.skip.await_count == 2

    async def test_full_batch_continues_in_the_next_loop(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """A backlog of other recordings is worked off without waiting."""
        service = _service(tmp_path)
        pull.skip.return_value = SKIP_BATCH
        with patch.object(service_module.time, "monotonic", return_value=1000.0):
            await service._housekeeping()
            await service._housekeeping()
        assert pull.skip.await_count == 2
        assert service.stats.total_skipped == 2 * SKIP_BATCH

    async def test_failure_is_retried(self, tmp_path: Path, pull: SimpleNamespace) -> None:
        service = _service(tmp_path)
        pull.skip.side_effect = RuntimeError("database is locked")
        with pytest.raises(RuntimeError):
            await service._housekeeping()
        pull.skip.side_effect = None
        await service._housekeeping()
        assert pull.skip.await_count == 2


@pytest.mark.unit
class TestHandle:
    """One claimed recording."""

    async def test_missing_file(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        await service._handle(_recording(), model)

        analyzer, recording_id, state = pull.finish.await_args.args
        assert (analyzer, recording_id) == ("bats", uuid.UUID(int=42))
        assert (state.state, state.reason) == ("failed", "file_missing")
        assert model.windows == 0

    async def test_path_is_relative_to_the_recorder_workspace(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        model = fake_classifier()
        service = _service(tmp_path, model=model)
        synth.write_wav(tmp_path / "recorder" / "mic" / "data" / "raw" / "seg.wav", synth.noise(1))
        await service._handle(_recording("mic/data/raw/seg.wav"), model)
        assert pull.finish.await_args.args[2].state == "done"

    async def test_the_watchdog_is_touched_before_every_step(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """A long recording is many short steps; the event loop touches the watchdog before each."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        touches: list[None] = []
        touched_by_step: list[int] = []
        analysis_steps = service_module.analysis_steps

        def counted(*args: Any) -> Iterator[Any]:
            for result in analysis_steps(*args):
                touched_by_step.append(len(touches))
                yield result

        with (
            patch.object(service.health, "touch", side_effect=lambda: touches.append(None)),
            patch.object(service_module, "analysis_steps", side_effect=counted),
        ):
            await service._handle(_recording(), model)

        assert len(touched_by_step) > 4, "four blocks of audio, then the trigger and the model"
        assert touched_by_step[0] >= 1
        assert all(b > a for a, b in itertools.pairwise(touched_by_step))
        assert pull.finish.await_args.args[2].state == "done"

    async def test_third_takeover_gives_up(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """A recording workers keep dying on becomes ``failed`` instead of a fourth try."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, [3.0, 3.1])
        )
        await service._handle(_recording(attempt=MAX_ATTEMPTS + 1), model)

        _, _, state = pull.finish.await_args.args
        assert (state.state, state.reason) == ("failed", "attempts_exhausted")
        assert model.windows == 0, "the recording must not be analysed again"
        assert service.stats.total_errors == 1

    async def test_last_attempt_is_still_analysed(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, [3.0, 3.1])
        )
        await service._handle(_recording(attempt=MAX_ATTEMPTS), model)
        assert pull.finish.await_args.args[2].state == "done"

    async def test_recording_without_activity_is_done_without_a_detection(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.99})
        service = _service(tmp_path, model=model)
        synth.write_wav(tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.noise(10.0))
        await service._handle(_recording(), model)

        _, _, state, detections = pull.finish.await_args.args
        assert (state.state, state.detection_count) == ("done", 0)
        assert state.ultrasonic_activity is False
        assert (state.windows, state.windows_active) == (19, 0)
        assert state.activity_db < service.bats_config.trigger_threshold_db
        assert detections == []
        assert model.windows == 0, "the model must not run on a silent recording"
        pull.species.assert_not_called()
        assert service.stats.total_analyzed == 1
        assert service.stats.total_silent == 1
        assert list(service.clips_dir.iterdir()) == []

    async def test_activity_the_model_rejects_is_still_recorded(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """The trigger's result is kept apart from the model's (ADR-0040)."""
        model = fake_classifier({"Background": 0.99})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, [3.0, 3.1])
        )
        await service._handle(_recording(), model)

        _, _, state, detections = pull.finish.await_args.args
        assert detections == []
        assert (state.state, state.detection_count) == ("done", 0)
        assert state.ultrasonic_activity is True
        assert state.windows_active > 0
        assert service.stats.total_silent == 0

    async def test_trigger_settings_are_applied(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """A threshold above the calls' level: no activity, no inference."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        service.bats_config = BatsSettings(trigger_threshold_db=60.0)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, [3.0, 3.1])
        )
        await service._handle(_recording(), model)

        state = pull.finish.await_args.args[2]
        assert state.ultrasonic_activity is False
        assert 16.0 < state.activity_db < 60.0
        assert state.trigger_min_frequency_hz == 15000.0
        assert model.windows == 0

    async def test_band_edge_in_force_is_recorded(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """The entry names the band its level belongs to."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        service.bats_config = BatsSettings(trigger_min_frequency_hz=90_000.0)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, [3.0, 3.1])
        )
        await service._handle(_recording(), model)

        state = pull.finish.await_args.args[2]
        assert state.trigger_min_frequency_hz == 90_000.0
        assert state.ultrasonic_activity is False

    async def test_pass_becomes_a_detection_with_clip_and_model(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav",
            synth.with_calls(10.0, [3.0, 3.1, 3.2, 3.3, 3.4]),
        )
        recording = _recording()
        await service._handle(recording, model)

        _, _, state, detections = pull.finish.await_args.args
        assert (state.state, state.detection_count) == ("done", 1)
        assert state.ultrasonic_activity is True
        assert state.windows == 19
        assert 0 < state.windows_active < 19
        assert state.activity_db > service.bats_config.trigger_threshold_db
        (detection,) = detections
        assert detection.recording_id == recording.id
        assert detection.analyzer == "bats"
        assert detection.label == PIPISTRELLE
        assert detection.species_id == "pipistrellus-pipistrellus"
        assert detection.confidence == pytest.approx(0.9)
        assert detection.model_id == "fake-bat-0-0-abababab"

        # The clip lies in the workspace, under the path the detection names
        assert detection.clip_path.startswith("clips/")
        clip = tmp_path / "bats" / detection.clip_path
        assert clip.is_file()
        pull.species.assert_awaited_once_with({PIPISTRELLE})
        assert service.stats.total_hits == 1

    async def test_clip_has_the_padding_of_the_settings(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        import soundfile as sf

        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        service.bats_config = BatsSettings(clip_padding_s=0.5)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, [5.0, 5.1])
        )
        recording = _recording()
        await service._handle(recording, model)

        (detection,) = pull.finish.await_args.args[3]
        info = sf.info(str(tmp_path / "bats" / detection.clip_path))
        assert info.samplerate == SAMPLE_RATE
        # One window of 1.024 s with 0.5 s on either side
        assert info.frames / SAMPLE_RATE == pytest.approx(1.024 + 1.0, abs=0.001)

        # The details say where in the recording the clip lies, to the sample
        details = BatsDetectionDetails.model_validate(detection.details)
        assert details.clip_start_s is not None and details.clip_end_s is not None
        source, _ = sf.read(str(tmp_path / "recorder" / "mic/data/raw/seg.wav"), dtype="int32")
        clip, _ = sf.read(str(tmp_path / "bats" / detection.clip_path), dtype="int32")
        start = round(details.clip_start_s * SAMPLE_RATE)
        stop = round(details.clip_end_s * SAMPLE_RATE)
        assert np.array_equal(clip, source[start:stop])
        # ... and its name carries that span, not the pass's
        assert detection.clip_path == (
            f"clips/{recording.id}_{round(details.clip_start_s * 1000)}"
            f"_{round(details.clip_end_s * 1000)}_Pipistrelluspipistrellus.flac"
        )

    async def test_a_long_pass_gets_the_clip_of_one_window(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """A bat hunting through the segment: the detection spans it, the clip does not."""
        import soundfile as sf

        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        calls = [0.2 + 0.25 * i for i in range(38)]
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(10.0, calls)
        )
        await service._handle(_recording(), model)

        (detection,) = pull.finish.await_args.args[3]
        span_s = (detection.ended_at - detection.started_at).total_seconds()
        clip_s = sf.info(str(tmp_path / "bats" / detection.clip_path)).frames / SAMPLE_RATE
        assert span_s > 9.0
        # Every window scores the same, so the first is the strongest: the clip
        # starts with the recording and has its padding after the window only
        assert clip_s == pytest.approx(1.024 + service.bats_config.clip_padding_s, abs=0.001)
        details = BatsDetectionDetails.model_validate(detection.details)
        assert (details.clip_start_s, details.clip_end_s) == pytest.approx(
            (0.0, 1.024 + service.bats_config.clip_padding_s)
        )

    async def test_failed_clip_keeps_the_detection(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """A full disk loses the clip, not the detection."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        with patch.object(service_module, "write_clip", return_value=False):
            await service._handle(_recording(), model)

        (detection,) = pull.finish.await_args.args[3]
        assert detection.clip_path is None
        details = BatsDetectionDetails.model_validate(detection.details)
        assert (details.clip_start_s, details.clip_end_s) == (None, None)

    async def test_file_at_another_rate_is_skipped_with_a_reason(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """The file decides, not the database row that claims 384 kHz."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.noise(1.0), sample_rate=192_000
        )
        await service._handle(_recording(), model)

        state = pull.finish.await_args.args[2]
        assert (state.state, state.reason) == ("skipped", "sample_rate_unsupported")
        assert model.windows == 0
        assert service.stats.total_skipped == 1
        assert service.stats.total_errors == 0

    async def test_analysis_error_is_stored_as_failed(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """A broken file fails this recording, not the worker."""
        model = fake_classifier()
        service = _service(tmp_path, model=model)
        broken = tmp_path / "recorder" / "mic/data/raw/seg.wav"
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b"this is no audio file")
        await service._handle(_recording(), model)

        state = pull.finish.await_args.args[2]
        assert (state.state, state.reason) == ("failed", "error")
        assert service.stats.total_errors == 1

    async def test_a_model_answering_nan_fails_the_recording(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """No ``done`` entry and no detection from values that are not numbers."""
        model = fake_classifier({PIPISTRELLE: float("nan")})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(3.0, [1.0, 1.1])
        )
        await service._handle(_recording(), model)

        state = pull.finish.await_args.args[2]
        assert (state.state, state.reason) == ("failed", "error")
        assert len(pull.finish.await_args.args) == 3
        pull.species.assert_not_called()
        assert list((tmp_path / "bats" / "clips").iterdir()) == []

    async def test_file_deleted_while_it_is_read_is_missing(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """The Janitor's Panic level deleted it: ``file_missing``, not an analysis error."""
        model = fake_classifier()
        service = _service(tmp_path, model=model)
        audio = synth.write_wav(tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.noise(1.0))

        def deleted_while_read(*_: Any) -> Any:
            audio.unlink()
            raise RuntimeError("Error opening 'seg.wav': System error.")

        with patch.object(service, "_analyse", side_effect=deleted_while_read):
            await service._handle(_recording(), model)

        state = pull.finish.await_args.args[2]
        assert (state.state, state.reason) == ("failed", "file_missing")

    async def test_a_database_error_on_the_result_is_no_failed_analysis(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """A locked database: no ``failed`` is written, the error reaches the loop."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        pull.finish.side_effect = OperationalError(
            "INSERT INTO detections", {}, Exception("database is locked")
        )

        with pytest.raises(OperationalError):
            await service._handle(_recording(), model)

        (stored,) = pull.finish.await_args_list
        assert stored.args[2].state == "done"
        assert service.stats.total_errors == 0

    async def test_a_database_error_on_the_species_stores_nothing(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        pull.species.side_effect = OperationalError(
            "INSERT INTO detections", {}, Exception("database is locked")
        )

        with pytest.raises(OperationalError):
            await service._handle(_recording(), model)

        pull.finish.assert_not_called()
        assert service.stats.total_errors == 0

    async def test_settings_are_applied(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """``min_confidence`` decides and is stored with the detection."""
        model = fake_classifier({PIPISTRELLE: 0.6})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )

        service.bats_config = BatsSettings(min_confidence=0.7)
        await service._handle(_recording(), model)
        assert pull.finish.await_args.args[3] == []

        service.bats_config = BatsSettings(min_confidence=0.55)
        await service._handle(_recording(), model)
        (detection,) = pull.finish.await_args.args[3]
        assert detection.details["min_confidence"] == 0.55


@pytest.mark.unit
class TestRunHandlesRecordings:
    """The loop from claim to result."""

    async def test_claimed_recording_is_analysed_and_finished(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        _stop_after(service, pull.claim, 2, result=lambda n: _recording() if n == 1 else None)
        await service.run()

        assert pull.finish.await_count == 1
        assert pull.finish.await_args.args[2].state == "done"

    async def test_an_orderly_stop_gives_the_claim_back(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """SIGTERM cancels run() mid-analysis: the claim goes back uncounted (core ``release``)."""
        service = _service(tmp_path, model=fake_classifier())
        pull.claim.return_value = _recording()
        started = asyncio.Event()

        async def hang(*args: Any) -> None:
            started.set()
            await asyncio.Event().wait()

        with (
            patch.object(service, "_handle", side_effect=hang),
            patch.object(worker_module, "release", new=AsyncMock()) as release,
        ):
            task = asyncio.create_task(service.run())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        release.assert_awaited_once_with(
            "bats", uuid.UUID(int=42), claimed_at="2027-04-12T20:40:00Z"
        )
        pull.finish.assert_not_called()

    async def test_a_failed_release_leaves_the_claim_to_run_out(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """The stop goes on; the claim runs out and counts as an attempt."""
        service = _service(tmp_path, model=fake_classifier())
        pull.claim.return_value = _recording()
        started = asyncio.Event()

        async def hang(*args: Any) -> None:
            started.set()
            await asyncio.Event().wait()

        locked = OperationalError("UPDATE recordings", {}, Exception("database is locked"))
        with (
            patch.object(service, "_handle", side_effect=hang),
            patch.object(worker_module, "release", new=AsyncMock(side_effect=locked)) as release,
        ):
            task = asyncio.create_task(service.run())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        release.assert_awaited_once()

    async def test_a_claim_lost_by_the_stop_is_left_to_its_holder(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace
    ) -> None:
        """Another worker holds the recording by now: its claim stays, the stop goes on."""
        service = _service(tmp_path, model=fake_classifier())
        pull.claim.return_value = _recording()
        started = asyncio.Event()

        async def hang(*args: Any) -> None:
            started.set()
            await asyncio.Event().wait()

        lost = ClaimLostError("bats", uuid.UUID(int=42))
        with (
            patch.object(service, "_handle", side_effect=hang),
            patch.object(worker_module, "release", new=AsyncMock(side_effect=lost)) as release,
            patch.object(worker_module, "log") as log,
        ):
            task = asyncio.create_task(service.run())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        release.assert_awaited_once()
        assert [call.args for call in log.warning.call_args_list] == [("bats.claim_lost",)]

    async def test_a_lost_claim_drops_the_result_and_keeps_the_clips(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """Taken over meanwhile: nothing counted or handed on, the clips stay, the loop goes on.

        The clips may be the files the other worker's rows name: both write
        the same names for the same recording.
        """
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        pull.finish.side_effect = ClaimLostError("bats", uuid.UUID(int=42))
        healthy: list[bool] = []

        def claim(attempt: int) -> Any:
            if attempt == 1:
                return _recording()
            healthy.append(service.health.get_status()["components"]["bats"]["healthy"])
            return None

        _stop_after(service, pull.claim, 2, result=claim)
        with patch.object(worker_module, "log") as log:
            await service.run()

        assert pull.finish.await_count == 1
        assert healthy == [True], "a lost claim is no database failure"
        assert [call.args for call in log.warning.call_args_list] == [("bats.claim_lost",)]
        stats = service.stats
        assert (stats.total_analyzed, stats.total_hits, stats.total_errors) == (0, 0, 0)
        assert service.enrichment.pending == ()
        (detection,) = pull.finish.await_args.args[3]
        assert detection.clip_path is not None
        assert (tmp_path / "bats" / detection.clip_path).is_file()

    async def test_a_database_error_on_the_result_is_retried_soft(
        self, tmp_path: Path, fake_classifier: Any, pull: SimpleNamespace, synth: Any
    ) -> None:
        """The loop degrades health and goes on (ADR-0030); nothing is marked failed."""
        model = fake_classifier({PIPISTRELLE: 0.9})
        service = _service(tmp_path, model=model)
        synth.write_wav(
            tmp_path / "recorder" / "mic/data/raw/seg.wav", synth.with_calls(4.0, [1.0, 1.1])
        )
        pull.finish.side_effect = OperationalError(
            "INSERT INTO detections", {}, Exception("database is locked")
        )
        unhealthy: list[bool] = []

        def claim(attempt: int) -> Any:
            if attempt == 1:
                return _recording()
            unhealthy.append(service.health.get_status()["components"]["bats"]["healthy"] is False)
            return None

        _stop_after(service, pull.claim, 2, result=claim)
        await service.run()

        assert pull.finish.await_count == 1
        assert unhealthy == [False], "health recovers before the next claim"
        assert service.stats.total_errors == 0
