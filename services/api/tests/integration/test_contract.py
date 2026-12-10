"""Contract test: every implemented response validates against docs/api/openapi.yaml.

Each request below runs against a station database with rows of every kind,
and against an empty one.  The response body is validated with the JSON
Schema of the operation's response for that status, or of its ``default``
(the problem document) where the contract names no schema for the status.
Formats are checked too: ``date-time`` must be RFC 3339 in UTC (``Z``),
``uuid`` a UUID, ``date`` a date.  A media response (audio, a picture) is
checked for its declared media type, ``image/*`` included, and its headers;
a text file (the detections export) for its media type, its headers and
that it is UTF-8.
"""

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from silvasonic.core.database.models import SettingsSection

from ._factories import (
    T0,
    StaticStatus,
    Station,
    detection,
    heartbeat,
    microphone,
    profile,
    recorder_heartbeat,
    recording,
    species,
    upload,
    write_wav,
)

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


def _declared_media_type(content: dict[str, Any], media_type: str) -> str | None:
    """The key of ``content`` that ``media_type`` matches, wildcards (``image/*``) included."""
    if media_type in content:
        return media_type
    family = media_type.split("/")[0]
    return f"{family}/*" if f"{family}/*" in content else None


def assert_conforms(contract: dict[str, Any], response: httpx.Response) -> None:
    """Validate ``response`` against the contract's response for its operation and status."""
    path = response.request.url.path.removeprefix(PREFIX)
    operation = contract["paths"][_match_path(contract, path)][response.request.method.lower()]
    responses = operation["responses"]
    declared = _resolve(contract, responses.get(str(response.status_code), responses["default"]))
    media_type = response.headers["content-type"].split(";")[0]
    key = _declared_media_type(declared["content"], media_type)
    assert key is not None, (
        f"{response.request.url}: {response.status_code} as {media_type}, "
        f"contract has {list(declared['content'])}"
    )
    assert response.headers.get("x-request-id")
    for header, spec in declared.get("headers", {}).items():
        if header == "Content-Range" and response.status_code != 206:
            continue  # only a partial response names its range
        assert header.lower() in response.headers, f"{response.request.url}: no {header} header"
        const = _resolve(contract, spec).get("schema", {}).get("const")
        if const is not None:
            assert response.headers[header] == const, f"{response.request.url}: {header}"

    schema = declared["content"][key]["schema"]
    if schema.get("format") == "binary":
        assert response.content, f"{response.request.url}: empty {media_type}"
        assert response.headers["content-length"] == str(len(response.content))
        return
    if schema.get("type") == "string":
        # A text file (CSV, NDJSON): the contract describes it in prose.
        response.content.decode("utf-8")
        return
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "components": contract["components"],
        **schema,
    }
    errors = sorted(
        Draft202012Validator(schema, format_checker=FORMATS).iter_errors(response.json()),
        key=lambda error: list(error.absolute_path),
    )
    assert not errors, "\n".join(
        f"{response.request.url} at {list(error.absolute_path)}: {error.message}"
        for error in errors
    )


