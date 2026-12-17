"""Which operations of the contract the service implements, pinned.

``docs/api/openapi.yaml`` defines 95 operations.  The service serves a slice
of them.  These tests fail when an operation is added to or removed from the
service, or the contract changes under it, until the lists below say so:
the gap to the contract stays visible and changes only on purpose.
"""

import warnings
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from silvasonic.api.app import create_app
from silvasonic.api.deps import API_PREFIX
from silvasonic.core.database.session import create_station_engine

CONTRACT = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"
HTTP_METHODS = {"get", "put", "post", "delete", "patch"}

type Operation = tuple[str, str]  # (METHOD, path as the contract writes it)

#: The operations the service implements.
IMPLEMENTED: frozenset[Operation] = frozenset(
    {
        ("GET", "/info"),
        ("GET", "/health"),
        ("POST", "/setup"),
        ("POST", "/auth/login"),
        ("POST", "/auth/logout"),
        ("GET", "/auth/session"),
        ("GET", "/auth/sessions"),
        ("DELETE", "/auth/sessions/{session_id}"),
        ("PUT", "/auth/password"),
        ("GET", "/auth/tokens"),
        ("POST", "/auth/tokens"),
        ("DELETE", "/auth/tokens/{token_id}"),
        ("GET", "/users"),
        ("POST", "/users"),
        ("GET", "/users/{user_id}"),
        ("PATCH", "/users/{user_id}"),
        ("DELETE", "/users/{user_id}"),
        ("GET", "/audit-log"),
        ("GET", "/station"),
        ("GET", "/station/status"),
        ("PATCH", "/station"),
        ("GET", "/modules"),
        ("GET", "/modules/{module_id}"),
        ("PATCH", "/modules/{module_id}"),
        ("GET", "/microphones"),
        ("GET", "/microphones/{microphone_id}"),
        ("PATCH", "/microphones/{microphone_id}"),
        ("GET", "/microphone-profiles"),
        ("GET", "/recordings"),
        ("GET", "/recordings/{recording_id}"),
        ("GET", "/recordings/{recording_id}/audio"),
        ("GET", "/recordings/{recording_id}/spectrogram"),
        ("GET", "/detections"),
        ("GET", "/detections/export"),
        ("GET", "/detections/{detection_id}"),
        ("PATCH", "/detections/{detection_id}"),
        ("GET", "/detections/{detection_id}/clip"),
        ("GET", "/species"),
        ("GET", "/species/{species_id}"),
        ("GET", "/species/{species_id}/image"),
        ("GET", "/stats/summary"),
        ("GET", "/stats/categories"),
        ("GET", "/stats/detections/timeline"),
        ("GET", "/stats/detections/heatmap"),
        ("GET", "/stats/detections/confidence"),
        ("GET", "/stats/recordings/coverage"),
        ("GET", "/storage"),
        ("GET", "/sync"),
        ("GET", "/sync/uploads"),
        ("GET", "/alerts"),
        ("GET", "/logs"),
        ("GET", "/logs/stream"),
        ("GET", "/environment/current"),
        ("GET", "/environment/observations"),
        ("GET", "/settings"),
        ("GET", "/settings/{section}"),
        ("PATCH", "/settings/{section}"),
        ("GET", "/network"),
        ("PATCH", "/network/wifi"),
        ("GET", "/network/wifi/scan"),
        ("GET", "/network/wifi/networks"),
        ("POST", "/network/wifi/networks"),
        ("PATCH", "/network/wifi/networks/{network_id}"),
        ("DELETE", "/network/wifi/networks/{network_id}"),
        ("POST", "/network/wifi/networks/{network_id}/connect"),
    }
)

#: ``x-maturity: core`` operations the service does not implement yet.
CORE_NOT_IMPLEMENTED: frozenset[Operation] = frozenset(
    {
        ("GET", "/events"),
        ("GET", "/events/stream"),
        ("POST", "/microphone-profiles"),
        ("GET", "/microphone-profiles/{profile_slug}"),
        ("PUT", "/microphone-profiles/{profile_slug}"),
        ("DELETE", "/microphone-profiles/{profile_slug}"),
        ("DELETE", "/recordings/{recording_id}"),
        ("GET", "/sync/target"),
        ("PUT", "/sync/target"),
        ("DELETE", "/sync/target"),
        ("POST", "/sync/target/test"),
    }
)

#: ``x-maturity: planned`` operations: none is implemented.
PLANNED_COUNT = 19


@cache
def _contract() -> dict[str, Any]:
    return yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))


def _contract_operations(maturity: str | None = None) -> set[Operation]:
    return {
        (method.upper(), path)
        for path, item in _contract()["paths"].items()
        for method, operation in item.items()
        if method in HTTP_METHODS and maturity in (None, operation.get("x-maturity"))
    }


def _contract_query_parameters(operation: Operation) -> set[str]:
    """The query parameters the contract declares for ``operation``, references resolved."""
    method, path = operation
    item = _contract()["paths"][path]
    parameters = [*item.get("parameters", []), *item[method.lower()].get("parameters", [])]
    components = _contract()["components"]["parameters"]
    resolved = [components[p["$ref"].rsplit("/", 1)[-1]] if "$ref" in p else p for p in parameters]
    return {p["name"] for p in resolved if p["in"] == "query"}


def _service_schema(tmp_path: Path) -> dict[str, Any]:
    """The service's own OpenAPI document.

    Read from the schema, not by walking ``app.routes``: FastAPI 0.165 keeps
    included routers nested there, earlier versions flattened them.
    """
    app = create_app(engine=create_station_engine(tmp_path / "unused.db", read_only=True))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # a GET+HEAD route repeats its operation id
        return app.openapi()


