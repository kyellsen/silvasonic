"""Raising and resolving alerts (ADR-0047 §2.6).

Two conditions make an alert, both judged from what the server stores:

*   ``station.silent``: no report within the silence period.
*   ``recording.stalled``: the last report shows a microphone that should
    record without a segment for the stalled period.  The subject is the
    microphone.

One pass looks at every station, raises what is wrong and not raised yet,
and resolves what is raised and over.  What cannot be told is left alone:
silence while the server has not listened for a whole period, a stall
while the report carries no microphones.

An alert is a row from the moment it is raised, and the row stays when it
is resolved: the table is the history of what was disturbed when.  A
condition that returns gets a new row.  The id therefore names one
occurrence, unlike a station's own alerts, which are derived anew on every
request and named by their condition
(:func:`silvasonic.core.schemas.alerts.alert_id`).

A station is judged on its own: what one station's stored state makes
fail is logged, its alerts stay as they are, and the others are judged
(review P2).  A station raises at most :data:`MAX_STALLS_PER_HOUR` stalls
an hour; a report that makes its microphones stall and recover by turns
would otherwise send a message for every turn (review P4).  Silence is
never held back.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from pydantic import ValidationError
from silvasonic.core.schemas.alerts import ALERT_SEVERITY, AlertCode
from silvasonic.core.schemas.fleet import StationReport
from silvasonic.fleet import models
from silvasonic.fleet.judgement import SilenceRule, dig, judged_microphones, stalled_microphones
from silvasonic.fleet.names import short_name
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

#: The codes this server judges; an alert with another code is left alone.
JUDGED = frozenset({AlertCode.STATION_SILENT.value, AlertCode.RECORDING_STALLED.value})

#: ``subject.type`` of a ``recording.stalled`` alert.
MICROPHONE = "microphone"

#: Stalls one station may raise within an hour; more wait for the next hour.
MAX_STALLS_PER_HOUR = 12

#: ``params.resolution``: why an alert ended.
REPORTED = "reported"
RECORDING = "recording"
NOT_EXPECTED = "not_expected"


def timestamp(value: datetime) -> str:
    """RFC 3339 in UTC with ``Z``, as the contract writes a time."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Condition:
    """Something that is wrong with a station at one moment."""

    code: AlertCode
    #: The microphone of a stall; ``None`` when the station itself is meant.
    subject_id: str | None
    #: Values for the message, kept with the alert.
    params: dict[str, Any]

    @property
    def key(self) -> tuple[str, str]:
        """What makes two conditions of one station the same."""
        return (self.code.value, self.subject_id or "")


@dataclass(frozen=True)
class Verdict:
    """What a station's stored state says: what is wrong, and what cannot be told."""

    conditions: list[Condition] = field(default_factory=list)
    #: Codes that cannot be judged now; their alerts are neither raised nor resolved.
    unknown: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Changes:
    """What one pass did."""

    raised: int = 0
    resolved: int = 0

    def __bool__(self) -> bool:
        """Whether the pass changed anything."""
        return bool(self.raised or self.resolved)


def read_report(station: models.Station) -> StationReport | None:
    """The stored report as a model; ``None`` if this server can no longer read it."""
    try:
        return StationReport.model_validate(station.report)
    except ValidationError as exc:
        logger.warning("fleet.report_unreadable", station_id=str(station.id), error=str(exc))
        return None


def verdict_of(
    station: models.Station,
    report: StationReport | None,
    *,
    rule: SilenceRule,
    stalled_after: timedelta,
) -> Verdict:
    """What is wrong with one station now.

    A stall is judged from the last report even while the station is silent:
    both of its times are the station's, so the answer is the one the report
    gave when it arrived, and it stands until a report says otherwise.
    """
    conditions: list[Condition] = []
    unknown: set[str] = set()

    silent = rule.judge(station.last_report_at)
    if silent is None:
        unknown.add(AlertCode.STATION_SILENT.value)
    elif silent:
        params = {"last_report_at": timestamp(station.last_report_at)}
        conditions.append(Condition(AlertCode.STATION_SILENT, None, params))

    if report is None or report.microphones is None:
        unknown.add(AlertCode.RECORDING_STALLED.value)
    else:
        for microphone in stalled_microphones(report, stalled_after):
            # stalled_microphones() only returns microphones that recorded once
            assert microphone.recording.last_segment_at is not None
            params = {
                "microphone_name": short_name(microphone.name),
                "last_segment_at": timestamp(microphone.recording.last_segment_at),
            }
            conditions.append(Condition(AlertCode.RECORDING_STALLED, str(microphone.id), params))

    return Verdict(conditions, frozenset(unknown))


def _seconds_since(start: Any, end: datetime) -> int | None:
    """Whole seconds from a stored RFC 3339 time to ``end``; ``None`` if it is unreadable."""
    if not isinstance(start, str):
        return None
    try:
        began = datetime.fromisoformat(start)
    except ValueError:
        return None
    return max(0, int((end - began).total_seconds()))


