"""Worker Pull for one analyzer (ADR-0018, ADR-0037): claim, finish, skip, count.

The statements of the BirdNET worker, written for any analyzer key and any
extra condition on the recording, so that they can move to
``silvasonic.core`` once the workers share them. Every function is one short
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
from sqlalchemy import ColumnElement, and_, func, or_, select, update

type Condition = ColumnElement[bool]


def _entry(analyzer: str) -> Any:
    """The analyzer's entry in ``recordings.analysis_state``, as an SQL expression."""
    return func.json_extract(Recording.analysis_state, f"$.{analyzer}")


def _field(analyzer: str, name: str) -> Any:
    """One field of the analyzer's entry, as an SQL expression."""
    return func.json_extract(Recording.analysis_state, f"$.{analyzer}.{name}")


def _set_entry(analyzer: str, document: str) -> Any:
    """``analysis_state`` with the analyzer's entry replaced by a JSON document."""
    return func.json_set(Recording.analysis_state, f"$.{analyzer}", func.json(document))


async def claim_next(
    analyzer: str, *, newest_first: bool = False, where: Sequence[Condition] = ()
) -> Recording | None:
    """Claim the next recording for the analyzer.

    The claim (``AnalysisClaim``) is committed before the analysis starts, so
    the database is free while the model runs. A claim older than
    ``CLAIM_LEASE`` belongs to a worker that died and is taken over.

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
        .values(analysis_state=_set_entry(analyzer, AnalysisClaim.at(now).to_json_text()))
        .returning(Recording)
        .execution_options(synchronize_session=False)
    )
    async with get_session() as session:
        recording = (await session.execute(statement)).scalar_one_or_none()
        await session.commit()
    return recording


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
