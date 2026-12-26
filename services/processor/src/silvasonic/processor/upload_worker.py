"""Main upload worker orchestrator for Cloud Sync (v0.6.0).

Chains work polling, FLAC encoding, path building, uploading, and audit logging.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import structlog
from pydantic import ValidationError
from silvasonic.core.archive import (
    BAT_ANALYZER,
    WARNING_PHASES,
    BudgetPhase,
    BudgetState,
    archived_bytes,
    budget_state,
    period_bounds,
    station_zone,
    within_window,
)
from silvasonic.core.crypto import load_encryption_key
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.settings import ArchiveSettings, SyncSettings
from silvasonic.core.schemas.status import (
    LEGACY_DETAIL_DISABLED,
    LEGACY_DETAIL_OUTSIDE_WINDOW,
    ComponentHealthState,
    HealthComponent,
)
from silvasonic.processor.modules.archive_selection import FileChoice, select_files
from silvasonic.processor.modules.audit_logger import (
    log_upload_attempt,
    mark_target_failing,
    settle_recording,
)
from silvasonic.processor.modules.flac_encoder import FlacEncodingError, encode_wav_to_flac
from silvasonic.processor.modules.path_builder import build_remote_path, station_folder
from silvasonic.processor.modules.rclone_client import RcloneClient
from silvasonic.processor.modules.upload_stats import UploadStats
from silvasonic.processor.modules.work_poller import (
    PendingRecording,
    find_pending_uploads,
)
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger()

#: ``modules.id`` of the switch that turns cloud upload on and off.
CLOUD_SYNC_MODULE_ID = "cloud_sync"

#: Seconds between two counts of the period's uploaded bytes in the database;
#: in between, the worker adds each upload's size itself.
BUDGET_RESYNC_S = 600.0

#: Recordings in a row the target refuses (not the network) before the batch
#: ends: a target that refuses everything, a full disk it does not name, must
#: not hold back every recording of the queue for its retry cooldown.
TARGET_FAILURE_STREAK = 5


def validation_reasons(error: ValidationError) -> str:
    """Which fields failed and why, never their values.

    pydantic's own text quotes every input, and the sync settings hold the
    target's credentials; logs travel on to Redis (S-01).
    """
    return "; ".join(
        f"{'.'.join(map(str, err['loc'])) or '(section)'}: {err['msg']}"
        for err in error.errors(include_url=False, include_input=False, include_context=False)
    )


class UploadWorker:
    """Orchestrates the background upload pipeline."""

    def __init__(
        self,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        health_monitor: HealthMonitor,
        recordings_dir: Path,
        stats: UploadStats | None = None,
        temp_dir: Path | None = None,
        *,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        """Initialize the UploadWorker.

        Args:
            session_factory: Opens a database session.
            health_monitor: Receives the worker's health.
            recordings_dir: Root of the Recorder workspace.
            stats: Upload statistics and their logging.
            temp_dir: Scratch directory for encoding legacy WAV files to FLAC
                before upload; defaults to ``<system temp>/silvasonic-upload``.
                Source FLAC recordings are uploaded directly without copying.
            on_progress: Optional callback invoked during active file uploads;
                defaults to ``health_monitor.touch`` for standalone callers.
        """
        self.session_factory = session_factory
        self.health = health_monitor
        self._on_progress: Callable[[], None] = (
            on_progress if on_progress is not None else health_monitor.touch
        )
        self._recordings_dir = recordings_dir
        self._temp_dir = temp_dir or Path(tempfile.gettempdir()) / "silvasonic-upload"
        self.stats = stats or UploadStats()
        self._shutdown_event = asyncio.Event()
        #: The last budget state, for the health message and the API.
        self.budget: BudgetState | None = None
        #: Why the last batch ended early: ``connection_error``,
        #: ``target_full`` or ``target_failing``.
        self.abort_reason: str | None = None
        #: Failed attempts of the current streak of refused recordings.
        self._refusals: list[uuid.UUID] = []
        self._used_bytes = 0
        self._used_period: tuple[datetime, datetime] | None = None
        self._used_synced_at = 0.0
        #: The station's time zone for the upload window (``station.timezone``).
        self.zone: tzinfo = UTC
        #: The ``station.timezone`` the zone was last resolved from.
        self._zone_name: str | None = None
        self._zone_resolved = False
        #: Whether the last ``sync`` row read was one the model refuses.
        self.config_invalid = False

    async def _fetch_config(self) -> tuple[str | None, SyncSettings | None, bool]:
        """Fetch the station's archive folder, sync settings and the cloud_sync module switch.

        Returns:
            ``(station, settings, enabled)``.  ``station`` is the station's
            folder in the archive, ``None`` while the ``station`` section has
            no ID (the Controller's seeder gives it one).  ``enabled`` is
            ``False`` when the ``cloud_sync`` row of ``modules`` is disabled
            or absent.
        """
        async with self.session_factory() as session:
            station_conf = await session.get(SettingsSection, "station")
            station = self._station_folder(station_conf.value if station_conf else {})
            zone_name = station_conf.value.get("timezone") if station_conf else None
            self._set_zone(zone_name if isinstance(zone_name, str) else None)

            # Get the module switch
            module = await session.get(Module, CLOUD_SYNC_MODULE_ID)
            enabled = bool(module is not None and module.enabled)

            # Get sync settings
            sync_conf = await session.get(SettingsSection, "sync")
            self.config_invalid = False
            if not sync_conf:
                return station, None, enabled

            try:
                settings = SyncSettings(**sync_conf.value)
                return station, settings, enabled
            except ValidationError as e:
                reasons = validation_reasons(e)
            except TypeError as e:
                # Not a mapping: the type alone, its text may quote the value.
                reasons = type(e).__name__
            # Strict: no default stands in for a refused field (a broken window
            # is not "always", a broken budget not "none"); nothing goes up.
            self.config_invalid = True
            log.error("upload_worker.config_invalid", reasons=reasons)
            return station, None, enabled

    @staticmethod
    def _station_folder(value: object) -> str | None:
        """The archive folder of the ``station`` section, ``None`` without a usable ID.

        Without its ID no file goes up: the folder is the ID, never the name
        (ADR-0040 §2.7).
        """
        if not isinstance(value, dict):
            return None
        try:
            return station_folder(uuid.UUID(str(value["id"])))
        except KeyError, ValueError:
            return None

    def _report(
        self,
        healthy: bool,
        details: str = "",
        *,
        state: ComponentHealthState | None = None,
    ) -> None:
        """Report the worker's state as an optional component of the Processor's health.

        Optional: an upload that fails, or settings that stop it, must not
        make the Processor unhealthy, which also runs the Indexer and the
        Janitor and would be restarted for it.  The Station API reads the
        component itself (``GET /sync``, ``sync.failing``).
        """
        self.health.update_status(
            HealthComponent.UPLOAD_WORKER, healthy, details, required=False, state=state
        )

    def _set_zone(self, name: str | None) -> None:
        """Resolve the window's time zone; log once per change of ``station.timezone``."""
        if self._zone_resolved and name == self._zone_name:
            return
        self.zone, problem = station_zone(name)
        self._zone_name, self._zone_resolved = name, True
        if problem is not None:
            (log.warning if problem == "unknown_timezone" else log.info)(
                "upload_worker.window_in_utc", reason=problem, timezone=name
            )

    async def _budget(self, session: AsyncSession, archive: ArchiveSettings) -> BudgetState:
        """The archive's budget state now, from a byte count kept between batches.

        The bytes uploaded in the period are counted in the database once and
        again every ``BUDGET_RESYNC_S``; in between, every upload adds its size.
        """
        now = datetime.now(UTC)
        bounds = period_bounds(archive)
        if archive.budget_bytes is None or bounds is None:
            self._used_bytes, self._used_period = 0, None
        elif bounds != self._used_period or (
            time.monotonic() - self._used_synced_at >= BUDGET_RESYNC_S
        ):
            self._used_bytes = await archived_bytes(session, *bounds)
            self._used_period = bounds
            self._used_synced_at = time.monotonic()
        state = budget_state(archive, self._used_bytes, now)
        self._report_budget_change(state)
        return state

    def _report_budget_change(self, state: BudgetState) -> None:
        """Log each change of the budget's phase once (ADR-0040 §2.4)."""
        previous = self.budget.phase if self.budget is not None else None
        if previous is not None and previous != state.phase:
            (log.warning if state.phase in WARNING_PHASES else log.info)(
                "upload_worker.budget_phase_changed",
                phase=state.phase.value,
                previous=previous.value,
                used_bytes=state.used_bytes,
                allowance_bytes=state.allowance_bytes,
                budget_bytes=state.budget_bytes,
                exhausted_on=str(state.exhausted_on) if state.exhausted_on else None,
            )
        self.budget = state

    async def _upload_one(
        self,
        session: AsyncSession,
        rclone: RcloneClient,
        item: PendingRecording,
        choice: FileChoice,
    ) -> tuple[bool, str | None]:
        """Encode and upload one file.

        Returns:
            ``(uploaded, abort)``: ``abort`` names why the batch must end
            (``connection_error``, ``target_full``), ``None`` otherwise.
        """
        target_filename = choice.path.with_suffix(".flac").name
        remote_path = build_remote_path(
            item.station,
            item.profile_slug,
            item.hardware_id,
            item.started_at,
            target_filename,
            choice.stream,
        )

        # 1. Pass through files already recorded as FLAC (ADR-0051);
        #    encode legacy WAV files into temp_dir (local temp directory) in-process.
        already_flac = choice.path.suffix.lower() == ".flac"
        if already_flac:
            flac_path = choice.path
        else:
            try:
                flac_path = await encode_wav_to_flac(choice.path, self._temp_dir)
            except (FlacEncodingError, OSError, RuntimeError) as e:
                try:
                    size_bytes = choice.path.stat().st_size
                except FileNotFoundError:
                    # Gone since the check (the Janitor): skip it like a missing file.
                    log.warning("upload_worker.file_missing", file=choice.path.name)
                    return False, None
                self.stats.record_attempt(False, 0, choice.path.name, remote_path, 0.0)
                await log_upload_attempt(
                    session,
                    item.recording_id,
                    target_filename,
                    remote_path,
                    size_bytes,
                    False,
                    str(e),
                    0.0,
                    stream=choice.stream,
                )
                await session.commit()
                return False, None

        # 2. Upload
        # Capture file size before uploading so a failed attempt is still audited
        # even if the Janitor unlinks the source FLAC during the transfer.
        try:
            pre_upload_size = flac_path.stat().st_size
        except OSError:
            pre_upload_size = 0

        try:
            self._on_progress()
            result = await rclone.upload_file(flac_path, remote_path)
            self._on_progress()
            self.stats.record_attempt(
                result.success,
                result.bytes_transferred,
                choice.path.name,
                remote_path,
                result.duration_s,
            )
            # 3. Audit Logging
            if result.success:
                size = result.bytes_transferred
            else:
                try:
                    size = flac_path.stat().st_size
                except OSError:
                    size = pre_upload_size
            upload_id = await log_upload_attempt(
                session,
                item.recording_id,
                target_filename,
                remote_path,
                size,
                result.success,
                result.error_message,
                result.duration_s,
                connection_error=result.is_connection_error,
                target_full=result.is_target_full,
                stream=choice.stream,
            )
            await session.commit()
            if result.success:
                self._used_bytes += size
            abort = (
                "connection_error"
                if result.is_connection_error
                else "target_full"
                if result.is_target_full
                else None
            )
            if not result.success and abort is None:
                # Refused for no named reason: part of a streak, if one follows
                self._refusals.append(upload_id)
            return result.success, abort
        finally:
            # Never unlink source FLAC files from the Recorder workspace!
            if not already_flac:
                flac_path.unlink(missing_ok=True)

    async def _process_batch(
        self,
        station: str,
        settings: SyncSettings,
        encryption_key: bytes,
    ) -> bool:
        """Process a single batch.

        Returns ``False`` when the batch ended early because the target cannot
        take files (``abort_reason`` says why), ``True`` otherwise.
        """
        archive = settings.archive
        self.abort_reason = None
        async with self.session_factory() as session:
            await self._budget(session, archive)
            bats_enabled = await self._module_enabled(session, BAT_ANALYZER)
            pending = await find_pending_uploads(
                session,
                self._recordings_dir,
                batch_size=50,
                wait_for_bats=bats_enabled and bool(archive.release_silent),
                analysis_wait=timedelta(hours=archive.analysis_wait_h),
                release_silent=archive.release_silent,
            )
            # Release the read transaction: encoding and uploading take seconds
            # to minutes and must not hold the database write lock (ADR-0037).
            await session.rollback()
            self.stats.update_pending(len(pending))

            if not pending:
                return True

            try:
                rclone = RcloneClient(settings, encryption_key)
            except ValidationError as e:
                # pydantic quotes the decrypted remote config, plaintext password
                # included, and the crash log travels on to Redis (S-01): keep
                # only which fields failed and why, without the chained original.
                raise ValueError(f"invalid remote config: {validation_reasons(e)}") from None

            refused_in_a_row = 0
            self._refusals = []
            async with rclone:
                for item in pending:
                    if self._shutdown_event.is_set():
                        break
                    self._on_progress()

                    item.station = station
                    choices = select_files(item, archive)

                    # Verify the files still exist (Janitor might have deleted them).
                    # A recording is not settled while a wanted file is missing, to
                    # avoid false audits: the Janitor sets deleted_at, so it falls
                    # out of the queue.
                    missing = [c for c in choices if not c.path.exists()]
                    if missing:
                        log.warning("upload_worker.file_missing", file=missing[0].path.name)
                        continue

                    settled = True
                    for choice in choices:
                        uploaded, abort = await self._upload_one(session, rclone, item, choice)
                        if abort is not None:
                            # The target cannot take files: no point in 50 more tries
                            self.abort_reason = abort
                            return False
                        settled = settled and uploaded
                        if not uploaded:
                            break

                    if settled:
                        refused_in_a_row = 0
                        self._refusals = []
                    else:
                        refused_in_a_row += 1
                    if refused_in_a_row >= TARGET_FAILURE_STREAK:
                        # The target, not these recordings, is at fault: their
                        # refusals must not send them into the retry cooldown.
                        await mark_target_failing(session, self._refusals)
                        await session.commit()
                        log.warning("upload_worker.target_failing", recordings=refused_in_a_row)
                        self.abort_reason = "target_failing"
                        return False

                    if settled:
                        done = await settle_recording(
                            session,
                            item.recording_id,
                            had_raw=item.raw_indexed,
                            had_processed=item.processed_path is not None,
                        )
                        if done and not choices:
                            self.stats.released_count += 1
                        await session.commit()

            return True

    async def _module_enabled(self, session: AsyncSession, module_id: str) -> bool:
        """Whether a row of ``modules`` is switched on."""
        module = await session.get(Module, module_id)
        return bool(module is not None and module.enabled)

    async def run(self) -> None:
        """Run the infinite polling loop."""
        log.info("upload_worker.started")

        try:
            encryption_key = load_encryption_key()
        except RuntimeError as e:
            log.error("upload_worker.fatal", error=str(e))
            self._report(False, "fatal: Missing encryption key", state=ComponentHealthState.FAILED)
            return

        while not self._shutdown_event.is_set():
            try:
                station, settings, enabled = await self._fetch_config()

                if enabled and self.config_invalid:
                    self._report(False, "error: config_invalid", state=ComponentHealthState.FAILED)
                    await self._sleep(60)
                    continue

                if not settings or not enabled:
                    self._report(True, LEGACY_DETAIL_DISABLED, state=ComponentHealthState.STOPPED)
                    await self._sleep(60)  # Default sleep if inactive
                    continue

                if not settings.remote_type:
                    log.warning("upload_worker.no_remote_configured")
                    self._report(False, "error: no_target", state=ComponentHealthState.FAILED)
                    await self._sleep(settings.poll_interval_s)
                    continue

                if station is None:
                    log.warning("upload_worker.no_station_id")
                    self._report(False, "error: no_station_id", state=ComponentHealthState.FAILED)
                    await self._sleep(settings.poll_interval_s)
                    continue

                if not within_window(settings.window, self.zone, datetime.now(UTC)):
                    self._report(
                        True, LEGACY_DETAIL_OUTSIDE_WINDOW, state=ComponentHealthState.IDLE
                    )
                    await self._sleep(settings.poll_interval_s)
                    continue

                # We are active and within window
                self._report(
                    True,
                    f"pending: {self.stats.total_pending}, target: {settings.remote_type}"
                    + self._archive_summary(),
                    state=ComponentHealthState.RUNNING,
                )

                success = await self._process_batch(station, settings, encryption_key)

                if not success:
                    reason = self.abort_reason or "connection_error"
                    log.warning("upload_worker.batch_aborted", reason=reason)
                    self._report(False, f"error: {reason}", state=ComponentHealthState.FAILED)

                await self._sleep(settings.poll_interval_s)

            except Exception as e:
                log.exception("upload_worker.crash", exc_info=e)
                # Only the type name: the message can quote decrypted settings, and
                # health is served unauthenticated and sent to Redis (S-01).
                self._report(False, f"crash: {type(e).__name__}", state=ComponentHealthState.FAILED)
                await self._sleep(60)  # Fixed backoff on total crash

        self.stats.emit_final_summary()
        log.info("upload_worker.stopped")

    def _archive_summary(self) -> str:
        """The budget phase when it is worth a word, for the health message."""
        if self.budget is None or self.budget.phase in (BudgetPhase.NONE, BudgetPhase.RUNNING):
            return ""
        summary = f", budget: {self.budget.phase.value}"
        if self.budget.exhausted_on is not None:
            summary += f" (runs out {self.budget.exhausted_on})"
        return summary

    async def _sleep(self, seconds: int) -> None:
        """Sleep until timeout or shutdown is requested."""
        import contextlib

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=seconds)

    async def stop(self) -> None:
        """Signal the worker to shut down smoothly."""
        self._shutdown_event.set()
