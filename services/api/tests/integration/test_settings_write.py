"""Integration tests: ``PATCH /settings/{section}``.

A merge patch of one served section, judged against the section's model,
conditional on the ``ETag`` of ``GET /settings/{section}``, behind the API's
write switch.  The services watch the row's ``revision`` (ADR-0031), so the
tests check that a change raises it, that a patch that changes nothing
leaves it, and that no other section's row moves.
"""

import sqlite3
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
import yaml
from silvasonic.core.database import session as database_session
from silvasonic.core.database.models import SettingsSection
from sqlalchemy import select

from ._factories import StaticStatus, Station
from .test_contract import CONTRACT_FILE, assert_conforms
from .test_module_writes import _app

MERGE_PATCH = {"Content-Type": "application/merge-patch+json"}
SECRET = "enc:gAAAAsecret"

#: The rows the Controller's seeder writes, each with every field of its model.
SEEDED: dict[str, dict[str, Any]] = {
    "recording": {"auto_enrollment": True, "max_microphones": 5},
    "storage": {
        "warning_percent": 70.0,
        "critical_percent": 80.0,
        "emergency_percent": 90.0,
        "cleanup_interval_s": 60,
        "cleanup_batch_files": 50,
        "index_interval_s": 2.0,
        "detection_max_age_days": None,
        "detection_cleanup_batch_rows": 500,
        "wal_checkpoint_interval_s": 300,
    },
    "sync": {
        "poll_interval_s": 30,
        "bandwidth_limit_bytes_per_s": 1048576,
        "window": None,
        "archive": {
            "release_silent": [],
            "analysis_wait_h": 24.0,
            "budget_bytes": None,
            "budget_start": None,
            "budget_end": None,
        },
        "remote_type": "webdav",
        "remote_name": "silvasonic-remote",
        "remote_config": {"url": "https://example.org/dav", "pass": SECRET},
    },
    "birdnet": {
        "model": "birdnet-2.4",
        "min_confidence": 0.65,
        "clip_padding_s": 3.0,
        "overlap_s": 0.0,
        "sensitivity": 1.0,
        "thread_count": 1,
        "processing_order": "oldest_first",
    },
    "bats": {
        "min_confidence": 0.5,
        "clip_padding_s": 0.25,
        "thread_count": 1,
        "processing_order": "oldest_first",
        "trigger_threshold_db": 16.0,
        "trigger_min_frequency_hz": 9000.0,
    },
}


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    """The contract document."""
    loaded: dict[str, Any] = yaml.safe_load(CONTRACT_FILE.read_text(encoding="utf-8"))
    return loaded


@pytest.fixture
async def seeded(station: Station) -> Station:
    """A station whose every served section is stored as the seeder stores it."""
    await station.add(
        *(SettingsSection(section=name, value=value) for name, value in SEEDED.items())
    )
    return station


