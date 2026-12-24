"""The watch: the one background task of the fleet server.

Every pass judges every station and raises or resolves alerts
(:mod:`silvasonic.fleet.alerting`), and once a day deletes the history rows
that are older than the history; daily counts and alerts are kept.  A pass
runs every :data:`INTERVAL_S` seconds, and at once when a report arrives,
so the end of a silence is told within seconds.

After the pass, a round of sending starts in a task of its own: one message
for each alert that was raised and one for each that ended.  An alert
remembers when its message left, so a message is sent once, and one that no
channel took is tried again with a later round.  The pass never waits for
the round, and a round that still runs is not started twice; it goes once
more when it ends, so a message raised meanwhile does not wait for the
next interval.  A channel that hangs delays the messages, never the
judging of a station.

A message that no channel takes, because the server has no network or the
channel is down, waits and does not stop the watch.  Once one has waited
:data:`UNDELIVERED_AFTER_S` seconds, ``GET /health`` answers ``503`` with
``messages_undelivered``: alarms are raised, but nobody hears them.

The database is written in short transactions and never while a message
travels: a slow channel must not make a station's report wait.

When the server stops, the pass under way and the database work of the
round end first; only the wait for a channel is cancelled.  A task cancelled
while the database driver opens a connection leaves that connection open:
the driver's thread goes on alone and later posts its result to an event
loop that may be closed by then.
"""

import asyncio
import contextlib
import itertools
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from silvasonic.core.database.types import UTCDateTime
from silvasonic.core.schemas.alerts import AlertCode
from silvasonic.fleet import models
from silvasonic.fleet.alerting import MAX_STATION_ALERTS_PER_HOUR, judge
from silvasonic.fleet.deps import Clock
from silvasonic.fleet.judgement import SilenceRule
from silvasonic.fleet.lifecycle import Lifecycle
from silvasonic.fleet.listening import Listening
from silvasonic.fleet.messages import Language, Message, Notice, message_for
from silvasonic.fleet.notify import ChannelsRestingError, Notifier, NotifyError
from silvasonic.fleet.reports import timezone_of
from silvasonic.fleet.settings import FleetServerSettings
from sqlalchemy import delete, func, literal, not_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger()

#: Seconds between two passes when no report wakes the watch.
INTERVAL_S = 30.0

#: Seconds without a finished pass after which the watch counts as stalled.
STALLED_AFTER_S = 300.0

#: Seconds a message may wait for a channel before health says alarms do not leave.
UNDELIVERED_AFTER_S = 900.0

#: How often old history rows are deleted.
PRUNE_EVERY = timedelta(days=1)

#: Maximum alert ids bound in one ``UPDATE ... WHERE id IN (...)`` statement.
MARK_HELD_BATCH_SIZE = 500

type Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class Due:
    """A message that has not left yet, and the alert it belongs to."""

    alert_id: uuid.UUID
    #: Whether the message says the alert is over.
    resolved: bool
    message: Message


@dataclass(frozen=True)
class HeldEpisode:
    """Pushes held back for one station (and code, when per-code budget engaged)."""

    station_id: uuid.UUID
    code: str | None
    reason: str
    count: int

    @property
    def key(self) -> tuple[uuid.UUID, str]:
        """Episode identity for once-per-episode logging."""
        return (self.station_id, f"code:{self.code}" if self.code is not None else "station")


@dataclass(frozen=True)
class MessagePlan:
    """Messages ready to send in one round, and what the push budgets held back."""

    due: list[Due]
    #: Alert rows whose ``push_held`` flag must be persisted as ``True``.
    mark_held: list[uuid.UUID]
    #: Active held episodes, keyed by :attr:`HeldEpisode.key`.
    held: dict[tuple[uuid.UUID, str], HeldEpisode]


