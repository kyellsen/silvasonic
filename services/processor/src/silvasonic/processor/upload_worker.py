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
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
)
from silvasonic.core.crypto import load_encryption_key
from silvasonic.core.database.models.system import Module, SettingsSection
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.settings import ArchiveSettings, SyncSettings, TimeWindow
from silvasonic.processor.modules.archive_selection import FileChoice, select_files
from silvasonic.processor.modules.audit_logger import (
    log_upload_attempt,
    mark_target_failing,
    settle_recording,
)
from silvasonic.processor.modules.flac_encoder import FlacEncodingError, encode_wav_to_flac
from silvasonic.processor.modules.path_builder import build_remote_path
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


def _minutes(hh_mm: str) -> int:
    """Convert ``"HH:MM"`` to minutes since midnight."""
    hours, minutes = hh_mm.split(":")
    return int(hours) * 60 + int(minutes)


def validation_reasons(error: ValidationError) -> str:
    """Which fields failed and why, never their values.

    pydantic's own text quotes every input, and the sync settings hold the
    target's credentials; logs travel on to Redis (S-01).
    """
    return "; ".join(
        f"{'.'.join(map(str, err['loc'])) or '(section)'}: {err['msg']}"
        for err in error.errors(include_url=False, include_input=False, include_context=False)
    )


def station_zone(name: str | None) -> tuple[tzinfo, str | None]:
    """The station's time zone for the upload window, and why it is UTC instead.

    Returns:
        ``(zone, problem)``: the zone named in ``station.timezone``, or UTC
        with ``"no_timezone"`` when none is set and ``"unknown_timezone"``
        when the name cannot be loaded.  The window never stops for it.
    """
    if not name:
        return UTC, "no_timezone"
    try:
        return ZoneInfo(name), None
    except ZoneInfoNotFoundError, ValueError, OSError:
        return UTC, "unknown_timezone"


def _is_within_window(
    window: TimeWindow | None, zone: tzinfo = UTC, now: datetime | None = None
) -> bool:
    """Return True if the station's wall clock is within the upload window.

    The window is ``HH:MM`` on the wall clock of ``zone``, the station's
    time zone (the contract's ``TimeWindow``).  ``None`` means continuous
    upload.  A window whose ``start`` is later than its ``end`` crosses
    midnight (e.g. 22:00 to 06:00).  ``start == end`` is an empty window.

    On the day the clocks go forward, the part of the window inside the
    skipped hour does not happen; on the day they go back, the part inside
    the repeated hour is open twice.

    Args:
        window: The ``sync.window`` setting.
        zone: The station's time zone.
        now: The moment to judge; the current time by default.
    """
    if window is None:
        return True

    local = (now or datetime.now(UTC)).astimezone(zone)
    current = local.hour * 60 + local.minute
    start = _minutes(window.start)
    end = _minutes(window.end)
    if start <= end:
        return start <= current < end
    # Overnight window (e.g., 22:00 to 06:00)
    return current >= start or current < end


class UploadWorker:
    """Orchestrates the background upload pipeline."""

    def __init__(
        self,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        health_monitor: HealthMonitor,
        recordings_dir: Path,
        stats: UploadStats | None = None,
        temp_dir: Path | None = None,
    ) -> None:
        """Initialize the UploadWorker.

        Args:
            session_factory: Opens a database session.
            health_monitor: Receives the worker's health.
            recordings_dir: Root of the Recorder workspace.
            stats: Upload statistics and their logging.
            temp_dir: Where a FLAC file waits for its upload; the Processor's
                own workspace, never the Recorder's.  Defaults to the system's
                temporary directory.
        """
        self.session_factory = session_factory
        self.health = health_monitor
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

    async def _fetch_config(self) -> tuple[str, SyncSettings | None, bool]:
        """Fetch station name, sync settings and the cloud_sync module switch.

        Returns:
            ``(station_name, settings, enabled)``.  ``enabled`` is ``False``
            when the ``cloud_sync`` row of ``modules`` is disabled or absent.
        """
        async with self.session_factory() as session:
            # Get station name
            station_conf = await session.get(SettingsSection, "station")
            station_name = "silvasonic"
            if station_conf and "name" in station_conf.value:
                station_name = station_conf.value["name"]
            zone_name = station_conf.value.get("timezone") if station_conf else None
            self._set_zone(zone_name if isinstance(zone_name, str) else None)

            # Get the module switch
            module = await session.get(Module, CLOUD_SYNC_MODULE_ID)
            enabled = bool(module is not None and module.enabled)

            # Get sync settings
            sync_conf = await session.get(SettingsSection, "sync")
            if not sync_conf:
                return station_name, None, enabled

            try:
                settings = SyncSettings(**sync_conf.value)
                return station_name, settings, enabled
            except ValidationError as e:
                log.error("upload_worker.config_invalid", reasons=validation_reasons(e))
                return station_name, None, enabled
            except TypeError as e:
                # Not a mapping: the type alone, its text may quote the value.
                log.error("upload_worker.config_invalid", reasons=type(e).__name__)
                return station_name, None, enabled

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
            item.station_name,
            item.profile_slug,
            item.hardware_id,
            item.started_at,
            target_filename,
            choice.stream,
        )

        # 1. Encode, into the Processor's own workspace, never beside the
        # Recorder's files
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
        try:
            result = await rclone.upload_file(flac_path, remote_path)
            self.stats.record_attempt(
                result.success,
                result.bytes_transferred,
                choice.path.name,
                remote_path,
                result.duration_s,
            )
            # 3. Audit Logging
            size = result.bytes_transferred if result.success else flac_path.stat().st_size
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
            # Always clean up the temporary FLAC file
            flac_path.unlink(missing_ok=True)

    async def _process_batch(
        self,
        station_name: str,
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
            for item in pending:
                if self._shutdown_event.is_set():
                    break

                item.station_name = station_name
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
            self.health.update_status("upload_worker", False, "fatal: Missing encryption key")
            return

        while not self._shutdown_event.is_set():
            try:
                station_name, settings, enabled = await self._fetch_config()

                if not settings or not enabled:
                    self.health.update_status("upload_worker", True, "state: disabled")
                    await self._sleep(60)  # Default sleep if inactive
                    continue

                if not settings.remote_type:
                    log.warning("upload_worker.no_remote_configured")
                    self.health.update_status("upload_worker", False, "error: no_target")
                    await self._sleep(settings.poll_interval_s)
                    continue

                if not _is_within_window(settings.window, self.zone):
                    self.health.update_status("upload_worker", True, "state: outside_window")
                    await self._sleep(settings.poll_interval_s)
                    continue

                # We are active and within window
                self.health.update_status(
                    "upload_worker",
                    True,
                    f"pending: {self.stats.total_pending}, target: {settings.remote_type}"
                    + self._archive_summary(),
                )

                success = await self._process_batch(station_name, settings, encryption_key)

                if not success:
                    reason = self.abort_reason or "connection_error"
                    log.warning("upload_worker.batch_aborted", reason=reason)
                    self.health.update_status("upload_worker", False, f"error: {reason}")

                await self._sleep(settings.poll_interval_s)

            except Exception as e:
                log.exception("upload_worker.crash", exc_info=e)
                # Only the type name: the message can quote decrypted settings, and
                # health is served unauthenticated and sent to Redis (S-01).
                self.health.update_status("upload_worker", False, f"crash: {type(e).__name__}")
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
