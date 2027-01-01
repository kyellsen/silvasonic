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
*   ``microphone.missing`` — fewer microphones are accounted for than the
    station expects (severity ``warning``, subject ``None``;
    ``params.expected_count``, ``params.missing_count``; shared core rule
    :func:`~silvasonic.core.schemas.microphone_judgement.judge_missing_microphones`).
    Suppressed during startup grace (within :data:`START_GRACE` of boot or
    while the Controller heartbeat reports ``starting``) and cleared once the
    expected microphones are accounted for.
*   ``storage.warning`` / ``storage.critical`` — the retention level is
    ``warning``, or ``critical`` or worse.
*   ``clock.unsynced`` — a Recorder reports a clock without a time source.
*   ``station.location_missing`` — BirdNET is switched on and the station
    has no latitude or longitude.
*   ``sync.failing`` — the upload state is ``failing``: an archive target
    is set and the upload fails, or the ``sync`` section is one the model
    refuses, whether or not a target can be read from it
    (``params.pending_count``, ``null`` without a target; ``params.reason``,
    an open enum: ``config_invalid`` for a refused section; else the reason
    the Upload Worker ended its last batch with — ``connection_error``,
    ``target_full``, ``target_failing`` — or ``worker_failed`` for any other
    problem it reports; without a word from it, the kind of the newest
    failed upload, ``upload_failed`` if it has none).
*   ``sync.budget_ahead`` — an archive target is set and it uses its budget
    faster than the pace of the period allows (phase ``ahead_of_pace``;
    ``params.used_bytes``, ``params.allowance_bytes``,
    ``params.exhausted_on``).
*   ``sync.budget_exhausted`` — an archive target is set and its budget is
    used up, or its period has ended (phase ``exhausted`` or ``ended``;
    ``params.used_bytes``, ``params.budget_bytes``, ``params.phase``).  The
    budget only warns: the upload goes on (ADR-0040 §2.4).
*   ``analysis.failing`` — a switched-on analyzer finished at least
    :data:`ANALYSIS_FAILURES` recordings as ``failed`` in the last
    :data:`ANALYSIS_WINDOW` and none as ``done`` (subject: the module;
    ``params.failed_count``, ``params.last_reason``).  ``skipped`` counts
    neither way, or the recordings an analyzer passes over would hide a
    failure; the first ``done`` clears it.
*   ``analysis.stalled`` — a switched-on analyzer has finished nothing
    (``done``, ``skipped`` or ``failed``) for :data:`ANALYSIS_STALL` while a
    recording on disk, made in the last day but longer ago than that, waits
    for it: its worker is dead or stuck, since a working one finishes
    recordings of any age
    (subject: the module; ``params.oldest_waiting_at``,
    ``params.last_finished_at``).  Its switching on and the station's boot
    count as a start, so a worker loading its model, or a backlog after a
    restart, does not raise it.  A Recorder that stops leaves nothing
    waiting: that is ``recording.stalled``.  The remedy is a restart.
*   ``analysis.lagging`` — a switched-on analyzer works (it is not
    ``analysis.stalled``), but the oldest recording on disk made since its
    last switching on that still waits for it is older than
    the lag — half the archive's ``sync.archive.analysis_wait_h``, never less
    than :data:`ANALYSIS_STALL` (:func:`analysis_lag`): it does not keep up,
    and after that wait the Upload Worker archives the recordings it waits
    for without their analysis (ADR-0040) (subject: the module;
    ``params.oldest_waiting_at``, ``params.lagging_count``).  A backlog from
    before the switching on does not count.  The remedy is resource limits
    or hardware.

**Identity.**  ``id`` is a UUIDv5 of the station, the code and the subject
(``alert_id`` in core): the same while the condition holds, across restarts
of the API, and the same again if it returns.

**Since when.**  ``raised_at`` is the earliest time the station knows the
condition held: the start of a stalled microphone's newest segment (or when
it was first seen), the later of the last change to the location and to
BirdNET's switch, the first upload that failed after the last success, the
oldest failure of a failing analyzer in the window, the latest of a stalled
analyzer's last finished analysis, its switching on and the station's boot,
the moment the oldest recording waiting for a lagging analyzer passed
the lag.
Where the station knows no such time — ``microphone.missing`` and the budget
alerts among them, since
``exhausted_on`` is a forecast, not a start — it is when this API process
first saw the condition; that resets when the API restarts.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from silvasonic.api.activity import activity_of, expected_to_record
from silvasonic.api.heartbeats import Heartbeats
from silvasonic.api.modules import START_GRACE
from silvasonic.api.station_status import MicrophoneRow, controller_component
from silvasonic.apikit.pagination import SortOrder
from silvasonic.core.archive import BudgetPhase
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.alerts import ALERT_SEVERITY, AlertCode, alert_id
from silvasonic.core.schemas.microphone_judgement import judge_missing_microphones
from silvasonic.core.schemas.settings import ArchiveSettings