async def due_messages(
    session: AsyncSession,
    *,
    now: datetime,
    language: Language,
    public_url: str | None,
    code_budget: int,
    station_budget: int = MAX_STATION_ALERTS_PER_HOUR,
) -> MessagePlan:
    """The messages that are due, oldest alert first, obeying per-code and per-station budgets.

    An alert that ended before the message of its raise could leave gets one
    message, the one that says it is over, unless its raise push was held by
    the rate budget (in which case it is never pushed).  ``station.silent`` is
    never held back.
    """
    # Query active pending raises and resolved pending resolves separately so SQLite
    # uses the partial indexes (alerts_pending_raise, alerts_pending_resolve) instead
    # of scanning the full unpruned alerts history on every pass.
    pending_raises = (
        await session.execute(
            select(models.Alert, models.Station)
            .join(models.Station, models.Station.id == models.Alert.station_id)
            .where(
                models.Alert.resolved_at.is_(None),
                models.Alert.raise_notified_at.is_(None),
                models.Station.lifecycle == Lifecycle.REPORTING.value,
            )
            .order_by(models.Alert.raised_at, models.Alert.id)
        )
    ).all()
    pending_resolves = (
        await session.execute(
            select(models.Alert, models.Station)
            .join(models.Station, models.Station.id == models.Alert.station_id)
            .where(
                models.Alert.resolved_at.is_not(None),
                models.Alert.resolve_notified_at.is_(None),
                not_(models.Alert.push_held),
                models.Station.lifecycle == Lifecycle.REPORTING.value,
            )
            .order_by(models.Alert.raised_at, models.Alert.id)
        )
    ).all()
    if not pending_raises and not pending_resolves:
        return MessagePlan(due=[], mark_held=[], held={})

    rows = sorted(
        [*pending_raises, *pending_resolves],
        key=lambda pair: (pair[0].raised_at, pair[0].id),
    )
    by_code: dict[tuple[uuid.UUID, str], int] = defaultdict(int)
    by_station: dict[uuid.UUID, int] = defaultdict(int)
    if any(
        alert.code != AlertCode.STATION_SILENT.value
        and not (alert.resolved_at is not None and alert.raise_notified_at is not None)
        for alert, _ in rows
    ):
        since = now - timedelta(hours=1)
        recent = await session.execute(
            select(models.Alert.station_id, models.Alert.code, func.count())
            .where(
                models.Alert.raise_notified_at.is_not(None),
                models.Alert.raise_notified_at >= since,
                models.Alert.code != AlertCode.STATION_SILENT.value,
            )
            .group_by(models.Alert.station_id, models.Alert.code)
        )
        for station_id, code, count in recent:
            by_code[(station_id, code)] = int(count)
            by_station[station_id] += int(count)
    due: list[Due] = []
    mark_held: list[uuid.UUID] = []
    held_counts: dict[tuple[uuid.UUID, str | None, str], int] = defaultdict(int)

    for alert, station in rows:
        is_resolved = alert.resolved_at is not None
        if not is_resolved and alert.push_held and alert.absent_since is not None:
            # A held alert (e.g. from the bench) whose condition is already absent
            # and waiting out the resolve hold must not send a late raise push.
            continue
        is_silent = alert.code == AlertCode.STATION_SILENT.value
        needs_budget = not is_silent and not (is_resolved and alert.raise_notified_at is not None)
        if needs_budget:
            code_over = by_code[(alert.station_id, alert.code)] >= code_budget
            station_over = by_station[alert.station_id] >= station_budget
            if code_over or station_over:
                if not alert.push_held:
                    mark_held.append(alert.id)
                if not is_resolved:
                    if code_over:
                        held_counts[(alert.station_id, alert.code, "code_budget")] += 1
                    else:
                        held_counts[(alert.station_id, None, "station_budget")] += 1
                continue
            by_code[(alert.station_id, alert.code)] += 1
            by_station[alert.station_id] += 1

        notice = Notice(
            station_name=station.name,
            timezone=timezone_of(station.report),
            code=alert.code,
            params=alert.params,
            raised_at=alert.raised_at,
            resolved_at=alert.resolved_at,
        )
        message = message_for(notice, language=language, public_url=public_url)
        due.append(Due(alert.id, is_resolved, message))

    held: dict[tuple[uuid.UUID, str], HeldEpisode] = {}
    for (station_id, code, reason), count in held_counts.items():
        episode = HeldEpisode(station_id=station_id, code=code, reason=reason, count=count)
        held[episode.key] = episode
    return MessagePlan(due=due, mark_held=mark_held, held=held)


