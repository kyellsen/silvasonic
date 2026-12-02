"""Contract test: every implemented response validates against docs/api/openapi.yaml.

Each request below runs against a station database with rows of every kind,
and against an empty one.  The response body is validated with the JSON
Schema of the operation's response for that status, or of its ``default``
(the problem document) where the contract names no schema for the status.
Formats are checked too: ``date-time`` must be RFC 3339 in UTC (``Z``),
``uuid`` a UUID, ``date`` a date.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

from ._factories import T0, Station, detection, microphone, profile, recording, species

CONTRACT_FILE = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"
PREFIX = "/api/v1"

FORMATS = FormatChecker()


@FORMATS.checks("date-time", raises=ValueError)
def _utc_date_time(value: object) -> bool:
    """RFC 3339 with an explicit zone; the contract wants UTC (``Z``)."""
    if not isinstance(value, str):
        return True
    if not value.endswith("Z"):
        raise ValueError(f"{value!r} is not in UTC with Z")
    datetime.fromisoformat(value)
    return True


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    return yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))


def _resolve(contract: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        target: Any = contract
        for part in node["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        node = target
    return node


def _match_path(contract: dict[str, Any], path: str) -> str:
    """The contract's path template that ``path`` (without the prefix) fills in."""
    parts = path.split("/")
    for template in contract["paths"]:
        pieces = template.split("/")
        if len(pieces) == len(parts) and all(
            piece == part or (piece.startswith("{") and piece.endswith("}"))
            for piece, part in zip(pieces, parts, strict=True)
        ):
            return template
    raise AssertionError(f"{path} is not a path of the contract")


def assert_conforms(contract: dict[str, Any], response: httpx.Response) -> None:
    """Validate ``response`` against the contract's response for its operation and status."""
    path = response.request.url.path.removeprefix(PREFIX)
    operation = contract["paths"][_match_path(contract, path)][response.request.method.lower()]
    responses = operation["responses"]
    declared = _resolve(contract, responses.get(str(response.status_code), responses["default"]))
    media_type = response.headers["content-type"].split(";")[0]
    assert media_type in declared["content"], (
        f"{response.request.url}: {response.status_code} as {media_type}, "
        f"contract has {list(declared['content'])}"
    )
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "components": contract["components"],
        **declared["content"][media_type]["schema"],
    }
    errors = sorted(
        Draft202012Validator(schema, format_checker=FORMATS).iter_errors(response.json()),
        key=lambda error: list(error.absolute_path),
    )
    assert not errors, "\n".join(
        f"{response.request.url} at {list(error.absolute_path)}: {error.message}"
        for error in errors
    )
    assert response.headers.get("x-request-id")
    for header in declared.get("headers", {}):
        assert header.lower() in response.headers, f"{response.request.url}: no {header} header"


async def _populate(station: Station) -> dict[str, str]:
    """Rows of every kind the implemented operations read; returns ids to request."""
    station_id = await station.identity(latitude=53.55, longitude=9.99)
    await station.modules(birdnet=True, cloud_sync=False)
    await station.add(profile())
    mic = microphone(profile_slug="ultramic_384_evo")
    blackbird = species(
        "Turdus merula",
        {"en": "Common Blackbird", "de": "Amsel"},
        descriptions={"en": "A thrush."},
        description_sources={"en": {"url": "https://en.wikipedia.org/wiki/Common_blackbird"}},
        image_path="wiki_images/turdus-merula.jpg",
        image_author="A. Photographer",
    )
    bat = species("Pipistrellus pipistrellus", {"en": "Common Pipistrelle"}, category="bat")
    await station.add(mic, blackbird, bat)
    done = recording(
        mic,
        T0,
        analysis_state={
            "birdnet": {
                "state": "done",
                "finished_at": "2026-11-09T06:01:00Z",
                "detection_count": 1,
            }
        },
        uploaded_at=T0 + timedelta(hours=1),
    )
    running = recording(
        mic,
        T0 + timedelta(seconds=10),
        analysis_state={"birdnet": {"state": "running", "claimed_at": "2026-11-09T06:02:00Z"}},
    )
    deleted = recording(
        mic,
        T0 - timedelta(days=1),
        processed_path=None,
        deleted_at=T0,
        deletion_reason="retention",
        clock_synced=False,
    )
    await station.add(done, running, deleted)
    found = detection(done, blackbird, 1.5, 0.91, clip_path="clips/a.wav")
    await station.detect(found, detection(running, blackbird, 4.0, 0.7))
    return {
        "station": str(station_id),
        "microphone": str(mic.id),
        "recording": str(done.id),
        "deleted_recording": str(deleted.id),
        "detection": str(found.id),
    }