async def _populate(station: Station, workspace: Path, status: StaticStatus) -> dict[str, str]:
    """Rows, files and heartbeats of every kind the operations read; returns ids to request."""
    station_id = await station.identity(latitude=53.55, longitude=9.99)
    await station.modules(birdnet=True, cloud_sync=True)
    await station.add(
        SettingsSection(
            section="sync",
            value={
                "remote_type": "webdav",
                "remote_config": {"url": "https://cloud.example.org/dav", "pass": "enc:x"},
                "archive": {
                    "budget_bytes": 10**12,
                    "budget_start": str(datetime.now(UTC).date() - timedelta(days=10)),
                    "budget_end": str(datetime.now(UTC).date() + timedelta(days=79)),
                },
            },
        )
    )
    # A section the model rejects: answered as settings_invalid, never a 500.
    await station.add(SettingsSection(section="birdnet", value={"overlap_s": 5.0}))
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
        deleted_at=T0,
        deletion_reason="missing",  # the newest reason, as the Processor's reconciliation writes
        clock_synced=False,
    )
    await station.add(done, running, deleted)
    found = detection(done, blackbird, 1.5, 0.91, clip_path="clips/a.wav")
    await station.detect(found, detection(running, blackbird, 4.0, 0.7))
    await station.add(
        upload(done, T0 + timedelta(hours=1)),
        upload(running, T0 + timedelta(hours=2), success=False),
    )

    recorder = workspace / "recorder"
    write_wav(recorder / done.raw_path, rate=384_000)
    write_wav(recorder / str(done.processed_path))
    write_wav(workspace / "birdnet" / "clips" / "a.wav")
    picture = workspace / "birdnet" / "wiki_images" / "turdus-merula.jpg"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"\xff\xd8\xff\xe0JFIF")

    status.beats = [
        recorder_heartbeat(mic),
        heartbeat(
            "processor",
            components={
                name: {"healthy": True, "details": "ok", "required": True}
                for name in ("indexer", "janitor", "upload_worker")
            },
        ),
        heartbeat("birdnet", components={"birdnet": {"healthy": True, "details": "ok"}}),
        heartbeat("controller"),
    ]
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
    yield "/station/status", {}, none
    yield "/microphones", {}, none
    yield "/microphones", {"enrollment_state": "pending"}, none
    yield f"/microphones/{ids.get('microphone', UNKNOWN)}", {}, none
    yield f"/microphones/{UNKNOWN}", {}, none
    yield "/microphones/not-a-uuid", {}, none
    yield "/recordings", {}, none
    yield "/recordings", {"deleted": "include", "limit": 1}, none
    yield "/recordings", {"deleted": "only", "sort": "-deleted_at"}, none
    yield "/recordings", {"activity": "bats"}, none
    yield f"/recordings/{ids.get('recording', UNKNOWN)}", {}, none
    yield f"/recordings/{ids.get('deleted_recording', UNKNOWN)}", {}, none
    yield "/recordings", {"limit": 0}, none
    recording_id = ids.get("recording", UNKNOWN)
    yield f"/recordings/{recording_id}/audio", {}, none
    yield f"/recordings/{recording_id}/audio", {"stream": "raw"}, {"Range": "bytes=0-99"}
    yield f"/recordings/{recording_id}/audio", {}, {"Range": "bytes=99999999-"}
    yield f"/recordings/{ids.get('deleted_recording', UNKNOWN)}/audio", {}, none
    yield f"/recordings/{recording_id}/audio", {"stream": "flac"}, none
    yield f"/recordings/{recording_id}/spectrogram", {"width": 200, "height": 50}, none
    yield f"/recordings/{recording_id}/spectrogram", {"min_frequency_hz": 200_000}, none
    yield f"/recordings/{ids.get('deleted_recording', UNKNOWN)}/spectrogram", {}, none
    yield "/detections", {}, de
    yield "/detections", {"sort": "-confidence", "limit": 1}, none
    yield "/detections", {"category": "bird,bat"}, none
    yield f"/detections/{ids.get('detection', UNKNOWN)}", {}, de
    yield "/detections", {"review_state": "maybe"}, none
    yield "/detections/export", {"format": "csv"}, de
    yield "/detections/export", {"format": "ndjson", "category": "bird"}, none
    yield "/detections/export", {"format": "xlsx"}, none
    yield f"/detections/{ids.get('detection', UNKNOWN)}/clip", {}, none
    yield f"/detections/{ids.get('detection', UNKNOWN)}/clip", {}, {"Range": "bytes=-10"}
    yield "/species", {}, de
    yield "/species", {"detected": "false", "sort": "name", "limit": 1}, none
    yield "/species/turdus-merula", {}, none
    yield "/species/no-such-bird", {}, none
    yield "/species/turdus-merula/image", {}, none
    yield "/species/no-such-bird/image", {}, none
    yield "/species", {"sort": "size"}, none
    yield "/stats/summary", {}, none
    yield "/stats/summary", {"from": "2026-11-09T00:00:00Z", "to": "2026-11-10T00:00:00Z"}, none
    yield "/stats/summary", {"min_confidence": 0.5}, none
    yield "/stats/summary", {"category": "bird,bat"}, none
    yield "/stats/categories", {}, none
    yield "/stats/categories", {"from": "2026-11-09T00:00:00Z", "to": "2026-11-10T00:00:00Z"}, none
    yield "/stats/categories", {"min_confidence": 0.5}, none
    yield "/stats/categories", {"min_confidence": 0.55}, none
    yield "/stats/detections/timeline", {"bucket": "day", "timezone": "Europe/Berlin"}, none
    yield "/stats/detections/timeline", {"bucket": "hour"}, none
    yield "/stats/detections/timeline", {}, none
    yield "/stats/detections/heatmap", {}, none
    yield "/stats/detections/heatmap", {"from": "2026-11-09T06:30:00Z"}, none
    yield "/stats/detections/heatmap", {"category": "bird"}, none
    yield "/stats/detections/confidence", {}, none
    yield "/stats/detections/confidence", {"category": "bird,bat"}, none
    yield "/stats/detections/confidence", {"to": "2026-11-09T06:30:00Z"}, none
    yield "/species", {"sort": "detection_count"}, none
    yield "/stats/recordings/coverage", {"bucket": "hour", "from": "2026-11-09T05:00:00Z"}, none
    yield "/stats/recordings/coverage", {"bucket": "day", "timezone": "Europe/Berlin"}, none
    yield "/stats/recordings/coverage", {"bucket": "minute"}, none
    yield "/storage", {}, none
    yield "/sync", {}, none
    yield "/sync/uploads", {}, none
    yield "/sync/uploads", {"success": "false", "limit": 1}, none
    yield "/modules", {}, none
    yield "/modules/birdnet", {}, none
    yield "/modules/weather", {}, none
    yield "/alerts", {}, none
    yield "/alerts", {"state": "active", "min_severity": "warning", "limit": 1}, none
    yield "/microphone-profiles", {}, none
    yield "/settings", {}, none
    for section in ("recording", "storage", "sync", "birdnet", "bats", "weather", "no-such"):
        yield f"/settings/{section}", {}, none


