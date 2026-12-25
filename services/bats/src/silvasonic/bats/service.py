"""Bat analysis worker (ADR-0046, milestone v0.15.0)."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import structlog
from silvasonic.analysis.worker import AnalysisOutcome, AnalysisWorker
from silvasonic.bats.constants import CLIPS_DIR, SAMPLE_RATE
from silvasonic.bats.settings import BatsEnvSettings
from silvasonic.bats.species import ANALYZER, register_species
from silvasonic.bats.stats import BatsStats
from silvasonic.core.database.analysis_models import (
    AnalysisModelConflictError,
    register_analysis_model,
)
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.models.system import SettingsSection
from silvasonic.core.database.pull import count_pending, mark_skipped
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.database.session import get_read_session, get_session
from silvasonic.core.schemas.analysis import CLAIM_LEASE, REASON_SAMPLE_RATE_UNSUPPORTED
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo
from silvasonic.core.schemas.bats import BatsAnalysisState, BatsSettings
from silvasonic.core.schemas.settings import valid_section
from silvasonic.core.schemas.status import (
    ANALYSIS_META_KEY,
    AnalysisMeta,
    ComponentHealthState,
    HealthComponent,
)
from silvasonic.core.service import HOLD_TOUCH_INTERVAL_S
from sqlalchemy import ColumnElement, select
from sqlalchemy.exc import SQLAlchemyError

if TYPE_CHECKING:
    from silvasonic.bats.analysis import RecordingAnalysis
    from silvasonic.bats.model import Classifier

log = structlog.get_logger()

# Lazy ML/numeric/audio imports (ADR-0042 §2.5, Ruling E-1): while idle without
# its activation marker, Bats keeps numpy, soundfile, and onnxruntime completely
# out of ``sys.modules``.  PEP 562 ``__getattr__`` preserves module attribute
# patching in unit/integration tests.
_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "analysis_steps": ("silvasonic.bats.analysis", "analysis_steps"),
    "clip_filename": ("silvasonic.bats.clips", "clip_filename"),
    "remove_partial_clips": ("silvasonic.bats.clips", "remove_partial_clips"),
    "write_clip": ("silvasonic.bats.clips", "write_clip"),
    "build_detection": ("silvasonic.bats.detections", "build_detection"),
    "clip_bounds_s": ("silvasonic.bats.detections", "clip_bounds_s"),
    "BsgBatModel": ("silvasonic.bats.model", "BsgBatModel"),
    "LABELS": ("silvasonic.bats.model", "LABELS"),
    "ModelFileError": ("silvasonic.bats.model", "ModelFileError"),
    "SelfTestError": ("silvasonic.bats.selftest", "SelfTestError"),
    "self_test": ("silvasonic.bats.selftest", "self_test"),
}


def _lazy(name: str) -> Any:
    """Resolve a lazy ML/numeric/audio dependency, honouring module-level test patches."""
    if name in globals():
        return globals()[name]
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = spec
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def _permanent_init_errors() -> tuple[type[Exception], ...]:
    """Return permanent model-init error types lazily (avoiding eager NumPy import)."""
    return (_lazy("ModelFileError"), _lazy("SelfTestError"), AnalysisModelConflictError)


def __getattr__(name: str) -> Any:
    if name == "PERMANENT_INIT_ERRORS":
        return _permanent_init_errors()
    if name in _LAZY_IMPORTS:
        return _lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


#: Section of the ``settings`` table the worker reads.
SETTINGS_SECTION = "bats"
#: Recordings of other sample rates marked as skipped by one statement.
SKIP_BATCH = 500
#: Seconds between two rounds of marking skipped recordings and counting the
#: backlog. Both read every recording that has no entry of this analyzer yet.
HOUSEKEEPING_INTERVAL_S = 30.0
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


class BatsService(AnalysisWorker["Classifier", BatsStats]):
    """Bat analysis worker: pulls ultrasonic recordings and stores bat passes.

    Reads the Raw stream of microphones that record at 384 kHz, looks for
    ultrasonic activity first and runs the model only where there is some.
    The loop around one recording, its claim and what becomes of a recording
    that is not analysed are the skeleton's (``silvasonic.analysis``).

    Args:
        model: The classifier to use instead of the one in the image; for tests.
    """

    analyzer = ANALYZER
    service_name = "bats"
    service_port = 9500

    def __init__(self, model: Classifier | None = None) -> None:
        """Initialize the worker; the model is opened in :meth:`run`."""
        env_settings = BatsEnvSettings()
        super().__init__(env_settings)
        self.env_settings: BatsEnvSettings = env_settings
        #: Defaults until ``load_config`` has read the section from the database.
        self.bats_config = BatsSettings()
        self.model_dir = Path(env_settings.BATS_MODEL_DIR)

        self.clips_dir = Path(env_settings.WORKSPACE_DIR) / CLIPS_DIR
        self.clips_dir.mkdir(parents=True, exist_ok=True)

        self.stats = BatsStats()

        # Snapshot Refresh: monitor the worker's tuning (ADR-0031)
        self._config_sections = [SETTINGS_SECTION]
        self._model = model
        self._model_load_lock = threading.Lock()
        self._provenance: AnalysisModelInfo | None = None
        self._backlog_pending = 0
        self._housekeeping_due = 0.0

    def get_extra_meta(self) -> dict[str, Any]:
        """Add backlog, counters and the model's provenance to the heartbeat."""
        analyzed = max(1, self.stats.total_analyzed)
        counters = AnalysisMeta(
            backlog_pending=self._backlog_pending,
            total_analyzed=self.stats.total_analyzed,
            total_detections=self.stats.total_hits,
            total_errors=self.stats.total_errors,
            avg_inference_ms=round(self.stats.total_duration_s / analyzed * 1000, 1),
            total_silent=self.stats.total_silent,
            total_skipped=self.stats.total_skipped,
            windows_total=self.stats.total_windows,
            windows_active=self.stats.total_windows_active,
        )
        return {
            ANALYSIS_META_KEY: counters.model_dump(exclude_none=True),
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

    def _load_model_serialized(self, model_dir: Path, threads: int) -> Classifier:
        """Open weights inside a process-wide lock so rapid E-1 toggles never overlap."""
        with self._model_load_lock:
            return cast("Classifier", _lazy("BsgBatModel")(model_dir, threads))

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
            self.health.touch()
            model = await loop.run_in_executor(
                None, self._load_model_serialized, self.model_dir, self.bats_config.thread_count
            )
            self.health.touch()
            result = await loop.run_in_executor(None, _lazy("self_test"), model)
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
            None, _lazy("remove_partial_clips"), self.clips_dir, modified_before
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
        steps = _lazy("analysis_steps")(audio_path, model, config)
        analysis: RecordingAnalysis | None = None
        while analysis is None:
            self.health.touch()
            analysis = await loop.run_in_executor(None, next, steps)

        labels = _lazy("LABELS")
        clip_bounds_fn = _lazy("clip_bounds_s")
        clip_filename_fn = _lazy("clip_filename")
        write_clip_fn = _lazy("write_clip")
        build_detection_fn = _lazy("build_detection")
        detections: list[Detection] = []
        for bat_pass in analysis.passes:
            clip_start_s, clip_end_s = clip_bounds_fn(
                bat_pass, analysis.duration_s, config.clip_padding_s
            )
            name = clip_filename_fn(
                recording.id, clip_start_s, clip_end_s, labels[bat_pass.label_index]
            )
            self.health.touch()
            written = await loop.run_in_executor(
                None, write_clip_fn, audio_path, self.clips_dir / name, clip_start_s, clip_end_s
            )
            detections.append(
                build_detection_fn(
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

    def candidates(self) -> Sequence[ColumnElement[bool]]:
        """Claim recordings at the model's 384 kHz only."""
        return [_ANALYSABLE]

    def newest_first(self) -> bool:
        """Claim in the order the settings name."""
        return self.bats_config.processing_order == "newest_first"

    def audio_path(self, recording: Recording) -> Path:
        """The Raw file; the database stores paths relative to the Recorder workspace."""
        return self.recordings_dir / recording.raw_path

    async def before_claim(self) -> None:
        """Skip what the model cannot analyse and count the backlog, on a timer."""
        await self._housekeeping()

    async def analyse(
        self, recording: Recording, audio: Path, model: Classifier
    ) -> AnalysisOutcome:
        """Analyse one recording into its entry and its passes."""
        analysis, detections = await self._analyse(recording, audio, model)
        state = BatsAnalysisState.analysed(
            detection_count=len(detections),
            activity_db=analysis.activity_db,
            windows=analysis.windows,
            windows_active=analysis.windows_active,
            trigger_min_frequency_hz=analysis.trigger_min_frequency_hz,
        )
        return AnalysisOutcome(state, detections)

    async def before_finish(self, outcome: AnalysisOutcome) -> None:
        """Store the species of the detections before the detections themselves."""
        if outcome.detections:
            await register_species({detection.label for detection in outcome.detections})

    def after_finish(
        self, recording: Recording, outcome: AnalysisOutcome, elapsed_s: float
    ) -> None:
        """Count the stored result."""
        # The entries this worker stores are its own (see ``analyse``)
        state = cast(BatsAnalysisState, outcome.state)
        self.stats.record_analyzed(
            recording.id,
            elapsed_s,
            len(outcome.detections),
            state.windows,
            state.windows_active,
        )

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
                self.health.update_status(
                    HealthComponent.BATS,
                    False,
                    "database_unavailable",
                    state=ComponentHealthState.FAILED,
                )
                self.health.touch()
                await self._wait_or_stop(self.env_settings.DB_RETRY_INTERVAL_S)
                if self._shutdown_event.is_set():
                    raise

    async def ready_model(self) -> Classifier | None:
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
        if self.env_settings.WORKER_MARKER_REQUIRED:
            await self._refresh_config()
        permanent_errors = _permanent_init_errors()
        while True:
            self.health.update_status(
                HealthComponent.BATS,
                True,
                "loading model",
                state=ComponentHealthState.STARTING,
            )
            model: Classifier | None = None
            permanent = False
            try:
                model = await self._open_model()
                # Results are stored only under a row that describes this model (ADR-0046)
                await self._register_model(model.provenance)
                return model
            except asyncio.CancelledError:
                del model
                self._model = None
                raise
            except permanent_errors as e:
                permanent, reason = True, str(e)
                log.error("bats.init_failed", error=reason)
            except Exception as e:
                reason = str(e)
                log.warning("bats.init_retry", error=reason, retry_in_s=INIT_RETRY_INTERVAL_S)
            del model
            self._model = None
            if permanent:
                await self.hold_unhealthy(HealthComponent.BATS, reason)
                return None
            self.health.update_status(
                HealthComponent.BATS, False, reason, state=ComponentHealthState.FAILED
            )
            await self._wait_or_stop(INIT_RETRY_INTERVAL_S)
            if self._shutdown_event.is_set():
                return None

    async def release_model(self) -> None:
        """Release loaded classifier and provenance before returning to idle (Ruling E-1)."""
        self._model = None
        self._provenance = None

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

    async def on_ready(self, model: Classifier) -> None:
        """Note the model and clean up after killed clip writes."""
        self._provenance = model.provenance
        log.info("bats.model_ready", **model_meta(model.provenance))
        try:
            await self._remove_partial_clips()
        except Exception as e:
            # Housekeeping: the files wait for the next start
            log.warning("bats.partial_clip_cleanup_failed", error=str(e))
