"""Declarative x-required-role & session_required policy verification (ADR-0034).

Verifies that every implemented Station API route enforces the exact
``x-required-role`` declared in ``docs/api/openapi.yaml`` and that sensitive
user/role/password/token-creation endpoints enforce ``session_required``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from silvasonic.api.app import create_app
from silvasonic.api.deps import API_PREFIX
from silvasonic.core.database.session import create_station_engine

CONTRACT = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

#: Operations that MUST reject personal API tokens (ADR-0034 §2).
SESSION_REQUIRED_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/auth/session"),
        ("PUT", "/auth/password"),
        ("POST", "/auth/tokens"),
        ("POST", "/users"),
        ("PATCH", "/users/{user_id}"),
        ("DELETE", "/users/{user_id}"),
    }
)


def _walk_dependencies(dependant: Dependant) -> list[Any]:
    found: list[Any] = []
    if dependant.call is not None:
        found.append(dependant.call)
    for child in dependant.dependencies:
        found.extend(_walk_dependencies(child))
    return found


def _iter_api_routes(
    routes: list[Any], prefix: str = "", inherited_deps: list[Any] | None = None
) -> list[tuple[str, APIRoute, list[Any]]]:
    found: list[tuple[str, APIRoute, list[Any]]] = []
    deps = list(inherited_deps or [])
    for route in routes:
        if isinstance(route, APIRoute):
            found.append((prefix + route.path, route, deps))
        elif hasattr(route, "original_router"):
            ctx = getattr(route, "include_context", None)
            sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
            sub_deps = deps + list(getattr(ctx, "dependencies", ()) or ())
            sub_deps = sub_deps + list(getattr(route.original_router, "dependencies", ()) or ())
            found.extend(_iter_api_routes(route.original_router.routes, sub_prefix, sub_deps))
        elif hasattr(route, "routes"):
            found.extend(_iter_api_routes(route.routes, prefix, deps))
    return found


def _route_policy(route: APIRoute, inherited_deps: list[Any]) -> tuple[str, bool]:
    """Return ``(required_role, session_required)`` declared on *route*."""
    roles: list[str] = []
    session_required = False
    calls = _walk_dependencies(route.dependant)
    for dep in inherited_deps:
        if getattr(dep, "dependency", None) is not None:
            calls.append(dep.dependency)
    for call in calls:
        role = getattr(call, "required_role", None)
        if isinstance(role, str):
            roles.append(role)
        if getattr(call, "session_required", False):
            session_required = True
    if not roles:
        return "public", False
    order = {"public": 0, "viewer": 1, "operator": 2, "admin": 3}
    highest = max(roles, key=lambda r: order.get(r, -1))
    return highest, session_required


@pytest.mark.unit
class TestAuthPolicyParity:
    """Every implemented route matches ``x-required-role`` in ``openapi.yaml``."""

    def test_every_route_matches_openapi_required_role(self, tmp_path: Path) -> None:
        """No route silently weakens or omits its contract role requirement."""
        contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
        expected: dict[tuple[str, str], str] = {
            (method.upper(), path): op["x-required-role"]
            for path, item in contract["paths"].items()
            for method, op in item.items()
            if method.upper() in HTTP_METHODS
        }

        app = create_app(engine=create_station_engine(tmp_path / "unused.db", read_only=True))
        mismatches: dict[tuple[str, str], tuple[str, str]] = {}
        seen_ops: set[tuple[str, str]] = set()
        seen_session_required: set[tuple[str, str]] = set()

        for full_path, route, inherited in _iter_api_routes(app.routes):
            if not full_path.startswith(API_PREFIX + "/"):
                continue
            rel_path = full_path.removeprefix(API_PREFIX)
            actual_role, is_session_required = _route_policy(route, inherited)
            for method in route.methods or ():
                if method not in HTTP_METHODS:
                    continue
                op = (method, rel_path)
                seen_ops.add(op)
                contract_role = expected[op]
                if actual_role != contract_role:
                    mismatches[op] = (actual_role, contract_role)
                if is_session_required:
                    seen_session_required.add(op)

        assert len(seen_ops) == 61, f"Expected 61 implemented operations, saw {len(seen_ops)}"
        assert mismatches == {}, f"Role mismatches (actual, contract): {mismatches}"
        assert seen_session_required == SESSION_REQUIRED_OPERATIONS
