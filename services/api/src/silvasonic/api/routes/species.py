"""Species: ``GET /species``, ``GET /species/{species_id}`` and its picture.

The statistics of a species (``SpeciesStats``) come from the ``detections``
table, because they need what the hourly rollups do not keep: exact times,
confidence and the review.  Rejected detections do not count (contract).
Once detection retention has deleted old detections, the statistics cover
only those that remain; see the service README.  The first detection ever
(``first_ever_detected_at``) and the species' ``analyzers`` list are asked
together in one query for the species of the returned page only, so a request
never groups the whole table.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import PurePath
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import Response
from silvasonic.api.deps import VARY_ON_LANGUAGE, MediaSession, Session, Settings, species_image_url
from silvasonic.api.localization import (
    language_candidates,
    localized_texts,
    parse_accept_language,
    pick,
)
from silvasonic.api.media import (
    IMAGE_TYPES,
    REVALIDATE_DAILY,
    analyzer_workspace,
    file_response,
    resolve,
)
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import (
    DEFAULT_LIMIT,
    AcceptLanguage,
    Cursor,
    From,
    Limit,
    ListParam,
    MinConfidence,
    To,
    check_range,
    split_list,
)
from silvasonic.apikit.problems import ApiError, not_found
from silvasonic.core.database.models import Detection, Species
from silvasonic.core.database.types import from_epoch_us
from silvasonic.core.schemas import api as v1
from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    String,
    Subquery,
    and_,
    case,
    distinct,
    func,
    literal,
    or_,
    select,
    type_coerce,
)
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Species"])

SpeciesSort = Literal[
    "-detection_count", "detection_count", "-last_detected_at", "-first_detected_at", "name"
]

#: The count a species never detected in the window sorts by in ``detection_count``
#: (fewest first): above any real count, so that it comes last there as well.
NEVER_DETECTED = 2**62

#: ``Slug`` in the contract.
SLUG_PATTERN = r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$"

_STARTED_US = type_coerce(Detection.started_at, Integer())


def _counted(
    min_confidence: float | None, analyzers: Sequence[str] = ()
) -> list[ColumnElement[bool]]:
    """The detections that count: with a species, not rejected, confident enough, by analyzer.

    The station never runs ``ANALYZE``, so SQLite would otherwise prefer an
    equality on ``ix_detections_analyzer`` to a range on
    ``ix_detections_started_at`` or a walk of ``ix_detections_species_id``.
    ``likely()`` keeps the planner on the time-range or species index, as
    :mod:`silvasonic.api.routes.detections` does.
    """
    conditions: list[ColumnElement[bool]] = [
        Detection.species_id.is_not(None),
        Detection.review_state != "rejected",
    ]
    if min_confidence is not None:
        conditions.append(Detection.confidence >= min_confidence)
    if analyzers:
        conditions.append(func.likely(Detection.analyzer.in_(analyzers)))
    return conditions


def window_stats(
    start: datetime | None,
    end: datetime | None,
    min_confidence: float | None,
    analyzers: Sequence[str] = (),
) -> Subquery:
    """Per species: count, first, last (epoch µs) and best confidence in the window."""
    conditions = _counted(min_confidence, analyzers)
    if start is not None:
        conditions.append(Detection.started_at >= start)
    if end is not None:
        conditions.append(Detection.started_at < end)
    return (
        select(
            Detection.species_id.label("species_id"),
            func.count().label("detection_count"),
            func.min(_STARTED_US).label("first_us"),
            func.max(_STARTED_US).label("last_us"),
            func.max(Detection.confidence).label("max_confidence"),
        )
        .where(*conditions)
        .group_by(Detection.species_id)
        .subquery("window_stats")
    )


def first_ever(
    species_ids: Sequence[str],
    min_confidence: float | None,
    analyzers: Sequence[str] = (),
) -> Select[str | None, int | None, str]:
    """Per species of ``species_ids``: filtered first detection ever and all analyzers.

    Asked once after the page is known, for its species only: this reads their
    detections through ``ix_detections_species_id`` instead of grouping the
    whole ``detections`` table on every request or scanning the page's species
    a second time.  Confidence and analyzer filters stay inside the ``min``
    aggregate so ``analyzers`` still lists every analyzer with non-rejected
    detections of each species over all history.
    """
    match: list[ColumnElement[bool]] = []
    if min_confidence is not None:
        match.append(Detection.confidence >= min_confidence)
    if analyzers:
        match.append(Detection.analyzer.in_(analyzers))
    first_us = func.min(case((and_(*match), _STARTED_US))) if match else func.min(_STARTED_US)
    return (
        select(
            Detection.species_id,
            first_us.label("first_us"),
            func.json_group_array(distinct(Detection.analyzer)).label("analyzers_json"),
        )
        .where(
            Detection.species_id.in_(species_ids),
            Detection.review_state != "rejected",
        )
        .group_by(Detection.species_id)
    )


async def species_history(
    session: AsyncSession,
    species_ids: Sequence[str],
    min_confidence: float | None,
    analyzers: Sequence[str] = (),
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """``first_ever`` as lookups of first detection ever and sorted non-rejected analyzers."""
    if not species_ids:
        return {}, {}
    rows = await session.execute(first_ever(species_ids, min_confidence, analyzers))
    first: dict[str, int] = {}
    heard: dict[str, list[str]] = {}
    for species_id, first_us, analyzers_json in rows:
        if species_id is None:
            continue  # never: the filter names the species
        if first_us is not None:
            first[species_id] = int(first_us)
        parsed = json.loads(analyzers_json) if isinstance(analyzers_json, str) else []
        names = sorted(name for name in parsed if isinstance(name, str))
        if names:
            heard[species_id] = names
    return first, heard


def name_expression(languages: Sequence[str]) -> ColumnElement[str]:
    """The common name in the first of ``languages`` that has one, else the scientific name."""
    names = [
        func.json_extract(Species.common_names, f'$."{tag}"', type_=String())
        for tag in language_candidates(languages)
    ]
    return func.coalesce(*names, Species.scientific_name, type_=String())


def sort_order(sort: str, stats: Subquery, languages: Sequence[str]) -> SortOrder:
    """The order of the list; species never detected in the window come last."""
    if sort == "name":
        candidates = language_candidates(languages)
        return SortOrder(
            "name:" + ",".join(candidates),
            (name_expression(languages), Species.id),
            (False, False),
            (str, str),
        )
    if sort == "detection_count":
        fewest = func.coalesce(stats.c.detection_count, NEVER_DETECTED)
        return SortOrder(sort, (fewest, Species.id), (False, False), (int, str))
    column = {
        "-detection_count": func.coalesce(stats.c.detection_count, 0),
        "-last_detected_at": func.coalesce(stats.c.last_us, -1),
        "-first_detected_at": func.coalesce(stats.c.first_us, -1),
    }[sort]
    return SortOrder(sort, (column, Species.id), (True, False), (int, str))


def sort_key(sort: str, row: Any, languages: Sequence[str]) -> tuple[int | str, str]:
    """The position of a result row in the order ``sort``, for the cursor."""
    species: Species = row.Species
    if sort == "name":
        name = next(
            (
                text
                for tag in language_candidates(languages)
                if isinstance(text := (species.common_names or {}).get(tag), str)
            ),
            species.scientific_name,
        )
        return (name, species.id)
    value = {
        "-detection_count": row.detection_count or 0,
        "detection_count": (
            row.detection_count if row.detection_count is not None else NEVER_DETECTED
        ),
        "-last_detected_at": row.last_us if row.last_us is not None else -1,
        "-first_detected_at": row.first_us if row.first_us is not None else -1,
    }[sort]
    return (int(value), species.id)


def statement(stats: Subquery) -> Select[*tuple[Any, ...]]:
    """Every species with its statistics in the window; ``None`` where it was not detected."""
    return select(
        Species,
        stats.c.detection_count,
        stats.c.first_us,
        stats.c.last_us,
        stats.c.max_confidence,
    ).outerjoin(stats, stats.c.species_id == Species.id)


def _time(epoch_us: int | None) -> datetime | None:
    return from_epoch_us(int(epoch_us)) if epoch_us is not None else None


def _attribution(*parts: object) -> str | None:
    """Join the stored parts of an attribution; the contract has one text for it."""
    text = ", ".join(str(part) for part in parts if isinstance(part, str) and part.strip())
    return text or None


def species_of(
    row: Any,
    languages: Sequence[str],
    first_ever_us: int | None,
    detected_analyzers: Sequence[str] | None = None,
) -> v1.Species:
    """The contract's representation of one species with its statistics."""
    species: Species = row.Species
    name = pick(species.common_names or {}, languages)
    description = pick(species.descriptions or {}, languages)
    sources: Mapping[str, Any] = species.description_sources or {}
    source = sources.get(description[0], {}) if description is not None else {}
    if not isinstance(source, Mapping):
        source = {}
    reference = source.get("url")
    return v1.Species(
        id=species.id,
        scientific_name=species.scientific_name,
        common_name=name[1] if name is not None else species.scientific_name,
        common_names=localized_texts(species.common_names or {}),
        category=species.category,
        analyzers=list(detected_analyzers) if detected_analyzers else [species.analyzer],
        description=description[1] if description is not None else None,
        descriptions=localized_texts(species.descriptions or {}),
        description_attribution=_attribution(source.get("license"), reference),
        image_url=species_image_url(species.id) if species.image_path else None,
        image_attribution=_attribution(
            species.image_author, species.image_license, species.image_source
        ),
        reference_url=reference if isinstance(reference, str) and reference else None,
        conservation_status=species.conservation_status,
        watched=species.watched,
        stats=v1.SpeciesStats(
            detection_count=row.detection_count or 0,
            first_detected_at=_time(row.first_us),
            last_detected_at=_time(row.last_us),
            max_confidence=row.max_confidence,
            first_ever_detected_at=_time(first_ever_us),
        ),
    )


