"""Unit tests: heartbeats, the computer's readings, recording state and component states."""

import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from silvasonic.api import activity, station_status
from silvasonic.api.heartbeats import (
    REDIS_KEY_PREFIX,
    Heartbeats,
    RedisStatusSource,
    as_int,
    as_text,
    first_problem,
    parse_heartbeats,
)
from silvasonic.api.host import HostProbe
from silvasonic.api.routes.sync import (
    error_kind,
    failing_reason,
    target_of,
    target_only,
    target_state_of,
    without_userinfo,
)
from silvasonic.core.archive import within_window
from silvasonic.core.database.models import Microphone
from silvasonic.core.heartbeat import HeartbeatPayload
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.settings import SyncSettings, TimeWindow
from silvasonic.core.schemas.status import RecorderState, RecorderStatus, RecorderStatusReason

NOW = datetime(2026, 11, 9, 6, tzinfo=UTC)


def beat(
    service: str,
    instance_id: str | None = None,
    *,
    status: str = "ok",
    components: dict[str, Any] | None = None,
    **meta: Any,
) -> HeartbeatPayload:
    """A heartbeat as ``silvasonic.core.heartbeat`` publishes it."""
    return HeartbeatPayload(
        service=service,
        instance_id=instance_id or service,
        timestamp=NOW.timestamp(),
        health={"status": status, "live": True, "components": components or {}},
        activity="idle",
        meta=meta,
    )


def recorder_beat(
    instance_id: str,
    *,
    state: RecorderState = "recording",
    reason: RecorderStatusReason | None = None,
    start_count: int = 1,
    segments_promoted: int = 0,
    clock_synchronized: bool | None = True,
    level_dbfs: float | None = None,
) -> HeartbeatPayload:
    """A typed native Recorder status payload."""
    return HeartbeatPayload(
        service="recorder",
        instance_id=instance_id,
        timestamp=NOW.timestamp(),
        health={
            "status": "ok" if state == "recording" else "error",
            "live": True,
            "components": {},
        },
        activity=state,
        meta={},
        recorder=RecorderStatus(
            state=state,
            reason=reason,
            start_count=start_count,
            frames_dropped=0,
            segments_promoted=segments_promoted,
            clock_synchronized=clock_synchronized,
            level_dbfs=level_dbfs,
        ),
    )


def beats(*payloads: HeartbeatPayload) -> Heartbeats:
    """The heartbeats of ``payloads``, readable."""
    return Heartbeats(True, {payload.instance_id: payload for payload in payloads})


def mic(**values: Any) -> Microphone:
    """An enrolled, connected, enabled microphone with a profile."""
    defaults: dict[str, Any] = {
        "id": uuid.UUID(int=1),
        "hardware_id": "0869-0389-1",
        "enabled": True,
        "enrollment_state": "enrolled",
        "connection_state": "connected",
        "profile_slug": "ultramic_384_evo",
    }
    return Microphone(**(defaults | values))


class FakeRedis:
    """The two calls the status source makes, over a dictionary."""

    def __init__(self, store: dict[str, str], error: Exception | None = None) -> None:
        """Serve ``store``; raise ``error`` on every call if given."""
        self.store = store
        self.error = error
        self.closed = False

    async def scan_iter(self, match: str, count: int) -> AsyncIterator[str]:
        """Keys with the prefix of ``match``."""
        if self.error is not None:
            raise self.error
        for key in list(self.store):
            if key.startswith(match.rstrip("*")):
                yield key

    async def mget(self, keys: Sequence[str]) -> list[str | None]:
        """Values of ``keys``; ``None`` where one expired."""
        return [self.store.get(key) for key in keys]

    async def aclose(self) -> None:
        """Remember the close."""
        self.closed = True


