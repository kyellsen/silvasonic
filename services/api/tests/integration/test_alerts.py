"""Integration tests: GET /alerts and the alert counts of GET /station/status."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.api.host import HostProbe
from silvasonic.core.archive import budget_state
from silvasonic.core.database.models import Module, SettingsSection
from silvasonic.core.schemas.alerts import alert_id
from silvasonic.core.schemas.settings import ArchiveSettings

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
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Nothing wrong, nothing listed; the status counts nothing."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        status.beats = [recorder_heartbeat(mic), heartbeat("controller")]
        response = await client.get(ALERTS)
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [], "next_cursor": None}
        status_body = (await client.get("/api/v1/station/status")).json()
        assert status_body["alerts"] == {"critical_count": 0, "warning_count": 0}

    async def test_microphone_missing_alert_lifecycle_and_grace(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``microphone.missing`` honours startup grace and clears on connect (mic2 R2)."""
        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        status.beats = [heartbeat("controller")]

        # Still starting (uptime 30 s < START_GRACE): no alert flashed yet.
        monkeypatch.setattr(HostProbe, "uptime_s", staticmethod(lambda: 30))
        assert (await client.get(ALERTS)).json()["items"] == []

        # Past startup grace: warning alert raised with no subject and expected/missing counts.
        monkeypatch.setattr(HostProbe, "uptime_s", staticmethod(lambda: 600))
        items = (await client.get(ALERTS)).json()["items"]
        (missing_alert,) = [item for item in items if item["code"] == "microphone.missing"]
        assert missing_alert["severity"] == "warning"
        assert missing_alert["state"] == "active"
        assert missing_alert["subject"] is None
        assert missing_alert["params"] == {"expected_count": 1, "missing_count": 1}

        # Once a microphone is present, the alert disappears.
        await station.add(profile())
        mic = microphone(profile_slug="ultramic_384_evo")
        await station.add(mic)
        status.beats.append(recorder_heartbeat(mic))
        assert (await client.get(ALERTS)).json()["items"] == []

    async def test_unreadable_boot_time_does_not_suppress_microphone_missing(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Failing ``psutil.boot_time`` yields ``booted_at=None`` without suppressing alerts (L2)."""
        import time as time_mod

        import psutil

        await station.identity(latitude=53.55, longitude=9.99)
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        status.beats = [heartbeat("controller")]

        def _raise_oserror() -> float:
            raise OSError("unreadable /proc/stat")

        monkeypatch.setattr(psutil, "boot_time", _raise_oserror)
        alerts_body = (await client.get(ALERTS)).json()
        assert [item["code"] for item in alerts_body["items"]] == ["microphone.missing"]
        status_res = await client.get("/api/v1/station/status")
        assert status_res.status_code == 200
        assert status_res.json()["uptime_s"] == 0

        # A real 0-second uptime still triggers startup grace.
        now_ts = time_mod.time()
        monkeypatch.setattr(time_mod, "time", lambda: now_ts)
        monkeypatch.setattr(psutil, "boot_time", lambda: now_ts)
        assert (await client.get(ALERTS)).json()["items"] == []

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
        assert (sync["code"], sync["params"]) == (
            "sync.failing",
            {"pending_count": 1, "reason": "upload_failed"},
        )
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


#: A recording for the stall tests: (made this long ago, its ``birdnet`` entry).
#: An entry is ``None`` (waiting), ``("done", finished this long ago)`` or
#: ``("running", claimed this long ago)``.
type Made = tuple[timedelta, tuple[str, timedelta] | None]

H, M = timedelta(hours=1), timedelta(minutes=1)


async def _analysis_station(
    station: Station,
    monkeypatch: pytest.MonkeyPatch,
    made: list[Made],
    *,
    analyzer_on: bool = True,
    switched: timedelta = 2 * 24 * H,
    uptime: timedelta = 5 * 24 * H,
) -> datetime:
    """A station with BirdNET switched ``switched`` ago and the recordings ``made``."""
    monkeypatch.setattr(HostProbe, "uptime_s", staticmethod(lambda: uptime.total_seconds()))
    await station.identity(latitude=53.55, longitude=9.99)
    await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
    now = datetime.now(UTC)
    await station.add(Module(id="birdnet", enabled=analyzer_on, updated_at=now - switched))
    mic = microphone(enabled=False)
    await station.add(mic)

    def entry(value: tuple[str, timedelta] | None) -> dict[str, Any]:
        if value is None:
            return {}
        state, ago = value
        moment = (now - ago).isoformat().replace("+00:00", "Z")
        if state == "running":
            return {"birdnet": {"state": "running", "claimed_at": moment}}
        return {"birdnet": {"state": state, "finished_at": moment, "detection_count": 0}}

    await station.add(
        *(recording(mic, now - ago, analysis_state=entry(value)) for ago, value in made)
    )
    return now


@pytest.mark.integration
class TestAnalysisStalled:
    """An analyzer that finishes nothing while recordings wait for it."""

    async def test_dead_worker(
        self, client: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Recordings wait for an hour or more, the last finish was three hours ago."""
        made: list[Made] = [(4 * H, ("done", 3 * H)), (2 * H, None), (H, None), (5 * M, None)]
        now = await _analysis_station(station, monkeypatch, made)
        items = (await client.get(ALERTS)).json()["items"]
        (stalled,) = [item for item in items if item["code"] == "analysis.stalled"]
        assert stalled["subject"] == {"type": "module", "id": "birdnet"}
        assert stalled["severity"] == "warning"
        assert abs((_when(stalled["raised_at"]) - (now - 3 * H)).total_seconds()) < 1
        params = stalled["params"]
        assert abs((_when(params["oldest_waiting_at"]) - (now - 2 * H)).total_seconds()) < 1
        assert abs((_when(params["last_finished_at"]) - (now - 3 * H)).total_seconds()) < 1
        status = (await client.get("/api/v1/station/status")).json()
        assert status["alerts"]["warning_count"] == 1

    @pytest.mark.parametrize(
        ("made", "options", "raised"),
        [
            ([(4 * H, ("done", 3 * H)), (2 * H, None), (H, None)], {}, True),
            ([(3 * H, ("done", 3 * H)), (2 * H, ("done", 2 * H))], {}, False),
            ([(2 * H, None), (H, None)], {"analyzer_on": False}, False),
            ([(3 * H, ("done", 5 * M)), (2 * H, None), (H, None)], {}, False),
            ([(3 * H, None), (2 * H, None), (H, ("done", 5 * M))], {}, False),
            ([(50 * H, ("done", 5 * M)), (49 * H, None), (2 * H, None)], {}, False),
            ([(2 * H, None), (H, None)], {"switched": 5 * M}, False),
            ([(9 * H, ("done", 8 * H)), (2 * H, None)], {"uptime": 5 * M}, False),
            ([(4 * H, ("done", 3 * H)), (2 * H, ("running", M)), (H, None)], {}, True),
            ([(30 * H, ("done", 29 * H)), (26 * H, None)], {}, False),
        ],
        ids=[
            "dead-worker",
            "recorder-stopped",
            "analyzer-off",
            "slow-worker-oldest-first",
            "slow-worker-newest-first",
            "backlog-older-than-a-day",
            "just-switched-on",
            "just-booted",
            "claims-without-finishing",
            "waiting-only-older-than-a-day",
        ],
    )
    async def test_when_analysis_stalled_is_raised(
        self,
        client: httpx.AsyncClient,
        station: Station,
        monkeypatch: pytest.MonkeyPatch,
        made: list[Made],
        options: dict[str, Any],
        raised: bool,
    ) -> None:
        """Only an analyzer that is on, has finished nothing for the stall, and has work."""
        await _analysis_station(station, monkeypatch, made, **options)
        codes = [item["code"] for item in (await client.get(ALERTS)).json()["items"]]
        assert ("analysis.stalled" in codes) is raised


@pytest.mark.integration
class TestAnalysisLagging:
    """A working analyzer whose oldest waiting recording is older than half the archive's wait."""

    async def test_slow_worker(
        self, client: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finishing recordings, but two made 15 and 14 hours ago still wait."""
        made: list[Made] = [(16 * H, ("done", 5 * M)), (15 * H, None), (14 * H, None), (H, None)]
        now = await _analysis_station(station, monkeypatch, made)
        items = (await client.get(ALERTS)).json()["items"]
        assert [item["code"] for item in items] == ["analysis.lagging"]
        (lagging,) = items
        assert lagging["subject"] == {"type": "module", "id": "birdnet"}
        assert lagging["severity"] == "warning"
        assert abs((_when(lagging["raised_at"]) - (now - 3 * H)).total_seconds()) < 1
        oldest = _when(lagging["params"]["oldest_waiting_at"])
        assert abs((oldest - (now - 15 * H)).total_seconds()) < 1
        assert lagging["params"]["lagging_count"] == 2
        status = (await client.get("/api/v1/station/status")).json()
        assert status["alerts"]["warning_count"] == 1
        assert status["analysis"]["pending_count"] == 3

    @pytest.mark.parametrize(
        ("made", "options", "code"),
        [
            ([(16 * H, ("done", 5 * M)), (15 * H, None), (H, None)], {}, "analysis.lagging"),
            ([(16 * H, ("done", 5 * M)), (15 * H, ("running", M))], {}, "analysis.lagging"),
            ([(16 * H, ("done", 5 * M)), (10 * H, None), (H, None)], {}, None),
            ([(16 * H, ("done", 5 * M)), (15 * H, None)], {"switched": 14 * H}, None),
            ([(16 * H, ("done", 5 * M)), (15 * H, None)], {"analyzer_on": False}, None),
            ([(20 * H, ("done", 19 * H)), (15 * H, None), (H, None)], {}, "analysis.stalled"),
        ],
        ids=[
            "slow-worker",
            "old-claim",
            "within-the-lag",
            "backlog-from-before-switching-on",
            "analyzer-off",
            "dead-worker-is-stalled",
        ],
    )
    async def test_when_analysis_lagging_is_raised(
        self,
        client: httpx.AsyncClient,
        station: Station,
        monkeypatch: pytest.MonkeyPatch,
        made: list[Made],
        options: dict[str, Any],
        code: str | None,
    ) -> None:
        """Only recordings since the switching on count, and a dead worker is stalled instead."""
        await _analysis_station(station, monkeypatch, made, **options)
        codes = [item["code"] for item in (await client.get(ALERTS)).json()["items"]]
        assert codes == ([code] if code else [])

    @pytest.mark.parametrize(("wait_h", "raised"), [(40.0, False), (20.0, True), (0.0, True)])
    async def test_lag_follows_the_archive_wait(
        self,
        client: httpx.AsyncClient,
        station: Station,
        monkeypatch: pytest.MonkeyPatch,
        wait_h: float,
        raised: bool,
    ) -> None:
        """Half of ``sync.archive.analysis_wait_h``: a 15-hour wait lags only below 30 hours."""
        made: list[Made] = [(16 * H, ("done", 5 * M)), (15 * H, None)]
        now = await _analysis_station(station, monkeypatch, made)
        await station.add(
            SettingsSection(section="sync", value={"archive": {"analysis_wait_h": wait_h}})
        )
        items = (await client.get(ALERTS)).json()["items"]
        assert [item["code"] for item in items] == (["analysis.lagging"] if raised else [])
        if raised:
            lag = max(timedelta(hours=wait_h) / 2, 30 * M)
            raised_at = _when(items[0]["raised_at"])
            assert abs((raised_at - (now - 15 * H + lag)).total_seconds()) < 1


@pytest.mark.integration
class TestArchiveAlerts:
    """Why the upload fails, and the budget's warnings."""

    async def _archive(self, station: Station, **archive: Any) -> None:
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(cloud_sync=True)
        value: dict[str, Any] = {"remote_type": "sftp", "remote_config": {"host": "nas"}}
        if archive:
            value["archive"] = archive
        await station.add(SettingsSection(section="sync", value=value))

    @pytest.mark.parametrize(
        ("error_message", "beat", "reason"),
        [
            ('{"kind": "target_full", "error": "quota"}', None, "target_full"),
            ('{"kind": "connection", "error": "timeout"}', None, "connection_error"),
            ('{"kind": "target_failing", "error": "refused"}', None, "target_failing"),
            ('{"error": "Failure"}', None, "upload_failed"),
            ('{"kind": "target_full"}', "error: connection_error", "connection_error"),
            ('{"kind": "target_full"}', "crash: OSError", "worker_failed"),
        ],
    )
    async def test_failing_reason(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        error_message: str,
        beat: str | None,
        reason: str,
    ) -> None:
        """The Upload Worker's word first, else the kind of the newest failed upload."""
        await self._archive(station)
        mic = microphone()
        await station.add(mic)
        rec = recording(mic, T0)
        await station.add(rec)
        await station.add(
            upload(rec, T0 + timedelta(hours=1), success=False, error_message=error_message)
        )
        status.beats = [heartbeat("controller")]
        if beat is not None:
            status.beats.append(
                heartbeat(
                    "processor",
                    components={
                        "upload_worker": {"healthy": False, "details": beat, "required": True}
                    },
                    status="error",
                )
            )
        items = (await client.get(ALERTS)).json()["items"]
        (failing,) = [item for item in items if item["code"] == "sync.failing"]
        assert failing["params"]["reason"] == reason

    @pytest.mark.parametrize(
        "worker_said",
        [None, "error: config_invalid", "error: connection_error"],
        ids=["own flag", "worker's word", "an older word"],
    )
    async def test_a_refused_sync_section_raises_config_invalid(
        self,
        client: httpx.AsyncClient,
        station: Station,
        status: StaticStatus,
        worker_said: str | None,
    ) -> None:
        """Only the archive is broken: no upload, and ``sync.failing`` says why, first."""
        await self._archive(station, budget_bytes=1000)
        mic = microphone()
        await station.add(mic)
        await station.add(recording(mic, T0))
        status.beats = [heartbeat("controller")]
        if worker_said is not None:
            status.beats.append(
                heartbeat(
                    "processor",
                    components={
                        "upload_worker": {
                            "healthy": False,
                            "details": worker_said,
                            "required": False,
                        }
                    },
                )
            )
        items = (await client.get(ALERTS)).json()["items"]
        (failing,) = [item for item in items if item["code"] == "sync.failing"]
        assert failing["params"] == {"pending_count": 1, "reason": "config_invalid"}

    @pytest.mark.parametrize(
        "value",
        [["sftp"], {"remote_type": 7, "remote_config": {"host": "nas"}}],
        ids=["not a mapping", "remote_type refused"],
    )
    async def test_a_refused_section_without_a_target_still_raises(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus, value: Any
    ) -> None:
        """No target can be read, the state is failing, and the alert says so.

        An old failed upload is not its start: the API's first sight is.
        """
        await station.add(SettingsSection(section="storage", value=CALM_STORAGE))
        await station.modules(cloud_sync=True)
        await station.add(SettingsSection(section="sync", value=value))
        mic = microphone()
        await station.add(mic)
        rec = recording(mic, T0)
        await station.add(rec)
        await station.add(upload(rec, T0 + timedelta(hours=1), success=False))
        status.beats = [heartbeat("controller")]

        sync = (await client.get("/api/v1/sync")).json()
        assert (sync["target_state"], sync["state"]) == ("no_target", "failing")
        before = datetime.now(UTC)
        items = (await client.get(ALERTS)).json()["items"]
        (failing,) = [item for item in items if item["code"] == "sync.failing"]
        assert failing["params"] == {"pending_count": None, "reason": "config_invalid"}
        raised_at = datetime.fromisoformat(failing["raised_at"])
        assert raised_at >= before - timedelta(seconds=5)

    async def test_budget_ahead_of_pace(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """Ten days into 90, more than half the budget used: ahead, with the forecast.

        The pace grows with the clock (10 MB over 90 days, about 1.3 bytes a
        second), and ``/sync`` and the alerts each read the clock themselves.
        So both must show core's pace at a moment between the two requests,
        the alert never behind ``/sync``: the same reckoning, not one that is
        close to it.
        """
        today = datetime.now(UTC).date()
        archive = ArchiveSettings(
            budget_bytes=10_000_000,
            budget_start=today - timedelta(days=10),
            budget_end=today + timedelta(days=79),
        )
        await self._archive(station, **archive.model_dump(mode="json", exclude_unset=True))
        mic = microphone()
        await station.add(mic)
        rec = recording(mic, T0, uploaded_at=T0)
        await station.add(rec)
        await station.add(upload(rec, datetime.now(UTC) - timedelta(hours=1), size_bytes=6_000_000))
        status.beats = [heartbeat("controller")]

        before = datetime.now(UTC)
        sync = (await client.get("/api/v1/sync")).json()
        items = (await client.get(ALERTS)).json()["items"]
        after = datetime.now(UTC)
        assert sync["archive"]["phase"] == "ahead_of_pace"
        assert sync["archive"]["used_bytes"] == 6_000_000
        assert sync["archive"]["budget_start"] == str(today - timedelta(days=10))
        (ahead,) = [item for item in items if item["code"].startswith("sync.")]
        assert ahead["code"] == "sync.budget_ahead"
        assert ahead["severity"] == "warning"
        assert ahead["params"]["used_bytes"] == 6_000_000
        first, last = (budget_state(archive, 6_000_000, at) for at in (before, after))
        assert first.allowance_bytes is not None and last.allowance_bytes is not None
        assert (
            first.allowance_bytes
            <= sync["archive"]["allowance_bytes"]
            <= ahead["params"]["allowance_bytes"]
            <= last.allowance_bytes
        )
        assert first.exhausted_on is not None and last.exhausted_on is not None
        assert (
            first.exhausted_on
            <= date.fromisoformat(sync["archive"]["exhausted_on"])
            <= date.fromisoformat(ahead["params"]["exhausted_on"])
            <= last.exhausted_on
        )

    async def test_budget_exhausted(
        self, client: httpx.AsyncClient, station: Station, status: StaticStatus
    ) -> None:
        """A used-up budget warns, and the upload goes on (``ended`` in the unit tests)."""
        today = datetime.now(UTC).date()
        mic = microphone()
        await station.add(mic)
        rec = recording(mic, T0, uploaded_at=T0)
        await station.add(rec)
        await station.add(upload(rec, datetime.now(UTC) - timedelta(hours=1), size_bytes=2_000))
        await self._archive(
            station,
            budget_bytes=1_000,
            budget_start=str(today - timedelta(days=1)),
            budget_end=str(today + timedelta(days=1)),
        )
        status.beats = [heartbeat("controller")]
        items = (await client.get(ALERTS)).json()["items"]
        (exhausted,) = [item for item in items if item["code"].startswith("sync.")]
        assert (exhausted["code"], exhausted["params"]) == (
            "sync.budget_exhausted",
            {"used_bytes": 2_000, "budget_bytes": 1_000, "phase": "exhausted"},
        )

    async def test_unreadable_archive_keeps_the_target(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A budget without its period falls back to no budget; the target stays."""
        await self._archive(station, budget_bytes=1_000)
        body = (await client.get("/api/v1/sync")).json()
        assert body["target_state"] == "set"
        assert body["target"]["type"] == "sftp"
        assert body["archive"]["phase"] == "none"
