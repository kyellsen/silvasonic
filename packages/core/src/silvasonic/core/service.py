r"""SilvaService — Unified service base class (ADR-0019).

Every Silvasonic **background worker** inherits from ``SilvaService`` to get
the full managed lifecycle.  HTTP services (Web-Interface) use
:class:`~silvasonic.core.service_context.ServiceContext` directly via a
FastAPI ``lifespan`` — they do **not** subclass ``SilvaService``.

Both share the same infrastructure via ``ServiceContext``:

*   Structured logging (``structlog``)
*   Health monitoring (HTTP ``/healthy`` endpoint)
*   Liveness watchdog — ``health.touch()`` keeps the HTTP probe alive
*   Heartbeat publishing (Redis Pub/Sub ``silvasonic:status``)
*   Per-process resource monitoring (``psutil``)
*   Graceful shutdown (SIGTERM / SIGINT) with **immediate task cancellation**
*   Dying-gasp error heartbeat — last Redis publish on unexpected crash
*   Optional DB config loading via ``load_config()`` hook

Usage::

    class RecorderService(SilvaService):
        service_name = \"recorder\"
        service_port = 9500

        async def load_config(self) -> None:
            # Optional: read sections from the settings table
            async with get_session() as session:
                ...

        async def run(self) -> None:
            self.health.update_status(
                HealthComponent.RECORDER, True, state=ComponentHealthState.RUNNING
            )
            while not self._shutdown_event.is_set():
                self.health.touch()   # keep watchdog happy
                await asyncio.sleep(1)

    if __name__ == \"__main__\":
        RecorderService().start()
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from pathlib import Path
from typing import Any

import structlog
from silvasonic.core.health import HealthMonitor
from silvasonic.core.heartbeat import DEFAULT_HEARTBEAT_INTERVAL_S
from silvasonic.core.schemas.status import ComponentHealthState, HealthComponent
from silvasonic.core.service_context import _UNSET, ServiceContext, _UnsetType

logger = structlog.get_logger()

#: How often a held service touches the liveness watchdog, in seconds; well
#: inside its 60 s timeout.
HOLD_TOUCH_INTERVAL_S = 10.0


class SilvaService:
    """Base class for all Silvasonic **background worker** services.

    Delegates all infrastructure concerns (logging, health, heartbeat, Redis)
    to :class:`~silvasonic.core.service_context.ServiceContext`.

    Subclass this and implement :meth:`run` with your service logic.
    Call :meth:`start` to boot the full lifecycle.

    Class Attributes:
        service_name: Canonical name (e.g. ``recorder``, ``controller``).
        service_port: TCP port for the ``/healthy`` endpoint.

    Args:
        instance_id: Unique instance identifier; ``"default"`` names the service.
        workspace_path: Optional path for storage monitoring.
        redis_url: Redis connection URL.
        heartbeat_interval: Seconds between heartbeat publishes.
    """

    service_name: str = "unknown"
    service_port: int = 9000

    def __init__(
        self,
        instance_id: str = "default",
        workspace_path: str | Path | None = None,
        redis_url: str | _UnsetType | None = _UNSET,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL_S,
    ) -> None:
        """Initialize the service."""
        self._ctx = ServiceContext(
            service_name=self.service_name,
            service_port=self.service_port,
            instance_id=instance_id,
            workspace_path=workspace_path,
            redis_url=redis_url,
            heartbeat_interval=heartbeat_interval,
        )
        self._shutdown_event = asyncio.Event()
        # Stored in _main() after run() task is created; used for active cancel.
        self._run_task: asyncio.Task[None] | None = None

        # --- Snapshot Refresh (ADR-0031) ---
        # Subclasses declare which settings sections to monitor.
        # Services without settings sections (e.g. Recorder) leave this empty.
        self._config_sections: list[str] = []
        # Revision of each section as of the last successful load_config().
        self._config_revisions: dict[str, int] = {}
        # Error of the last failed refresh, so a repeat is not warned again.
        self._config_refresh_error: str | None = None

    # ------------------------------------------------------------------
    # Delegated properties — convenience access to shared infrastructure
    # ------------------------------------------------------------------

    @property
    def health(self) -> HealthMonitor:
        """The shared HealthMonitor instance."""
        return self._ctx.health

    # ------------------------------------------------------------------
    # Subclass API (override these)
    # ------------------------------------------------------------------

    async def run(self) -> None:
        r"""Override this with your service logic.

        This coroutine runs after all infrastructure (health server,
        heartbeat, logging) is initialized.  It should run until
        ``self._shutdown_event`` is set.

        Call ``self.health.touch()`` on each main-loop iteration to keep
        the liveness watchdog alive.

        Example::

            async def run(self) -> None:
                self.health.update_status(\"main\", True)
                while not self._shutdown_event.is_set():
                    self.health.touch()
                    await asyncio.sleep(1)
        """
        raise NotImplementedError("Subclasses must implement run()")

    async def hold_unhealthy(self, component: HealthComponent | str, details: str) -> None:
        """Report *component* unhealthy and wait for the shutdown signal.

        For a worker that cannot do its work at all, such as one whose model
        file is not the pinned one. Returning from :meth:`run` instead would
        end the process, and the Controller, which creates every worker
        container that is not running, would start it again within seconds,
        without end. The service stays up like one that refuses the
        database's schema version (ADR-0039): its health endpoint answers
        ``503`` with *details*, its heartbeats go on and report the error,
        and it keeps touching the liveness watchdog, so they also report
        ``live``; that does not make the Controller replace an analysis
        worker (``silvasonic.controller.reconciler.WORKER_SERVICES``), and the next
        start of the container, after an update for example, tries again.

        Args:
            component: Health component to report.
            details: Why the service cannot work; shown by the health endpoint.
        """
        logger.error("service_held_unhealthy", component=component, details=details)
        self.health.update_status(component, False, details, state=ComponentHealthState.FAILED)
        while not self._shutdown_event.is_set():
            self.health.touch()
            # Waits on the event itself, so a patched ``asyncio.sleep`` cannot make it spin
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._shutdown_event.wait(), HOLD_TOUCH_INTERVAL_S)

    def get_extra_meta(self) -> dict[str, Any]:
        """Override to add service-specific fields to heartbeat meta.

        Returns:
            Dict merged into ``meta`` alongside ``resources``.
        """
        return {}

    async def load_config(self) -> None:
        """Override to load service configuration from the database.

        Called once during ``_setup()``, before ``run()``.  The default
        implementation is a no-op — services that do not need DB-based
        configuration do not have to override this.

        Best-effort: if the database is unreachable, ``_setup()`` logs a
        warning and continues — the service starts with hardcoded defaults.
        """

    async def _refresh_config(self) -> None:
        """Check if config has changed, and re-run load_config() only if needed.

        Compares the ``revision`` of the relevant ``settings`` rows with
        the revisions of the last successful load.  A database trigger
        increments ``revision`` on every update, so a change is seen even
        when the wall clock (``updated_at``) jumped backwards.  Only calls
        ``load_config()`` when a revision differs or a section appeared
        or vanished.

        The cache moves forward only after ``load_config()`` succeeded, so
        a failed load (e.g. ``database is locked``) is retried on the next
        call instead of being skipped until restart.

        Called by workers at the top of each outer-loop iteration,
        *before* claiming the next work item (ADR-0031).  The revisions are
        read in a snapshot (:func:`~silvasonic.core.database.session.get_read_session`),
        so that the check of an idle worker waits for no writer and holds
        none up; ``load_config()`` runs after that read has ended.

        Best-effort: failures are logged and swallowed — the service
        continues with the previously loaded configuration.  A failure is
        retried on every call, so the same error is warned once and then
        logged at debug level until a refresh succeeds again.
        """
        if not self._config_sections:
            return

        try:
            from silvasonic.core.database.models.system import SettingsSection
            from silvasonic.core.database.session import get_read_session
            from sqlalchemy import select

            async with get_read_session() as session:
                stmt = select(SettingsSection.section, SettingsSection.revision).where(
                    SettingsSection.section.in_(self._config_sections)
                )
                result = await session.execute(stmt)
                revisions = {section: revision for section, revision in result.all()}

            if revisions != self._config_revisions:
                await self.load_config()
                self._config_revisions = revisions
                logger.info(
                    "config_refreshed",
                    service=self.service_name,
                    sections=list(revisions),
                )
        except Exception as exc:
            # A stored value load_config() rejects fails on every call, at
            # the worker's loop interval: warn once per distinct error.
            error = str(exc)
            if error != self._config_refresh_error:
                logger.warning("config_refresh_failed", error=error)
            else:
                logger.debug("config_refresh_failed", error=error)
            self._config_refresh_error = error
            return

        if self._config_refresh_error is not None:
            logger.info("config_refresh_recovered", service=self.service_name)
            self._config_refresh_error = None

    # ------------------------------------------------------------------
    # Internal lifecycle helpers
    # ------------------------------------------------------------------

    async def _setup(self) -> None:
        """Initialize all infrastructure via ServiceContext, then load config."""
        # Register meta provider before setup so the initial status file
        # written before sd_notify READY=1 already carries service metadata.
        self._ctx.set_meta_provider(self.get_extra_meta)
        await self._ctx.setup()

        # DB config loading — best-effort
        try:
            await self.load_config()
        except Exception as exc:
            logger.warning("load_config_failed", error=str(exc))

    async def _teardown(self) -> None:
        """Gracefully shut down all infrastructure via ServiceContext."""
        await self._ctx.teardown()

    async def _publish_dying_gasp(self, exc: Exception) -> None:
        """Publish a final error heartbeat before crashing (Fix #3).

        Best-effort — any failure here is silently swallowed so as not to
        mask the original exception.
        """
        await self._ctx.publish_dying_gasp(exc)

    def _handle_signal(self, sig: signal.Signals) -> None:
        """Handle SIGTERM/SIGINT for graceful shutdown (Fix #2).

        Sets the shutdown event AND actively cancels the running task so
        that any ``await asyncio.sleep(...)`` inside ``run()`` is
        interrupted immediately — instead of waiting for the sleep to
        expire before detecting the shutdown event.
        """
        logger.info("signal_received", signal=sig.name)
        self._shutdown_event.set()
        run_task = self._run_task
        if run_task is not None and not run_task.done():
            run_task.cancel()

    async def _main(self) -> None:
        """Full service lifecycle: setup → run → teardown."""
        # Register signal handlers
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._handle_signal, sig)

        await self._setup()

        # Wrap run() in a Task so _handle_signal can cancel it (Fix #2)
        run_task = asyncio.create_task(self.run())
        self._run_task = run_task

        try:
            await run_task
        except asyncio.CancelledError:
            # Expected on graceful shutdown — not an error.
            pass
        except Exception as exc:
            # Unexpected crash — publish a dying-gasp heartbeat (Fix #3)
            logger.error(
                "service_crashed",
                service=self.service_name,
                error=str(exc),
                exc_info=True,
            )
            await self._publish_dying_gasp(exc)
            raise
        finally:
            await self._teardown()

    def start(self) -> None:
        """Boot the service. Blocks until shutdown.

        This is the main entry point — call this from ``__main__``.
        """
        asyncio.run(self._main())  # pragma: no cover — blocking entry point
