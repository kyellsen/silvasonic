"""Meta: ``GET /info`` and ``GET /health``."""

from fastapi import APIRouter
from silvasonic.api.deps import Session, Settings
from silvasonic.core import __version__
from silvasonic.core.database.models import Module
from silvasonic.core.schemas import api as v1
from sqlalchemy import select

router = APIRouter(tags=["Meta"])


@router.get("/info", response_model=v1.Info)
async def get_info(session: Session, settings: Settings) -> v1.Info:
    """What this station speaks.

    ``capabilities`` lists the station's modules (``modules`` table).
    ``POST /setup`` and ``/auth/*`` are served, but sign-in enforcement and
    the Gateway handover are not active yet (ADR-0034), so ``auth_methods``
    stays empty and ``setup_required`` stays ``false`` until the enforcement
    package flips them.
    ``writes_enabled`` is ``SILVASONIC_API_WRITES_ENABLED``
    (``silvasonic.api.writes``).
    """
    modules = (await session.execute(select(Module.id).order_by(Module.id))).scalars().all()
    return v1.Info(
        api_version=v1.API_VERSION,
        software_version=__version__,
        setup_required=False,
        auth_methods=[],
        capabilities=list(modules),
        writes_enabled=settings.API_WRITES_ENABLED,
    )


@router.get("/health", response_model=v1.Health)
async def get_health() -> v1.Health:
    """``200`` while the API process serves requests; nothing about recording."""
    return v1.Health()
