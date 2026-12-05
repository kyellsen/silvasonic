"""Integration tests: GET /alerts and the alert counts of GET /station/status."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.core.database.models import SettingsSection
from silvasonic.core.schemas.alerts import alert_id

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

ALERTS = "/api/v1/alerts"

#: Thresholds no test machine's disk reaches, so the storage level stays normal.
CALM_STORAGE = {"warning_percent": 97.0, "critical_percent": 98.0, "emergency_percent": 99.0}


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


async def _troubled(station: Station, status: StaticStatus) -> dict[str, Any]:
    """A stalled microphone, BirdNET without a location, failing uploads."""
    station_id = await station.identity()
    await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
    await station.modules(birdnet=True, cloud_sync=True)
    await station.add(
        SettingsSection(section="sync", value={"remote_type": "s3", "remote_config": {"r": "eu"}})
    )
    await station.add(profile())
    mic = microphone(profile_slug="ultramic_384_evo")
    await station.add(mic)
    rec = recording(mic, T0)
    await station.add(rec)
    await station.add(
        upload(rec, T0 + timedelta(hours=1)),
        upload(rec, T0 + timedelta(hours=2), success=False),
        upload(rec, T0 + timedelta(hours=3), success=False),
    )
    status.beats = [heartbeat("controller")]
    return {"station": station_id, "microphone": mic}


@pytest.mark.integration
class TestAlerts:
    """Conditions derived from the station's state."""

    async def test_none_on_a_calm_station(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Nothing wrong, nothing listed; the status counts nothing."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        response = await client.get(ALERTS)
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [], "next_cursor": None}
        status = (await client.get("/api/v1/station/status")).json()
        assert status["alerts"] == {"critical_count": 0, "warning_count": 0}

    async def test_derived_conditions(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Most urgent first, then newest; each with its id, subject, params and start."""
        before = datetime.now(UTC)
        made = await _troubled(station, status)
        mic = made["microphone"]
        body = (await client.get(ALERTS)).json()
        after = datetime.now(UTC)

        stalled, location, sync = body["items"]
        assert body["next_cursor"] is None
        assert stalled == {
            "id": str(alert_id(made["station"], "recording.stalled", ("microphone", str(mic.id)))),
            "code": "recording.stalled",
            "severity": "critical",
            "state": "active",
            "subject": {"type": "microphone", "id": str(mic.id)},
            "params": {"reason": "no_heartbeat"},
            "raised_at": "2026-11-09T06:00:00Z",
            "acknowledged_at": None,
            "acknowledged_by": None,
            "resolved_at": None,
        }
        assert (location["code"], location["severity"], location["subject"]) == (
            "station.location_missing",
            "warning",
            None,
        )
        assert before - timedelta(seconds=1) <= _when(location["raised_at"]) <= after
        assert (sync["code"], sync["params"]) == ("sync.failing", {"pending_count": 1})
        assert sync["raised_at"] == "2026-11-09T08:00:00Z"  # the first failure after a success

        counts = (await client.get("/api/v1/station/status")).json()["alerts"]
        assert counts == {"critical_count": 1, "warning_count": 2}

    async def test_filters_and_pages(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """``min_severity``, ``state``, and a cursor through every page."""
        await _troubled(station, status)
        everything = [item["id"] for item in (await client.get(ALERTS)).json()["items"]]

        critical = (await client.get(ALERTS, params={"min_severity": "critical"})).json()
        assert [item["code"] for item in critical["items"]] == ["recording.stalled"]
        resolved = (await client.get(ALERTS, params={"state": "acknowledged,resolved"})).json()
        assert resolved == {"items": [], "next_cursor": None}
        both = (await client.get(ALERTS, params={"state": "active,resolved"})).json()
        assert [item["id"] for item in both["items"]] == everything

        walked: list[str] = []
        params: dict[str, Any] = {"limit": 1}
        while True:
            page = (await client.get(ALERTS, params=params)).json()
            walked += [item["id"] for item in page["items"]]
            if page["next_cursor"] is None:
                break
            params["cursor"] = page["next_cursor"]
        assert walked == everything

    @pytest.mark.parametrize(
        ("params", "pointer"),
        [
            ({"state": "open"}, "state"),
            ({"min_severity": "fatal"}, "min_severity"),
            ({"cursor": "bm9wZQ"}, "cursor"),
        ],
    )
    async def test_refusals(
        self, client: httpx.AsyncClient, params: dict[str, str], pointer: str
    ) -> None:
        """An unknown state, severity or cursor is a 422 that names the parameter."""
        response = await client.get(ALERTS, params=params)
        assert response.status_code == 422
        assert response.json()["errors"][0]["pointer"] == pointer

    async def test_first_sighting_is_kept(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """A condition without a known start keeps the time the API first saw it."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        status.beats = [recorder_heartbeat(mic, clock_synchronized=False), heartbeat("controller")]

        (first,) = (await client.get(ALERTS)).json()["items"]
        assert first["code"] == "clock.unsynced"
        status_body = (await client.get("/api/v1/station/status")).json()
        assert status_body["alerts"] == {"critical_count": 0, "warning_count": 1}
        (again,) = (await client.get(ALERTS)).json()["items"]
        assert (again["id"], again["raised_at"]) == (first["id"], first["raised_at"])

    async def test_failing_analyzer(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Twenty failures and no success in the last half hour; skipped ones count neither way."""
        made = await _troubled(station, status)
        mic = made["microphone"]
        now = datetime.now(UTC)

        def entry(state: str, minutes_ago: float, reason: str | None = None) -> dict[str, Any]:
            finished = (now - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
            return {"birdnet": {"state": state, "reason": reason, "finished_at": finished}}

        failures = [
            recording(mic, now - timedelta(minutes=50, seconds=10 * n), analysis_state=state)
            for n, state in enumerate(
                [entry("failed", 28 - n, "file_missing" if n else "error") for n in range(20)]
                + [entry("skipped", 1, "sample_rate_unsupported")] * 5
                + [entry("failed", 45)]  # outside the window
            )
        ]
        await station.add(*failures)

        codes = {item["code"]: item for item in (await client.get(ALERTS)).json()["items"]}
        failing = codes["analysis.failing"]
        assert failing["subject"] == {"type": "module", "id": "birdnet"}
        assert failing["params"] == {"failed_count": 20, "last_reason": "file_missing"}
        assert failing["severity"] == "warning"
        oldest = now - timedelta(minutes=28)
        assert abs((_when(failing["raised_at"]) - oldest).total_seconds()) < 1

        await station.add(
            recording(mic, now - timedelta(minutes=5), analysis_state=entry("done", 0.5))
        )
        codes = {item["code"] for item in (await client.get(ALERTS)).json()["items"]}
        assert "analysis.failing" not in codes

    @pytest.mark.parametrize(
        ("analyzer_on", "states", "raised"),
        [
            (True, ["failed"] * 20, True),
            (True, ["failed"], False),
            (True, ["skipped"] * 30, False),
            (False, ["failed"] * 30, False),
        ],
        ids=["lasting-failure", "single-failure", "skipped-alone", "analyzer-off"],
    )
    async def test_when_analysis_failing_is_raised(
        self,
        client: httpx.AsyncClient,
        station: Station,
        analyzer_on: bool,
        states: list[str],
        raised: bool,
    ) -> None:
        """Only a lasting failure of a switched-on analyzer raises it."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(birdnet=analyzer_on)
        mic = microphone(enabled=False)
        await station.add(mic)
        now = datetime.now(UTC)
        finished = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        await station.add(
            *(
                recording(
                    mic,
                    now - timedelta(minutes=20, seconds=10 * n),
                    analysis_state={"birdnet": {"state": state, "finished_at": finished}},
                )
                for n, state in enumerate(states)
            )
        )
        codes = [item["code"] for item in (await client.get(ALERTS)).json()["items"]]
        assert ("analysis.failing" in codes) is raised
