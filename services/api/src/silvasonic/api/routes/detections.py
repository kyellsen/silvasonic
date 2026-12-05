"""Detections: ``GET /detections``, ``GET /detections/{detection_id}`` and its clip."""

import uuid
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from silvasonic.api.deps import (
    VARY_ON_LANGUAGE,
    MediaSession,
    Session,
    Settings,
    detection_clip_url,
)
from silvasonic.api.localization import parse_accept_language, pick
from silvasonic.api.media import analyzer_workspace, file_response, media_unavailable, resolve
from silvasonic.api.pagination import SortOrder, fetch_page
from silvasonic.api.params import (
    DEFAULT_LIMIT,
    AcceptLanguage,
    Cursor,
    From,
    Limit,
    ListParam,
    MinConfidence,
    To,
    check_range,
    parse_choices,
    parse_uuids,
    split_list,
)
from silvasonic.api.problems import ApiError, not_found
from silvasonic.api.routes.recordings import AUDIO_WAV
from silvasonic.core.database.models import AnalysisModel, Detection, Recording, Species
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from sqlalchemy import Integer, Select, select, type_coerce

router = APIRouter(tags=["Detections"])

DetectionSort = Literal["-started_at", "started_at", "-confidence"]

REVIEW_STATES = ("unreviewed", "confirmed", "rejected")

_STARTED_US = type_coerce(Detection.started_at, Integer())

SORT_ORDERS: Mapping[str, SortOrder] = {
    "-started_at": SortOrder(
        "-started_at", (_STARTED_US, Detection.id), (True, True), (int, uuid.UUID)
    ),
    "started_at": SortOrder(
        "started_at", (_STARTED_US, Detection.id), (False, False), (int, uuid.UUID)
    ),
    "-confidence": SortOrder(
        "-confidence", (Detection.confidence, Detection.id), (True, True), (float, uuid.UUID)
    ),
}


def sort_key(sort: str, detection: Detection) -> tuple[int | float, uuid.UUID]:
    """The position of ``detection`` in the order ``sort``, for the cursor."""
    if sort == "-confidence":
        return (detection.confidence, detection.id)
    return (to_epoch_us(detection.started_at), detection.id)


def statement() -> Select[*tuple[Any, ...]]:
    """Detections with their recording's microphone and their species.

    A detection without ``species_id`` (a label the species table does not
    know) cannot be shown: the contract requires a species.  It is left out.
    """
    return (
        select(
            Detection,
            Recording.microphone_id,
            Recording.started_at.label("recording_started_at"),
            Recording.clock_synced,
            Species.scientific_name,
            Species.common_names,
            AnalysisModel.version.label("model_version"),
        )
        .join(Recording, Recording.id == Detection.recording_id)
        .join(Species, Species.id == Detection.species_id)
        .join(AnalysisModel, AnalysisModel.id == Detection.model_id)
    )


def detection_of(row: Any, languages: Sequence[str]) -> v1.Detection:
    """The contract's representation of one detection row."""
    detection: Detection = row.Detection
    name = pick(row.common_names or {}, languages)
    return v1.Detection(
        id=detection.id,
        recording_id=detection.recording_id,
        microphone_id=row.microphone_id,
        analyzer=detection.analyzer,
        species_id=str(detection.species_id),
        scientific_name=row.scientific_name,
        common_name=name[1] if name is not None else row.scientific_name,
        started_at=detection.started_at,
        ended_at=detection.ended_at,
        offset_s=(detection.started_at - row.recording_started_at).total_seconds(),
        confidence=detection.confidence,
        clock_synced=row.clock_synced,
        clip_url=detection_clip_url(detection.id) if detection.clip_path else None,
        model_version=row.model_version,
        details=dict(detection.details or {}),
        review=v1.DetectionReview(
            state=detection.review_state,  # ty: ignore[invalid-argument-type]
            corrected_species_id=detection.corrected_species_id,
            note=detection.review_note,
            reviewed_at=detection.reviewed_at,
            reviewed_by=detection.reviewed_by,
        ),
    )


