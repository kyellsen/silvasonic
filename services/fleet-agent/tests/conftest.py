"""Fixtures for all tests of the Fleet-Agent: a stand-in Station API.

The documents it serves are the parts of the contract's example report
(``docs/api/fleet-openapi.yaml``), so what the agent reads is what a
station serves and what the fleet server accepts.
"""

import copy
import json
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

API_DIR = Path(__file__).resolve().parents[3] / "docs" / "api"

#: Path of each document the agent reads, below ``/api/v1``.
PATHS = {
    "station": "/station",
    "status": "/station/status",
    "microphones": "/microphones",
    "storage": "/storage",
    "detection_timeline": "/stats/detections/timeline",
    "alerts": "/alerts",
}


@cache
def _example() -> dict[str, Any]:
    contract = yaml.safe_load((API_DIR / "fleet-openapi.yaml").read_text(encoding="utf-8"))
    return contract["components"]["examples"]["StationReport"]["value"]


class StationApi:
    """Serves the example's documents; a test breaks or changes any of them."""

    def __init__(self, example: dict[str, Any]) -> None:
        """Serve the parts of ``example``."""
        self.documents: dict[str, Any] = {part: example[part] for part in PATHS}
        #: Parts whose request fails, with the status it fails with (0: no connection).
        self.failing: dict[str, int] = {}
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v1")
        part = next((name for name, known in PATHS.items() if known == path), None)
        if part is None:
            return httpx.Response(404, json={"code": "not_found"})
        if part in self.failing:
            status = self.failing[part]
            if status == 0:
                raise httpx.ConnectError("no connection", request=request)
            return httpx.Response(status, json={"code": "failed"})
        document = copy.deepcopy(self.documents[part])
        if part in ("microphones", "alerts"):
            document = {"items": document, "next_cursor": None}
        return httpx.Response(200, content=json.dumps(document).encode())

    def asked(self, part: str) -> list[httpx.Request]:
        """The requests for ``part`` so far."""
        return [r for r in self.requests if r.url.path == "/api/v1" + PATHS[part]]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), base_url="http://api:8000"
        )


@pytest.fixture
def example() -> dict[str, Any]:
    """The contract's example report, as a document the test may change."""
    return copy.deepcopy(_example())


@pytest.fixture
def station_api(example: dict[str, Any]) -> StationApi:
    """A Station API serving the example station."""
    return StationApi(example)


@pytest.fixture
def clear_fleet_env(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Remove every ``SILVASONIC_FLEET_*`` variable, so a test sets its own."""
    import os

    def clear() -> None:
        for name in list(os.environ):
            if name.startswith("SILVASONIC_FLEET_"):
                monkeypatch.delenv(name)
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)

    clear()
    return clear
