"""Raising and resolving alerts (ADR-0047 §2.6).

Three kinds of condition make an alert, all judged from what the server stores:

*   ``station.silent``: no report within the silence period; resolves as soon as
    a report arrives.
*   ``recording.stalled``: one condition per microphone with two witnesses —
    the last report shows an expected microphone without a segment for the
    stalled period, or the station reports its own critical ``recording.stalled``
    alert (including for a microphone that has never written a segment).
*   Forwarded station critical alerts: any other active critical alert carried
    in the station's report (up to :data:`JUDGED_STATION_ALERTS` per report,
    filtered by :mod:`silvasonic.fleet.alert_bounds`).

One pass looks at every station, raises what is wrong and not raised yet,
and resolves what is raised and over.  Conditions opened from a station's
report (``recording.stalled`` and forwarded critical alerts) resolve only after
staying absent for the configured resolve hold (:data:`DEFAULT_RESOLVE_HOLD`),
and their resolved duration excludes the hold span.  What cannot be told is
left alone (and clears any in-progress resolve hold): silence while the server
has not listened for a whole period, a stall while ``microphones`` is missing
(or ``alerts`` is missing for a stall witnessed by the station), and forwarded station
alerts while ``alerts`` is missing.

An alert is a row from the moment it is raised, and the row stays when it
is resolved: the table is the permanent history of what was disturbed when.  A
condition that returns gets a new row.  The id therefore names one
occurrence, unlike a station's own alerts, which are derived anew on every
request and named by their condition
(:func:`silvasonic.core.schemas.alerts.alert_id`).

A station is judged on its own: what one station's stored state makes
fail is logged, its alerts stay as they are, and the others are judged
(review P2).  Row creation per station per hour is capped by
:data:`MAX_STALLS_PER_HOUR` for stalls and
:data:`MAX_STORED_STATION_ALERTS_PER_HOUR` for other station alerts (above the
push budgets enforced in :mod:`silvasonic.fleet.watch`), logging
``fleet.stalls_held`` and ``fleet.station_alert_rows_held`` once per held
episode.  Silence is never held back.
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
from silvasonic.fleet.alert_bounds import alert_bound_violation
from silvasonic.fleet.judgement import SilenceRule, dig, judged_microphones, stalled_microphones
from silvasonic.fleet.lifecycle import DUPLICATE_FLIP_WINDOW, Lifecycle
from silvasonic.fleet.names import short_name
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

#: The codes this server judges itself.  ``station.silent`` and
#: ``station.duplicate`` are fleet-only; ``recording.stalled`` has two
#: witnesses (fleet segment age and the station's own critical alert) unified
#: into one condition.
JUDGED = frozenset(
    {
        AlertCode.STATION_SILENT.value,
        AlertCode.RECORDING_STALLED.value,
        AlertCode.STATION_DUPLICATE.value,
    }
)

#: ``subject.type`` of a ``recording.stalled`` alert.
MICROPHONE = "microphone"

#: Key prefix distinguishing station-reported alerts (keyed by ``source_alert_id``)
#: from fleet-judged alerts (keyed by ``(code, subject_id)``).
STATION_ALERT_KEY = "station_alert"

#: Stalls one station may raise within an hour; more wait for the next hour.
MAX_STALLS_PER_HOUR = 12

#: Station-reported critical alerts judged per report, raise pushes per station per hour,
#: and maximum non-stall station alert rows stored per station per hour (storage safety ceiling).
JUDGED_STATION_ALERTS = 32
MAX_STATION_ALERTS_PER_HOUR = 32
MAX_STORED_STATION_ALERTS_PER_HOUR = 128

#: Default hold time before an alert opened from a station's report resolves.
DEFAULT_RESOLVE_HOLD = timedelta(seconds=600)

#: ``params.resolution``: why an alert ended.
REPORTED = "reported"
RECORDING = "recording"
NOT_EXPECTED = "not_expected"
CLEARED = "cleared"
RETIRED = "retired"


def timestamp(value: datetime) -> str:
    """RFC 3339 in UTC with ``Z``, as the contract writes a time."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Condition:
    """Something that is wrong with a station at one moment."""

    code: AlertCode | str
    #: The subject id (e.g. microphone id); ``None`` when the station itself is meant.
    subject_id: str | None
    #: Values for the message, kept with the alert.
    params: dict[str, Any]
    #: Severity of the condition; defaults to ``critical`` for fleet-judged alerts.
    severity: str = "critical"
    #: ``subject.type``; defaults to ``microphone`` when a fleet-judged alert has a subject.
    subject_type: str | None = None
    #: The station's own ``Alert.id`` (UUIDv5) for a station-reported critical alert;
    #: ``None`` for conditions the fleet server judges itself.
    source_alert_id: uuid.UUID | None = None

    @property
    def key(self) -> tuple[str, str]:
        """What makes two conditions of one station the same."""
        code = self.code.value if isinstance(self.code, AlertCode) else self.code
        if self.source_alert_id is not None and code != AlertCode.RECORDING_STALLED.value:
            return (STATION_ALERT_KEY, str(self.source_alert_id))
        return (code, self.subject_id or "")


