"""Unit tests for native Rust Recorder status mapping and stopped-state freshness (N-7, R4).

Feeds the drift-checked Rust golden files under ``contracts/service-status/examples/``
through :func:`activity_from_beat`, :func:`clock_synced`, and :class:`FileStatusSource`,
verifying both the new typed ``recorder`` block and backward compatibility with the
legacy container Recorder's ``watchdog_*`` keys.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from silvasonic.api.activity import activity_from_beat, clock_synced
from silvasonic.api.heartbeats import FileStatusSource, Heartbeats
from silvasonic.core.runtime_status import STATUS_FILE, Freshness
from silvasonic.core.schemas.status import HeartbeatPayload, RecorderStatus, RecorderStatusReason

REPO_ROOT = Path(__file__).resolve().parents[4]
STATUS_EXAMPLES = REPO_ROOT / "contracts" / "service-status" / "examples"


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _load_golden(name: str) -> HeartbeatPayload:
    return HeartbeatPayload.model_validate_json(
        (STATUS_EXAMPLES / name).read_text(encoding="utf-8")
    )


@pytest.mark.unit
class TestRustRecorderStatusMapping:
    """Station API maps native Recorder ``recorder`` payloads and keeps legacy fallback."""

    def test_golden_recording_maps_state_counters_and_clock(self) -> None:
        beat = _load_golden("valid_recorder_rust_recording.json")
        last_seg = datetime(2027, 1, 1, 6, 29, 50, tzinfo=UTC)

        activity = activity_from_beat(beat, last_segment_at=last_seg)

        assert activity.state == "recording"
        assert activity.segment_count == 2
        assert activity.restart_count == 0  # start_count 1 -> 0 restarts
        assert activity.restart_limit is None
        assert "restart_limit" not in activity.model_dump(mode="json")
        assert activity.failure_reason is None
        assert activity.last_segment_at == last_seg
        assert (
            clock_synced(Heartbeats(available=True, by_instance={beat.instance_id: beat})) is True
        )

    def test_golden_standby_device_missing_maps_to_failed(self) -> None:
        beat = _load_golden("valid_recorder_rust_standby.json")

        activity = activity_from_beat(beat, last_segment_at=None)

        assert activity.state == "failed"
        assert activity.segment_count == 0
        assert activity.restart_count == 1  # start_count 2 -> 1 restart
        assert activity.restart_limit is None
        assert activity.failure_reason == "device_missing"
        assert (
            clock_synced(Heartbeats(available=True, by_instance={beat.instance_id: beat})) is True
        )

    def test_golden_stopped_stall_maps_to_failed_without_poisoning_clock(self) -> None:
        beat = _load_golden("valid_recorder_rust_stopped.json")

        activity = activity_from_beat(beat, last_segment_at=None)

        assert activity.state == "failed"
        assert activity.segment_count == 2
        assert activity.restart_count == 2  # start_count 3 -> 2 restarts
        assert activity.restart_limit is None
        assert activity.failure_reason == "stall"
        assert beat.recorder is not None
        assert beat.recorder.clock_synchronized is False
        # Terminal stopped beats never expire, so they must not report live clock sync state.
        assert (
            clock_synced(Heartbeats(available=True, by_instance={beat.instance_id: beat})) is None
        )

    @pytest.mark.parametrize(
        ("reason", "expected_state"),
        [
            ("no_config", "starting"),
            ("config_rejected", "failed"),
            ("device_missing", "failed"),
            ("device_busy", "failed"),
        ],
    )
    def test_standby_reasons_map_operator_actionable_ones_to_failed(
        self, reason: RecorderStatusReason, expected_state: str
    ) -> None:
        beat = HeartbeatPayload(
            service="recorder",
            instance_id="0869-0389-00000000CAFE",
            timestamp=1_798_785_000.0,
            health={
                "status": "ok" if reason == "no_config" else "error",
                "live": True,
                "components": {},
            },
            activity="standby",
            meta={},
            recorder=RecorderStatus(
                state="standby",
                reason=reason,
                start_count=1,
                frames_dropped=0,
                segments_promoted=0,
                clock_synchronized=True,
            ),
        )

        activity = activity_from_beat(beat, last_segment_at=None)

        assert activity.state == expected_state
        assert activity.failure_reason == reason
        assert activity.restart_count == 0
        assert activity.restart_limit is None

    def test_recording_with_config_rejected_stays_recording_with_reason(self) -> None:
        beat = _load_golden("valid_recorder_recording_config_rejected.json")

        activity = activity_from_beat(beat, last_segment_at=None)

        assert activity.state == "recording"
        assert activity.failure_reason == "config_rejected"
        assert activity.segment_count == 421
        assert activity.restart_count == 0
        assert activity.restart_limit is None

    def test_legacy_watchdog_status_maps_as_before(self) -> None:
        beat = HeartbeatPayload(
            service="recorder",
            instance_id="0869-0389-00000000CAFE",
            timestamp=1_798_785_000.0,
            health={"status": "error", "live": True, "components": {}},
            activity="error",
            meta={
                "recording": {
                    "active": False,
                    "segments_promoted": 17,
                    "watchdog_restarts": 5,
                    "watchdog_max_restarts": 5,
                    "watchdog_giving_up": True,
                    "watchdog_last_failure": "alsa xrun loop",
                    "clock_synchronized": False,
                }
            },
        )

        activity = activity_from_beat(beat, last_segment_at=None)

        assert activity.state == "failed"
        assert activity.segment_count == 17
        assert activity.restart_count == 5
        assert activity.restart_limit == 5
        assert activity.failure_reason == "alsa xrun loop"
        assert (
            clock_synced(Heartbeats(available=True, by_instance={beat.instance_id: beat})) is False
        )


@pytest.mark.unit
class TestStoppedStatusNeverGoesStale:
    """A ``stopped`` Recorder status stays readable past three intervals (N-7, B-5)."""

    async def test_stopped_status_older_than_three_intervals_is_still_read(
        self, tmp_path: Path
    ) -> None:
        stopped_raw = (STATUS_EXAMPLES / "valid_recorder_rust_stopped.json").read_text(
            encoding="utf-8"
        )
        recording_raw = (STATUS_EXAMPLES / "valid_recorder_rust_recording.json").read_text(
            encoding="utf-8"
        )

        stopped_beat = HeartbeatPayload.model_validate_json(stopped_raw)
        stopped_dir = tmp_path / stopped_beat.instance_id
        stopped_dir.mkdir()
        stopped_file = stopped_dir / STATUS_FILE
        stopped_file.write_text(stopped_raw, encoding="utf-8")
        os.utime(stopped_file, (1_000.0, 1_000.0))

        # Put a second recording instance beside it to verify normal staleness still works.
        other_rec = HeartbeatPayload.model_validate_json(recording_raw).model_copy(
            update={"instance_id": "19f7-0003-port1-3.2"}
        )
        rec_dir = tmp_path / other_rec.instance_id
        rec_dir.mkdir()
        rec_file = rec_dir / STATUS_FILE
        rec_file.write_text(other_rec.model_dump_json(), encoding="utf-8")
        os.utime(rec_file, (1_000.0, 1_000.0))

        mono, wall = _Clock(100.0), _Clock(1_000.0)
        source = FileStatusSource(tmp_path, freshness=Freshness(monotonic=mono, wall=wall))

        # Initial read sees both.
        first = await source.read()
        assert set(first.by_instance) == {stopped_beat.instance_id, other_rec.instance_id}

        # Advance well past 3 * 10 s = 30 s (e.g. 600 s).
        mono.now += 600.0
        wall.now += 600.0
        later = await source.read()

        assert stopped_beat.instance_id in later.by_instance
        stopped_recorder = later.by_instance[stopped_beat.instance_id].recorder
        assert stopped_recorder is not None
        assert stopped_recorder.state == "stopped"
        assert other_rec.instance_id not in later.by_instance

    async def test_stopped_status_already_old_at_api_start_is_still_read(
        self, tmp_path: Path
    ) -> None:
        stopped_raw = (STATUS_EXAMPLES / "valid_recorder_rust_stopped.json").read_text(
            encoding="utf-8"
        )
        stopped_beat = HeartbeatPayload.model_validate_json(stopped_raw)
        stopped_dir = tmp_path / stopped_beat.instance_id
        stopped_dir.mkdir()
        stopped_file = stopped_dir / STATUS_FILE
        stopped_file.write_text(stopped_raw, encoding="utf-8")
        os.utime(stopped_file, (100.0, 100.0))

        source = FileStatusSource(
            tmp_path, freshness=Freshness(monotonic=_Clock(10.0), wall=_Clock(5_000.0))
        )
        result = await source.read()
        assert stopped_beat.instance_id in result.by_instance

    async def test_stopped_unsynced_recorder_does_not_poison_live_clock_synced(
        self, tmp_path: Path
    ) -> None:
        """An aged terminal ``stopped`` beat must not poison ``clock_synced()`` (Finding 3)."""
        stopped_beat = _load_golden("valid_recorder_rust_stopped.json")
        assert stopped_beat.recorder is not None
        assert stopped_beat.recorder.clock_synchronized is False
        stopped_dir = tmp_path / stopped_beat.instance_id
        stopped_dir.mkdir()
        stopped_file = stopped_dir / STATUS_FILE
        stopped_file.write_text(stopped_beat.model_dump_json(), encoding="utf-8")
        os.utime(stopped_file, (1_000.0, 1_000.0))

        # Live recording microphone reporting NTP clock_synchronized=True after NTP locks.
        live_rec = _load_golden("valid_recorder_rust_recording.json").model_copy(
            update={"instance_id": "19f7-0003-port1-3.2"}
        )
        assert live_rec.recorder is not None
        assert live_rec.recorder.clock_synchronized is True
        live_dir = tmp_path / live_rec.instance_id
        live_dir.mkdir()
        live_file = live_dir / STATUS_FILE
        live_file.write_text(live_rec.model_dump_json(), encoding="utf-8")
        os.utime(live_file, (1_600.0, 1_600.0))

        source = FileStatusSource(
            tmp_path, freshness=Freshness(monotonic=_Clock(700.0), wall=_Clock(1_602.0))
        )
        hbs = await source.read()
        assert set(hbs.by_instance) == {stopped_beat.instance_id, live_rec.instance_id}
        assert clock_synced(hbs) is True

        # A stopped beat with clock_synchronized=True alone also must not claim live sync.
        stopped_synced = stopped_beat.model_copy(
            update={
                "recorder": stopped_beat.recorder.model_copy(update={"clock_synchronized": True})
            }
        )
        assert (
            clock_synced(
                Heartbeats(available=True, by_instance={stopped_synced.instance_id: stopped_synced})
            )
            is None
        )

        # A LIVE standby/recording beat with clock_synchronized=False MUST still report False.
        live_unsynced = _load_golden("valid_recorder_rust_standby.json")
        assert live_unsynced.recorder is not None
        live_unsynced = live_unsynced.model_copy(
            update={
                "recorder": live_unsynced.recorder.model_copy(update={"clock_synchronized": False})
            }
        )
        assert (
            clock_synced(
                Heartbeats(
                    available=True,
                    by_instance={
                        live_rec.instance_id: live_rec,
                        live_unsynced.instance_id: live_unsynced,
                    },
                )
            )
            is False
        )
