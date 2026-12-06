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
async def get_info() -> v1.Info:
    """What this server speaks.

    People are authenticated by the reverse proxy in front of the server
    until ADR-0034 is implemented, so ``auth_methods`` is empty.  Deleting
    a station and the station tokens are always open on the listener for
    reading and administration, so ``writes_enabled`` is ``true``.
    """
    return v1.Info(
        api_version=FLEET_API_VERSION,
        software_version=__version__,
        setup_required=False,
        auth_methods=[],
        capabilities=[FLEET_CAPABILITY],
        writes_enabled=True,
    )


@router.get("/health", response_model=v1.Health)
async def get_health(request: Request, session: Session) -> v1.Health:
    """``200`` while the server can accept reports, judge silence and tell it.

    A database that cannot be read answers ``503`` through the problem
    handler, and so does a watch that has stopped passing: either way no
    alarm would be raised, which is what an outside monitor waits for.  A
    message that no channel has taken for a quarter of an hour answers
    ``503`` too: the alarm is raised, but it does not reach anyone.
    """
    await session.execute(text("SELECT 1"))
    watch = request.app.state.watch
    if watch.stalled():
        raise ApiError(503, "watch_stalled", "The server no longer judges its stations.")
    if watch.undelivered():
        raise ApiError(
            503, "messages_undelivered", "Alarms are raised, but no channel takes their messages."
        )
    return v1.Health()
