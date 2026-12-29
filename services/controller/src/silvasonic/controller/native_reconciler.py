"""Pure-native Controller reconciliation core and loop (ADR-0042 §2.5).

This module contains the native Controller's reconciliation components:

1. :class:`MicrophoneStateEvaluator` — evaluates eligible microphones from SQLite
   and builds contract-valid ``RecorderConfig`` objects while preserving K-01
   holds on missing/invalid profiles or unclaimed/duplicate workspace names.
2. :class:`ReconciliationCore` — hardware USB scan, profile match, upsert,
   disconnect hysteresis, atomic ``recorder-config`` sync, Recorder status-file
   health check, and cycle slow/stuck reporting.
3. :class:`StatusFilesMonitor` — read-only observability over all
   ``<runtime>/*/status.json`` files via
   :func:`silvasonic.core.runtime_status.read_status_files`.
4. :class:`NativeReconciliationLoop` — pure-native Controller loop with zero
   Podman, Redis, systemd, D-Bus, or restart-backoff dependencies.
"""

from __future__ import annotations

import asyncio
import time as time
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import structlog
from pydantic import ValidationError
from silvasonic.controller import birdnet_model
from silvasonic.controller.device_scanner import DeviceScanError, DeviceScanner
from silvasonic.controller.microphone_repository import (
    mark_microphone_disconnected,
)
from silvasonic.controller.microphone_repository import (
    upsert_microphone as upsert_microphone,
)
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import (
    ConfigSyncResult,
    RecorderConfigStore,
)
from silvasonic.controller.recorder_config import (
    build_recorder_config as build_recorder_config,
)
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.worker_markers import (
    MarkerSyncResult,
    WorkerMarkerStore,
    WorkerModuleStates,
    evaluate_worker_module_states,
)
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone, SettingsSection
from silvasonic.core.database.session import get_session as get_session
from silvasonic.core.paths import recorder_config_dir as default_recorder_config_dir
from silvasonic.core.paths import recorder_dir as default_recorder_dir
from silvasonic.core.runtime_status import Freshness, RuntimeSettings, read_status_files
from silvasonic.core.schemas.birdnet_models import AUTO
from silvasonic.core.schemas.recorder import RecorderConfig
from silvasonic.core.schemas.status import (
    DEFAULT_HEARTBEAT_INTERVAL_S,
    HEARTBEAT_TTL_MIN_S,
    HEARTBEAT_TTL_MULTIPLIER,
    SERVICE_STATUS_SUPPORTED_MAJOR,
    ComponentHealthState,
    HealthComponent,
    HeartbeatPayload,
    unsupported_status_contract_version,
)
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from silvasonic.controller.controller_stats import ControllerStats
    from silvasonic.controller.device_scanner import DeviceInfo
    from silvasonic.core.health import HealthMonitor

log = structlog.get_logger()

# Failed cycles in a row after which the reconciler reports itself unhealthy
# (about three seconds at the default 1-s interval).
UNHEALTHY_AFTER_FAILED_CYCLES = 3
#: A cycle running this long is logged once (``reconciler.cycle_slow``).
CYCLE_SLOW_S = 10.0
#: A cycle running this long turns the ``reconciler`` component unhealthy.
CYCLE_STUCK_S = 180.0
#: How often the watchdog looks at the running cycle.
CYCLE_WATCH_INTERVAL_S = 5.0
#: Seconds without a change of the scan's state after which the next change
#: is logged again in any case (a scan that flips logs at 1, 2, 4, 8 … changes).
SCAN_QUIET_S = 600.0

# A microphone waiting for its first workspace name longer than this many
# cycles is warned about; the scan claims one in the next cycle.
HELD_WARN_CYCLES = 3


class CycleAbortedError(Exception):
    """A reconcile cycle ended before completion; the cause is already logged."""


