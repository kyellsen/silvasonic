"""The Console's static build, served by the listener for reading and administration.

The image carries the build of ``web/`` under ``/srv/console``
(``services/fleet/Containerfile``); :func:`silvasonic.fleet.app.admin_app`
serves it when the directory holds an ``index.html``.  It answers only what
no route takes, neither fully nor by its path alone: so an unknown path
under ``/api`` stays a problem document, a wrong method on a route stays
``405``, and the public listener serves none of it.

A page address gets ``index.html``: the app's router resolves the path in
the browser.  Files under ``/_app/immutable/`` carry a content hash in their
name and are kept by the browser for a year; everything else, ``index.html``
above all, is asked for again, so a new build shows at once.  This is the
Gateway's rule for the Station app (``services/gateway/Caddyfile``).
"""

from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

#: The page every address of the app is answered with.
INDEX = "index.html"

#: Build files whose name changes with their content.
IMMUTABLE_PREFIX = "_app/immutable/"

#: Kept a year: a new build brings new names.
IMMUTABLE = "public, max-age=31536000, immutable"

#: Asked for again every time.
MUTABLE = "no-cache"

#: The API's paths, never the app's, versioned or not.
API_ROOT = "/api"

#: The container's liveness probe (:func:`silvasonic.fleet.app.healthy`).
HEALTHY = "/healthy"


def has_build(directory: Path) -> bool:
    """Whether ``directory`` holds a build of the app."""
    return (directory / INDEX).is_file()


def is_app_path(path: str) -> bool:
    """Whether ``path`` may be answered by the app: anything but ``/api`` and ``/healthy``."""
    return path not in (API_ROOT, HEALTHY) and not path.startswith(API_ROOT + "/")


class Console(StaticFiles):
    """The app's files, with ``index.html`` for every page address.

    Installed as the router's default, it sees only requests that no route
    took; one it does not serve goes on to ``fallback``, the router's own
    ``404``.
    """

    def __init__(self, directory: Path, fallback: ASGIApp) -> None:
        """Serve ``directory``, a build of ``web/``; pass the rest to ``fallback``."""
        super().__init__(directory=directory)
        self.fallback = fallback

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve an app path; hand anything else to ``fallback``."""
        if scope["type"] != "http" or not is_app_path(scope["path"]):
            await self.fallback(scope, receive, send)
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope: Scope) -> Response:
        """The file at ``path``, or ``index.html`` for a page; with its caching rule."""
        try:
            response = await super().get_response(path, scope)
        except HTTPException as error:
            # A missing build file stays a 404: index.html in its place would
            # be run as a script or a style sheet.
            if error.status_code != 404 or path.startswith("_app/"):
                raise
            response = await super().get_response(INDEX, scope)
            path = INDEX
        immutable = path.startswith(IMMUTABLE_PREFIX) and response.status_code < 400
        response.headers["Cache-Control"] = IMMUTABLE if immutable else MUTABLE
        return response
