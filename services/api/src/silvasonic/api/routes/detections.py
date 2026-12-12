"""Detections: ``GET /detections``, export, ``GET``/``PATCH /detections/{detection_id}`` and clip.

``/detections/export`` is registered before ``/detections/{detection_id}``:
the first route whose path matches answers, and ``export`` is no UUID.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from silvasonic.api.deps import (
    VARY_ON_LANGUAGE,
    MediaSession,
    Session,
    Settings,
    detection_clip_url,
)
from silvasonic.api.export import (
    CHUNK_ROWS,
    FORMATS,
    TIME_ORDER_MIN_ROWS,
    ExportFormat,
    ExportRow,
    SlotResponse,
    encode_chunks,
)
from silvasonic.api.localization import parse_accept_language, pick
from silvasonic.api.media import (
    analyzer_workspace,
    audio_extension,
    audio_media_type,
    clip_download_name,
    file_response,
    inline_disposition,
    media_unavailable,
    resolve,
)
from silvasonic.api.writes import Writers, audit, write
from silvasonic.apikit.pagination import SortOrder, count_up_to, fetch_chunks, fetch_page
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
    parse_choices,
    parse_uuids,
    split_list,
)
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
from silvasonic.core.database.models import AnalysisModel, Detection, Recording, Species
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from sqlalchemy import ColumnElement, Integer, Select, func, literal_column, select, type_coerce

router = APIRouter(tags=["Detections"])

DetectionSort = Literal["-started_at", "started_at", "-confidence"]

REVIEW_STATES = ("unreviewed", "confirmed", "rejected")

_STARTED_US = type_coerce(Detection.started_at, Integer())

#: The row's place in SQLite's table B-tree; a new row gets one above all others.
_ROWID = literal_column("detections.rowid", Integer())


def under_fence(fence: int) -> ColumnElement[bool]:
    """Detections whose ``rowid`` is at most ``fence``; ``likely()`` keeps other indexes in play."""
    rowid = _ROWID
    return func.likely(rowid <= fence)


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
            Recording.raw_path.label("recording_raw_path"),
            Recording.clock_synced,
            Species.scientific_name,
            Species.common_names,
            Species.category,
            AnalysisModel.version.label("model_version"),
        )
        .join(Recording, Recording.id == Detection.recording_id)
        .join(Species, Species.id == Detection.species_id)
        .join(AnalysisModel, AnalysisModel.id == Detection.model_id)
    )


@dataclass(frozen=True)
class DetectionFilters:
    """The filters of ``GET /detections``; its export takes the same ones.

    Every list holds the parsed values of one array parameter; an empty
    list does not filter.
    """

    from_: datetime | None = None
    to: datetime | None = None
    species: Sequence[str] = ()
    categories: Sequence[str] = ()
    analyzers: Sequence[str] = ()
    microphones: Sequence[uuid.UUID] = ()
    recording_id: uuid.UUID | None = None
    min_confidence: float | None = None
    reviews: Sequence[str] = ()

    def apply(
        self, query: Select[*tuple[Any, ...]], *, in_time_order: bool = False
    ) -> Select[*tuple[Any, ...]]:
        """Narrow ``query``, a :func:`statement` or one with its joins, to the filters.

        Args:
            query: The statement to narrow.
            in_time_order: The query reads many rows in ``started_at``
                order, chunk by chunk.  Without statistics SQLite takes a
                filter it can look up in an index (a species, its category,
                an analyzer, a microphone) for a handful of rows, reads all
                of them and sorts them, for every chunk again.  ``likely()``
                tells it such a filter keeps most rows, so it walks
                ``ix_detections_started_at`` in order and stops after one
                chunk.  Only for many matches: for a few, the filter's own
                index is the faster way, and walking time order through a
                long range to find them the slower.  A recording's
                detections are few: its filter keeps its own index.
        """

        def term(condition: ColumnElement[bool]) -> ColumnElement[bool]:
            return func.likely(condition) if in_time_order else condition

        if self.from_ is not None:
            query = query.where(Detection.started_at >= self.from_)
        if self.to is not None:
            query = query.where(Detection.started_at < self.to)
        if self.species:
            query = query.where(term(Detection.species_id.in_(self.species)))
        if self.categories:
            query = query.where(term(Species.category.in_(self.categories)))
        if self.analyzers:
            query = query.where(term(Detection.analyzer.in_(self.analyzers)))
        if self.microphones:
            query = query.where(term(Recording.microphone_id.in_(self.microphones)))
        if self.recording_id is not None:
            query = query.where(Detection.recording_id == self.recording_id)
        if self.min_confidence is not None:
            query = query.where(Detection.confidence >= self.min_confidence)
        if self.reviews:
            query = query.where(Detection.review_state.in_(self.reviews))
        return query


def detection_filters(
    from_: From = None,
    to: To = None,
    species_id: ListParam = None,
    category: ListParam = None,
    analyzer: ListParam = None,
    microphone_id: ListParam = None,
    recording_id: Annotated[uuid.UUID | None, Query()] = None,
    min_confidence: MinConfidence = None,
    review_state: ListParam = None,
) -> DetectionFilters:
    """Read the filter parameters of a detections operation.

    Raises:
        ApiError: 422 for a range that ends before it starts, a microphone
            id that is not a UUID or an unknown review state.
    """
    check_range(from_, to)
    microphones = parse_uuids("microphone_id", microphone_id)
    reviews = parse_choices("review_state", review_state, REVIEW_STATES)
    return DetectionFilters(
        from_=from_,
        to=to,
        species=split_list(species_id),
        categories=split_list(category),  # open enums: an unknown value matches nothing
        analyzers=split_list(analyzer),
        microphones=microphones,
        recording_id=recording_id,
        min_confidence=min_confidence,
        reviews=reviews,
    )


#: The filter parameters, read once per request.
Filters = Annotated[DetectionFilters, Depends(detection_filters)]

#: One language tag of the form ``Accept-Language`` names them in (``de``, ``de-AT``).
ExportLanguage = Annotated[str | None, Query(pattern=r"^[A-Za-z]{1,8}(-[A-Za-z0-9]{1,8})*$")]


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
    filters: Filters,
    sort: Annotated[DetectionSort, Query()] = "-started_at",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
    accept_language: AcceptLanguage = None,
) -> v1.Page[v1.Detection]:
    """Classification results, newest first by default."""
    languages = parse_accept_language(accept_language)
    items, next_cursor = await fetch_page(
        session,
        filters.apply(statement()),
        SORT_ORDERS[sort],
        limit=limit,
        cursor=cursor,
        key_of=lambda row: sort_key(sort, row.Detection),
        item_of=lambda row: detection_of(row, languages),
    )
    return v1.Page[v1.Detection](items=items, next_cursor=next_cursor)


@router.get("/detections/export", response_class=StreamingResponse)
async def export_detections(
    request: Request,
    session: MediaSession,
    settings: Settings,
    filters: Filters,
    format_: Annotated[ExportFormat, Query(alias="format")],
    lang: ExportLanguage = None,
    accept_language: AcceptLanguage = None,
) -> StreamingResponse:
    """Every detection the filters of ``GET /detections`` match, as one file, oldest first.

    ``lang``, one language tag, wins over ``Accept-Language``: a plain link
    cannot set the header, and the browser's is not the app's language.

    **The fence.**  In the function-scoped session, one snapshot, the route
    reads the largest ``rowid`` of ``detections`` and counts the matches at
    or below it, up to one past the limit (``API_EXPORT_MAX_ROWS``): more
    than the limit is a ``422`` before the first byte.  SQLite gives an
    inserted row a ``rowid`` above every row that exists, so every detection
    that matched when the request arrived lies under the fence and one an
    analyzer writes later does not, unless it reuses the ``rowid`` of the
    newest row, deleted meanwhile, or follows a ``VACUUM`` or a table
    rebuild.  Those only renumber downwards: they can let a new row in,
    never push an old one out.  The file then streams in keyset chunks
    under the same fence, each read in a session of its own, until the
    query runs dry (``silvasonic.api.export``): a row is missing only if it
    was deleted meanwhile.  Should more rows than the limit turn up after
    all, the transfer is aborted (:class:`TooManyRowsError`), never cut short.

    **The plan.**  The count also picks how the chunks are read: from
    ``TIME_ORDER_MIN_ROWS`` matches on in time order through
    ``ix_detections_started_at`` (:meth:`DetectionFilters.apply`), below
    that as the planner chooses, through a filter's own index if it has one.

    **One at a time.**  The route takes the station's export slot
    (:class:`~silvasonic.api.export.ExportSlot`) before the count; the
    response gives it back when the transfer ends, at the latest after
    ``API_EXPORT_DEADLINE_S``, when it aborts the transfer; a refusal, or
    any other failure before the response exists, gives it back at once.

    Raises:
        ApiError: 422 ``export_too_large`` when more detections match than
            the station exports in one file; 429 ``rate_limited`` while
            another export streams.
    """
    release = request.app.state.export_slot.take()
    try:
        limit = settings.API_EXPORT_MAX_ROWS
        newest = select(func.max(_ROWID)).select_from(Detection)
        fence = (await session.execute(newest)).scalar_one() or 0
        fenced = filters.apply(statement()).where(under_fence(fence))
        matches = await count_up_to(session, fenced, limit + 1, column=Detection.id)
        if matches > limit:
            raise ApiError(
                422,
                "export_too_large",
                f"More than {limit} detections match; narrow the time range or the filters.",
            )
        languages = parse_accept_language(lang if lang is not None else accept_language)
        file_format = FORMATS[format_]
        in_time_order = matches >= TIME_ORDER_MIN_ROWS
        chunks = fetch_chunks(
            request.app.state.sessions,
            filters.apply(statement(), in_time_order=in_time_order).where(under_fence(fence)),
            SORT_ORDERS["started_at"],
            chunk=CHUNK_ROWS,
            limit=limit,
            key_of=lambda row: sort_key("started_at", row.Detection),
            item_of=lambda row: ExportRow(detection_of(row, languages), row.category),
        )
        stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
        return SlotResponse(
            encode_chunks(chunks, file_format),
            release=release,
            deadline_s=settings.API_EXPORT_DEADLINE_S,
            media_type=file_format.media_type,
            headers={
                "Content-Disposition": (
                    f'attachment; filename="silvasonic-detections-{stamp}.{file_format.extension}"'
                ),
                "Cache-Control": "no-store",
                "Vary": "Accept-Language",
            },
        )
    except BaseException:
        # Until the response exists nothing else gives the slot back.
        release()
        raise


#: Columns of ``detections`` audited when a review changes them.
REVIEW_AUDITED = ("review_state", "corrected_species_id", "review_note")


@dataclass(frozen=True)
class StoredReview:
    """The review columns of a detection row before a patch."""

    review_state: str
    corrected_species_id: str | None
    review_note: str | None
    reviewed_at: datetime | None
    reviewed_by: uuid.UUID | None


def plan_review(
    stored: StoredReview,
    review: v1.DetectionReview,
    *,
    now: datetime,
    reviewer_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Validate a review merge patch against ``stored`` and return changed columns.

    Rules:
    - ``reviewed_at`` and ``reviewed_by`` are read-only (server-owned).
    - ``unreviewed`` clears ``corrected_species_id``, ``review_note``,
      ``reviewed_at`` and ``reviewed_by``; sending a non-null correction or
      note alongside ``unreviewed`` is refused (``422``).
    - ``confirmed`` with a ``corrected_species_id`` (sent or preserved from
      a previous correction) is refused (``422``).
    - Repeating the same state, correction and note changes nothing (keeping
      ``reviewed_at`` and ``reviewed_by`` intact).
    """
    fields = review.model_fields_set
    if "reviewed_at" in fields:
        raise invalid_parameter(
            "/review/reviewed_at",
            "not_allowed",
            "reviewed_at is set by the server and cannot be written.",
        )
    if "reviewed_by" in fields:
        raise invalid_parameter(
            "/review/reviewed_by",
            "not_allowed",
            "reviewed_by is set by the server and cannot be written.",
        )

    if review.state == "unreviewed":
        if "corrected_species_id" in fields and review.corrected_species_id is not None:
            raise invalid_parameter(
                "/review/corrected_species_id",
                "not_allowed",
                "An unreviewed detection carries no corrected species.",
            )
        if "note" in fields and review.note is not None:
            raise invalid_parameter(
                "/review/note",
                "not_allowed",
                "An unreviewed detection carries no review note.",
            )
        desired: dict[str, Any] = {
            "review_state": "unreviewed",
            "corrected_species_id": None,
            "review_note": None,
            "reviewed_at": None,
            "reviewed_by": None,
        }
    else:
        corrected = (
            review.corrected_species_id
            if "corrected_species_id" in fields
            else stored.corrected_species_id
        )
        note = review.note if "note" in fields else stored.review_note
        if review.state == "confirmed" and corrected is not None:
            raise invalid_parameter(
                "/review/corrected_species_id",
                "not_allowed",
                "A confirmed detection carries no corrected species; reject it to name "
                "another species, or pass null to clear an earlier correction.",
            )
        same_review = (
            review.state == stored.review_state
            and corrected == stored.corrected_species_id
            and note == stored.review_note
            and stored.reviewed_at is not None
        )
        if same_review:
            return {}
        desired = {
            "review_state": review.state,
            "corrected_species_id": corrected,
            "review_note": note,
            "reviewed_at": now,
            "reviewed_by": reviewer_id,
        }

    return {field: value for field, value in desired.items() if getattr(stored, field) != value}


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


