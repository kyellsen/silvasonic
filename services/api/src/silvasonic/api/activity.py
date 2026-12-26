"""Whether a microphone records, from the database and its native Recorder's status file.

The database knows what is wanted: a microphone that is switched off, not
enrolled or disconnected is ``stopped`` (the contract's definition), whatever
a lingering status file says — the Controller removes its config file within
one reconciliation.

For every other microphone the native Recorder's typed ``recorder`` block in
``<runtime>/<hardware_id>/status.json`` (ADR-0042, ADR-0051) tells what
happens:

*   ``recording`` — the native capture pipeline is active.
*   ``starting`` — the Recorder is in ``standby`` with ``reason="no_config"``.
*   ``failed`` — the Recorder is ``stopped`` or in operator-actionable
    ``standby`` (``device_missing``, ``device_busy``, ``config_rejected``),
    no typed Recorder status file reports (``no_heartbeat``), or the
    microphone has no profile (``no_profile``).
*   ``unknown`` — the status files cannot be read.
"""

from __future__ import annotations

from datetime import datetime

from silvasonic.api.heartbeats import Heartbeats
from silvasonic.core.database.models import Microphone
from silvasonic.core.heartbeat import HeartbeatPayload
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.microphone_judgement import judge_microphone

#: ``failure_reason`` when an expected microphone has no Recorder reporting.
NO_HEARTBEAT = "no_heartbeat"

#: ``failure_reason`` when an expected microphone has no profile to record with.
NO_PROFILE = "no_profile"

#: Service name in a Recorder's heartbeat.
RECORDER_SERVICE = "recorder"

#: Native Recorder standby reasons that represent a transient wait (no operator action).
#: Every other standby reason (``config_rejected``, ``device_missing``, ``device_busy``)
#: requires operator or hardware intervention and maps to ``failed`` (ADR-0042, N-7).
_STANDBY_STARTING_REASONS = frozenset({"no_config"})


def expected_to_record(microphone: Microphone) -> bool:
    """Connected, enrolled and enabled: the microphone should record (contract)."""
    return judge_microphone(
        enabled=microphone.enabled,
        enrollment_state=microphone.enrollment_state,
        connection_state=microphone.connection_state,
        recording_state="unknown",
    ).expected


def recorder_beat(heartbeats: Heartbeats, microphone: Microphone) -> HeartbeatPayload | None:
    """The typed native Recorder status of ``microphone``, if one reports."""
    beat = heartbeats.get(microphone.hardware_id)
    if beat is None or beat.service != RECORDER_SERVICE or beat.recorder is None:
        return None
    return beat


def _activity_from_native_recorder(
    beat: HeartbeatPayload, last_segment_at: datetime | None
) -> v1.RecordingActivity:
    """Map a native Recorder's typed ``recorder`` block into ``RecordingActivity`` (N-7)."""
    rec = beat.recorder
    assert rec is not None  # caller checks beat.recorder is not None
    if rec.state == "recording":
        state: v1.ActivityState = "recording"
        failure: str | None = rec.reason
    elif rec.state == "stopped":
        state = "failed"
        failure = rec.reason or "stopped"
    elif rec.reason in _STANDBY_STARTING_REASONS:
        state = "starting"
        failure = rec.reason
    else:
        state = "failed"
        failure = rec.reason or "standby"
    return v1.RecordingActivity(
        state=state,
        last_segment_at=last_segment_at,
        segment_count=rec.segments_promoted,
        restart_count=max(0, rec.start_count - 1),
        restart_limit=None,
        failure_reason=failure,
        level_dbfs=rec.level_dbfs,
    )


def activity_from_beat(
    beat: HeartbeatPayload, last_segment_at: datetime | None
) -> v1.RecordingActivity:
    """The recording state a native Recorder's status payload reports."""
    if beat.recorder is None:
        return v1.RecordingActivity(
            state="failed",
            last_segment_at=last_segment_at,
            failure_reason=NO_HEARTBEAT,
        )
    return _activity_from_native_recorder(beat, last_segment_at)


def activity_of(
    microphone: Microphone, last_segment_at: datetime | None, heartbeats: Heartbeats
) -> v1.RecordingActivity:
    """Whether and how ``microphone`` records right now."""
    if not expected_to_record(microphone):
        return v1.RecordingActivity(state="stopped", last_segment_at=last_segment_at)
    if not heartbeats.available:
        return v1.RecordingActivity(state="unknown", last_segment_at=last_segment_at)
    beat = recorder_beat(heartbeats, microphone)
    if beat is not None:
        return activity_from_beat(beat, last_segment_at)
    reason = NO_PROFILE if microphone.profile_slug is None else NO_HEARTBEAT
    return v1.RecordingActivity(
        state="failed", last_segment_at=last_segment_at, failure_reason=reason
    )


def _clock_synced_of_beat(beat: HeartbeatPayload) -> bool | None:
    """Read clock sync from a live native Recorder beat, ignoring terminal ``stopped`` beats."""
    if beat.recorder is None or beat.recorder.state == "stopped":
        return None
    return beat.recorder.clock_synchronized


def clock_synced(heartbeats: Heartbeats) -> bool | None:
    """Whether the station clock is synchronised, as live Recorders check it.

    Every live Recorder checks the kernel clock per segment (Issue 002).  One
    that reports ``False`` wins; terminal ``stopped`` status files never expire
    so they are excluded, and ``None`` is returned while no live Recorder
    reports a value.
    """
    values = {_clock_synced_of_beat(beat) for beat in heartbeats.of_service(RECORDER_SERVICE)}
    if False in values:
        return False
    if True in values:
        return True
    return None