@pytest.mark.unit
class TestHeartbeats:
    """Reading the heartbeats from Redis and from the payload."""

    async def test_redis_source_reads_every_snapshot(self) -> None:
        """Non-recorder snapshots are read; recorders, foreign keys, and garbage are skipped."""
        processor = beat("processor", "processor")
        recorder = recorder_beat("0869-0389-1")
        store = {
            REDIS_KEY_PREFIX + "processor": processor.model_dump_json(),
            REDIS_KEY_PREFIX + "0869-0389-1": recorder.model_dump_json(),
            REDIS_KEY_PREFIX + "broken": "{not json",
            "silvasonic:other": beat("x").model_dump_json(),
        }
        fake = FakeRedis(store)
        source = RedisStatusSource("redis://unused", client=cast(Any, fake))
        result = await source.read()
        assert result.available
        assert set(result.by_instance) == {"processor"}
        assert result.of_service("processor") == [processor]
        assert result.of_service("recorder") == []
        await source.close()
        assert fake.closed

    async def test_redis_source_down(self) -> None:
        """An unreachable Redis is ``unavailable``, never an error; reading resumes after."""
        fake = FakeRedis({}, error=ConnectionError("refused"))
        source = RedisStatusSource("redis://unused", client=cast(Any, fake))
        assert (await source.read()) == Heartbeats.unavailable()
        assert (await source.read()).available is False
        fake.error = None
        assert (await source.read()).available

    def test_parse_skips_expired_and_invalid(self) -> None:
        """``None`` (expired between list and read) and invalid documents are skipped."""
        valid = beat("processor").model_dump_json()
        assert set(parse_heartbeats([None, "{}", valid.encode()])) == {"processor"}

    def test_readers(self) -> None:
        """The first required, unhealthy component names the problem; values are typed."""
        payload = beat(
            "processor",
            status="error",
            components={
                "indexer": {"healthy": True},
                "optional": {"healthy": False, "required": False},
                "janitor": {"healthy": False, "details": "disk full"},
                "upload_worker": {"healthy": False},
            },
        )
        assert first_problem(payload) == "janitor: disk full"
        assert (as_int(3), as_int(True), as_int("3")) == (3, None, None)
        assert (as_text("x"), as_text(""), as_text(1)) == ("x", None, None)


@pytest.mark.unit
class TestHostProbe:
    """The computer's readings never fail a request."""

    def test_readings(self, tmp_path: Path) -> None:
        """Millidegrees become degrees; memory used excludes the page cache."""
        zone = tmp_path / "temp"
        zone.write_text("48312\n")
        resources = HostProbe(thermal_zone=zone).resources()
        assert resources.temperature_c == 48.3
        assert 0 < resources.memory_used_bytes <= resources.memory_total_bytes
        assert resources.cpu_count >= 1
        assert 0 <= resources.cpu_percent <= 100
        uptime = HostProbe.uptime_s()
        assert uptime is not None and uptime > 0

    def test_uptime_s_returns_none_on_psutil_failure_and_preserves_real_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unreadable boot time is ``None``; a genuine 0 s uptime stays ``0`` (L2)."""
        import time as time_mod

        import psutil

        def _raise_oserror() -> float:
            raise OSError("unreadable /proc/stat")

        monkeypatch.setattr(psutil, "boot_time", _raise_oserror)
        assert HostProbe.uptime_s() is None

        now_ts = time_mod.time()
        monkeypatch.setattr(time_mod, "time", lambda: now_ts)
        monkeypatch.setattr(psutil, "boot_time", lambda: now_ts)
        assert HostProbe.uptime_s() == 0

    def test_no_sensor(self, tmp_path: Path) -> None:
        """A missing or unreadable sensor is ``None``."""
        assert HostProbe(thermal_zone=tmp_path / "absent").temperature_c() is None
        (tmp_path / "odd").write_text("hot")
        assert HostProbe(thermal_zone=tmp_path / "odd").temperature_c() is None


@pytest.mark.unit
class TestRecordingActivity:
    """The database says what is wanted; the native Recorder's status file what happens."""

    @pytest.mark.parametrize(
        ("rec_state", "rec_reason", "expected_state", "expected_reason"),
        [
            ("recording", None, "recording", None),
            ("recording", "config_rejected", "recording", "config_rejected"),
            ("standby", "no_config", "starting", "no_config"),
            ("standby", "device_missing", "failed", "device_missing"),
            ("stopped", "stall", "failed", "stall"),
            ("stopped", None, "failed", "stopped"),
        ],
    )
    def test_from_the_heartbeat(
        self,
        rec_state: RecorderState,
        rec_reason: RecorderStatusReason | None,
        expected_state: str,
        expected_reason: str | None,
    ) -> None:
        """Recording, starting or failed, from the typed native Recorder status block."""
        microphone = mic()
        payload = recorder_beat(microphone.hardware_id, state=rec_state, reason=rec_reason)
        result = activity.activity_of(microphone, None, beats(payload))
        assert (result.state, result.failure_reason) == (expected_state, expected_reason)

    def test_counters(self) -> None:
        """Segments and restarts come from the typed block; restart_limit is omitted."""
        payload = recorder_beat(
            "0869-0389-1",
            state="recording",
            start_count=2,
            segments_promoted=12,
        )
        result = activity.activity_of(mic(), NOW, beats(payload))
        assert (result.segment_count, result.restart_count, result.restart_limit) == (12, 1, None)
        assert "restart_limit" not in result.model_dump(mode="json")
        assert result.last_segment_at == NOW

    def test_level_dbfs_reaches_recording_activity(self) -> None:
        """Recorder ``level_dbfs`` flows into ``RecordingActivity``; ``None`` otherwise."""
        payload = recorder_beat("0869-0389-1", state="recording", level_dbfs=-18.25)
        result = activity.activity_of(mic(), NOW, beats(payload))
        assert result.level_dbfs == -18.25
        assert result.model_dump(mode="json")["level_dbfs"] == -18.25

        silent = recorder_beat("0869-0389-1", state="recording", level_dbfs=None)
        assert activity.activity_of(mic(), NOW, beats(silent)).level_dbfs is None

        stopped = activity.activity_of(mic(enabled=False), NOW, beats(payload))
        assert stopped.level_dbfs is None

    @pytest.mark.parametrize(
        ("values", "available", "state", "reason"),
        [
            ({"enabled": False}, True, "stopped", None),
            ({"enrollment_state": "pending"}, True, "stopped", None),
            ({"connection_state": "disconnected"}, True, "stopped", None),
            ({}, False, "unknown", None),
            ({}, True, "failed", "no_heartbeat"),
            ({"profile_slug": None}, True, "failed", "no_profile"),
        ],
    )
    def test_without_a_heartbeat(
        self, values: dict[str, Any], available: bool, state: str, reason: str | None
    ) -> None:
        """Not wanted is stopped; unreadable is unknown; wanted but silent is failed."""
        heartbeats = Heartbeats(available)
        result = activity.activity_of(mic(**values), None, heartbeats)
        assert (result.state, result.failure_reason) == (state, reason)

    def test_switched_off_beats_a_lingering_heartbeat(self) -> None:
        """A status file that has not expired yet does not revive a switched-off microphone."""
        microphone = mic(enabled=False)
        payload = recorder_beat(microphone.hardware_id)
        assert activity.activity_of(microphone, None, beats(payload)).state == "stopped"

    def test_another_service_with_the_same_id(self) -> None:
        """Only a Recorder's status counts for a microphone."""
        microphone = mic()
        payload = beat("controller", microphone.hardware_id)
        assert activity.activity_of(microphone, None, beats(payload)).state == "failed"

    @pytest.mark.parametrize(
        ("values", "expected"),
        [([True, True], True), ([True, False], False), ([None], None), ([], None)],
    )
    def test_clock(self, values: list[bool | None], expected: bool | None) -> None:
        """One unsynchronised Recorder is enough; no value is ``None``."""
        payloads = [
            recorder_beat(f"r{i}", clock_synchronized=value) for i, value in enumerate(values)
        ]
        assert activity.clock_synced(beats(*payloads)) is expected