def resolution_of(
    alert: models.Alert, station: models.Station, report: StationReport | None
) -> dict[str, Any]:
    """What is known when an alert ends, for the message that says so.

    Silence: how long the station was out of contact, and from the report
    that ended it the uptime and the number of reports it could not deliver,
    which together tell a station that kept running from one that restarted.
    A stall: whether the microphone records again or is no longer meant to,
    and how long it wrote no segment, by the station's clock.
    """
    if alert.code == AlertCode.STATION_SILENT.value:
        return {
            "resolution": REPORTED,
            "duration_s": _seconds_since(
                alert.params.get("last_report_at"), station.last_report_at
            ),
            "uptime_s": dig(station.report, "status", "uptime_s"),
            "dropped_count": dig(station.report, "dropped_count"),
        }
    microphone = next(
        (
            item
            for item in (judged_microphones(report) if report else [])
            if str(item.id) == alert.subject_id
        ),
        None,
    )
    if microphone is None:
        return {"resolution": NOT_EXPECTED}
    last_segment_at = microphone.recording.last_segment_at
    duration_s = (
        _seconds_since(alert.params.get("last_segment_at"), last_segment_at)
        if last_segment_at is not None
        else None
    )
    return {"resolution": RECORDING, "duration_s": duration_s}


async def judge(
    session: AsyncSession, *, now: datetime, rule: SilenceRule, stalled_after: timedelta
) -> Changes:
    """One pass over every station: raise what is wrong, resolve what is over.

    Args:
        session: A write session; the caller commits.
        now: The server's clock; the time an alert is raised or resolved at.
        rule: When a station counts as silent at ``now``.
        stalled_after: The period after which a microphone counts as stalled.
    """
    stations = (await session.execute(select(models.Station))).scalars().all()
    active = (
        (await session.execute(select(models.Alert).where(models.Alert.resolved_at.is_(None))))
        .scalars()
        .all()
    )
    current: dict[uuid.UUID, dict[tuple[str, str], models.Alert]] = defaultdict(dict)
    for alert in active:
        if alert.code in JUDGED:
            current[alert.station_id][(alert.code, alert.subject_id or "")] = alert

    since = now - timedelta(hours=1)
    recent = await session.execute(
        select(models.Alert.station_id, func.count())
        .where(
            models.Alert.code == AlertCode.RECORDING_STALLED.value,
            models.Alert.raised_at >= since,
        )
        .group_by(models.Alert.station_id)
    )
    stalls: dict[uuid.UUID, int] = {station_id: count for station_id, count in recent}

    raised = resolved = 0
    for station in stations:
        raised_before = current.get(station.id, {})
        try:
            ending, starting = _changes_of(
                station,
                raised_before,
                rule=rule,
                stalled_after=stalled_after,
                stall_budget=MAX_STALLS_PER_HOUR - stalls.get(station.id, 0),
            )
        except Exception:
            # One station's stored state must not stop the judging of the others.
            logger.exception("fleet.station_unjudged", station_id=str(station.id))
            continue
        for alert, params in ending:
            alert.resolved_at = now
            alert.params = {**alert.params, **params}
            resolved += 1
        for condition in starting:
            session.add(
                models.Alert(
                    station_id=station.id,
                    code=condition.code.value,
                    severity=ALERT_SEVERITY[condition.code],
                    subject_type=MICROPHONE if condition.subject_id is not None else None,
                    subject_id=condition.subject_id,
                    params=condition.params,
                    raised_at=now,
                )
            )
            raised += 1

    return Changes(raised, resolved)


def _changes_of(
    station: models.Station,
    raised_before: dict[tuple[str, str], models.Alert],
    *,
    rule: SilenceRule,
    stalled_after: timedelta,
    stall_budget: int,
) -> tuple[list[tuple[models.Alert, dict[str, Any]]], list[Condition]]:
    """The alerts of one station that end, with their resolution, and the conditions to raise.

    Nothing is changed here, so a station whose state cannot be judged
    leaves its alerts as they were.
    """
    report = read_report(station)
    verdict = verdict_of(station, report, rule=rule, stalled_after=stalled_after)
    wanted = {condition.key: condition for condition in verdict.conditions}
    ending = [
        (alert, resolution_of(alert, station, report))
        for key, alert in raised_before.items()
        if key not in wanted and alert.code not in verdict.unknown
    ]
    starting: list[Condition] = []
    held = 0
    for key, condition in sorted(wanted.items()):
        if key in raised_before:
            continue
        if condition.code == AlertCode.RECORDING_STALLED:
            if stall_budget <= 0:
                held += 1
                continue
            stall_budget -= 1
        starting.append(condition)
    if held:
        logger.warning("fleet.stalls_held", station_id=str(station.id), held=held)
    return ending, starting
