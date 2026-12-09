"""Integration tests: ``PATCH /settings/{section}``.

A merge patch of one served section, judged against the section's model,
conditional on the ``ETag`` of ``GET /settings/{section}``, behind the API's
write switch.  The services watch the row's ``revision`` (ADR-0031), so the
tests check that a change raises it, that a patch that changes nothing
leaves it, and that no other section's row moves.
"""

import shutil
import sqlite3
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
import structlog
import yaml
from silvasonic.api.auth import Principal, authenticate
from silvasonic.api.deps import get_session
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
    headers = await station.bearer_headers("admin")
    app, engines = _app(status, workspace, tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://station", headers=headers
    ) as http:
        yield http
    for engine in engines:
        await engine.dispose()


def _url(section: str) -> str:
    return f"/api/v1/settings/{section}"


class Usage(NamedTuple):
    """What ``shutil.disk_usage`` returns, in bytes."""

    total: int
    used: int
    free: int


class Disk:
    """The recordings' filesystem as ``shutil.disk_usage`` reports it; the test sets its use."""

    def __init__(self) -> None:
        """At 50 % of a million bytes, root's reserve left out."""
        self.used_percent: float | None = 50.0

    def __call__(self, path: object) -> Usage:
        """Answer as ``shutil.disk_usage``, or fail as a missing mount does."""
        if self.used_percent is None:
            raise FileNotFoundError(path)
        used = round(self.used_percent * 10_000)
        return Usage(1_050_000, used, 1_000_000 - used)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    """The disk the deletion check measures."""
    measured = Disk()
    monkeypatch.setattr(shutil, "disk_usage", measured)
    return measured


async def _rows(station: Station) -> dict[str, tuple[Any, int]]:
    """Every stored section: its value and revision."""
    async with station.engine.connect() as connection:
        rows = await connection.execute(
            select(SettingsSection.section, SettingsSection.value, SettingsSection.revision)
        )
        return {row.section: (row.value, row.revision) for row in rows}


