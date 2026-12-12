"""State reconciliation for native Recorders and Tier 2 workers (ADR-0017, ADR-0042).

Container-mode reconciliation loop sharing the single reconciliation core from
``native_reconciler.py`` (device scan, profile matching, microphone upsert,
disconnect hysteresis, atomic ``recorder-config`` syncing, Recorder status-file
health monitoring, and cycle timing) and layering Tier 2 worker container
management via Podman and Redis heartbeats until Wave 6 removes container mode
(Ruling E-5).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import DeviceScanError, DeviceScanner
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import (
    CYCLE_SLOW_S as CYCLE_SLOW_S,
)
from silvasonic.controller.native_reconciler import (
    CYCLE_STUCK_S as CYCLE_STUCK_S,
)
from silvasonic.controller.native_reconciler import (
    CYCLE_WATCH_INTERVAL_S as CYCLE_WATCH_INTERVAL_S,
)
from silvasonic.controller.native_reconciler import (
    HELD_WARN_CYCLES as HELD_WARN_CYCLES,
)
from silvasonic.controller.native_reconciler import (
    SCAN_QUIET_S as SCAN_QUIET_S,
)
from silvasonic.controller.native_reconciler import (
    UNHEALTHY_AFTER_FAILED_CYCLES as UNHEALTHY_AFTER_FAILED_CYCLES,
)
from silvasonic.controller.native_reconciler import (
    CycleAbortedError as CycleAbortedError,
)
from silvasonic.controller.native_reconciler import (
    MicrophoneStateEvaluator as _CoreMicrophoneStateEvaluator,
)
from silvasonic.controller.native_reconciler import ReconciliationCore
from silvasonic.controller.podman_client import PodmanUnavailableError
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import (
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
from silvasonic.core.schemas.recorder import RecorderConfig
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
    from silvasonic.controller.device_scanner import DeviceInfo
    from silvasonic.core.health import HealthMonitor

log = structlog.get_logger()

#: ``io.silvasonic.service`` of legacy Recorder containers, ignored by the Controller.
RECORDER_SERVICE = "recorder"


def _is_recorder(container: dict[str, object]) -> bool:
    """Whether a container is labelled as a Recorder (never managed by Podman)."""
    labels = container.get("labels", {})
    return isinstance(labels, dict) and labels.get("io.silvasonic.service") == RECORDER_SERVICE


class MicrophoneStateEvaluator(_CoreMicrophoneStateEvaluator):
    """Container-mode binding of the shared :class:`MicrophoneStateEvaluator`."""

    def _log(self) -> Any:
        return log

    def _build_recorder_config(
        self, microphone: Microphone, profile: MicProfileDB
    ) -> RecorderConfig:
        return build_recorder_config(microphone, profile)


class ReconciliationLoop(ReconciliationCore):
    """Periodic reconciliation loop comparing desired vs. actual state.

    Reuses the single :class:`ReconciliationCore` for device scanning,
    microphone evaluation, atomic ``recorder-config`` syncing, and Recorder
    status-file health checks, and adds Tier 2 worker container management via
    Podman + Redis heartbeats for container mode (E-5).
    """

    def __init__(
        self,
        container_manager: ContainerManager,
        *,
        device_scanner: DeviceScanner | None = None,
        profile_matcher: ProfileMatcher | None = None,
        hardware_evaluator: _CoreMicrophoneStateEvaluator | None = None,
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
        super().__init__(
            device_scanner=device_scanner,
            profile_matcher=profile_matcher,
            hardware_evaluator=hardware_evaluator or MicrophoneStateEvaluator(),
            recorder_config_store=recorder_config_store,
            recorder_config_dir=recorder_config_dir,
            recorder_dir=None,
            runtime_path=runtime_path,
            recorder_health=recorder_health,
            interval=interval,
            grace_period_s=grace_period_s,
        )
        self._manager = container_manager
        self._sys_evaluator = sys_evaluator or SystemWorkerEvaluator()
        self._redis_url = redis_url
        self._stale_timeout_s = stale_timeout_s
        # Container name → monotonic time it was first seen unhealthy
        self._unhealthy_since: dict[str, float] = {}
        # Analysis workers kept although their heartbeat reports an error,
        # so that the Controller says so once, not every cycle
        self._kept_errors: set[str] = set()
        # Container name → (heartbeat timestamp, monotonic time it was first read).
        self._heartbeat_seen: dict[str, tuple[float, float]] = {}
        # Podman listings that failed in a row (logged at 1, 2, 4, 8 …)
        self._listing_failures = 0
        self._backoff = start_backoff or StartBackoff()
        # Cycles in a row whose backoff step raised
        self._backoff_failures = 0
        # Unhealthy workers found by ``_filter_healthy``, removed after sync
        self._worker_removals: list[tuple[str, str]] = []
        # Legacy Recorder containers last seen in Podman (logged on change only)
        self._legacy_recorder_containers: frozenset[str] = frozenset()

    # Bind core hooks to this module's globals so legacy patches on
    # ``silvasonic.controller.reconciler.*`` keep working unchanged.
    def _get_session(self) -> Any:
        return get_session()

    async def _upsert_microphone(
        self,
        device_info: DeviceInfo,
        session: AsyncSession,
        *,
        profile_slug: str | None = None,
        enrollment_state: str = "pending",
    ) -> Microphone:
        return await upsert_microphone(
            device_info,
            session,
            profile_slug=profile_slug,
            enrollment_state=enrollment_state,
        )

    def _monotonic(self) -> float:
        return time.monotonic()

    async def _to_thread(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)

    def _cycle_slow_s(self) -> float:
        return CYCLE_SLOW_S

    def _cycle_stuck_s(self) -> float:
        return CYCLE_STUCK_S

    def _cycle_watch_interval_s(self) -> float:
        return CYCLE_WATCH_INTERVAL_S

    def _scan_quiet_s(self) -> float:
        return SCAN_QUIET_S

    def set_health(self, health: HealthMonitor) -> None:
        """Wire the service's HealthMonitor for reconciler, recorders, backoff, and scan."""
        super().set_health(health)
        health.update_status("start_backoff", True, "no short runs", required=False)

    async def _reconcile_once(self) -> None:
        """Execute a single container-mode reconciliation cycle."""
        # Step 1: Rescan hardware → persist to DB.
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
        async with self._get_session() as session:
            try:
                desired_recorders = await self._evaluator.evaluate(session)
            except Exception:
                log.exception("reconciler.hardware_evaluator_failed")
                raise CycleAbortedError from None

            try:
                worker_specs = await self._sys_evaluator.evaluate(session)
                desired.extend(worker_specs)
            except Exception:
                log.exception("reconciler.worker_evaluator_failed")
                raise CycleAbortedError from None

        # Step 2.5: Shared native Recorder config sync & status-file health check
        await self._sync_recorder_configs_and_health(
            desired_recorders,
            scan_failed=scan_failed,
        )

        # Step 3: Get actual running Tier 2 worker containers.
        try:
            listed = await self._to_thread(self._manager.list_managed)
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

        # Step 3.7: Start backoff for crashing worker containers (fail open)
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
        deferred = await self._to_thread(
            self._manager.sync_state,
            desired,
            actual,
        )
        if deferred:
            self._backoff.defer(deferred)

        # Step 6: Remove unhealthy workers after sync.
        for name, container_id in worker_removals:
            log.info("reconciler.worker_removed", container=name, container_id=container_id)
            await self._to_thread(self._manager.stop_and_remove, container_id)

    def _admit(
        self, desired: list[Tier2ServiceSpec], actual: list[dict[str, object]]
    ) -> list[Tier2ServiceSpec]:
        """Leave out the specs whose start waits; log and report the short runs."""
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
        """Log and show a fault of the backoff step; the cycle goes on without it."""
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
        """Classify one worker container's Redis heartbeat."""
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
            if live is True:
                return "reconciler.heartbeat_reports_error", False
            return "reconciler.heartbeat_not_live", False
        return None, False

    async def _filter_healthy(
        self, actual: list[dict[str, object]], redis: Redis
    ) -> list[dict[str, object]]:
        """Stop unhealthy worker containers and return the ones kept."""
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
                    await self._to_thread(self._manager.stop_and_remove, name)
                self._unhealthy_since.pop(name, None)
                self._heartbeat_seen.pop(name, None)
            else:
                healthy.append(c)

        for name in set(self._unhealthy_since) - seen:
            del self._unhealthy_since[name]
        for name in set(self._heartbeat_seen) - seen:
            del self._heartbeat_seen[name]
        self._kept_errors &= seen
        return healthy
