"""Worker Pull for one analyzer (ADR-0018, ADR-0037): claim, finish, skip, count.

The statements every analysis worker runs, written for any analyzer key and
any extra condition on the recording. Every function is one short
transaction; none is open while a model runs.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from silvasonic.core.database.models.detections import Detection
from silvasonic.core.database.models.recordings import Recording
from silvasonic.core.database.rollups import store_detections
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.analysis import CLAIM_LEASE, AnalysisClaim, AnalysisState
from sqlalchemy import ColumnElement, and_, case, func, or_, select, update

type Condition = ColumnElement[bool]

#: Claims of one recording before it counts as failed: a worker that dies on
#: the same recording again and again (killed for memory, a crash in native
#: code) would otherwise take it up every ``CLAIM_LEASE`` for ever. The claim
#: after the third takeover writes ``failed`` with ``REASON_ATTEMPTS_EXHAUSTED``
#: (``silvasonic.core.schemas.analysis``) instead of analysing.
MAX_ATTEMPTS = 3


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

    Args:
        analyzer: Key of the analyzer in ``analysis_state``.
        newest_first: Take the newest recording instead of the oldest.
        where: Further conditions a recording must meet.

    Returns:
        The claimed recording, or ``None`` when none is waiting.
    """
    now = datetime.now(UTC)
    candidate = (
        select(Recording.id)
        .where(Recording.deleted_at.is_(None), *where)
        .where(
            or_(
                _entry(analyzer).is_(None),
                and_(
                    _field(analyzer, "state") == "running",
                    _field(analyzer, "claimed_at") < AnalysisClaim.timestamp(now - CLAIM_LEASE),
                ),
            )
        )
        .order_by(Recording.started_at.desc() if newest_first else Recording.started_at.asc())
        .limit(1)
        .scalar_subquery()
    )
    statement = (
        update(Recording)
        .where(Recording.id == candidate)
        .values(analysis_state=_set_claim(analyzer, AnalysisClaim.at(now).to_json_text()))
        .returning(Recording)
        .execution_options(synchronize_session=False)
    )
    async with get_session() as session:
        recording = (await session.execute(statement)).scalar_one_or_none()
        await session.commit()
    return recording


async def release(analyzer: str, recording_id: uuid.UUID) -> None:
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
    Only a claim (``running``) changes; a result stored meanwhile stays,
    and with it goes the mark.
    """
    expired = AnalysisClaim.timestamp(datetime(1970, 1, 1, tzinfo=UTC))
    attempt = func.coalesce(_field(analyzer, "attempt"), 1)
    statement = (
        update(Recording)
        .where(Recording.id == recording_id, _field(analyzer, "state") == "running")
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
        .execution_options(synchronize_session=False)
    )
    async with get_session() as session:
        await session.execute(statement)
        await session.commit()


async def finish(
    analyzer: str,
    recording_id: uuid.UUID,
    state: AnalysisState,
    detections: Sequence[Detection] = (),
) -> None:
    """Store the result of one recording and its detections, in one transaction.

    The detections are counted in the hourly rollups in that transaction too
    (ADR-0037). Only the analyzer's own entry in ``analysis_state`` changes.
    """
    async with get_session() as session:
        if detections:
            await store_detections(session, detections)
        await session.execute(
            update(Recording)
            .where(Recording.id == recording_id)
            .values(analysis_state=_set_entry(analyzer, json.dumps(state.to_json())))
            .execution_options(synchronize_session=False)
        )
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
    """
    candidates = (
        select(Recording.id)
        .where(Recording.deleted_at.is_(None), _entry(analyzer).is_(None), *where)
        .order_by(Recording.started_at.asc())
        .limit(limit)
    )
    statement = (
        update(Recording)
        .where(Recording.id.in_(candidates))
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
    """Count the recordings on disk the analyzer has not handled yet."""
    statement = (
        select(func.count())
        .select_from(Recording)
        .where(Recording.deleted_at.is_(None), _entry(analyzer).is_(None), *where)
    )
    async with get_session() as session:
        return int((await session.execute(statement)).scalar_one())