class MicrophoneStateEvaluator:
    """Evaluate which microphones should have native Recorder config files.

    A microphone is eligible for recording when ALL conditions are met
    (Controller README §Microphone State Evaluation):

    - ``connection_state == "connected"``
    - ``enabled == True``
    - ``enrollment_state == "enrolled"``
    - ``profile_slug IS NOT NULL``

    Two more conditions keep a Recorder out of another microphone's workspace
    directory:

    - The scan has stored a ``workspace_name``: it claims one, numbered if
      another microphone holds the derived name (K-02).  A first profile
      written by the Station API in its own transaction waits for the next
      scan, about a second.  The config is built from the stored name, which
      no later profile changes.
    - No two configs share a ``workspace_name``.  With the rule above and the
      UNIQUE ``workspace_name`` this cannot happen; if it does, every claimant
      is logged and held, never merged into one config.
    """

    # Hardware ids of the eligible microphones the latest `evaluate()` gave no
    # config: their config failed to build, no workspace name is stored yet, or
    # two of them claim one workspace.  The reconciler preserves their existing
    # config files on disk so running Recorders keep recording (K-01).
    failed_hardware_ids: frozenset[str] = frozenset()
    # Subset of `failed_hardware_ids` that are valid microphones waiting for the
    # scan to claim their workspace_name (distinct from invalid configs in health).
    awaiting_workspace_ids: frozenset[str] = frozenset()

    def __init__(self) -> None:
        """Initialize with empty rate-limiting sets for warnings."""
        self._warned_profiles: set[str] = set()
        # Holds of the latest `evaluate()`, each with the cycles it has lasted.
        self._held: dict[tuple[str, str], int] = {}
        self._held_now: dict[tuple[str, str], int] = {}

    async def evaluate(self, session: AsyncSession) -> list[RecorderConfig]:
        """Query eligible microphones and build native ``RecorderConfig`` objects.

        Returns:
            List of contract-valid ``RecorderConfig`` objects to sync to disk.
        """
        stmt = select(Microphone).where(
            and_(
                Microphone.connection_state == "connected",
                Microphone.enabled.is_(True),
                Microphone.enrollment_state == "enrolled",
                Microphone.profile_slug.isnot(None),
            )
        )
        result = await session.execute(stmt)
        microphones = result.scalars().all()

        built: list[tuple[Microphone, RecorderConfig]] = []
        failed: set[str] = set()
        awaiting_workspace: set[str] = set()
        self._held_now = {}

        for microphone in microphones:
            # Fetch the linked profile
            profile = await session.get(MicProfileDB, microphone.profile_slug)
            if profile is None:
                # K-01: preserve any existing valid config file on disk when the
                # profile row is missing, and surface the fault in recorders health.
                failed.add(microphone.hardware_id)
                cache_key = f"{microphone.hardware_id}:{microphone.profile_slug}"
                if cache_key not in self._warned_profiles:
                    log.warning(
                        "reconciler.missing_profile",
                        hardware_id=microphone.hardware_id,
                        slug=microphone.profile_slug,
                    )
                    self._warned_profiles.add(cache_key)
                else:
                    log.debug(
                        "reconciler.missing_profile",
                        hardware_id=microphone.hardware_id,
                        slug=microphone.profile_slug,
                    )
                continue

            if not microphone.workspace_name:
                # A first profile from the API: the next scan claims a name.
                failed.add(microphone.hardware_id)
                awaiting_workspace.add(microphone.hardware_id)
                self._hold(
                    "reconciler.workspace_name_unclaimed",
                    microphone,
                    warn_after=HELD_WARN_CYCLES,
                    profile_slug=microphone.profile_slug,
                )
                continue

            try:
                cfg = build_recorder_config(microphone, profile)
            except Exception:
                # A profile whose config no longer validates must not remove a
                # Recorder's existing valid config file (K-01)
                failed.add(microphone.hardware_id)
                log.exception(
                    "reconciler.config_build_failed",
                    hardware_id=microphone.hardware_id,
                )
                continue
            built.append((microphone, cfg))

        configs = self._one_config_per_workspace(built, failed)
        self.failed_hardware_ids = frozenset(failed)
        self.awaiting_workspace_ids = frozenset(awaiting_workspace)
        self._release_holds({m.hardware_id for m, _ in built} - failed)
        log.debug("reconciler.evaluated", eligible_count=len(configs))
        return configs

    def _one_config_per_workspace(
        self, built: list[tuple[Microphone, RecorderConfig]], held: set[str]
    ) -> list[RecorderConfig]:
        """Never two Recorders under one workspace directory."""
        by_workspace: dict[str, list[tuple[Microphone, RecorderConfig]]] = {}
        for microphone, cfg in built:
            by_workspace.setdefault(cfg.workspace_name, []).append((microphone, cfg))
        configs: list[RecorderConfig] = []
        for workspace_name, claimants in by_workspace.items():
            if len(claimants) == 1:
                configs.append(claimants[0][1])
                continue
            for microphone, _cfg in claimants:
                held.add(microphone.hardware_id)
                self._hold(
                    "reconciler.workspace_name_claimed_twice",
                    microphone,
                    warn_after=1,
                    workspace_name=workspace_name,
                    claimants=sorted(m.hardware_id for m, _ in claimants),
                )
        return configs

    def _hold(
        self, event: str, microphone: Microphone, *, warn_after: int, **facts: object
    ) -> None:
        """Log a held microphone: a warning each time it enters the hold."""
        key = (event, microphone.hardware_id)
        cycles = self._held.get(key, 0) + 1
        self._held_now[key] = cycles
        if cycles == warn_after:
            log.warning(event, hardware_id=microphone.hardware_id, cycles=cycles, **facts)
        elif cycles == 1:
            log.info(event, hardware_id=microphone.hardware_id, cycles=cycles, **facts)
        else:
            log.debug(event, hardware_id=microphone.hardware_id, cycles=cycles, **facts)

    def _release_holds(self, recording: set[str]) -> None:
        """Forget the holds this ``evaluate()`` did not see again."""
        for event, hardware_id in self._held.keys() - self._held_now.keys():
            log.info(
                "reconciler.microphone_released"
                if hardware_id in recording
                else "reconciler.microphone_hold_ended",
                hardware_id=hardware_id,
                reason=event.removeprefix("reconciler."),
            )
        self._held = self._held_now


