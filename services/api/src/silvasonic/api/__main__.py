"""Entry point: ``python -m silvasonic.api`` serves the Station API with Uvicorn."""

import socket
from collections.abc import Callable

import uvicorn
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings

#: Seconds Uvicorn waits for open responses on SIGTERM before it cancels them.
#: Log streams end before that wait begins (``StationServer``); this bounds
#: every other response, such as a slow download.
GRACEFUL_SHUTDOWN_S = 5


class StationServer(uvicorn.Server):
    """Uvicorn's server, which ends the open log streams before it drains.

    On SIGTERM Uvicorn stops accepting, then waits for every open response
    to finish, and only then runs the lifespan's shutdown.  A Server-Sent
    Events stream never finishes by itself, so the streams are ended first.
    """

    def __init__(self, config: uvicorn.Config, before_shutdown: Callable[[], None]) -> None:
        """Serve ``config``; call ``before_shutdown`` when the shutdown begins."""
        super().__init__(config)
        self._before_shutdown = before_shutdown

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """End the log streams, then shut down as Uvicorn does."""
        self._before_shutdown()
        await super().shutdown(sockets)


def main() -> None:
    """Serve the API on ``SILVASONIC_API_PORT`` until SIGTERM."""
    settings = ApiSettings()
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host="0.0.0.0",  # inside the container; compose binds the host side
        port=settings.API_PORT,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
    )
    StationServer(config, before_shutdown=app.state.log_hub.end_streams).run()


if __name__ == "__main__":
    main()
