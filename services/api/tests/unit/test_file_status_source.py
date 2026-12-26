"""Unit tests for the status files as the API's status source (ADR-0041 §5, stage 1a)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from silvasonic.api.app import create_app
from silvasonic.api.heartbeats import FileStatusSource, Heartbeats, RedisStatusSource
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.heartbeat import HeartbeatPublisher
from silvasonic.core.runtime_status import STATUS_FILE, Freshness, StatusFileWriter
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _beat(service: str, instance_id: str, interval_s: float | None = 10.0) -> HeartbeatPayload:
    recorder = (
        RecorderStatus(
            state="recording",
            start_count=1,
            frames_dropped=0,
            segments_promoted=0,
            clock_synchronized=True,
        )
        if service == "recorder"
        else None
    )
    return HeartbeatPayload(
        service=service,
        instance_id=instance_id,
        timestamp=1_000.0,
        health={"status": "ok", "components": {}},
        activity="recording" if service == "recorder" else "idle",
        meta={},
        interval_s=interval_s,
        recorder=recorder,
    )


def _write(runtime: Path, directory: str, document: str, mtime_s: float = 1_000.0) -> None:
    (runtime / directory).mkdir(exist_ok=True)
    path = runtime / directory / STATUS_FILE
    path.write_text(document)
    os.utime(path, (mtime_s, mtime_s))


def _source(runtime: Path, mono: _Clock, wall: _Clock) -> FileStatusSource:
    return FileStatusSource(runtime, freshness=Freshness(monotonic=mono, wall=wall))


@pytest.mark.unit
class TestFileStatusSource:
    """Heartbeats from the runtime directory."""

    async def test_reads_every_fresh_status(self, tmp_path: Path) -> None:
        """Each instance's file is one heartbeat, keyed by its directory."""
        _write(tmp_path, "processor", _beat("processor", "processor").model_dump_json())
        _write(tmp_path, "mic-1", _beat("recorder", "mic-1").model_dump_json())
        source = _source(tmp_path, _Clock(50.0), _Clock(1_005.0))

        result = await source.read()

        assert result.available
        assert set(result.by_instance) == {"processor", "mic-1"}
        assert [b.instance_id for b in result.of_service("recorder")] == ["mic-1"]

    async def test_stale_status_counts_as_gone(self, tmp_path: Path) -> None:
        """A file unchanged for three intervals is a service that stopped reporting."""
        _write(tmp_path, "processor", _beat("processor", "processor").model_dump_json())
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        source = _source(tmp_path, mono, wall)
        assert "processor" in (await source.read()).by_instance

        mono.now += 29.0
        assert "processor" in (await source.read()).by_instance
        mono.now += 2.0  # 31 s without a change, the limit is 30 s
        assert (await source.read()).by_instance == {}

    async def test_a_new_write_is_fresh_again(self, tmp_path: Path) -> None:
        """A changed file is fresh, whatever the wall clock says about it."""
        _write(tmp_path, "api", _beat("api", "api").model_dump_json())
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        source = _source(tmp_path, mono, wall)
        await source.read()
        mono.now += 100.0
        _write(tmp_path, "api", _beat("api", "api").model_dump_json(), mtime_s=1_001.0)
        assert "api" in (await source.read()).by_instance

    async def test_after_an_idle_hour_a_dead_recorder_is_not_reported(self, tmp_path: Path) -> None:
        """The GUI was closed for an hour; the Recorder wrote on for 5 minutes, then died."""
        _write(tmp_path, "mic-1", _beat("recorder", "mic-1").model_dump_json(), mtime_s=1_000.0)
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        source = _source(tmp_path, mono, wall)
        assert "mic-1" in (await source.read()).by_instance

        _write(tmp_path, "mic-1", _beat("recorder", "mic-1").model_dump_json(), mtime_s=1_300.0)
        mono.now += 3_600.0
        wall.now += 3_600.0
        assert (await source.read()).by_instance == {}

    async def test_a_slow_writer_is_judged_by_its_own_interval(self, tmp_path: Path) -> None:
        """A 20 s heartbeat counts as gone after 60 s, not 30 s."""
        _write(tmp_path, "bats", _beat("bats", "bats", interval_s=20.0).model_dump_json())
        mono, wall = _Clock(50.0), _Clock(1_000.0)
        source = _source(tmp_path, mono, wall)
        await source.read()
        mono.now += 45.0
        assert "bats" in (await source.read()).by_instance

    async def test_old_file_found_at_start_is_stale(self, tmp_path: Path) -> None:
        """A file the API first sees long after its last change is not reported."""
        _write(tmp_path, "processor", _beat("processor", "processor").model_dump_json(), 100.0)
        source = _source(tmp_path, _Clock(5.0), _Clock(1_000.0))
        result = await source.read()
        assert result.available
        assert result.by_instance == {}

    async def test_invalid_and_misplaced_documents_are_skipped(self, tmp_path: Path) -> None:
        """Garbage, and a status that names another instance, report nothing."""
        _write(tmp_path, "broken", "{not json")
        _write(tmp_path, "mic-1", _beat("recorder", "mic-2").model_dump_json())
        _write(tmp_path, "api", _beat("api", "api").model_dump_json())
        source = _source(tmp_path, _Clock(50.0), _Clock(1_000.0))
        assert set((await source.read()).by_instance) == {"api"}

    async def test_higher_contract_version_is_refused_and_logged(self, tmp_path: Path) -> None:
        """A status file or Redis heartbeat with ``contract_version > 1`` is refused and logged."""
        import json

        from silvasonic.api.heartbeats import parse_heartbeats
        from structlog.testing import capture_logs

        v2_same_shape = json.loads(_beat("processor", "processor").model_dump_json())
        v2_same_shape["contract_version"] = 2
        v2_new_shape = {"contract_version": 2, "service": "api", "instance_id": "api"}

        _write(tmp_path, "processor", json.dumps(v2_same_shape))
        _write(tmp_path, "api", json.dumps(v2_new_shape))
        _write(tmp_path, "ok-mic", _beat("recorder", "ok-mic").model_dump_json())
        source = _source(tmp_path, _Clock(50.0), _Clock(1_000.0))

        with capture_logs() as file_logs:
            result = await source.read()

        assert set(result.by_instance) == {"ok-mic"}
        refused = [
            entry for entry in file_logs if entry["event"] == "api.heartbeat_unsupported_version"
        ]
        assert len(refused) == 2
        assert {entry["contract_version"] for entry in refused} == {2}

        with capture_logs() as redis_logs:
            parsed = parse_heartbeats([json.dumps(v2_same_shape), json.dumps(v2_new_shape)])

        assert parsed == {}
        redis_refused = [
            entry for entry in redis_logs if entry["event"] == "api.heartbeat_unsupported_version"
        ]
        assert len(redis_refused) == 2

    async def test_unknown_component_and_state_within_v1_are_tolerated(
        self, tmp_path: Path
    ) -> None:
        """Forward tolerance (M1, B-2): unknown v1.x component and state do not drop status."""
        import json

        from silvasonic.api.heartbeats import parse_heartbeats
        from silvasonic.api.station_status import part_state

        doc = json.loads(_beat("processor", "processor").model_dump_json())
        doc["health"]["components"] = {
            "indexer": {"healthy": True, "details": "ok", "required": True, "state": "degraded"},
            "weather": {"healthy": True, "details": "warm", "required": False, "state": "new_mode"},
        }
        raw = json.dumps(doc)
        _write(tmp_path, "processor", raw)

        source = _source(tmp_path, _Clock(50.0), _Clock(1_000.0))
        file_result = await source.read()
        assert "processor" in file_result.by_instance
        parsed_beat = file_result.by_instance["processor"]
        assert parsed_beat.health.components["indexer"].state is None
        assert "weather" in parsed_beat.health.components
        assert part_state(parsed_beat.health.components["indexer"]) == "running"

        redis_result = parse_heartbeats([raw])
        assert "processor" in redis_result

    async def test_missing_directory_is_unavailable_then_recovers(self, tmp_path: Path) -> None:
        """No directory: nothing is known, which is not "nothing reports"."""
        runtime = tmp_path / "rt"
        source = _source(runtime, _Clock(50.0), _Clock(1_000.0))
        assert (await source.read()) == Heartbeats.unavailable()
        assert (await source.read()).available is False
        runtime.mkdir()
        result = await source.read()
        assert result.available
        assert result.by_instance == {}
        await source.close()

    async def test_reads_what_the_heartbeat_writes(self, tmp_path: Path) -> None:
        """The core writer and this reader agree on path and document."""
        writer = StatusFileWriter.for_instance(tmp_path, "processor")
        publisher = HeartbeatPublisher(
            redis=None, service_name="processor", instance_id="processor", status_file=writer
        )
        publisher.set_meta_provider(lambda: {"indexer": {"active": True}})
        await publisher.publish_once({})

        result = await FileStatusSource(tmp_path).read()

        beat = result.get("processor")
        assert beat is not None
        assert beat.meta["indexer"] == {"active": True}


@pytest.mark.unit
class TestSourceChoice:
    """Where the API reads status from, by its settings."""

    def _app_source(self, tmp_path: Path, settings: ApiSettings) -> object:
        engine = create_station_engine(tmp_path / "unused.db", read_only=True)
        return create_app(settings, engine=engine).state.status_source

    def test_files_where_there_is_a_runtime_directory(self, tmp_path: Path) -> None:
        """SILVASONIC_RUNTIME_PATH set: the status files."""
        settings = ApiSettings(RUNTIME_PATH=tmp_path)
        assert isinstance(self._app_source(tmp_path, settings), FileStatusSource)

    def test_redis_without_one(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset: the Redis keys, as before the stage."""
        monkeypatch.delenv("SILVASONIC_RUNTIME_PATH", raising=False)
        settings = ApiSettings()
        assert isinstance(self._app_source(tmp_path, settings), RedisStatusSource)