async def _patch(
    http: httpx.AsyncClient,
    section: str,
    body: Any,
    etag: str | None = None,
    *,
    confirm: bool = False,
) -> httpx.Response:
    headers = dict(MERGE_PATCH)
    if etag is None:
        etag = (await http.get(_url(section))).headers["etag"]
    if etag:
        headers["If-Match"] = etag
    params = {"confirm": "true"} if confirm else None
    return await http.patch(_url(section), json=body, headers=headers, params=params)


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

    async def test_storage_thresholds_raised(
        self, writable: httpx.AsyncClient, seeded: Station, disk: Disk
    ) -> None:
        """Thresholds that only rise delete nothing new: no confirmation asked."""
        disk.used_percent = 72.0
        body = {"warning_percent": 85, "critical_percent": 90, "emergency_percent": 95}
        response = await _patch(writable, "storage", body)
        assert response.status_code == 200, response.text
        stored = (await _rows(seeded))["storage"][0]
        assert stored == {**SEEDED["storage"], **body}

    async def test_lowered_threshold_the_disk_does_not_reach(
        self, writable: httpx.AsyncClient, seeded: Station, disk: Disk
    ) -> None:
        """Lowered, but still above the disk's use: taken without confirmation."""
        disk.used_percent = 55.0
        response = await _patch(writable, "storage", {"warning_percent": 60})
        assert response.status_code == 200, response.text

    async def test_lowered_threshold_the_disk_reaches(
        self,
        writable: httpx.AsyncClient,
        seeded: Station,
        disk: Disk,
        contract: dict[str, Any],
    ) -> None:
        """409 ``would_delete_recordings`` with the disk's use; ``confirm`` goes ahead."""
        disk.used_percent = 65.0
        before = await _rows(seeded)
        body = {"warning_percent": 60, "critical_percent": 64}
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "storage", body)
        _assert_problem(response, 409, "would_delete_recordings")
        assert_conforms(contract, response)
        assert "65.0 %" in response.json()["detail"]
        assert [(e["pointer"], e["code"]) for e in response.json()["errors"]] == [
            ("/warning_percent", "would_delete_recordings"),
            ("/critical_percent", "would_delete_recordings"),
        ]
        assert _writes(logs) == []
        assert await _rows(seeded) == before

        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "storage", body, confirm=True)
        assert response.status_code == 200, response.text
        assert (await _rows(seeded))["storage"][0] == {**SEEDED["storage"], **body}
        assert _writes(logs)[0] == (
            "confirm",
            False,
            {
                "code": "would_delete_recordings",
                "fields": ["/warning_percent", "/critical_percent"],
                "used_percent": 65.0,
            },
        )

    @pytest.mark.parametrize(
        ("field", "value", "used"),
        [
            ("warning_percent", 60, 72.0),
            ("critical_percent", 75, 82.0),
            ("emergency_percent", 85, 92.0),
        ],
    )
    async def test_lowered_threshold_the_disk_is_already_above(
        self,
        writable: httpx.AsyncClient,
        seeded: Station,
        disk: Disk,
        field: str,
        value: int,
        used: float,
    ) -> None:
        """Above the old value and the new: retention deletes down to the new one, so 409."""
        disk.used_percent = used
        before = await _rows(seeded)
        response = await _patch(writable, "storage", {field: value})
        _assert_problem(response, 409, "would_delete_recordings")
        assert _first_error(response) == (f"/{field}", "would_delete_recordings")
        assert await _rows(seeded) == before

    @pytest.mark.parametrize(("used", "status"), [(70.03, 409), (70.01, 200)])
    async def test_use_is_compared_unrounded(
        self, writable: httpx.AsyncClient, seeded: Station, disk: Disk, used: float, status: int
    ) -> None:
        """The Janitor compares the unrounded use: 70.02 is reached at 70.03, not at 70.01.

        Rounded to 70.0, as the problem shows it, neither would reach it.
        """
        disk.used_percent = used
        response = await _patch(writable, "storage", {"critical_percent": 70.02})
        assert response.status_code == status, response.text
        if status == 409:
            assert "70.0 %" in response.json()["detail"]

    async def test_disk_that_cannot_be_measured(
        self, writable: httpx.AsyncClient, seeded: Station, disk: Disk
    ) -> None:
        """503 ``storage_unavailable``: a lowering is never let through unjudged."""
        disk.used_percent = None
        before = await _rows(seeded)
        response = await _patch(writable, "storage", {"warning_percent": 60})
        _assert_problem(response, 503, "storage_unavailable")
        assert "retry-after" not in response.headers
        assert await _rows(seeded) == before

    async def test_confirmed_on_a_disk_that_cannot_be_measured(
        self, writable: httpx.AsyncClient, seeded: Station, disk: Disk
    ) -> None:
        """With ``confirm`` the change goes ahead; the audit line names every lowered field."""
        disk.used_percent = None
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "storage", {"warning_percent": 60}, confirm=True)
        assert response.status_code == 200, response.text
        assert _writes(logs) == [
            (
                "confirm",
                False,
                {
                    "code": "would_delete_recordings",
                    "fields": ["/warning_percent"],
                    "used_percent": None,
                },
            ),
            ("warning_percent", 70.0, 60),
        ]

    async def test_detection_horizon(
        self, writable: httpx.AsyncClient, seeded: Station, contract: dict[str, Any]
    ) -> None:
        """A shorter horizon is 409 ``would_delete_detections`` until confirmed; off is not."""
        before = await _rows(seeded)
        response = await _patch(writable, "storage", {"detection_max_age_days": 365})
        _assert_problem(response, 409, "would_delete_detections")
        assert_conforms(contract, response)
        assert await _rows(seeded) == before
        with structlog.testing.capture_logs() as logs:
            response = await _patch(
                writable, "storage", {"detection_max_age_days": 365}, confirm=True
            )
        assert response.status_code == 200, response.text
        assert _writes(logs)[0] == (
            "confirm",
            False,
            {
                "code": "would_delete_detections",
                "fields": ["/detection_max_age_days"],
                "used_percent": None,
            },
        )
        response = await _patch(writable, "storage", {"detection_max_age_days": 0})
        assert response.status_code == 200, response.text
        stored = (await _rows(seeded))["storage"][0]
        assert stored == {**SEEDED["storage"], "detection_max_age_days": 0}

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
        assert response.headers["etag"] == (await writable.get(_url("recording"))).headers["etag"]

    async def test_answer_needs_no_read_after_the_commit(
        self, seeded: Station, status: StaticStatus, workspace: Path, tmp_path: Path
    ) -> None:
        """A failing read session cannot turn a stored change into an error."""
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
            response = await _patch(http, "bats", {"trigger_threshold_db": 23}, "*")
        for engine in engines:
            await engine.dispose()
        assert response.status_code == 200, response.text
        assert response.json()["trigger_threshold_db"] == 23
        revision = (await _rows(seeded))["bats"][1]
        assert response.headers["etag"].startswith(f'"{revision}-')

    async def test_an_invalid_section_is_repaired(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """The tag of the invalid version lets a patch store a section that validates."""
        broken = {**SEEDED["bats"], "trigger_threshold_db": 2}
        await station.add(SettingsSection(section="bats", value=broken))
        reading = await writable.get(_url("bats"))
        assert reading.status_code == 409
        etag = reading.headers["etag"]

        response = await _patch(writable, "bats", {"min_confidence": 0.6}, etag)
        _assert_problem(response, 422, "validation_failed")
        assert _first_error(response) == ("/trigger_threshold_db", "out_of_range")

        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "bats", {"trigger_threshold_db": 23}, etag)
        assert response.status_code == 200, response.text
        assert (await _rows(station))["bats"][0]["trigger_threshold_db"] == 23
        assert _writes(logs) == [("", "invalid", "repaired"), ("trigger_threshold_db", 2, 23)]

    async def test_a_repair_without_a_changed_value_is_logged(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """A stored list replaced by the defaults leaves an audit line, though no value moved."""
        await station.add(SettingsSection(section="recording", value=[1, 2]))
        etag = (await writable.get(_url("recording"))).headers["etag"]
        with structlog.testing.capture_logs() as logs:
            response = await _patch(writable, "recording", {"max_microphones": 5}, etag)
        assert response.status_code == 200, response.text
        assert _writes(logs) == [("", "discarded", "repaired")]

    async def test_an_old_row_gains_every_field(
        self, writable: httpx.AsyncClient, station: Station
    ) -> None:
        """A row that lacks fields is stored whole once a patch changes it (ADR-0039 §2)."""
        await station.add(SettingsSection(section="sync", value={"poll_interval_s": 30}))
        response = await _patch(writable, "sync", {"bandwidth_limit_bytes_per_s": 2048})
        assert response.status_code == 200, response.text
        stored = (await _rows(station))["sync"][0]
        assert set(stored) == set(SEEDED["sync"])
        assert stored["archive"]["analysis_wait_h"] == 24.0
        assert stored["bandwidth_limit_bytes_per_s"] == 2048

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
            ("bats", [1], "", "invalid_type"),
            ("bats", {"trigger_threshold_db": "23"}, "/trigger_threshold_db", "invalid_type"),
            ("bats", {"trigger_threshold_db": True}, "/trigger_threshold_db", "invalid_type"),
            ("bats", {"trigger_threshold_db": 2}, "/trigger_threshold_db", "out_of_range"),
            ("bats", {"thread_count": None}, "/thread_count", "invalid_type"),
            ("bats", {"trigger": 20}, "/trigger", "invalid"),
            ("recording", {"auto_enrollment": "yes"}, "/auto_enrollment", "invalid_type"),
            ("birdnet", {"model": "birdnet-9"}, "/model", "not_allowed"),
            ("storage", {"index_interval_s": 1}, "/index_interval_s", "not_allowed"),
            ("storage", {"warning_percent": 49}, "/warning_percent", "out_of_range"),
            ("storage", {"emergency_percent": 96}, "/emergency_percent", "out_of_range"),
            ("storage", {"detection_max_age_days": 7}, "/detection_max_age_days", "out_of_range"),
            ("sync", {"archive": {"release_silent": []}}, "/archive/release_silent", "not_allowed"),
            ("sync", {"window": {"start": "22:00", "end": "22:00"}}, "/window", "invalid"),
            ("recording", {"max_microphones": 33}, "/max_microphones", "out_of_range"),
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
            "below-operator-floor",
            "above-operator-cap",
            "short-horizon",
            "held-release-silent",
            "empty-window",
            "too-many-microphones",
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
        headers = await seeded.bearer_headers("admin")
        app, engines = _app(status, workspace, tmp_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://station", headers=headers
        ) as http:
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