UNKNOWN = "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"


def _requests(ids: dict[str, str]) -> Iterator[tuple[str, dict[str, Any], dict[str, str]]]:
    """Every implemented operation, with the parameters worth checking."""
    none: dict[str, str] = {}
    de = {"Accept-Language": "de"}
    yield "/info", {}, none
    yield "/health", {}, none
    yield "/station", {}, none
    yield "/microphones", {}, none
    yield "/microphones", {"enrollment_state": "pending"}, none
    yield f"/microphones/{ids.get('microphone', UNKNOWN)}", {}, none
    yield f"/microphones/{UNKNOWN}", {}, none
    yield "/microphones/not-a-uuid", {}, none
    yield "/recordings", {}, none
    yield "/recordings", {"deleted": "include", "limit": 1}, none
    yield "/recordings", {"deleted": "only", "sort": "-deleted_at"}, none
    yield f"/recordings/{ids.get('recording', UNKNOWN)}", {}, none
    yield f"/recordings/{ids.get('deleted_recording', UNKNOWN)}", {}, none
    yield "/recordings", {"limit": 0}, none
    yield "/detections", {}, de
    yield "/detections", {"sort": "-confidence", "limit": 1}, none
    yield f"/detections/{ids.get('detection', UNKNOWN)}", {}, de
    yield "/detections", {"review_state": "maybe"}, none
    yield "/species", {}, de
    yield "/species", {"detected": "false", "sort": "name", "limit": 1}, none
    yield "/species/turdus-merula", {}, none
    yield "/species/no-such-bird", {}, none
    yield "/species", {"sort": "size"}, none
    yield "/stats/summary", {}, none
    yield "/stats/summary", {"from": "2026-11-09T00:00:00Z", "to": "2026-11-10T00:00:00Z"}, none
    yield "/stats/summary", {"min_confidence": 0.5}, none
    yield "/stats/detections/timeline", {"bucket": "day", "timezone": "Europe/Berlin"}, none
    yield "/stats/detections/timeline", {"bucket": "hour"}, none
    yield "/stats/detections/timeline", {}, none
    yield "/stats/detections/heatmap", {}, none
    yield "/stats/detections/heatmap", {"from": "2026-11-09T06:30:00Z"}, none
    yield "/storage", {}, none


@pytest.mark.integration
class TestContract:
    """The responses of the service are instances of the contract's schemas."""

    async def test_populated_station(
        self, client: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """With rows of every kind, every response conforms."""
        ids = await _populate(station)
        statuses: set[int] = set()
        for path, params, headers in _requests(ids):
            response = await client.get(PREFIX + path, params=params, headers=headers)
            assert response.status_code < 500, response.text
            assert_conforms(contract, response)
            statuses.add(response.status_code)
        assert statuses == {200, 404, 422}

    async def test_empty_station(self, client: httpx.AsyncClient, contract: dict[str, Any]) -> None:
        """On a fresh database every response conforms too, the 503 of /station included."""
        statuses: set[int] = set()
        for path, params, headers in _requests({}):
            response = await client.get(PREFIX + path, params=params, headers=headers)
            assert_conforms(contract, response)
            statuses.add(response.status_code)
        assert statuses == {200, 404, 422, 503}