@pytest.fixture
async def writable(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """The API with writes on."""
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http
    for engine in engines:
        await engine.dispose()


def _url(section: str) -> str:
    return f"/api/v1/settings/{section}"


async def _rows(station: Station) -> dict[str, tuple[Any, int]]:
    """Every stored section: its value and revision."""
    async with station.engine.connect() as connection:
        rows = await connection.execute(
            select(SettingsSection.section, SettingsSection.value, SettingsSection.revision)
        )
        return {row.section: (row.value, row.revision) for row in rows}


async def _patch(
    http: httpx.AsyncClient, section: str, body: Any, etag: str | None = None
) -> httpx.Response:
    headers = dict(MERGE_PATCH)
    if etag is None:
        etag = (await http.get(_url(section))).headers["etag"]
    if etag:
        headers["If-Match"] = etag
    return await http.patch(_url(section), json=body, headers=headers)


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


def _first_error(response: httpx.Response) -> tuple[str, str]:
    error = response.json()["errors"][0]
    return error["pointer"], error["code"]


@pytest.mark.integration
class TestUpdateSection:
    """Fields changed, stored, versioned, audited and answered."""

    async def test_bats_threshold(
        self, writable: httpx.AsyncClient, seeded: Station, contract: dict[str, Any]
    ) -> None:
        """One field changes, its revision rises, no other section moves."""
        before = await _rows(seeded)
        stale = (await writable.get(_url("bats"))).headers["etag"]
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "bats", {"trigger_threshold_db": 23})
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        assert response.json()["trigger_threshold_db"] == 23
        assert response.headers["etag"] != stale
        assert response.headers["etag"] == (await writable.get(_url("bats"))).headers["etag"]
        assert _writes(logs) == [("trigger_threshold_db", 16.0, 23)]
        after = await _rows(seeded)
        assert after["bats"] == (
            {**SEEDED["bats"], "trigger_threshold_db": 23},
            before["bats"][1] + 1,
        )
        assert {k: v for k, v in after.items() if k != "bats"} == {
            k: v for k, v in before.items() if k != "bats"
        }

    async def test_storage_thresholds_together(
        self, writable: httpx.AsyncClient, seeded: Station
    ) -> None:
        """Thresholds that only rise together pass in one patch."""
        body = {"warning_percent": 85, "critical_percent": 90, "emergency_percent": 95}
        response = await _patch(writable, "storage", body)
        assert response.status_code == 200, response.text
        stored = (await _rows(seeded))["storage"][0]
        assert {key: stored[key] for key in body} == body
        assert stored["cleanup_interval_s"] == 60

    async def test_sync_window_and_archive(
        self, writable: httpx.AsyncClient, seeded: Station, contract: dict[str, Any]
    ) -> None:
        """Nested objects merge; the upload target and its secret stay as stored."""
        body = {
            "window": {"start": "22:00", "end": "05:00"},
            "archive": {
                "budget_bytes": 2_000_000_000_000,
                "budget_start": "2027-01-01",
                "budget_end": "2027-03-31",
            },
        }
        response = await _patch(writable, "sync", body)
        assert response.status_code == 200, response.text
        assert_conforms(contract, response)
        assert SECRET not in response.text
        response = await _patch(writable, "sync", {"window": {"end": "06:00"}})
        assert response.status_code == 200, response.text
        stored = (await _rows(seeded))["sync"][0]
        assert stored["window"] == {"start": "22:00", "end": "06:00"}
        assert stored["archive"]["analysis_wait_h"] == 24.0
        assert stored["archive"]["budget_end"] == "2027-03-31"
        assert stored["remote_config"] == SEEDED["sync"]["remote_config"]
        response = await _patch(writable, "sync", {"window": None})
        assert response.status_code == 200, response.text
        assert (await _rows(seeded))["sync"][0]["window"] is None

    async def test_unchanged_patch_writes_nothing(
        self, writable: httpx.AsyncClient, seeded: Station
    ) -> None:
        """Equal values: no revision, no log line, the same tag."""
        etag = (await writable.get(_url("birdnet"))).headers["etag"]
        before = await _rows(seeded)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "birdnet", {"min_confidence": 0.65}, etag)
        assert response.status_code == 200, response.text
        assert response.headers["etag"] == etag
        assert _writes(logs) == []
        assert await _rows(seeded) == before

    async def test_a_missing_row_is_written_whole(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """Without a row the defaults are patched and stored with every field."""
        response = await _patch(writable, "recording", {"max_microphones": 2})
        assert response.status_code == 200, response.text
        value, revision = (await _rows(station))["recording"]
        assert (value, revision) == ({"auto_enrollment": True, "max_microphones": 2}, 1)

    async def test_an_invalid_section_is_repaired(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """The tag of the invalid version lets a patch store a section that validates."""
        broken = {**SEEDED["storage"], "warning_percent": 0.7}
        await station.add(SettingsSection(section="storage", value=broken))
        reading = await writable.get(_url("storage"))
        assert reading.status_code == 409
        etag = reading.headers["etag"]

        response = await _patch(writable, "storage", {"critical_percent": 85}, etag)
        _assert_problem(response, 422, "validation_failed")
        assert _first_error(response) == ("/warning_percent", "out_of_range")

        response = await _patch(writable, "storage", {"warning_percent": 70}, etag)
        assert response.status_code == 200, response.text
        assert (await _rows(station))["storage"][0]["warning_percent"] == 70

    async def test_a_section_that_is_no_object_is_replaced(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """A stored list becomes the defaults with the patch, every field present."""
        await station.add(SettingsSection(section="recording", value=[1, 2]))
        etag = (await writable.get(_url("recording"))).headers["etag"]
        response = await _patch(writable, "recording", {"max_microphones": 5}, etag)
        assert response.status_code == 200, response.text
        assert (await _rows(station))["recording"][0] == {
            "auto_enrollment": True,
            "max_microphones": 5,
        }


@pytest.mark.integration
class TestRefused:
    """What the station refuses, before anything is stored."""

    @pytest.mark.parametrize(
        "body", [{"max_microphones": 2}, {"max_microphones": "x"}], ids=["valid", "invalid"]
    )
    async def test_writes_off(
        self,
        client: httpx.AsyncClient,
        seeded: Station,
        contract: dict[str, Any],
        body: dict[str, Any],
    ) -> None:
        """403 ``writes_disabled`` before the body is judged."""
        before = await _rows(seeded)
        response = await _patch(client, "recording", body)
        _assert_problem(response, 403, "writes_disabled")
        assert_conforms(contract, response)
        assert await _rows(seeded) == before

    @pytest.mark.parametrize("header", [None, "", " "], ids=["missing", "empty", "blank"])
    async def test_without_if_match(
        self,
        writable: httpx.AsyncClient,
        seeded: Station,
        contract: dict[str, Any],
        header: str | None,
    ) -> None:
        """428 ``precondition_required``."""
        headers = dict(MERGE_PATCH) if header is None else {**MERGE_PATCH, "If-Match": header}
        response = await writable.patch(_url("bats"), json={"thread_count": 2}, headers=headers)
        _assert_problem(response, 428, "precondition_required")
        assert_conforms(contract, response)

    async def test_stale_etag(
        self, writable: httpx.AsyncClient, seeded: Station, contract: dict[str, Any]
    ) -> None:
        """412 after another change, with the current tag; nothing stored or logged."""
        stale = (await writable.get(_url("bats"))).headers["etag"]
        await _patch(writable, "bats", {"thread_count": 2})
        before = await _rows(seeded)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "bats", {"thread_count": 3}, stale)
        _assert_problem(response, 412, "precondition_failed")
        assert_conforms(contract, response)
        assert _writes(logs) == []
        assert response.headers["etag"] == (await writable.get(_url("bats"))).headers["etag"]
        assert await _rows(seeded) == before

    async def test_any_version(self, writable: httpx.AsyncClient, seeded: Station) -> None:
        """``If-Match: *`` changes whatever is stored."""
        assert (await _patch(writable, "bats", {"thread_count": 2}, "*")).status_code == 200

    @pytest.mark.parametrize("section", ["station", "auth", "weather", "nonsense"])
    async def test_no_such_section(
        self, writable: httpx.AsyncClient, contract: dict[str, Any], section: str
    ) -> None:
        """404 for what this station serves no settings for; ``station`` is ``/station``."""
        response = await _patch(writable, section, {"name": "x"}, "*")
        _assert_problem(response, 404, "not_found")
        assert_conforms(contract, response)

    @pytest.mark.parametrize(
        ("section", "body", "pointer", "code"),
        [
            ("bats", {}, "", "required"),
            ("bats", [1], "", "invalid"),
            ("bats", {"trigger_threshold_db": "23"}, "/trigger_threshold_db", "invalid_type"),
            ("bats", {"trigger_threshold_db": True}, "/trigger_threshold_db", "invalid_type"),
            ("bats", {"trigger_threshold_db": 2}, "/trigger_threshold_db", "out_of_range"),
            ("bats", {"thread_count": None}, "/thread_count", "invalid_type"),
            ("bats", {"trigger": 20}, "/trigger", "invalid"),
            ("recording", {"auto_enrollment": "yes"}, "/auto_enrollment", "invalid_type"),
            ("birdnet", {"model": "birdnet-9"}, "/model", "not_allowed"),
            ("storage", {"index_interval_s": 1}, "/index_interval_s", "not_allowed"),
            ("storage", {"warning_percent": 85}, "", "invalid"),
            ("sync", {"poll_interval_s": 5}, "/poll_interval_s", "not_allowed"),
            ("sync", {"remote_config": {"url": "x"}}, "/remote_config", "not_allowed"),
            ("sync", {"window": {"start": "22:00"}}, "/window/end", "required"),
            ("sync", {"window": {"start": "22:00", "stop": "1"}}, "/window/stop", "invalid"),
            ("sync", {"archive": {"budget_bytes": 10}}, "/archive", "invalid"),
            (
                "sync",
                {"bandwidth_limit_bytes_per_s": 0},
                "/bandwidth_limit_bytes_per_s",
                "out_of_range",
            ),
        ],
        ids=[
            "empty",
            "not-an-object",
            "string-number",
            "boolean-number",
            "below-minimum",
            "null-not-nullable",
            "unknown-field",
            "string-boolean",
            "unknown-model",
            "read-only",
            "thresholds-out-of-order",
            "read-only-sync",
            "station-only",
            "window-without-end",
            "unknown-window-field",
            "budget-without-period",
            "zero-bandwidth",
        ],
    )
    async def test_invalid_body(
        self,
        writable: httpx.AsyncClient,
        seeded: Station,
        contract: dict[str, Any],
        section: str,
        body: Any,
        pointer: str,
        code: str,
    ) -> None:
        """422 ``validation_failed``, the field named; nothing stored or logged."""
        before = await _rows(seeded)
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, section, body)
        _assert_problem(response, 422, "validation_failed")
        assert_conforms(contract, response)
        assert _first_error(response) == (pointer, code)
        assert _writes(logs) == []
        assert await _rows(seeded) == before

    async def test_non_finite_number(self, writable: httpx.AsyncClient, seeded: Station) -> None:
        """``NaN`` (which Python's JSON reader accepts) never reaches the row."""
        etag = (await writable.get(_url("bats"))).headers["etag"]
        before = await _rows(seeded)
        response = await writable.patch(
            _url("bats"),
            content='{"trigger_threshold_db": NaN}',
            headers={**MERGE_PATCH, "If-Match": etag},
        )
        _assert_problem(response, 422, "validation_failed")
        assert _first_error(response) == ("/trigger_threshold_db", "invalid_type")
        assert await _rows(seeded) == before

    async def test_database_busy(
        self,
        seeded: Station,
        status: StaticStatus,
        workspace: Path,
        tmp_path: Path,
        contract: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another writer holding the database past the busy timeout: 503, nothing logged."""
        monkeypatch.setattr(database_session, "BUSY_TIMEOUT_MS", 200)
        app, engines = _app(status, workspace, tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
            etag = (await http.get(_url("bats"))).headers["etag"]
            holder = sqlite3.connect(tmp_path / "silvasonic.db", isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            try:
                with structlog.testing.capture_logs() as logs:
                    response = await _patch(http, "bats", {"thread_count": 2}, etag)
            finally:
                holder.rollback()
                holder.close()
        for engine in engines:
            await engine.dispose()
        _assert_problem(response, 503, "database_busy")
        assert_conforms(contract, response)
        assert response.headers["retry-after"] == "5"
        assert _writes(logs) == []