#: How far back ``analysis.failing`` looks at finished analyses.
ANALYSIS_WINDOW = timedelta(minutes=30)

#: Failures in the window, with no success, that make ``analysis.failing``.
ANALYSIS_FAILURES = 20

#: How long a switched-on analyzer may finish nothing, while a recording older
#: than this waits, before it is ``analysis.stalled``.  A restart of the stack
#: and the model's loading take minutes; a backlog does not count, since a
#: working worker finishes something whatever the backlog's size.  Half an
#: hour is far inside the day the Upload Worker waits for an analysis.
ANALYSIS_STALL = timedelta(minutes=30)

#: Budget phases that raise ``sync.budget_exhausted``.
EXHAUSTED_PHASES = frozenset({BudgetPhase.EXHAUSTED.value, BudgetPhase.ENDED.value})


def analysis_lag(archive: ArchiveSettings) -> timedelta:
    """How long a recording may wait for a working analyzer before it is ``analysis.lagging``.

    Half the archive's wait for an analysis (``analysis_wait_h``, ADR-0040),
    so there is time to act before recordings are archived unanalysed; never
    less than :data:`ANALYSIS_STALL`, or a short wait would call every
    recording in the works lagging.
    """
    return max(timedelta(hours=archive.analysis_wait_h) / 2, ANALYSIS_STALL)


#: The lag at the archive's default wait (a day): 12 hours.
ANALYSIS_LAG = analysis_lag(ArchiveSettings())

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
        oldest_waiting_at: Start of the oldest recording on disk that waits for
            the analyzer and was made at least :data:`ANALYSIS_STALL` ago.
        last_finished_at: The newest ``finished_at`` of the analyzer, looked
            for where a working worker writes it: beside the oldest waiting
            recording and after it.  Only read when a recording waits.
        enabled_at: When the analyzer's module was last switched.
        oldest_lagging_at: Start of the oldest recording on disk, made since
            ``enabled_at``, that has waited for the analyzer longer than the
            lag (:func:`analysis_lag`).
        lagging_count: The recordings that have.
    """

    analyzer: str
    failed_count: int
    done_count: int
    first_failed_at: datetime | None
    last_reason: str | None
    oldest_waiting_at: datetime | None = None
    last_finished_at: datetime | None = None
    enabled_at: datetime | None = None
    oldest_lagging_at: datetime | None = None
    lagging_count: int = 0


@dataclass(frozen=True)
class AnalysisReading:
    """The analyzers' outcomes and the recordings waiting, read in one go.

    Attributes:
        outcomes: Per switched-on analyzer.
        pending_count: Recordings on disk that wait for at least one of them.
        pending_by_analyzer: Recordings on disk that wait, per analyzer.
    """

    outcomes: Sequence[AnalyzerOutcomes]
    pending_count: int
    pending_by_analyzer: Mapping[str, int] = field(default_factory=dict)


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
    #: When the station's computer booted, if known.
    booted_at: datetime | None = None
    #: When the facts were read; the stalled analyzers are judged against it.
    read_at: datetime | None = None
    #: Why the upload fails, while it does (``sync.failing``'s ``params.reason``).
    sync_failing_reason: str | None = None
    #: How long a recording may wait for a working analyzer (:func:`analysis_lag`).
    analysis_lag: timedelta = ANALYSIS_LAG
    #: Expected microphones from ``/run/silvasonic-hardware/status.json``, if known.
    expected_microphones: int | None = None


def _station_starting(facts: StationFacts, now: datetime) -> bool:
    """Whether the station is still starting up (suppresses ``microphone.missing``)."""
    if facts.booted_at is not None and now - facts.booted_at < START_GRACE:
        return True
    if facts.heartbeats.available and facts.heartbeats.of_service("controller"):
        return controller_component(facts.heartbeats, now).state == "starting"
    return False


def conditions(facts: StationFacts) -> list[Condition]:
    """Every condition that holds (see the module docstring)."""
    found: list[Condition] = []
    now = facts.read_at or datetime.now(UTC)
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

    missing = judge_missing_microphones(
        (row.microphone for row in facts.rows), expected=facts.expected_microphones
    )
    if missing.missing_count > 0 and not _station_starting(facts, now):
        found.append(
            Condition(
                AlertCode.MICROPHONE_MISSING,
                params={
                    "expected_count": missing.target,
                    "missing_count": missing.missing_count,
                },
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
    if facts.sync.state == "failing":
        # Failing needs a target or a refused section: the latter may name none.
        found.append(sync_failing(facts))
    if facts.sync.target_state == "set":
        found += budget_conditions(facts)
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
        stalled = stalled_since(outcome, facts.booted_at, facts.read_at or datetime.now(UTC))
        if stalled is not None:
            found.append(
                Condition(
                    AlertCode.ANALYSIS_STALLED,
                    v1.ResourceRef(type="module", id=outcome.analyzer),
                    {
                        "oldest_waiting_at": outcome.oldest_waiting_at,
                        "last_finished_at": outcome.last_finished_at,
                    },
                    stalled,
                )
            )
        elif outcome.oldest_lagging_at is not None:
            # A dead worker lags too; it is told apart, as its remedy differs.
            found.append(
                Condition(
                    AlertCode.ANALYSIS_LAGGING,
                    v1.ResourceRef(type="module", id=outcome.analyzer),
                    {
                        "oldest_waiting_at": outcome.oldest_lagging_at,
                        "lagging_count": outcome.lagging_count,
                    },
                    outcome.oldest_lagging_at + facts.analysis_lag,
                )
            )
    return found


def sync_failing(facts: StationFacts) -> Condition:
    """``sync.failing`` with its count and reason."""
    params: dict[str, Any] = {"pending_count": facts.sync.pending_count}
    if facts.sync_failing_reason is not None:
        params["reason"] = facts.sync_failing_reason
    return Condition(AlertCode.SYNC_FAILING, params=params, since=facts.sync_failing_since)


def budget_conditions(facts: StationFacts) -> list[Condition]:
    """The archive budget's conditions, judged only while a target is set."""
    found: list[Condition] = []
    archive = facts.sync.archive
    if archive.phase == BudgetPhase.AHEAD_OF_PACE.value:
        found.append(
            Condition(
                AlertCode.SYNC_BUDGET_AHEAD,
                params={
                    "used_bytes": archive.used_bytes,
                    "allowance_bytes": archive.allowance_bytes,
                    "exhausted_on": archive.exhausted_on,
                },
            )
        )
    elif archive.phase in EXHAUSTED_PHASES:
        found.append(
            Condition(
                AlertCode.SYNC_BUDGET_EXHAUSTED,
                params={
                    "used_bytes": archive.used_bytes,
                    "budget_bytes": archive.budget_bytes,
                    "phase": archive.phase,
                },
            )
        )
    return found


