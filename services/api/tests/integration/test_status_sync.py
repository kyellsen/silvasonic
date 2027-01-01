"""Integration tests: GET /station/status, /sync and /sync/uploads."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.core.database.models import SettingsSection

from ._factories import (
    T0,
    StaticStatus,
    Station,
    heartbeat,
    microphone,
    profile,
    recorder_heartbeat,
    recording,
    upload,
)

#: Thresholds no test machine's disk reaches, so the storage level stays normal.
CALM_STORAGE = {"warning_percent": 97.0, "critical_percent": 98.0, "emergency_percent": 99.0}


def _components(body: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    return {item["id"]: (item["state"], item.get("message")) for item in body["components"]}


def processor_heartbeat(**components: tuple[bool, str]) -> Any:
    """The Processor's heartbeat with health components ``name=(healthy, details)``."""
    return heartbeat(
        "processor",
        components={
            name: {"healthy": ok, "details": details, "required": True}
            for name, (ok, details) in components.items()
        },
        status="ok" if all(ok for ok, _ in components.values()) else "error",
    )


async def _sync_settings(station: Station, **values: Any) -> None:
    await station.add(SettingsSection(section="sync", value=values))


@pytest.mark.integration
class TestStationStatus:
    """One snapshot: recording, analysis, upload, storage, computer, components."""

    async def test_everything_running(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """A recording microphone and reporting services make the station ``ok``."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(birdnet=True, cloud_sync=False)
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        analysed = {"birdnet": {"state": "done", "detection_count": 0}}
        claimed = {"birdnet": {"state": "running", "claimed_at": "2026-11-09T06:02:00Z"}}
        await station.add(
            recording(mic, T0, analysis_state=analysed),
            recording(mic, T0 + timedelta(seconds=10), analysis_state=claimed),
            recording(mic, T0 + timedelta(seconds=20)),
            recording(mic, T0 - timedelta(days=1), deleted_at=T0, deletion_reason="retention"),
        )
        status.beats += [
            recorder_heartbeat(mic),
            processor_heartbeat(indexer=(True, "idle"), janitor=(True, "housekeeping")),
            heartbeat(
                "birdnet",
                components={"birdnet": {"healthy": True, "details": "polling"}},
            ),
            heartbeat("controller"),
        ]

        response = await client.get("/api/v1/station/status")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["state"] == "ok"
        assert body["clock"] == {"synced": True}
        assert body["recording"] == {
            "recording_count": 1,
            "expected_count": 1,
            "missing_count": 0,
            "last_segment_at": "2026-11-09T06:00:20Z",
        }
        assert body["analysis"] == {"pending_count": 2}
        assert body["sync"] == {"state": "disabled", "pending_count": None}  # no archive
        assert body["alerts"] == {"critical_count": 0, "warning_count": 0}
        assert body["storage"]["retention_level"] == "normal"
        assert body["resources"]["cpu_count"] >= 1
        assert body["resources"]["memory_total_bytes"] > 0
        assert body["uptime_s"] >= 0
        assert _components(body) == {
            f"capture:{mic.id}": ("running", None),
            "indexing": ("idle", "idle"),
            "retention": ("running", "housekeeping"),
            "sync": ("stopped", None),
            "birdnet": ("idle", "polling"),
            # Switched off, as a new station has it: no heartbeat expected
            "bats": ("stopped", None),
            "controller": ("running", None),
            "database": ("running", None),
            "api": ("running", None),
        }
        capture = next(item for item in body["components"] if item["kind"] == "capture")
        assert capture["microphone_id"] == str(mic.id)

    @pytest.mark.parametrize("location", [{}, {"latitude": 53.55}])
    async def test_birdnet_without_location(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        location: dict[str, float],
    ) -> None:
        """BirdNET switched on without a full location says ``no_location``; still ``ok``."""
        await station.identity(**({"latitude": None, "longitude": None} | location))
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(birdnet=True, cloud_sync=False)
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        status.beats += [
            recorder_heartbeat(mic),
            processor_heartbeat(indexer=(True, "idle"), janitor=(True, "housekeeping")),
            heartbeat("birdnet", components={"birdnet": {"healthy": True, "details": "polling"}}),
            heartbeat("controller"),
        ]

        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "ok"
        assert _components(body)["birdnet"] == ("idle", "no_location")

    async def test_expected_microphone_without_recorder_is_an_error(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Microphones are expected and none records: ``error``."""
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        status.beats.append(heartbeat("controller"))

        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "error"
        assert body["recording"]["recording_count"] == 0
        assert body["recording"]["expected_count"] == 1
        components = _components(body)
        assert components[f"capture:{mic.id}"] == ("failed", "no_heartbeat")
        assert components["indexing"] == ("failed", "no_heartbeat")
        assert components["birdnet"] == ("stopped", None)

    async def test_enabled_enrolled_disconnected_mic_degrades_with_reason_and_no_critical_alert(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """F3: unplugged enrolled+enabled mic degrades with named reason, no critical alert."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(birdnet=False, cloud_sync=False)
        await station.add(profile())
        connected_mic = microphone(hardware_id="0869-0389-CONN1", profile_slug="ultramic_384_evo")
        unplugged_mic = microphone(
            hardware_id="0869-0389-DISC1",
            profile_slug="ultramic_384_evo",
            enabled=True,
            enrollment_state="enrolled",
            connection_state="disconnected",
        )
        await station.add(connected_mic, unplugged_mic)
        status.beats += [
            recorder_heartbeat(connected_mic),
            processor_heartbeat(indexer=(True, "idle"), janitor=(True, "housekeeping")),
            heartbeat("controller"),
        ]

        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "degraded"
        assert body["recording"]["recording_count"] == 1
        assert body["recording"]["expected_count"] == 1
        assert body["alerts"] == {"critical_count": 0, "warning_count": 0}
        components = _components(body)
        assert components[f"capture:{connected_mic.id}"] == ("running", None)
        assert components[f"capture:{unplugged_mic.id}"] == ("stopped", "microphone_not_connected")

    async def test_one_of_two_connected_microphones_not_recording_is_error(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """F3: a connected, enrolled, enabled mic that does not record puts the station in error."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(birdnet=False, cloud_sync=False)
        await station.add(profile())
        good_mic = microphone(hardware_id="0869-0389-GOOD1", profile_slug="ultramic_384_evo")
        bad_mic = microphone(hardware_id="0869-0389-BAD1", profile_slug="ultramic_384_evo")
        await station.add(good_mic, bad_mic)
        status.beats += [
            recorder_heartbeat(good_mic),
            processor_heartbeat(indexer=(True, "idle"), janitor=(True, "housekeeping")),
            heartbeat("controller"),
        ]

        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "error"
        assert body["recording"]["recording_count"] == 1
        assert body["recording"]["expected_count"] == 2
        assert body["alerts"]["critical_count"] == 1

    async def test_without_microphones_or_status(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """No microphone to record with is ``degraded``; unreadable status is too."""
        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "degraded"
        assert body["clock"] == {"synced": None}
        assert body["recording"] == {
            "recording_count": 0,
            "expected_count": 0,
            "missing_count": 1,
            "last_segment_at": None,
        }
        assert _components(body)["capture:missing"] == ("stopped", "microphone_missing")

        await station.add(profile())
        await station.add(microphone(profile_slug="ultramic_384_evo"))
        status.available = False
        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "degraded"
        assert body["recording"]["missing_count"] == 0
        assert "capture:missing" not in _components(body)
        assert {state for state, _ in _components(body).values()} >= {"unknown"}
        assert _components(body)["controller"] == ("unknown", None)

    async def test_hardware_expected_microphones_drives_missing_count_and_component(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``/run/silvasonic-hardware/status.json`` sets the missing-microphone count (mic2 R2)."""
        import json

        from silvasonic.api.host import HostProbe

        monkeypatch.setattr(HostProbe, "uptime_s", staticmethod(lambda: 3600))
        hw_status = tmp_path / "hardware-status.json"
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(birdnet=False, cloud_sync=False)
        await station.add(profile())
        mic1 = microphone(hardware_id="0869-0389-ONE", profile_slug="ultramic_384_evo")
        await station.add(mic1)
        status.beats += [
            recorder_heartbeat(mic1),
            processor_heartbeat(indexer=(True, "idle"), janitor=(True, "idle")),
            heartbeat("controller"),
        ]

        # 1 of 2 expected microphones -> degraded with capture:missing and warning alert.
        hw_status.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": 2}}),
            encoding="utf-8",
        )
        body = (await client.get("/api/v1/station/status")).json()
        assert body["state"] == "degraded"
        assert body["recording"]["recording_count"] == 1
        assert body["recording"]["expected_count"] == 1
        assert body["recording"]["missing_count"] == 1
        assert _components(body)["capture:missing"] == ("stopped", "microphone_missing")
        assert body["alerts"] == {"critical_count": 0, "warning_count": 1}

        # Expectation of 0 never yields a missing microphone.
        hw_status.write_text(
            json.dumps({"schema_version": 1, "microphones": {"expected": 0}}),
            encoding="utf-8",
        )
        body_zero = (await client.get("/api/v1/station/status")).json()
        assert body_zero["state"] == "ok"
        assert body_zero["recording"]["missing_count"] == 0
        assert "capture:missing" not in _components(body_zero)
        assert body_zero["alerts"] == {"critical_count": 0, "warning_count": 0}

    async def test_unsynchronised_clock_degrades(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """A Recorder that reports an unsynchronised clock makes the station ``degraded``."""
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        status.beats += [
            recorder_heartbeat(mic, clock_synchronized=False),
            processor_heartbeat(indexer=(True, "idle"), janitor=(True, "idle")),
            heartbeat("controller"),
        ]
        body = (await client.get("/api/v1/station/status")).json()
        assert body["clock"] == {"synced": False}
        assert body["state"] == "degraded"

    async def test_storage_unmeasurable_is_a_503(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without the recordings' filesystem the status cannot be told."""
        from silvasonic.api.routes import storage

        def broken(path: object) -> None:
            raise OSError("no such mount")

        monkeypatch.setattr(storage.shutil, "disk_usage", broken)
        response = await client.get("/api/v1/station/status")
        assert response.status_code == 503
        assert response.json()["code"] == "storage_unavailable"


@pytest.mark.integration
class TestSync:
    """Upload state, queue, target and the attempts."""

    async def test_disabled_by_default(self, client: httpx.AsyncClient, station: Station) -> None:
        """Without a cloud_sync module there is no archive, so nothing waits."""
        mic = microphone()
        await station.add(mic)
        await station.add(recording(mic, T0), recording(mic, T0 + timedelta(seconds=10)))
        response = await client.get("/api/v1/sync")
        assert response.status_code == 200
        assert response.json() == {
            "enabled": False,
            "configured": False,
            "target_state": "off",
            "state": "disabled",
            "pending_count": None,
            "pending_bytes": None,
            "last_success_at": None,
            "last_connection_error_at": None,
            "last_error": None,
            "target": None,
            "archive": {
                "phase": "none",
                "budget_bytes": None,
                "used_bytes": 0,
                "allowance_bytes": None,
                "budget_start": None,
                "budget_end": None,
                "exhausted_on": None,
            },
        }

    async def test_target_state_and_unreachable_target(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Off, no target, set; only with a target the queue counts; connection errors show."""
        mic = microphone()
        first, second = recording(mic, T0), recording(mic, T0 + timedelta(seconds=10))
        await station.add(mic)
        await station.add(first, second)
        await station.modules(cloud_sync=True)
        body = (await client.get("/api/v1/sync")).json()
        assert (body["target_state"], body["pending_count"]) == ("no_target", None)
        status = (await client.get("/api/v1/station/status")).json()
        assert status["sync"]["pending_count"] is None

        await _sync_settings(station, remote_type="sftp", remote_config={"host": "nas"})
        unreachable = '{"duration_s": 30.0, "error": "dial tcp: i/o timeout", "kind": "connection"}'
        refused = '{"duration_s": 0.4, "error": "permission denied"}'
        await station.add(
            upload(first, T0 + timedelta(minutes=1)),
            upload(second, T0 + timedelta(minutes=2), success=False, error_message=refused),
            upload(second, T0 + timedelta(minutes=3), success=False, error_message=unreachable),
            upload(second, T0 + timedelta(minutes=4), success=False, error_message="plain text"),
        )
        body = (await client.get("/api/v1/sync")).json()
        assert body["target_state"] == "set"
        assert (body["pending_count"], body["pending_bytes"]) == (2, 2 * 7_680_044)
        assert body["last_success_at"] == "2026-11-09T06:01:00Z"
        assert body["last_connection_error_at"] == "2026-11-09T06:03:00Z"
        status = (await client.get("/api/v1/station/status")).json()
        assert status["sync"]["pending_count"] == 2
        assert body["last_error"] == {"time": "2026-11-09T06:04:00Z", "message": "plain text"}
        uploads = (await client.get("/api/v1/sync/uploads", params={"success": "false"})).json()
        assert [item["error_message"] for item in uploads["items"]] == [
            "plain text",
            "dial tcp: i/o timeout",
            "permission denied",
        ]

    async def test_target_without_secrets(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Encrypted values stay hidden; the URL and plain options are shown."""
        await station.modules(cloud_sync=True)
        await _sync_settings(
            station,
            remote_type="webdav",
            remote_config={
                "url": "https://cloud.example.org/remote.php/dav",
                "vendor": "nextcloud",
                "user": "enc:gAAAAAB",
                "pass": "enc:gAAAAAC",
                "bearer_token_command": "cat /secret",
            },
        )
        body = (await client.get("/api/v1/sync")).json()
        assert body["enabled"] is True
        assert body["configured"] is True
        assert body["state"] == "idle"
        assert body["target"] == {
            "type": "webdav",
            "url": "https://cloud.example.org/remote.php/dav",
            "path": None,
            "username": None,
            "has_secret": True,
            "options": {"vendor": "nextcloud"},
        }

    async def test_states(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Unconfigured, uploading, waiting for the window and failing."""
        await station.modules(cloud_sync=True)
        mic = microphone()
        old, new = recording(mic, T0, uploaded_at=T0), recording(mic, T0 + timedelta(seconds=10))
        await station.add(mic)
        await station.add(old, new)
        assert (await client.get("/api/v1/sync")).json()["state"] == "unconfigured"

        await _sync_settings(station, remote_type="s3", remote_config={"region": "eu"})
        await station.add(upload(old, T0 + timedelta(minutes=1)))
        body = (await client.get("/api/v1/sync")).json()
        assert body["state"] == "uploading"
        assert body["last_success_at"] == "2026-11-09T06:01:00Z"
        assert body["target"]["has_secret"] is False

        status.beats.append(
            processor_heartbeat(upload_worker=(False, "fatal: Missing encryption key"))
        )
        assert (await client.get("/api/v1/sync")).json()["state"] == "failing"
        status.beats.clear()

        await station.add(upload(new, T0 + timedelta(minutes=2), success=False))
        body = (await client.get("/api/v1/sync")).json()
        assert body["state"] == "failing"
        assert body["last_error"] == {
            "time": "2026-11-09T06:02:00Z",
            "message": "connection refused",
        }

    async def test_waiting_for_the_window(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Recordings wait while now is outside the daily window (an empty one here)."""
        await station.modules(cloud_sync=True)
        await _sync_settings(
            station,
            remote_type="sftp",
            remote_config={"host": "backup.example.org", "user": "station", "key_file": "/k"},
            window={"start": "03:00", "end": "03:00"},
        )
        mic = microphone()
        await station.add(mic)
        await station.add(recording(mic, T0))
        body = (await client.get("/api/v1/sync")).json()
        assert body["state"] == "waiting_for_window"
        assert body["target"]["url"] == "backup.example.org"
        assert body["target"]["username"] == "station"
        assert body["target"]["has_secret"] is True

    @pytest.mark.parametrize(
        "broken",
        [
            {"poll_interval_s": 0},
            {"window": {"start": "25:00", "end": "06:00"}},
            {"archive": {"budget_bytes": 1000}},
        ],
        ids=["a field", "the window", "only the archive"],
    )
    async def test_a_refused_section_is_failing_with_its_target(
        self, client: httpx.AsyncClient, station: Station, broken: dict[str, Any]
    ) -> None:
        """The Upload Worker uploads nothing from a refused row; the API says so, target shown."""
        await station.modules(cloud_sync=True)
        await _sync_settings(
            station, remote_type="sftp", remote_config={"host": "backup.example.org"}, **broken
        )
        mic = microphone()
        await station.add(mic)
        await station.add(recording(mic, T0))
        body = (await client.get("/api/v1/sync")).json()
        assert (body["target_state"], body["state"]) == ("set", "failing")
        assert body["target"]["url"] == "backup.example.org"
        assert body["pending_count"] == 1
        assert body["archive"]["budget_bytes"] is None

    async def test_the_window_is_the_station_wall_clock(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A window open now in UTC is closed on the clock of a station 14 hours ahead."""
        now = datetime.now(UTC)
        window = {
            "start": (now - timedelta(minutes=30)).strftime("%H:%M"),
            "end": (now + timedelta(minutes=30)).strftime("%H:%M"),
        }
        await station.modules(cloud_sync=True)
        await _sync_settings(
            station, remote_type="sftp", remote_config={"host": "nas"}, window=window
        )
        mic = microphone()
        await station.add(mic)
        await station.add(recording(mic, T0))
        assert (await client.get("/api/v1/sync")).json()["state"] == "uploading"

        await station.add(
            SettingsSection(section="station", value={"timezone": "Pacific/Kiritimati"})
        )
        assert (await client.get("/api/v1/sync")).json()["state"] == "waiting_for_window"

    async def test_uploads_newest_first_with_filters_and_paging(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Every attempt, newest first; success, recording and time filter it."""
        mic = microphone()
        first, second = recording(mic, T0), recording(mic, T0 + timedelta(seconds=10))
        await station.add(mic)
        await station.add(first, second)
        attempts = [
            upload(first, T0 + timedelta(minutes=1), success=False),
            upload(first, T0 + timedelta(minutes=2)),
            upload(second, T0 + timedelta(minutes=3)),
        ]
        await station.add(*attempts)

        body = (await client.get("/api/v1/sync/uploads")).json()
        assert [item["id"] for item in body["items"]] == [
            str(attempt.id) for attempt in reversed(attempts)
        ]
        assert body["items"][-1] == {
            "id": str(attempts[0].id),
            "recording_id": str(first.id),
            "attempted_at": "2026-11-09T06:01:00Z",
            "remote_path": f"silvasonic/garten/{first.id}.flac",
            "size_bytes": 3_000_000,
            "success": False,
            "error_message": "connection refused",
        }

        page = (await client.get("/api/v1/sync/uploads", params={"limit": 2})).json()
        assert len(page["items"]) == 2
        rest = (
            await client.get(
                "/api/v1/sync/uploads", params={"limit": 2, "cursor": page["next_cursor"]}
            )
        ).json()
        assert [item["id"] for item in rest["items"]] == [str(attempts[0].id)]
        assert rest["next_cursor"] is None

        failed = (await client.get("/api/v1/sync/uploads", params={"success": "false"})).json()
        assert [item["id"] for item in failed["items"]] == [str(attempts[0].id)]
        of_second = (
            await client.get("/api/v1/sync/uploads", params={"recording_id": str(second.id)})
        ).json()
        assert [item["id"] for item in of_second["items"]] == [str(attempts[2].id)]
        window = {"from": "2026-11-09T06:02:00Z", "to": "2026-11-09T06:03:00Z"}
        within = (await client.get("/api/v1/sync/uploads", params=window)).json()
        assert [item["id"] for item in within["items"]] == [str(attempts[1].id)]

    async def test_invalid_range(self, client: httpx.AsyncClient) -> None:
        """``to`` before ``from`` is a 422."""
        params = {"from": "2026-11-09T07:00:00Z", "to": "2026-11-09T06:00:00Z"}
        response = await client.get("/api/v1/sync/uploads", params=params)
        assert response.status_code == 422
        assert response.json()["errors"][0]["code"] == "invalid_range"
