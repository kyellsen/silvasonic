"""Integration tests: ``PATCH /microphones/{microphone_id}``.

A merge patch of the name, the switch, the enrolment and the profile,
conditional on the ``ETag`` of ``GET /microphones/{microphone_id}``, behind
the API's write switch.  The Controller reads the row in its reconcile loop;
what it does with a change is shown in the Controller's own tests
(``test_reconciler_microphone_writes.py``).  Here: only the patched row
changes, and only in the four fields a client writes.
"""

import json
import sqlite3
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.api.auth import Principal, authenticate
from silvasonic.api.deps import get_session
from silvasonic.core.database import session as database_session
from silvasonic.core.database.models import Microphone
from sqlalchemy import select, update

from ._factories import StaticStatus, Station, microphone, profile, recording
from .test_contract import CONTRACT_FILE, assert_conforms
from .test_module_writes import _app

MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}
SLUG = "ultramic_384_evo"
OTHER_SLUG = "generic_usb"

#: Every column of a microphone row, to show what a write leaves alone.
COLUMNS = tuple(column.key for column in Microphone.__table__.columns)


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


@pytest.fixture
async def writable(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes on, on a station with two profiles."""
    await station.add(profile(SLUG), profile(OTHER_SLUG))
    headers = await station.bearer_headers("admin")
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://station", headers=headers
    ) as http:
        yield http
    for engine in engines:
        await engine.dispose()


def _url(microphone_id: uuid.UUID | str) -> str:
    return f"/api/v1/microphones/{microphone_id}"


async def _added(station: Station, **values: Any) -> Microphone:
    mic = microphone(**values)
    await station.add(mic)
    return mic


async def _row(station: Station, microphone_id: uuid.UUID) -> dict[str, Any]:
    """The stored row, every column."""
    async with station.engine.connect() as connection:
        row = (
            await connection.execute(
                select(*Microphone.__table__.columns).where(Microphone.id == microphone_id)
            )
        ).one()
    return {key: getattr(row, key) for key in COLUMNS}


async def _patch(
    http: httpx.AsyncClient, microphone_id: uuid.UUID | str, body: Any, etag: str | None = None
) -> httpx.Response:
    headers = dict(MERGE_PATCH)
    if etag is None:
        etag = (await http.get(_url(microphone_id))).headers["etag"]
    if etag:
        headers["If-Match"] = etag
    return await http.patch(_url(microphone_id), json=body, headers=headers)


def _writes(logs: Sequence[Mapping[str, Any]]) -> list[tuple[str, Any, Any]]:
    return [
        (entry["field"], entry["old"], entry["new"])
        for entry in logs
        if entry.get("event") == "api.write"
    ]


def _assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == code


@pytest.mark.integration
class TestUpdateMicrophone:
    """Name, switch, enrolment and a first profile: stored, audited, answered."""

    async def test_enrol_a_microphone_without_a_profile(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """The cheap microphone: a profile and ``enrolled`` in one change."""
        mic = await _added(station, enrollment_state="pending", profile_slug=None)
        before = await _row(station, mic.id)
        stale = (await writable.get(_url(mic.id))).headers["etag"]
        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable, mic.id, {"profile_slug": SLUG, "enrollment_state": "enrolled"}
            )
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        body = response.json()
        assert (body["profile_slug"], body["enrollment_state"]) == (SLUG, "enrolled")
        assert body["capture"]["sample_rate_hz"] == 384000
        assert response.headers["etag"] != stale
        assert response.headers["etag"] == (await writable.get(_url(mic.id))).headers["etag"]
        assert _writes(logs) == [
            ("enrollment_state", "pending", "enrolled"),
            ("profile_slug", None, SLUG),
        ]
        after = await _row(station, mic.id)
        assert after == {**before, "profile_slug": SLUG, "enrollment_state": "enrolled"}

    async def test_rename_and_switch_off(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """The name is tidied; ``enabled: false`` is stored as the desired state."""
        mic = await _added(station, profile_slug=SLUG)
        before = await _row(station, mic.id)
        response = await _patch(writable, mic.id, {"name": "  Teich ", "enabled": False})
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        assert (response.json()["name"], response.json()["enabled"]) == ("Teich", False)
        assert await _row(station, mic.id) == {**before, "name": "Teich", "enabled": False}

    async def test_other_microphones_are_untouched(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """Every change to one microphone leaves every column of the others as it was."""
        target = await _added(station, enrollment_state="pending", profile_slug=None)
        others = [
            await _added(station, profile_slug=SLUG),
            await _added(station, profile_slug=OTHER_SLUG, enabled=False),
            await _added(station, connection_state="disconnected", enrollment_state="pending"),
        ]
        before = [await _row(station, other.id) for other in others]
        for body in (
            {"name": "Hecke"},
            {"profile_slug": SLUG, "enrollment_state": "enrolled"},
            {"enabled": False},
            {"enabled": True},
            {"enrollment_state": "ignored"},
        ):
            response = await _patch(writable, target.id, body)
            assert response.status_code == 200, (body, response.text)
        assert [await _row(station, other.id) for other in others] == before

    async def test_unchanged_patch_logs_nothing(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """Values equal to the stored ones change nothing, not even the tag."""
        mic = await _added(station, profile_slug=SLUG, name="Teich")
        etag = (await writable.get(_url(mic.id))).headers["etag"]
        before = await _row(station, mic.id)
        body = {"name": "Teich", "enabled": True, "enrollment_state": "enrolled"}
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, {**body, "profile_slug": SLUG}, etag)
        assert response.status_code == 200, response.text
        assert response.headers["etag"] == etag
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    async def test_null_profile_without_one_changes_nothing(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """``profile_slug: null`` on a microphone without a profile is no change."""
        mic = await _added(station, enrollment_state="pending", profile_slug=None)
        response = await _patch(writable, mic.id, {"profile_slug": None})
        assert response.status_code == 200, response.text
        assert response.json()["profile_slug"] is None

    async def test_disconnected_microphone_is_writable(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """The desired state of an unplugged microphone waits for it."""
        mic = await _added(station, connection_state="disconnected", enrollment_state="pending")
        response = await _patch(
            writable, mic.id, {"profile_slug": SLUG, "enrollment_state": "enrolled"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["connection_state"] == "disconnected"

    async def test_back_to_pending(self, writable: httpx.AsyncClient, station: Station) -> None:
        """An enrolled microphone may go back to ``pending``; it keeps its profile."""
        mic = await _added(station, profile_slug=SLUG)
        before = await _row(station, mic.id)
        response = await _patch(writable, mic.id, {"enrollment_state": "pending"})
        assert response.status_code == 200, response.text
        assert response.json()["enrollment_state"] == "pending"
        assert await _row(station, mic.id) == {**before, "enrollment_state": "pending"}

    @pytest.mark.parametrize(
        ("available", "state", "reason"),
        [(True, "failed", "no_heartbeat"), (False, "unknown", None)],
        ids=["heartbeats-read", "heartbeats-unavailable"],
    )
    async def test_recording_state_right_after_enabling(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        contract: dict[str, Any],
        available: bool,
        state: str,
        reason: str | None,
    ) -> None:
        """The answer is read before the Controller acts: no Recorder has reported yet."""
        mic = await _added(station, profile_slug=SLUG, enabled=False)
        assert (await writable.get(_url(mic.id))).json()["recording"]["state"] == "stopped"
        status.available = available
        response = await _patch(writable, mic.id, {"enabled": True}, "*")
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        recording = response.json()["recording"]
        assert (recording["state"], recording.get("failure_reason")) == (state, reason)

    async def test_answer_needs_no_read_after_the_commit(
        self, station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
    ) -> None:
        """A failing read session cannot turn a stored change into an error."""
        mic = await _added(station, name="Teich")
        app, engines = _app(status, workspace, tmp_path)

        async def broken() -> AsyncIterator[Any]:
            raise RuntimeError("read engine down")
            yield  # pragma: no cover - makes this a generator dependency

        app.dependency_overrides[get_session] = broken
        app.dependency_overrides[authenticate] = lambda: Principal(
            kind="token", role="admin", owner_type="user"
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            response = await _patch(http, mic.id, {"name": "Hecke"}, "*")
        for engine in engines:
            await engine.dispose()
        assert response.status_code == 200, response.text
        assert response.json()["name"] == "Hecke"
        assert (await _row(station, mic.id))["name"] == "Hecke"

    async def test_get_names_the_version(
        self, client: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """``GET`` carries the tag a change names, with writes off too."""
        mic = await _added(station)
        response = await client.get(_url(mic.id))
        assert response.status_code == 200
        assert_conforms(contract, response)
        assert response.headers["etag"].startswith('"')


@pytest.mark.integration
class TestRefused:
    """What the station refuses, before anything is stored."""

    @pytest.mark.parametrize("body", [{"name": "x"}, {"name": ""}], ids=["valid", "invalid"])
    async def test_writes_off(
        self,
        client: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """403 ``writes_disabled`` before the body is judged; nothing stored."""
        mic = await _added(station)
        before = await _row(station, mic.id)
        response = await _patch(client, mic.id, body)
        _assert_problem(response, 403, "writes_disabled")
        assert_conforms(contract, response)
        assert await _row(station, mic.id) == before

    @pytest.mark.parametrize("header", [None, "", "  "], ids=["missing", "empty", "blank"])
    async def test_without_if_match(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        header: str | None,
    ) -> None:
        """428 ``precondition_required``; a header that names no version is none."""
        mic = await _added(station)
        before = await _row(station, mic.id)
        headers = dict(MERGE_PATCH) if header is None else {**MERGE_PATCH, "If-Match": header}
        response = await writable.patch(_url(mic.id), json={"name": "x"}, headers=headers)
        _assert_problem(response, 428, "precondition_required")
        assert_conforms(contract, response)
        assert await _row(station, mic.id) == before

    async def test_stale_etag(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """412 after another client's change; the current tag comes along."""
        mic = await _added(station)
        stale = (await writable.get(_url(mic.id))).headers["etag"]
        await _patch(writable, mic.id, {"name": "first"})
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, {"name": "second"}, stale)
        _assert_problem(response, 412, "precondition_failed")
        assert_conforms(contract, response)
        assert _writes(logs) == []
        assert response.headers["etag"] == (await writable.get(_url(mic.id))).headers["etag"]
        assert await _row(station, mic.id) == before

    async def test_scan_does_not_change_the_tag(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """The Controller's scan (connection, last seen, hardware) leaves the tag valid."""
        mic = await _added(station)
        etag = (await writable.get(_url(mic.id))).headers["etag"]
        async with station.engine.begin() as connection:
            await connection.execute(
                update(Microphone)
                .where(Microphone.id == mic.id)
                .values(connection_state="disconnected", hardware={"alsa_name": "other"})
            )
        assert (await _patch(writable, mic.id, {"name": "x"}, etag)).status_code == 200

    async def test_if_match_forms(self, writable: httpx.AsyncClient, station: Station) -> None:
        """A list naming the version matches; ``*`` any; a weak or unquoted tag does not."""
        mic = await _added(station)
        current = (await writable.get(_url(mic.id))).headers["etag"]
        for refused in (f"W/{current}", current.strip('"')):
            response = await _patch(writable, mic.id, {"name": "x"}, refused)
            _assert_problem(response, 412, "precondition_failed")
        assert (await _patch(writable, mic.id, {"name": "x"}, f'"0", {current}')).status_code == 200
        assert (await _patch(writable, mic.id, {"name": "y"}, "*")).status_code == 200

    async def test_unknown_microphone(
        self, writable: httpx.AsyncClient, contract: dict[str, Any]
    ) -> None:
        """404 ``not_found``."""
        response = await _patch(writable, uuid.uuid4(), {"name": "x"}, "*")
        _assert_problem(response, 404, "not_found")
        assert_conforms(contract, response)

    @pytest.mark.parametrize(
        ("stored", "body"),
        [
            ({"enabled": False}, {"profile_slug": OTHER_SLUG}),
            ({"enrollment_state": "pending"}, {"profile_slug": OTHER_SLUG}),
            ({"enabled": False}, {"profile_slug": None, "enrollment_state": "ignored"}),
            ({"enrollment_state": "ignored"}, {"profile_slug": None}),
        ],
        ids=["switched-off", "pending", "removed-and-ignored", "removed-while-ignored"],
    )
    async def test_profile_changes_before_the_first_recording(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        stored: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """No recording yet and nothing recording as stored: the profile may change."""
        mic = await _added(station, profile_slug=SLUG, **stored)
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, body)
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        assert await _row(station, mic.id) == {**before, **body}
        assert ("profile_slug", SLUG, body["profile_slug"]) in _writes(logs)

    @pytest.mark.parametrize("new", [OTHER_SLUG, None], ids=["other", "null"])
    async def test_profile_is_kept_after_a_recording(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        new: str | None,
    ) -> None:
        """409 ``profile_assigned``: its recordings were made with it, even switched off."""
        mic = await _added(station, profile_slug=SLUG, enabled=False, enrollment_state="pending")
        await station.add(recording(mic))
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, {"name": "x", "profile_slug": new})
        _assert_problem(response, 409, "profile_assigned")
        assert_conforms(contract, response)
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    @pytest.mark.parametrize(
        "body",
        [
            {"profile_slug": OTHER_SLUG},
            {"profile_slug": OTHER_SLUG, "enabled": False},
            {"profile_slug": None, "enrollment_state": "ignored"},
        ],
        ids=["change", "change-and-switch-off", "remove-and-ignore"],
    )
    async def test_profile_is_kept_while_recording(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """409 ``microphone_active``: the stored state decides, not the same patch."""
        mic = await _added(station, profile_slug=SLUG)
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, body)
        _assert_problem(response, 409, "microphone_active")
        assert_conforms(contract, response)
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    @pytest.mark.parametrize(
        ("stored", "body"),
        [
            ({"enabled": False}, {"profile_slug": None}),
            ({"enabled": False}, {"profile_slug": None, "enrollment_state": "pending"}),
            ({"enrollment_state": "pending"}, {"profile_slug": None}),
        ],
        ids=["enrolled", "set-pending", "stored-pending"],
    )
    async def test_a_profile_is_removed_only_when_ignored(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        stored: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """422 ``ignored_required``: a pending microphone without one gets it back from the scan."""
        mic = await _added(station, profile_slug=SLUG, **stored)
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == ("/profile_slug", "ignored_required")
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    async def test_rename_of_an_enrolled_microphone_without_profile(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """A state the scan left behind does not block a change of something else."""
        mic = await _added(station, profile_slug=None)
        response = await _patch(writable, mic.id, {"name": "Teich"})
        assert response.status_code == 200, response.text

    async def test_star_does_not_lift_the_lock(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """``If-Match: *`` passes the version, not the profile check: still 409."""
        mic = await _added(station, profile_slug=SLUG)
        before = await _row(station, mic.id)
        response = await _patch(writable, mic.id, {"profile_slug": OTHER_SLUG}, "*")
        _assert_problem(response, 409, "microphone_active")
        assert await _row(station, mic.id) == before

    async def test_profile_that_does_not_validate(
        self, writable: httpx.AsyncClient, station: Station, contract: dict[str, Any]
    ) -> None:
        """422 ``invalid_profile``: no Recorder could start with it, so it is not taken."""
        await station.add(profile("broken_profile", sample_rate_hz=0))
        mic = await _added(station, enrollment_state="pending", profile_slug=None)
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable, mic.id, {"profile_slug": "broken_profile", "enrollment_state": "enrolled"}
            )
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == ("/profile_slug", "invalid_profile")
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    @pytest.mark.parametrize(
        "body", [[], None, "Teich", 1], ids=["array", "null", "string", "number"]
    )
    async def test_body_that_is_no_object(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        body: Any,
    ) -> None:
        """A merge patch of a microphone is an object; anything else is 422."""
        mic = await _added(station)
        before = await _row(station, mic.id)
        headers = {**MERGE_PATCH, "If-Match": "*"}
        response = await writable.patch(_url(mic.id), content=json.dumps(body), headers=headers)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert await _row(station, mic.id) == before

    @pytest.mark.parametrize(
        ("stored", "body", "pointer", "code"),
        [
            ({}, {"profile_slug": "no_such_profile"}, "/profile_slug", "unknown_profile"),
            ({}, {"enrollment_state": "enrolled"}, "/enrollment_state", "profile_required"),
            (
                {},
                {"enrollment_state": "enrolled", "profile_slug": None},
                "/enrollment_state",
                "profile_required",
            ),
        ],
        ids=["unknown-profile", "enrolled-without-profile", "enrolled-with-null-profile"],
    )
    async def test_refused_against_the_station(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        stored: dict[str, Any],
        body: dict[str, Any],
        pointer: str,
        code: str,
    ) -> None:
        """422 for a change the stored state does not allow; nothing stored or logged."""
        mic = await _added(station, enrollment_state="pending", profile_slug=None, **stored)
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == (pointer, code)
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    @pytest.mark.parametrize(
        ("body", "pointer", "code"),
        [
            ({}, "", "required"),
            ({"name": ""}, "/name", "too_short"),
            ({"name": "   "}, "/name", "too_short"),
            ({"name": "x" * 101}, "/name", "too_long"),
            ({"name": None}, "/name", "invalid"),
            ({"name": 7}, "/name", "invalid_type"),
            ({"name": "Teich​Nord"}, "/name", "invalid_format"),
            ({"name": "Teich\nNord"}, "/name", "invalid_format"),
            ({"enabled": "true"}, "/enabled", "invalid_type"),
            ({"enabled": 1}, "/enabled", "invalid_type"),
            ({"enabled": None}, "/enabled", "invalid"),
            ({"enrollment_state": "active"}, "/enrollment_state", "not_allowed"),
            ({"enrollment_state": None}, "/enrollment_state", "invalid"),
            ({"profile_slug": "Not A Slug"}, "/profile_slug", "invalid_format"),
            ({"profile_slug": "a" * 101}, "/profile_slug", "too_long"),
            ({"profile_slug": 5}, "/profile_slug", "invalid_type"),
            ({"connection_state": "connected"}, "/connection_state", "invalid"),
            ({"capture": {"gain_db": 3}}, "/capture", "invalid"),
        ],
        ids=[
            "empty",
            "empty-name",
            "blank-name",
            "long-name",
            "null-name",
            "number-name",
            "zero-width-in-name",
            "newline-in-name",
            "string-enabled",
            "number-enabled",
            "null-enabled",
            "unknown-enrollment",
            "null-enrollment",
            "bad-slug",
            "long-slug",
            "number-slug",
            "read-only-field",
            "read-only-object",
        ],
    )
    async def test_invalid_body(
        self,
        writable: httpx.AsyncClient,
        station: Station,
        contract: dict[str, Any],
        body: dict[str, Any],
        pointer: str,
        code: str,
    ) -> None:
        """422 ``validation_failed``, the field named; nothing stored or logged."""
        mic = await _added(station)
        before = await _row(station, mic.id)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, mic.id, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        error = response.json()["errors"][0]
        assert (error["pointer"], error["code"]) == (pointer, code)
        assert _writes(logs) == []
        assert await _row(station, mic.id) == before

    async def test_database_busy(
        self,
        station: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
        contract: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another writer holding the database past the busy timeout: 503, nothing logged."""
        monkeypatch.setattr(database_session, "BUSY_TIMEOUT_MS", 200)
        mic = await _added(station)
        headers = await station.bearer_headers("admin")
        app, engines = _app(status, workspace, tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://station", headers=headers
        ) as http:
            etag = (await http.get(_url(mic.id))).headers["etag"]
            holder = sqlite3.connect(tmp_path / "silvasonic.db", isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            try:
                with structlog.testing.capture_logs() as logs:
                    response = await _patch(http, mic.id, {"name": "x"}, etag)
            finally:
                holder.rollback()
                holder.close()
        for engine in engines:
            await engine.dispose()
        _assert_problem(response, 503, "database_busy")
        assert_conforms(contract, response)
        assert response.headers["retry-after"] == "5"
        assert _writes(logs) == []
