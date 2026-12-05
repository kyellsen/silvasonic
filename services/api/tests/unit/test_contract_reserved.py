"""Unit tests: the planned operations read from the contract."""

from pathlib import Path

import pytest
from silvasonic.api.contract import (
    ReservedOperations,
    load_reserved,
    path_pattern,
    planned_operations,
)

CONTRACT = {
    "paths": {
        "/station": {"get": {"x-maturity": "core"}},
        "/station/metrics": {"get": {"x-maturity": "planned"}},
        "/exports/{export_id}/download": {
            "parameters": [{"name": "export_id"}],
            "get": {"x-maturity": "planned"},
            "delete": {"x-maturity": "core"},
        },
    }
}


@pytest.mark.unit
class TestReservedOperations:
    """Which requests are a feature this station lacks."""

    def test_planned_operations(self) -> None:
        """Only ``planned`` operations; path-level keys are no methods."""
        assert planned_operations(CONTRACT) == [
            ("GET", "/station/metrics"),
            ("GET", "/exports/{export_id}/download"),
        ]

    def test_matching(self) -> None:
        """A parameter is exactly one segment; method and prefix must match."""
        reserved = ReservedOperations.of(planned_operations(CONTRACT), "/api/v1")
        assert reserved.reserves("GET", "/api/v1/station/metrics")
        assert reserved.reserves("GET", "/api/v1/exports/0193f1c2/download")
        assert not reserved.reserves("GET", "/api/v1/exports/a/b/download")
        assert not reserved.reserves("GET", "/api/v1/exports//download")
        assert not reserved.reserves("DELETE", "/api/v1/exports/x/download")
        assert not reserved.reserves("GET", "/station/metrics")
        assert not reserved.reserves("GET", "/api/v1/station/metrics/")

    def test_literal_characters_are_escaped(self) -> None:
        """A dot in a template is a dot, not any character."""
        pattern = path_pattern("/api/v1", "/files/{name}.json")
        assert pattern.fullmatch("/api/v1/files/a.json")
        assert not pattern.fullmatch("/api/v1/files/aXjson")

    def test_the_real_contract(self) -> None:
        """The contract in the repository has planned operations to read."""
        contract = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"
        reserved = load_reserved(contract, "/api/v1")
        assert reserved.reserves("GET", "/api/v1/station/metrics")
        assert not reserved.reserves("GET", "/api/v1/station")

    def test_unreadable_contract(self, tmp_path: Path) -> None:
        """A missing or broken contract leaves the list empty instead of failing the API."""
        assert load_reserved(tmp_path / "absent.yaml", "/api/v1").patterns == ()
        (tmp_path / "broken.yaml").write_text("paths: [unclosed")
        assert load_reserved(tmp_path / "broken.yaml", "/api/v1").patterns == ()
        (tmp_path / "list.yaml").write_text("- not a mapping")
        assert load_reserved(tmp_path / "list.yaml", "/api/v1").patterns == ()