@dataclass(frozen=True)
class Verdict:
    """What a station's stored state says: what is wrong, and what cannot be told."""

    conditions: list[Condition] = field(default_factory=list)
    #: Codes that cannot be judged now; their alerts are neither raised nor resolved.
    unknown: frozenset[str] = frozenset()
    #: Whether the station's own alerts could not be read (``report.alerts is None``).
    station_alerts_unknown: bool = False


@dataclass(frozen=True)
class Changes:
    """What one pass did."""

    raised: int = 0
    resolved: int = 0

    def __bool__(self) -> bool:
        """Whether the pass changed anything."""
        return bool(self.raised or self.resolved)


def read_report(station: models.Station) -> StationReport | None:
    """The stored report as a model; ``None`` if absent or unreadable."""
    if station.report is None:
        return None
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
    now: datetime,
) -> Verdict:
    """What is wrong with one station now.

    A stall is judged from the last report even while the station is silent:
    both of its times are the station's, so the answer is the one the report
    gave when it arrived, and it stands until a report says otherwise.
    """
    lifecycle = station.lifecycle or Lifecycle.REPORTING.value
    if lifecycle == Lifecycle.RETIRED.value or station.last_report_at is None:
        return Verdict()

    conditions: list[Condition] = []
    unknown: set[str] = set()

    if lifecycle == Lifecycle.REPORTING.value:
        silent = rule.judge(station.last_report_at)
        if silent is None:
            unknown.add(AlertCode.STATION_SILENT.value)
        elif silent:
            params = {"last_report_at": timestamp(station.last_report_at)}
            conditions.append(Condition(AlertCode.STATION_SILENT, None, params))

    if (
        station.duplicate_seen_at is not None
        and station.board_serial is not None
        and station.previous_board_serial is not None
        and now - station.duplicate_seen_at < DUPLICATE_FLIP_WINDOW
    ):
        conditions.append(
            Condition(
                AlertCode.STATION_DUPLICATE,
                None,
                {
                    "board_serial": short_name(station.board_serial),
                    "previous_board_serial": short_name(station.previous_board_serial),
                    "duplicate_seen_at": timestamp(station.duplicate_seen_at),
                },
                severity=ALERT_SEVERITY[AlertCode.STATION_DUPLICATE],
            )
        )

    fleet_stalls: dict[str, Condition] = {}
    mics_by_id: dict[str, Any] = {}
    if report is None or report.microphones is None:
        unknown.add(AlertCode.RECORDING_STALLED.value)
    else:
        mics_by_id = {str(microphone.id): microphone for microphone in report.microphones}
        for microphone in stalled_microphones(report, stalled_after):
            # stalled_microphones() only returns microphones that recorded once
            assert microphone.recording.last_segment_at is not None
            params = {
                "microphone_name": short_name(microphone.name),
                "last_segment_at": timestamp(microphone.recording.last_segment_at),
            }
            fleet_stalls[str(microphone.id)] = Condition(
                AlertCode.RECORDING_STALLED,
                str(microphone.id),
                params,
                severity=ALERT_SEVERITY[AlertCode.RECORDING_STALLED],
                subject_type=MICROPHONE,
            )

    station_conditions: list[Condition] = []
    station_alerts_unknown = report is None or report.alerts is None
    if report is not None and report.alerts is not None:
        seen_ids: set[uuid.UUID] = set()
        seen_tuples: set[tuple[str, str]] = set()
        kept = 0
        for item in report.alerts:
            if item.severity != "critical" or item.state != "active":
                continue
            if alert_bound_violation(item) is not None:
                continue
            if (
                item.code in (AlertCode.STATION_SILENT.value, AlertCode.STATION_DUPLICATE.value)
                or item.id in seen_ids
            ):
                continue
            subject_type = item.subject.type if item.subject is not None else None
            subject_id = item.subject.id if item.subject is not None else None
            tuple_key = (item.code, subject_id or "")
            if tuple_key in seen_tuples:
                continue
            seen_ids.add(item.id)
            seen_tuples.add(tuple_key)
            if item.code == AlertCode.RECORDING_STALLED.value:
                if subject_id is not None and subject_id in fleet_stalls:
                    existing = fleet_stalls[subject_id]
                    fleet_stalls[subject_id] = Condition(
                        AlertCode.RECORDING_STALLED,
                        subject_id,
                        {**dict(item.params), **existing.params},
                        severity=ALERT_SEVERITY[AlertCode.RECORDING_STALLED],
                        subject_type=MICROPHONE,
                        source_alert_id=item.id,
                    )
                else:
                    params = dict(item.params)
                    mic = mics_by_id.get(subject_id) if subject_id is not None else None
                    if mic is not None:
                        params["microphone_name"] = short_name(mic.name)
                        if mic.recording.last_segment_at is not None:
                            params["last_segment_at"] = timestamp(mic.recording.last_segment_at)
                        else:
                            params.pop("last_segment_at", None)
                    station_conditions.append(
                        Condition(
                            AlertCode.RECORDING_STALLED,
                            subject_id,
                            params,
                            severity=ALERT_SEVERITY[AlertCode.RECORDING_STALLED],
                            subject_type=subject_type,
                            source_alert_id=item.id,
                        )
                    )
            else:
                station_conditions.append(
                    Condition(
                        code=item.code,
                        subject_id=subject_id,
                        params=dict(item.params),
                        severity=item.severity,
                        subject_type=subject_type,
                        source_alert_id=item.id,
                    )
                )
            kept += 1
            if kept >= JUDGED_STATION_ALERTS:
                break

    conditions.extend(fleet_stalls.values())
    conditions.extend(station_conditions)
    return Verdict(conditions, frozenset(unknown), station_alerts_unknown=station_alerts_unknown)


