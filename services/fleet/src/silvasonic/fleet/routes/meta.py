"""Meta: ``GET /info`` and ``GET /health``."""

from fastapi import APIRouter, Request
from silvasonic.apikit.problems import ApiError
from silvasonic.core import __version__
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import FLEET_API_VERSION
from silvasonic.fleet.deps import Session
from sqlalchemy import text

router = APIRouter(tags=["Meta"])

#: The capability by which the Console knows it faces a fleet server.
FLEET_CAPABILITY = "fleet"


@router.get("/info", response_model=v1.Info)
async def get_info(request: Request) -> v1.Info:
    """What this server speaks.

    On the public listener, internal software version and write capability are
    withheld to keep the public surface minimal.  On the admin listener, full
    metadata is returned.
    """
    is_public = bool(getattr(request.app.state, "public", False))
    return v1.Info(
        api_version=FLEET_API_VERSION,
        software_version="" if is_public else __version__,
        setup_required=False,
        auth_methods=[],
        capabilities=[FLEET_CAPABILITY],
        writes_enabled=not is_public,
    )


@router.get("/health", response_model=v1.Health)
async def get_health(request: Request, session: Session) -> v1.Health:
    """``200`` while the server can accept reports, judge silence and tell it.

    On the admin listener, ``503`` carries the specific problem code
    (``watch_stalled`` or ``messages_undelivered``).  On the public listener,
    internal failure details are stripped and ``503`` answers with a generic
    ``service_unavailable`` problem document.
    """
    await session.execute(text("SELECT 1"))
    watch = request.app.state.watch
    is_public = bool(getattr(request.app.state, "public", False))
    if is_public:
        if watch.stalled() or watch.undelivered():
            raise ApiError(503, "service_unavailable", "The fleet server is unhealthy.")
        return v1.Health()
    if watch.stalled():
        raise ApiError(503, "watch_stalled", "The server no longer judges its stations.")
    if watch.undelivered():
        raise ApiError(
            503, "messages_undelivered", "Alarms are raised, but no channel takes their messages."
        )
    return v1.Health()
