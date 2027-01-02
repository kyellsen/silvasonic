"""What the fleet server makes of a report (``FleetStationState``, ADR-0047 §2.6).

Pure functions of a report and of times handed in: nothing here reads a
clock or a database, so every rule can be tested with a set time.

*   ``silent``: no report within the silence period.
*   ``error``: a connected, enrolled, enabled microphone does not record (or
    is stalled), or the station calls itself ``error``.
*   ``degraded``: an enabled, enrolled microphone is disconnected
    (``microphone_not_connected``, raising no critical alert), the station
    calls itself ``degraded``, a part of the report is missing, the clock is
    not synchronised or off by more than ``CLOCK_OFFSET_LIMIT_S``, or the disk
    is at retention level ``critical`` or above.
*   ``ok`` otherwise.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.fleet import JUDGED_MICROPHONES, StationReport
from silvasonic.core.schemas.microphone_judgement import (
    MICROPHONE_MISSING as MICROPHONE_MISSING,
)
from silvasonic.core.schemas.microphone_judgement import (
    MICROPHONE_NOT_CONNECTED,
    MicrophoneJudgement,
    MissingMicrophonesJudgement,
    judge_microphone,
    judge_missing_microphones,
)

SILENT = "silent"
ERROR = "error"
DEGRADED = "degraded"
OK = "ok"
PENDING = "pending"

#: Every value of ``FleetStationState``.
STATES = (OK, DEGRADED, ERROR, SILENT, PENDING)

#: Seconds between the station's clock and the server's from which a station is degraded.
CLOCK_OFFSET_LIMIT_S = 30.0

#: Retention levels at which the disk makes a station degraded.
_DISK_PRESSURE = frozenset({"critical", "emergency"})

#: Open-enum codes reported in ``FleetStation.degraded_reasons`` (ADR-0047 §2.6).
REPORT_INCOMPLETE = "report_incomplete"
CLOCK_UNSYNCED = "clock_unsynced"
CLOCK_OFFSET = "clock_offset"
DISK_PRESSURE = "disk_pressure"
STATION_DEGRADED = "station_degraded"


@dataclass(frozen=True)
class SilenceRule:
    """When a station counts as silent, at one moment of the server's clock.

    The server cannot have received a report while it was down, so its own
    outage is not a station's silence.  Until it has listened for one whole
    silence period it cannot tell whether a station with an old last report
    is silent: it then neither raises the alert nor resolves it, and shows
    the station as it judged it before the restart.

    Attributes:
        cutoff: A last report at or before this time is too old.
        listened: Whether the server has listened for a whole period.
    """

    cutoff: datetime
    listened: bool

    @classmethod
    def at(
        cls, now: datetime, *, listening_since: datetime, silent_after: timedelta
    ) -> SilenceRule:
        """The rule at ``now`` for a server that has listened since ``listening_since``.

        That is its start, or the last step of its wall clock
        (:class:`~silvasonic.fleet.listening.Listening`).
        """
        cutoff = now - silent_after
        return cls(cutoff=cutoff, listened=listening_since <= cutoff)

    def judge(self, last_report_at: datetime) -> bool | None:
        """Whether a station is silent; ``None`` while the server cannot tell."""
        if last_report_at > self.cutoff:
            return False
        return True if self.listened else None

    def shown(self, last_report_at: datetime, *, alerted: bool) -> bool:
        """Whether a station is shown as silent.

        ``alerted`` says whether its ``station.silent`` alert is active: that
        is the judgement from before a restart, which holds until the server
        can judge again or the station reports.
        """
        silent = self.judge(last_report_at)
        return alerted if silent is None else silent


def _microphone_judgement(microphone: v1.Microphone) -> MicrophoneJudgement:
    """Evaluate ``microphone`` via the shared core rule."""
    return judge_microphone(
        enabled=microphone.enabled,
        enrollment_state=microphone.enrollment_state,
        connection_state=microphone.connection_state,
        recording_state=microphone.recording.state,
    )


def expected_to_record(microphone: v1.Microphone) -> bool:
    """Whether the station is meant to record with this microphone."""
    return _microphone_judgement(microphone).expected


def judged_microphones(report: StationReport) -> list[v1.Microphone]:
    """The microphones the server judges: the first :data:`JUDGED_MICROPHONES` that should record.

    A station lists every microphone it has seen, so an honest report may
    hold more than the server judges; it is taken, and the rest are not
    judged (review of 2026-12-06, S2).
    """
    return [
        microphone for microphone in report.microphones or [] if expected_to_record(microphone)
    ][:JUDGED_MICROPHONES]


def disconnected_microphones(report: StationReport) -> list[v1.Microphone]:
    """The first :data:`JUDGED_MICROPHONES` enabled, enrolled microphones that are disconnected."""
    return [
        microphone
        for microphone in report.microphones or []
        if _microphone_judgement(microphone).reason == MICROPHONE_NOT_CONNECTED
    ][:JUDGED_MICROPHONES]


def stalled_microphones(report: StationReport, stalled_after: timedelta) -> list[v1.Microphone]:
    """The microphones that should record and have had no segment for ``stalled_after``.

    Both times are the station's: when it sent the report and when its last
    segment began, so the station's clock being wrong does not matter.  A
    microphone that never wrote a segment has no time to measure from and is
    not judged here; its recording state shows it.
    """
    return [
        microphone
        for microphone in judged_microphones(report)
        if microphone.recording.last_segment_at is not None
        and report.sent_at - microphone.recording.last_segment_at >= stalled_after
    ]


def dig(document: dict[str, Any] | None, *path: str) -> Any:
    """Follow ``path`` into a JSON document; ``None`` where it ends early."""
    node: Any = document
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def missing_microphones(report: StationReport) -> MissingMicrophonesJudgement | None:
    """Judge missing microphones via the shared core rule; ``None`` if the field is absent."""
    status = report.status
    if status is None or status.recording.missing_count is None:
        return None
    return judge_missing_microphones(reported_missing=status.recording.missing_count)


def degraded_reasons(report: StationReport, *, clock_offset_s: float | None = None) -> list[str]:
    """Why the server judges ``report`` as ``degraded``; empty when no degraded condition holds.

    Evaluated directly from the report so older stations that do not yet
    populate component-level messages still carry a named reason on the
    fleet server (ADR-0047 §2.6).
    """
    reasons: list[str] = []
    if disconnected_microphones(report):
        reasons.append(MICROPHONE_NOT_CONNECTED)
    missing = missing_microphones(report)
    if missing is not None and missing.reason is not None:
        reasons.append(missing.reason)
    if None in (
        report.status,
        report.microphones,
        report.storage,
        report.detection_timeline,
    ):
        reasons.append(REPORT_INCOMPLETE)
    status = report.status
    if status is not None and status.clock.synced is False:
        reasons.append(CLOCK_UNSYNCED)
    if clock_offset_s is not None and abs(clock_offset_s) > CLOCK_OFFSET_LIMIT_S:
        reasons.append(CLOCK_OFFSET)
    if report.storage is not None and report.storage.retention_level in _DISK_PRESSURE:
        reasons.append(DISK_PRESSURE)
    if status is not None and status.state == DEGRADED and not reasons:
        reasons.append(STATION_DEGRADED)
    return reasons


def report_state(report: StationReport, *, clock_offset_s: float, stalled_after: timedelta) -> str:
    """What a report says about its station: ``ok``, ``degraded`` or ``error``."""
    status = report.status
    own_state = status.state if status is not None else None
    not_recording = any(
        _microphone_judgement(microphone).state == ERROR
        for microphone in judged_microphones(report)
    )
    if own_state == ERROR or not_recording or stalled_microphones(report, stalled_after):
        return ERROR
    if degraded_reasons(report, clock_offset_s=clock_offset_s):
        return DEGRADED
    return OK