@router.get("/species", response_model=v1.Page[v1.Species], dependencies=[VARY_ON_LANGUAGE])
async def list_species(
    session: Session,
    detected: Annotated[bool, Query()] = True,
    q: Annotated[str | None, Query(max_length=100)] = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    watched: Annotated[bool | None, Query()] = None,
    from_: From = None,
    to: To = None,
    min_confidence: MinConfidence = None,
    sort: Annotated[SpeciesSort, Query()] = "-last_detected_at",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    accept_language: AcceptLanguage = None,
) -> v1.Page[v1.Species]:
    """Species with their detection statistics over the window (or all history)."""
    check_range(from_, to)
    analyzers = split_list(analyzer)
    stats = window_stats(from_, to, min_confidence, analyzers)
    query = statement(stats)
    if detected:
        query = query.where(stats.c.detection_count.is_not(None))
    elif analyzers:
        heard_by_analyzer = (
            select(literal(1))
            .where(
                Detection.species_id == Species.id,
                Detection.review_state != "rejected",
                func.likely(Detection.analyzer.in_(analyzers)),
            )
            .exists()
        )
        query = query.where(or_(Species.analyzer.in_(analyzers), heard_by_analyzer))
    if q:
        pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        names = func.json_each(Species.common_names).table_valued("value").alias("names")
        in_names = (
            select(literal(1)).select_from(names).where(names.c.value.like(pattern, escape="\\"))
        ).exists()
        query = query.where(or_(Species.scientific_name.like(pattern, escape="\\"), in_names))
    categories = split_list(category)  # open enums: an unknown value matches nothing
    if categories:
        query = query.where(Species.category.in_(categories))
    if watched is not None:
        query = query.where(Species.watched.is_(watched))

    languages = parse_accept_language(accept_language)
    rows, next_cursor = await fetch_page(
        session,
        query,
        sort_order(sort, stats, languages),
        limit=limit,
        cursor=cursor,
        key_of=lambda row: sort_key(sort, row, languages),
        item_of=lambda row: row,
    )
    page_ids = [row.Species.id for row in rows]
    first, heard = await species_history(session, page_ids, min_confidence, analyzers)
    items = [
        species_of(row, languages, first.get(row.Species.id), heard.get(row.Species.id))
        for row in rows
    ]
    return v1.Page[v1.Species](items=items, next_cursor=next_cursor)


