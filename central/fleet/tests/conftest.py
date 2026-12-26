"""Fixtures for all tests of the fleet server.

The report the tests start from is the example of the contract
(``docs/api/fleet-openapi.yaml``): a station with two microphones, both
recording, which the server judges ``ok``.
"""

import copy
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

API_DIR = Path(__file__).resolve().parents[3] / "docs" / "api"


@cache
def _documents() -> dict[str, dict[str, Any]]:
    return {
        name: yaml.safe_load((API_DIR / name).read_text(encoding="utf-8"))
        for name in ("fleet-openapi.yaml", "openapi.yaml")
    }


@pytest.fixture(scope="session")
def contract_documents() -> dict[str, dict[str, Any]]:
    """The fleet contract and the station contract it refers to, by file name."""
    return _documents()


@pytest.fixture
def example() -> dict[str, Any]:
    """The contract's example report, as a document the test may change."""
    value = _documents()["fleet-openapi.yaml"]["components"]["examples"]["StationReport"]["value"]
    return copy.deepcopy(value)