class StatusFilesMonitor:
    """Read-only observer over ``<runtime>/*/status.json`` (ADR-0041, ADR-0042 §2.5).

    Reads every service's status file via :func:`read_status_files` and checks
    schema validity and monotonic freshness for the optional ``status_files``
    health component.  Never writes, removes, or acts on any file.
    """

    def __init__(
        self,
        runtime_path: Path | None,
        *,
        freshness: Freshness | None = None,
    ) -> None:
        """Observe status files beneath *runtime_path* using monotonic *freshness*."""
        self._runtime_path = runtime_path
        self._freshness = freshness or Freshness()

    def check(self) -> tuple[bool, str]:
        """Inspect all status files under ``runtime_path`` read-only."""
        if self._runtime_path is None:
            return False, "SILVASONIC_RUNTIME_PATH unset"

        try:
            files = read_status_files(self._runtime_path)
        except FileNotFoundError:
            self._freshness.ages([])
            return False, "runtime directory missing"
        except OSError as exc:
            self._freshness.ages([])
            return False, f"runtime directory unreadable: {exc}"

        ages = self._freshness.ages(files)
        if not files:
            return True, "no status files"

        fresh_count = 0
        problems: list[str] = []
        for sf in sorted(files, key=lambda item: item.instance):
            unsupported = unsupported_status_contract_version(sf.document)
            if unsupported is not None:
                problems.append(f"{sf.instance}: unsupported contract_version {unsupported}")
                continue
            try:
                beat = HeartbeatPayload.model_validate_json(sf.document)
            except ValidationError, UnicodeDecodeError:
                problems.append(f"{sf.instance}: malformed")
                continue

            if beat.contract_version > SERVICE_STATUS_SUPPORTED_MAJOR:
                problems.append(
                    f"{sf.instance}: unsupported contract_version {beat.contract_version}"
                )
                continue

            if beat.instance_id != sf.instance:
                problems.append(f"{sf.instance}: instance_id_mismatch")
                continue

            # Contract B-5: terminal 'stopped' Recorder status never goes stale.
            if beat.recorder is not None and beat.recorder.state == "stopped":
                fresh_count += 1
                continue

            interval_s = (
                beat.interval_s if beat.interval_s is not None else DEFAULT_HEARTBEAT_INTERVAL_S
            )
            ttl_s = max(interval_s * HEARTBEAT_TTL_MULTIPLIER, HEARTBEAT_TTL_MIN_S)
            age_s = ages[sf.instance]
            if age_s > ttl_s:
                problems.append(f"{sf.instance}: stale ({age_s:.0f} s)")
                continue

            fresh_count += 1

        if not problems:
            return True, f"{fresh_count} fresh"

        prefix = [f"{fresh_count} fresh"] if fresh_count else []
        return False, "; ".join([*prefix, *problems])