def _seconds_since(start: Any, end: datetime) -> int | None:
    """Whole seconds from a stored RFC 3339 time to ``end``; ``None`` if it is unreadable."""
    if not isinstance(start, str):
        return None
    try:
        began = datetime.fromisoformat(start)
    except ValueError:
        return None
    return max(0, int((end - began).total_seconds()))


def _can_push_condition(station: models.Station, code: str) -> bool:
    """Whether an active alert of ``station`` may leave as a push notification.

    Stations outside ``reporting`` never push. Once ``reporting``, a
    ``station.duplicate`` alert pushes only when a duplicate was seen after the
    station's first report from the field (``reporting_since``); a duplicate
    seen only on the bench stays raised and shown without pushing.
    """
    if (station.lifecycle or Lifecycle.REPORTING.value) != Lifecycle.REPORTING.value:
        return False
    if code == AlertCode.STATION_DUPLICATE.value:
        if station.duplicate_seen_at is None:
            return False
        if station.reporting_since is not None:
            return station.duplicate_seen_at > station.reporting_since
    return True


def _ended_at(alert: models.Alert, station: models.Station, now: datetime | None) -> datetime:
    """When a report-backed alert stopped being present, excluding any resolve hold."""
    if alert.absent_since is not None:
        return alert.absent_since
    if now is not None:
        return now
    if station.last_report_at is not None:
        return station.last_report_at
    return alert.raised_at


