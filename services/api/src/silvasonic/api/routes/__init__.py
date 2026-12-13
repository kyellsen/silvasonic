"""The routes of ``/api/v1``, one module per tag of the contract."""

from fastapi import APIRouter
from silvasonic.api.deps import API_PREFIX
from silvasonic.api.routes import (
    alerts,
    audit_log,
    auth,
    detections,
    environment,
    logs,
    meta,
    microphone_profiles,
    microphones,
    modules,
    network,
    recordings,
    settings,
    setup,
    species,
    station,
    stats,
    storage,
    sync,
    users,
)

router = APIRouter(prefix=API_PREFIX)
for _module in (
    meta,
    setup,
    auth,
    users,
    audit_log,
    station,
    microphones,
    microphone_profiles,
    recordings,
    detections,
    species,
    stats,
    storage,
    sync,
    modules,
    settings,
    network,
    alerts,
    logs,
    environment,
):
    router.include_router(_module.router)
