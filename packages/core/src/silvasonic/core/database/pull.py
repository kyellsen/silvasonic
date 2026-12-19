"""Worker Pull for one analyzer (ADR-0018, ADR-0037): claim, finish, skip, count.

The statements every analysis worker runs, written for any analyzer key and
any extra condition on the recording. Every transaction is short, and none
is open while a model runs. A function that looks before it writes reads in
a snapshot without the write lock first, then writes in a transaction of its
own, by id and under the condition it found the rows by. A result or a
release is written only under the caller's own claim (:func:`claim_stamp`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.rollups import store_detections
from silvasonic.core.database.session import get_read_session, get_session
from silvasonic.core.schemas.analysis import (
    CLAIM_LEASE,
    REASON_ATTEMPTS_EXHAUSTED,
    AnalysisClaim,
    AnalysisState,
)
from sqlalchemy import ColumnElement, and_, case, func, or_, select, update

type Condition = ColumnElement[bool]

#: Claims of one recording before it counts as failed: a worker that dies on
#: the same recording again and again (killed for memory, a crash in native
#: code) would otherwise take it up every ``CLAIM_LEASE`` for ever. The claim
#: after the third takeover writes ``failed`` with ``REASON_ATTEMPTS_EXHAUSTED``
#: (``silvasonic.core.schemas.analysis``) instead of analysing.
MAX_ATTEMPTS = 3


class ClaimLostError(Exception):
    """The caller's claim on a recording is no longer the one stored.

    Another worker took it over after ``CLAIM_LEASE``, stored a result, or
    gave it back. Nothing was written: the caller keeps its result to
    itself and moves on.
    """

    def __init__(self, analyzer: str, recording_id: uuid.UUID) -> None:
        """Name the analyzer and the recording whose claim was lost."""
        super().__init__(f"{analyzer} no longer holds its claim on recording {recording_id}")
        self.analyzer = analyzer
        self.recording_id = recording_id


def _entry(analyzer: str) -> Any:
    """The analyzer's entry in ``recordings.analysis_state``, as an SQL expression."""
    return func.json_extract(Recording.analysis_state, f"$.{analyzer}")


def _field(analyzer: str, name: str) -> Any:
    """One field of the analyzer's entry, as an SQL expression."""
    return func.json_extract(Recording.analysis_state, f"$.{analyzer}.{name}")


def _set_entry(analyzer: str, document: str) -> Any:
    """``analysis_state`` with the analyzer's entry replaced by a JSON document."""
    return func.json_set(Recording.analysis_state, f"$.{analyzer}", func.json(document))


def _released(analyzer: str) -> Any:
    """Whether the analyzer's claim on a recording was given back before, as SQL."""
    return func.coalesce(_field(analyzer, "released"), 0) == 1


def _set_claim(analyzer: str, document: str) -> Any:
    """``analysis_state`` with a new claim that counts the attempts.

    ``attempt`` is one more than the claim it replaces had, and 1 on a
    recording without an entry; a claim from before attempts were counted
    was the first. ``released`` is carried over from the claim it replaces
    (see :func:`release`). SQLite evaluates the old values before it writes
    the new entry.
    """
    previous = func.coalesce(
        _field(analyzer, "attempt"), case((_entry(analyzer).is_(None), 0), else_=1)
    )
    released = json.dumps({**json.loads(document), "released": True})
    return func.json_set(
        Recording.analysis_state,
        f"$.{analyzer}",
        func.json(case((_released(analyzer), released), else_=document)),
        f"$.{analyzer}.attempt",
        previous + 1,
    )


def _holds(analyzer: str, claimed_at: str) -> Condition:
    """The analyzer's entry is still the claim stamped *claimed_at*."""
    return and_(
        _field(analyzer, "state") == "running", _field(analyzer, "claimed_at") == claimed_at
    )


def claim_stamp(analysis_state: dict[str, Any], analyzer: str) -> str:
    """Return the ``claimed_at`` of the analyzer's claim, as stored.

    :func:`claim_next` returns the recording as its claim left it; this
    stamp tells the claim apart from any later one on the same recording,
    and :func:`finish` and :func:`release` write only while it is the one
    stored.
    """
    return str(analysis_state[analyzer]["claimed_at"])


def claim_attempt(analysis_state: dict[str, Any], analyzer: str) -> int:
    """Return which attempt the analyzer's current claim on a recording is.

    A claim written before attempts were counted is the first.
    """
    return int(analysis_state.get(analyzer, {}).get("attempt", 1))


