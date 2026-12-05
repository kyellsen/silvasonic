"""The routes of ``/api/v1``, one module per tag of the contract.

``public_router`` holds what a station and an outside monitor call;
``admin_router`` holds the whole contract.  Each listener mounts one of them
(:mod:`silvasonic.fleet.app`).
"""

from fastapi import APIRouter
from silvasonic.fleet.deps import API_PREFIX
from silvasonic.fleet.routes import alerts, meta, reports, stations, tokens

#: ``POST /reports``, ``GET /info`` and ``GET /health``: the public listener.
public_router = APIRouter(prefix=API_PREFIX)
for _module in (meta, reports):
    public_router.include_router(_module.router)

#: Every route: the listener for reading and administration.
admin_router = APIRouter(prefix=API_PREFIX)
for _module in (meta, reports, stations, alerts, tokens):
    admin_router.include_router(_module.router)
