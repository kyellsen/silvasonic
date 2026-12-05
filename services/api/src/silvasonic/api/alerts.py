"""Alerts: the conditions that need attention now — derived, not stored.

The station keeps no alert table yet: no history, no acknowledgement.  An
alert is a condition read from the same sources as ``GET /station/status``
at the moment of the request, so ``state`` is always ``active`` and a
condition that clears simply disappears (the fleet server keeps the
history).  The codes and their severities are
:mod:`silvasonic.core.schemas.alerts`, shared with the fleet server.

*   ``recording.stalled`` — a microphone that should record has failed
    (subject: the microphone; ``params.reason`` as in its recording state).
    A Recorder still ``starting`` is not stalled, and nothing is judged while
    the heartbeats cannot be read.
*   ``storage.warning`` / ``storage.critical`` — the retention level is
    ``warning``, or ``critical`` or worse.
*   ``clock.unsynced`` — a Recorder reports a clock without a time source.
*   ``station.location_missing`` — BirdNET is switched on and the station
    has no latitude or longitude.
*   ``sync.failing`` — an archive target is set and the upload state is
    ``failing``.
*   ``analysis.failing`` — a switched-on analyzer finished at least
    :data:`ANALYSIS_FAILURES` recordings as ``failed`` in the last
    :data:`ANALYSIS_WINDOW` and none as ``done`` (subject: the module;
    ``params.failed_count``, ``params.last_reason``).  ``skipped`` counts
    neither way, or the recordings an analyzer passes over would hide a
    failure; the first ``done`` clears it.
*   ``analysis.stalled`` — the oldest recording on disk that waits for a
    switched-on analyzer is older than :data:`ANALYSIS_WAIT`, the time the
    Upload Worker waits for an analysis before it archives a recording
    without one (ADR-0040): the worker is dead, or slower than real time
    (subject: the module; ``params.oldest_waiting_at``,
    ``params.overdue_count``).  A Recorder that stops leaves nothing new
    waiting: that is ``recording.stalled``.

**Identity.**  ``id`` is a UUIDv5 of the station, the code and the subject
(``alert_id`` in core): the same while the condition holds, across restarts
of the API, and the same again if it returns.

**Since when.**  ``raised_at`` is the earliest time the station knows the
condition held: the start of a stalled microphone's newest segment (or when
it was first seen), the later of the last change to the location and to
BirdNET's switch, the first upload that failed after the last success, the
oldest failure of a failing analyzer in the window, the moment the oldest
recording waiting for a stalled analyzer passed :data:`ANALYSIS_WAIT`.
Where the station knows no such time, it is when this API process first
saw the condition; that resets when the API restarts.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from silvasonic.api.activity import activity_of, expected_to_record
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.pagination import SortOrder
from silvasonic.api.station_status import MicrophoneRow
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.alerts import ALERT_SEVERITY, AlertCode, alert_id

#: How far back ``analysis.failing`` looks at finished analyses.
ANALYSIS_WINDOW = timedelta(minutes=30)

#: Failures in the window, with no success, that make ``analysis.failing``.
ANALYSIS_FAILURES = 20

#: How long a recording may wait for a switched-on analyzer before that
#: analyzer is ``analysis.stalled``: the default of the archive's
#: ``sync.archive.analysis_wait_h`` (ADR-0040), after which the Upload Worker
#: archives a recording without its analysis — up to 38 GB a day of
#: ultrasound.  A constant until that setting reaches this branch.
ANALYSIS_WAIT = timedelta(hours=24)

#: Severities, most urgent first.
SEVERITY_RANK: Mapping[str, int] = {"critical": 0, "warning": 1, "info": 2}

#: The order of ``GET /alerts``: most urgent first, then newest, then id.
ALERT_ORDER = SortOrder("severity,-raised_at", (), (), (int, int, uuid.UUID))


@dataclass(frozen=True)
class Condition:
    """One thing that is wrong now.

    Attributes:
        code: What is wrong.
        subject: What it is about, if one resource.
        params: Values for the client's message.
        since: The earliest time the station knows it held, if any.
    """

    code: AlertCode
    subject: v1.ResourceRef | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    since: datetime | None = None


@dataclass(frozen=True)
class AnalyzerOutcomes:
    """How one analyzer's analyses finished in the window.

    Attributes:
        analyzer: The analyzer's module id.
        failed_count: Analyses that ended ``failed``.
        done_count: Analyses that ended ``done``.
        first_failed_at: The oldest of the failures.
        last_reason: The ``reason`` of the newest failure.
        oldest_overdue_at: Start of the oldest recording on disk that has
            waited for the analyzer longer than :data:`ANALYSIS_WAIT`.
        overdue_count: The recordings that have.
    """

    analyzer: str
    failed_count: int
    done_count: int
    first_failed_at: datetime | None
    last_reason: str | None
    oldest_overdue_at: datetime | None = None
    overdue_count: int = 0


@dataclass(frozen=True)
class AnalysisReading:
    """The analyzers' outcomes and the recordings waiting, read in one go.

    Attributes:
        outcomes: Per switched-on analyzer.
        pending_count: Recordings on disk that wait for at least one of them.
    """

    outcomes: Sequence[AnalyzerOutcomes]
    pending_count: int


@dataclass(frozen=True)
class StationFacts:
    """What the conditions are judged from (gathered by ``routes.station``)."""

    rows: Sequence[MicrophoneRow]
    heartbeats: Heartbeats
    storage: v1.StorageUsage
    clock_synced: bool | None
    sync: v1.SyncStatus
    sync_failing_since: datetime | None
    #: BirdNET is switched on and the station has no latitude or longitude.
    location_missing: bool
    location_missing_since: datetime | None
    #: Per switched-on analyzer, how its analyses ended in :data:`ANALYSIS_WINDOW`.
    analysis: Sequence[AnalyzerOutcomes] = ()


def conditions(facts: StationFacts) -> list[Condition]:
    """Every condition that holds (see the module docstring)."""
    found: list[Condition] = []
    if facts.heartbeats.available:
        for row in facts.rows:
            microphone = row.microphone
            if not expected_to_record(microphone):
                continue
            activity = activity_of(microphone, row.last_segment_at, facts.heartbeats)
            if activity.state != "failed":
                continue
            found.append(
                Condition(
                    AlertCode.RECORDING_STALLED,
                    v1.ResourceRef(type="microphone", id=str(microphone.id)),
                    {"reason": activity.failure_reason} if activity.failure_reason else {},
                    row.last_segment_at or microphone.first_seen_at,
                )
            )

    level = facts.storage.retention_level
    if level != "normal":
        code = AlertCode.STORAGE_WARNING if level == "warning" else AlertCode.STORAGE_CRITICAL
        found.append(
            Condition(
                code,
                params={"used_percent": facts.storage.used_percent, "retention_level": level},
            )
        )
    if facts.clock_synced is False:
        found.append(Condition(AlertCode.CLOCK_UNSYNCED))
    if facts.location_missing:
        found.append(
            Condition(AlertCode.STATION_LOCATION_MISSING, since=facts.location_missing_since)
        )
    if facts.sync.target_state == "set" and facts.sync.state == "failing":
        found.append(
            Condition(
                AlertCode.SYNC_FAILING,
                params={"pending_count": facts.sync.pending_count},
                since=facts.sync_failing_since,
            )
        )
    for outcome in facts.analysis:
        if outcome.failed_count >= ANALYSIS_FAILURES and outcome.done_count == 0:
            found.append(
                Condition(
                    AlertCode.ANALYSIS_FAILING,
                    v1.ResourceRef(type="module", id=outcome.analyzer),
                    {"failed_count": outcome.failed_count, "last_reason": outcome.last_reason},
                    outcome.first_failed_at,
                )
            )
        if outcome.oldest_overdue_at is not None:
            found.append(
                Condition(
                    AlertCode.ANALYSIS_STALLED,
                    v1.ResourceRef(type="module", id=outcome.analyzer),
                    {
                        "oldest_waiting_at": outcome.oldest_overdue_at,
                        "overdue_count": outcome.overdue_count,
                    },
                    outcome.oldest_overdue_at + ANALYSIS_WAIT,
                )
            )
    return found


class OutcomeCache:
    """The analyzers' reading, taken from the database at most every ``refresh_s``.

    It reads a JSON document per recording on disk; the status is polled
    every few seconds, while the alerts' windows are half an hour and a day.
    """

    def __init__(self, refresh_s: float) -> None:
        """Reuse a reading for ``refresh_s`` seconds."""
        self._refresh = timedelta(seconds=refresh_s)
        self._read: tuple[datetime, frozenset[str], AnalysisReading] | None = None

    async def get(
        self,
        enabled: Iterable[str],
        now: datetime,
        read: Callable[[], Awaitable[AnalysisReading]],
    ) -> AnalysisReading:
        """The reading of ``enabled``: the last one if fresh, else ``read()``."""
        key = frozenset(enabled)
        if self._read is not None:
            at, analyzers, reading = self._read
            if analyzers == key and now - at < self._refresh:
                return reading
        reading = await read()
        self._read = (now, key, reading)
        return reading


class FirstSeen:
    """When this API process first saw each alert that is active now."""

    def __init__(self) -> None:
        """Nothing seen yet."""
        self._seen: dict[uuid.UUID, datetime] = {}

    def update(self, active: Iterable[uuid.UUID], now: datetime) -> Mapping[uuid.UUID, datetime]:
        """Forget alerts no longer active; stamp new ones with ``now``."""
        current = set(active)
        for gone in self._seen.keys() - current:
            del self._seen[gone]
        for alert in current:
            self._seen.setdefault(alert, now)
        return self._seen


def alerts_of(
    found: Iterable[Condition],
    station_id: uuid.UUID | None,
    first_seen: FirstSeen,
    now: datetime,
) -> list[v1.Alert]:
    """The contract's alerts for ``found``."""
    keyed = {
        alert_id(station_id, c.code, (c.subject.type, c.subject.id) if c.subject else None): c
        for c in found
    }
    seen = first_seen.update(keyed, now)
    return [
        v1.Alert(
            id=key,
            code=condition.code,
            severity=ALERT_SEVERITY[condition.code],
            state="active",
            subject=condition.subject,
            params=dict(condition.params),
            raised_at=condition.since or seen[key],
            acknowledged_at=None,
            acknowledged_by=None,
            resolved_at=None,
        )
        for key, condition in keyed.items()
    ]


def counts(alerts: Iterable[v1.Alert]) -> v1.AlertCounts:
    """Active alerts by severity, for ``StationStatus.alerts``."""
    severities = [alert.severity for alert in alerts if alert.state == "active"]
    return v1.AlertCounts(
        critical_count=severities.count("critical"), warning_count=severities.count("warning")
    )


def sort_key(alert: v1.Alert) -> tuple[int, int, uuid.UUID]:
    """The position of an alert in :data:`ALERT_ORDER` (ascending)."""
    return SEVERITY_RANK[alert.severity], -to_epoch_us(alert.raised_at), alert.id