class ReconciliationCore:
    """Reconciliation core for the native Controller.

    Owns hardware USB scanning, profile matching, microphone upsert, disconnect
    hysteresis, atomic ``recorder-config`` syncing, native Recorder health
    monitoring, and cycle timing / slow-stuck detection.
    """

    def __init__(
        self,
        *,
        device_scanner: DeviceScanner | None = None,
        profile_matcher: ProfileMatcher | None = None,
        hardware_evaluator: MicrophoneStateEvaluator | None = None,
        recorder_config_store: RecorderConfigStore | None = None,
        recorder_config_dir: Path | None = None,
        recorder_dir: Path | None = None,
        runtime_path: Path | None = None,
        recorder_health: RecorderHealthMonitor | None = None,
        interval: float = 1.0,
        grace_period_s: float = 3.0,
    ) -> None:
        """Initialize shared device-scan, config-store, and cycle-tracking state."""
        self._evaluator = hardware_evaluator or MicrophoneStateEvaluator()
        self._recorder_config_store = recorder_config_store or RecorderConfigStore(
            recorder_config_dir or default_recorder_config_dir(),
            recorder_dir=recorder_dir,
        )
        resolved_runtime = (
            runtime_path if runtime_path is not None else RuntimeSettings().SILVASONIC_RUNTIME_PATH
        )
        self._runtime_path = resolved_runtime
        self._recorder_health = recorder_health or RecorderHealthMonitor(resolved_runtime)
        self._scanner = device_scanner
        self._matcher = profile_matcher
        self._interval = interval
        self._grace_period_s = grace_period_s
        self._missing_microphones: dict[str, float] = {}
        # USB-Audio cards the last scan could not identify (logged on change)
        self._unknown_cards: list[int] = []
        # USB-Audio cards refused by INSTANCE_ID_PATTERN: card index -> reason
        self._refused_cards: dict[int, str] = {}
        # Why the card list could not be read in the last cycle, or None
        # (logged on change; no Recorder is stopped while it is set)
        self._scan_error: str | None = None
        # Changes of the scan's state in a row, for the damped log, and when
        # the last one was (monotonic)
        self._scan_changes = 0
        self._scan_changed_at = -SCAN_QUIET_S
        self._trigger_event = asyncio.Event()
        self._stats: ControllerStats | None = None
        self._health: HealthMonitor | None = None
        self._failed_cycles = 0
        # Monotonic start of the cycle that runs now; None between cycles
        self._cycle_started: float | None = None
        # Whether the running cycle was already reported slow / stuck
        self._cycle_slow_reported = False
        self._cycle_stuck_reported = False

    # ------------------------------------------------------------------
    # Stats, health, and scan-error reporting
    # ------------------------------------------------------------------

    def set_stats(self, stats: ControllerStats) -> None:
        """Wire a ControllerStats instance for cycle tracking."""
        self._stats = stats

    def set_health(self, health: HealthMonitor) -> None:
        """Wire the service's HealthMonitor for shared optional components."""
        self._health = health
        health.update_status(
            HealthComponent.RECONCILER,
            True,
            required=False,
            state=ComponentHealthState.RUNNING,
        )
        health.update_status(
            HealthComponent.RECORDERS,
            True,
            "no desired recorders",
            required=False,
            state=ComponentHealthState.IDLE,
        )
        self._report_scan()

    def _report_scan(self) -> None:
        """Show the hardware scan in the optional ``device_scan`` health component."""
        if self._health is None:
            return
        if self._scan_error is not None:
            healthy, details = (
                False,
                f"card list unreadable, no Recorder stopped: {self._scan_error}",
            )
        else:
            issues: list[str] = []
            if self._unknown_cards:
                issues.append(f"cards not identified: {self._unknown_cards}")
            for card_idx, reason in sorted(self._refused_cards.items()):
                issues.append(f"card {card_idx} refused: {reason}")
            if issues:
                healthy, details = False, "; ".join(issues)
            else:
                healthy, details = True, "ok"
        self._health.update_status(
            HealthComponent.DEVICE_SCAN,
            healthy,
            details,
            required=False,
            state=ComponentHealthState.RUNNING if healthy else ComponentHealthState.FAILED,
        )

    def _log_scan_change(self) -> bool:
        """Return whether to log this change of the scan's state (power-of-2 damped)."""
        now = time.monotonic()
        if now - self._scan_changed_at >= SCAN_QUIET_S:
            self._scan_changes = 0
        self._scan_changed_at = now
        self._scan_changes += 1
        return self._scan_changes & (self._scan_changes - 1) == 0

    def _set_scan_error(self, error: str | None) -> None:
        """Record whether the card list could be read; log only a change (damped)."""
        if error == self._scan_error:
            return
        if (error is None) != (self._scan_error is None) and self._log_scan_change():
            if error is not None:
                log.warning(
                    "reconciler.device_scan_failed", error=error, changes=self._scan_changes
                )
            else:
                log.info("reconciler.device_scan_recovered", changes=self._scan_changes)
        self._scan_error = error
        self._report_scan()

    def _report_cycle(self, *, ok: bool) -> None:
        """Count the cycle in stats and health."""
        if ok:
            self._failed_cycles = 0
            if self._stats is not None:
                self._stats.record_reconcile_cycle()
        else:
            self._failed_cycles += 1
            if self._stats is not None:
                self._stats.record_reconcile_error()
        if self._health is not None:
            healthy = self._failed_cycles < UNHEALTHY_AFTER_FAILED_CYCLES
            details = "" if healthy else f"{self._failed_cycles} cycles failed in a row"
            self._health.update_status(
                HealthComponent.RECONCILER,
                healthy,
                details,
                required=False,
                state=ComponentHealthState.RUNNING if healthy else ComponentHealthState.FAILED,
            )

    def trigger(self) -> None:
        """Trigger an immediate reconciliation cycle."""
        self._trigger_event.set()

    # ------------------------------------------------------------------
    # Cycle execution & slow/stuck monitoring
    # ------------------------------------------------------------------

    async def _reconcile_once(self) -> None:
        """Execute one reconciliation cycle (implemented by concrete subclass)."""
        raise NotImplementedError

    async def _run_cycle_once(self) -> None:
        """Execute exactly one reconciliation cycle and record stats/progress."""
        self._cycle_started = time.monotonic()
        self._cycle_slow_reported = False
        self._cycle_stuck_reported = False
        try:
            await self._reconcile_once()
        except asyncio.CancelledError:
            self._cycle_started = None
            raise
        except CycleAbortedError:
            self._end_cycle()
            self._report_cycle(ok=False)
        except Exception:
            self._end_cycle()
            log.exception("reconciler.cycle_failed")
            self._report_cycle(ok=False)
        else:
            self._end_cycle()
            self._report_cycle(ok=True)

    def _end_cycle(self) -> None:
        """Log the length of a slow or stuck cycle that just ended."""
        started = self._cycle_started
        self._cycle_started = None
        if started is None:
            return
        duration_s = round(time.monotonic() - started, 1)
        if self._cycle_stuck_reported:
            log.warning("reconciler.cycle_recovered", duration_s=duration_s)
        elif duration_s >= CYCLE_SLOW_S and not self._cycle_slow_reported:
            log.warning("reconciler.cycle_slow", duration_s=duration_s)

    def check_cycle(self) -> None:
        """Report the running cycle once it is slow, and once it is stuck."""
        started = self._cycle_started
        if started is None:
            return
        running_s = time.monotonic() - started
        if running_s >= CYCLE_SLOW_S and not self._cycle_slow_reported:
            self._cycle_slow_reported = True
            log.warning("reconciler.cycle_slow", running_s=round(running_s, 1))
        if running_s >= CYCLE_STUCK_S:
            if not self._cycle_stuck_reported:
                self._cycle_stuck_reported = True
                log.error("reconciler.cycle_stuck", running_s=round(running_s, 1))
            if self._health is not None:
                self._health.update_status(
                    HealthComponent.RECONCILER,
                    False,
                    f"cycle running for {running_s:.0f} s",
                    required=False,
                    state=ComponentHealthState.FAILED,
                )

    async def _watch_cycles(self) -> NoReturn:
        """Call :meth:`check_cycle` every ``CYCLE_WATCH_INTERVAL_S``."""
        while True:
            await asyncio.sleep(CYCLE_WATCH_INTERVAL_S)
            try:
                self.check_cycle()
            except Exception:
                log.exception("reconciler.cycle_watch_failed")

    async def run(self) -> NoReturn:
        """Run the reconciliation loop until cancelled."""
        watch = asyncio.create_task(self._watch_cycles())
        try:
            while True:
                await self._run_cycle_once()

                try:
                    await asyncio.wait_for(
                        self._trigger_event.wait(),
                        timeout=self._interval,
                    )
                except TimeoutError:
                    pass
                finally:
                    self._trigger_event.clear()
        finally:
            watch.cancel()

    # ------------------------------------------------------------------
    # Shared Recorder config sync & hardware scan steps
    # ------------------------------------------------------------------

    async def _sync_recorder_configs_and_health(
        self,
        desired_recorders: list[RecorderConfig],
        *,
        scan_failed: bool,
    ) -> None:
        """Atomically sync ``recorder-config`` files and observe Recorder status files."""
        sync_failed_ids: frozenset[str] = frozenset()
        sync_error: str | None = None
        try:
            scan_ok = not scan_failed and not self._unknown_cards
            sync_result = await asyncio.to_thread(
                self._recorder_config_store.sync,
                desired_recorders,
                preserve_ids=self._evaluator.failed_hardware_ids,
                remove_orphans=scan_ok,
                overwrite_existing=scan_ok,
            )
            if isinstance(sync_result, ConfigSyncResult):
                sync_failed_ids = sync_result.failed
        except Exception as exc:
            sync_error = str(exc)[:200]
            log.exception("reconciler.recorder_config_sync_failed")

        recorder_obs = await asyncio.to_thread(
            self._recorder_health.check,
            [cfg.instance_id for cfg in desired_recorders],
        )
        if self._health is not None:
            awaiting_ws = frozenset(self._evaluator.awaiting_workspace_ids)
            rec_healthy, rec_details = RecorderHealthMonitor.summarize(
                recorder_obs,
                failed_config_ids=self._evaluator.failed_hardware_ids - awaiting_ws,
                awaiting_workspace_ids=awaiting_ws,
                sync_failed_ids=sync_failed_ids,
                sync_error=sync_error,
                held_unknown_cards=self._unknown_cards,
            )
            self._health.update_status(
                HealthComponent.RECORDERS,
                rec_healthy,
                rec_details,
                required=False,
                state=ComponentHealthState.RUNNING if rec_healthy else ComponentHealthState.FAILED,
            )

    async def scan_and_sync_devices(self) -> int:
        """Scan USB devices, match profiles, and sync microphones to SQLite.

        While any USB-Audio card is unknown (unreadable sysfs), no microphone is
        marked disconnected and no grace period advances so running Recorders
        keep recording (K-01).
        """
        if self._scanner is None:
            return 0

        scan = await asyncio.to_thread(self._scanner.scan)
        devices = scan.devices
        scan_health_changed = False
        if scan.unknown_cards != self._unknown_cards:
            self._unknown_cards = list(scan.unknown_cards)
            logged = self._log_scan_change()
            if logged and scan.unknown_cards:
                log.warning(
                    "reconciler.cards_unknown",
                    unknown_cards=scan.unknown_cards,
                    errors=scan.errors,
                    changes=self._scan_changes,
                )
            elif logged:
                log.info("reconciler.cards_known_again", changes=self._scan_changes)
            scan_health_changed = True

        new_refused = {
            idx: scan.refused_reasons.get(idx, "invalid identity") for idx in scan.refused_cards
        }
        if new_refused != self._refused_cards:
            self._refused_cards = new_refused
            scan_health_changed = True

        if scan_health_changed:
            self._report_scan()

        async with get_session() as session:
            await self._upsert_detected_devices(devices, session)
            if not scan.unknown_cards:
                present_ids = {d.stable_device_id for d in devices} | set(
                    scan.refused_device_ids.values()
                )
                await self._mark_disconnected_microphones(present_ids, session)
            await session.commit()

        return len(devices)

    async def _upsert_detected_devices(
        self,
        devices: list[DeviceInfo],
        session: AsyncSession,
    ) -> None:
        """Match profiles and upsert a microphone for each detected device."""
        profiles: list[MicProfileDB] | None = None
        if self._matcher is not None:
            result = await session.execute(select(MicProfileDB))
            profiles = list(result.scalars().all())

        for device_info in devices:
            if self._matcher is not None:
                match_result = await self._matcher.match(
                    device_info,
                    session,
                    profiles=profiles,
                )
                profile_slug = match_result.profile_slug if match_result.auto_enroll else None
                enrollment = "enrolled" if match_result.auto_enroll else "pending"
            else:
                profile_slug = None
                enrollment = "pending"

            await upsert_microphone(
                device_info,
                session,
                profile_slug=profile_slug,
                enrollment_state=enrollment,
            )

    async def _mark_disconnected_microphones(
        self,
        current_ids: set[str],
        session: AsyncSession,
    ) -> None:
        """Mark connected microphones disconnected once missing past grace period."""
        now = time.monotonic()

        reappeared_ids = current_ids.intersection(self._missing_microphones)
        for device_id in reappeared_ids:
            del self._missing_microphones[device_id]
            log.info("reconciler.device_reappeared_in_grace", device_id=device_id)

        result = await session.execute(
            select(Microphone).where(Microphone.connection_state == "connected")
        )
        connected = result.scalars().all()
        connected_ids = {m.hardware_id for m in connected}

        for device_id in list(self._missing_microphones.keys()):
            if device_id not in connected_ids and device_id not in current_ids:
                del self._missing_microphones[device_id]

        for microphone in connected:
            hw_id = microphone.hardware_id
            if hw_id not in current_ids:
                if hw_id not in self._missing_microphones:
                    self._missing_microphones[hw_id] = now
                    log.debug("reconciler.device_missing_start_grace", device_id=hw_id)
                elif now - self._missing_microphones[hw_id] >= self._grace_period_s:
                    mark_microphone_disconnected(microphone)
                    del self._missing_microphones[hw_id]
                    log.info("reconciler.device_disconnected", device_id=hw_id)
                else:
                    log.debug("reconciler.device_missing_in_grace", device_id=hw_id)

    async def _rescan_hardware(self) -> None:
        """Rescan USB audio devices and sync state to DB."""
        count = await self.scan_and_sync_devices()
        log.debug("reconciler.hardware_rescan", devices_found=count)


