"""BirdNET inference worker."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import importlib
import os
import re
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel
from silvasonic.birdnet.birdnet_stats import BirdnetStats
from silvasonic.birdnet.models import BIRDNET_PLUS_V3_0_12K, MODELS, BirdnetModel, verify_files
from silvasonic.birdnet.species import (
    ModelLabel,
    add_missing_common_names,
    label_species_id,
    register_species,
)
from silvasonic.birdnet.wait import wait_or_shutdown
from silvasonic.core.database.analysis_models import register_analysis_model
from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.pull import (
    MAX_ATTEMPTS,
    ClaimLostError,
    claim_attempt,
    claim_next,
    claim_stamp,
    count_pending,
    finish,
    release,
    release_exhausted,
)
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.database.session import get_session
from silvasonic.core.paths import models_dir
from silvasonic.core.schemas.analysis import (
    REASON_ATTEMPTS_EXHAUSTED,
    REASON_FILE_MISSING,
    REASON_SAMPLE_RATE_UNSUPPORTED,
    AnalysisState,
)
from silvasonic.core.schemas.birdnet_models import (
    AUTO,
    MIB,
    MODEL_VARIABLE,
    SMALLEST,
    RunnableModelKey,
    best_fitting,
    fallback_chain,
    memory_of,
    runnable,
)
from silvasonic.core.schemas.detections import BirdnetDetectionDetails
from silvasonic.core.schemas.settings import BirdnetSettings, StationSettings, valid_section
from silvasonic.core.schemas.status import (
    ANALYSIS_META_KEY,
    AnalysisMeta,
    ComponentHealthState,
    HealthComponent,
)
from silvasonic.core.service import SilvaService
from silvasonic.core.worker_marker import (
    is_marker_present,
    marker_path,
    wait_for_marker,
    wait_for_marker_removal,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    import numpy as np
    from silvasonic.birdnet.engine import OnnxEngine, OnnxRangeModel
    from silvasonic.birdnet.labels import LabelTable

log = structlog.get_logger()

# Lazy ML/numeric/audio imports (ADR-0042 §2.5, Ruling E-1): while idle without
# its activation marker, BirdNET keeps numpy, soundfile, soxr, and onnxruntime
# completely out of ``sys.modules``.  PEP 562 ``__getattr__`` preserves module
# attribute patching in unit/integration tests.
_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "np": ("numpy", None),
    "sf": ("soundfile", None),
    "allowed_classes": ("silvasonic.birdnet.engine", "allowed_classes"),
    "load_engine": ("silvasonic.birdnet.engine", "load_engine"),
    "load_range_model": ("silvasonic.birdnet.engine", "load_range_model"),
    "resample": ("silvasonic.birdnet.engine", "resample"),
    "read_label_table": ("silvasonic.birdnet.labels", "read_label_table"),
}


def _lazy(name: str) -> Any:
    """Resolve a lazy ML/numeric/audio dependency, honouring module-level test patches."""
    if name in globals():
        return globals()[name]
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = spec
    mod = importlib.import_module(module_name)
    value = getattr(mod, attr_name) if attr_name is not None else mod
    globals()[name] = value
    return value


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        return _lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Windows, timestamps and clips are counted at the rate the Recorder
# delivers (ADR-0011); a model that hears another rate gets resampled audio.
INPUT_SR = 48000
WINDOW_SECS = 3.0
WINDOW_SAMPLES = int(WINDOW_SECS * INPUT_SR)
# A recording shorter than this is not worth one zero-padded window.
MIN_CHUNK_SAMPLES = int(1.5 * INPUT_SR)
# The seam window spans a segment boundary: this much audio on either side.
SEAM_SAMPLES = WINDOW_SAMPLES // 2
# Legacy whole-second filenames and pre-rate-tracking journals may differ by up
# to 1 s at segment boundaries (rate-tracked runs stay within 20 ms); keep 1.0 s
# so older recordings remain contiguous.
CONTIGUITY_TOLERANCE_S = 1.0

#: Model directory resolved at import time via
#: :func:`silvasonic.core.paths.models_dir` (``SILVASONIC_BIRDNET_MODEL_DIR`` >
#: ``SILVASONIC_MODELS_DIR/birdnet`` > ``SILVASONIC_DATA_ROOT/models/birdnet`` >
#: ``/app/models``).  External probes (``scripts/birdnet_model_probe.py``)
#: import ``MODEL_DIR`` directly as a ``Path``; :class:`BirdNETService`
#: resolves ``self.model_dir`` per instance from :class:`BirdnetEnvSettings`
#: while still honouring tests that patch ``silvasonic.birdnet.service.MODEL_DIR``.
_DEFAULT_MODEL_DIR: Path = models_dir("birdnet")
MODEL_DIR: Path = _DEFAULT_MODEL_DIR

#: Process cgroup membership file (cgroup v2 unified entry ``0::<rel_path>``).
PROC_SELF_CGROUP = Path("/proc/self/cgroup")

#: Root mount point of the unified cgroup v2 hierarchy.
CGROUP_ROOT = Path("/sys/fs/cgroup")


class NoModelLoadedError(RuntimeError):
    """No model of the chain fits or loads."""


class _ShutdownRequestedError(Exception):
    """Internal signal that shutdown arrived during a startup retry wait."""


def _cgroup_v2_rel_path(proc_cgroup: Path) -> Path | None:
    """Parse the unified cgroup v2 relative path (``0::<rel_path>``) from *proc_cgroup*.

    When the process's cgroup lies outside its cgroup-namespace root, Linux
    reports ``..`` segments (e.g. ``0::/../slice``); clamp to ``Path()`` so
    ``memory_max_mib`` still reads ``<cgroup_root>/memory.max`` without ever
    escaping the cgroup mount.
    """
    try:
        text = proc_cgroup.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("0::"):
            rel = line[3:].strip()
            parts = [part for part in rel.split("/") if part and part != "."]
            if any(part == ".." for part in parts):
                return Path()
            return Path(*parts) if parts else Path()
    return None


def memory_max_mib(
    *,
    proc_cgroup: Path | None = None,
    cgroup_root: Path | None = None,
) -> int | None:
    """The worker's cgroup v2 memory limit in MiB; ``None`` where unbounded or unreadable.

    Parses ``0::<rel_path>`` from ``/proc/self/cgroup`` and walks from
    ``<cgroup_root>/<rel_path>/memory.max`` up to ``<cgroup_root>/memory.max``,
    returning the smallest finite integer limit in MiB (ADR-0042 §2.6, §2.10, B-9).
    """
    proc_path = PROC_SELF_CGROUP if proc_cgroup is None else proc_cgroup
    root = CGROUP_ROOT if cgroup_root is None else cgroup_root
    rel = _cgroup_v2_rel_path(proc_path)
    if rel is None:
        return None

    current = root / rel if rel.parts else root
    limits: list[int] = []
    while True:
        try:
            value = (current / "memory.max").read_text(encoding="ascii").strip()
        except OSError:
            value = ""
        if value.isdigit():
            limits.append(int(value))
        if current == root:
            break
        current = current.parent

    return min(limits) // MIB if limits else None


def write_clip(dest: Path, samples: np.ndarray, sample_rate: int) -> bool:
    """Write one clip whole or not at all; ``True`` if ``dest`` now holds it.

    libsndfile writes the header before the samples, so a write that fails
    half-way (a full disk) leaves a truncated file. The clip is written beside
    ``dest`` under a hidden temporary name that keeps the extension (the format
    follows it) and renamed into place only when complete; on any failure the
    temporary file is removed. A detection whose clip failed is stored without
    ``clip_path``, so no row could ever lead the Janitor to a partial file.
    """
    sf = _lazy("sf")
    tmp = dest.with_name(f".{dest.stem}.part{dest.suffix}")
    try:
        if dest.suffix.lower() == ".flac":
            sf.write(
                str(tmp),
                samples,
                sample_rate,
                format="FLAC",
                subtype="PCM_16",
                compression_level=0.625,
            )
        else:
            sf.write(str(tmp), samples, sample_rate)
        os.replace(tmp, dest)
        return True
    except Exception as e:
        tmp.unlink(missing_ok=True)
        log.warning("birdnet.clip_extraction_failed", error=str(e), path=str(dest))
        return False


async def register_models(model: BirdnetModel) -> None:
    """Record both sets of weights in ``analysis_models``, in one short transaction.

    Raises:
        AnalysisModelConflictError: If the database describes one of them
            differently; the worker must not store results under that row.
    """
    async with get_session() as session:
        for pinned in model.models:
            await register_analysis_model(session, pinned.info)
        await session.commit()


class NonFiniteScoresError(RuntimeError):
    """The model gave NaN or infinity for a window.

    ``NaN >= min_confidence`` is false, so without this check the recording
    would end as ``done`` with no detections and never be analysed again.
    It is a fault of the run, not of the recording.
    """


class UnsupportedSampleRateError(ValueError):
    """The audio file is not at the 48 kHz the Recorder delivers.

    Windows and timestamps are counted at 48 kHz (ADR-0011): the Recorder's
    processed stream is 48 kHz, and a raw-only profile is valid only for a
    48 kHz microphone.  The worker resamples from there for a model that
    hears another rate, never from an arbitrary file rate.
    """


def window_starts(n_samples: int, step: int) -> list[int]:
    """Return the start offsets of the analysis windows for one recording.

    Windows advance by ``step`` samples. When the last regular window ends
    before the recording does, one more window is aligned to the recording's
    end, so every sample is analysed at least once: a 10 s segment with 3 s
    windows and no overlap gets windows at 0, 3, 6 and 7 s. A recording
    shorter than one window gets a single zero-padded window, provided it
    holds at least ``MIN_CHUNK_SAMPLES``.

    Args:
        n_samples: Length of the recording in samples.
        step: Window advance in samples (window length minus overlap).

    Returns:
        Ascending window start offsets in samples.
    """
    if n_samples < MIN_CHUNK_SAMPLES:
        return []
    if n_samples <= WINDOW_SAMPLES:
        return [0]
    last_start = n_samples - WINDOW_SAMPLES
    starts = list(range(0, last_start + 1, step))
    if starts[-1] != last_start:
        starts.append(last_start)
    return starts


def is_contiguous(prev_start: datetime, prev_duration_s: float, start: datetime) -> bool:
    """Return whether a segment starts where the previous one of its device ended."""
    prev_end = prev_start + timedelta(seconds=prev_duration_s)
    return abs((start - prev_end).total_seconds()) <= CONTIGUITY_TOLERANCE_S


def read_tail(path: Path, n_samples: int) -> np.ndarray | None:
    """Read the last ``n_samples`` of a 48 kHz recording as mono float32.

    Returns ``None`` when the file is shorter or not at the model's rate.
    """
    sf = _lazy("sf")
    info = sf.info(str(path))
    if info.samplerate != INPUT_SR or info.frames < n_samples:
        return None
    tail, _ = sf.read(str(path), start=info.frames - n_samples, dtype="float32")
    if tail.ndim > 1:
        tail = tail.mean(axis=1)
    return tail


def birdnet_week(moment: datetime) -> int:
    """Map a date to BirdNET's 48-week year (four weeks per month, 1-48).

    The meta-model's species list depends on the season, so the week comes
    from the recording's own timestamp, not from the time of analysis.
    """
    return (moment.month - 1) * 4 + min(3, (moment.day - 1) // 7) + 1


ANALYZER_KEY = "birdnet"


def valid_settings[T: BaseModel](model: type[T], section: str, stored: Any, in_use: T | None) -> T:
    """The stored section as its model; a rejected field costs only itself.

    The rule is core's :func:`~silvasonic.core.schemas.settings.valid_section`;
    the worker logs every field at fault, and the stored row is left as it is.
    """
    value, rejected = valid_section(model, stored, in_use)
    if rejected:
        log.error(
            "birdnet.settings_invalid",
            section=section,
            errors=[{"field": item.field, "error": item.error} for item in rejected],
            replaced="section" if any(not item.field for item in rejected) else "fields",
            running_on="values in use" if in_use is not None else "defaults",
        )
    return value


class BirdNETService(SilvaService):
    """BirdNET singleton background worker.

    Pulls unanalyzed audio segments from the database, runs the BirdNET+ V3.0
    build selected by the ``model`` setting on ONNX Runtime, and stores
    detections.
    """

    service_name = "birdnet"
    service_port = 9500

    def __init__(self) -> None:
        """Initialize the BirdNET service."""
        from silvasonic.birdnet.settings import BirdnetEnvSettings

        env_settings = BirdnetEnvSettings()

        super().__init__(
            instance_id=env_settings.INSTANCE_ID,
            workspace_path=env_settings.WORKSPACE_DIR,
            redis_url=env_settings.REDIS_URL,
            heartbeat_interval=env_settings.HEARTBEAT_INTERVAL_S,
        )
        self.env_settings = env_settings
        self.birdnet_config: BirdnetSettings | None = None
        self.station_config: StationSettings | None = None
        # The build whose files are pinned in ``silvasonic.birdnet.models``;
        # every detection names its row in ``analysis_models`` (ADR-0046).
        # The ``model`` setting replaces it when the worker loads one.
        self.model = BIRDNET_PLUS_V3_0_12K
        self.model_id = self.model.acoustic.id
        self.geo_model_id = self.model.geo.id
        self.label_table: LabelTable | None = None
        self.range_model: OnnxRangeModel | None = None
        # A ``model`` value that could not be loaded: not tried again until
        # the setting changes, since every try reads and hashes the files.
        self.failed_model: str | None = None
        # The value the model in use was loaded for: a model, or ``auto``.
        self.model_setting: str | None = None
        # The model the Controller chose with the worker's limit (ADR-0020):
        # it holds for the container's life, and another choice is another
        # container.  Unset (a worker started by hand), the setting decides.
        self.controller_model = self._controller_model(env_settings.BIRDNET_MODEL)
        self.recordings_dir = Path(env_settings.RECORDINGS_DIR)
        self.model_dir = Path(env_settings.BIRDNET_MODEL_DIR)

        self.clips_dir = Path(env_settings.WORKSPACE_DIR) / "clips"
        self.clips_dir.mkdir(parents=True, exist_ok=True)

        # Initialize Two-Phase Logging stats
        self.stats = BirdnetStats()

        # Snapshot Refresh: monitor birdnet tuning + station location (ADR-0031)
        self._config_sections = ["birdnet", "station"]
        self._backlog_pending: int = 0
        self._model_load_lock = threading.Lock()

    @staticmethod
    def _controller_model(value: str | None) -> RunnableModelKey | None:
        """The model the Controller named, or None; a value no model has is logged and dropped."""
        if value is None or value == "":
            return None
        if runnable(value):
            return value
        log.error(
            "birdnet.model_variable_invalid",
            variable=MODEL_VARIABLE,
            value=value,
            consequence="the model setting decides",
        )
        return None

    def _model_dir(self) -> Path:
        """Return the model directory, honouring module-level ``MODEL_DIR`` patches."""
        if MODEL_DIR is not _DEFAULT_MODEL_DIR:
            return MODEL_DIR
        return self.model_dir

    def _wanted(self) -> str:
        """The model to run: the Controller's choice, else the ``model`` setting."""
        if self.controller_model is not None:
            return self.controller_model
        return self.birdnet_config.model if self.birdnet_config else AUTO

    def get_extra_meta(self) -> dict[str, Any]:
        """Inject backlog and operational metrics into the heartbeat (Phase 5)."""
        counters = AnalysisMeta(
            backlog_pending=self._backlog_pending,
            total_analyzed=self.stats.total_analyzed,
            total_detections=self.stats.total_hits,
            total_errors=self.stats.total_errors,
            avg_inference_ms=round(
                (self.stats.total_duration_s / max(1, self.stats.total_analyzed)) * 1000, 1
            ),
        )
        return {ANALYSIS_META_KEY: counters.model_dump(exclude_none=True)}

    async def load_config(self) -> None:
        """Load runtime configuration from the database.

        A section the model rejects does not end the worker (:func:`valid_settings`).
        """
        from silvasonic.core.database.models.system import SettingsSection
        from sqlalchemy import select

        async with get_session() as session:
            stmt = select(SettingsSection).where(
                SettingsSection.section.in_(["birdnet", "station"])
            )
            result = await session.execute(stmt)
            configs = {row.section: row.value for row in result.scalars()}

            self.birdnet_config = valid_settings(
                BirdnetSettings, "birdnet", configs.get("birdnet", {}), self.birdnet_config
            )
            self.station_config = valid_settings(
                StationSettings, "station", configs.get("station", {}), self.station_config
            )

    def _get_allowed_species_mask(self, labels: list[str], week: int) -> tuple[np.ndarray, bool]:
        """Build the boolean mask of species plausible at the location in ``week``.

        The range model of the model in use decides, at BirdNET's threshold
        of 0.03; a class it does not know (a sound class) is always allowed.

        Args:
            labels: Model labels, one per output class.
            week: BirdNET week (1-48) of the recordings the mask applies to.

        Returns:
            The mask and whether the location filter is active.
        """
        assert self.station_config is not None

        np = _lazy("np")
        loc_filter_active = False
        allowed_mask = np.ones(len(labels), dtype=bool)

        if self.station_config.latitude is not None and self.station_config.longitude is not None:
            loc_filter_active = True
            model_dir = self._model_dir()
            try:
                if self.range_model is None:
                    self.range_model = _lazy("load_range_model")(self.model, model_dir)
                if self.label_table is None:
                    self.label_table = _lazy("read_label_table")(self.model, model_dir)
                probabilities = self.range_model.probabilities(
                    self.station_config.latitude, self.station_config.longitude, week
                )
                allowed_mask = _lazy("allowed_classes")(probabilities, self.label_table.geo_index)
                log.info(
                    "birdnet.location_filter_active",
                    species_allowed=int(np.sum(allowed_mask)),
                    week=week,
                )
            except Exception as e:
                log.warning("birdnet.location_filter_failed", error=str(e))
                loc_filter_active = False
            finally:
                # Masks are cached per week: the range model is needed once a
                # week of recordings, not between.  Release it so it holds no
                # resident memory between weeks.
                self.range_model = None

        return allowed_mask, loc_filter_active

    async def _process_recording(
        self,
        recording: Recording,
        audio_path: Path,
        engine: OnnxEngine,
        labels: list[str],
        allowed_mask: np.ndarray,
        loc_filter_active: bool,
        week: int | None = None,
        lead_in_path: Path | None = None,
    ) -> list[Detection]:
        """Perform native inference on a single recording.

        ``week`` is the BirdNET week the species mask was built for; it is
        stored in each detection's details while the location filter is on.

        ``lead_in_path`` is the previous, contiguous segment of the same
        device. Its last 1.5 s are prepended, and one extra *seam window*
        spans the boundary, so a call cut in two by the segment split is
        analysed whole. A detection in the seam window starts up to 1.5 s
        before the recording does.
        """
        assert self.birdnet_config is not None
        assert self.station_config is not None

        np = _lazy("np")
        sf = _lazy("sf")
        resample = _lazy("resample")
        loop = asyncio.get_running_loop()

        # Load audio blocking call bound to executor
        def _load() -> tuple[np.ndarray, np.ndarray]:
            audio, sr = sf.read(str(audio_path), dtype="float32")
            if sr != INPUT_SR:
                # Windows and timestamps would be scaled wrongly, the
                # detections meaningless
                raise UnsupportedSampleRateError(
                    f"{audio_path.name} is at {sr} Hz, the worker expects {INPUT_SR} Hz"
                )
            if audio.ndim > 1:
                audio = audio.mean(axis=1)

            lead = None
            if lead_in_path is not None and len(audio) >= SEAM_SAMPLES:
                try:
                    lead = read_tail(lead_in_path, SEAM_SAMPLES)
                except Exception as e:  # the Janitor may have removed it meanwhile
                    log.debug("birdnet.lead_in_unreadable", path=str(lead_in_path), error=str(e))
            return audio, lead if lead is not None else np.zeros(0, dtype=np.float32)

        # The liveness watchdog is touched from this coroutine, on the event
        # loop, before each step handed to the executor, never from the
        # executor thread: a step that never returns must let it lapse, so
        # that systemd replaces the stuck worker.  One inference step stays
        # well below the 60 s watchdog interval.
        self.health.touch()
        audio, lead = await loop.run_in_executor(None, _load)

        # Slice segments
        overlap = self.birdnet_config.overlap_s
        step = int((WINDOW_SECS - overlap) * INPUT_SR)

        detections: list[Detection] = []
        sensitivity = self.birdnet_config.sensitivity

        # Window offsets index the buffer: lead-in (if any) + the recording
        offset = len(lead)
        starts = [s + offset for s in window_starts(len(audio), step)]
        if offset:
            starts.insert(0, 0)  # the seam window, centred on the boundary
            audio = np.concatenate([lead, audio])

        # The model's view of the same buffer: resampled once, not per window,
        # so no window starts with the resampler's warm-up
        rate = engine.sample_rate_hz
        self.health.touch()
        heard = await loop.run_in_executor(None, resample, audio, INPUT_SR, rate)
        model_window = engine.window_samples

        for start_idx in starts:
            if self._shutdown_event.is_set():
                break

            model_start = round(start_idx * rate / INPUT_SR)
            chunk = heard[model_start : model_start + model_window]
            if len(chunk) < model_window:
                padded = np.zeros(model_window, dtype=np.float32)
                padded[: len(chunk)] = chunk
                chunk = padded

            def _infer(c: np.ndarray = chunk) -> np.ndarray:
                return engine.scores(c, sensitivity)

            self.health.touch()
            scores = await loop.run_in_executor(None, _infer)
            if not np.isfinite(scores).all():
                raise NonFiniteScoresError(
                    f"{self.model.key} gave NaN or infinity for the window at "
                    f"{(start_idx - offset) / INPUT_SR:.1f} s"
                )

            # Mask and threshold filter
            mask = (scores >= self.birdnet_config.min_confidence) & allowed_mask
            hits = np.where(mask)[0]

            w_start_td = timedelta(seconds=(start_idx - offset) / INPUT_SR)
            w_end_td = w_start_td + timedelta(seconds=WINDOW_SECS)

            for i in hits:
                score = float(scores[i])
                parts = labels[i].split("_")

                label_basename = f"{parts[0]}_{parts[1]}" if len(parts) > 1 else parts[0]

                details = BirdnetDetectionDetails(
                    sensitivity=self.birdnet_config.sensitivity,
                    overlap_s=self.birdnet_config.overlap_s,
                    min_confidence=self.birdnet_config.min_confidence,
                    location_filter_active=loc_filter_active,
                    geo_model_id=self.geo_model_id if loc_filter_active else None,
                    lat=self.station_config.latitude,
                    lon=self.station_config.longitude,
                    week=week if loc_filter_active else None,
                )

                # Extraction: Create a lossless FLAC clip (ADR-0051)
                start_ms = int(w_start_td.total_seconds() * 1000)
                end_ms = int(w_end_td.total_seconds() * 1000)

                safe_label = re.sub(r"[^a-zA-Z0-9]", "", label_basename)
                clip_filename = f"{recording.id}_{start_ms}_{end_ms}_{safe_label}.flac"

                clip_path = self.clips_dir / clip_filename

                # Audio slicing logic: ± clip_padding_s
                pad_samples = int(self.birdnet_config.clip_padding_s * INPUT_SR)
                slice_start = max(0, start_idx - pad_samples)
                slice_end = min(len(audio), start_idx + WINDOW_SAMPLES + pad_samples)

                # Write audio inside executor, with IO try/except
                def _write_clip(
                    s_start: int = slice_start,
                    s_end: int = slice_end,
                    dest: Path = clip_path,
                    aud: np.ndarray = audio,
                ) -> bool:
                    return write_clip(dest, aud[s_start:s_end], INPUT_SR)

                self.health.touch()
                written = await loop.run_in_executor(None, _write_clip)
                det_clip_path = f"clips/{clip_filename}" if written else None

                det = Detection(
                    recording_id=recording.id,
                    analyzer="birdnet",
                    model_id=self.model_id,
                    started_at=recording.started_at + w_start_td,
                    ended_at=recording.started_at + w_end_td,
                    label=label_basename,
                    species_id=label_species_id(label_basename),
                    confidence=score,
                    details=details.model_dump(),
                    clip_path=det_clip_path,
                )
                detections.append(det)

        # Explicit memory cleanup
        del audio, heard
        gc.collect()

        return detections

    async def _previous_segment_path(
        self, session: AsyncSession, recording: Recording
    ) -> Path | None:
        """Return the file of the segment right before ``recording``, if contiguous.

        Same device, ending where ``recording`` starts, still on disk.  A gap
        (Recorder restart, device unplugged) or a deleted file yields ``None``.
        """
        result = await session.execute(
            select(
                Recording.started_at,
                Recording.duration_s,
                Recording.processed_path,
                Recording.raw_path,
            )
            .where(Recording.microphone_id == recording.microphone_id)
            .where(Recording.started_at < recording.started_at)
            .where(Recording.deleted_at.is_(None))
            .order_by(Recording.started_at.desc())
            .limit(1)
        )
        prev = result.first()
        if prev is None or not is_contiguous(
            prev.started_at, prev.duration_s, recording.started_at
        ):
            return None
        path = self.recordings_dir / (prev.processed_path or prev.raw_path)
        return path if path.exists() else None

    async def _claim_next_recording(self) -> Recording | None:
        """Claim the next recording to analyse, in one short transaction.

        The claim (``AnalysisClaim``) is committed before inference starts, so
        the database is free while the model runs (ADR-0037).  A claim older
        than ``CLAIM_LEASE`` belongs to a worker that died, or to a recording
        whose scores were not finite, and is taken over; the claim counts the
        attempts (``silvasonic.core.database.pull``).
        """
        assert self.birdnet_config is not None
        return await claim_next(
            ANALYZER_KEY, newest_first=self.birdnet_config.processing_order == "newest_first"
        )

    async def _finish_recording(
        self,
        recording: Recording,
        state: AnalysisState,
        detections: list[Detection] | None = None,
    ) -> None:
        """Store the detections and the result of one recording, in one transaction.

        The detections are counted in the hourly rollups in that transaction
        too (ADR-0037).  Only this analyzer's entry in ``analysis_state`` changes,
        and only while the worker still holds its claim on the recording.

        Raises:
            ClaimLostError: If another worker took the claim over meanwhile;
                nothing is stored then.
        """
        await finish(
            ANALYZER_KEY,
            recording.id,
            state,
            detections or (),
            claimed_at=claim_stamp(recording.analysis_state, ANALYZER_KEY),
            recording_started_at=recording.started_at,
        )

    async def _give_up_if_exhausted(self, recording: Recording) -> bool:
        """Store ``attempts_exhausted`` for a claim past ``MAX_ATTEMPTS``.

        Such a recording never finished: not-finite scores each time, a
        worker that died on it, or one stuck on it and stopped.  It is given
        up instead of tried again.

        Returns:
            Whether the recording was given up; if not, it is to be analysed.
        """
        attempt = claim_attempt(recording.analysis_state, ANALYZER_KEY)
        if attempt > MAX_ATTEMPTS:
            log.error("birdnet.attempts_exhausted", recording_id=recording.id, attempts=attempt - 1)
            await self._finish_recording(
                recording, AnalysisState.failed(REASON_ATTEMPTS_EXHAUSTED, model=self.model.key)
            )
            self.stats.record_gave_up()
            return True
        if attempt > 1:
            log.warning("birdnet.claim_taken_over", recording_id=recording.id, attempt=attempt)
        return False

    async def _release_exhausted(self) -> None:
        """Let the model now loaded try what an earlier model gave up.

        Runs at the start and after each change of model
        (``silvasonic.core.database.pull.release_exhausted``); entries from
        before the model was recorded never match a V3.0 build key and are
        released too.  Best effort: a database that fails here leaves the
        entries for the next start or change.
        """
        try:
            released = await release_exhausted(
                ANALYZER_KEY,
                self.model.key,
                legacy_model="",
                each_chunk=self.health.touch,
            )
        except Exception as exc:
            log.warning("birdnet.exhausted_release_failed", model=self.model.key, error=str(exc))
            return
        if released:
            log.info("birdnet.exhausted_released", model=self.model.key, recordings=released)

    async def _release_claim(self, recording: Recording) -> None:
        """Give the claim back, uncounted the first time (``pull.release``).

        Shielded, so that the stop that cancelled the analysis does not
        cancel this short transaction too.  When it fails, the claim stays,
        runs out and counts as an attempt.  A claim another worker holds by
        now stays as it is.
        """
        claimed_at = claim_stamp(recording.analysis_state, ANALYZER_KEY)
        try:
            await asyncio.shield(release(ANALYZER_KEY, recording.id, claimed_at=claimed_at))
        except ClaimLostError:
            log.warning("birdnet.claim_lost", recording_id=recording.id, when="release")
        except Exception as exc:
            log.warning("birdnet.claim_release_failed", recording_id=recording.id, error=str(exc))

    def _model_labels(self, labels: Iterable[str]) -> list[ModelLabel]:
        """Describe detected labels as classes of the loaded model's label table."""
        if self.label_table is None:
            raise RuntimeError("label_table is not loaded")
        known = self.label_table.by_name()
        return [known[label] for label in sorted(set(labels))]

    async def _activate_model(self, key: str) -> tuple[OnnxEngine, list[str]]:
        """Load the model the ``model`` setting names; the one in use until then stays.

        Only the pinned files are run, and only under a row that describes
        them (ADR-0046).  Loading reads hundreds of megabytes, so it runs
        beside the event loop.

        Returns:
            The engine and the label of each output class.

        Raises:
            KeyError: For a key no model is pinned under.
            Exception: Whatever verifying, reading, loading or registering raises.
        """
        assert self.birdnet_config is not None
        model = MODELS[key]
        threads = self.birdnet_config.thread_count
        model_dir = self._model_dir()

        def _load() -> tuple[OnnxEngine, LabelTable]:
            with self._model_load_lock:
                verify_files(model, model_dir)
                table = _lazy("read_label_table")(model, model_dir)
                return _lazy("load_engine")(model, model_dir, threads), table

        # A switch loads up to two models in a row: each load starts the
        # watchdog's interval afresh (touched on the event loop, see
        # ``_process_recording``)
        self.health.touch()
        engine, table = await asyncio.get_running_loop().run_in_executor(None, _load)
        await self._register_models(model)
        self.model = model
        self.model_id = model.acoustic.id
        self.geo_model_id = model.geo.id
        self.label_table = table
        self.range_model = None  # loaded with the first species mask
        log.info("birdnet.model_loaded", model=key, classes=len(table.labels))
        await self._add_missing_common_names(model, table)
        return engine, table.names

    async def _add_missing_common_names(self, model: BirdnetModel, table: LabelTable) -> None:
        """Give the species rows of the model's classes the languages they lack.

        Matched by species, not by label set: historical rows from older label
        sets gain V3.0's languages (``species.add_missing_common_names``).

        Once per load: a read without the write lock, then short write
        transactions for the rows that gain a name only.  A failure costs
        the names only, never the model: it is logged, and the next load
        tries again.
        """
        label_set = model.acoustic.label_set
        try:
            added = await add_missing_common_names(table.labels)
        except Exception as exc:
            log.warning(
                "birdnet.common_names_not_added",
                label_set=label_set,
                error=str(exc)[:200],
                error_type=type(exc).__name__,
            )
            return
        if added:
            log.info("birdnet.common_names_added", label_set=label_set, species=added)

    async def _register_models(self, model: BirdnetModel) -> None:
        """Register the model's rows, waiting out a database that is not available.

        A row that describes the model differently is final: the model must
        not run (``AnalysisModelConflictError`` is raised).  An error of the
        database (locked, unavailable, an I/O error, a refused schema
        version) says nothing about the model: it neither fails the model nor
        makes the worker fall back.  The worker reports ``database_unavailable``
        and tries again after ``DB_RETRY_INTERVAL_S`` (ADR-0030), until it is
        stopped.  Anything else is a fault of the code and is raised.
        """
        while True:
            try:
                await register_models(model)
                return
            # A raw sqlite3 error while connecting arrives wrapped as an
            # SQLAlchemyError (core tests/integration/test_connect_errors.py)
            except (SQLAlchemyError, OSError, SchemaVersionError) as exc:
                if self._shutdown_event.is_set():
                    raise _ShutdownRequestedError from exc
                log.warning("birdnet.model_registration_retry", model=model.key, error=str(exc))
                self.health.update_status(
                    HealthComponent.BIRDNET,
                    False,
                    "database_unavailable",
                    state=ComponentHealthState.FAILED,
                )
                self.health.touch()
                if await wait_or_shutdown(
                    self._shutdown_event, self.env_settings.DB_RETRY_INTERVAL_S
                ):
                    raise _ShutdownRequestedError from exc

    def _candidates(self, wanted: str) -> tuple[list[RunnableModelKey], str | None]:
        """``wanted``'s chain without builds that exceed the worker's limit.

        ``auto`` starts at the best V3.0 build whose limit fits ``memory.max``;
        where even BNL does not fit, no candidate is returned and the second
        element names both the memory the worker has and the memory it needs.

        A named build is checked against its peak; skipping it is logged as
        ``birdnet.model_too_large``.
        """
        limit = memory_max_mib()
        if limit is None:
            return list(fallback_chain(wanted)), None
        smallest = memory_of(SMALLEST)
        if wanted == AUTO:
            fitted = best_fitting(limit)
            if fitted is None:
                return (
                    [],
                    f"no BirdNET model fits in {limit} MiB (memory.max); "
                    f"{smallest.key} needs {smallest.limit_mib} MiB",
                )
            chain = fallback_chain(fitted)
        else:
            chain = fallback_chain(wanted)
        fitting = [key for key in chain if memory_of(key).peak_mib <= limit]
        if runnable(wanted) and wanted not in fitting:
            log.error(
                "birdnet.model_too_large",
                model=wanted,
                peak_mib=memory_of(wanted).peak_mib,
                memory_max_mib=limit,
                running_on=fitting[0] if fitting else None,
            )
        if not fitting:
            return (
                [],
                f"no model of {wanted!r} fits in {limit} MiB (memory.max); "
                f"{smallest.key} needs {smallest.peak_mib} MiB",
            )
        return fitting, None

    async def _activate_or_fall_back(self, key: str) -> tuple[OnnxEngine, list[str]]:
        """Load ``key``, else the next smaller V3.0 build down to BNL.

        The chain runs from ``key`` down to BNL (``fallback_chain``), past
        every build whose peak is above the worker's limit.  A build that fails
        to load gives way to the next smaller one; where BNL does not fit or
        does not load, raises :class:`NoModelLoadedError` so the worker holds
        with :meth:`hold_unhealthy` and a reason naming the memory it has and
        the memory it needs.

        Raises:
            NoModelLoadedError: When no build of the chain fits or loads.
        """
        self.model_setting = key
        first_error: str | None = None
        error: str | None = None
        candidates, unfit_reason = self._candidates(key)
        for candidate in candidates:
            try:
                loaded = await self._activate_model(candidate)
            except _ShutdownRequestedError:
                raise
            except Exception as exc:
                error = str(exc)
                first_error = first_error or error
            else:
                if first_error is not None:
                    self.failed_model = key
                    log.error(
                        "birdnet.model_fallback",
                        model=key,
                        running_on=candidate,
                        error=first_error,
                    )
                return loaded
            # Outside the except block, like in ``_switch_model``: a model
            # half loaded must be gone before the next one loads.
            gc.collect()
        if error is not None:
            limit = memory_max_mib()
            smallest = memory_of(SMALLEST)
            has = f"{limit} MiB (memory.max)" if limit is not None else "unbounded memory"
            needed_mib = smallest.limit_mib if key == AUTO else smallest.peak_mib
            raise NoModelLoadedError(
                f"{error}; worker has {has}, {smallest.key} needs {needed_mib} MiB"
            )
        raise NoModelLoadedError(
            unfit_reason or f"no model of {key!r} fits in {memory_max_mib()} MiB"
        )

    def _release_model(self) -> None:
        """Drop this object's references to the model in use before another one loads.

        Old and new together would exceed the worker's memory limit.  The
        engine itself is held by ``run()``, which drops it as well.
        """
        self.label_table = None
        self.range_model = None
        gc.collect()

    async def _switch_model(
        self, wanted: str, previous: str
    ) -> tuple[OnnxEngine, list[str]] | None:
        """Load ``wanted`` after the model in use was released, else the next smaller one.

        A failed value is kept in ``failed_model`` until the setting changes;
        ``birdnet.model_fallback`` names it and the model that runs instead.

        Returns:
            The engine and its labels, or None when no model of the chain loads
            or shutdown ends the wait.
        """
        try:
            return await self._activate_or_fall_back(wanted)
        except _ShutdownRequestedError:
            return None
        except Exception as exc:
            log.error(
                "birdnet.model_change_failed", model=wanted, previous=previous, error=str(exc)
            )
            self.failed_model = wanted
            return None

    def _marker_path(self) -> Path:
        """Resolve this worker's E-1 activation marker path."""
        raw = self.env_settings.WORKER_MARKERS_DIR
        override = Path(raw.strip()) if raw and raw.strip() else None
        return marker_path(ANALYZER_KEY, markers_dir=override)

    def _enter_idle_state(self) -> None:
        """Report healthy idle state for liveness and status heartbeats."""
        self.health.update_status(HealthComponent.BIRDNET, True, state=ComponentHealthState.IDLE)
        self.health.touch()
        if self._ctx.heartbeat is not None:
            self._ctx.heartbeat.set_activity(ComponentHealthState.IDLE.value)

    def _ensure_configs(self) -> None:
        """Ensure ``birdnet_config`` and ``station_config`` hold at least defaults."""
        if self.birdnet_config is None or self.station_config is None:
            # The database could not be read at the start (``load_config_failed``).
            # The first refresh of the loop reads the stored values before any
            # recording is claimed; until then the defaults hold.
            log.error(
                "birdnet.settings_unavailable",
                sections=[
                    section
                    for section, config in (
                        ("birdnet", self.birdnet_config),
                        ("station", self.station_config),
                    )
                    if config is None
                ],
                running_on="defaults",
            )
            self.birdnet_config = self.birdnet_config or BirdnetSettings()
            self.station_config = self.station_config or StationSettings()

    async def _ready_model(self) -> tuple[OnnxEngine, list[str]] | None:
        """Load the configured model chain or hold unhealthy until stopped."""
        self.health.update_status(
            HealthComponent.BIRDNET,
            True,
            "initializing native engine",
            state=ComponentHealthState.STARTING,
        )
        try:
            return await self._activate_or_fall_back(self._wanted())
        except _ShutdownRequestedError:
            return None
        except Exception as e:
            log.error("birdnet.init_failed", error=str(e))
            await self.hold_unhealthy(HealthComponent.BIRDNET, str(e))
            return None

    async def _ready_model_while_marked(
        self, marker: Path
    ) -> tuple[tuple[OnnxEngine, list[str]] | None, bool]:
        """Run ``_ready_model()`` while *marker* stays present (Ruling E-1).

        Races model loading/hold against :func:`wait_for_marker_removal` so
        removing the marker returns the worker to ``idle`` even if model load
        is held unhealthy, while keeping ``health.touch()`` fresh on every poll
        tick during slow model verification and runtime initialization.
        """
        ready_task = asyncio.create_task(self._ready_model())
        watch_task = asyncio.create_task(
            wait_for_marker_removal(
                marker,
                self._shutdown_event,
                poll_interval_s=self.env_settings.MARKER_POLL_INTERVAL_S,
                on_tick=self.health.touch,
            )
        )
        try:
            done, _pending = await asyncio.wait(
                {ready_task, watch_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_task in done:
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch_task
                loaded = ready_task.result()
                if not is_marker_present(marker) and not self._shutdown_event.is_set():
                    del loaded
                    return None, True
                return loaded, False

            marker_removed = watch_task.result()
            ready_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ready_task
            return None, marker_removed
        except BaseException:
            for task in (watch_task, ready_task):
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise

    async def _poll_loop(
        self,
        initial: list[tuple[OnnxEngine, list[str]]],
        *,
        marker: Path | None,
    ) -> bool:
        """Claim and analyse recordings until shutdown, fatal switch failure, or marker removal.

        ``initial`` transfers ownership of the initial ``(engine, labels)`` pair
        into this frame (via ``pop()``) so ``run()`` retains no reference that
        would keep the old model alive across a hot model switch.

        Returns:
            ``True`` if exited cleanly because *marker* was removed, ``False``
            when shutting down or exiting after an unrecoverable model switch.
        """
        engine, labels = initial.pop()
        # Species masks by BirdNET week, valid for the current location only.
        species_masks: dict[int, tuple[np.ndarray, bool]] = {}

        try:
            while not self._shutdown_event.is_set():
                if marker is not None and not is_marker_present(marker):
                    return True

                self.health.touch()
                self.stats.maybe_emit_summary()

                # --- Snapshot Refresh: reload tuning parameters (ADR-0031) ---
                prev_lat = self.station_config.latitude if self.station_config else None
                prev_lon = self.station_config.longitude if self.station_config else None
                await self._refresh_config()
                # Another model: free the one in use, load the new one, and step
                # down its chain if that fails.  A failed value waits for the next
                # change of the setting.  The Controller's choice does not change
                # here: another choice is another container.
                wanted = self._wanted()
                if wanted != self.failed_model:
                    self.failed_model = None
                if wanted not in (self.model_setting, self.failed_model):
                    previous = self.model.key
                    species_masks.clear()
                    del engine, labels
                    self._release_model()
                    switched = await self._switch_model(wanted, previous)
                    if switched is None:
                        if self._shutdown_event.is_set():
                            return False
                        # The previous model ran minutes ago: its failure now is
                        # most likely this process (memory the released model's
                        # runtime kept), not the image.  End; the Controller
                        # starts a fresh process, whose start steps down the
                        # chain or holds.
                        self.health.update_status(
                            HealthComponent.BIRDNET,
                            False,
                            "no model could be loaded",
                            state=ComponentHealthState.FAILED,
                        )
                        return False
                    engine, labels = switched
                    await self._release_exhausted()
                # A new location invalidates every cached species mask
                if self.station_config and (
                    self.station_config.latitude != prev_lat
                    or self.station_config.longitude != prev_lon
                ):
                    species_masks.clear()
                    log.info(
                        "birdnet.species_masks_reset",
                        lat=self.station_config.latitude,
                        lon=self.station_config.longitude,
                    )

                # Backlog update (for heartbeat meta)
                with contextlib.suppress(Exception):  # Best-effort — keep last known value
                    self._backlog_pending = await count_pending(ANALYZER_KEY)

                try:
                    self.health.update_status(
                        HealthComponent.BIRDNET, True, state=ComponentHealthState.IDLE
                    )

                    recording = await self._claim_next_recording()
                    if recording is None:
                        # No work found, wait for polling interval or shutdown
                        delay_s = (
                            min(
                                self.env_settings.POLLING_INTERVAL_S,
                                self.env_settings.MARKER_POLL_INTERVAL_S,
                            )
                            if marker is not None
                            else self.env_settings.POLLING_INTERVAL_S
                        )
                        await wait_or_shutdown(self._shutdown_event, delay_s)
                        continue

                    if await self._give_up_if_exhausted(recording):
                        continue

                    # Check file existence — DB stores relative paths, prefix with recordings_dir
                    rel_path = recording.processed_path or recording.raw_path
                    audio_path = self.recordings_dir / rel_path
                    if not audio_path.exists():
                        log.error("birdnet.file_missing", path=str(audio_path))
                        # Mark as failed in DB to prevent infinite loop
                        await self._finish_recording(
                            recording, AnalysisState.failed(REASON_FILE_MISSING)
                        )
                        continue

                    # Process — no database transaction is open while the model runs
                    self.health.update_status(
                        HealthComponent.BIRDNET,
                        True,
                        f"analyzing {recording.id}",
                        state=ComponentHealthState.RUNNING,
                    )
                    start_time = time.perf_counter()

                    try:
                        week = birdnet_week(recording.started_at)
                        if week not in species_masks:
                            species_masks[week] = self._get_allowed_species_mask(labels, week)
                        allowed_mask, loc_filter_active = species_masks[week]
                        async with get_session() as session:
                            lead_in_path = await self._previous_segment_path(session, recording)

                        detections = await self._process_recording(
                            recording,
                            audio_path,
                            engine,
                            labels,
                            allowed_mask,
                            loc_filter_active,
                            week,
                            lead_in_path,
                        )

                        if detections:
                            await register_species(
                                self._model_labels(d.label for d in detections),
                                self.model.acoustic.label_set,
                            )
                        await self._finish_recording(
                            recording, AnalysisState.done(len(detections)), detections
                        )
                        elapsed = time.perf_counter() - start_time
                        self.stats.record_analyzed(recording.id, elapsed, len(detections))

                    except asyncio.CancelledError:
                        # An orderly stop (SIGTERM cancels run()): the claim goes
                        # back uncounted.  A hard kill leaves it to run out and
                        # count, which gives up a recording workers die on.
                        await self._release_claim(recording)
                        raise

                    except ClaimLostError:
                        # Not an analysis error: the loop below logs it
                        raise

                    except NonFiniteScoresError as e:
                        # Not final: the claim stays ``running`` and is taken over
                        # after CLAIM_LEASE, like the claim of a worker that died;
                        # the attempt after MAX_ATTEMPTS gives the recording up.
                        self.stats.record_error(recording.id, e)

                    except UnsupportedSampleRateError as e:
                        log.warning(
                            "birdnet.unsupported_sample_rate",
                            recording_id=recording.id,
                            error=str(e),
                        )
                        await self._finish_recording(
                            recording, AnalysisState.skipped(REASON_SAMPLE_RATE_UNSUPPORTED)
                        )

                    except SQLAlchemyError:
                        # The database's error, not the recording's (reading the
                        # lead-in, registering species, storing the result): it
                        # goes to the soft fail below, as in the bat worker.  The
                        # claim stays ``running`` and is taken over after
                        # CLAIM_LEASE; storing ``failed`` would give up a recording
                        # that has nothing wrong with it.
                        raise

                    except Exception as e:
                        self.stats.record_error(recording.id, e)
                        # Store the failure in state; the error text is in the log
                        await self._finish_recording(recording, AnalysisState.failed())

                except ClaimLostError as exc:
                    # Taken over after the lease ran out: the other worker's
                    # result stands, this one is dropped (its clips stay, they
                    # may be the files the other worker's rows name)
                    log.warning("birdnet.claim_lost", recording_id=exc.recording_id)

                except Exception as exc:
                    # Soft-fail transient DB errors or post-rollback persistence failures (ADR-0030)
                    log.warning("birdnet.db_cycle_failed", error=str(exc))
                    self.health.update_status(
                        HealthComponent.BIRDNET,
                        False,
                        "database_unavailable",
                        state=ComponentHealthState.FAILED,
                    )
                    retry_s = (
                        min(
                            self.env_settings.DB_RETRY_INTERVAL_S,
                            self.env_settings.MARKER_POLL_INTERVAL_S,
                        )
                        if marker is not None
                        else self.env_settings.DB_RETRY_INTERVAL_S
                    )
                    await wait_or_shutdown(self._shutdown_event, retry_s)
                    continue
        finally:
            species_masks.clear()

        return False

    async def run(self) -> None:
        """Main inference loop (with optional E-1 presence-only idle activation)."""
        if not self.env_settings.WORKER_MARKER_REQUIRED:
            self._ensure_configs()
            loaded = await self._ready_model()
            if loaded is None:
                return
            initial = [loaded]
            loaded = None
            await self._release_exhausted()
            self.health.update_status(
                HealthComponent.BIRDNET, True, state=ComponentHealthState.IDLE
            )
            if self._ctx.heartbeat is not None:
                self._ctx.heartbeat.set_activity(ComponentHealthState.RUNNING.value)
            await self._poll_loop(initial, marker=None)
            self.stats.emit_final_summary()
            return

        marker = self._marker_path()
        while not self._shutdown_event.is_set():
            if not is_marker_present(marker):
                self._enter_idle_state()
                log.info("birdnet.waiting_for_marker", path=str(marker))
                activated = await wait_for_marker(
                    marker,
                    self._shutdown_event,
                    poll_interval_s=self.env_settings.MARKER_POLL_INTERVAL_S,
                    on_tick=self.health.touch,
                )
                if not activated:
                    break

            log.info("birdnet.marker_present", path=str(marker))
            await self._refresh_config()
            self._ensure_configs()
            loaded, marker_removed = await self._ready_model_while_marked(marker)
            if not marker_removed:
                if loaded is None:
                    break
                initial = [loaded]
                loaded = None
                await self._release_exhausted()
                self.health.update_status(
                    HealthComponent.BIRDNET, True, state=ComponentHealthState.IDLE
                )
                if self._ctx.heartbeat is not None:
                    self._ctx.heartbeat.set_activity(ComponentHealthState.RUNNING.value)

                deactivated = await self._poll_loop(initial, marker=marker)
                if self._shutdown_event.is_set() or not deactivated:
                    break

            log.info("birdnet.marker_removed", path=str(marker))
            loaded = None
            self.model_setting = None
            self.failed_model = None
            self._release_model()
            self._enter_idle_state()

        # Emit final summary on shutdown
        self.stats.emit_final_summary()
