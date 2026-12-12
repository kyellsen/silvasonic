"""Entry point: ``python -m silvasonic.api`` serves the Station API with Uvicorn."""

import json
import logging
import os
import socket
import sys
from collections.abc import Callable
from datetime import UTC, datetime

import uvicorn
from pydantic import ValidationError
from silvasonic.api.app import SERVICE_NAME, create_app, notify_ready
from silvasonic.api.settings import ApiSettings
from silvasonic.core import sd_notify
from silvasonic.core.logging import configure_logging

#: Exit status when the server never started (lifespan or bind failed), as
#: ``uvicorn.run`` exits.
STARTUP_FAILURE = 3

#: Seconds Uvicorn waits on SIGTERM for open responses before it cancels them.
#: Below Podman's stop timeout of 10 s (compose sets none for ``api``), so the
#: lifespan's shutdown still runs before SIGKILL.  A download cut at this
#: point is asked for again with ``Range``; a write still open rolls back.
GRACEFUL_SHUTDOWN_S = 7

#: Podman's default stop timeout: SIGKILL follows SIGTERM after this.
PODMAN_STOP_TIMEOUT_S = 10


def configure_uvicorn_logging() -> None:
    """Route stdlib ``uvicorn`` loggers through structlog's formatter (ADR-0042 §2.4).

    Called before ``uvicorn.Server.run()`` so every startup and shutdown message
    from ``uvicorn`` / ``uvicorn.error`` / ``uvicorn.asgi`` emits valid JSON
    when ``SILVASONIC_DEVELOPMENT_MODE=false``, while ``uvicorn.access`` stays
    disabled.
    """
    configure_logging(SERVICE_NAME)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.asgi"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
        uv_logger.setLevel(logging.INFO)
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = False


class StationServer(uvicorn.Server):
    """Uvicorn's server with ``sd_notify`` readiness/stopping and SSE stream ending.

    On SIGTERM Uvicorn stops accepting, then waits for every open response
    to finish, and only then runs the lifespan's shutdown.  A Server-Sent
    Events stream never finishes by itself, so the streams are ended first;
    every other response, such as a download or a streamed export, has
    ``GRACEFUL_SHUTDOWN_S`` to finish before Uvicorn cancels it.
    """

    def __init__(
        self,
        config: uvicorn.Config,
        before_shutdown: Callable[[], None],
        *,
        on_started: Callable[[], None] | None = None,
        on_stopping: Callable[[], None] | None = None,
    ) -> None:
        """Serve ``config``; invoke lifecycle hooks on startup and shutdown."""
        super().__init__(config)
        self._before_shutdown = before_shutdown
        self._on_started = on_started
        self._on_stopping = on_stopping

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Start lifespan and bind listening sockets, then announce readiness."""
        await super().startup(sockets=sockets)
        if self.started and self._on_started is not None:
            self._on_started()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Signal stopping, end the log streams, then shut down as Uvicorn does."""
        if self._on_stopping is not None:
            self._on_stopping()
        self._before_shutdown()
        await super().shutdown(sockets)


def _is_dev_mode() -> bool:
    """Mirror ``silvasonic.core.logging``'s ``SILVASONIC_DEVELOPMENT_MODE`` check."""
    return os.environ.get("SILVASONIC_DEVELOPMENT_MODE", "True").lower() in ("true", "1", "yes")


def _settings_error_fields(exc: ValidationError) -> list[dict[str, str]]:
    """Extract failing ``SILVASONIC_*`` field names and messages without setting values."""
    items: list[dict[str, str]] = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(part) for part in err.get("loc", ()))
        field = f"SILVASONIC_{loc}" if loc and not loc.startswith("SILVASONIC_") else loc
        msg = str(err.get("msg", "invalid value")).removeprefix("Value error, ")
        items.append({"field": field or "SILVASONIC_SETTINGS", "message": msg})
    return items or [{"field": "SILVASONIC_SETTINGS", "message": "invalid configuration"}]


def _format_settings_error(errors: list[dict[str, str]]) -> str:
    """Format startup configuration errors in dev mode without echoing setting values."""
    parts: list[str] = []
    for item in errors:
        field = item["field"]
        msg = item["message"]
        if field and field not in msg:
            parts.append(f"{field}: {msg}")
        else:
            parts.append(msg)
    return "; ".join(parts)


def _emit_settings_error(exc: ValidationError) -> None:
    """Report a startup configuration failure on stderr (pure JSON when dev mode is off)."""
    errors = _settings_error_fields(exc)
    if _is_dev_mode():
        print(f"Invalid API configuration: {_format_settings_error(errors)}", file=sys.stderr)
        return
    payload = {
        "event": "api.invalid_configuration",
        "level": "error",
        "logger": "silvasonic.api",
        "service": SERVICE_NAME,
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "errors": errors,
    }
    print(json.dumps(payload), file=sys.stderr)


def main() -> None:
    """Serve the API on ``SILVASONIC_API_HOST:SILVASONIC_API_PORT`` until SIGTERM."""
    try:
        settings = ApiSettings()
    except ValidationError as exc:
        _emit_settings_error(exc)
        sys.exit(STARTUP_FAILURE)
    configure_uvicorn_logging()
    app = create_app(settings)
    app.state.defer_sd_notify_ready = True

    def _on_stopping() -> None:
        app.state._sd_notify_stopping_sent = True
        sd_notify.stopping()

    config = uvicorn.Config(
        app,
        host=settings.API_HOST,
        port=settings.API_PORT,
        log_config=None,
        access_log=False,
        log_level="info",
        # Trusted-proxy resolution lives in silvasonic.api.auth.middleware
        # (SILVASONIC_API_TRUSTED_PROXIES), so Uvicorn preserves the direct TCP
        # peer and transport scheme instead of rewriting them unconditionally.
        proxy_headers=False,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
    )
    server = StationServer(
        config,
        before_shutdown=app.state.log_hub.end_streams,
        on_started=notify_ready,
        on_stopping=_on_stopping,
    )
    server.run()
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