async def mark_sent(session: AsyncSession, due: Due, *, now: datetime) -> None:
    """Remember that the message of ``due`` left at ``now``; the caller commits."""
    # coalesce() does not pass the column's type on to the value beside it.
    left_at = literal(now, UTCDateTime())
    values: dict[str, object] = {
        "raise_notified_at": func.coalesce(models.Alert.raise_notified_at, left_at),
        "push_held": False,
    }
    if due.resolved:
        values["resolve_notified_at"] = func.coalesce(models.Alert.resolve_notified_at, left_at)
    await session.execute(
        update(models.Alert).where(models.Alert.id == due.alert_id).values(values)
    )


async def prune_history(session: AsyncSession, *, now: datetime, history: timedelta) -> None:
    """Delete history rows older than ``history``; the caller commits."""
    cutoff = now - history
    await session.execute(delete(models.Sample).where(models.Sample.received_at < cutoff))


class Watch:
    """Judges, tells and tidies, pass after pass."""

    def __init__(
        self,
        *,
        write_sessions: Sessions,
        read_sessions: Sessions,
        notifier: Notifier,
        settings: FleetServerSettings,
        clock: Clock,
        listening: Listening,
    ) -> None:
        """Prepare the watch; :meth:`start` begins the passes."""
        self._write_sessions = write_sessions
        self._read_sessions = read_sessions
        self._notifier = notifier
        self._settings = settings
        self._clock = clock
        self._listening = listening
        self._pruned_at: datetime | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._sending: asyncio.Task[None] | None = None
        #: The message the round hands a channel now; the one thing :meth:`stop` cancels.
        self._notifying: asyncio.Task[None] | None = None
        self._stopping = False
        #: Whether a pass ended while a round ran: then the round goes once more.
        self._send_again = False
        self._last_pass = time.monotonic()
        #: Server time at which the first message no channel took was due.
        self._undelivered_since: datetime | None = None
        #: Stations currently in a ``fleet.stalls_held`` episode (logged once per episode).
        self._stalls_held: set[uuid.UUID] = set()
        #: Stations currently in a ``fleet.station_alert_rows_held`` episode.
        self._station_rows_held: set[uuid.UUID] = set()
        #: Active push-held episodes (logged once per episode).
        self._pushes_held: set[tuple[uuid.UUID, str]] = set()

    async def run_once(self) -> None:
        """One pass and its round of messages, one after the other.

        The task runs the two apart (:meth:`run`); a test runs them in turn.
        """
        await self.judge_once()
        await self.send_due()

    async def judge_once(self) -> None:
        """One pass: judge every station, then delete what is too old."""
        now = self._clock()
        rule = SilenceRule.at(
            now, listening_since=self._listening.since(), silent_after=self._settings.silent_after
        )
        async with self._write_sessions() as session:
            changes = await judge(
                session,
                now=now,
                rule=rule,
                stalled_after=self._settings.stalled_after,
                resolve_hold=self._settings.alert_resolve_hold,
                stalls_held=self._stalls_held,
                station_rows_held=self._station_rows_held,
            )
            await session.commit()
        if changes:
            logger.info("fleet.alerts_changed", raised=changes.raised, resolved=changes.resolved)
        if self._pruned_at is None or now - self._pruned_at >= PRUNE_EVERY:
            history = timedelta(days=self._settings.HISTORY_DAYS)
            async with self._write_sessions() as session:
                await prune_history(session, now=now, history=history)
                await session.commit()
            self._pruned_at = now

    async def send_due(self) -> None:
        """One round: send the messages that are due, oldest alert first."""
        await self._send_due(self._clock())

    async def _send_due(self, now: datetime) -> None:
        async with self._read_sessions() as session:
            plan = await due_messages(
                session,
                now=now,
                language=self._settings.LANGUAGE,
                public_url=self._settings.PUBLIC_URL,
                code_budget=self._settings.ALERT_CODE_BUDGET_PER_HOUR,
            )
        if plan.mark_held:
            async with self._write_sessions() as session:
                for batch in itertools.batched(plan.mark_held, MARK_HELD_BATCH_SIZE, strict=False):
                    await session.execute(
                        update(models.Alert)
                        .where(models.Alert.id.in_(batch))
                        .values(push_held=True)
                    )
                await session.commit()
        for key, episode in plan.held.items():
            if key not in self._pushes_held:
                logger.warning(
                    "fleet.station_alerts_held",
                    station_id=str(episode.station_id),
                    code=episode.code,
                    reason=episode.reason,
                    held=episode.count,
                )
        self._pushes_held = set(plan.held)
        due = plan.due
        waiting = 0
        error = ""
        for position, item in enumerate(due):
            if self._stopping:
                return
            try:
                if not await self._notify(item.message):
                    return
            except ChannelsRestingError as exc:
                # No channel is asked now; the rest wait for a later round.
                waiting, error = waiting + len(due) - position, str(exc)
                break
            except NotifyError as exc:
                # Refused by every channel, perhaps for this message alone:
                # the messages after it are tried all the same (review P4).
                waiting, error = waiting + 1, str(exc)
                continue
            async with self._write_sessions() as session:
                await mark_sent(session, item, now=now)
                await session.commit()
        if waiting:
            if self._undelivered_since is None:
                self._undelivered_since = now
                logger.warning("fleet.messages_undelivered", waiting=waiting, error=error)
            return
        if self._undelivered_since is not None:
            waited_s = round((now - self._undelivered_since).total_seconds())
            logger.info("fleet.messages_delivered_again", sent=len(due), waited_s=waited_s)
            self._undelivered_since = None

    async def _notify(self, message: Message) -> bool:
        """Hand ``message`` to the notifier; ``False`` when :meth:`stop` cut the wait short.

        The notifier's errors pass through.
        """
        self._notifying = notifying = asyncio.create_task(self._notifier.send(message))
        try:
            await asyncio.wait({notifying})
        except asyncio.CancelledError:
            notifying.cancel()
            raise
        finally:
            self._notifying = None
        if notifying.cancelled():
            return False
        notifying.result()
        return True

    async def run(self) -> None:
        """Pass after pass until :meth:`stop`; a pass that fails does not end the watch."""
        while not self._stopping:
            try:
                await self.judge_once()
            except Exception:
                # Whatever went wrong, the next pass must happen: a watch
                # that has stopped raises no alarm, and nobody would know.
                logger.exception("fleet.watch_pass_failed")
            else:
                self._last_pass = time.monotonic()
            if self._stopping:
                return
            # Messages already due leave even after a pass that failed.
            self._start_sending()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=INTERVAL_S)
            self._wake.clear()

    def _start_sending(self) -> None:
        """Start a round of sending; while one runs, ask it to go once more."""
        if self._sending is None or self._sending.done():
            self._sending = asyncio.create_task(self._send_rounds(), name="fleet-send")
        else:
            self._send_again = True

    async def _send_rounds(self) -> None:
        """Send, and again while passes ended meanwhile: their messages leave at once."""
        while True:
            self._send_again = False
            try:
                await self.send_due()
            except Exception:
                # The next pass starts another round; the messages are still due.
                # Until a round gets through they count as undelivered, so health
                # tells the outside monitor once they have waited long enough.
                logger.exception("fleet.sending_failed")
                if self._undelivered_since is None:
                    self._undelivered_since = self._clock()
                return
            if not self._send_again or self._stopping:
                return

    def start(self) -> None:
        """Begin the passes as a task of the running event loop."""
        self._last_pass = time.monotonic()
        self._stopping = False
        self._task = asyncio.create_task(self.run(), name="fleet-watch")

    async def stop(self) -> None:
        """End the passes and the round of sending once their database work is done.

        A pass and the database work of a round are short (the busy timeout
        bounds them); a channel may hang, so its wait alone is cancelled, and
        the message stays due.  Cancelled itself, it cancels both tasks.
        """
        self._stopping = True
        self._wake.set()
        if self._notifying is not None:
            self._notifying.cancel()
        tasks = [task for task in (self._task, self._sending) if task is not None]
        await asyncio.gather(*tasks)
        self._task = self._sending = None

    def wake(self) -> None:
        """Ask for a pass now: a report has arrived."""
        self._wake.set()

    def undelivered(self) -> bool:
        """Whether a message has waited too long for a channel: alarms do not leave."""
        since = self._undelivered_since
        return since is not None and (self._clock() - since).total_seconds() >= UNDELIVERED_AFTER_S

    def stalled(self) -> bool:
        """Whether the started watch has stopped passing: then nobody judges silence."""
        if self._task is None:
            return False
        return self._task.done() or time.monotonic() - self._last_pass > STALLED_AFTER_S
