"""The routes of ``/api/v1``, one module per tag of the contract."""

from fastapi import APIRouter
from silvasonic.api.deps import API_PREFIX
from silvasonic.api.routes import (
    alerts,
    detections,
    logs,
    meta,
    microphones,
    modules,
    recordings,
    species,
    station,
    stats,
    storage,
    sync,
)

router = APIRouter(prefix=API_PREFIX)
for _module in (
    meta,
    station,
    microphones,
    recordings,
    detections,
    species,
    stats,
    storage,
    sync,
    modules,
    alerts,
    logs,
):
    router.include_router(_module.router)
