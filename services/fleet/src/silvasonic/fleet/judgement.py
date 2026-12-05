"""What the fleet server makes of a report (``FleetStationState``, ADR-0047 §2.6).

Pure functions of a report and of times handed in: nothing here reads a
clock or a database, so every rule can be tested with a set time.

*   ``silent``: no report within the silence period.
*   ``error``: an enrolled, enabled microphone does not record, or the
    station calls itself ``error``.
*   ``degraded``: the station calls itself ``degraded``, a part of the
    report is missing, the clock is not synchronised or off by more than
    ``CLOCK_OFFSET_LIMIT_S``, or the disk is at retention level
    ``critical`` or above.
*   ``ok`` otherwise.
"""

from datetime import datetime, timedelta
from typing import Any

from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import StationReport

SILENT = "silent"
ERROR = "error"
DEGRADED = "degraded"
OK = "ok"

#: Every value of ``FleetStationState``.
STATES = (OK, DEGRADED, ERROR, SILENT)

#: Seconds between the station's clock and the server's from which a station is degraded.
CLOCK_OFFSET_LIMIT_S = 30.0

#: Recording states of a microphone that say it does not record.
_NOT_RECORDING = frozenset({"stopped", "failed"})

#: Retention levels at which the disk makes a station degraded.
_DISK_PRESSURE = frozenset({"critical", "emergency"})


def silent_cutoff(
    *, now: datetime, started_at: datetime, silent_after: timedelta
) -> datetime | None:
    """The latest time of a last report that makes its station silent now.

    The server cannot have received a report while it was down, so its own
    outage is not a station's silence: the period counts from the later of
    the last report and the server's start.  Until the server itself has run
    for one period nobody is silent, and there is no such time: ``None``.
    """
    cutoff = now - silent_after
    return cutoff if started_at <= cutoff else None


def is_silent(
    last_report_at: datetime, *, now: datetime, started_at: datetime, silent_after: timedelta
) -> bool:
    """Whether a station has been silent for the whole silence period."""
    cutoff = silent_cutoff(now=now, started_at=started_at, silent_after=silent_after)
    return cutoff is not None and last_report_at <= cutoff


def expected_to_record(microphone: v1.Microphone) -> bool:
    """Whether the station is meant to record with this microphone."""
    return microphone.enabled and microphone.enrollment_state == "enrolled"


def stalled_microphones(report: StationReport, stalled_after: timedelta) -> list[v1.Microphone]:
    """The microphones that should record and have had no segment for ``stalled_after``.

    Both times are the station's: when it sent the report and when its last
    segment began, so the station's clock being wrong does not matter.  A
    microphone that never wrote a segment has no time to measure from and is
    not judged here; its recording state shows it.
    """
    return [
        microphone
        for microphone in report.microphones or []
        if expected_to_record(microphone)
        and microphone.recording.last_segment_at is not None
        and report.sent_at - microphone.recording.last_segment_at >= stalled_after
    ]


def _dig(document: dict[str, Any] | None, *path: str) -> Any:
    """Follow ``path`` into a JSON document; ``None`` where it ends early."""
    node: Any = document
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def status_value(report: StationReport, *path: str) -> Any:
    """A value of the report's ``status`` document, ``None`` if it is not there."""
    return _dig(report.status, *path)


def report_state(report: StationReport, *, clock_offset_s: float, stalled_after: timedelta) -> str:
    """What a report says about its station: ``ok``, ``degraded`` or ``error``."""
    own_state = status_value(report, "state")
    not_recording = any(
        expected_to_record(microphone) and microphone.recording.state in _NOT_RECORDING
        for microphone in report.microphones or []
    )
    if own_state == ERROR or not_recording or stalled_microphones(report, stalled_after):
        return ERROR
    part_missing = None in (
        report.status,
        report.microphones,
        report.storage,
        report.detection_timeline,
    )
    if (
        own_state == DEGRADED
        or part_missing
        or status_value(report, "clock", "synced") is False
        or abs(clock_offset_s) > CLOCK_OFFSET_LIMIT_S
        or (report.storage is not None and report.storage.retention_level in _DISK_PRESSURE)
    ):
        return DEGRADED
    return OK
