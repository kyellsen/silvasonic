"""Red-first unit tests for R2: API reads Recorder status strictly from typed status files.

Decisions 2 & 3 (ADR-0042, ADR-0051):
- The Station API NEVER learns Recorder state from Redis (`RedisStatusSource`
  ignores `service == "recorder"` snapshots while keeping other services).
- `FileStatusSource` requires the typed `recorder` block for `service == "recorder"`.
- `activity.py` drops the legacy `meta.recording` / `watchdog_*` fallback.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from silvasonic.api.activity import activity_from_beat, clock_synced, recorder_beat
from silvasonic.api.heartbeats import FileStatusSource, Heartbeats, RedisStatusSource
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.runtime_status import STATUS_FILE, Freshness
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus

INSTANCE_ID = "0869-0389-00000000CAFE"


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _native_recorder_beat(instance_id: str = INSTANCE_ID) -> HeartbeatPayload:
    return HeartbeatPayload(
        service="recorder",
        instance_id=instance_id,
        timestamp=1_798_785_000.0,
        health={"status": "ok", "live": True, "components": {}},
        activity="recording",
        meta={},
        interval_s=10.0,
        recorder=RecorderStatus(
            state="recording",
            start_count=1,
            frames_dropped=0,
            segments_promoted=4,
            config_revision=1,
            profile_slug="ultramic_384_evo",
            clock_synchronized=True,
        ),
    )


def _legacy_recorder_beat(instance_id: str = INSTANCE_ID) -> HeartbeatPayload:
    return HeartbeatPayload(
        service="recorder",
        instance_id=instance_id,
        timestamp=1_798_785_000.0,
        health={"status": "ok", "live": True, "components": {}},
        activity="recording",
        meta={
            "recording": {
                "active": True,
                "segments_promoted": 17,
                "watchdog_restarts": 2,
                "watchdog_max_restarts": 5,
                "watchdog_giving_up": False,
                "clock_synchronized": False,
            }
        },
        interval_s=10.0,
    )


def _processor_beat() -> HeartbeatPayload:
    return HeartbeatPayload(
        service="processor",
        instance_id="processor",
        timestamp=1_798_785_000.0,
        health={"status": "ok", "live": True, "components": {}},
        activity="running",
        meta={},
        interval_s=10.0,
    )


class _FakeRedis:
    def __init__(self, items: dict[str, str]) -> None:
        self._items = items
        self.aclose = AsyncMock()

    async def scan_iter(self, match: str = "*", count: int = 100) -> AsyncIterator[str]:
        _ = (match, count)
        for key in self._items:
            yield key

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [self._items.get(key) for key in keys]


@pytest.mark.unit
class TestApiRecorderStatusCutover:
    """API reads Recorder state from typed status files only, never from Redis or legacy meta."""

    async def test_redis_status_source_ignores_recorder_heartbeats(self) -> None:
        fake_redis: Any = _FakeRedis(
            {
                f"silvasonic:status:{INSTANCE_ID}": _native_recorder_beat().model_dump_json(),
                "silvasonic:status:legacy-mic": _legacy_recorder_beat(
                    "legacy-mic"
                ).model_dump_json(),
                "silvasonic:status:processor": _processor_beat().model_dump_json(),
            }
        )
        source = RedisStatusSource("redis://unused:6379/0", client=fake_redis)

        hbs = await source.read()

        assert hbs.available is True
        assert hbs.of_service("recorder") == []
        assert hbs.get(INSTANCE_ID) is None
        assert hbs.get("legacy-mic") is None
        assert hbs.get("processor") is not None

    async def test_file_status_source_rejects_untyped_recorder_status(self, tmp_path: Path) -> None:
        for directory, beat in (
            (INSTANCE_ID, _native_recorder_beat()),
            ("legacy-mic", _legacy_recorder_beat("legacy-mic")),
            ("processor", _processor_beat()),
        ):
            inst = tmp_path / directory
            inst.mkdir()
            status_file = inst / STATUS_FILE
            status_file.write_text(beat.model_dump_json(), encoding="utf-8")
            os.utime(status_file, (1_000.0, 1_000.0))

        source = FileStatusSource(
            tmp_path, freshness=Freshness(monotonic=_Clock(50.0), wall=_Clock(1_002.0))
        )
        hbs = await source.read()

        assert hbs.available is True
        assert set(hbs.by_instance) == {INSTANCE_ID, "processor"}
        assert hbs.get("legacy-mic") is None

    def test_activity_and_clock_synced_ignore_legacy_meta_recording_fallback(self) -> None:
        legacy = _legacy_recorder_beat()
        mic = Microphone(
            hardware_id=INSTANCE_ID,
            name="UltraMic",
            serial_number="00000000CAFE",
            model="UltraMic",
            connection_state="connected",
            enrollment_state="enrolled",
            enabled=True,
            profile_slug="ultramic_384_evo",
            hardware={},
        )
        hbs = Heartbeats(available=True, by_instance={INSTANCE_ID: legacy})

        # Untyped Recorder heartbeat is not accepted as a live Recorder beat.
        assert recorder_beat(hbs, mic) is None

        # Direct call also ignores legacy meta.recording / watchdog_* fields.
        activity = activity_from_beat(legacy, last_segment_at=None)
        assert activity.state == "failed"
        assert activity.failure_reason == "no_heartbeat"
        assert activity.segment_count is None
        assert activity.restart_count is None
        assert activity.restart_limit is None

        # clock_synced ignores legacy meta.recording["clock_synchronized"].
        assert clock_synced(hbs) is None