def stalled_since(
    outcome: AnalyzerOutcomes, booted_at: datetime | None, now: datetime
) -> datetime | None:
    """Since when an analyzer with a waiting recording has finished nothing, if stalled.

    The start is the latest of its last finished analysis, its switching on
    and the station's boot; it is stalled once that lies
    :data:`ANALYSIS_STALL` back.
    """
    if outcome.oldest_waiting_at is None:
        return None
    starts = [
        moment
        for moment in (outcome.last_finished_at, outcome.enabled_at, booted_at)
        if moment is not None
    ]
    since = max(starts, default=outcome.oldest_waiting_at)
    return since if now - since >= ANALYSIS_STALL else None


#: What a reading is cached under: the switched-on analyzers and the lag.
_ReadingKey = tuple[frozenset[str], timedelta]


class OutcomeCache:
    """The analyzers' reading, taken from the database at most every ``refresh_s``.

    It reads a JSON document per recording on disk; the status is polled
    every few seconds, while the alerts' windows are half an hour and a day.
    One reading at a time: requests that find the reading stale together
    (status, alerts and modules polled in the same second) wait for the
    first one's instead of each scanning the recordings.  If that reading
    fails, the requests that waited for it fail with it rather than each
    trying again in turn: on a database that stays locked, that would be a
    chain of timeouts.  The next request after them reads anew.
    """

    def __init__(self, refresh_s: float) -> None:
        """Reuse a reading for ``refresh_s`` seconds."""
        self._refresh = timedelta(seconds=refresh_s)
        self._read: tuple[datetime, _ReadingKey, AnalysisReading] | None = None
        self._lock = asyncio.Lock()
        #: Readings finished so far, and how the last one of ``key`` failed.
        self._finished = 0
        self._failure: tuple[_ReadingKey, Exception] | None = None

    async def get(
        self,
        enabled: Iterable[str],
        now: datetime,
        read: Callable[[], Awaitable[AnalysisReading]],
        lag: timedelta = ANALYSIS_LAG,
    ) -> AnalysisReading:
        """The reading of ``enabled`` at ``lag``: the last one if fresh, else ``read()``."""
        key: _ReadingKey = (frozenset(enabled), lag)
        if (reading := self._fresh(key, now)) is not None:
            return reading
        finished = self._finished
        async with self._lock:
            # Another request may have read while this one waited.
            if (reading := self._fresh(key, now)) is not None:
                return reading
            if self._finished != finished and self._failure is not None:
                # The reading this request waited for failed.
                failed_key, error = self._failure
                if failed_key == key:
                    raise error
            # A new reading: an earlier failure is no longer what waiters get,
            # also if this one is cancelled rather than failing.
            self._failure = None
            try:
                reading = await read()
            except Exception as error:
                self._failure = (key, error)
                raise
            finally:
                self._finished += 1
            self._read = (now, key, reading)
            return reading

    def _fresh(self, key: _ReadingKey, now: datetime) -> AnalysisReading | None:
        if self._read is None:
            return None
        at, analyzers, reading = self._read
        return reading if analyzers == key and now - at < self._refresh else None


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
