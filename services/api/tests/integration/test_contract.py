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
import secrets
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from silvasonic.api.app import create_app
from silvasonic.api.auth.crypto import hash_password
from silvasonic.api.auth.middleware import CSRF_HEADER, HTTP_SESSION_COOKIE_NAME
from silvasonic.api.auth.sessions import create_session
from silvasonic.api.auth.setup import create_setup_code_file
from silvasonic.api.auth.throttle import ACCOUNT_LIMIT
from silvasonic.api.auth.tokens import create_personal_token, issue_fleet_agent_token
from silvasonic.api.settings import ApiSettings
from silvasonic.api.writes import write
from silvasonic.core.database.environment import write_observation_batch
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas.environment import (
    FetchRecord,
    ObservationBatch,
    ObservationSeries,
    ObservationSource,
    ObservationValue,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
    assert response.headers.get("x-request-id")
    for header, spec in declared.get("headers", {}).items():
        if header == "Content-Range" and response.status_code != 206:
            continue  # only a partial response names its range
        assert header.lower() in response.headers, f"{response.request.url}: no {header} header"
        const = _resolve(contract, spec).get("schema", {}).get("const")
        if const is not None:
            assert response.headers[header] == const, f"{response.request.url}: {header}"
    if "content" not in declared:
        assert response.content == b"", f"{response.request.url}: unexpected body on empty response"
        return
    media_type = response.headers["content-type"].split(";")[0]
    key = _declared_media_type(declared["content"], media_type)
    assert key is not None, (
        f"{response.request.url}: {response.status_code} as {media_type}, "
        f"contract has {list(declared['content'])}"
    )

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
    yield "/stats/summary", {"analyzer": "birdnet"}, none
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

    async def test_setup_and_auth_operations_conform(
        self, tmp_path: Path, contract: dict[str, Any]
    ) -> None:
        """All 10 setup/auth operations and error statuses conform to docs/api/openapi.yaml."""
        db_path = tmp_path / "auth-contract.db"
        writer = create_station_engine(db_path)
        async with writer.connect() as conn:
            await conn.exec_driver_sql("SELECT 1")
        reader = create_station_engine(db_path, read_only=True)
        writers = async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
        code_path = tmp_path / "setup.code"
        pw1 = f"contract-a-{secrets.token_hex(12)}"
        pw2 = f"contract-b-{secrets.token_hex(12)}"
        csrf = {CSRF_HEADER: "1"}
        statuses: set[int] = set()
        try:
            await issue_fleet_agent_token(writers, tmp_path / "fleet.token")
            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path, API_SETUP_CODE_PATH=code_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as http:
                # 1. POST /setup (503 missing code + 401 + 201 + 409)
                r_setup_503 = await http.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                        "admin": {"username": "owner", "password": pw1},
                        "station": {"name": "Contract Station"},
                    },
                    headers=csrf,
                )
                assert r_setup_503.status_code == 503
                assert_conforms(contract, r_setup_503)
                statuses.add(r_setup_503.status_code)

                setup_code = create_setup_code_file(code_path)

                r_bad_setup = await http.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": "ZZZZ-ZZZZ-ZZZZ-ZZZZ-ZZZZ",
                        "admin": {"username": "owner", "password": pw1},
                        "station": {"name": "Contract Station"},
                    },
                    headers=csrf,
                )
                assert r_bad_setup.status_code == 401
                assert_conforms(contract, r_bad_setup)
                statuses.add(r_bad_setup.status_code)

                r_setup = await http.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": setup_code,
                        "admin": {"username": "owner", "password": pw1},
                        "station": {"name": "Contract Station"},
                    },
                    headers=csrf,
                )
                assert r_setup.status_code == 201
                assert_conforms(contract, r_setup)
                statuses.add(r_setup.status_code)
                s1_id = r_setup.json()["id"]

                r_dup_setup = await http.post(
                    f"{PREFIX}/setup",
                    json={
                        "setup_code": setup_code,
                        "admin": {"username": "owner", "password": pw1},
                        "station": {"name": "Contract Station"},
                    },
                    headers=csrf,
                )
                assert r_dup_setup.status_code == 409
                assert_conforms(contract, r_dup_setup)
                statuses.add(r_dup_setup.status_code)

                # 2. POST /auth/login (403 CSRF + 401 + 200)
                http.cookies.clear()
                r_csrf_403 = await http.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "owner", "password": pw1},
                )
                assert r_csrf_403.status_code == 403
                assert_conforms(contract, r_csrf_403)
                statuses.add(r_csrf_403.status_code)

                r_bad_login = await http.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "owner", "password": f"bad-{secrets.token_hex(8)}"},
                    headers=csrf,
                )
                assert r_bad_login.status_code == 401
                assert_conforms(contract, r_bad_login)
                statuses.add(r_bad_login.status_code)

                r_login = await http.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "owner", "password": pw1},
                    headers=csrf,
                )
                assert r_login.status_code == 200
                assert_conforms(contract, r_login)
                statuses.add(r_login.status_code)
                session_cookie = r_login.cookies[HTTP_SESSION_COOKIE_NAME]
                auth_cookie = {"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={session_cookie}"}
                auth_csrf = {**csrf, **auth_cookie}

                # 3. GET /auth/session (401 + 200)
                http.cookies.clear()
                r_unauth = await http.get(f"{PREFIX}/auth/session")
                assert r_unauth.status_code == 401
                assert_conforms(contract, r_unauth)
                statuses.add(r_unauth.status_code)

                r_session = await http.get(f"{PREFIX}/auth/session", headers=auth_cookie)
                assert r_session.status_code == 200
                assert_conforms(contract, r_session)
                statuses.add(r_session.status_code)

                # 4. GET /auth/sessions (200)
                r_sessions = await http.get(f"{PREFIX}/auth/sessions", headers=auth_cookie)
                assert r_sessions.status_code == 200
                assert_conforms(contract, r_sessions)
                statuses.add(r_sessions.status_code)

                # 5. POST /auth/tokens (422 + 201), GET /auth/tokens (me & all),
                #    DELETE /auth/tokens/{id} (403 station + 204 + 404)
                r_tok_422 = await http.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "bad-scopes", "role": "admin", "scopes": []},
                    headers=auth_csrf,
                )
                assert r_tok_422.status_code == 422
                assert_conforms(contract, r_tok_422)
                statuses.add(r_tok_422.status_code)

                r_tok = await http.post(
                    f"{PREFIX}/auth/tokens",
                    json={"name": "contract-cli", "role": "admin", "scopes": ["read"]},
                    headers=auth_csrf,
                )
                assert r_tok.status_code == 201
                assert_conforms(contract, r_tok)
                statuses.add(r_tok.status_code)
                tok_id = r_tok.json()["id"]
                tok_secret = r_tok.json()["token"]

                # Bearer token on session-only route -> 403 session_required
                r_sess_403 = await http.get(
                    f"{PREFIX}/auth/session",
                    headers={"Authorization": f"Bearer {tok_secret}"},
                )
                assert r_sess_403.status_code == 403
                assert_conforms(contract, r_sess_403)
                statuses.add(r_sess_403.status_code)

                station_id: str | None = None
                for params in ({}, {"owner": "all"}):
                    r_toks = await http.get(
                        f"{PREFIX}/auth/tokens", params=params, headers=auth_cookie
                    )
                    assert r_toks.status_code == 200
                    assert_conforms(contract, r_toks)
                    statuses.add(r_toks.status_code)
                    if params.get("owner") == "all":
                        station_id = next(
                            t["id"] for t in r_toks.json()["items"] if t["owner_id"] is None
                        )
                assert station_id is not None

                r_station_403 = await http.delete(
                    f"{PREFIX}/auth/tokens/{station_id}", headers=auth_csrf
                )
                assert r_station_403.status_code == 403
                assert_conforms(contract, r_station_403)
                statuses.add(r_station_403.status_code)

                r_del_tok = await http.delete(f"{PREFIX}/auth/tokens/{tok_id}", headers=auth_csrf)
                assert r_del_tok.status_code == 204
                assert_conforms(contract, r_del_tok)
                statuses.add(r_del_tok.status_code)

                r_del_tok_404 = await http.delete(
                    f"{PREFIX}/auth/tokens/{UNKNOWN}", headers=auth_csrf
                )
                assert r_del_tok_404.status_code == 404
                assert_conforms(contract, r_del_tok_404)
                statuses.add(r_del_tok_404.status_code)

                # 6. DELETE /auth/sessions/{id} (204 + 404)
                r_del_s1 = await http.delete(f"{PREFIX}/auth/sessions/{s1_id}", headers=auth_csrf)
                assert r_del_s1.status_code == 204
                assert_conforms(contract, r_del_s1)
                statuses.add(r_del_s1.status_code)

                r_del_s_404 = await http.delete(
                    f"{PREFIX}/auth/sessions/{UNKNOWN}", headers=auth_csrf
                )
                assert r_del_s_404.status_code == 404
                assert_conforms(contract, r_del_s_404)
                statuses.add(r_del_s_404.status_code)

                # 7. PUT /auth/password (401 + 422 + 204)
                r_pw_401 = await http.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": f"bad-{secrets.token_hex(8)}", "new_password": pw2},
                    headers=auth_csrf,
                )
                assert r_pw_401.status_code == 401
                assert_conforms(contract, r_pw_401)
                statuses.add(r_pw_401.status_code)

                r_pw_422 = await http.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": pw1, "new_password": "password1234"},
                    headers=auth_csrf,
                )
                assert r_pw_422.status_code == 422
                assert_conforms(contract, r_pw_422)
                statuses.add(r_pw_422.status_code)

                r_pw = await http.put(
                    f"{PREFIX}/auth/password",
                    json={"current_password": pw1, "new_password": pw2},
                    headers=auth_csrf,
                )
                assert r_pw.status_code == 204
                assert_conforms(contract, r_pw)
                statuses.add(r_pw.status_code)

                # 8. POST /auth/logout (204)
                r_logout = await http.post(f"{PREFIX}/auth/logout", headers=auth_csrf)
                assert r_logout.status_code == 204
                assert_conforms(contract, r_logout)
                statuses.add(r_logout.status_code)

                # 9. POST /auth/login throttle -> 429 with Retry-After conforms to contract
                http.cookies.clear()
                for _ in range(ACCOUNT_LIMIT):
                    await http.post(
                        f"{PREFIX}/auth/login",
                        json={
                            "username": "throttle-target",
                            "password": f"x-{secrets.token_hex(8)}",
                        },
                        headers=csrf,
                    )
                r_429 = await http.post(
                    f"{PREFIX}/auth/login",
                    json={"username": "throttle-target", "password": f"x-{secrets.token_hex(8)}"},
                    headers=csrf,
                )
                assert r_429.status_code == 429
                assert_conforms(contract, r_429)
                statuses.add(r_429.status_code)

                assert statuses == {200, 201, 204, 401, 403, 404, 409, 422, 429, 503}
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_users_and_audit_log_operations_conform(
        self, tmp_path: Path, contract: dict[str, Any]
    ) -> None:
        """All 6 /users* and /audit-log operations and error statuses conform to openapi.yaml."""
        db_path = tmp_path / "users-audit-contract.db"
        writer = create_station_engine(db_path)
        async with writer.connect() as conn:
            await conn.exec_driver_sql("SELECT 1")
        reader = create_station_engine(db_path, read_only=True)
        writers = async_sessionmaker(writer, class_=AsyncSession, expire_on_commit=False)
        csrf = {CSRF_HEADER: "1"}
        merge_patch = {"Content-Type": "application/merge-patch+json"}
        statuses: set[int] = set()
        try:
            admin_pw = f"contract-adm-{secrets.token_hex(12)}"
            admin = User(
                username="owner",
                password_hash=await hash_password(admin_pw),
                role="admin",
                active=True,
            )
            async with write(writers) as db:
                db.add(admin)
                await db.flush()
                _, admin_cookie = create_session(db, admin)
                _, admin_token = create_personal_token(db, admin, name="adm-tok", role="admin")

            auth_read = {"Cookie": f"{HTTP_SESSION_COOKIE_NAME}={admin_cookie}"}
            auth_write = {**csrf, **auth_read}
            bearer = {"Authorization": f"Bearer {admin_token}"}

            app = create_app(
                ApiSettings(API_STORAGE_PATH=tmp_path),
                engine=reader,
                auth_writer=writer,
                status_source=StaticStatus(beats=[]),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://station.local"
            ) as http:
                # 1. GET /users (401 + 200 + 422)
                for r in (
                    await http.get(f"{PREFIX}/users"),
                    await http.get(f"{PREFIX}/users", params={"limit": 1}, headers=auth_read),
                    await http.get(f"{PREFIX}/users", params={"limit": 0}, headers=auth_read),
                ):
                    assert_conforms(contract, r)
                    statuses.add(r.status_code)

                # 2. POST /users (403 session_required + 422 + 201 + 409)
                r_post_403 = await http.post(
                    f"{PREFIX}/users",
                    json={
                        "username": "nope",
                        "password": f"pw-{secrets.token_hex(12)}",
                        "role": "viewer",
                    },
                    headers=bearer,
                )
                assert r_post_403.status_code == 403
                assert_conforms(contract, r_post_403)
                statuses.add(r_post_403.status_code)

                r_post_422 = await http.post(
                    f"{PREFIX}/users",
                    json={"username": "weak", "password": "z" * 16, "role": "viewer"},
                    headers=auth_write,
                )
                assert r_post_422.status_code == 422
                assert_conforms(contract, r_post_422)
                statuses.add(r_post_422.status_code)

                r_post = await http.post(
                    f"{PREFIX}/users",
                    json={
                        "username": "reviewer",
                        "password": f"pw-{secrets.token_hex(12)}",
                        "display_name": "Reviewer",
                        "role": "operator",
                        "language": "de",
                    },
                    headers=auth_write,
                )
                assert r_post.status_code == 201
                assert_conforms(contract, r_post)
                statuses.add(r_post.status_code)
                rev_id = r_post.json()["id"]

                r_post_409 = await http.post(
                    f"{PREFIX}/users",
                    json={
                        "username": "reviewer",
                        "password": f"pw-{secrets.token_hex(12)}",
                        "role": "viewer",
                    },
                    headers=auth_write,
                )
                assert r_post_409.status_code == 409
                assert_conforms(contract, r_post_409)
                statuses.add(r_post_409.status_code)

                # Create a second user with no reviews for 204 DELETE.
                r_post_del = await http.post(
                    f"{PREFIX}/users",
                    json={
                        "username": "removable",
                        "password": f"pw-{secrets.token_hex(12)}",
                        "role": "viewer",
                    },
                    headers=auth_write,
                )
                assert r_post_del.status_code == 201
                del_id = r_post_del.json()["id"]

                # 3. GET /users/{user_id} (200 + 404)
                for r in (
                    await http.get(f"{PREFIX}/users/{rev_id}", headers=auth_read),
                    await http.get(f"{PREFIX}/users/{UNKNOWN}", headers=auth_read),
                ):
                    assert_conforms(contract, r)
                    statuses.add(r.status_code)

                # 4. PATCH /users/{user_id} (200 + 404 + 409 last admin + 422)
                for r in (
                    await http.patch(
                        f"{PREFIX}/users/{rev_id}",
                        json={"display_name": "Reviewer Updated", "language": None},
                        headers={**merge_patch, **auth_write},
                    ),
                    await http.patch(
                        f"{PREFIX}/users/{UNKNOWN}",
                        json={"display_name": "Ghost"},
                        headers={**merge_patch, **auth_write},
                    ),
                    await http.patch(
                        f"{PREFIX}/users/{admin.id}",
                        json={"active": False},
                        headers={**merge_patch, **auth_write},
                    ),
                    await http.patch(
                        f"{PREFIX}/users/{rev_id}",
                        json={},
                        headers={**merge_patch, **auth_write},
                    ),
                ):
                    assert_conforms(contract, r)
                    statuses.add(r.status_code)

                # Attach a reviewed detection to `reviewer` so DELETE returns 409 user_has_reviews.
                st = Station(writer)
                mic = microphone()
                sp = species("Turdus merula", {"en": "Eurasian Blackbird"})
                rec = recording(mic)
                det = detection(
                    rec,
                    sp,
                    review_state="confirmed",
                    reviewed_at=T0,
                    reviewed_by=uuid.UUID(rev_id),
                )
                await st.add(mic, sp)
                await st.add(rec)
                await st.detect(det)

                # 5. DELETE /users/{user_id} (409 conflict + 409 user_has_reviews + 404 + 204)
                r_del_last = await http.delete(f"{PREFIX}/users/{admin.id}", headers=auth_write)
                assert (r_del_last.status_code, r_del_last.json()["code"]) == (409, "conflict")
                assert_conforms(contract, r_del_last)

                r_del_rev = await http.delete(f"{PREFIX}/users/{rev_id}", headers=auth_write)
                assert (r_del_rev.status_code, r_del_rev.json()["code"]) == (
                    409,
                    "user_has_reviews",
                )
                assert_conforms(contract, r_del_rev)

                r_del_404 = await http.delete(f"{PREFIX}/users/{UNKNOWN}", headers=auth_write)
                assert r_del_404.status_code == 404
                assert_conforms(contract, r_del_404)

                r_del_204 = await http.delete(f"{PREFIX}/users/{del_id}", headers=auth_write)
                assert r_del_204.status_code == 204
                assert_conforms(contract, r_del_204)
                statuses.add(r_del_204.status_code)

                # 6. GET /audit-log (200 + filtered + 422)
                for params in (
                    {"limit": 10},
                    {"actor_id": str(admin.id), "action": "user."},
                    {"from": "2026-01-01T00:00:00Z", "to": "2027-01-01T00:00:00Z"},
                    {"from": "2026-12-11T12:00:00Z", "to": "2026-12-11T12:00:00Z"},
                ):
                    r_audit = await http.get(
                        f"{PREFIX}/audit-log", params=params, headers=auth_read
                    )
                    assert_conforms(contract, r_audit)
                    statuses.add(r_audit.status_code)

                assert statuses == {200, 201, 204, 401, 403, 404, 409, 422}
        finally:
            await reader.dispose()
            await writer.dispose()

    async def test_environment_operations_conform(
        self, client: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """Both /environment read operations conform when switched off (404) and on (200/422)."""
        statuses: set[int] = set()
        for path, params in (
            ("/environment/current", {}),
            (
                "/environment/observations",
                {"from": "2026-06-01T12:00:00Z", "to": "2026-06-01T13:00:00Z"},
            ),
        ):
            r_off = await client.get(PREFIX + path, params=params)
            assert (r_off.status_code, r_off.json()["code"]) == (404, "module_unavailable")
            assert_conforms(contract, r_off)
            statuses.add(r_off.status_code)

        await station.modules(weather=True)
        r_empty = await client.get(f"{PREFIX}/environment/current")
        assert r_empty.status_code == 200
        assert_conforms(contract, r_empty)

        sf = async_sessionmaker(station.engine, class_=AsyncSession, expire_on_commit=False)
        res = await write_observation_batch(
            sf,
            ObservationBatch(
                source=ObservationSource(
                    kind="provider_station",
                    provider="fixture_weather",
                    provider_id="FX-0001",
                    name="North Sea Buoy",
                    latitude=54.5,
                    longitude=4.5,
                    elevation_m=3.0,
                    distance_m=4200.0,
                    attribution="Fixture Weather Service (CC BY 4.0)",
                ),
                series=[
                    ObservationSeries(
                        quantity="air_temperature",
                        unit="Cel",
                        aggregation="mean",
                        interval_s=600,
                        height_m=2.0,
                        observations=[
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 10, tzinfo=UTC),
                                value=18.5,
                                quality="checked",
                            ),
                            ObservationValue(
                                observed_at=datetime(2026, 6, 1, 12, 20, tzinfo=UTC),
                                value=19.5,
                                quality="unchecked",
                            ),
                        ],
                    )
                ],
                fetch=FetchRecord(
                    window_from_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
                    window_to_at=datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
                    fetched_at=datetime(2026, 6, 1, 13, 5, tzinfo=UTC),
                    adapter="fixture_adapter",
                    adapter_version="0.1.0",
                    library="fixture_lib",
                    library_version="1.0.0",
                    options={},
                    row_count=2,
                    outcome="success",
                ),
            ),
            pause_s=0.0,
        )

        for path, params in (
            ("/environment/current", {}),
            (
                "/environment/observations",
                {"from": "2026-06-01T12:00:00Z", "to": "2026-06-01T13:00:00Z"},
            ),
            (
                "/environment/observations",
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "bucket": "hour",
                    "timezone": "Europe/Berlin",
                    "quantity": "air_temperature",
                    "source_id": str(res.source_id),
                },
            ),
            (
                "/environment/observations",
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "bucket": "day",
                },
            ),
            (
                "/environment/observations",
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T12:00:00Z",
                },
            ),
            (
                "/environment/observations",
                {
                    "from": "2026-06-01T12:00:00Z",
                    "to": "2026-06-01T13:00:00Z",
                    "quantity": "unknown_qty",
                },
            ),
        ):
            response = await client.get(PREFIX + path, params=params)
            assert_conforms(contract, response)
            statuses.add(response.status_code)

        assert statuses == {200, 404, 422}
