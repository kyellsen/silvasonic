"""Unit tests for the analysis worker's loop, against a fake analyzer; the database is faked."""

from __future__ import annotations

import asyncio
import uuid
import weakref
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from silvasonic.analysis import worker as worker_module
from silvasonic.analysis.errors import AudioUnreadableError, UnsupportedSampleRateError
from silvasonic.analysis.settings import WorkerEnvSettings
from silvasonic.analysis.worker import AnalysisOutcome, AnalysisWorker
from silvasonic.core.database.pull import MAX_ATTEMPTS, ClaimLostError
from silvasonic.core.schemas.analysis import AnalysisState
from sqlalchemy import ColumnElement, literal
from sqlalchemy.exc import OperationalError

RECORDING_ID = uuid.UUID(int=42)
CLAIMED_AT = "2027-04-12T20:40:00Z"


class FakeStats:
    """Counts what the loop reports."""

    def __init__(self) -> None:
        """Start with nothing counted."""
        self.gave_up = 0
        self.errors: list[Exception] = []
        self.skipped: list[tuple[int, str]] = []
        self.summaries = 0
        self.final = 0

    def record_gave_up(self) -> None:
        self.gave_up += 1

    def record_error(self, recording_id: uuid.UUID, exc: Exception) -> None:
        self.errors.append(exc)

    def record_skipped(self, recordings: int, reason: str) -> None:
        self.skipped.append((recordings, reason))

    def maybe_emit_summary(self) -> None:
        self.summaries += 1

    def emit_final_summary(self) -> None:
        self.final += 1


class FakeWorker(AnalysisWorker[str, FakeStats]):
    """An analyzer whose model is a string and whose analysis is scripted."""

    analyzer = "fake"
    service_name = "fake"
    service_port = 9999

    def __init__(self, tmp_path: Path) -> None:
        """A worker on *tmp_path*, with the model ``model-a`` and an empty result."""
        super().__init__(
            WorkerEnvSettings(
                INSTANCE_ID="test-fake",
                WORKSPACE_DIR=str(tmp_path / "fake"),
                RECORDINGS_DIR=str(tmp_path / "recorder"),
                POLLING_INTERVAL_S=0,
                DB_RETRY_INTERVAL_S=0,
            )
        )
        self.stats = FakeStats()
        self.model: str | None = "model-a"
        self.result: AnalysisOutcome | BaseException = AnalysisOutcome(AnalysisState.done(0))
        self.analysed: list[Path] = []
        self.calls: list[str] = []
        self.finished: list[tuple[uuid.UUID, AnalysisOutcome, float]] = []
        self.order = False
        self.where: list[ColumnElement[bool]] = [literal(True)]
        # The config refresh opens a real session; a unit test touches no database
        self.refresh = AsyncMock()
        self._refresh_config = self.refresh

    async def ready_model(self) -> str | None:
        self.calls.append("ready_model")
        return self.model

    async def on_ready(self, model: str) -> None:
        self.calls.append(f"on_ready:{model}")

    async def before_claim(self) -> None:
        self.calls.append("before_claim")

    def candidates(self) -> list[ColumnElement[bool]]:
        return self.where

    def newest_first(self) -> bool:
        return self.order

    def audio_path(self, recording: Any) -> Path:
        return self.recordings_dir / recording.raw_path

    async def analyse(self, recording: Any, audio: Path, model: str) -> AnalysisOutcome:
        self.analysed.append(audio)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    def model_key(self, model: str) -> str | None:
        return model

    async def before_finish(self, outcome: AnalysisOutcome) -> None:
        self.calls.append("before_finish")

    def after_finish(self, recording: Any, outcome: AnalysisOutcome, elapsed_s: float) -> None:
        self.finished.append((recording.id, outcome, elapsed_s))


def _recording(attempt: int = 1, raw_path: str = "mic/data/raw/seg.wav") -> Any:
    return SimpleNamespace(
        id=RECORDING_ID,
        raw_path=raw_path,
        analysis_state={"fake": {"state": "running", "claimed_at": CLAIMED_AT, "attempt": attempt}},
    )