@pytest.mark.integration
class TestContract:
    """The responses of the service are instances of the contract's schemas."""

    async def test_populated_station(
        self,
        client: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        status: StaticStatus,
        contract: dict[str, Any],
    ) -> None:
        """With rows, files and heartbeats of every kind, every response conforms."""
        ids = await _populate(station, workspace, status)
        statuses: set[int] = set()
        for path, params, headers in _requests(ids):
            response = await client.get(PREFIX + path, params=params, headers=headers)
            assert response.status_code < 500, response.text
            assert_conforms(contract, response)
            statuses.add(response.status_code)
        assert statuses == {200, 206, 404, 409, 410, 416, 422}

    async def test_empty_station(self, client: httpx.AsyncClient, contract: dict[str, Any]) -> None:
        """On a fresh database every response conforms too, the 503 of /station included."""
        statuses: set[int] = set()
        for path, params, headers in _requests({}):
            response = await client.get(PREFIX + path, params=params, headers=headers)
            assert_conforms(contract, response)
            statuses.add(response.status_code)
        assert statuses == {200, 404, 422, 503}

    async def test_planned_operations_are_module_unavailable(
        self, client: httpx.AsyncClient, contract: dict[str, Any]
    ) -> None:
        """Every planned operation answers 404 ``module_unavailable``, read from the contract."""
        planned = [
            (method.upper(), path)
            for path, item in contract["paths"].items()
            for method, operation in item.items()
            if isinstance(operation, dict) and operation.get("x-maturity") == "planned"
        ]
        assert planned
        for method, template in planned:
            path = re.sub(r"\{[^}]+\}", UNKNOWN, template)
            response = await client.request(method, PREFIX + path)
            assert (response.status_code, response.json()["code"]) == (
                404,
                "module_unavailable",
            ), (method, template)
            assert_conforms(contract, response)

    async def test_unknown_operations_are_not_found(self, client: httpx.AsyncClient) -> None:
        """A path the contract does not know, or a core one not built yet, stays ``not_found``."""
        for method, path in (
            ("GET", "/station/metrics/extra"),
            ("GET", "/no-such-thing"),
            ("POST", "/station/metrics"),
            ("GET", "/events"),
        ):
            response = await client.request(method, PREFIX + path)
            assert response.status_code in (404, 405), (method, path)
            assert response.json()["code"] != "module_unavailable", (method, path)
