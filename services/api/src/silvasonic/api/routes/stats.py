"""Statistics: summary, detection timeline, heatmap and confidence, recording coverage.

Recording coverage is computed from the recordings themselves
(``silvasonic.api.coverage``), in any time zone; the rest of this module is
about detections.

The detection counts come from ``detection_rollups`` (ADR-0037): detections
per UTC hour, microphone and species, kept when detection retention deletes
the detections themselves.  What an hourly counter cannot answer is refused
with ``422`` rather than approximated:

*   A ``min_confidence`` between two tenths: the rollups count per
    confidence band in tenths (``confidence_band``), so a whole tenth sums
    the bands from it upward and finds what ``confidence >= b/10`` finds on
    the detections, but a band cannot be split.
*   A ``from`` or ``to`` that is not on a whole UTC hour.
*   A time zone whose offset is not a whole number of hours, where a local
    day or hour does not consist of whole UTC hours.

The rollups count every detection with a species, including those rejected
in review later.  The species of a detection is the analyzer's, not a
review's correction.  A species count counts species (``record_type``
``species``), not sound classes such as engines or speech — except on
``/stats/categories``, where a sound-class category's ``species_count``
counts its distinct classes; the detection counts include both.

Every rollup row names the model that produced it (ADR-0046), and the counts
of two models are not added up unasked: two models of one analyzer (for
example two builds compared on the same recordings) would count the same call
twice.  Where the rows of a request come from more than one model of an
analyzer, it is refused with ``422`` and ``model_id`` chooses.  ``analyzer``
selects by the model's analyzer, not by the species row's, which belongs to
whichever analyzer first reported the species.
"""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query
from silvasonic.api.coverage import MAX_BUCKETS, recording_coverage
from silvasonic.api.deps import Session
from silvasonic.api.station_settings import station_timezone
from silvasonic.apikit.params import (
    From,
    ListParam,
    MinConfidence,
    To,
    check_range,
    parse_timezone,
    parse_uuids,
    split_list,
)
from silvasonic.apikit.problems import invalid_parameter
from silvasonic.core.database.models import AnalysisModel, DetectionRollup, Recording, Species
from silvasonic.core.database.rollups import CONFIDENCE_BANDS, HOUR_US
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.species import (
    SPECIES_CATEGORY_ORDER,
    record_type_of,
    validation_of,
)
from sqlalchemy import ColumnElement, Integer, Select, case, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Statistics"])

Bucket = Literal["hour", "day", "week", "month"]
CoverageBucket = Literal["hour", "day"]

_hour_us = type_coerce(DetectionRollup.hour_started_at, Integer())
_UNANSWERABLE = "not_supported"
_CATEGORY_RANK: dict[str, int] = {
    category: index for index, category in enumerate(SPECIES_CATEGORY_ORDER)
}

#: The rollup rows of species, not of sound classes (``species.record_type``).
_OF_SPECIES = DetectionRollup.species_id.in_(
    select(Species.id).where(Species.record_type == "species")
)
#: The rollup row's species if it is one, else ``NULL`` (for a distinct count).
_SPECIES_OR_NULL = case((_OF_SPECIES, DetectionRollup.species_id))


def confidence_floor(min_confidence: float | None) -> list[ColumnElement[bool]]:
    """The ``WHERE`` for ``min_confidence`` on the rollups: bands from its tenth up.

    Band *b* holds ``b/10 <= confidence < (b+1)/10`` and 1.0 (ADR-0037), so
    bands *b* to 9 hold exactly the detections with ``confidence >= b/10``.

    Raises:
        ApiError: 422 if ``min_confidence`` is not a whole tenth from 0.0 to 0.9.
    """
    if min_confidence is None:
        return []
    for band in range(CONFIDENCE_BANDS):
        if min_confidence == band / CONFIDENCE_BANDS:
            return [DetectionRollup.confidence_band >= band] if band else []
    raise invalid_parameter(
        "min_confidence",
        _UNANSWERABLE,
        "Detection statistics are counted per hour and tenth of confidence "
        "(detection_rollups); only 0.0, 0.1, ... 0.9 can be answered.",
    )