@pytest.fixture
def worker(tmp_path: Path) -> FakeWorker:
    """A worker whose recording's file exists."""
    service = FakeWorker(tmp_path)
    audio = tmp_path / "recorder" / "mic/data/raw/seg.wav"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"RIFF")
    return service


@pytest.fixture
def pull() -> Iterator[SimpleNamespace]:
    """The database statements of the loop, faked."""
    with (
        patch.object(worker_module, "claim_next", new=AsyncMock(return_value=None)) as claim,
        patch.object(worker_module, "finish", new=AsyncMock()) as finish,
        patch.object(worker_module, "release", new=AsyncMock()) as release,
    ):
        yield SimpleNamespace(claim=claim, finish=finish, release=release)


def _stop_after(service: FakeWorker, mock: AsyncMock, calls: int, result: Any = None) -> None:
    """Let ``mock`` answer ``calls`` times, then request shutdown."""
    seen = 0

    async def side_effect(*args: Any, **kwargs: Any) -> Any:
        nonlocal seen
        seen += 1
        if seen >= calls:
            service._shutdown_event.set()
        return result(seen) if callable(result) else result

    mock.side_effect = side_effect


def _stored(pull: SimpleNamespace) -> AnalysisState:
    """The entry of the one ``finish`` call, checked to be under the claim."""
    pull.finish.assert_awaited_once()
    args, kwargs = pull.finish.await_args
    assert args[:2] == ("fake", RECORDING_ID)
    assert kwargs == {"claimed_at": CLAIMED_AT}
    return args[2]