class NativeReconciliationLoop(ReconciliationCore):
    """Pure-native Controller reconciliation loop (ADR-0042 §2.5, S8-4).

    Never touches Podman, Redis, systemd, D-Bus, or restart back-off.  Its sole
    levers are atomic ``recorder-config`` files (with workspace dir creation)
    and presence-only worker activation marker files, plus read-only status-file
    observability.
    """

    def __init__(
        self,
        *,
        device_scanner: DeviceScanner | None = None,
        profile_matcher: ProfileMatcher | None = None,
        hardware_evaluator: MicrophoneStateEvaluator | None = None,
        recorder_config_store: RecorderConfigStore | None = None,
        recorder_config_dir: Path | None = None,
        recorder_dir: Path | None = None,
        worker_marker_store: WorkerMarkerStore | None = None,
        worker_markers_dir: Path | None = None,
        runtime_path: Path | None = None,
        recorder_health: RecorderHealthMonitor | None = None,
        status_files_monitor: StatusFilesMonitor | None = None,
        interval: float = 1.0,
        grace_period_s: float = 3.0,
    ) -> None:
        """Initialize native reconciliation with atomic config and worker marker stores."""
        resolved_recorder_dir = recorder_dir if recorder_dir is not None else default_recorder_dir()
        super().__init__(
            device_scanner=device_scanner,
            profile_matcher=profile_matcher,
            hardware_evaluator=hardware_evaluator,
            recorder_config_store=recorder_config_store,
            recorder_config_dir=recorder_config_dir,
            recorder_dir=resolved_recorder_dir,
            runtime_path=runtime_path,
            recorder_health=recorder_health,
            interval=interval,
            grace_period_s=grace_period_s,
        )
        self._worker_marker_store = worker_marker_store or WorkerMarkerStore(worker_markers_dir)
        self._status_files_monitor = status_files_monitor or StatusFilesMonitor(self._runtime_path)
        self._last_desired_recorders: list[str] = []
        self._last_enabled_workers: list[str] = []
        self._missing_worker_modules: frozenset[str] = frozenset()
        self._last_birdnet_fault: str | None = None

    @property
    def last_desired_recorders(self) -> list[str]:
        """Instance IDs of desired Recorders from the latest completed evaluation."""
        return list(self._last_desired_recorders)

    @property
    def last_enabled_workers(self) -> list[str]:
        """Names of enabled native workers from the latest completed evaluation."""
        return list(self._last_enabled_workers)

    def set_health(self, health: HealthMonitor) -> None:
        """Register native optional health components (zero Podman/backoff components)."""
        super().set_health(health)
        health.update_status(
            HealthComponent.WORKER_MARKERS,
            True,
            "ok",
            required=False,
            state=ComponentHealthState.RUNNING,
        )
        health.update_status(
            HealthComponent.STATUS_FILES,
            True,
            "ok",
            required=False,
            state=ComponentHealthState.RUNNING,
        )

    async def _reconcile_once(self) -> None:
        """Execute one pure-native reconciliation cycle."""
        # Step 1: Hardware USB scan -> profile match -> upsert (with grace hysteresis).
        scan_failed = False
        if self._scanner is not None:
            try:
                await self._rescan_hardware()
            except DeviceScanError as exc:
                scan_failed = True
                self._set_scan_error(str(exc)[:200])
            else:
                self._set_scan_error(None)

        # Step 2: Evaluate eligible microphones and enabled worker modules from SQLite.
        desired_recorders: list[RecorderConfig] = []
        module_states: WorkerModuleStates | None = None
        modules_error: str | None = None
        birdnet_setting: str = AUTO
        async with get_session() as session:
            try:
                desired_recorders = await self._evaluator.evaluate(session)
            except Exception:
                # K-01: unknown desired state never removes any config or marker file.
                log.exception("reconciler.hardware_evaluator_failed")
                raise CycleAbortedError from None

            try:
                module_states = await evaluate_worker_module_states(
                    session,
                    managed_workers=self._worker_marker_store.managed_workers,
                )
            except Exception as exc:
                # K-01: failed modules read never changes any marker, and never
                # blocks Recorder config syncing below.
                modules_error = str(exc)[:200]
                log.exception("reconciler.worker_evaluator_failed")

            if module_states is not None and "birdnet" in module_states.enabled:
                try:
                    row = await session.get(SettingsSection, "birdnet")
                    if (
                        isinstance(row, SettingsSection)
                        and isinstance(row.value, dict)
                        and isinstance(row.value.get("model"), str)
                    ):
                        birdnet_setting = row.value["model"]
                except Exception:
                    log.debug("reconciler.birdnet_setting_read_skipped")

        self._last_desired_recorders = sorted(cfg.instance_id for cfg in desired_recorders)

        # Step 3: Atomically sync native Recorder config files + observe Recorder status.
        await self._sync_recorder_configs_and_health(
            desired_recorders,
            scan_failed=scan_failed,
        )

        # Step 4: Atomically sync presence-only worker markers (skip completely on DB error).
        if module_states is not None:
            for missing_worker in sorted(module_states.missing - self._missing_worker_modules):
                log.warning("worker_markers.module_row_missing", worker=missing_worker)
            for restored_worker in sorted(self._missing_worker_modules - module_states.missing):
                log.info("worker_markers.module_row_restored", worker=restored_worker)
            self._missing_worker_modules = module_states.missing

            self._last_enabled_workers = sorted(module_states.enabled)
            await self._sync_worker_markers(module_states)
            self._check_birdnet_model_budget(module_states, birdnet_setting)
        elif self._health is not None:
            self._health.update_status(
                HealthComponent.WORKER_MARKERS,
                False,
                f"modules query failed: {modules_error}",
                required=False,
                state=ComponentHealthState.FAILED,
            )

        # Step 5: Read-only observability over /run/silvasonic/*/status.json.
        sf_healthy, sf_details = await asyncio.to_thread(self._status_files_monitor.check)
        if self._health is not None:
            self._health.update_status(
                HealthComponent.STATUS_FILES,
                sf_healthy,
                sf_details,
                required=False,
                state=ComponentHealthState.RUNNING if sf_healthy else ComponentHealthState.FAILED,
            )

        if modules_error is not None:
            raise CycleAbortedError from None

    async def _sync_worker_markers(self, module_states: WorkerModuleStates) -> None:
        """Sync presence-only worker activation markers and report optional health."""
        sync_error: str | None = None
        sync_failed: frozenset[str] = frozenset()
        try:
            result = await asyncio.to_thread(
                self._worker_marker_store.sync,
                module_states.enabled,
                preserve_workers=module_states.missing,
            )
            if isinstance(result, MarkerSyncResult):
                sync_failed = result.failed
        except Exception as exc:
            sync_error = str(exc)[:200]
            log.exception("reconciler.worker_markers_sync_failed")

        if self._health is None:
            return
        if sync_error is not None:
            self._health.update_status(
                HealthComponent.WORKER_MARKERS,
                False,
                f"marker sync failed: {sync_error}",
                required=False,
                state=ComponentHealthState.FAILED,
            )
        elif sync_failed:
            self._health.update_status(
                HealthComponent.WORKER_MARKERS,
                False,
                f"marker sync failed: {', '.join(sorted(sync_failed))}",
                required=False,
                state=ComponentHealthState.FAILED,
            )
        elif module_states.missing:
            parts: list[str] = []
            if module_states.enabled:
                parts.append(f"enabled: {', '.join(sorted(module_states.enabled))}")
            parts.append(f"module row missing: {', '.join(sorted(module_states.missing))}")
            self._health.update_status(
                HealthComponent.WORKER_MARKERS,
                False,
                "; ".join(parts),
                required=False,
                state=ComponentHealthState.FAILED,
            )
        else:
            details = (
                f"enabled: {', '.join(sorted(module_states.enabled))}"
                if module_states.enabled
                else "no workers enabled"
            )
            self._health.update_status(
                HealthComponent.WORKER_MARKERS,
                True,
                details,
                required=False,
                state=ComponentHealthState.RUNNING,
            )

    def _check_birdnet_model_budget(self, module_states: WorkerModuleStates, setting: str) -> None:
        """Check whether a BirdNET build fits this host's native unit limit and report faults."""
        if "birdnet" not in module_states.enabled:
            if self._last_birdnet_fault is not None and self._health is not None:
                self._health.update_status(
                    HealthComponent.BIRDNET,
                    True,
                    "disabled",
                    required=False,
                    state=ComponentHealthState.IDLE,
                )
            self._last_birdnet_fault = None
            return
        limit_mib = birdnet_model.native_unit_memory_limit_mib(birdnet_model.host_memory_mib())
        choice = birdnet_model.choose(setting, limit_mib=limit_mib)
        previous_fault = self._last_birdnet_fault
        if choice.fault != previous_fault:
            if not choice.fits:
                log.error(
                    "birdnet.no_model_fits",
                    budget_mib=choice.limit_mib,
                    needed_mib=choice.needed_mib,
                    smallest_model=choice.model,
                    memory_limit=choice.memory_limit,
                )
            self._last_birdnet_fault = choice.fault
        if self._health is not None and (not choice.fits or previous_fault is not None):
            if not choice.fits:
                self._health.update_status(
                    HealthComponent.BIRDNET,
                    False,
                    choice.fault or f"{choice.model} does not fit limit",
                    required=False,
                    state=ComponentHealthState.FAILED,
                )
            else:
                self._health.update_status(
                    HealthComponent.BIRDNET,
                    True,
                    f"{choice.model} ({choice.memory_limit})",
                    required=False,
                    state=ComponentHealthState.RUNNING,
                )