@router.get("/species/{species_id}", response_model=v1.Species, dependencies=[VARY_ON_LANGUAGE])
async def get_species(
    session: Session,
    species_id: Annotated[str, Path(pattern=SLUG_PATTERN, max_length=100)],
    accept_language: AcceptLanguage = None,
) -> v1.Species:
    """Portrait of one species, with its statistics over the whole history."""
    stats = window_stats(None, None, None)
    query = statement(stats).where(Species.id == species_id)
    row = (await session.execute(query)).first()
    if row is None:
        raise not_found("species", species_id)
    first, heard = await species_history(session, [species_id], None)
    return species_of(
        row,
        parse_accept_language(accept_language),
        first.get(species_id),
        heard.get(species_id),
    )


@router.api_route("/species/{species_id}/image", methods=["GET", "HEAD"], response_class=Response)
async def get_species_image(
    request: Request,
    session: MediaSession,
    settings: Settings,
    species_id: Annotated[str, Path(pattern=SLUG_PATTERN, max_length=100)],
) -> Response:
    """The picture of a species, stored on the station by its analyzer.

    Attribution is in ``Species.image_attribution``.  A picture the station
    has not fetched (yet) is a ``404``.
    """
    species = await session.get(Species, species_id)
    if species is None:
        raise not_found("species", species_id)
    no_picture = ApiError(404, "not_found", f"There is no picture of {species_id} on the station.")
    media_type = IMAGE_TYPES.get(PurePath(species.image_path or "").suffix.lower())
    workspace = analyzer_workspace(settings.API_ANALYZER_WORKSPACES_PATH, species.analyzer)
    if not species.image_path or media_type is None or workspace is None:
        raise no_picture
    path = resolve(workspace, species.image_path)
    if path is None:
        raise no_picture
    return await file_response(
        request, path, media_type, missing=no_picture, cache_control=REVALIDATE_DAILY
    )
