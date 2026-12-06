"""Bat analysis worker (ADR-0046, milestone v0.15.0)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from typing import Any

import structlog
from silvasonic.bats.analysis import RecordingAnalysis, UnsupportedSampleRateError, analysis_steps
from silvasonic.bats.clips import CLIPS_DIR, clip_filename, remove_partial_clips, write_clip
from silvasonic.bats.detections import build_detection, clip_bounds_s
from silvasonic.bats.model import LABELS, BsgBatModel, Classifier, ModelFileError
from silvasonic.bats.selftest import SelfTestError, self_test
from silvasonic.bats.settings import BatsEnvSettings
from silvasonic.bats.species import ANALYZER, label_species_id, register_species
from silvasonic.bats.spectrogram import SAMPLE_RATE
from silvasonic.bats.stats import BatsStats
from silvasonic.core.database.analysis_models import (
    AnalysisModelConflictError,
    register_analysis_model,
)
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import SettingsSection
from silvasonic.core.database.pull import (
    MAX_ATTEMPTS,
    ClaimLostError,
    claim_attempt,
    claim_next,
    claim_stamp,
    count_pending,
    finish,
    mark_skipped,
    release,
)
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.database.session import get_read_session, get_session
from silvasonic.core.enrichment.enrichment_task import EnrichmentTask
from silvasonic.core.schemas.analysis import (
    CLAIM_LEASE,
    REASON_ATTEMPTS_EXHAUSTED,
    REASON_ERROR,
    REASON_FILE_MISSING,
    REASON_SAMPLE_RATE_UNSUPPORTED,
    AnalysisState,
)
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo
from silvasonic.core.schemas.bats import BatsAnalysisState, BatsSettings
from silvasonic.core.schemas.settings import valid_section
from silvasonic.core.service import HOLD_TOUCH_INTERVAL_S, SilvaService
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

log = structlog.get_logger()

#: Section of the ``settings`` table the worker reads.
SETTINGS_SECTION = "bats"
#: Recordings of other sample rates marked as skipped by one statement.
SKIP_BATCH = 500
#: Seconds between two rounds of marking skipped recordings and counting the
#: backlog. Both read every recording that has no entry of this analyzer yet.
HOUSEKEEPING_INTERVAL_S = 30.0
#: Errors at start that every later attempt in the same container meets
#: again: weights that are not the pinned file, arithmetic that misses the
#: golden values, a model row that describes the model differently.
PERMANENT_INIT_ERRORS = (ModelFileError, SelfTestError, AnalysisModelConflictError)
#: Seconds between two attempts to start after any other error, such as a
#: read error of the weights. The backlog loses nothing by the wait, and
#: every attempt reads the 83 MB weights from the disk the Recorder writes to.
INIT_RETRY_INTERVAL_S = 300.0

#: The model's spectrogram is defined for 384 kHz only (see ``spectrogram``).
_ANALYSABLE = Recording.sample_rate_hz == SAMPLE_RATE
_NOT_ANALYSABLE = Recording.sample_rate_hz != SAMPLE_RATE


async def register_model(info: AnalysisModelInfo) -> str:
    """Record the model in ``analysis_models``, in one short transaction.

    Returns:
        The id every detection of the model stores in ``detections.model_id``.

    Raises:
        AnalysisModelConflictError: If the database describes the model
            differently; the worker must not store results under that row.
    """
    async with get_session() as session:
        model_id = await register_analysis_model(session, info)
        await session.commit()
    return model_id


def model_meta(info: AnalysisModelInfo) -> dict[str, str]:
    """The model as the heartbeat and the log name it."""
    return {
        "id": info.id,
        "name": info.name,
        "version": info.version,
        "weights_sha256": info.weights_sha256,
        "license": info.license,
    }


class BatsService(SilvaService):
    """Bat analysis worker: pulls ultrasonic recordings and stores bat passes.

    Reads the Raw stream of microphones that record at 384 kHz, looks for
    ultrasonic activity first and runs the model only where there is some.

    Args:
        model: The classifier to use instead of the one in the image; for tests.
    """

    service_name = "bats"
    service_port = 9500

    def __init__(self, model: Classifier | None = None) -> None:
        """Initialize the worker; the model is opened in :meth:`run`."""
        env_settings = BatsEnvSettings()

        super().__init__(
            instance_id=env_settings.INSTANCE_ID,
            workspace_path=env_settings.WORKSPACE_DIR,
            redis_url=env_settings.REDIS_URL,
            heartbeat_interval=env_settings.HEARTBEAT_INTERVAL_S,
        )
        self.env_settings = env_settings
        #: Defaults until ``load_config`` has read the section from the database.
        self.bats_config = BatsSettings()
        self.recordings_dir = Path(env_settings.RECORDINGS_DIR)
        self.model_dir = Path(env_settings.BATS_MODEL_DIR)

        self.clips_dir = Path(env_settings.WORKSPACE_DIR) / CLIPS_DIR
        self.clips_dir.mkdir(parents=True, exist_ok=True)

        self.stats = BatsStats()

        # Snapshot Refresh: monitor the worker's tuning (ADR-0031)
        self._config_sections = [SETTINGS_SECTION]
        self._model = model
        self._provenance: AnalysisModelInfo | None = None
        self._backlog_pending = 0
        self._housekeeping_due = 0.0

        # Pictures and descriptions of the bat species: Wikipedia lookups in a
        # task of their own, never in the analysis loop
        self.enrichment = EnrichmentTask(
            Path(env_settings.WORKSPACE_DIR), ANALYZER, label_species_id
        )

    def get_extra_meta(self) -> dict[str, Any]:
        """Add backlog, counters and the model's provenance to the heartbeat."""
        analyzed = max(1, self.stats.total_analyzed)
        return {
            "analysis": {
                "backlog_pending": self._backlog_pending,
                "total_analyzed": self.stats.total_analyzed,
                "total_detections": self.stats.total_hits,
                "total_errors": self.stats.total_errors,
                "avg_inference_ms": round(self.stats.total_duration_s / analyzed * 1000, 1),
                "total_silent": self.stats.total_silent,
                "total_skipped": self.stats.total_skipped,
                "windows_total": self.stats.total_windows,
                "windows_active": self.stats.total_windows_active,
            },
            "model": model_meta(self._provenance) if self._provenance else None,
        }

    async def load_config(self) -> None:
        """Load the worker's settings from the database.

        A station whose ``settings`` table has no ``bats`` section yet runs
        on the defaults of ``BatsSettings``.  A stored value the model
        rejects costs only its own field, which keeps its value in use
        (core's ``valid_section``); the worker logs ``bats.settings_invalid``.
        It reads in a snapshot, without the write lock, once per loop.
        """
        async with get_read_session() as session:
            value = (
                await session.execute(
                    select(SettingsSection.value).where(SettingsSection.section == SETTINGS_SECTION)
                )
            ).scalar_one_or_none()
        config, rejected = valid_section(BatsSettings, value or {}, self.bats_config)
        if rejected:
            log.error(
                "bats.settings_invalid",
                errors=[{"field": item.field, "error": item.error} for item in rejected],
                replaced="section" if any(not item.field for item in rejected) else "fields",
            )
        self.bats_config = config

    async def _open_model(self) -> Classifier:
        """Return the classifier.

        Opening the session verifies the weights; the self-test then checks
        that this machine computes the golden values with them. A classifier
        given to the constructor (tests) is used as it is.

        Raises:
            ModelFileError: If the weights are not the file the worker was built for.
            SelfTestError: If spectrogram or model miss the golden values.
        """
        if self._model is None:
            loop = asyncio.get_running_loop()
            model = await loop.run_in_executor(
                None, BsgBatModel, self.model_dir, self.bats_config.thread_count
            )
            result = await loop.run_in_executor(None, self_test, model)
            log.info(
                "bats.self_test_passed",
                segment_deviation=result.segment_deviation,
                logit_deviation=result.logit_deviation,
                blas_core=result.blas_core,
            )
            self._model = model
        return self._model

    async def _remove_partial_clips(self) -> int:
        """Remove what killed clip writes left behind, before the first claim.

        Files younger than ``CLAIM_LEASE`` stay; see
        :func:`~silvasonic.bats.clips.remove_partial_clips`.

        Returns:
            The number of files removed.
        """
        modified_before = time.time() - CLAIM_LEASE.total_seconds()
        loop = asyncio.get_running_loop()
        removed = await loop.run_in_executor(
            None, remove_partial_clips, self.clips_dir, modified_before
        )
        if removed:
            log.info("bats.partial_clips_removed", count=removed)
        return removed

    async def _housekeeping(self) -> None:
        """Skip what the model cannot analyse and count what is waiting.

        Recordings of another sample rate get their state in batches, with
        the reason, so the interface does not show them as pending for ever.
        A full batch means more are waiting: the next loop continues at once.
        """
        now = time.monotonic()
        if now < self._housekeeping_due:
            return
        skipped = await mark_skipped(
            ANALYZER,
            REASON_SAMPLE_RATE_UNSUPPORTED,
            where=[_NOT_ANALYSABLE],
            limit=SKIP_BATCH,
        )
        if skipped:
            self.stats.record_skipped(skipped, REASON_SAMPLE_RATE_UNSUPPORTED)
        self._backlog_pending = await count_pending(ANALYZER, where=[_ANALYSABLE])
        if skipped < SKIP_BATCH:
            self._housekeeping_due = now + HOUSEKEEPING_INTERVAL_S

    async def _analyse(
        self, recording: Recording, audio_path: Path, model: Classifier
    ) -> tuple[RecordingAnalysis, list[Detection]]:
        """Analyse one recording and write the clips of its passes.

        No database transaction is open here. Spectrogram, trigger and model
        run in a thread, one short step at a time, so the heartbeat keeps
        beating. Before every step the event loop touches the liveness
        watchdog: a long recording is many short steps, and the Controller
        keeps a worker only while its watchdog does not lapse.
        """
        config = self.bats_config
        loop = asyncio.get_running_loop()
        steps = analysis_steps(audio_path, model, config)
        analysis: RecordingAnalysis | None = None
        while analysis is None:
            self.health.touch()
            analysis = await loop.run_in_executor(None, next, steps)

        detections: list[Detection] = []
        for bat_pass in analysis.passes:
            clip_start_s, clip_end_s = clip_bounds_s(
                bat_pass, analysis.duration_s, config.clip_padding_s
            )
            name = clip_filename(
                recording.id, clip_start_s, clip_end_s, LABELS[bat_pass.label_index]
            )
            self.health.touch()
            written = await loop.run_in_executor(
                None, write_clip, audio_path, self.clips_dir / name, clip_start_s, clip_end_s
            )
            detections.append(
                build_detection(
                    recording_id=recording.id,
                    recording_started_at=recording.started_at,
                    duration_s=analysis.duration_s,
                    bat_pass=bat_pass,
                    model_id=model.provenance.id,
                    min_confidence=config.min_confidence,
                    clip_path=f"{CLIPS_DIR}/{name}" if written else None,
                    clip_span_s=(clip_start_s, clip_end_s) if written else None,
                )
            )
        return analysis, detections

    async def _handle(self, recording: Recording, model: Classifier) -> None:
        """Analyse a claimed recording and store its result.

        Only a failure of the analysis itself is stored as ``failed``. A
        database error while the result is stored reaches the loop, which
        retries soft (ADR-0030): the claim stays, runs out, and the next
        attempt analyses the recording again and counts as one. Every result
        is stored under this claim (``claimed_at``); a claim lost meanwhile
        raises ``ClaimLostError`` to the loop, and nothing after the store
        (statistics, enrichment) happens.
        """
        claimed_at = claim_stamp(recording.analysis_state, ANALYZER)
        attempt = claim_attempt(recording.analysis_state, ANALYZER)
        if attempt > MAX_ATTEMPTS:
            # Workers died on it again and again: give up instead of dying once more
            log.error("bats.attempts_exhausted", recording_id=recording.id, attempts=attempt - 1)
            await finish(
                ANALYZER,
                recording.id,
                AnalysisState.failed(REASON_ATTEMPTS_EXHAUSTED),
                claimed_at=claimed_at,
            )
            self.stats.record_gave_up()
            return
        if attempt > 1:
            log.warning("bats.claim_taken_over", recording_id=recording.id, attempt=attempt)

        # The database stores paths relative to the Recorder workspace
        audio_path = self.recordings_dir / recording.raw_path
        if not audio_path.exists():
            log.error("bats.file_missing", path=str(audio_path))
            await finish(
                ANALYZER,
                recording.id,
                AnalysisState.failed(REASON_FILE_MISSING),
                claimed_at=claimed_at,
            )
            return

        self.health.update_status("bats", True, f"analyzing {recording.id}")
        started = time.perf_counter()
        try:
            analysis, detections = await self._analyse(recording, audio_path, model)

        except UnsupportedSampleRateError as e:
            # The file is not at the rate its database row names
            log.warning("bats.unsupported_sample_rate", recording_id=recording.id, error=str(e))
            await finish(
                ANALYZER,
                recording.id,
                AnalysisState.skipped(REASON_SAMPLE_RATE_UNSUPPORTED),
                claimed_at=claimed_at,
            )
            self.stats.record_skipped(1, REASON_SAMPLE_RATE_UNSUPPORTED)
            return

        except Exception as e:
            self.stats.record_error(recording.id, e)
            # Deleted while it was read (the Janitor's Panic level) is no analysis error
            reason = REASON_FILE_MISSING if not audio_path.exists() else REASON_ERROR
            # Store the failure in state; the error text is in the log
            await finish(
                ANALYZER, recording.id, AnalysisState.failed(reason), claimed_at=claimed_at
            )
            return

        # From here on every error is the database's: it is not caught here
        if detections:
            await register_species({detection.label for detection in detections})
        state = BatsAnalysisState.analysed(
            detection_count=len(detections),
            activity_db=analysis.activity_db,
            windows=analysis.windows,
            windows_active=analysis.windows_active,
            trigger_min_frequency_hz=analysis.trigger_min_frequency_hz,
        )
        await finish(ANALYZER, recording.id, state, detections, claimed_at=claimed_at)
        self.stats.record_analyzed(
            recording.id,
            time.perf_counter() - started,
            len(detections),
            analysis.windows,
            analysis.windows_active,
        )
        # Handing over returns at once: no I/O, and nothing from the lookup comes back here
        self.enrichment.enqueue(detection.label for detection in detections)

    async def _release_claim(self, recording: Recording) -> None:
        """Give the claim back, uncounted the first time (core ``pull.release``).

        Shielded, so that the stop that cancelled the analysis does not
        cancel this short transaction too. When it fails, the claim stays,
        runs out and counts as an attempt. A claim another worker holds by
        now stays as it is.
        """
        claimed_at = claim_stamp(recording.analysis_state, ANALYZER)
        try:
            await asyncio.shield(release(ANALYZER, recording.id, claimed_at=claimed_at))
        except ClaimLostError:
            log.warning("bats.claim_lost", recording_id=recording.id, when="release")
        except Exception as exc:
            log.warning("bats.claim_release_failed", recording_id=recording.id, error=str(exc))

    async def _register_model(self, info: AnalysisModelInfo) -> None:
        """Register the model's row, waiting out a database that is not available.

        A row that describes the model differently is final
        (``AnalysisModelConflictError`` is raised). An error of the database
        (locked, unavailable, an I/O error, a refused schema version) says
        nothing about the model: the worker reports ``database_unavailable``
        and tries again after ``DB_RETRY_INTERVAL_S`` (ADR-0030), until it is
        stopped. Anything else is a fault of the code and is raised.
        """
        while True:
            try:
                await register_model(info)
                return
            # A raw sqlite3 error while connecting arrives wrapped as an SQLAlchemyError
            except (SQLAlchemyError, OSError, SchemaVersionError) as exc:
                if self._shutdown_event.is_set():
                    raise
                log.warning("bats.model_registration_retry", error=str(exc))
                self.health.update_status("bats", False, "database_unavailable")
            self.health.touch()
            await asyncio.sleep(self.env_settings.DB_RETRY_INTERVAL_S)

    async def _teardown(self) -> None:
        """Stop the enrichment task, then the shared infrastructure."""
        try:
            await self.enrichment.stop()
        finally:
            await super()._teardown()

    async def _ready_model(self) -> Classifier | None:
        """Open the model and register its row; ``None`` once stopped without one.

        An error of :data:`PERMANENT_INIT_ERRORS` holds the worker until it
        is stopped (``hold_unhealthy``): another attempt in this container
        fails the same way, and ending would make the Controller start it
        into the same failure within seconds. The next start of its container
        tries again. Any other error, a read error of the weights for
        instance, is tried again after :data:`INIT_RETRY_INTERVAL_S`; the
        health endpoint reports it meanwhile.

        It lets go of the failed model before either wait, so that a waiting
        worker keeps no ONNX session in its memory limit. The exception's
        frames hold the model as well; the event loop and the executor let go
        of them as soon as the wait first yields.
        """
        while True:
            self.health.update_status("bats", True, "loading model")
            model: Classifier | None = None
            permanent = False
            try:
                model = await self._open_model()
                # Results are stored only under a row that describes this model (ADR-0046)
                await self._register_model(model.provenance)
                return model
            except PERMANENT_INIT_ERRORS as e:
                permanent, reason = True, str(e)
                log.error("bats.init_failed", error=reason)
            except Exception as e:
                reason = str(e)
                log.warning("bats.init_retry", error=reason, retry_in_s=INIT_RETRY_INTERVAL_S)
            del model
            self._model = None
            if permanent:
                await self.hold_unhealthy("bats", reason)
                return None
            self.health.update_status("bats", False, reason)
            await self._wait_or_stop(INIT_RETRY_INTERVAL_S)
            if self._shutdown_event.is_set():
                return None

    async def _wait_or_stop(self, seconds: float) -> None:
        """Wait *seconds* or until stopped, touching the liveness watchdog meanwhile."""
        deadline = time.monotonic() + seconds
        while not self._shutdown_event.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            self.health.touch()
            # Waits on the event itself, so a patched ``asyncio.sleep`` cannot make it spin
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._shutdown_event.wait(), min(left, HOLD_TOUCH_INTERVAL_S)
                )

    async def run(self) -> None:
        """Open the model, then analyse recordings until shutdown."""
        model = await self._ready_model()
        if model is None:
            return

        self._provenance = model.provenance
        log.info("bats.model_ready", **model_meta(model.provenance))
        try:
            await self._remove_partial_clips()
        except Exception as e:
            # Housekeeping: the files wait for the next start
            log.warning("bats.partial_clip_cleanup_failed", error=str(e))
        self.health.update_status("bats", True, "idle")

        self.enrichment.start()
        while not self._shutdown_event.is_set():
            self.health.touch()
            self.stats.maybe_emit_summary()

            # Snapshot Refresh: reload tuning parameters (ADR-0031)
            await self._refresh_config()

            try:
                self.health.update_status("bats", True, "polling")
                await self._housekeeping()

                recording = await claim_next(
                    ANALYZER,
                    newest_first=self.bats_config.processing_order == "newest_first",
                    where=[_ANALYSABLE],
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
                    # result stands, this one is dropped (its clips stay, they
                    # may be the files the other worker's rows name)
                    log.warning("bats.claim_lost", recording_id=recording.id, when="finish")

            except Exception as exc:
                # Soft-fail transient database errors (ADR-0030)
                log.warning("bats.db_cycle_failed", error=str(exc))
                self.health.update_status("bats", False, "database_unavailable")
                await asyncio.sleep(self.env_settings.DB_RETRY_INTERVAL_S)
                continue

        self.stats.emit_final_summary()