@pytest.mark.unit
class TestHandle:
    """One claimed recording: a result, or the entry the policy decides."""

    async def test_the_result_is_stored_under_the_claim(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        detection: Any = SimpleNamespace(label="x")
        result = AnalysisOutcome(AnalysisState.done(1), [detection])
        worker.result = result

        await worker._handle(_recording(), "model-a")

        pull.finish.assert_awaited_once_with(
            "fake", RECORDING_ID, result.state, [detection], claimed_at=CLAIMED_AT
        )
        assert worker.calls == ["before_finish"]
        [(recording_id, outcome, elapsed_s)] = worker.finished
        assert (recording_id, outcome) == (RECORDING_ID, result)
        assert elapsed_s >= 0

    async def test_claimed_started_at_is_forwarded_to_finish(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        from datetime import UTC, datetime

        claimed_start = datetime(2026, 12, 17, 22, 28, 47, tzinfo=UTC)
        detection: Any = SimpleNamespace(label="x")
        result = AnalysisOutcome(AnalysisState.done(1), [detection])
        worker.result = result
        rec = _recording()
        rec.started_at = claimed_start

        await worker._handle(rec, "model-a")

        pull.finish.assert_awaited_once_with(
            "fake",
            RECORDING_ID,
            result.state,
            [detection],
            claimed_at=CLAIMED_AT,
            recording_started_at=claimed_start,
        )

    async def test_the_audio_is_read_where_the_analyzer_says(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        await worker._handle(_recording(), "model-a")
        assert worker.analysed == [worker.recordings_dir / "mic/data/raw/seg.wav"]

    async def test_the_attempt_after_the_last_gives_up(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        await worker._handle(_recording(attempt=MAX_ATTEMPTS + 1), "model-a")

        state = _stored(pull)
        assert (state.state, state.reason, state.model) == (
            "failed",
            "attempts_exhausted",
            "model-a",
        )
        assert worker.analysed == []
        assert worker.stats.gave_up == 1

    async def test_the_last_attempt_is_still_analysed(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        with patch.object(worker_module, "log") as log:
            await worker._handle(_recording(attempt=MAX_ATTEMPTS), "model-a")
        assert len(worker.analysed) == 1
        assert _stored(pull).state == "done"
        assert [call.args for call in log.warning.call_args_list] == [("fake.claim_taken_over",)]

    async def test_a_missing_file_fails_without_an_analysis(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        await worker._handle(_recording(raw_path="mic/data/raw/gone.wav"), "model-a")

        state = _stored(pull)
        assert (state.state, state.reason) == ("failed", "file_missing")
        assert worker.analysed == []
        assert worker.stats.errors == []

    async def test_another_sample_rate_is_skipped_and_counted(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        worker.result = UnsupportedSampleRateError("48000 Hz")

        await worker._handle(_recording(), "model-a")

        state = _stored(pull)
        assert (state.state, state.reason) == ("skipped", "sample_rate_unsupported")
        assert worker.stats.skipped == [(1, "sample_rate_unsupported")]
        assert worker.stats.errors == []

    async def test_an_unreadable_file_is_an_analysis_error(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        """As before the faults were named: final, ``error``."""
        error = AudioUnreadableError("0 bytes")
        worker.result = error

        await worker._handle(_recording(), "model-a")

        state = _stored(pull)
        assert (state.state, state.reason) == ("failed", "error")
        assert worker.stats.errors == [error]

    async def test_a_file_deleted_while_it_is_read_is_missing(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        class Deleting(FakeWorker):
            async def analyse(self, recording: Any, audio: Path, model: str) -> AnalysisOutcome:
                audio.unlink()
                raise RuntimeError("No such file")

        deleting = Deleting(worker.recordings_dir.parent)
        await deleting._handle(_recording(), "model-a")

        state = _stored(pull)
        assert (state.state, state.reason) == ("failed", "file_missing")
        assert len(deleting.stats.errors) == 1

    async def test_an_analysis_error_fails_and_is_counted(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        error = ValueError("non-finite values")
        worker.result = error

        await worker._handle(_recording(), "model-a")

        state = _stored(pull)
        assert (state.state, state.reason) == ("failed", "error")
        assert worker.stats.errors == [error]
        assert worker.finished == []

    @pytest.mark.parametrize(
        "error",
        [
            OperationalError("SELECT", {}, Exception("database is locked")),
            ClaimLostError("fake", RECORDING_ID),
        ],
    )
    async def test_a_database_error_in_the_analysis_is_no_fault_of_the_recording(
        self, worker: FakeWorker, pull: SimpleNamespace, error: Exception
    ) -> None:
        """It reaches the loop: the claim stays and runs out, nothing is stored."""
        worker.result = error

        with pytest.raises(type(error)):
            await worker._handle(_recording(), "model-a")

        pull.finish.assert_not_called()
        assert worker.stats.errors == []

    async def test_a_lost_claim_on_the_result_stops_before_counting(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        pull.finish.side_effect = ClaimLostError("fake", RECORDING_ID)

        with pytest.raises(ClaimLostError):
            await worker._handle(_recording(), "model-a")

        assert worker.finished == []


@pytest.mark.unit
class TestRun:
    """The loop around ``_handle``."""

    async def test_no_model_ends_without_a_claim(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        worker.model = None
        await worker.run()
        pull.claim.assert_not_called()
        assert worker.calls == ["ready_model"]

    async def test_order_of_a_round(self, worker: FakeWorker, pull: SimpleNamespace) -> None:
        _stop_after(worker, pull.claim, 2)
        await worker.run()

        assert worker.calls == ["ready_model", "on_ready:model-a", "before_claim", "before_claim"]
        assert worker.stats.summaries == 2
        assert worker.stats.final == 1
        assert worker.refresh.await_count == 2
        assert worker.health.get_status()["components"]["service"]["healthy"] is True

    @pytest.mark.parametrize("newest_first", [False, True])
    async def test_the_claim_takes_the_analyzer_s_conditions_and_order(
        self, worker: FakeWorker, pull: SimpleNamespace, newest_first: bool
    ) -> None:
        worker.order = newest_first
        _stop_after(worker, pull.claim, 1)
        await worker.run()
        pull.claim.assert_awaited_once_with("fake", newest_first=newest_first, where=worker.where)

    async def test_a_claimed_recording_is_analysed_and_finished(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        _stop_after(worker, pull.claim, 2, result=lambda n: _recording() if n == 1 else None)
        await worker.run()
        assert _stored(pull).state == "done"
        assert len(worker.finished) == 1

    async def test_a_database_error_is_soft_and_health_recovers(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        unhealthy: list[bool] = []

        def claim(attempt: int) -> Any:
            if attempt == 1:
                raise OperationalError("UPDATE recordings", {}, Exception("database is locked"))
            unhealthy.append(
                worker.health.get_status()["components"]["service"]["healthy"] is False
            )
            return None

        seen = 0

        async def side_effect(*args: Any, **kwargs: Any) -> Any:
            nonlocal seen
            seen += 1
            if seen >= 2:
                worker._shutdown_event.set()
            return claim(seen)

        pull.claim.side_effect = side_effect
        healthy_at_round: list[bool] = []

        async def refresh() -> None:
            healthy_at_round.append(worker.health.get_status()["components"]["service"]["healthy"])

        worker.refresh.side_effect = refresh
        with patch.object(worker_module, "log") as log:
            await worker.run()

        assert healthy_at_round == [True, False], "the error leaves health degraded"
        assert unhealthy == [False], "health recovers before the next claim"
        assert [call.args for call in log.warning.call_args_list] == [("fake.db_cycle_failed",)]
        assert worker.health.get_status()["components"]["service"]["healthy"] is True

    async def test_a_lost_claim_is_logged_and_the_loop_goes_on(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        pull.finish.side_effect = ClaimLostError("fake", RECORDING_ID)
        healthy: list[bool] = []

        def claim(attempt: int) -> Any:
            if attempt == 1:
                return _recording()
            healthy.append(worker.health.get_status()["components"]["service"]["healthy"])
            return None

        _stop_after(worker, pull.claim, 2, result=claim)
        with patch.object(worker_module, "log") as log:
            await worker.run()

        assert healthy == [True], "a lost claim is no database failure"
        assert [call.args for call in log.warning.call_args_list] == [("fake.claim_lost",)]
        assert log.warning.call_args.kwargs == {"recording_id": RECORDING_ID, "when": "finish"}


@pytest.mark.unit
class TestStop:
    """An orderly stop gives the claim back, shielded."""

    async def _cancel_mid_analysis(self, worker: FakeWorker, pull: SimpleNamespace) -> None:
        pull.claim.return_value = _recording()
        started = asyncio.Event()

        async def hang(*args: Any) -> None:
            started.set()
            await asyncio.Event().wait()

        with patch.object(worker, "_handle", side_effect=hang):
            task = asyncio.create_task(worker.run())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    async def test_the_claim_goes_back_uncounted(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        await self._cancel_mid_analysis(worker, pull)
        pull.release.assert_awaited_once_with("fake", RECORDING_ID, claimed_at=CLAIMED_AT)
        pull.finish.assert_not_called()

    async def test_a_failed_release_leaves_the_claim_to_run_out(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        pull.release.side_effect = OperationalError(
            "UPDATE recordings", {}, Exception("database is locked")
        )
        with patch.object(worker_module, "log") as log:
            await self._cancel_mid_analysis(worker, pull)
        assert [call.args for call in log.warning.call_args_list] == [
            ("fake.claim_release_failed",)
        ]

    async def test_a_claim_another_worker_holds_stays_as_it_is(
        self, worker: FakeWorker, pull: SimpleNamespace
    ) -> None:
        pull.release.side_effect = ClaimLostError("fake", RECORDING_ID)
        with patch.object(worker_module, "log") as log:
            await self._cancel_mid_analysis(worker, pull)
        assert [call.args for call in log.warning.call_args_list] == [("fake.claim_lost",)]
        assert log.warning.call_args.kwargs == {"recording_id": RECORDING_ID, "when": "release"}


class MarkerFakeWorker(FakeWorker):
    """FakeWorker configured for E-1 marker-gated idle/active transitions."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        marker_required: bool = True,
        polling_interval_s: float = 0.01,
    ) -> None:
        """Build a test worker wired to a temporary marker directory."""
        markers_dir = tmp_path / "config" / "modules"
        markers_dir.mkdir(parents=True, exist_ok=True)
        AnalysisWorker.__init__(
            self,
            WorkerEnvSettings(
                INSTANCE_ID="test-fake",
                WORKSPACE_DIR=str(tmp_path / "fake"),
                RECORDINGS_DIR=str(tmp_path / "recorder"),
                REDIS_URL="",
                HEARTBEAT_INTERVAL_S=0.04,
                POLLING_INTERVAL_S=polling_interval_s,
                DB_RETRY_INTERVAL_S=0.01,
                WORKER_MARKER_REQUIRED=marker_required,
                MARKER_POLL_INTERVAL_S=0.01,
                WORKER_MARKERS_DIR=str(markers_dir),
            ),
        )
        self.markers_dir = markers_dir
        self.marker_file = markers_dir / "fake.enabled"
        self.stats = FakeStats()
        self.model: str | None = "model-a"
        self.result: AnalysisOutcome | BaseException = AnalysisOutcome(AnalysisState.done(0))
        self.analysed: list[Path] = []
        self.calls: list[str] = []
        self.finished: list[tuple[uuid.UUID, AnalysisOutcome, float]] = []
        self.order = False
        self.where: list[ColumnElement[bool]] = [literal(True)]
        self.refresh = AsyncMock()
        self._refresh_config = self.refresh
        self.release_calls = 0
        self.on_analyse: tuple[asyncio.Event, asyncio.Event] | None = None
        self.on_ready_model: Any = None
        self.on_release_model: Any = None

    async def ready_model(self) -> str | None:
        if self.on_ready_model is not None:
            result: str | None = await self.on_ready_model()
            return result
        return await super().ready_model()

    async def analyse(self, recording: Any, audio: Path, model: str) -> AnalysisOutcome:
        if self.on_analyse is not None:
            started, allow_finish = self.on_analyse
            self.analysed.append(audio)
            started.set()
            await allow_finish.wait()
            return AnalysisOutcome(AnalysisState.done(1))
        return await super().analyse(recording, audio, model)

    async def release_model(self) -> None:
        self.release_calls += 1
        self.calls.append("release_model")
        if self.on_release_model is not None:
            await self.on_release_model()


@pytest.mark.unit
class TestMarkerGatedLifecycle:
    """Ruling E-1: idle without marker, activate on creation, release on removal."""

    @staticmethod
    def _prepare_audio(tmp_path: Path) -> None:
        audio = tmp_path / "recorder" / "mic/data/raw/seg.wav"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"RIFF")

    async def test_starts_idle_without_calling_ready_model_and_stays_live(
        self, tmp_path: Path, pull: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        self._prepare_audio(tmp_path)
        runtime_dir = tmp_path / "run"
        runtime_dir.mkdir()
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", str(runtime_dir))
        monkeypatch.setenv("SILVASONIC_HEALTH_HTTP_ENABLED", "false")
        monkeypatch.setenv("WATCHDOG_USEC", "40000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)

        svc = MarkerFakeWorker(tmp_path, marker_required=True)
        # Shorter than the idle wait so dropping wait_for_marker(..., on_tick=health.touch)
        # causes is_live() to expire before shutdown (L2).
        svc.health._liveness_timeout = 0.05
        events: list[str] = []

        async def stop_after_idle() -> None:
            await asyncio.sleep(0.16)
            svc._shutdown_event.set()

        with (
            patch(
                "silvasonic.core.service_context.sd_notify.ready",
                side_effect=lambda: events.append("READY") or True,
            ),
            patch(
                "silvasonic.core.service_context.sd_notify.watchdog",
                side_effect=lambda: events.append("WATCHDOG") or True,
            ),
            patch(
                "silvasonic.core.service_context.sd_notify.stopping",
                side_effect=lambda: events.append("STOPPING") or True,
            ),
        ):
            stopper = asyncio.create_task(stop_after_idle())
            await svc._main()
            await stopper

        assert svc.calls == []
        pull.claim.assert_not_called()
        assert svc.health.is_live()
        assert svc.health.get_status()["components"]["service"] == {
            "healthy": True,
            "details": "idle",
            "required": True,
            "state": "idle",
        }
        status_file = runtime_dir / "test-fake" / "status.json"
        assert status_file.is_file()
        status_doc = json.loads(status_file.read_text(encoding="utf-8"))
        assert status_doc["activity"] == "idle"
        assert status_doc["health"]["components"]["service"]["details"] == "idle"
        assert status_doc["health"]["components"]["service"]["state"] == "idle"
        assert events[0] == "READY"
        assert "WATCHDOG" in events
        assert events[-1] == "STOPPING"

    async def test_activates_on_marker_finishes_in_progress_and_releases_on_removal(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=True)
        activities: list[str] = []
        svc._ctx.heartbeat = cast(Any, SimpleNamespace(set_activity=activities.append))

        in_analysis = asyncio.Event()
        allow_finish = asyncio.Event()
        svc.on_analyse = (in_analysis, allow_finish)

        claim_count = 0

        async def claim_once(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal claim_count
            claim_count += 1
            return _recording() if claim_count == 1 else None

        pull.claim.side_effect = claim_once

        with patch.object(worker_module.gc, "collect") as mock_gc:
            run_task = asyncio.create_task(svc.run())

            # Stays idle while marker is absent.
            await asyncio.sleep(0.04)
            assert svc.calls == []
            assert activities == ["idle"]

            # Marker appears -> worker loads model, reports running, and claims the recording.
            svc.marker_file.write_bytes(b"")
            await asyncio.wait_for(in_analysis.wait(), timeout=2.0)
            assert svc.calls[:2] == ["ready_model", "on_ready:model-a"]
            assert activities[-1] == "running"

            # Remove marker MID-ANALYSIS and wait several poll intervals: the in-progress
            # recording MUST NOT be aborted or released until analyse() returns (Finding 2).
            svc.marker_file.unlink()
            await asyncio.sleep(0.06)
            assert svc.release_calls == 0
            assert svc.finished == []
            pull.finish.assert_not_awaited()
            pull.release.assert_not_awaited()
            assert not run_task.done()

            allow_finish.set()

            deadline = asyncio.get_running_loop().time() + 2.0
            while svc.release_calls < 1 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)

            assert svc.release_calls == 1
            assert mock_gc.call_count >= 1
            assert len(svc.finished) == 1
            pull.finish.assert_awaited_once()
            pull.release.assert_not_awaited()
            assert claim_count == 1, "must not claim another recording after marker removal"
            assert svc.health.get_status()["components"]["service"]["details"] == "idle"
            assert activities[:2] == ["idle", "running"]
            assert activities[-1] == "idle"

            # Re-creating the marker activates the worker a second time.
            svc.marker_file.write_bytes(b"")
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                svc.calls.count("ready_model") < 2 and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.01)
            assert svc.calls.count("ready_model") == 2

            svc._shutdown_event.set()
            await asyncio.wait_for(run_task, timeout=2.0)

    async def test_marker_required_false_preserves_e5_backward_compatibility(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=False)
        assert not svc.marker_file.exists()

        _stop_after(svc, pull.claim, 1)
        await svc.run()

        assert svc.calls[:2] == ["ready_model", "on_ready:model-a"]
        pull.claim.assert_awaited_once()

    def test_worker_env_settings_honours_data_root_and_marker_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SILVASONIC_RECORDINGS_DIR", raising=False)
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", "/tmp/station")
        monkeypatch.setenv("SILVASONIC_INSTANCE_ID", "bats")
        monkeypatch.setenv("SILVASONIC_WORKSPACE_DIR", "/tmp/station/bats")
        monkeypatch.setenv("SILVASONIC_WORKER_MARKER_REQUIRED", "true")

        settings = WorkerEnvSettings()
        assert settings.RECORDINGS_DIR == "/tmp/station/recorder"
        assert settings.WORKER_MARKER_REQUIRED is True

    async def test_marker_removal_while_ready_model_holds_unhealthy_returns_to_idle_and_retries(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """Removing the marker cancels a held/retrying ready_model() and returns to idle (M2)."""
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=True)

        attempts = 0
        held = asyncio.Event()

        async def flaky_ready_model() -> str | None:
            nonlocal attempts
            attempts += 1
            svc.calls.append(f"ready_model:{attempts}")
            if attempts == 1:
                held.set()
                await svc.hold_unhealthy("service", "model file not the pinned one")
                return None
            return "model-b"

        svc.on_ready_model = flaky_ready_model
        run_task = asyncio.create_task(svc.run())
        try:
            svc.marker_file.write_bytes(b"")
            await asyncio.wait_for(held.wait(), timeout=2.0)

            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                svc.health.get_status()["components"].get("service", {}).get("healthy", True)
                and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.01)
            assert svc.health.get_status()["components"]["service"] == {
                "healthy": False,
                "details": "model file not the pinned one",
                "required": True,
                "state": "failed",
            }

            # Removing the marker must interrupt hold_unhealthy, call release_model(), and go idle.
            svc.marker_file.unlink()
            deadline = asyncio.get_running_loop().time() + 2.0
            while svc.release_calls < 1 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)

            assert svc.release_calls == 1
            assert svc.health.get_status()["components"]["service"] == {
                "healthy": True,
                "details": "idle",
                "required": True,
                "state": "idle",
            }

            # Re-creating the marker retries ready_model() and activates normally.
            svc.marker_file.write_bytes(b"")
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                "on_ready:model-b" not in svc.calls and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.01)
            assert "on_ready:model-b" in svc.calls
        finally:
            svc._shutdown_event.set()
            await asyncio.wait_for(run_task, timeout=2.0)

    async def test_slow_ready_model_after_idle_keeps_liveness_alive(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """Liveness enabled during idle stays alive while ready_model() loads (L5)."""
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=True)
        svc.health._liveness_timeout = 0.06

        live_samples: list[bool] = []
        load_done = asyncio.Event()

        async def slow_ready_model() -> str | None:
            for _ in range(4):
                await asyncio.sleep(0.04)
                live_samples.append(svc.health.is_live())
            load_done.set()
            return "model-slow"

        svc.on_ready_model = slow_ready_model
        run_task = asyncio.create_task(svc.run())
        try:
            # Idle first so health.touch() has enabled the liveness watchdog.
            await asyncio.sleep(0.04)
            assert svc.health._liveness_enabled is True

            svc.marker_file.write_bytes(b"")
            await asyncio.wait_for(load_done.wait(), timeout=2.0)
            assert live_samples == [True, True, True, True]
        finally:
            svc._shutdown_event.set()
            await asyncio.wait_for(run_task, timeout=2.0)

    async def test_marker_removal_drops_local_model_reference_before_gc(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """run() clears its local model ref before gc.collect() so weights are freed (Finding 5)."""

        class _TrackableModel:
            pass

        class _WeakrefWorker(AnalysisWorker[_TrackableModel, FakeStats]):
            analyzer = "fake"
            service_name = "fake"
            service_port = 9999

            def __init__(self, root: Path) -> None:
                markers_dir = root / "config" / "modules"
                markers_dir.mkdir(parents=True, exist_ok=True)
                super().__init__(
                    WorkerEnvSettings(
                        INSTANCE_ID="test-weakref",
                        WORKSPACE_DIR=str(root / "fake"),
                        RECORDINGS_DIR=str(root / "recorder"),
                        REDIS_URL="",
                        POLLING_INTERVAL_S=0.01,
                        DB_RETRY_INTERVAL_S=0.01,
                        WORKER_MARKER_REQUIRED=True,
                        MARKER_POLL_INTERVAL_S=0.01,
                        WORKER_MARKERS_DIR=str(markers_dir),
                    )
                )
                self.marker_file = markers_dir / "fake.enabled"
                self.stats = FakeStats()
                self._refresh_config = AsyncMock()
                self.model_ref: weakref.ref[_TrackableModel] | None = None
                self.activated = asyncio.Event()
                self.released = asyncio.Event()

            async def ready_model(self) -> _TrackableModel | None:
                obj = _TrackableModel()
                self.model_ref = weakref.ref(obj)
                return obj

            async def on_ready(self, model: _TrackableModel) -> None:
                self.activated.set()

            def audio_path(self, recording: Any) -> Path:
                return self.recordings_dir / recording.raw_path

            async def analyse(
                self, recording: Any, audio: Path, model: _TrackableModel
            ) -> AnalysisOutcome:
                return AnalysisOutcome(AnalysisState.done(0))

            async def release_model(self) -> None:
                self.released.set()

        svc = _WeakrefWorker(tmp_path)
        run_task = asyncio.create_task(svc.run())
        try:
            svc.marker_file.write_bytes(b"")
            await asyncio.wait_for(svc.activated.wait(), timeout=2.0)
            assert svc.model_ref is not None
            assert svc.model_ref() is not None

            svc.marker_file.unlink()
            await asyncio.wait_for(svc.released.wait(), timeout=2.0)
            # Allow the line right after release_model() (gc.collect()) to run.
            await asyncio.sleep(0.02)
            assert svc.model_ref() is None
        finally:
            svc._shutdown_event.set()
            await asyncio.wait_for(run_task, timeout=2.0)

    async def test_release_model_exception_logs_warning_and_returns_to_idle(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """A failing release_model() must not crash the worker (Finding 5)."""
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=True)
        polled = asyncio.Event()

        async def poll_once(*_args: Any, **_kwargs: Any) -> Any:
            polled.set()
            return None

        pull.claim.side_effect = poll_once

        async def broken_release() -> None:
            if svc.release_calls == 1:
                raise RuntimeError("cleanup boom")

        svc.on_release_model = broken_release

        with patch.object(worker_module, "log") as mock_log:
            run_task = asyncio.create_task(svc.run())
            try:
                svc.marker_file.write_bytes(b"")
                await asyncio.wait_for(polled.wait(), timeout=2.0)

                svc.marker_file.unlink()
                deadline = asyncio.get_running_loop().time() + 2.0
                while svc.release_calls < 1 and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.02)

                assert not run_task.done()
                assert svc.health.get_status()["components"]["service"]["details"] == "idle"
                warned = [call.args for call in mock_log.warning.call_args_list]
                assert ("fake.release_model_failed",) in warned

                # Worker can still activate again after surviving release_model() failure.
                svc.marker_file.write_bytes(b"")
                deadline = asyncio.get_running_loop().time() + 2.0
                while (
                    svc.calls.count("ready_model") < 2
                    and asyncio.get_running_loop().time() < deadline
                ):
                    await asyncio.sleep(0.01)
                assert svc.calls.count("ready_model") == 2
            finally:
                svc._shutdown_event.set()
                await asyncio.wait_for(run_task, timeout=2.0)

    async def test_marker_removed_before_ready_model_returns_releases_without_claiming(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """Marker vanishing right as ready_model() completes skips on_ready/claim (Finding 5)."""
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=True)

        async def unlink_and_return() -> str | None:
            svc.calls.append("ready_model")
            svc.marker_file.unlink()
            return "model-raced"

        svc.on_ready_model = unlink_and_return
        run_task = asyncio.create_task(svc.run())
        try:
            svc.marker_file.write_bytes(b"")
            deadline = asyncio.get_running_loop().time() + 2.0
            while svc.release_calls < 1 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)

            assert svc.release_calls == 1
            assert svc.calls == ["ready_model", "release_model"]
            pull.claim.assert_not_awaited()
            assert svc.health.get_status()["components"]["service"]["details"] == "idle"
        finally:
            svc._shutdown_event.set()
            await asyncio.wait_for(run_task, timeout=2.0)

    async def test_empty_poll_wait_capped_by_marker_poll_interval(
        self, tmp_path: Path, pull: SimpleNamespace
    ) -> None:
        """Long POLLING_INTERVAL_S does not delay marker removal detection (Finding 5)."""
        self._prepare_audio(tmp_path)
        svc = MarkerFakeWorker(tmp_path, marker_required=True, polling_interval_s=600.0)
        polled = asyncio.Event()

        async def empty_poll(*_args: Any, **_kwargs: Any) -> Any:
            polled.set()
            return None

        pull.claim.side_effect = empty_poll
        run_task = asyncio.create_task(svc.run())
        try:
            svc.marker_file.write_bytes(b"")
            await asyncio.wait_for(polled.wait(), timeout=2.0)
            # Let the worker enter the idle sleep after claim_next() returned None.
            await asyncio.sleep(0.02)

            svc.marker_file.unlink()
            deadline = asyncio.get_running_loop().time() + 1.0
            while svc.release_calls < 1 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            assert svc.release_calls == 1
        finally:
            svc._shutdown_event.set()
            await asyncio.wait_for(run_task, timeout=2.0)
