"""Modules: ``GET /modules``, ``GET /modules/{module_id}`` and ``PATCH /modules/{module_id}``.

What a module is and where its state comes from: ``silvasonic.api.modules``.
Switching one is a write (``silvasonic.api.writes``): ``enabled`` and, only
when it changes, ``updated_at``; the Controller starts or stops the worker,
and ``state`` follows.  A module the API knows but the station has no row
for cannot run here (``409 module_unavailable``), and the upload is not
switched on without a target (``409 conflict``): nothing would ever be
uploaded, and the Janitor, which keeps unuploaded recordings, would delete
nothing until the disk reached its panic threshold.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from silvasonic.api.auth import require_role
from silvasonic.api.deps import Host, LiveStatus, Outcomes, Session, Settings
from silvasonic.api.modules import analyzer_activity, category_of, module_state
from silvasonic.api.routes.station import StationReading, read_station
from silvasonic.api.routes.sync import SYNC_MODULE, sync_settings
from silvasonic.api.station_status import (
    NO_HEARTBEAT,
    analyzer_components,
    processor_components,
)
from silvasonic.api.writes import Writers, audit, write
from silvasonic.apikit.problems import ApiError, not_found
from silvasonic.core.database.models import Module
from silvasonic.core.schemas import api as v1
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Modules"])


def views(
    modules: list[Module], reading: StationReading, heartbeats: LiveStatus, now: datetime
) -> list[v1.Module]:
    """Every module the API knows a category for, as the contract shows it."""
    known = [module for module in modules if category_of(module.id) is not None]
    workers = [module.id for module in known if module.id != SYNC_MODULE]
    switched_on = {module.id for module in known if module.enabled}
    facts = reading.facts
    components = {
        component.id: component
        for component in analyzer_components(
            workers,
            switched_on,
            heartbeats,
            now,
            location_known=not facts.location_missing,
        )
    }
    sync_component = next(
        c for c in processor_components(heartbeats, facts.sync.state, now) if c.id == "sync"
    )
    result: list[v1.Module] = []
    for module in known:
        if module.id == SYNC_MODULE:
            state, message = module_state(module, sync_component, NO_HEARTBEAT, now)
            activity = v1.ModuleActivity(
                pending_count=facts.sync.pending_count,
                last_activity_at=facts.sync.last_success_at,
            )
        else:
            state, message = module_state(module, components[module.id], NO_HEARTBEAT, now)
            beats = heartbeats.of_service(module.id)
            activity = analyzer_activity(
                beats[0].meta if beats else {},
                reading.analysis.pending_by_analyzer.get(module.id),
            )
        result.append(
            v1.Module(
                id=module.id,
                category=category_of(module.id) or "",
                available=True,
                enabled=module.enabled,
                state=state,
                message=message,
                activity=activity,
                updated_at=module.updated_at,
            )
        )
    return result


async def has_target(session: AsyncSession) -> bool:
    """Whether the ``sync`` settings name a remote to upload to."""
    return bool((await sync_settings(session)).remote_type)


@router.get(
    "/modules", response_model=v1.Page[v1.Module], dependencies=[Depends(require_role("viewer"))]
)
async def list_modules(
    session: Session,
    settings: Settings,
    heartbeats: LiveStatus,
    outcomes: Outcomes,
    host: Host,
) -> v1.Page[v1.Module]:
    """Every module this station can run, by id; one page."""
    now = datetime.now(UTC)
    reading = await read_station(session, settings, heartbeats, outcomes, host)
    modules = list((await session.execute(select(Module).order_by(Module.id))).scalars())
    return v1.Page[v1.Module](items=views(modules, reading, heartbeats, now), next_cursor=None)


@router.get(
    "/modules/{module_id}", response_model=v1.Module, dependencies=[Depends(require_role("viewer"))]
)
async def get_module(
    module_id: str,
    session: Session,
    settings: Settings,
    heartbeats: LiveStatus,
    outcomes: Outcomes,
    host: Host,
) -> v1.Module:
    """One module."""
    module = await session.get(Module, module_id)
    if module is None or category_of(module_id) is None:
        raise not_found("module", module_id)
    reading = await read_station(session, settings, heartbeats, outcomes, host)
    (view,) = views([module], reading, heartbeats, datetime.now(UTC))
    return view


@router.patch(
    "/modules/{module_id}",
    response_model=v1.Module,
    dependencies=[Depends(require_role("operator"))],
)
async def update_module(
    module_id: str,
    update: v1.ModuleUpdate,
    writers: Writers,
    session: Session,
    settings: Settings,
    heartbeats: LiveStatus,
    outcomes: Outcomes,
    host: Host,
) -> v1.Module:
    """Switch a module on or off; ``updated_at`` moves only when ``enabled`` changes."""
    if category_of(module_id) is None:
        raise not_found("module", module_id)
    now = datetime.now(UTC)
    async with write(writers) as writer:
        stored = await writer.get(Module, module_id)
        if stored is None:
            raise ApiError(
                409, "module_unavailable", f"This station cannot run the module {module_id}."
            )
        old = stored.enabled
        switching_on = update.enabled and not old
        if switching_on and module_id == SYNC_MODULE and not await has_target(writer):
            raise ApiError(
                409,
                "conflict",
                "Set an upload target before switching the upload on: without one "
                "nothing is uploaded, and no recording is deleted before the disk "
                "is nearly full.",
            )
        if old != update.enabled:
            stored.enabled = update.enabled
            stored.updated_at = now
    if old != update.enabled:
        audit("module", module_id, "enabled", old, update.enabled, now)
    # The read session has not read yet: its snapshot holds the change.
    module = await session.get(Module, module_id)
    if module is None:
        raise not_found("module", module_id)
    reading = await read_station(session, settings, heartbeats, outcomes, host)
    (view,) = views([module], reading, heartbeats, datetime.now(UTC))
    return view