async def claim_next(
    analyzer: str, *, newest_first: bool = False, where: Sequence[Condition] = ()
) -> Recording | None:
    """Claim the next recording for the analyzer.

    The claim (``AnalysisClaim``) is committed before the analysis starts, so
    the database is free while the model runs. A claim older than
    ``CLAIM_LEASE`` belongs to a worker that died and is taken over; the
    claim counts the attempts (``attempt``, see :func:`claim_attempt`), so
    that the caller can give up on a recording it keeps dying on.

    The candidate is found in a snapshot, without the write lock
    (:func:`get_read_session`), so that an idle poll writes nothing. The
    claim is then written by its id, under the same condition: a recording
    no longer claimable since the snapshot (claimed, finished, deleted) is
    left, and the next candidate is looked for; one changed but still
    claimable (released, or written by another analyzer) is claimed.

    Args:
        analyzer: Key of the analyzer in ``analysis_state``.
        newest_first: Take the newest recording instead of the oldest.
        where: Further conditions a recording must meet.

    Returns:
        The claimed recording, or ``None`` when none is waiting.
    """
    now = datetime.now(UTC)
    claimable = and_(
        Recording.deleted_at.is_(None),
        *where,
        or_(
            _entry(analyzer).is_(None),
            and_(
                _field(analyzer, "state") == "running",
                _field(analyzer, "claimed_at") < AnalysisClaim.timestamp(now - CLAIM_LEASE),
            ),
        ),
    )
    candidate = (
        select(Recording.id)
        .where(claimable)
        .order_by(Recording.started_at.desc() if newest_first else Recording.started_at.asc())
        .limit(1)
    )
    while True:
        async with get_read_session() as session:
            recording_id = (await session.execute(candidate)).scalar_one_or_none()
            await session.commit()
        if recording_id is None:
            return None
        statement = (
            update(Recording)
            .where(Recording.id == recording_id, claimable)
            .values(analysis_state=_set_claim(analyzer, AnalysisClaim.at(now).to_json_text()))
            .returning(Recording)
            .execution_options(synchronize_session=False)
        )
        async with get_session() as session:
            recording = (await session.execute(statement)).scalar_one_or_none()
            await session.commit()
        if recording is not None:
            return recording


async def release(analyzer: str, recording_id: uuid.UUID, *, claimed_at: str) -> None:
    """Give the analyzer's claim on a recording back, uncounted the first time.

    For an orderly stop in the middle of an analysis (a deploy, a
    ``SIGTERM``): the claim is left already expired, so that the next claim
    takes the recording at once. The first release of a recording also sets
    the attempt one lower, so that the next claim counts the same attempt
    again, and marks the claim ``released``; every later release counts.
    A recording whose analysis never returns would otherwise be released on
    every stop of the stuck worker and never given up: the Controller
    replaces a worker whose watchdog lapsed, with ``SIGTERM``. A worker
    killed hard cannot call this at all; its claim runs out and counts.
    Only the caller's own claim changes (``claimed_at``, see
    :func:`claim_stamp`): a claim taken over meanwhile, or a result stored,
    stays, and with a result goes the mark.

    Raises:
        ClaimLostError: If the stored entry is no longer the caller's claim.
    """
    expired = AnalysisClaim.timestamp(datetime(1970, 1, 1, tzinfo=UTC))
    attempt = func.coalesce(_field(analyzer, "attempt"), 1)
    statement = (
        update(Recording)
        .where(Recording.id == recording_id, _holds(analyzer, claimed_at))
        .values(
            analysis_state=func.json_set(
                Recording.analysis_state,
                f"$.{analyzer}.claimed_at",
                expired,
                f"$.{analyzer}.attempt",
                case((_released(analyzer), attempt), else_=attempt - 1),
                f"$.{analyzer}.released",
                func.json("true"),
            )
        )
        .returning(Recording.id)
        .execution_options(synchronize_session=False)
    )
    async with get_session() as session:
        released = (await session.execute(statement)).scalar_one_or_none()
        await session.commit()
    if released is None:
        raise ClaimLostError(analyzer, recording_id)


#: Recordings one step of :func:`release_exhausted` walks.  At most this many
#: ids are bound in one statement, below SQLite's limit of 32,766 variables.
RELEASE_CHUNK_ROWS = 5000


