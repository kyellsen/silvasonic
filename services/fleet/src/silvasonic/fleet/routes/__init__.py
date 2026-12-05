"""The routes of ``/api/v1``, one module per tag of the contract."""

from fastapi import APIRouter
from silvasonic.fleet.deps import API_PREFIX
from silvasonic.fleet.routes import alerts, meta, reports, stations, tokens

router = APIRouter(prefix=API_PREFIX)
for _module in (meta, reports, stations, alerts, tokens):
    router.include_router(_module.router)
