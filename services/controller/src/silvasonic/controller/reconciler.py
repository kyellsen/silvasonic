"""State reconciliation for native Recorders and Tier 2 workers (ADR-0017, ADR-0042).

Implements the Kubernetes-inspired reconciliation pattern:

1. **MicrophoneStateEvaluator** — determines desired ``RecorderConfig`` files
   from the database (``microphones`` + ``microphone_profiles``).
2. **ReconciliationLoop** — periodic async task that:
   - writes/updates/removes ``<data_root>/config/recorder/<instance_id>.json``
     atomically and observes native Recorder health from
     ``<runtime>/<instance_id>/status.json`` (never calls Podman or Redis for
     Recorders), and
   - compares desired vs. actual Tier 2 worker containers via Podman.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import structlog
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceScanError, DeviceScanner
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.podman_client import PodmanUnavailableError
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import (
    ConfigSyncResult,
    RecorderConfigStore,
    build_recorder_config,
)
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.controller.start_backoff import HeldStart, StartBackoff
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.database.session import get_session
from silvasonic.core.paths import recorder_config_dir as default_recorder_config_dir
from silvasonic.core.runtime_status import RuntimeSettings
from silvasonic.core.schemas.recorder import RecorderConfig
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

#: ``io.silvasonic.service`` of the analysis workers. A worker whose
#: heartbeat reports an error while its liveness watchdog holds (``live``) is
#: working and says why (a model that does not load, a refused database
#: version): a new container fixes none of it, and every start hashes the
#: model files beside the Recorder. A stale, missing or unreadable heartbeat
#: removes one, and so does a lapsed watchdog: its loop is stuck, say in an
#: inference that never returns.
WORKER_SERVICES = frozenset(worker.name for worker in SYSTEM_WORKERS)

if TYPE_CHECKING:
    from redis.asyncio import Redis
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
#: Above the longest single Podman call (a start may take 120 s to answer).
CYCLE_STUCK_S = 180.0
#: How often the watchdog looks at the running cycle.
CYCLE_WATCH_INTERVAL_S = 5.0
#: Seconds without a change of the scan's state after which the next change
#: is logged again in any case (a scan that flips logs at 1, 2, 4, 8 … changes).
SCAN_QUIET_S = 600.0

# A microphone waiting for its first workspace name longer than this many
# cycles is warned about; the scan claims one in the next cycle.
HELD_WARN_CYCLES = 3


#: ``io.silvasonic.service`` of legacy Recorder containers, ignored by the Controller.
RECORDER_SERVICE = "recorder"


class CycleAbortedError(Exception):
    """A reconcile cycle ended before ``sync_state``; the cause is already logged."""


def _is_recorder(container: dict[str, object]) -> bool:
    """Whether a container is labelled as a Recorder (never managed by Podman)."""
    labels = container.get("labels", {})
    return isinstance(labels, dict) and labels.get("io.silvasonic.service") == RECORDER_SERVICE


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
        """Never two Recorders under one workspace directory.

        Every config here is built from the ``workspace_name`` its microphone
        stored, and ``workspace_name`` is UNIQUE, so a name twice means the
        database cannot tell the owner: all claimants are added to ``held``,
        and their existing config files remain untouched.
        """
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
        """Log a held microphone: a warning each time it enters the hold.

        A hold that ends within ``warn_after`` cycles (a first profile from
        the API waits one scan) is logged at info level only.  A hold that
        ends and comes back, or comes back for another reason, warns again.
        A hold is one microphone held for one reason: a fact that changes
        while it lasts, such as a profile the API changes again before the
        name is claimed, does not start it anew.
        """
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
        """Forget the holds this `evaluate()` did not see again.

        ``reconciler.microphone_released`` only for a microphone that has a
        Recorder spec now.  One that left the query (disabled, unplugged,
        unenrolled) or is held for another reason ends its hold with
        ``reconciler.microphone_hold_ended``.
        """
        for event, hardware_id in self._held.keys() - self._held_now.keys():
            log.info(
                "reconciler.microphone_released"
                if hardware_id in recording
                else "reconciler.microphone_hold_ended",
                hardware_id=hardware_id,
                reason=event.removeprefix("reconciler."),
            )
        self._held = self._held_now


class ReconciliationLoop:
    """Periodic reconciliation loop comparing desired vs. actual state.

    Follows the State Reconciliation Pattern (ADR-0017, messaging_patterns.md §6).
    Can be triggered immediately via the ``trigger()`` method (from NudgeSubscriber).

    Each cycle:
    1. Rescan hardware (scan → match → upsert) to keep the DB in sync.
    2. Evaluate desired state from DB (connected + enrolled + profiled microphones).
    3. Compare desired vs. actual Podman containers → start/stop as needed.
    """

    def __init__(
        self,
        container_manager: ContainerManager,
        *,
        device_scanner: DeviceScanner | None = None,
        profile_matcher: ProfileMatcher | None = None,
        hardware_evaluator: MicrophoneStateEvaluator | None = None,
        sys_evaluator: SystemWorkerEvaluator | None = None,
        recorder_config_store: RecorderConfigStore | None = None,
        recorder_config_dir: Path | None = None,
        runtime_path: Path | None = None,
        recorder_health: RecorderHealthMonitor | None = None,
        interval: float,
        grace_period_s: float = 3.0,
        redis_url: str | None = None,
        stale_timeout_s: float = 45.0,
        start_backoff: StartBackoff | None = None,
    ) -> None:
        """Initialize with a ContainerManager, recorder config store, and interval."""
        self._manager = container_manager
        self._evaluator = hardware_evaluator or MicrophoneStateEvaluator()
        self._sys_evaluator = sys_evaluator or SystemWorkerEvaluator()
        self._recorder_config_store = recorder_config_store or RecorderConfigStore(
            recorder_config_dir or default_recorder_config_dir()
        )
        resolved_runtime = (
            runtime_path if runtime_path is not None else RuntimeSettings().SILVASONIC_RUNTIME_PATH
        )
        self._recorder_health = recorder_health or RecorderHealthMonitor(resolved_runtime)
        self._scanner = device_scanner
        self._matcher = profile_matcher
        self._interval = interval
        self._grace_period_s = grace_period_s
        self._redis_url = redis_url
        self._stale_timeout_s = stale_timeout_s
        self._missing_microphones: dict[str, float] = {}
        # USB-Audio cards the last scan could not identify (logged on change)
        self._unknown_cards: list[int] = []
        # Why the card list could not be read in the last cycle, or None
        # (logged on change; no Recorder is stopped while it is set)
        self._scan_error: str | None = None
        # Changes of the scan's state in a row, for the damped log, and when
        # the last one was (monotonic)
        self._scan_changes = 0
        self._scan_changed_at = -SCAN_QUIET_S
        # Container name → monotonic time it was first seen unhealthy
        self._unhealthy_since: dict[str, float] = {}
        # Analysis workers kept although their heartbeat reports an error,
        # so that the Controller says so once, not every cycle
        self._kept_errors: set[str] = set()
        # Container name → (heartbeat timestamp, monotonic time it was first read).
        # Freshness is measured on this clock, never against the wall clock:
        # an NTP step at boot moves `time.time()` but not the monotonic clock.
        self._heartbeat_seen: dict[str, tuple[float, float]] = {}
        self._trigger_event = asyncio.Event()
        self._stats: ControllerStats | None = None
        self._health: HealthMonitor | None = None
        self._failed_cycles = 0
        # Podman listings that failed in a row (logged at 1, 2, 4, 8 …)
        self._listing_failures = 0
        self._backoff = start_backoff or StartBackoff()
        # Monotonic start of the cycle that runs now; None between cycles
        self._cycle_started: float | None = None
        # Whether the running cycle was already reported slow / stuck
        self._cycle_slow_reported = False
        self._cycle_stuck_reported = False
        # Cycles in a row whose backoff step raised
        self._backoff_failures = 0
        # Unhealthy workers found by ``_filter_healthy``, removed after the
        # sync: (name, the container id seen, or the name if none was listed)
        self._worker_removals: list[tuple[str, str]] = []
        # Legacy Recorder containers last seen in Podman (logged on change only)
        self._legacy_recorder_containers: frozenset[str] = frozenset()

    def set_stats(self, stats: ControllerStats) -> None:
        """Wire a ControllerStats instance for cycle tracking."""
        self._stats = stats

    def set_health(self, health: HealthMonitor) -> None:
        """Wire the service's HealthMonitor for the ``reconciler`` component.

        The component is optional (``required=False``): it shows a reconciler
        that keeps failing (K-01: the controller is blind while running
        Recorders carry on) without changing the aggregated status that the
        Compose healthcheck and the smoke tests read.
        """
        self._health = health
        health.update_status("reconciler", True, "running", required=False)
        health.update_status("recorders", True, "no desired recorders", required=False)
        health.update_status("start_backoff", True, "no short runs", required=False)
        self._report_scan()

    def _report_scan(self) -> None:
        """Show the hardware scan in the optional ``device_scan`` health component.

        Unhealthy while the card list cannot be read (no Recorder is stopped,
        none is marked disconnected) or a USB-Audio card cannot be identified
        (no microphone is marked disconnected).  Optional: the Recorders keep
        recording.
        """
        if self._health is None:
            return
        if self._scan_error is not None:
            healthy, details = (
                False,
                f"card list unreadable, no Recorder stopped: {self._scan_error}",
            )
        elif self._unknown_cards:
            healthy, details = False, f"cards not identified: {self._unknown_cards}"
        else:
            healthy, details = True, "ok"
        self._health.update_status("device_scan", healthy, details, required=False)

    def _log_scan_change(self) -> bool:
        """Whether to log this change of the scan's state.

        Each change counts; a change after ``SCAN_QUIET_S`` without one
        starts the count again.  Logged at 1, 2, 4, 8 … changes, so a scan
        that flips every cycle does not log every second.
        """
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
            details = "running" if healthy else f"{self._failed_cycles} cycles failed in a row"
            self._health.update_status("reconciler", healthy, details, required=False)

    def trigger(self) -> None:
        """Trigger an immediate reconciliation cycle (called by NudgeSubscriber)."""
        self._trigger_event.set()

    async def _run_cycle_once(self) -> None:
        """Execute exactly one reconciliation cycle and record stats.

        This method encapsulates a single execution of the reconcile logic and
        the bookkeeping of success/error statistics. It ensures that the stats
        contracts can be tested in isolation from the infinite run loop and
        its timeout mechanics.
        """
        self._cycle_started = time.monotonic()
        self._cycle_slow_reported = False
        self._cycle_stuck_reported = False
        try:
            await self._reconcile_once()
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
        """Report the running cycle once it is slow, and once it is stuck.

        A Podman call that hangs neither ends nor fails the cycle, so without
        this the ``reconciler`` component would keep saying "running".
        """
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
                    "reconciler", False, f"cycle running for {running_s:.0f} s", required=False
                )

    async def _watch_cycles(self) -> NoReturn:
        """Call :meth:`check_cycle` every ``CYCLE_WATCH_INTERVAL_S``.

        Runs on the event loop, not in a thread: a Podman call that hangs in
        its thread does not hold it.
        """
        while True:
            await asyncio.sleep(CYCLE_WATCH_INTERVAL_S)
            try:
                self.check_cycle()
            except Exception:
                log.exception("reconciler.cycle_watch_failed")

    async def run(self) -> NoReturn:
        """Run the reconciliation loop until cancelled.

        On each cycle:
        1. Rescan hardware and sync microphone state to DB.
        2. Query DB for desired state (eligible microphones).
        3. Query Podman for actual state (running containers).
        4. Reconcile: start missing, stop orphaned.
        """
        watch = asyncio.create_task(self._watch_cycles())
        try:
            while True:
                await self._run_cycle_once()

                # Wait for interval OR immediate trigger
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

    async def _reconcile_once(self) -> None:
        """Execute a single reconciliation cycle."""
        # Step 1: Rescan hardware → persist to DB.  A card list that cannot
        # be read is unknown, not empty: taking it for "nothing plugged in"
        # would mark every microphone disconnected and remove its config file.
        # Instead nothing is written, and remove_orphans=False preserves every
        # config file on disk.
        scan_failed = False
        if self._scanner is not None:
            try:
                await self._rescan_hardware()
            except DeviceScanError as e:
                scan_failed = True
                self._set_scan_error(str(e)[:200])
            else:
                self._set_scan_error(None)

        # Step 2: Evaluate desired state from DB
        desired_recorders: list[RecorderConfig] = []
        desired: list[Tier2ServiceSpec] = []
        async with get_session() as session:
            try:
                desired_recorders = await self._evaluator.evaluate(session)
            except Exception:
                # The desired state is unknown, not empty: reconciling against
                # an empty list would remove every Recorder config file (K-01).
                log.exception("reconciler.hardware_evaluator_failed")
                raise CycleAbortedError from None

            try:
                worker_specs = await self._sys_evaluator.evaluate(session)
                desired.extend(worker_specs)
            except Exception:
                # Same for the workers: without their specs every running
                # worker would count as orphaned and lose its claim.
                log.exception("reconciler.worker_evaluator_failed")
                raise CycleAbortedError from None

        # Step 2.5: Reconcile native Recorder config files and observe their
        # status files BEFORE touching Podman.  The Controller never starts,
        # stops, creates, or removes any Recorder process, unit, or container
        # (ADR-0042, ADR-0051).  A fault while syncing config files must never
        # block Tier 2 worker reconciliation below.
        sync_failed_ids: frozenset[str] = frozenset()
        sync_error: str | None = None
        try:
            sync_result = await asyncio.to_thread(
                self._recorder_config_store.sync,
                desired_recorders,
                preserve_ids=self._evaluator.failed_hardware_ids,
                remove_orphans=not scan_failed,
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
            raw_awaiting = getattr(self._evaluator, "awaiting_workspace_ids", frozenset())
            awaiting_ws: frozenset[str] = (
                frozenset(raw_awaiting)
                if isinstance(raw_awaiting, frozenset | set)
                else frozenset()
            )
            rec_healthy, rec_details = RecorderHealthMonitor.summarize(
                recorder_obs,
                failed_config_ids=self._evaluator.failed_hardware_ids - awaiting_ws,
                awaiting_workspace_ids=awaiting_ws,
                sync_failed_ids=sync_failed_ids,
                sync_error=sync_error,
            )
            self._health.update_status("recorders", rec_healthy, rec_details, required=False)

        # Step 3: Get actual running Tier 2 worker containers.  A listing that
        # failed or timed out is unknown, not empty.  Any legacy container
        # labelled as a Recorder is ignored: Podman never owns Recorders.
        try:
            listed = await asyncio.to_thread(self._manager.list_managed)
        except PodmanUnavailableError as e:
            self._listing_failures += 1
            failures = self._listing_failures
            if failures & (failures - 1) == 0:
                log.warning("reconciler.listing_failed", error=str(e)[:200], failures=failures)
            raise CycleAbortedError from None
        if self._listing_failures:
            log.info("reconciler.listing_recovered", failures=self._listing_failures)
            self._listing_failures = 0
        legacy_recorders = frozenset(str(c.get("name", "")) for c in listed if _is_recorder(c))
        if legacy_recorders != self._legacy_recorder_containers:
            if legacy_recorders:
                log.warning(
                    "reconciler.legacy_recorder_containers_ignored",
                    containers=sorted(legacy_recorders),
                )
            else:
                log.info("reconciler.legacy_recorder_containers_gone")
            self._legacy_recorder_containers = legacy_recorders
        actual = [c for c in listed if not _is_recorder(c)]

        # Step 3.5: Worker Health Evaluation via Redis (Issue 006)
        # Verify heartbeat freshness for analysis workers only.  Recorders are
        # native units observed via <runtime>/<id>/status.json in step 2.5.
        if self._redis_url:
            if actual:
                from silvasonic.core.redis import get_redis_connection

                redis = await get_redis_connection(self._redis_url)
                if redis is not None:
                    try:
                        actual = await self._filter_healthy(actual, redis)
                    finally:
                        await redis.aclose()
            else:
                self._unhealthy_since.clear()
                self._heartbeat_seen.clear()
                self._kept_errors.clear()
        worker_removals, self._worker_removals = self._worker_removals, []

        # Step 3.7: A worker that keeps ending soon after its start waits
        # before the next one (start_backoff.py).  On any fault here, start
        # everything (fail open).
        try:
            desired = self._admit(desired, actual)
        except Exception as exc:
            self._backoff_failed(exc)
        else:
            self._backoff_failures = 0

        # Step 4: Track container actions in stats (before sync)
        if self._stats is not None:
            desired_specs = {spec.name: spec for spec in desired}
            actual_containers = {str(c.get("name", "")): c for c in actual}

            for name, spec in desired_specs.items():
                if name not in actual_containers:
                    self._stats.record_container_start(name)
                else:
                    # Check for config drift (re-create cycle)
                    c = actual_containers[name]
                    labels = c.get("labels", {})
                    actual_hash = ""
                    if isinstance(labels, dict):
                        actual_hash = labels.get("io.silvasonic.config_hash", "")

                    if actual_hash != spec.config_hash:
                        self._stats.record_container_stop(name)
                        self._stats.record_container_start(name)

            for name in actual_containers:
                if name not in desired_specs:
                    self._stats.record_container_stop(name)

        # Step 5: Reconcile desired vs. actual
        deferred = await asyncio.to_thread(
            self._manager.sync_state,
            desired,
            actual,
        )
        # A start that could not be tried is no short run in the next cycle
        if deferred:
            self._backoff.defer(deferred)

        # Step 6: Remove unhealthy workers after sync.
        # Each is gone in the next cycle's listing and started again then.
        # Removed by the id seen hung: a container the sync has just put in
        # its place (a drifted config) has the same name and is left alone.
        for name, container_id in worker_removals:
            log.info("reconciler.worker_removed", container=name, container_id=container_id)
            await asyncio.to_thread(self._manager.stop_and_remove, container_id)

    def _admit(
        self, desired: list[Tier2ServiceSpec], actual: list[dict[str, object]]
    ) -> list[Tier2ServiceSpec]:
        """Leave out the specs whose start waits; log and report the short runs.

        A worker that ``_filter_healthy`` found unhealthy is removed after
        the sync and missing from the next cycle's listing, so a watchdog
        that lapses soon after the start counts as a short run too.
        """
        running = {str(c.get("name", "")) for c in actual}
        admission = self._backoff.admit(desired, running, time.monotonic())
        for run in admission.short_runs:
            if run.delay_s:
                log.warning(
                    "reconciler.start_held",
                    container=run.name,
                    service=run.service,
                    short_runs=run.count,
                    ran_s=round(run.ran_s, 1),
                    retry_in_s=run.delay_s,
                )
            elif run.count & (run.count - 1) == 0:
                # Never held (non-worker service): logged at 1, 2, 4, 8 … short
                # runs, not once a second while it keeps failing
                log.warning(
                    "reconciler.short_run",
                    container=run.name,
                    service=run.service,
                    short_runs=run.count,
                    ran_s=round(run.ran_s, 1),
                )
        self._report_backoff(admission.held)
        return admission.specs

    def _backoff_failed(self, exc: Exception) -> None:
        """Log and show a fault of the backoff step; the cycle goes on without it.

        Logged with its traceback at 1, 2, 4, 8 … faults in a row, not once a
        second while it keeps failing.  Nothing in here may raise.
        """
        self._backoff_failures += 1
        count = self._backoff_failures
        with contextlib.suppress(Exception):
            if count & (count - 1) == 0:
                log.exception("reconciler.start_backoff_failed", failures=count)
            if self._health is not None:
                self._health.update_status(
                    "start_backoff",
                    False,
                    f"failed, every start goes through: {type(exc).__name__}: {exc}"[:300],
                    required=False,
                )

    def _report_backoff(self, held: list[HeldStart]) -> None:
        """Show the containers with short runs in the ``start_backoff`` component."""
        if self._health is None:
            return
        parts = [
            f"{h.name}: {h.short_runs} short runs, next start in {h.retry_in_s:.0f} s" for h in held
        ]
        held_names = {h.name for h in held}
        parts += [
            f"{name}: {count} short runs"
            for name, count in sorted(self._backoff.short_runs().items())
            if name not in held_names
        ]
        self._health.update_status(
            "start_backoff", not parts, "; ".join(parts) or "no short runs", required=False
        )

    def _heartbeat_problem(
        self, name: str, raw: bytes | str | None, mono_now: float
    ) -> tuple[str | None, bool]:
        """Classify one heartbeat.

        A heartbeat is stale when its timestamp has not changed for
        ``stale_timeout_s`` on the Controller's monotonic clock. The
        timestamp only marks a new publish; comparing it with the wall clock
        would misfire when NTP steps the clock (Issue 002): a forward step
        made a live Recorder look stale, a backward step hid a hung one.

        Returns:
            ``(problem, immediate)``: ``problem`` is ``None`` for a healthy
            heartbeat, else the log event name; ``immediate`` is true when
            the container is to be removed without a grace period.
        """
        if not raw:
            return "reconciler.heartbeat_missing", False
        try:
            payload = json.loads(raw)
            timestamp = float(payload.get("timestamp", 0.0))
            status = payload.get("health", {}).get("status")
            live = payload.get("health", {}).get("live")
        except ValueError, TypeError, AttributeError:
            return "reconciler.heartbeat_invalid", False
        seen = self._heartbeat_seen.get(name)
        if seen is None or seen[0] != timestamp:
            seen = self._heartbeat_seen[name] = (timestamp, mono_now)
        if mono_now - seen[1] > self._stale_timeout_s:
            return "reconciler.heartbeat_stale", True
        if status not in ("ok", "starting"):
            # Only an explicit ``live: true`` says the error comes from a
            # component while the service loop still runs; a lapsed watchdog,
            # or a heartbeat that does not say, is the other case.
            if live is True:
                return "reconciler.heartbeat_reports_error", False
            return "reconciler.heartbeat_not_live", False
        return None, False

    async def _filter_healthy(
        self, actual: list[dict[str, object]], redis: Redis
    ) -> list[dict[str, object]]:
        """Stop unhealthy device containers and return the ones kept.

        Containers without a device label are not heartbeat-checked. A
        stale heartbeat removes a container at once; a missing or unreadable
        one, or one that reports an error, after ``stale_timeout_s``. An
        analysis worker (``WORKER_SERVICES``) whose heartbeat reports an
        error while it is live is kept, and logged once; one whose watchdog
        has lapsed is removed like any other.

        Analysis workers are noted in ``_worker_removals`` and kept in the list
        until after ``sync_state``, so a slow container stop does not delay
        starting other desired workers.  Legacy Recorder containers are skipped
        here and never touched by Podman.
        """
        healthy: list[dict[str, object]] = []
        mono_now = time.monotonic()
        seen: set[str] = set()

        for c in actual:
            if _is_recorder(c):
                continue
            name = str(c.get("name", ""))
            labels = c.get("labels", {})
            device_id = labels.get("io.silvasonic.device_id") if isinstance(labels, dict) else None
            if not device_id:
                healthy.append(c)
                continue

            seen.add(name)
            raw = await redis.get(f"silvasonic:status:{device_id}")
            problem, immediate = self._heartbeat_problem(name, raw, mono_now)
            service = labels.get("io.silvasonic.service") if isinstance(labels, dict) else None
            if problem == "reconciler.heartbeat_reports_error" and service in WORKER_SERVICES:
                if name not in self._kept_errors:
                    log.info("reconciler.worker_error_kept", container=name, device_id=device_id)
                    self._kept_errors.add(name)
                problem = None
            else:
                self._kept_errors.discard(name)

            if problem is None:
                self._unhealthy_since.pop(name, None)
                healthy.append(c)
                continue

            first_seen = self._unhealthy_since.get(name)
            if first_seen is None:
                first_seen = self._unhealthy_since[name] = mono_now
                log.warning(problem, container=name, device_id=device_id)

            unhealthy_for = mono_now - first_seen
            if immediate or unhealthy_for >= self._stale_timeout_s:
                log.warning(
                    "reconciler.unhealthy_container_removed",
                    container=name,
                    device_id=device_id,
                    reason=problem,
                    unhealthy_for_s=round(unhealthy_for, 1),
                )
                if service in WORKER_SERVICES:
                    self._worker_removals.append((name, str(c.get("id") or name)))
                    healthy.append(c)
                else:
                    await asyncio.to_thread(self._manager.stop_and_remove, name)
                self._unhealthy_since.pop(name, None)
                # Its successor starts with a fresh clock, even while Redis
                # still holds the old heartbeat
                self._heartbeat_seen.pop(name, None)
            else:
                healthy.append(c)

        # Forget containers that are gone
        for name in set(self._unhealthy_since) - seen:
            del self._unhealthy_since[name]
        for name in set(self._heartbeat_seen) - seen:
            del self._heartbeat_seen[name]
        self._kept_errors &= seen
        return healthy

    async def scan_and_sync_devices(self) -> int:
        """Scan USB devices, match profiles, and sync the microphones to DB.

        Returns the number of devices found.  Reusable for both initial
        scan (during ``load_config``) and periodic rescans.

        A card the scan could not identify may be any connected microphone,
        so while one is unknown no microphone is marked disconnected and no
        grace period runs on: its Recorder keeps recording.

        Raises:
            DeviceScanError: The card list could not be read; nothing was
                changed in the database.
        """
        if self._scanner is None:
            return 0

        scan = await asyncio.to_thread(self._scanner.scan)
        devices = scan.devices
        if scan.unknown_cards != self._unknown_cards:
            self._unknown_cards = list(scan.unknown_cards)
            logged = self._log_scan_change()  # counts the change either way
            if logged and scan.unknown_cards:
                log.warning(
                    "reconciler.cards_unknown",
                    unknown_cards=scan.unknown_cards,
                    errors=scan.errors,
                    changes=self._scan_changes,
                )
            elif logged:
                log.info("reconciler.cards_known_again", changes=self._scan_changes)
            self._report_scan()

        async with get_session() as session:
            await self._upsert_detected_devices(devices, session)
            if not scan.unknown_cards:
                await self._mark_disconnected_microphones(
                    {d.stable_device_id for d in devices},
                    session,
                )
            await session.commit()

        return len(devices)

    async def _upsert_detected_devices(
        self,
        devices: list[DeviceInfo],
        session: AsyncSession,
    ) -> None:
        """Match profiles and upsert a microphone for each detected device."""
        # Pre-load all profiles once for the entire batch (M2 optimisation)
        from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB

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

            # Also claims the workspace name the Processor's Indexer resolves.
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
        """Mark connected microphones as disconnected once no longer detected.

        ``current_ids`` are the hardware ids (Stable Device IDs) of the devices
        found by the latest scan.

        Uses a time-based grace period (hysteresis) to debounce temporary
        USB hotplugging or flappying.
        """
        now = time.monotonic()

        # Reset grace period for microphones that reappeared
        reappeared_ids = current_ids.intersection(self._missing_microphones)
        for device_id in reappeared_ids:
            del self._missing_microphones[device_id]
            log.info("reconciler.device_reappeared_in_grace", device_id=device_id)

        result = await session.execute(
            select(Microphone).where(Microphone.connection_state == "connected")
        )
        connected = result.scalars().all()
        connected_ids = {m.hardware_id for m in connected}

        # Clear orphaned state for microphones that are no longer connected in the DB
        # Use list(keys()) to prevent RuntimeError: dictionary changed size during iteration
        for device_id in list(self._missing_microphones.keys()):
            if device_id not in connected_ids and device_id not in current_ids:
                del self._missing_microphones[device_id]

        for microphone in connected:
            hw_id = microphone.hardware_id
            if hw_id not in current_ids:
                if hw_id not in self._missing_microphones:
                    # First time missing -> start grace period
                    self._missing_microphones[hw_id] = now
                    log.debug("reconciler.device_missing_start_grace", device_id=hw_id)
                elif now - self._missing_microphones[hw_id] >= self._grace_period_s:
                    # Grace period expired -> mark disconnected
                    microphone.connection_state = "disconnected"
                    del self._missing_microphones[hw_id]
                    log.info("reconciler.device_disconnected", device_id=hw_id)
                else:
                    # Missing but still within grace period -> do nothing
                    log.debug("reconciler.device_missing_in_grace", device_id=hw_id)

    async def _rescan_hardware(self) -> None:
        """Rescan USB audio devices and sync state to DB.

        Delegates to ``scan_and_sync_devices()`` and logs the result.
        """
        count = await self.scan_and_sync_devices()
        log.debug("reconciler.hardware_rescan", devices_found=count)
