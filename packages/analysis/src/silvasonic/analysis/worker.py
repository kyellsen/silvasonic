"""The loop of an analysis worker, written once (architecture review R2).

An analyzer subclasses :class:`AnalysisWorker` and decides what is its own:

- :meth:`~AnalysisWorker.ready_model`: open and check its model, or hold;
- :meth:`~AnalysisWorker.candidates`: which recordings it can analyse at all;
- :meth:`~AnalysisWorker.audio_path`: where a recording's audio lies;
- :meth:`~AnalysisWorker.analyse`: one recording, into an
  :class:`AnalysisOutcome`.

The loop owns the rest: the Worker Pull claim (ADR-0037), giving up after
``MAX_ATTEMPTS``, a missing file, the entry of a recording that is not
analysed (:mod:`silvasonic.analysis.policy`), storing the result under the
claim, giving the claim back on an orderly stop, and the soft fail on
database errors (ADR-0030). Its log events carry the analyzer's name as
prefix (``bats.claim_lost``).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Protocol

import structlog
from silvasonic.analysis.policy import Fault, classify, give_up, state_for
from silvasonic.analysis.settings import WorkerEnvSettings
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.pull import (
    ClaimLostError,
    claim_attempt,
    claim_next,
    claim_stamp,
    finish,
    release,
)
from silvasonic.core.schemas.analysis import AnalysisState
from silvasonic.core.service import SilvaService
from sqlalchemy import ColumnElement
from sqlalchemy.exc import SQLAlchemyError

log = structlog.get_logger()


@dataclass(frozen=True)
class AnalysisOutcome:
    """What the analysis of one recording produced: its entry and its detections."""

    #: The ``done`` entry, an analyzer's own subclass of ``AnalysisState``
    #: where it records more (``BatsAnalysisState``).
    state: AnalysisState
    detections: Sequence[Detection] = ()


class WorkerStats(Protocol):
    """The counters the loop updates; each worker keeps its own kind."""

    def record_gave_up(self) -> None:
        """A recording was given up after ``MAX_ATTEMPTS``."""
        ...

    def record_error(self, recording_id: uuid.UUID, exc: Exception) -> None:
        """The analysis of a recording failed; logs the error."""
        ...

    def record_skipped(self, recordings: int, reason: str) -> None:
        """Recordings were skipped with *reason*."""
        ...

    def maybe_emit_summary(self) -> None:
        """Log a summary when one is due."""
        ...

    def emit_final_summary(self) -> None:
        """Log the summary at the end of the loop."""
        ...


class AnalysisWorker[ModelT, StatsT: WorkerStats](SilvaService, ABC):
    """An analysis worker: claims recordings one at a time and stores what it finds.

    Args:
        env_settings: The worker's environment.
    """

    #: Module id of the analyzer: its key in ``recordings.analysis_state``,
    #: its health component and the prefix of the loop's log events.
    analyzer: ClassVar[str]

    #: The worker's counters; set by the subclass before :meth:`run`.
    stats: StatsT

    def __init__(self, env_settings: WorkerEnvSettings) -> None:
        """Initialize the shared infrastructure from *env_settings*."""
        super().__init__(
            instance_id=env_settings.INSTANCE_ID,
            workspace_path=env_settings.WORKSPACE_DIR,
            redis_url=env_settings.REDIS_URL,
            heartbeat_interval=env_settings.HEARTBEAT_INTERVAL_S,
        )
        self.env_settings = env_settings
        self.recordings_dir = Path(env_settings.RECORDINGS_DIR)

    # ------------------------------------------------------------------
    # What an analyzer decides
    # ------------------------------------------------------------------

    @abstractmethod
    async def ready_model(self) -> ModelT | None:
        """Return the model, ready to analyse; ``None`` ends :meth:`run` without a claim.

        It holds or retries as the analyzer's model needs, until it is
        stopped (``hold_unhealthy``).
        """

    async def on_ready(self, model: ModelT) -> None:
        """Do what comes once the model is ready, before the first claim."""

    async def before_claim(self) -> None:
        """Do what each round of the loop needs before it claims (housekeeping)."""

    def candidates(self) -> Sequence[ColumnElement[bool]]:
        """Return extra conditions a recording must meet to be claimed."""
        return ()

    def newest_first(self) -> bool:
        """Return whether the newest waiting recording is claimed first."""
        return False

    @abstractmethod
    def audio_path(self, recording: Recording) -> Path:
        """Return the path of the audio this analyzer reads for *recording*."""

    @abstractmethod
    async def analyse(self, recording: Recording, audio: Path, model: ModelT) -> AnalysisOutcome:
        """Analyse one claimed recording; no database transaction is open.

        Raises:
            UnsupportedSampleRateError: The audio is at a rate the model
                cannot analyse.
            AudioUnreadableError: The file holds no readable audio.
        """

    def model_key(self, model: ModelT) -> str | None:
        """Return the key stored with a recording the model gives up, if any."""
        return None

    async def before_finish(self, outcome: AnalysisOutcome) -> None:
        """Do what must be stored before the result (the species of its detections)."""

    def after_finish(
        self, recording: Recording, outcome: AnalysisOutcome, elapsed_s: float
    ) -> None:
        """Count a stored result and hand it on; it must not fail or block."""

    # ------------------------------------------------------------------
    # Owned by the skeleton
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Ready the model, then analyse recordings until shutdown."""
        model = await self.ready_model()
        if model is None:
            return
        await self.on_ready(model)
        self.health.update_status(self.analyzer, True, "idle")

        while not self._shutdown_event.is_set():
            self.health.touch()
            self.stats.maybe_emit_summary()

            # Snapshot Refresh: reload tuning parameters (ADR-0031)
            await self._refresh_config()

            try:
                self.health.update_status(self.analyzer, True, "polling")
                await self.before_claim()

                recording = await claim_next(
                    self.analyzer, newest_first=self.newest_first(), where=self.candidates()
                )
                if recording is None:
                    await asyncio.sleep(self.env_settings.POLLING_INTERVAL_S)
                    continue

                try:
                    await self._handle(recording, model)
                except asyncio.CancelledError:
                    # An orderly stop (SIGTERM cancels run()): the claim goes
                    # back uncounted. A hard kill leaves it to run out and
                    # count, which gives up a recording workers die on.
                    await self._release_claim(recording)
                    raise
                except ClaimLostError:
                    # Taken over after the lease ran out: the other worker's
                    # result stands, this one is dropped (files it wrote stay,
                    # they may be the files the other worker's rows name)
                    log.warning(
                        f"{self.analyzer}.claim_lost", recording_id=recording.id, when="finish"
                    )

            except Exception as exc:
                # Soft-fail transient database errors (ADR-0030)
                log.warning(f"{self.analyzer}.db_cycle_failed", error=str(exc))
                self.health.update_status(self.analyzer, False, "database_unavailable")
                await asyncio.sleep(self.env_settings.DB_RETRY_INTERVAL_S)
                continue

        self.stats.emit_final_summary()

    async def _handle(self, recording: Recording, model: ModelT) -> None:
        """Analyse a claimed recording and store its result or its fault.

        Only a fault of the recording or of its analysis is stored
        (:mod:`~silvasonic.analysis.policy`). A database error while the
        result is stored reaches the loop, which retries soft (ADR-0030):
        the claim stays, runs out, and the next attempt analyses the
        recording again and counts as one. Everything is stored under this
        claim (``claimed_at``); a claim lost meanwhile raises
        ``ClaimLostError`` to the loop, and nothing after the store happens.
        """
        claimed_at = claim_stamp(recording.analysis_state, self.analyzer)
        attempt = claim_attempt(recording.analysis_state, self.analyzer)
        if give_up(attempt):
            # Workers died on it again and again: give up instead of dying once more
            log.error(
                f"{self.analyzer}.attempts_exhausted",
                recording_id=recording.id,
                attempts=attempt - 1,
            )
            await self._finish_fault(recording, Fault.ATTEMPTS_EXHAUSTED, claimed_at, model)
            self.stats.record_gave_up()
            return
        if attempt > 1:
            log.warning(
                f"{self.analyzer}.claim_taken_over", recording_id=recording.id, attempt=attempt
            )

        audio = self.audio_path(recording)
        if not audio.exists():
            log.error(f"{self.analyzer}.file_missing", path=str(audio))
            await self._finish_fault(recording, Fault.FILE_MISSING, claimed_at, model)
            return

        self.health.update_status(self.analyzer, True, f"analyzing {recording.id}")
        started = time.perf_counter()
        try:
            outcome = await self.analyse(recording, audio, model)
        except ClaimLostError, SQLAlchemyError:
            # The database's error, not the recording's: the loop's soft fail
            raise
        except Exception as e:
            fault = classify(e, file_exists=audio.exists())
            state = state_for(fault, model=self.model_key(model))
            if fault is Fault.SAMPLE_RATE_UNSUPPORTED:
                # The file is not at the rate its database row names
                log.warning(
                    f"{self.analyzer}.unsupported_sample_rate",
                    recording_id=recording.id,
                    error=str(e),
                )
            if state.state == "skipped":
                await finish(self.analyzer, recording.id, state, claimed_at=claimed_at)
                self.stats.record_skipped(1, state.reason or fault.value)
                return
            self.stats.record_error(recording.id, e)
            # Store the fault in state; the error text is in the log
            await finish(self.analyzer, recording.id, state, claimed_at=claimed_at)
            return

        # From here on every error is the database's: it is not caught here
        await self.before_finish(outcome)
        await finish(
            self.analyzer,
            recording.id,
            outcome.state,
            list(outcome.detections),
            claimed_at=claimed_at,
        )
        self.after_finish(recording, outcome, time.perf_counter() - started)

    async def _finish_fault(
        self, recording: Recording, fault: Fault, claimed_at: str, model: ModelT
    ) -> None:
        """Store the entry *fault* ends the recording with, under the claim."""
        state = state_for(fault, model=self.model_key(model))
        await finish(self.analyzer, recording.id, state, claimed_at=claimed_at)

    async def _release_claim(self, recording: Recording) -> None:
        """Give the claim back, uncounted the first time (core ``pull.release``).

        Shielded, so that the stop that cancelled the analysis does not
        cancel this short transaction too. When it fails, the claim stays,
        runs out and counts as an attempt. A claim another worker holds by
        now stays as it is.
        """
        claimed_at = claim_stamp(recording.analysis_state, self.analyzer)
        try:
            await asyncio.shield(release(self.analyzer, recording.id, claimed_at=claimed_at))
        except ClaimLostError:
            log.warning(f"{self.analyzer}.claim_lost", recording_id=recording.id, when="release")
        except Exception as exc:
            log.warning(
                f"{self.analyzer}.claim_release_failed", recording_id=recording.id, error=str(exc)
            )