def hour_aligned(name: str, moment: datetime | None) -> int | None:
    """Return ``moment`` in epoch microseconds, refusing one inside an hour.

    Raises:
        ApiError: 422 if ``moment`` is not on a whole UTC hour.
    """
    if moment is None:
        return None
    epoch_us = to_epoch_us(moment)
    if epoch_us % HOUR_US:
        raise invalid_parameter(
            name,
            "not_on_hour",
            f"'{name}' must be on a whole hour (UTC): detections are counted per hour.",
        )
    return epoch_us


def rollup_conditions(
    start_us: int | None,
    end_us: int | None,
    species: Sequence[str],
    analyzers: Sequence[str],
    microphones: Sequence[uuid.UUID],
    *,
    categories: Sequence[str] = (),
    models: Sequence[str] = (),
) -> list[ColumnElement[bool]]:
    """The ``WHERE`` of a query on ``detection_rollups`` for the given filters."""
    conditions: list[ColumnElement[bool]] = []
    if start_us is not None:
        conditions.append(_hour_us >= start_us)
    if end_us is not None:
        conditions.append(_hour_us < end_us)
    if species:
        conditions.append(DetectionRollup.species_id.in_(species))
    if analyzers:
        # By the model that counted the row: a species row belongs to whichever
        # analyzer reported it first, and two analyzers may share it.
        conditions.append(
            DetectionRollup.model_id.in_(
                select(AnalysisModel.id).where(AnalysisModel.analyzer.in_(analyzers))
            )
        )
    if models:
        conditions.append(DetectionRollup.model_id.in_(models))
    if microphones:
        conditions.append(DetectionRollup.microphone_id.in_(microphones))
    if categories:
        conditions.append(of_categories(categories))
    return conditions


async def refuse_mixed_models(session: AsyncSession, models: set[str]) -> None:
    """Refuse counts that would add up two models of one analyzer.

    Raises:
        ApiError: 422 if ``models`` holds more than one model of an analyzer.
    """
    if len(models) < 2:
        return
    rows = await session.execute(
        select(AnalysisModel.analyzer, AnalysisModel.id)
        .where(AnalysisModel.id.in_(models))
        .order_by(AnalysisModel.analyzer, AnalysisModel.id)
    )
    by_analyzer: dict[str, list[str]] = defaultdict(list)
    for analyzer, model_id in rows:
        by_analyzer[analyzer].append(model_id)
    for analyzer, ids in by_analyzer.items():
        if len(ids) > 1:
            raise invalid_parameter(
                "model_id",
                _UNANSWERABLE,
                f"These counts come from {len(ids)} models of {analyzer} "
                f"({', '.join(ids)}); they are not added up. Choose with model_id.",
                analyzer=analyzer,
                model_ids=ids,
            )


async def models_of(session: AsyncSession, conditions: Sequence[ColumnElement[bool]]) -> set[str]:
    """The models whose rollup rows match ``conditions``."""
    result = await session.execute(select(DetectionRollup.model_id).where(*conditions).distinct())
    return set(result.scalars())


def of_categories(categories: Sequence[str]) -> ColumnElement[bool]:
    """Rollups of species in ``categories``; an open enum, so an unknown one matches nothing."""
    return DetectionRollup.species_id.in_(
        select(Species.id).where(Species.category.in_(categories))
    )


def local_hour(hour_us: int, zone: ZoneInfo) -> datetime:
    """The local time at which the UTC hour ``hour_us`` starts.

    Raises:
        ApiError: 422 if that is not a whole local hour (offset of 30 or 45 min).
    """
    local = from_epoch_us(hour_us).astimezone(zone)
    if local.minute or local.second:
        raise invalid_parameter(
            "timezone",
            _UNANSWERABLE,
            f"{zone.key} is not a whole number of hours from UTC; "
            "hourly counts cannot be split at its local hours.",
        )
    return local