def _component(state: v1.ComponentState) -> v1.ComponentStatus:
    return v1.ComponentStatus(id="x", kind="indexing", state=state, updated_at=NOW)


@pytest.mark.unit
class TestStationStatus:
    """Component states and the overall verdict."""

    @pytest.mark.parametrize(
        ("component", "state"),
        [
            ({"healthy": False, "details": "idle"}, "failed"),
            ({"healthy": True, "details": "idle"}, "idle"),
            ({"healthy": True, "details": "state: outside_window"}, "idle"),
            ({"healthy": True, "details": "state: disabled"}, "stopped"),
            ({"healthy": True, "details": "indexed 3"}, "running"),
            ({}, "running"),
        ],
    )
    def test_part_state(self, component: dict[str, Any], state: str) -> None:
        """A health component's details map to a component state."""
        assert station_status.part_state(component) == state

    def test_processor_parts(self) -> None:
        """Indexer and Janitor as reported; the Upload Worker as ``sync``."""
        processor = beat(
            "processor",
            components={
                "indexer": {"healthy": True, "details": "polling"},
                "janitor": {"healthy": False, "details": "disk full"},
                "upload_worker": {"healthy": True, "details": "uploading"},
            },
            status="error",
        )
        parts = station_status.processor_components(beats(processor), "uploading", NOW)
        assert [(p.id, p.state, p.message) for p in parts] == [
            ("indexing", "idle", "polling"),
            ("retention", "failed", "disk full"),
            ("sync", "running", "uploading"),
        ]
        parts = station_status.processor_components(beats(processor), "disabled", NOW)
        assert parts[-1].state == "stopped"

    def test_processor_silent(self) -> None:
        """Without the Processor its parts failed; with no status, unknown."""
        parts = station_status.processor_components(beats(), "idle", NOW)
        assert {(p.state, p.message) for p in parts} == {("failed", "no_heartbeat")}
        parts = station_status.processor_components(Heartbeats.unavailable(), "idle", NOW)
        assert {p.state for p in parts} == {"unknown"}
        starting = beat("processor", components={"indexer": {"healthy": True}})
        assert station_status.processor_components(beats(starting), "idle", NOW)[-1].state == (
            "starting"
        )

    def test_analyzers(self) -> None:
        """A switched-off analyzer without a heartbeat is stopped; a switched-on one failed."""
        birdnet = beat("birdnet", components={"birdnet": {"healthy": True, "details": "idle"}})
        parts = station_status.analyzer_components(
            ("birdnet", "bats"), ("birdnet",), beats(birdnet), NOW
        )
        assert [(p.id, p.state) for p in parts] == [("bats", "stopped"), ("birdnet", "idle")]
        parts = station_status.analyzer_components(("birdnet",), ("birdnet",), beats(), NOW)
        assert parts[0].state == "failed"

    def test_analyzer_without_location(self) -> None:
        """BirdNET switched on says ``no_location``; a failure or a switched-off one does not."""
        idle = beat("birdnet", components={"birdnet": {"healthy": True, "details": "idle"}})
        sick = beat("birdnet", components={"birdnet": {"healthy": False, "details": "model"}})

        def birdnet(enabled: tuple[str, ...], heartbeats: Heartbeats) -> tuple[str, str | None]:
            (part,) = station_status.analyzer_components(
                ("birdnet",), enabled, heartbeats, NOW, location_known=False
            )
            return part.state, part.message

        assert birdnet(("birdnet",), beats(idle)) == ("idle", station_status.NO_LOCATION)
        assert birdnet(("birdnet",), Heartbeats(False)) == (
            "unknown",
            station_status.NO_LOCATION,
        )
        assert birdnet(("birdnet",), beats(sick))[0] == "failed"
        assert birdnet(("birdnet",), beats(sick))[1] != station_status.NO_LOCATION
        assert birdnet(("birdnet",), beats()) == ("failed", station_status.NO_HEARTBEAT)
        assert birdnet((), beats()) == ("stopped", None)
        (bats,) = station_status.analyzer_components(
            ("bats",), ("bats",), beats(), NOW, location_known=False
        )
        assert bats.message == station_status.NO_HEARTBEAT

    def test_capture_of_an_unknown_recorder(self) -> None:
        """A Recorder for a device the database does not know is shown too."""
        stranger = beat("recorder", "dead-beef", recording={"active": True})
        rows = [station_status.MicrophoneRow(mic(enabled=False), None)]
        [part] = station_status.capture_components(rows, beats(stranger), NOW)
        assert (part.id, part.state) == ("capture:dead-beef", "running")

    @pytest.mark.parametrize(
        ("health_status", "reason"),
        [
            ("ok", "signal"),
            ("error", "crashed"),
            ("error", "stall"),
            ("error", None),
        ],
    )
    def test_unknown_native_recorder_stopped_reports_stopped(
        self,
        health_status: str,
        reason: RecorderStatusReason | None,
    ) -> None:
        """An unknown native Recorder with terminal ``stopped`` state reports ``stopped`` (S7-4)."""
        stopped = HeartbeatPayload(
            service="recorder",
            instance_id="0869-0389-UNKNOWN1",
            timestamp=NOW.timestamp(),
            health={
                "status": health_status,
                "live": False,
                "components": {
                    "recorder": {
                        "healthy": health_status == "ok",
                        "details": f"stopped: {reason}" if reason else "stopped",
                        "required": True,
                    }
                },
            },
            activity="stopped",
            meta={},
            recorder=RecorderStatus(
                state="stopped",
                reason=reason,
                start_count=1,
                frames_dropped=0,
                segments_promoted=0,
                clock_synchronized=False,
            ),
        )
        rows = [station_status.MicrophoneRow(mic(enabled=False), None)]
        [part] = station_status.capture_components(rows, beats(stopped), NOW)
        assert part.id == "capture:0869-0389-UNKNOWN1"
        assert part.kind == "capture"
        assert part.state == "stopped"
        assert part.message == reason
        assert part.microphone_id is None
        assert part.updated_at == NOW
        # A stopped unknown Recorder never degrades the station's overall state.
        assert (
            station_status.overall_state(
                heartbeats_available=True,
                recording_count=1,
                expected_count=1,
                components=[part],
                retention_level="normal",
                clock_synced=True,
            )
            == "ok"
        )

    def test_unknown_native_recorder_non_stopped_preserves_existing_behavior(self) -> None:
        """Recording, healthy standby and unhealthy unknown Recorders keep existing states."""
        recording = recorder_beat("0869-0389-REC1", state="recording")
        unhealthy = recorder_beat("0869-0389-FAIL1", state="standby", reason="device_missing")
        standby_ok = HeartbeatPayload(
            service="recorder",
            instance_id="0869-0389-WAIT1",
            timestamp=NOW.timestamp(),
            health={"status": "ok", "live": True, "components": {}},
            activity="standby",
            meta={},
            recorder=RecorderStatus(
                state="standby",
                reason="no_config",
                start_count=1,
                frames_dropped=0,
                segments_promoted=0,
                clock_synchronized=True,
            ),
        )
        rows = [station_status.MicrophoneRow(mic(enabled=False), None)]
        parts = {
            part.id: part.state
            for part in station_status.capture_components(
                rows, beats(recording, unhealthy, standby_ok), NOW
            )
        }
        assert parts == {
            "capture:0869-0389-REC1": "running",
            "capture:0869-0389-FAIL1": "failed",
            "capture:0869-0389-WAIT1": "running",
        }

    @pytest.mark.parametrize(
        ("changes", "state"),
        [
            ({}, "ok"),
            ({"recording_count": 0}, "error"),
            ({"recording_count": 1, "expected_count": 2}, "degraded"),
            ({"expected_count": 0, "recording_count": 0}, "degraded"),
            ({"heartbeats_available": False, "recording_count": 0}, "degraded"),
            ({"components": [_component("failed")]}, "degraded"),
            ({"retention_level": "critical"}, "degraded"),
            ({"clock_synced": False}, "degraded"),
            ({"clock_synced": None}, "ok"),
            ({"components": [_component("stopped")]}, "ok"),
        ],
    )
    def test_overall_state(self, changes: dict[str, Any], state: str) -> None:
        """Everything recording is ok; nothing recording is error; anything less degraded."""
        values: dict[str, Any] = {
            "heartbeats_available": True,
            "recording_count": 2,
            "expected_count": 2,
            "components": [_component("running")],
            "retention_level": "warning",
            "clock_synced": True,
        }
        assert station_status.overall_state(**(values | changes)) == state

    def test_missing_microphone_capture_component_and_overall_state(self) -> None:
        """Missing microphones yield one capture component and degrade without error (mic2 R2)."""
        from silvasonic.core.schemas.microphone_judgement import (
            MICROPHONE_MISSING,
            MicrophoneJudgement,
            judge_missing_microphones,
        )

        # One capture component for missing_count=1 and also for missing_count=2.
        for count in (1, 2):
            parts = station_status.capture_components([], beats(), NOW, missing_count=count)
            assert len(parts) == 1
            assert parts[0].id == "capture:missing"
            assert parts[0].kind == "capture"
            assert parts[0].state == "stopped"
            assert parts[0].message == MICROPHONE_MISSING
            assert parts[0].microphone_id is None

        assert station_status.capture_components([], beats(), NOW, missing_count=0) == []

        missing_one = judge_missing_microphones((), expected=1)
        assert (
            station_status.overall_state(
                heartbeats_available=True,
                recording_count=1,
                expected_count=1,
                components=[_component("running")],
                retention_level="normal",
                clock_synced=True,
                missing_judgement=missing_one,
            )
            == "degraded"
        )
        # Error on a connected expected microphone still outranks missing_count > 0.
        assert (
            station_status.overall_state(
                heartbeats_available=True,
                recording_count=0,
                expected_count=1,
                components=[_component("running")],
                retention_level="normal",
                clock_synced=True,
                microphone_judgements=[MicrophoneJudgement(expected=True, state="error")],
                missing_judgement=missing_one,
            )
            == "error"
        )