@router.get("/detections", response_model=v1.Page[v1.Detection], dependencies=[VARY_ON_LANGUAGE])
async def list_detections(
    session: Session,
    from_: From = None,
    to: To = None,
    species_id: ListParam = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    microphone_id: ListParam = None,
    recording_id: Annotated[uuid.UUID | None, Query()] = None,
    min_confidence: MinConfidence = None,
    review_state: ListParam = None,
    sort: Annotated[DetectionSort, Query()] = "-started_at",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    accept_language: AcceptLanguage = None,
) -> v1.Page[v1.Detection]:
    """Classification results, newest first by default."""
    check_range(from_, to)
    microphones = parse_uuids("microphone_id", microphone_id)
    reviews = parse_choices("review_state", review_state, REVIEW_STATES)
    species = split_list(species_id)
    categories = split_list(category)  # open enums: an unknown value matches nothing
    analyzers = split_list(analyzer)

    query = statement()
    if from_ is not None:
        query = query.where(Detection.started_at >= from_)
    if to is not None:
        query = query.where(Detection.started_at < to)
    if species:
        query = query.where(Detection.species_id.in_(species))
    if categories:
        query = query.where(Species.category.in_(categories))
    if analyzers:
        query = query.where(Detection.analyzer.in_(analyzers))
    if microphones:
        query = query.where(Recording.microphone_id.in_(microphones))
    if recording_id is not None:
        query = query.where(Detection.recording_id == recording_id)
    if min_confidence is not None:
        query = query.where(Detection.confidence >= min_confidence)
    if reviews:
        query = query.where(Detection.review_state.in_(reviews))

    languages = parse_accept_language(accept_language)
    items, next_cursor = await fetch_page(
        session,
        query,
        SORT_ORDERS[sort],
        limit=limit,
        cursor=cursor,
        key_of=lambda row: sort_key(sort, row.Detection),
        item_of=lambda row: detection_of(row, languages),
    )
    return v1.Page[v1.Detection](items=items, next_cursor=next_cursor)


@router.get(
    "/detections/{detection_id}", response_model=v1.Detection, dependencies=[VARY_ON_LANGUAGE]
)
async def get_detection(
    session: Session, detection_id: uuid.UUID, accept_language: AcceptLanguage = None
) -> v1.Detection:
    """One detection."""
    row = (await session.execute(statement().where(Detection.id == detection_id))).first()
    if row is None:
        raise not_found("detection", detection_id)
    return detection_of(row, parse_accept_language(accept_language))


@router.api_route(
    "/detections/{detection_id}/clip", methods=["GET", "HEAD"], response_class=Response
)
async def get_detection_clip(
    request: Request, session: MediaSession, settings: Settings, detection_id: uuid.UUID
) -> Response:
    """The clip of a detection: its window with padding before and after (WAV).

    The analyzer writes it into its own workspace, which the API reads under
    ``API_ANALYZER_WORKSPACES_PATH/<analyzer>``.
    """
    row = (await session.execute(statement().where(Detection.id == detection_id))).first()
    if row is None:
        raise not_found("detection", detection_id)
    detection: Detection = row.Detection
    if not detection.clip_path:
        raise ApiError(404, "not_found", f"Detection {detection_id} has no clip.")
    workspace = analyzer_workspace(settings.API_ANALYZER_WORKSPACES_PATH, detection.analyzer)
    path = resolve(workspace, detection.clip_path) if workspace is not None else None
    if path is None:
        raise media_unavailable("clip of this detection")
    response = await file_response(
        request, path, AUDIO_WAV, missing=media_unavailable("clip of this detection")
    )
    response.headers["Content-Disposition"] = f'inline; filename="{detection_id}.wav"'
    return response
