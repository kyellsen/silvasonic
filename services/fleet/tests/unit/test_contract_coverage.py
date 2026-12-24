"""Which operations of the fleet contract the server implements, pinned.

``docs/api/fleet-openapi.yaml`` defines the Fleet API.  These tests fail when
an operation is added to or removed from the server, or the contract changes
under it, until the lists below say so: the gap to the contract stays visible
and changes only on purpose.
"""

from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from silvasonic.core.schemas.fleet import FLEET_API_VERSION
from silvasonic.fleet.app import create_app
from silvasonic.fleet.csrf import SAFE_METHODS, TOKEN_REQUESTS
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.deps import API_PREFIX
from silvasonic.fleet.settings import FleetServerSettings

HTTP_METHODS = {"get", "put", "post", "delete", "patch"}

type Operation = tuple[str, str]  # (METHOD, path as the contract writes it)

#: The operations the server implements: every ``x-maturity: core`` one.
IMPLEMENTED: frozenset[Operation] = frozenset(
    {
        ("GET", "/info"),
        ("GET", "/health"),
        ("POST", "/reports"),
        ("GET", "/stations"),
        ("GET", "/stations/{station_id}"),
        ("DELETE", "/stations/{station_id}"),
        ("GET", "/stations/{station_id}/stats/detections/timeline"),
        ("GET", "/alerts"),
        ("GET", "/station-tokens"),
        ("POST", "/station-tokens"),
        ("DELETE", "/station-tokens/{token_id}"),
    }
)

#: ``x-maturity: core`` operations the server does not implement yet.
CORE_NOT_IMPLEMENTED: frozenset[Operation] = frozenset(
    {
        ("PUT", "/stations/{station_id}"),
        ("PATCH", "/stations/{station_id}"),
    }
)

#: ``x-maturity: planned`` operations: each answers ``404 module_unavailable``.
PLANNED: frozenset[Operation] = frozenset(
    {
        ("GET", "/stations/{station_id}/reports"),
        ("POST", "/alerts/{alert_id}/acknowledge"),
    }
)


@pytest.fixture(scope="module")
def fleet_contract(contract_documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return contract_documents["fleet-openapi.yaml"]


def _contract_operations(contract: dict[str, Any], maturity: str | None = None) -> set[Operation]:
    return {
        (method.upper(), path)
        for path, item in contract["paths"].items()
        for method, operation in item.items()
        if method in HTTP_METHODS and maturity in (None, operation.get("x-maturity"))
    }


def _server_operations(tmp_path: Path) -> set[Operation]:
    settings = FleetServerSettings(DB_PATH=tmp_path / "unused.db")
    engine = create_fleet_engine(settings.DB_PATH)
    app = create_app(settings, engine=engine, reader=engine)
    return {
        (method.upper(), path.removeprefix(API_PREFIX))
        for path, item in app.openapi()["paths"].items()
        if path.startswith(API_PREFIX + "/")
        for method in item
        if method in HTTP_METHODS
    }


@pytest.mark.unit
class TestContractCoverage:
    """The implemented slice of the contract, and the gap, are explicit."""

    def test_server_serves_exactly_the_pinned_operations(self, tmp_path: Path) -> None:
        """A new or removed route needs its line in IMPLEMENTED."""
        assert _server_operations(tmp_path) == IMPLEMENTED

    def test_every_implemented_operation_is_in_the_contract(
        self, fleet_contract: dict[str, Any]
    ) -> None:
        """The server invents no operation, method or path of its own."""
        assert set(IMPLEMENTED) - _contract_operations(fleet_contract) == set()

    def test_implemented_operations_are_core(self, fleet_contract: dict[str, Any]) -> None:
        """Stage 1 implements only operations of the first implementation."""
        assert set(IMPLEMENTED) <= _contract_operations(fleet_contract, "core")

    def test_core_gap_is_pinned(self, fleet_contract: dict[str, Any]) -> None:
        """The core operations still missing are exactly the listed ones."""
        gap = _contract_operations(fleet_contract, "core") - IMPLEMENTED
        assert gap == CORE_NOT_IMPLEMENTED

    def test_planned_operations_are_pinned(self, fleet_contract: dict[str, Any]) -> None:
        """A planned operation added to or removed from the contract is noticed."""
        assert _contract_operations(fleet_contract, "planned") == PLANNED
        assert not PLANNED & IMPLEMENTED

    def test_every_operation_has_a_maturity(self, fleet_contract: dict[str, Any]) -> None:
        """Core and planned together are the whole contract."""
        every = _contract_operations(fleet_contract)
        assert every == IMPLEMENTED | CORE_NOT_IMPLEMENTED | PLANNED

    def test_contract_version_matches_the_schemas(self, fleet_contract: dict[str, Any]) -> None:
        """The shapes in silvasonic.core.schemas.fleet name the contract version they follow."""
        assert fleet_contract["info"]["version"] == FLEET_API_VERSION


#: The contract's answer to a write that does not prove the Console sent it.
CSRF_REJECTED = {"$ref": "#/components/responses/CsrfRejected"}


def _server_writes(tmp_path: Path) -> set[Operation]:
    """Every route that changes something, the reserved ones included."""
    settings = FleetServerSettings(DB_PATH=tmp_path / "unused.db")
    engine = create_fleet_engine(settings.DB_PATH)
    app = create_app(settings, engine=engine, reader=engine)
    return {
        (method, route.path.removeprefix(API_PREFIX))
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith(API_PREFIX + "/")
        for method in set(route.methods or ()) - SAFE_METHODS
    }


@pytest.mark.unit
class TestTheCsrfRefusalIsDeclared:
    """The contract's 403 entries follow the CSRF check, which knows no routes."""

    def test_every_write_of_the_contract_declares_the_refusal_but_the_report(
        self, fleet_contract: dict[str, Any]
    ) -> None:
        writes = {
            (method, path)
            for method, path in _contract_operations(fleet_contract)
            if method not in SAFE_METHODS
        }
        declaring = {
            (method, path)
            for method, path in writes
            if fleet_contract["paths"][path][method.lower()]["responses"].get("403")
            == CSRF_REJECTED
        }
        exempt = {(method, path.removeprefix(API_PREFIX)) for method, path in TOKEN_REQUESTS}

        assert declaring == writes - exempt
        assert exempt <= writes, "the exemption names an operation of the contract"

    def test_every_write_route_of_the_server_is_in_the_contract_with_its_refusal(
        self, fleet_contract: dict[str, Any], tmp_path: Path
    ) -> None:
        """A write route added to the server and the contract gets its 403 entry, too.

        The catch-all of station resources answers ``module_unavailable`` and is
        no operation of the contract.
        """
        contract = _contract_operations(fleet_contract)
        for method, path in (_server_writes(tmp_path) & contract) - {("POST", "/reports")}:
            responses = fleet_contract["paths"][path][method.lower()]["responses"]
            assert responses.get("403") == CSRF_REJECTED, f"{method} {path}"