async def release_exhausted(
    analyzer: str,
    model: str,
    *,
    legacy_model: str,
    chunk_rows: int = RELEASE_CHUNK_ROWS,
    each_chunk: Callable[[], None] | None = None,
) -> int:
    """Let another model try the recordings the analyzer gave up with an earlier one.

    Removes the analyzer's own ``failed`` entries with
    ``REASON_ATTEMPTS_EXHAUSTED`` whose ``model`` is not *model*, so that
    those recordings wait for analysis again and *model* gets
    ``MAX_ATTEMPTS`` of its own. Entries given up by *model* itself stay:
    a restart without a change of model releases nothing. An entry from
    before the model was recorded counts as given up by *legacy_model*.
    No other analyzer's entry and no other reason is touched.

    The recordings on disk are walked in ``started_at`` order through the
    index ``ix_recordings_analysis_pending``, ``chunk_rows`` per step.  Each
    step reads the ids to release in a snapshot, without the write lock;
    only a step that found some writes, in a short transaction of its own
    and by those ids, under the same condition, so that an entry changed
    since the read stays.  A start without a change of model, the usual
    case, does not write at all.

    Args:
        analyzer: Key of the analyzer in ``analysis_state``.
        model: The model the analyzer runs now.
        legacy_model: The model an entry without ``model`` was given up by.
        chunk_rows: Recordings walked per step.
        each_chunk: Called after each step, to touch a watchdog for example.

    Returns:
        How many recordings were released.
    """
    given_up_by_another = and_(
        _field(analyzer, "state") == "failed",
        _field(analyzer, "reason") == REASON_ATTEMPTS_EXHAUSTED,
        func.coalesce(_field(analyzer, "model"), legacy_model) != model,
    )
    released = 0
    after: datetime | None = None
    while True:
        on_disk: list[Condition] = [Recording.deleted_at.is_(None)]
        if after is not None:
            on_disk.append(Recording.started_at > after)
        async with get_read_session() as session:
            # The last started_at of this step, read from the index alone
            boundary = (
                await session.execute(
                    select(Recording.started_at)
                    .where(*on_disk)
                    .order_by(Recording.started_at)
                    .limit(1)
                    .offset(chunk_rows - 1)
                )
            ).scalar_one_or_none()
            step = on_disk if boundary is None else [*on_disk, Recording.started_at <= boundary]
            ids = list(
                (await session.execute(select(Recording.id).where(*step, given_up_by_another)))
                .scalars()
                .all()
            )
            await session.commit()
        if ids:
            async with get_session() as session:
                result = await session.execute(
                    update(Recording)
                    .where(Recording.id.in_(ids), given_up_by_another)
                    .values(
                        analysis_state=func.json_remove(Recording.analysis_state, f"$.{analyzer}")
                    )
                    .returning(Recording.id)
                    .execution_options(synchronize_session=False)
                )
                released += len(result.all())
                await session.commit()
        if each_chunk is not None:
            each_chunk()
        if boundary is None:
            return released
        if not isinstance(boundary, datetime) or (after is not None and boundary <= after):
            # Each step ends later than the one before; anything else would
            # walk the same step for ever
            raise RuntimeError(f"release_exhausted made no progress past {after!r}")
        after = boundary


async def finish(
    analyzer: str,
    recording_id: uuid.UUID,
    state: AnalysisState,
    detections: Sequence[Detection] = (),
    *,
    claimed_at: str,
    recording_started_at: datetime | None = None,
) -> None:
    """Store the result of one recording and its detections, in one transaction.

    The detections are counted in the hourly rollups in that transaction too
    (ADR-0037). Only the analyzer's own entry in ``analysis_state`` changes.

    The result is stored only while the caller still holds its claim
    (``claimed_at``, see :func:`claim_stamp`): the entry is written first,
    under that condition, and the detections only when it matched. After a
    takeover a second worker could otherwise store the recording again,
    with its detections and rollup counts twice.  When ``recording_started_at``
    is supplied, :func:`store_detections` shifts ``detections`` by any
    ``clock_reanchor`` change to ``recordings.started_at`` since the claim.

    Raises:
        ClaimLostError: If the stored entry is no longer the caller's claim;
            nothing is written then.
    """
    async with get_session() as session:
        stored = (
            await session.execute(
                update(Recording)
                .where(Recording.id == recording_id, _holds(analyzer, claimed_at))
                .values(analysis_state=_set_entry(analyzer, json.dumps(state.to_json())))
                .returning(Recording.id)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()
        if stored is None:
            await session.rollback()
            raise ClaimLostError(analyzer, recording_id)
        if detections:
            await store_detections(session, detections, recording_started_at=recording_started_at)
        await session.commit()


async def mark_skipped(
    analyzer: str, reason: str, *, where: Sequence[Condition], limit: int
) -> int:
    """Mark recordings the analyzer will never analyse as skipped, in one batch.

    Args:
        analyzer: Key of the analyzer in ``analysis_state``.
        reason: Reason code stored with the state.
        where: Conditions that tell such a recording.
        limit: Most recordings marked by one call.

    Returns:
        How many recordings were marked; ``limit`` means more may be waiting.

    The recordings are found in a snapshot, without the write lock
    (:func:`get_read_session`); only a batch that found some writes, by
    their ids and under the same condition.
    """
    unhandled = and_(Recording.deleted_at.is_(None), _entry(analyzer).is_(None), *where)
    async with get_read_session() as session:
        ids = list(
            (
                await session.execute(
                    select(Recording.id)
                    .where(unhandled)
                    .order_by(Recording.started_at.asc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        await session.commit()
    if not ids:
        return 0
    statement = (
        update(Recording)
        .where(Recording.id.in_(ids), unhandled)
        .values(
            analysis_state=_set_entry(analyzer, json.dumps(AnalysisState.skipped(reason).to_json()))
        )
        .returning(Recording.id)
        .execution_options(synchronize_session=False)
    )
    async with get_session() as session:
        marked = len((await session.execute(statement)).all())
        await session.commit()
    return marked


async def count_pending(analyzer: str, *, where: Sequence[Condition] = ()) -> int:
    """Count the recordings on disk the analyzer has not handled yet, in a snapshot."""
    statement = (
        select(func.count())
        .select_from(Recording)
        .where(Recording.deleted_at.is_(None), _entry(analyzer).is_(None), *where)
    )
    async with get_read_session() as session:
        return int((await session.execute(statement)).scalar_one())
