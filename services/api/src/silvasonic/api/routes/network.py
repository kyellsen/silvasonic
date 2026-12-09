"""Network: the uplink, the Wi-Fi radio and the known Wi-Fi networks (ADR-0048).

The API does not touch the network itself: every operation is one request
to the network helper (``silvasonic.api.network_helper``), and without the
helper every one answers ``503 network_unavailable``.  The API's own checks
come first: a write answers ``403 writes_disabled`` while writes are off,
before the body is validated and before the helper is asked.  A body that is
not JSON at all is refused earlier still, ``422``: FastAPI reads the body
before it resolves the route's dependencies.

The helper decides whether a change cuts the station's only uplink
(ADR-0048 §2.2): ``confirm`` passes through to it, and it refuses with
``last_uplink`` (``409``) without.  ``connect`` and a new password for the
network carrying the uplink answer ``202`` with the trial as it starts; the
outcome arrives through ``GET /network`` as ``last_trial``.

A password goes from the body to the socket as a ``SecretStr``; no answer,
problem or log line of these routes contains it, and the request log leaves
out request bodies.

Every change the helper accepted logs one ``api.write`` line (ADR-0048
§2.3): the resource, the operation, the network's id (and the new profile's
id where one arises), the names of the changed fields, ``password: set`` or
``removed`` for a password, never its value, and ``confirm``.  Old values are
the helper's to know; the line has none.
"""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Query, Response, status
from silvasonic.api.auth import require_role
from silvasonic.api.deps import Helper
from silvasonic.api.writes import get_writers
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas import network

log = structlog.get_logger()

router = APIRouter(tags=["Network"])

#: A write: the API's switch first, then the helper.
WRITE = [Depends(get_writers)]

Confirm = Annotated[
    bool,
    Query(description="`true` to go ahead with a change that cuts the station's only uplink"),
]


def _password_change(change: network.KnownWifiNetworkUpdate) -> dict[str, str]:
    """``password: set`` or ``removed`` when the change names a password; never the value."""
    if "password" not in change.model_fields_set:
        return {}
    return {"password": "removed" if change.password is None else "set"}


def _audit(resource: str, op: str, identifier: str, fields: Iterable[str], **details: Any) -> None:
    """Log one change the network helper accepted."""
    log.info(
        "api.write",
        resource=resource,
        op=op,
        id=identifier,
        fields=sorted(fields),
        at=datetime.now(UTC).isoformat(),
        **details,
    )


@router.get(
    "/network", response_model=network.NetworkStatus, dependencies=[Depends(require_role("viewer"))]
)
async def get_network_status(helper: Helper) -> network.NetworkStatus:
    """The uplink, the Wi-Fi radio and the latest trial of a network."""
    return await helper.status()


@router.patch(
    "/network/wifi",
    response_model=network.WifiRadio,
    dependencies=[Depends(require_role("admin")), *WRITE],
)
async def update_wifi(
    update: network.WifiUpdate, helper: Helper, confirm: Confirm = False
) -> network.WifiRadio:
    """Switch the Wi-Fi radio or set its country."""
    changes = {name: getattr(update, name) for name in update.model_fields_set}
    radio = await helper.update_wifi(network.UpdateWifiArgs(**changes, confirm=confirm))
    _audit("wifi", "update_wifi", "radio", changes, confirm=confirm, **changes)
    return radio


@router.get(
    "/network/wifi/scan",
    response_model=v1.Page[network.VisibleWifiNetwork],
    dependencies=[Depends(require_role("admin"))],
)
async def scan_wifi_networks(helper: Helper) -> v1.Page[network.VisibleWifiNetwork]:
    """The Wi-Fi networks in reach."""
    scan = await helper.scan()
    return v1.Page[network.VisibleWifiNetwork](items=scan.items, next_cursor=None)


@router.get(
    "/network/wifi/networks",
    response_model=v1.Page[network.KnownWifiNetwork],
    dependencies=[Depends(require_role("viewer"))],
)
async def list_known_wifi_networks(helper: Helper) -> v1.Page[network.KnownWifiNetwork]:
    """The Wi-Fi networks the station joins when in reach."""
    known = await helper.list_networks()
    return v1.Page[network.KnownWifiNetwork](items=known.items, next_cursor=None)


@router.post(
    "/network/wifi/networks",
    response_model=network.KnownWifiNetwork,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_role("admin")), *WRITE],
)
async def add_known_wifi_network(
    create: network.KnownWifiNetworkCreate, helper: Helper
) -> network.KnownWifiNetwork:
    """Remember a Wi-Fi network."""
    args = network.AddNetworkArgs(
        ssid=create.ssid,
        password=create.password,
        hidden=create.hidden,
        priority=create.priority,
    )
    stored = await helper.add_network(args)
    _audit(
        "wifi_network",
        "add_network",
        stored.id,
        create.model_fields_set,
        ssid=stored.ssid,
        **({"password": "set"} if create.password is not None else {}),
    )
    return stored


@router.patch(
    "/network/wifi/networks/{network_id}",
    response_model=network.KnownWifiNetwork | network.WifiTrial,
    dependencies=[Depends(require_role("admin")), *WRITE],
)
async def update_known_wifi_network(
    network_id: str,
    update: network.KnownWifiNetworkUpdate,
    response: Response,
    helper: Helper,
) -> network.KnownWifiNetwork | network.WifiTrial:
    """Change a known network; a new password for the active one is a trial (``202``)."""
    changes = {name: getattr(update, name) for name in update.model_fields_set}
    updated = await helper.update_network(
        network.UpdateNetworkArgs(network_id=network_id, **changes)
    )
    _audit(
        "wifi_network",
        "update_network",
        network_id,
        changes,
        **_password_change(update),
        **({"trial_network_id": updated.trial.network_id} if updated.trial else {}),
    )
    if updated.trial is not None:
        response.status_code = status.HTTP_202_ACCEPTED
        return updated.trial
    if updated.network is None:  # NetworkUpdated holds one of both
        raise AssertionError("an update answers either network or trial")
    return updated.network


@router.delete(
    "/network/wifi/networks/{network_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_role("admin")), *WRITE],
)
async def delete_known_wifi_network(
    network_id: str, helper: Helper, confirm: Confirm = False
) -> Response:
    """Forget a known network."""
    await helper.remove_network(network.RemoveNetworkArgs(network_id=network_id, confirm=confirm))
    _audit("wifi_network", "remove_network", network_id, (), confirm=confirm)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/network/wifi/networks/{network_id}/connect",
    response_model=network.WifiTrial,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_role("admin")), *WRITE],
)
async def connect_known_wifi_network(network_id: str, helper: Helper) -> network.WifiTrial:
    """Try a known network now; the answer is the trial as it starts."""
    trial = await helper.connect(network_id)
    _audit("wifi_network", "connect", network_id, ())
    return trial