def resolution_of(
    alert: models.Alert,
    station: models.Station,
    report: StationReport | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """What is known when an alert ends, for the message that says so.

    Silence: how long the station was out of contact, and from the report
    that ended it the uptime and the number of reports it could not deliver,
    which together tell a station that kept running from one that restarted.
    A stall: whether the microphone records again or is no longer meant to,
    and how long it wrote no segment, by the station's clock (excluding any
    resolve hold while fresh reports kept arriving).
    A station-reported critical alert: cleared when absent from a later report,
    measured until the condition first disappeared.
    """
    if (station.lifecycle or Lifecycle.REPORTING.value) == Lifecycle.RETIRED.value:
        ended = now if now is not None else alert.raised_at
        return {
            "resolution": RETIRED,
            "duration_s": max(0, int((ended - alert.raised_at).total_seconds())),
        }
    if alert.code == AlertCode.STATION_SILENT.value:
        end_at = station.last_report_at or now
        return {
            "resolution": REPORTED,
            "duration_s": _seconds_since(alert.params.get("last_report_at"), end_at)
            if end_at is not None
            else None,
            "uptime_s": dig(station.report, "status", "uptime_s"),
            "dropped_count": dig(station.report, "dropped_count"),
        }
    if alert.code == AlertCode.RECORDING_STALLED.value:
        if alert.subject_id is None:
            ended = _ended_at(alert, station, now)
            return {
                "resolution": CLEARED,
                "duration_s": max(0, int((ended - alert.raised_at).total_seconds())),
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
        if alert.params.get("last_segment_at") is not None and last_segment_at is not None:
            end_segment_at = last_segment_at
            if (
                alert.absent_since is not None
                and report is not None
                and station.last_report_at is not None
            ):
                after_recovery = station.last_report_at - alert.absent_since
                if after_recovery > timedelta(0):
                    # Clamp to the station-clock instant when recovery began so fresh segments
                    # written during the hold do not inflate the outage, while a recovery segment
                    # that stops advancing during the hold is not double-subtracted.
                    end_segment_at = min(last_segment_at, report.sent_at - after_recovery)
            duration_s = _seconds_since(alert.params.get("last_segment_at"), end_segment_at)
        else:
            ended = _ended_at(alert, station, now)
            duration_s = max(0, int((ended - alert.raised_at).total_seconds()))
        return {"resolution": RECORDING, "duration_s": duration_s}
    if alert.code == AlertCode.STATION_DUPLICATE.value:
        params: dict[str, Any] = {"resolution": CLEARED}
        if station.duplicate_seen_at is not None:
            window_ended = station.duplicate_seen_at + DUPLICATE_FLIP_WINDOW
            ended = min(window_ended, now) if now is not None else window_ended
            params["duplicate_seen_at"] = timestamp(station.duplicate_seen_at)
        else:
            ended = _ended_at(alert, station, now)
        params["duration_s"] = max(0, int((ended - alert.raised_at).total_seconds()))
        return params
    ended = _ended_at(alert, station, now)
    return {
        "resolution": CLEARED,
        "duration_s": max(0, int((ended - alert.raised_at).total_seconds())),
    }


async def judge(
    session: AsyncSession,
    *,
    now: datetime,
    rule: SilenceRule,
    stalled_after: timedelta,
    resolve_hold: timedelta = DEFAULT_RESOLVE_HOLD,
    stalls_held: set[uuid.UUID] | None = None,
    station_rows_held: set[uuid.UUID] | None = None,
) -> Changes:
    """One pass over every station: raise what is wrong, resolve what is over.

    Args:
        session: A write session; the caller commits.
        now: The server's clock; the time an alert is raised or resolved at.
        rule: When a station counts as silent at ``now``.
        stalled_after: The period after which a microphone counts as stalled.
        resolve_hold: How long a condition opened from a station's report must
            stay absent before its alert resolves.
        stalls_held: Station ids currently in a ``fleet.stalls_held`` episode;
            updated in place so the warning logs once per held episode.
        station_rows_held: Station ids currently in a
            ``fleet.station_alert_rows_held`` episode; updated in place so the
            warning logs once per held episode.
    """
    stations = (await session.execute(select(models.Station))).scalars().all()
    station_ids = {station.id for station in stations}
    if stalls_held is not None:
        stalls_held.intersection_update(station_ids)
    if station_rows_held is not None:
        station_rows_held.intersection_update(station_ids)
    active = (
        (await session.execute(select(models.Alert).where(models.Alert.resolved_at.is_(None))))
        .scalars()
        .all()
    )
    current: dict[uuid.UUID, dict[tuple[str, str], models.Alert]] = defaultdict(dict)
    for alert in active:
        if alert.code == AlertCode.RECORDING_STALLED.value:
            current[alert.station_id][(alert.code, alert.subject_id or "")] = alert
        elif alert.source_alert_id is not None:
            current[alert.station_id][(STATION_ALERT_KEY, str(alert.source_alert_id))] = alert
        elif alert.code in JUDGED:
            current[alert.station_id][(alert.code, alert.subject_id or "")] = alert

    since = now - timedelta(hours=1)
    stalls: dict[uuid.UUID, int] | None = None
    station_rows: dict[uuid.UUID, int] | None = None

    raised = resolved = 0
    for station in stations:
        raised_before = current.get(station.id, {})
        try:
            (
                ending,
                candidates,
                absent_updates,
                source_updates,
                param_updates,
                unsuppress,
            ) = _changes_of(
                station,
                raised_before,
                now=now,
                rule=rule,
                stalled_after=stalled_after,
                resolve_hold=resolve_hold,
            )
        except Exception:
            # One station's stored state must not stop the judging of the others.
            logger.exception("fleet.station_unjudged", station_id=str(station.id))
            continue
        if stalls is None and any(
            condition.code == AlertCode.RECORDING_STALLED for condition in candidates
        ):
            recent_stalls = await session.execute(
                select(models.Alert.station_id, func.count())
                .where(
                    models.Alert.code == AlertCode.RECORDING_STALLED.value,
                    models.Alert.raised_at >= since,
                )
                .group_by(models.Alert.station_id)
            )
            stalls = {station_id: count for station_id, count in recent_stalls}
        if station_rows is None and any(
            condition.code != AlertCode.RECORDING_STALLED and condition.source_alert_id is not None
            for condition in candidates
        ):
            recent_station_rows = await session.execute(
                select(models.Alert.station_id, func.count())
                .where(
                    models.Alert.source_alert_id.is_not(None),
                    models.Alert.code != AlertCode.RECORDING_STALLED.value,
                    models.Alert.raised_at >= since,
                )
                .group_by(models.Alert.station_id)
            )
            station_rows = {station_id: count for station_id, count in recent_station_rows}

        stall_budget = MAX_STALLS_PER_HOUR - (stalls.get(station.id, 0) if stalls else 0)
        station_row_budget = MAX_STORED_STATION_ALERTS_PER_HOUR - (
            station_rows.get(station.id, 0) if station_rows else 0
        )
        starting: list[Condition] = []
        held_stalls = 0
        held_station_rows = 0
        for condition in candidates:
            if condition.code == AlertCode.RECORDING_STALLED:
                if stall_budget <= 0:
                    held_stalls += 1
                    continue
                stall_budget -= 1
            elif condition.source_alert_id is not None:
                if station_row_budget <= 0:
                    held_station_rows += 1
                    continue
                station_row_budget -= 1
            starting.append(condition)
        if held_stalls:
            if stalls_held is None or station.id not in stalls_held:
                logger.warning("fleet.stalls_held", station_id=str(station.id), held=held_stalls)
                if stalls_held is not None:
                    stalls_held.add(station.id)
        elif stalls_held is not None:
            stalls_held.discard(station.id)
        if held_station_rows:
            if station_rows_held is None or station.id not in station_rows_held:
                logger.warning(
                    "fleet.station_alert_rows_held",
                    station_id=str(station.id),
                    held=held_station_rows,
                )
                if station_rows_held is not None:
                    station_rows_held.add(station.id)
        elif station_rows_held is not None:
            station_rows_held.discard(station.id)
        for alert, source_id in source_updates:
            alert.source_alert_id = source_id
        for alert, new_params in param_updates:
            alert.params = new_params
        for alert, absent_at in absent_updates:
            alert.absent_since = absent_at
        for alert in unsuppress:
            alert.suppress_push = False
        station_lifecycle = station.lifecycle or Lifecycle.REPORTING.value
        for alert, params in ending:
            alert.resolved_at = now
            alert.absent_since = None
            if station_lifecycle != Lifecycle.REPORTING.value:
                alert.suppress_push = True
            alert.params = {**alert.params, **params}
            resolved += 1
        if ending and starting:
            # Ensure resolved rows flush before any replacement active row is inserted.
            await session.flush()
        for condition in starting:
            code_value = (
                condition.code.value if isinstance(condition.code, AlertCode) else condition.code
            )
            severity = (
                ALERT_SEVERITY[condition.code]
                if isinstance(condition.code, AlertCode)
                else condition.severity
            )
            session.add(
                models.Alert(
                    station_id=station.id,
                    code=code_value,
                    severity=severity,
                    subject_type=condition.subject_type,
                    subject_id=condition.subject_id,
                    source_alert_id=condition.source_alert_id,
                    params=condition.params,
                    raised_at=now,
                    suppress_push=not _can_push_condition(station, code_value),
                )
            )
            raised += 1

    return Changes(raised, resolved)


def _changes_of(
    station: models.Station,
    raised_before: dict[tuple[str, str], models.Alert],
    *,
    now: datetime,
    rule: SilenceRule,
    stalled_after: timedelta,
    resolve_hold: timedelta,
) -> tuple[
    list[tuple[models.Alert, dict[str, Any]]],
    list[Condition],
    list[tuple[models.Alert, datetime | None]],
    list[tuple[models.Alert, uuid.UUID]],
    list[tuple[models.Alert, dict[str, Any]]],
    list[models.Alert],
]:
    """The alerts of one station that end, candidates to raise, and active-row updates.

    Nothing is changed here, so a station whose state cannot be judged
    leaves its alerts as they were.
    """
    report = read_report(station)
    verdict = verdict_of(station, report, rule=rule, stalled_after=stalled_after, now=now)
    lifecycle = station.lifecycle or Lifecycle.REPORTING.value
    wanted = {condition.key: condition for condition in verdict.conditions}
    ending: list[tuple[models.Alert, dict[str, Any]]] = []
    absent_updates: list[tuple[models.Alert, datetime | None]] = []
    source_updates: list[tuple[models.Alert, uuid.UUID]] = []
    param_updates: list[tuple[models.Alert, dict[str, Any]]] = []
    unsuppress: list[models.Alert] = []
    active_source_ids = {
        alert.source_alert_id
        for alert in raised_before.values()
        if alert.source_alert_id is not None
    }
    for key, alert in raised_before.items():
        if key in wanted:
            if alert.absent_since is not None:
                absent_updates.append((alert, None))
            if alert.suppress_push and _can_push_condition(station, alert.code):
                unsuppress.append(alert)
            matched = wanted[key]
            if (
                alert.code == AlertCode.RECORDING_STALLED.value
                and alert.source_alert_id is None
                and matched.source_alert_id is not None
                and matched.source_alert_id not in active_source_ids
            ):
                source_updates.append((alert, matched.source_alert_id))
                active_source_ids.add(matched.source_alert_id)
            if alert.code == AlertCode.STATION_DUPLICATE.value and matched.params != alert.params:
                param_updates.append((alert, {**alert.params, **matched.params}))
            continue
        if alert.code == AlertCode.RECORDING_STALLED.value:
            is_unknown = AlertCode.RECORDING_STALLED.value in verdict.unknown or (
                alert.source_alert_id is not None and verdict.station_alerts_unknown
            )
        elif alert.source_alert_id is not None:
            is_unknown = verdict.station_alerts_unknown
        else:
            is_unknown = alert.code in verdict.unknown
        if is_unknown:
            if alert.absent_since is not None:
                absent_updates.append((alert, None))
            continue
        if (
            lifecycle != Lifecycle.RETIRED.value
            and alert.code != AlertCode.STATION_SILENT.value
            and resolve_hold > timedelta(0)
        ):
            # For station.duplicate, absence begins when the 15-minute flip window closes.
            if (
                alert.code == AlertCode.STATION_DUPLICATE.value
                and station.duplicate_seen_at is not None
            ):
                window_ended = station.duplicate_seen_at + DUPLICATE_FLIP_WINDOW
                since_absent = window_ended if window_ended <= now else now
            else:
                # A backward wall-clock step resets the hold instead of extending it indefinitely.
                since_absent = (
                    alert.absent_since
                    if alert.absent_since is not None and alert.absent_since <= now
                    else now
                )
            if now - since_absent < resolve_hold:
                if alert.absent_since != since_absent:
                    absent_updates.append((alert, since_absent))
                continue
        ending.append((alert, resolution_of(alert, station, report, now=now)))

    ending_ids = {alert.id for alert, _ in ending}
    still_active_tuples = {
        (alert.code, alert.subject_id or "")
        for alert in raised_before.values()
        if alert.id not in ending_ids
    }
    still_active_source_ids = {
        alert.source_alert_id
        for alert in raised_before.values()
        if alert.id not in ending_ids and alert.source_alert_id is not None
    }
    still_active_source_ids.update(source_id for _, source_id in source_updates)

    candidates: list[Condition] = []
    for key, condition in sorted(wanted.items()):
        if key in raised_before:
            continue
        code_value = (
            condition.code.value if isinstance(condition.code, AlertCode) else condition.code
        )
        tuple_key = (code_value, condition.subject_id or "")
        if tuple_key in still_active_tuples:
            continue
        if (
            condition.source_alert_id is not None
            and condition.source_alert_id in still_active_source_ids
        ):
            continue
        still_active_tuples.add(tuple_key)
        if condition.source_alert_id is not None:
            still_active_source_ids.add(condition.source_alert_id)
        candidates.append(condition)
    return ending, candidates, absent_updates, source_updates, param_updates, unsuppress