@pytest.mark.unit
class TestSyncReading:
    """The upload window and the target without its secrets."""

    @pytest.mark.parametrize(
        ("window", "hour", "inside"),
        [
            (None, 12, True),
            (("08:00", "18:00"), 12, True),
            (("08:00", "18:00"), 18, False),
            (("22:00", "06:00"), 23, True),
            (("22:00", "06:00"), 5, True),
            (("22:00", "06:00"), 12, False),
            (("06:00", "06:00"), 6, False),
        ],
    )
    def test_window(self, window: tuple[str, str] | None, hour: int, inside: bool) -> None:
        """In UTC, the window may cross midnight and is empty when start equals end."""
        span = TimeWindow(start=window[0], end=window[1]) if window else None
        assert within_window(span, UTC, NOW.replace(hour=hour)) is inside

    @pytest.mark.parametrize(
        ("value", "remote_type", "host"),
        [
            (
                {"remote_type": "sftp", "remote_config": {"host": "nas"}, "poll_interval_s": 0},
                "sftp",
                "nas",
            ),
            ({"remote_type": "sftp", "remote_config": "host=nas"}, "sftp", None),
            ({"remote_type": 7}, None, None),
            (["sftp"], None, None),
        ],
    )
    def test_a_refused_section_keeps_its_target(
        self, value: object, remote_type: str | None, host: str | None
    ) -> None:
        """Only the target of a refused ``sync`` section is read; the rest is not acted on."""
        settings = target_only(value)
        assert settings.remote_type == remote_type
        assert settings.remote_config.get("host") == host
        assert settings.poll_interval_s == 30

    @pytest.mark.parametrize(
        ("address", "shown"),
        [
            ("https://cloud.example.org/dav", "https://cloud.example.org/dav"),
            ("https://user:secret@cloud.example.org/dav", "https://***@cloud.example.org/dav"),
            ("https://u:p@w@cloud.example.org/a@b", "https://***@cloud.example.org/a@b"),
            ("sftp://station@nas:22", "sftp://***@nas:22"),
            ("station@nas", "***@nas"),
            ("nas.local", "nas.local"),
            ("https://cloud.example.org/user@home?x=@", "https://cloud.example.org/user@home?x=@"),
        ],
    )
    def test_a_target_address_never_shows_its_credentials(self, address: str, shown: str) -> None:
        """User and password inside a URL are masked, as the contract's ``url`` promises."""
        assert without_userinfo(address) == shown
        target = target_of(SyncSettings(remote_type="webdav", remote_config={"url": address}))
        assert target is not None
        assert target.url == shown

    def test_target(self) -> None:
        """Encrypted values stay hidden; plain options and the server are shown."""
        settings = SyncSettings(
            remote_type="webdav",
            remote_config={
                "url": "https://cloud.example.org/dav",
                "user": "enc:abc",
                "pass": "enc:def",
                "vendor": "nextcloud",
                "bearer": "plain-but-unknown",
            },
        )
        target = target_of(settings)
        assert target is not None
        assert (target.url, target.username, target.has_secret) == (
            "https://cloud.example.org/dav",
            None,
            True,
        )
        assert target.options == {"vendor": "nextcloud"}
        assert target_of(SyncSettings()) is None
        plain = target_of(SyncSettings(remote_type="s3", remote_config={"user": "station"}))
        assert plain is not None
        assert (plain.username, plain.has_secret) == ("station", False)

    def test_target_state(self) -> None:
        """An archive exists only with the module on and a target type set."""
        set_ = SyncSettings(remote_type="sftp")
        assert target_state_of(False, set_) == "off"
        assert target_state_of(True, SyncSettings()) == "no_target"
        assert target_state_of(True, set_) == "set"

    @pytest.mark.parametrize(
        ("problem", "kind", "reason"),
        [
            ("error: target_full", "connection", "target_full"),
            ("error: connection_error", None, "connection_error"),
            ("error: target_failing", None, "target_failing"),
            ("crash: OSError", "connection", "worker_failed"),
            ("fatal: Missing encryption key", None, "worker_failed"),
            (None, "connection", "connection_error"),
            (None, "target_full", "target_full"),
            (None, "target_failing", "target_failing"),
            (None, None, "upload_failed"),
            ("error: config_invalid", None, "config_invalid"),
            (None, "checksum", "upload_failed"),
        ],
    )
    def test_failing_reason(self, problem: str | None, kind: str | None, reason: str) -> None:
        """The Upload Worker's word first, then the kind of the newest failure."""
        assert failing_reason(problem, kind) == reason

    def test_error_kind(self) -> None:
        """Only a JSON object's text ``kind`` counts."""
        assert error_kind('{"kind": "target_full", "error": "quota"}') == "target_full"
        assert error_kind('{"error": "denied"}') is None
        assert error_kind('{"kind": 3}') is None
        assert error_kind("plain text") is None
        assert error_kind("[1]") is None
        assert error_kind(None) is None
