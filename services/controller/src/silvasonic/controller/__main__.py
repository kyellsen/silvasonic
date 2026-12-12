"""Silvasonic Controller — Dual-mode orchestration entrypoint (ADR-0019, ADR-0042).

Dispatches via ``SILVASONIC_CONTROLLER_MODE``:

- ``"container"`` *(default, E-5)* — legacy Tier 1 container orchestrator
  (:class:`ControllerService`, subclassing ``SilvaService``) managing native
  Recorder configs plus containerized Tier 2 analysis workers via Podman/Redis.
- ``"native"`` *(Stage 2, ADR-0042 §2.5)* — pure-native
  :class:`~silvasonic.controller.native_service.NativeControllerService` using
  atomic ``recorder-config`` files, presence-only worker activation markers,
  read-only status files, and progress-driven ``sd_notify`` watchdogs with zero
  Podman or Redis imports executed.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from silvasonic.controller.controller_stats import ControllerStats
from silvasonic.controller.device_scanner import DeviceScanner
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.seeder import run_all_seeders
from silvasonic.controller.settings import ControllerSettings
from silvasonic.core.database.check import check_database_connection
from silvasonic.core.database.session import get_session_factory
from silvasonic.core.paths import recorder_config_dir
from silvasonic.core.resources import HostResourceCollector
from silvasonic.core.runtime_status import RuntimeSettings

log = structlog.get_logger()

# Internal tick rate for the container-mode main loop (health touch + summary check).
_MAIN_TICK_S: float = 1.0

_CONTAINER_SERVICE_CLS: type[Any] | None = None

if TYPE_CHECKING:
    from silvasonic.controller.container_manager import ContainerManager
    from silvasonic.controller.log_forwarder import LogForwarder
    from silvasonic.controller.nudge_subscriber import NudgeSubscriber
    from silvasonic.controller.podman_client import SilvasonicPodmanClient
    from silvasonic.controller.reconciler import ReconciliationLoop
    from silvasonic.core.service import SilvaService

    class ControllerService(SilvaService):
        """Type-checking stub for the lazily built container-mode ControllerService."""

        service_name: str
        service_port: int
        _cfg: ControllerSettings
        _host_resources: HostResourceCollector
        _podman_client: SilvasonicPodmanClient
        _container_manager: ContainerManager
        _stats: ControllerStats | None
        _device_scanner: DeviceScanner
        _profile_matcher: ProfileMatcher
        _reconciliation_loop: ReconciliationLoop
        _nudge_subscriber: NudgeSubscriber
        _log_forwarder: LogForwarder
        _db_was_connected: bool | None
        _podman_was_connected: bool | None

        def __init__(self) -> None:
            """Initialize the container-mode ControllerService."""

        def get_extra_meta(self) -> dict[str, Any]:
            """Include host-level resource metrics in heartbeat."""

        async def load_config(self) -> None:
            """Bootstrap DB with factory defaults and scan devices."""

        async def run(self) -> None:
            """Main container-mode orchestration loop."""

        async def _emit_status_summary(self, summary: dict[str, object]) -> None: ...
        async def _monitor_database(self) -> None: ...
        async def _monitor_podman(self) -> None: ...


def _get_container_service_cls() -> type[Any]:
    """Lazily define and cache container-mode ``ControllerService`` (E-5).

    Kept out of top-level imports so ``SILVASONIC_CONTROLLER_MODE=native``
    executes zero Podman or Redis imports, while preserving module-level
    patch targets on ``silvasonic.controller.__main__`` for existing tests.
    """
    global _CONTAINER_SERVICE_CLS
    if _CONTAINER_SERVICE_CLS is not None:
        return _CONTAINER_SERVICE_CLS

    from silvasonic.controller.container_manager import ContainerManager
    from silvasonic.controller.log_forwarder import LogForwarder
    from silvasonic.controller.nudge_subscriber import NudgeSubscriber
    from silvasonic.controller.podman_client import (
        RETRY_DELAY_SECONDS,
        PodmanUnavailableError,
        SilvasonicPodmanClient,
    )
    from silvasonic.controller.reconciler import ReconciliationLoop
    from silvasonic.core.service import SilvaService

    class _ControllerService(SilvaService):
        """Controller service — orchestrates Tier 2 services in container mode."""

        service_name = "controller"
        service_port = 9100  # Static default — overridden in __init__

        def __init__(self) -> None:
            """Initialize with Redis URL and Podman client from environment."""
            self._cfg = ControllerSettings()
            self.service_port = self._cfg.CONTROLLER_PORT
            super().__init__(
                instance_id="controller",
                redis_url=self._cfg.REDIS_URL,
                heartbeat_interval=self._cfg.HEARTBEAT_INTERVAL_S,
            )
            self._host_resources = HostResourceCollector()
            self._podman_client = SilvasonicPodmanClient()
            self._container_manager = ContainerManager(self._podman_client)
            self._stats: ControllerStats | None = None
            self._device_scanner = DeviceScanner()
            self._profile_matcher = ProfileMatcher()
            self._reconciliation_loop = ReconciliationLoop(
                self._container_manager,
                device_scanner=self._device_scanner,
                profile_matcher=self._profile_matcher,
                recorder_config_dir=recorder_config_dir(),
                runtime_path=RuntimeSettings().SILVASONIC_RUNTIME_PATH,
                interval=self._cfg.RECONCILE_INTERVAL_S,
                grace_period_s=self._cfg.DEVICE_OFFLINE_GRACE_PERIOD_S,
                redis_url=self._cfg.REDIS_URL,
            )
            self._nudge_subscriber = NudgeSubscriber(
                self._reconciliation_loop,
                redis_url=self._cfg.REDIS_URL,
            )
            self._log_forwarder = LogForwarder(
                self._podman_client,
                redis_url=self._cfg.REDIS_URL,
                poll_interval=self._cfg.LOG_FORWARDER_POLL_INTERVAL_S,
            )
            self._db_was_connected: bool | None = None
            self._podman_was_connected: bool | None = None

        def get_extra_meta(self) -> dict[str, Any]:
            """Include host-level resource metrics in heartbeat (ADR-0019 §2.4)."""
            return {"host_resources": self._host_resources.collect()}

        async def load_config(self) -> None:
            """Bootstrap DB with factory defaults and scan devices (ADR-0023)."""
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

        async def run(self) -> None:
            """Main container-mode orchestration loop."""
            self.health.update_status("controller", True, "running")

            self._stats = ControllerStats(
                startup_duration_s=self._cfg.CONTROLLER_LOG_STARTUP_S,
                summary_interval_s=self._cfg.CONTROLLER_LOG_SUMMARY_INTERVAL_S,
            )
            self._reconciliation_loop.set_stats(self._stats)
            self._reconciliation_loop.set_health(self.health)
            self._nudge_subscriber.set_stats(self._stats)

            tasks = [
                asyncio.create_task(self._monitor_database()),
                asyncio.create_task(self._monitor_podman()),
                asyncio.create_task(self._reconciliation_loop.run()),
                asyncio.create_task(self._nudge_subscriber.run()),
                asyncio.create_task(self._log_forwarder.run()),
            ]
            try:
                while not self._shutdown_event.is_set():
                    self.health.touch()
                    if self._stats is not None:
                        summary = self._stats.get_summary_if_due()
                        if summary is not None:
                            await self._emit_status_summary(summary)  # pragma: no cover
                    await asyncio.sleep(_MAIN_TICK_S)
            except asyncio.CancelledError:  # pragma: no cover — integration-tested
                pass
            finally:
                for task in tasks:
                    task.cancel()
                if self._stats is not None:
                    self._stats.emit_final_summary()
                self._podman_client.close()

        async def _emit_status_summary(self, summary: dict[str, object]) -> None:
            """Collect live state and emit a periodic controller status summary."""
            containers_running: int | str
            container_names: list[str] | str
            try:
                containers = await asyncio.to_thread(
                    self._container_manager.list_managed,
                )
                container_names = [str(c.get("name", "")) for c in containers]
                containers_running = len(container_names)
            except Exception:
                containers_running = container_names = "unknown"

            log.info(
                "controller.summary",
                containers_running=containers_running,
                container_names=container_names,
                db_connected=self._db_was_connected,
                podman_connected=self._podman_was_connected,
                **summary,
            )

        async def _monitor_database(self) -> None:
            """Periodically check database connectivity and update health status."""
            while not self._shutdown_event.is_set():
                is_connected = await check_database_connection()
                self.health.update_status(
                    "database", is_connected, "Connected" if is_connected else "Connection failed"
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
                await asyncio.sleep(self._cfg.CONTROLLER_MONITOR_POLL_INTERVAL_S)

        async def _monitor_podman(self) -> None:
            """Periodically verify Podman socket connectivity (ADR-0013)."""
            poll_s = self._cfg.CONTROLLER_MONITOR_POLL_INTERVAL_S
            socket_path = self._podman_client.socket_path
            while not Path(socket_path).exists():
                if self._shutdown_event.is_set():
                    return
                self.health.update_status(
                    "podman",
                    False,
                    f"Socket not found: {socket_path}",
                    required=False,
                )
                await asyncio.sleep(poll_s)

            try:
                await asyncio.to_thread(self._podman_client.connect)
            except Exception:
                self.health.update_status("podman", False, "Socket unreachable")

            retry_s = RETRY_DELAY_SECONDS
            while not self._shutdown_event.is_set():
                is_alive = await asyncio.to_thread(self._podman_client.ping)
                failed = self._podman_client.ping_failures
                if not is_alive:
                    details = "Socket unreachable"
                elif failed:
                    details = f"Connected; {failed} ping(s) failed in a row"
                else:
                    details = "Connected"
                self.health.update_status("podman", is_alive, details)
                if (
                    self._podman_was_connected is not None
                    and is_alive != self._podman_was_connected
                ):
                    if is_alive:
                        log.info("controller.podman_reconnected")
                    else:
                        log.warning("controller.podman_disconnected")
                elif self._podman_was_connected is None:
                    if is_alive:
                        log.info("controller.podman_connected")
                    else:
                        log.warning("controller.podman_unreachable")
                self._podman_was_connected = is_alive

                if is_alive:
                    try:
                        containers = await asyncio.to_thread(
                            self._podman_client.list_managed_containers_or_raise,
                        )
                        details = f"{len(containers)} managed containers"
                    except PodmanUnavailableError:
                        details = "unknown: the listing failed"
                    self.health.update_status("containers", True, details)
                    retry_s = RETRY_DELAY_SECONDS
                    delay_s = poll_s
                else:
                    delay_s = min(retry_s, poll_s)
                    retry_s = min(retry_s * 2, poll_s)
                await asyncio.sleep(delay_s)

    _ControllerService.__name__ = "ControllerService"
    _ControllerService.__qualname__ = "ControllerService"
    _CONTAINER_SERVICE_CLS = _ControllerService
    globals()["ControllerService"] = _ControllerService
    return _ControllerService


def __getattr__(name: str) -> Any:
    """Lazily expose ``ControllerService`` for container-mode callers and tests."""
    if name == "ControllerService":
        return _get_container_service_cls()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def main() -> None:
    """Start the Controller in ``native`` or ``container`` (default) mode."""
    cfg = ControllerSettings()
    if cfg.CONTROLLER_MODE == "native":
        from silvasonic.controller.native_service import NativeControllerService

        NativeControllerService(cfg=cfg).start()
        return
    _get_container_service_cls()().start()


if __name__ == "__main__":
    main()