def bucket_start(local: datetime, bucket: str, zone: ZoneInfo) -> datetime:
    """The start (UTC) of the local ``bucket`` that holds the local time ``local``."""
    if bucket == "hour":
        return local.astimezone(UTC)
    day = local.date()
    if bucket == "week":
        day -= timedelta(days=day.weekday())  # ISO weeks start on Monday
    elif bucket == "month":
        day = day.replace(day=1)
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)


def timeline(
    rows: Sequence[tuple[int, str | None, int]], bucket: str, zone: ZoneInfo
) -> list[v1.TimelineBucket]:
    """Sum ``(hour_us, species_id, count)`` rows into buckets; empty buckets are left out.

    A row whose ``species_id`` is ``None`` (a sound class) adds to the
    detections, not to the species.
    """
    counts: dict[datetime, int] = defaultdict(int)
    species: dict[datetime, set[str]] = defaultdict(set)
    starts: dict[int, datetime] = {}
    for hour_us, species_id, count in rows:
        start = starts.get(hour_us)
        if start is None:
            start = starts[hour_us] = bucket_start(local_hour(hour_us, zone), bucket, zone)
        counts[start] += count
        if species_id is not None:
            species[start].add(species_id)
    return [
        v1.TimelineBucket(
            start=start, detection_count=counts[start], species_count=len(species[start])
        )
        for start in sorted(counts)
    ]


