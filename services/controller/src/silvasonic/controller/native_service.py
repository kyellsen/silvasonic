"""Pure-native Silvasonic Controller service (ADR-0042 §2.4, §2.5, §2.10).

Runs without Podman, Redis, systemd D-Bus calls, or TCP listening ports (unless
``SILVASONIC_HEALTH_HTTP_ENABLED`` is explicitly set to a truthy value).

Design invariants:
- **Zero Podman or Redis imports:** avoids ``SilvaService`` / ``ServiceContext``
  (which eagerly import ``redis.asyncio``) and owns its lightweight native
  lifecycle directly using ``silvasonic.core`` stdlib/Pydantic primitives.
- **Non-raising signal handlers (Python 3.14 safety):** ``SIGTERM`` and
  ``SIGINT`` handlers record the received signal, set ``_shutdown_event``, and
  return without raising; the main loop checks the flag and sends
  ``STOPPING=1`` on its way out.
- **Honest watchdog:** ``WATCHDOG=1`` is sent strictly from the reconciliation
  loop's own progress after a cycle returns — never from an independent timer
  task — so a hung scan or stalled database call lets systemd's watchdog lapse.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import time
from collections.abc import Coroutine
from http.server import HTTPServer
from typing import Any

import structlog
from silvasonic.controller.controller_stats import ControllerStats
from silvasonic.controller.device_scanner import DeviceScanner
from silvasonic.controller.native_reconciler import NativeReconciliationLoop
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.seeder import run_all_seeders
from silvasonic.controller.settings import ControllerSettings
from silvasonic.core import sd_notify
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.session import get_session_factory
from silvasonic.core.health import HealthMonitor, start_health_server
from silvasonic.core.logging import configure_logging
from silvasonic.core.paths import (
    data_root,
    recorder_config_dir,
    recorder_dir,
    worker_markers_dir,
)
from silvasonic.core.resources import HostResourceCollector, ResourceCollector
from silvasonic.core.runtime_status import RuntimeSettings, StatusFileWriter
from silvasonic.core.schemas.status import (
    ComponentHealthState,
    HealthComponent,
    HeartbeatPayload,
    ServiceHealth,
    ServiceMeta,
)

log = structlog.get_logger()

HEALTH_HTTP_ENABLED_ENV = "SILVASONIC_HEALTH_HTTP_ENABLED"
RELEASE_VERSION_ENV = "SILVASONIC_RELEASE_VERSION"

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def _is_native_health_http_enabled() -> bool:
    """Return whether the legacy HTTP ``/healthy`` server is explicitly enabled.

    In native mode (ADR-0042 §2.4), services open zero TCP listening ports by
    default.  Explicit ``false``/``0``/``no``/``off`` or unset keeps HTTP off;
    only an explicit truthy value enables it.
    """
    raw = os.environ.get(HEALTH_HTTP_ENABLED_ENV, "").strip().lower()
    if not raw or raw in _FALSE_VALUES:
        return False
    if raw in _TRUE_VALUES:
        return True
    log.warning("native_controller.health_http_enabled_invalid", value=raw, fallback=False)
    return False


class NativeControllerService:
    """Pure-native Controller lifecycle without Podman, Redis, or side-timer watchdogs."""

    service_name = "controller"

    def __init__(
        self,
        *,
        cfg: ControllerSettings | None = None,
        device_scanner: DeviceScanner | None = None,
        profile_matcher: ProfileMatcher | None = None,
    ) -> None:
        """Initialize native Controller components from environment and ``SILVASONIC_DATA_ROOT``."""
        self._cfg = cfg or ControllerSettings()
        self._runtime_path = RuntimeSettings().SILVASONIC_RUNTIME_PATH
        self._data_root = data_root()
        self.health = HealthMonitor()
        self._shutdown_event = asyncio.Event()
        self._received_signal: signal.Signals | None = None
        self._health_server: HTTPServer | None = None
        self._resource_collector: ResourceCollector | None = None
        self._host_resources = HostResourceCollector(storage_path=self._data_root)
        self._status_file = StatusFileWriter.for_instance(self._runtime_path, "controller")
        self._stats: ControllerStats | None = None
        self._db_was_connected: bool | None = None
        self._last_db_check_at: float | None = None
        self._last_heartbeat_at: float | None = None
        self._watchdog_interval_s: float | None = None

        self._device_scanner = device_scanner or DeviceScanner()
        self._profile_matcher = profile_matcher or ProfileMatcher()
        self._reconciliation_loop = NativeReconciliationLoop(
            device_scanner=self._device_scanner,
            profile_matcher=self._profile_matcher,
            recorder_config_dir=recorder_config_dir(),
            recorder_dir=recorder_dir(),
            worker_markers_dir=worker_markers_dir(),
            runtime_path=self._runtime_path,
            interval=self._cfg.RECONCILE_INTERVAL_S,
            grace_period_s=self._cfg.DEVICE_OFFLINE_GRACE_PERIOD_S,
        )

    def _record_signal(self, sig: signal.Signals) -> None:
        """Record a shutdown signal and return cleanly without ever raising."""
        self._received_signal = sig
        self._shutdown_event.set()

    def _write_status_file(self) -> None:
        """Atomically write ``<runtime_path>/controller/status.json`` (best-effort)."""
        if self._status_file is None:
            return
        resources = self._resource_collector.collect() if self._resource_collector else {}
        meta: dict[str, Any] = {
            "resources": resources,
            "host_resources": self._host_resources.collect(),
        }
        raw_version = os.environ.get(RELEASE_VERSION_ENV, "").strip()
        payload = HeartbeatPayload(
            service=self.service_name,
            instance_id="controller",
            timestamp=round(time.time(), 3),
            health=ServiceHealth.model_validate(self.health.get_status()),
            activity=ComponentHealthState.RUNNING.value,
            meta=ServiceMeta.model_validate(meta),
            interval_s=self._cfg.HEARTBEAT_INTERVAL_S,
            version=raw_version or None,
        )
        try:
            self._status_file.write(json.dumps(payload.model_dump(exclude_none=True)))
        except Exception as exc:
            log.warning("native_controller.status_file_write_error", error=str(exc))

    async def load_config(self) -> None:
        """Seed factory defaults and run initial USB scan (decoupled for K-01)."""
        try:
            failed = await run_all_seeders(get_session_factory())
            if failed:
                log.warning("controller.seeding_partial", failed=failed)
        except Exception:
            log.exception("controller.seeding_failed")

        try:
            count = await self._reconciliation_loop.scan_and_sync_devices()
            log.info("controller.initial_scan", devices_found=count)
        except Exception as exc:
            log.error("controller.initial_scan_failed", error=str(exc))

    async def _maybe_check_database(self) -> None:
        """Check SQLite connectivity when the poll interval has elapsed."""
        now = time.monotonic()
        if (
            self._last_db_check_at is not None
            and (now - self._last_db_check_at) < self._cfg.CONTROLLER_MONITOR_POLL_INTERVAL_S
        ):
            return
        self._last_db_check_at = now
        is_connected = await check_database_connection()
        self.health.update_status(
            HealthComponent.DATABASE,
            is_connected,
            "Connected" if is_connected else "Connection failed",
            state=ComponentHealthState.RUNNING if is_connected else ComponentHealthState.FAILED,
        )
        if self._db_was_connected is not None and is_connected != self._db_was_connected:
            if is_connected:
                log.info("controller.database_reconnected")
            else:
                log.warning("controller.database_disconnected")
        elif self._db_was_connected is None:
            if is_connected:
                log.info("controller.database_connected")
            else:
                log.warning("controller.database_unreachable")
        self._db_was_connected = is_connected

    def _record_loop_progress(self) -> None:
        """Advance liveness, send ``WATCHDOG=1`` after each completed cycle, refresh status.json.

        Called strictly from the main reconciliation loop after a cycle returns,
        never from an independent timer task.  Sending ``WATCHDOG=1`` on every
        completed cycle (while keeping the half-interval wait cap) ensures one
        slow cycle up to nearly ``WatchdogSec`` does not get the service killed.
        """
        now = time.monotonic()
        self.health.touch()

        if self._watchdog_interval_s is not None:
            sd_notify.watchdog()

        if (
            self._last_heartbeat_at is None
            or (now - self._last_heartbeat_at) >= self._cfg.HEARTBEAT_INTERVAL_S
        ):
            self._write_status_file()
            self._last_heartbeat_at = now

        if self._stats is not None:
            summary = self._stats.get_summary_if_due()
            if summary is not None:
                self._emit_status_summary(summary)

    def _emit_status_summary(self, summary: dict[str, object]) -> None:
        """Emit periodic native-mode status summary (zero Podman calls)."""
        log.info(
            "controller.summary",
            mode="native",
            recorder_configs=self._reconciliation_loop.last_desired_recorders,
            worker_markers=self._reconciliation_loop.last_enabled_workers,
            db_connected=self._db_was_connected,
            **summary,
        )

    async def _wait_for_next_cycle(self) -> None:
        """Wait for the reconcile interval (capped by watchdog interval) or shutdown signal."""
        timeout_s = self._cfg.RECONCILE_INTERVAL_S
        if self._watchdog_interval_s is not None and self._watchdog_interval_s > 0:
            timeout_s = min(timeout_s, self._watchdog_interval_s)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=max(timeout_s, 0.0))

    async def _setup(self) -> None:
        """Initialize logging, resources, seeders, initial status file, and ``READY=1``."""
        configure_logging(self.service_name)
        log.info(
            "service_starting",
            service=self.service_name,
            mode="native",
            data_root=str(self._data_root) if self._data_root is not None else None,
        )

        usec = sd_notify.watchdog_usec()
        if usec is not None:
            self._watchdog_interval_s = usec / 2_000_000.0
            self.health = HealthMonitor(liveness_timeout=min(60.0, usec / 1_000_000.0))

        if _is_native_health_http_enabled():
            self._health_server = start_health_server(
                port=self._cfg.CONTROLLER_PORT,
                monitor=self.health,
            )

        self.health.update_status(
            HealthComponent.INIT, True, "starting up", state=ComponentHealthState.STARTING
        )
        try:
            self._resource_collector = ResourceCollector(workspace_path=self._data_root)
        except Exception as exc:
            self._resource_collector = None
            log.warning("native_controller.resource_collector_init_failed", error=str(exc))

        self.health.update_status(
            HealthComponent.CONTROLLER, True, state=ComponentHealthState.RUNNING
        )
        self._stats = ControllerStats(
            startup_duration_s=self._cfg.CONTROLLER_LOG_STARTUP_S,
            summary_interval_s=self._cfg.CONTROLLER_LOG_SUMMARY_INTERVAL_S,
        )
        self._reconciliation_loop.set_stats(self._stats)
        self._reconciliation_loop.set_health(self.health)

        if not await self._run_until_shutdown(self.load_config()):
            return
        if not await self._run_until_shutdown(self._maybe_check_database()):
            return
        self.health.touch()
        self._write_status_file()
        self._last_heartbeat_at = time.monotonic()

        if not sd_notify.ready() and os.environ.get(sd_notify.NOTIFY_SOCKET_ENV, "").strip():
            log.warning("sd_notify_ready_failed")

        log.info("service_infrastructure_ready", service=self.service_name, mode="native")

    async def _teardown(self) -> None:
        """Send ``STOPPING=1``, emit final summary, and close optional HTTP server."""
        if self._received_signal is not None:
            log.info("signal_received", signal=self._received_signal.name)
        log.info("service_shutting_down", service=self.service_name, mode="native")
        sd_notify.stopping()
        if self._stats is not None:
            self._stats.emit_final_summary()
        if self._health_server is not None:
            self._health_server.shutdown()
            self._health_server.server_close()
            self._health_server = None
        log.info("service_stopped", service=self.service_name, mode="native")

    async def _run_until_shutdown(self, coro: Coroutine[Any, Any, Any]) -> bool:
        """Await *coro*, cancelling it immediately if a shutdown signal arrives.

        Returns ``True`` when *coro* finished normally without shutdown, or
        ``False`` when shutdown interrupted it.
        """
        if self._shutdown_event.is_set():
            coro.close()
            return False
        work_task = asyncio.create_task(coro)
        shutdown_task = asyncio.create_task(self._shutdown_event.wait())
        try:
            done, pending = await asyncio.wait(
                {work_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for pending_task in pending:
                pending_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pending_task
            if work_task in done:
                work_task.result()
                return not self._shutdown_event.is_set()
            return False
        except BaseException:
            for task in (work_task, shutdown_task):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            raise

    async def _main(self) -> None:
        """Full native lifecycle: signal registration -> setup -> loop -> teardown."""
        loop = asyncio.get_running_loop()
        installed: list[signal.Signals] = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._record_signal, sig)
                installed.append(sig)

        watch_task: asyncio.Task[Any] | None = None
        try:
            await self._setup()
            if self._shutdown_event.is_set():
                return
            # Slow/stuck cycle observer (marks optional reconciler component if stuck)
            # — NEVER touches liveness or WATCHDOG=1.
            watch_task = asyncio.create_task(self._reconciliation_loop._watch_cycles())

            while not self._shutdown_event.is_set():
                if not await self._run_until_shutdown(self._reconciliation_loop._run_cycle_once()):
                    break
                if not await self._run_until_shutdown(self._maybe_check_database()):
                    break
                self._record_loop_progress()
                if self._shutdown_event.is_set():
                    break
                await self._wait_for_next_cycle()
        except Exception as exc:
            log.error(
                "service_crashed",
                service=self.service_name,
                error=str(exc),
                exc_info=True,
            )
            self.health.update_status(
                HealthComponent.SERVICE,
                False,
                f"crash: {exc!r}",
                state=ComponentHealthState.FAILED,
            )
            self._write_status_file()
            raise
        finally:
            if watch_task is not None and not watch_task.done():
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch_task
            await self._teardown()
            for sig in installed:
                with contextlib.suppress(NotImplementedError):
                    loop.remove_signal_handler(sig)

    def start(self) -> None:
        """Boot the native Controller service and block until graceful shutdown."""
        asyncio.run(self._main())  # pragma: no cover — blocking entry point
