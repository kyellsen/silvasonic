"""The two listeners of the fleet server (ADR-0047 §2.3).

*   **Public** (``HOST``:``PORT``, every address by default): what a station
    and an outside monitor call, ``POST /api/v1/reports``, ``GET /api/v1/info``
    and ``GET /api/v1/health``.  Any other path answers ``404``.
*   **Admin** (``ADMIN_HOST``:``ADMIN_PORT``, loopback by default): the whole
    contract, the station list, deleting a station and station tokens
    included.  It asks nobody for a password, so it listens where only the
    operator reaches it: on loopback behind a proxy that asks for a login, or
    on a private address such as the machine's tailnet address.

A route the public listener does not mount does not exist there.  A proxy
that forwards everything to the public port therefore exposes reports,
info and health, and nothing that reads or changes the fleet.

Both are Uvicorn servers in one event loop over one
:class:`~silvasonic.fleet.app.FleetServer`, so they share the database,
the clock and the watch.  When one ends, the other is asked to end too.
"""

import asyncio
import contextlib
from collections.abc import Generator
from typing import Any

import uvicorn
from fastapi import FastAPI
from silvasonic.fleet.app import FleetServer, admin_app, public_app


class _Server(uvicorn.Server):
    """A Uvicorn server that leaves the signals to whoever runs the listeners.

    Uvicorn replaces the process's signal handlers while it serves; two of
    them in one loop would each take the signal from the other.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        """Install nothing: :meth:`Listeners.stop` ends both servers."""
        yield


#: Connections the public listener serves at once; more get ``503`` (review P1).
#: A station reports once a minute; the limit bounds what slow clients hold.
PUBLIC_CONCURRENCY = 64

#: Bytes of a request line and headers the public listener takes; more get
#: ``400`` and a closed connection.  The public listener parses with h11,
#: which bounds them: httptools, Uvicorn's default, does not, and one client
#: without a token filled the memory with a single endless header (review
#: of 2026-12-06, S1).  A station's request has well under 1 KiB.
PUBLIC_MAX_HEADER_BYTES = 16 * 1024


def _server(
    app: FastAPI,
    host: str,
    port: int,
    forwarded_allow_ips: str,
    *,
    public: bool = False,
    access_log: bool = False,
) -> _Server:
    bounded: dict[str, Any] = (
        {
            "limit_concurrency": PUBLIC_CONCURRENCY,
            "http": "h11",
            "h11_max_incomplete_event_size": PUBLIC_MAX_HEADER_BYTES,
        }
        if public
        else {}
    )
    return _Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            **bounded,
            # The FleetServer's watch runs once for both, in Listeners.serve().
            lifespan="off",
            # The Fleet API has no WebSocket route.
            ws="none",
            log_level="info",
            access_log=access_log,
            # The server stores no sender address; when access_log is switched
            # on for troubleshooting, the proxy's header makes Uvicorn's access
            # log name the client instead of the proxy (trusted proxy only).
            proxy_headers=True,
            forwarded_allow_ips=forwarded_allow_ips,
        )
    )


class Listeners:
    """The public and the admin listener over one fleet server."""

    def __init__(self, server: FleetServer) -> None:
        """Prepare both listeners; :meth:`serve` opens them."""
        settings = server.settings
        self._fleet = server
        trusted = settings.FORWARDED_ALLOW_IPS
        self.public = _server(
            public_app(server),
            settings.HOST,
            settings.PORT,
            trusted,
            public=True,
            access_log=settings.ACCESS_LOG,
        )
        self.admin = _server(
            admin_app(server),
            settings.ADMIN_HOST,
            settings.ADMIN_PORT,
            trusted,
            access_log=settings.ACCESS_LOG,
        )

    async def serve(self) -> None:
        """Serve on both until :meth:`stop` is called or one of them ends.

        A listener that cannot bind its address ends the process, as Uvicorn
        does on its own: a server that answers stations and cannot be read,
        or the reverse, is not started half.
        """
        async with self._fleet.running():
            tasks = [
                asyncio.create_task(listener.serve(), name=f"fleet-{name}")
                for name, listener in (("public", self.public), ("admin", self.admin))
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                self.stop()
                await asyncio.gather(*tasks)

    def stop(self) -> None:
        """Ask both listeners to finish their requests and close."""
        self.public.should_exit = True
        self.admin.should_exit = True

    @property
    def started(self) -> bool:
        """Whether both listeners accept connections."""
        return self.public.started and self.admin.started

    @staticmethod
    def address(listener: uvicorn.Server) -> tuple[str, int]:
        """The address and port a started listener is bound to."""
        host, port = listener.servers[0].sockets[0].getsockname()[:2]
        return str(host), int(port)
