"""Whether a microphone records, from the database and its Recorder's heartbeat.

The database knows what is wanted: a microphone that is switched off, not
enrolled or disconnected is ``stopped`` (the contract's definition), whatever
a lingering heartbeat says — the Controller stops its Recorder within one
reconciliation, while the heartbeat expires only after three intervals.

For every other microphone the Recorder's heartbeat (instance id = the
microphone's ``hardware_id``, ``meta.recording``) tells what happens:

*   ``recording`` — the capture pipeline is active.
*   ``starting`` — the Recorder runs but its pipeline is not active yet, or
    its watchdog is restarting it.
*   ``failed`` — the watchdog gave up, the Recorder reports itself unhealthy,
    no Recorder reports (``no_heartbeat``), or the microphone has no profile,
    without which the Controller starts no Recorder (``no_profile``).
*   ``unknown`` — the heartbeats cannot be read.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from silvasonic.api.heartbeats import Heartbeats, as_int, as_text, first_problem, healthy
from silvasonic.core.database.models import Microphone
from silvasonic.core.heartbeat import HeartbeatPayload
from silvasonic.core.schemas import api as v1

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
    return (
        microphone.enabled
        and microphone.enrollment_state == "enrolled"
        and microphone.connection_state == "connected"
    )


def recorder_meta(beat: HeartbeatPayload) -> Mapping[str, Any]:
    """The Recorder's ``meta.recording`` block, or an empty mapping."""
    recording = beat.meta.get("recording")
    return recording if isinstance(recording, Mapping) else {}


def recorder_beat(heartbeats: Heartbeats, microphone: Microphone) -> HeartbeatPayload | None:
    """The heartbeat of the microphone's Recorder, if one reports."""
    beat = heartbeats.get(microphone.hardware_id)
    return beat if beat is not None and beat.service == RECORDER_SERVICE else None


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
    )


def activity_from_beat(
    beat: HeartbeatPayload, last_segment_at: datetime | None
) -> v1.RecordingActivity:
    """The recording state a Recorder's heartbeat reports."""
    if beat.recorder is not None:
        return _activity_from_native_recorder(beat, last_segment_at)
    meta = recorder_meta(beat)
    failure: str | None = None
    if meta.get("watchdog_giving_up") is True:
        state: v1.ActivityState = "failed"
        failure = as_text(meta.get("watchdog_last_failure")) or "watchdog_gave_up"
    elif meta.get("active") is True:
        state = "recording"
    elif not healthy(beat):
        state = "failed"
        failure = first_problem(beat) or "unhealthy"
    else:
        state = "starting"
    return v1.RecordingActivity(
        state=state,
        last_segment_at=last_segment_at,
        segment_count=as_int(meta.get("segments_promoted")),
        restart_count=as_int(meta.get("watchdog_restarts")),
        restart_limit=as_int(meta.get("watchdog_max_restarts")),
        failure_reason=failure,
    )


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


def _clock_synced_of_beat(beat: HeartbeatPayload) -> object:
    """Read clock sync from a live Recorder beat, ignoring terminal ``stopped`` beats."""
    if beat.recorder is not None:
        if beat.recorder.state == "stopped":
            return None
        if beat.recorder.clock_synchronized is not None:
            return beat.recorder.clock_synchronized
    return recorder_meta(beat).get("clock_synchronized")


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