def timeline_with_categories(
    rows: Sequence[tuple[int, str, str, str, int]], bucket: str, zone: ZoneInfo
) -> list[v1.TimelineBucket]:
    """Sum ``(hour_us, category, record_type, species_id, count)`` rows with per-category counts.

    Bucket-level ``species_count`` counts species (``record_type == 'species'``)
    only, while each category's ``species_count`` counts its distinct classes
    (including sound classes), matching ``/stats/categories``.
    """
    counts: dict[datetime, int] = defaultdict(int)
    species: dict[datetime, set[str]] = defaultdict(set)
    cat_counts: dict[datetime, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    cat_species: dict[datetime, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    starts: dict[int, datetime] = {}
    for hour_us, category, record_type, species_id, count in rows:
        start = starts.get(hour_us)
        if start is None:
            start = starts[hour_us] = bucket_start(local_hour(hour_us, zone), bucket, zone)
        counts[start] += count
        if record_type == "species":
            species[start].add(species_id)
        cat_counts[start][category] += count
        cat_species[start][category].add(species_id)

    items: list[v1.TimelineBucket] = []
    for start in sorted(counts):
        ordered = sorted(
            cat_counts[start],
            key=lambda cat: (_CATEGORY_RANK.get(cat, len(_CATEGORY_RANK)), cat),
        )
        items.append(
            v1.TimelineBucket(
                start=start,
                detection_count=counts[start],
                species_count=len(species[start]),
                categories=[
                    v1.TimelineCategoryCount(
                        category=cat,
                        record_type=record_type_of(cat),
                        detection_count=cat_counts[start][cat],
                        species_count=len(cat_species[start][cat]),
                    )
                    for cat in ordered
                ],
            )
        )
    return items


def heatmap(rows: Sequence[tuple[int, int]], zone: ZoneInfo) -> list[v1.HeatmapCell]:
    """Sum ``(hour_us, count)`` rows into local date and hour cells."""
    cells: dict[tuple[date, int], int] = defaultdict(int)
    for hour_us, count in rows:
        local = local_hour(hour_us, zone)
        cells[(local.date(), local.hour)] += count
    return [
        v1.HeatmapCell(date=day.isoformat(), hour=hour, detection_count=cells[(day, hour)])
        for day, hour in sorted(cells)
    ]


def confidence_bands(rows: Sequence[tuple[int, int]]) -> list[v1.ConfidenceBand]:
    """Sum ``(confidence_band, count)`` rows into all ten bands, lowest first.

    A band without detections is there with a count of 0, so a histogram
    keeps its axis.
    """
    counts: dict[int, int] = defaultdict(int)
    for band, count in rows:
        counts[band] += count
    return [
        v1.ConfidenceBand(
            confidence_from=band / CONFIDENCE_BANDS,
            confidence_to=(band + 1) / CONFIDENCE_BANDS,
            detection_count=counts[band],
        )
        for band in range(CONFIDENCE_BANDS)
    ]


def category_stats_statement(
    conditions: Sequence[ColumnElement[bool]],
) -> Select[*tuple[Any, ...]]:
    """One query on ``detection_rollups`` joined to ``species`` per category, species and model."""
    return (
        select(
            Species.category,
            DetectionRollup.species_id,
            func.sum(DetectionRollup.detection_count),
            DetectionRollup.model_id,
        )
        .join(Species, Species.id == DetectionRollup.species_id)
        .where(*conditions)
        .group_by(Species.category, DetectionRollup.species_id, DetectionRollup.model_id)
    )


def category_stats(rows: Sequence[tuple[str, str, int]]) -> list[v1.CategoryStats]:
    """Aggregate ``(category, species_id, count)`` rows into ordered category figures."""
    counts: dict[str, int] = defaultdict(int)
    species: dict[str, set[str]] = defaultdict(set)
    for category, species_id, count in rows:
        counts[category] += count
        species[category].add(species_id)
    ordered = sorted(
        counts,
        key=lambda category: (_CATEGORY_RANK.get(category, len(_CATEGORY_RANK)), category),
    )
    return [
        v1.CategoryStats(
            category=category,
            record_type=record_type_of(category),
            detection_count=counts[category],
            species_count=len(species[category]),
            validation=validation_of(category),
        )
        for category in ordered
    ]


@router.get("/stats/summary", response_model=v1.StatsSummary)
async def get_stats_summary(
    session: Session,
    from_: From = None,
    to: To = None,
    min_confidence: MinConfidence = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    model_id: ListParam = None,
) -> v1.StatsSummary:
    """Headline numbers for a window: recordings, detections, species, new species.

    ``category`` and ``analyzer`` narrow the detection and species figures
    (e.g. the animals without noise classes, or one analyzer's models); the
    recording figures do not depend on a species or analyzer and stay as they are.
    """
    check_range(from_, to)
    categories = split_list(category)
    analyzers = split_list(analyzer)
    floor = confidence_floor(min_confidence)
    start_us, end_us = hour_aligned("from", from_), hour_aligned("to", to)

    recordings = select(func.count(), func.coalesce(func.sum(Recording.duration_s), 0.0))
    if from_ is not None:
        recordings = recordings.where(Recording.started_at >= from_)
    if to is not None:
        recordings = recordings.where(Recording.started_at < to)
    recording_count, recorded_s = (await session.execute(recordings)).one()

    models = split_list(model_id)
    conditions = [
        *rollup_conditions(
            start_us, end_us, (), analyzers, (), categories=categories, models=models
        ),
        *floor,
    ]
    await refuse_mixed_models(session, await models_of(session, conditions))
    detection_count, species_count = (
        await session.execute(
            select(
                func.coalesce(func.sum(DetectionRollup.detection_count), 0),
                func.count(func.distinct(_SPECIES_OR_NULL)),
            ).where(*conditions)
        )
    ).one()

    first = (
        select(func.min(_hour_us).label("first_us"))
        .where(
            _OF_SPECIES,
            *floor,
            *rollup_conditions(None, None, (), analyzers, (), categories=categories, models=models),
        )
        .group_by(DetectionRollup.species_id)
    )
    first_hours = first.subquery()
    new_species = select(func.count()).select_from(first_hours)
    if start_us is not None:
        new_species = new_species.where(first_hours.c.first_us >= start_us)
    if end_us is not None:
        new_species = new_species.where(first_hours.c.first_us < end_us)
    new_species_count = (await session.execute(new_species)).scalar_one()

    return v1.StatsSummary(
        from_=from_,
        to=to,
        recording_count=recording_count,
        recorded_duration_s=float(recorded_s),
        detection_count=detection_count,
        species_count=species_count,
        new_species_count=new_species_count,
    )


@router.get("/stats/categories", response_model=v1.CategoryStatsList)
async def get_stats_categories(
    session: Session,
    from_: From = None,
    to: To = None,
    min_confidence: MinConfidence = None,
    model_id: ListParam = None,
) -> v1.CategoryStatsList:
    """Detection and distinct-class figures per species category for a window."""
    check_range(from_, to)
    floor = confidence_floor(min_confidence)
    start_us, end_us = hour_aligned("from", from_), hour_aligned("to", to)
    models = split_list(model_id)
    conditions = [
        *rollup_conditions(start_us, end_us, (), (), (), models=models),
        *floor,
    ]
    result = await session.execute(category_stats_statement(conditions))
    selected = list(result)
    await refuse_mixed_models(session, {row[3] for row in selected})
    rows: list[Any] = [row[:3] for row in selected]
    return v1.CategoryStatsList(items=category_stats(rows))


@router.get("/stats/detections/timeline", response_model=v1.DetectionTimeline)
async def get_detection_timeline(
    session: Session,
    bucket: Annotated[Bucket, Query()],
    from_: From = None,
    to: To = None,
    timezone: Annotated[str | None, Query()] = None,
    species_id: ListParam = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    microphone_id: ListParam = None,
    min_confidence: MinConfidence = None,
    model_id: ListParam = None,
    include_categories: Annotated[bool, Query()] = False,
) -> v1.DetectionTimeline:
    """Detections and distinct species per hour, day, week or month (local time)."""
    check_range(from_, to)
    floor = confidence_floor(min_confidence)
    zone = parse_timezone(timezone, await station_timezone(session))
    conditions = [
        *rollup_conditions(
            hour_aligned("from", from_),
            hour_aligned("to", to),
            split_list(species_id),
            split_list(analyzer),
            parse_uuids("microphone_id", microphone_id),
            categories=split_list(category),
            models=split_list(model_id),
        ),
        *floor,
    ]
    if include_categories:
        result = await session.execute(
            select(
                _hour_us,
                Species.category,
                Species.record_type,
                DetectionRollup.species_id,
                func.sum(DetectionRollup.detection_count),
                DetectionRollup.model_id,
            )
            .join(Species, Species.id == DetectionRollup.species_id)
            .where(*conditions)
            .group_by(
                _hour_us,
                Species.category,
                Species.record_type,
                DetectionRollup.species_id,
                DetectionRollup.model_id,
            )
        )
        selected = list(result)
        await refuse_mixed_models(session, {row[5] for row in selected})
        cat_rows: list[Any] = [row[:5] for row in selected]
        return v1.DetectionTimeline(
            bucket=bucket,
            timezone=zone.key,
            items=timeline_with_categories(cat_rows, bucket, zone),
        )

    result = await session.execute(
        select(
            _hour_us,
            _SPECIES_OR_NULL,
            func.sum(DetectionRollup.detection_count),
            DetectionRollup.model_id,
        )
        .where(*conditions)
        .group_by(_hour_us, DetectionRollup.species_id, DetectionRollup.model_id)
    )
    selected = list(result)
    await refuse_mixed_models(session, {row[3] for row in selected})
    rows: list[Any] = [row[:3] for row in selected]
    return v1.DetectionTimeline(
        bucket=bucket, timezone=zone.key, items=timeline(rows, bucket, zone)
    )


@router.get("/stats/detections/heatmap", response_model=v1.DetectionHeatmap)
async def get_detection_heatmap(
    session: Session,
    from_: From = None,
    to: To = None,
    timezone: Annotated[str | None, Query()] = None,
    species_id: ListParam = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    microphone_id: ListParam = None,
    min_confidence: MinConfidence = None,
    model_id: ListParam = None,
) -> v1.DetectionHeatmap:
    """Detections by local date and hour of day; cells without detections are left out."""
    check_range(from_, to)
    floor = confidence_floor(min_confidence)
    zone = parse_timezone(timezone, await station_timezone(session))
    conditions = [
        *rollup_conditions(
            hour_aligned("from", from_),
            hour_aligned("to", to),
            split_list(species_id),
            split_list(analyzer),
            parse_uuids("microphone_id", microphone_id),
            categories=split_list(category),
            models=split_list(model_id),
        ),
        *floor,
    ]
    result = await session.execute(
        select(_hour_us, func.sum(DetectionRollup.detection_count), DetectionRollup.model_id)
        .where(*conditions)
        .group_by(_hour_us, DetectionRollup.model_id)
    )
    selected = list(result)
    await refuse_mixed_models(session, {row[2] for row in selected})
    rows: list[Any] = [row[:2] for row in selected]
    return v1.DetectionHeatmap(timezone=zone.key, items=heatmap(rows, zone))


@router.get("/stats/detections/confidence", response_model=v1.DetectionConfidence)
async def get_detection_confidence(
    session: Session,
    from_: From = None,
    to: To = None,
    species_id: ListParam = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    microphone_id: ListParam = None,
    model_id: ListParam = None,
) -> v1.DetectionConfidence:
    """Detections per tenth of confidence: the rollups' ``confidence_band`` summed up.

    The rows of the window are read in key order (the primary key starts with
    the hour) and grouped by band and model, like the heatmap groups by hour.
    """
    check_range(from_, to)
    conditions = rollup_conditions(
        hour_aligned("from", from_),
        hour_aligned("to", to),
        split_list(species_id),
        split_list(analyzer),
        parse_uuids("microphone_id", microphone_id),
        categories=split_list(category),
        models=split_list(model_id),
    )
    result = await session.execute(
        select(
            DetectionRollup.confidence_band,
            func.sum(DetectionRollup.detection_count),
            DetectionRollup.model_id,
        )
        .where(*conditions)
        .group_by(DetectionRollup.confidence_band, DetectionRollup.model_id)
    )
    selected = list(result)
    await refuse_mixed_models(session, {row[2] for row in selected})
    rows: list[Any] = [row[:2] for row in selected]
    return v1.DetectionConfidence(items=confidence_bands(rows))


@router.get("/stats/recordings/coverage", response_model=v1.RecordingCoverage)
async def get_recording_coverage(
    session: Session,
    bucket: Annotated[CoverageBucket, Query()],
    from_: From = None,
    to: To = None,
    timezone: Annotated[str | None, Query()] = None,
    microphone_id: ListParam = None,
) -> v1.RecordingCoverage:
    """Recorded and expected seconds and gaps per microphone and local hour or day.

    Without ``from`` the window starts when the first microphone became
    expected or recorded; without ``to`` it ends now.
    """
    check_range(from_, to)
    zone = parse_timezone(timezone, await station_timezone(session))
    items = await recording_coverage(
        session,
        bucket=bucket,
        start=from_,
        end=to,
        zone=zone,
        microphone_ids=parse_uuids("microphone_id", microphone_id),
        now=datetime.now(UTC),
    )
    if items is None:
        raise invalid_parameter(
            "from",
            "range_too_large",
            f"At most {MAX_BUCKETS} buckets per request; narrow 'from' and 'to' "
            "or choose a larger bucket.",
        )
    return v1.RecordingCoverage(bucket=bucket, timezone=zone.key, items=items)