@router.patch(
    "/detections/{detection_id}", response_model=v1.Detection, dependencies=[VARY_ON_LANGUAGE]
)
async def review_detection(
    detection_id: uuid.UUID,
    update: v1.DetectionUpdate,
    writers: Writers,
    accept_language: AcceptLanguage = None,
) -> v1.Detection:
    """Confirm, reject or correct a detection (RFC 7396 merge patch)."""
    now = datetime.now(UTC)
    languages = parse_accept_language(accept_language)
    async with write(writers) as writer:
        row = (await writer.execute(statement().where(Detection.id == detection_id))).first()
        if row is None:
            raise not_found("detection", detection_id)
        detection: Detection = row.Detection
        stored = StoredReview(
            review_state=detection.review_state,
            corrected_species_id=detection.corrected_species_id,
            review_note=detection.review_note,
            reviewed_at=detection.reviewed_at,
            reviewed_by=detection.reviewed_by,
        )
        changes = plan_review(stored, update.review, now=now, reviewer_id=None)
        corrected = changes.get("corrected_species_id")
        if corrected is not None and await writer.get(Species, corrected) is None:
            raise invalid_parameter(
                "/review/corrected_species_id",
                "unknown_species",
                "The station has no species with this id.",
            )
        for field, value in changes.items():
            setattr(detection, field, value)
        if changes:
            await writer.flush()
        answer = detection_of(row, languages)
    for field in sorted(REVIEW_AUDITED):
        if field in changes:
            audit(
                "detection", str(detection_id), field, getattr(stored, field), changes[field], now
            )
    return answer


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
    media_type = audio_media_type(path)
    ext = audio_extension(path)
    response = await file_response(
        request, path, media_type, missing=media_unavailable("clip of this detection")
    )
    start_ms = max(
        0, round((detection.started_at - row.recording_started_at).total_seconds() * 1000)
    )
    end_ms = max(
        start_ms, round((detection.ended_at - row.recording_started_at).total_seconds() * 1000)
    )
    response.headers["Content-Disposition"] = inline_disposition(
        clip_download_name(row.recording_raw_path, start_ms, end_ms, ext),
        fallback=f"{detection_id}{ext}",
    )
    return response