def _service_query_parameters(tmp_path: Path) -> dict[Operation, set[str]]:
    """The query parameters each implemented operation reads, from the service's own schema."""
    return {
        (method.upper(), path.removeprefix(API_PREFIX)): {
            p["name"] for p in operation.get("parameters", []) if p["in"] == "query"
        }
        for path, item in _service_schema(tmp_path)["paths"].items()
        for method, operation in item.items()
        if (method.upper(), path.removeprefix(API_PREFIX)) in IMPLEMENTED
    }


def _service_operations(tmp_path: Path) -> set[Operation]:
    """Every operation the service serves under the prefix; ``HEAD`` rides on ``GET``."""
    return {
        (method.upper(), path.removeprefix(API_PREFIX))
        for path, item in _service_schema(tmp_path)["paths"].items()
        if path.startswith(API_PREFIX + "/")
        for method in item
        if method in HTTP_METHODS
    }


@pytest.mark.unit
class TestContractCoverage:
    """The implemented slice of the contract, and the gap, are explicit."""

    def test_service_serves_exactly_the_pinned_operations(self, tmp_path: Path) -> None:
        """A new or removed route needs its line in IMPLEMENTED."""
        assert _service_operations(tmp_path) == IMPLEMENTED

    def test_every_implemented_operation_is_in_the_contract(self) -> None:
        """The service invents no operation, method or path of its own."""
        assert set(IMPLEMENTED) - _contract_operations() == set()

    def test_implemented_operations_are_core(self) -> None:
        """This step implements only operations of the first implementation."""
        assert set(IMPLEMENTED) <= _contract_operations("core")

    def test_core_gap_is_pinned(self) -> None:
        """The core operations still missing are exactly the listed ones."""
        assert _contract_operations("core") - IMPLEMENTED == CORE_NOT_IMPLEMENTED

    def test_planned_operations_are_counted(self) -> None:
        """A planned operation added to or removed from the contract is noticed."""
        assert len(_contract_operations("planned")) == PLANNED_COUNT
        assert _contract_operations("planned") & IMPLEMENTED == set()

    def test_query_parameters_match_the_contract(self, tmp_path: Path) -> None:
        """Every implemented operation reads exactly the query parameters the contract names."""
        service = _service_query_parameters(tmp_path)
        assert set(service) == IMPLEMENTED
        mismatches = {
            operation: (sorted(names), sorted(_contract_query_parameters(operation)))
            for operation, names in service.items()
            if names != _contract_query_parameters(operation)
        }
        assert mismatches == {}

    def test_contract_version_matches_the_schemas(self) -> None:
        """The shapes in silvasonic.core.schemas.api name the contract version they follow."""
        from silvasonic.core.schemas.api import API_VERSION

        assert _contract()["info"]["version"] == API_VERSION


# ── The figures ROADMAP.md and the v0.10.0 milestone repeat (release consistency R5) ──

REPO = CONTRACT.parents[2]
#: Where the figures stand, each with the wording that carries them: served, total, writes.
FIGURE_PLACES: dict[str, str] = {
    "ROADMAP.md": r"(\w+) of (\w+) operations served, (\w+) writes",
    "docs/development/milestones/milestone_0_10_0.md": (
        r"^> \*\*Status:\*\*.*?(\w+) of the contract's (\w+) operations, (\w+) writes"
    ),
}
#: Places that repeat served and total operations without the writes count.
SERVED_TOTAL_PLACES: dict[str, str] = {
    "services/api/README.md": r"^\*\*AS-IS:\*\* Serves (\w+) of the (\w+) operations",
    "docs/development/milestones/milestone_0_10_0.md": (
        r"^- \[ \] Endpoints for the stories.*?\((\w+) of (\w+) operations:"
    ),
}
_NUMBER_WORDS = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
}


def _number(word: str) -> int:
    """A figure as the documents write it: digits, or a word up to twenty."""
    return int(word) if word.isdigit() else _NUMBER_WORDS[word.lower()]


@pytest.mark.unit
class TestTheDocumentsRepeatTheFigures:
    """ROADMAP.md and the milestone document say what IMPLEMENTED and the contract say."""

    @pytest.mark.parametrize("place", sorted(FIGURE_PLACES))
    def test_served_total_and_writes(self, place: str) -> None:
        """Served operations, the contract's total and the writes among the served ones."""
        import re

        text = (REPO / place).read_text(encoding="utf-8")
        found = re.search(FIGURE_PLACES[place], text, re.MULTILINE)
        assert found is not None, f"{place}: the sentence with the figures is gone"
        writes = sum(1 for method, _ in IMPLEMENTED if method != "GET")
        wanted = (len(IMPLEMENTED), len(_contract_operations()), writes)
        assert tuple(_number(word) for word in found.groups()) == wanted, (
            f"{place} says {found.group(0)!r}; served, total and writes are {wanted}"
        )

    @pytest.mark.parametrize("place", sorted(SERVED_TOTAL_PLACES))
    def test_served_and_total(self, place: str) -> None:
        """Served operations and the contract's total in prose summaries."""
        import re

        text = (REPO / place).read_text(encoding="utf-8")
        found = re.search(SERVED_TOTAL_PLACES[place], text, re.MULTILINE)
        assert found is not None, f"{place}: the sentence with the served figure is gone"
        wanted = (len(IMPLEMENTED), len(_contract_operations()))
        assert tuple(_number(word) for word in found.groups()) == wanted, (
            f"{place} says {found.group(0)!r}; served and total are {wanted}"
        )
