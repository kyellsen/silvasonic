"""Meta: ``GET /info`` and ``GET /health``."""

from fastapi import APIRouter
from silvasonic.api.deps import Session, Settings
from silvasonic.core import __version__
from silvasonic.core.database.models import Module, User
from silvasonic.core.schemas import api as v1
from sqlalchemy import func, select

router = APIRouter(tags=["Meta"])


@router.get("/info", response_model=v1.Info)
async def get_info(session: Session, settings: Settings) -> v1.Info:
    """What this station speaks and whether it still needs initial setup (ADR-0034).

    ``capabilities`` lists the station's modules (``modules`` table).
    ``setup_required`` is ``true`` until ``POST /setup`` creates the first
    administrator account.  ``writes_enabled`` is ``SILVASONIC_API_WRITES_ENABLED``
    (``silvasonic.api.writes``).
    """
    modules = (await session.execute(select(Module.id).order_by(Module.id))).scalars().all()
    user_count = (await session.execute(select(func.count()).select_from(User))).scalar_one()
    return v1.Info(
        api_version=v1.API_VERSION,
        software_version=__version__,
        setup_required=(user_count == 0),
        auth_methods=["password"],
        capabilities=list(modules),
        writes_enabled=settings.API_WRITES_ENABLED,
    )


@router.get("/health", response_model=v1.Health)
async def get_health() -> v1.Health:
    """``200`` while the API process serves requests; nothing about recording."""
    return v1.Health()
