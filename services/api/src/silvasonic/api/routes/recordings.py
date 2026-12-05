"""Recordings: ``GET /recordings``, ``GET /recordings/{recording_id}`` and its audio."""

import uuid
from collections.abc import Collection, Mapping
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import ValidationError
from silvasonic.api.deps import Session, Settings, recording_audio_url
from silvasonic.api.media import file_response, media_unavailable, resolve
from silvasonic.api.pagination import SortOrder, fetch_page
from silvasonic.api.params import DEFAULT_LIMIT, Cursor, From, Limit, To, check_range
from silvasonic.api.problems import ApiError, not_found
from silvasonic.core.database.models import Detection, Module, Recording
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.analysis import (
    ANALYZER_MODULES,
    REASON_FILE_MISSING,
)
from silvasonic.core.schemas.analysis import AnalysisState as StoredAnalysisState
from silvasonic.core.schemas.microphones import ANALYSIS_SAMPLE_RATE
from sqlalchemy import Integer, Select, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger()

router = APIRouter(tags=["Recordings"])

RecordingSort = Literal["started_at", "-started_at", "-deleted_at"]
StreamKind = Literal["processed", "raw"]

#: Media type of every recording and clip (the contract's ``Audio`` response).
AUDIO_WAV = "audio/wav"

_STARTED_US = type_coerce(Recording.started_at, Integer())
# A recording still on disk sorts after every deleted one under -deleted_at.
_DELETED_US = func.coalesce(type_coerce(Recording.deleted_at, Integer()), -1)

SORT_ORDERS: Mapping[str, SortOrder] = {
    "-started_at": SortOrder(
        "-started_at", (_STARTED_US, Recording.id), (True, True), (int, uuid.UUID)
    ),
    "started_at": SortOrder(
        "started_at", (_STARTED_US, Recording.id), (False, False), (int, uuid.UUID)
    ),
    "-deleted_at": SortOrder(
        "-deleted_at", (_DELETED_US, Recording.id), (True, True), (int, uuid.UUID)
    ),
}


def sort_key(sort: str, recording: Recording) -> tuple[int, uuid.UUID]:
    """The position of ``recording`` in the order ``sort``, for the cursor."""
    if sort == "-deleted_at":
        moment = recording.deleted_at
        return (to_epoch_us(moment) if moment is not None else -1, recording.id)
    return (to_epoch_us(recording.started_at), recording.id)


def analysis_of(
    stored: Mapping[str, Any], enabled: Collection[str], deleted: bool
) -> dict[str, v1.AnalysisState]:
    """The analysis state per enabled analyzer (``Recording.analysis``).

    *   No entry yet: ``pending`` while the audio is on disk.  A recording
        whose audio is gone is never picked up again (Worker Pull reads only
        recordings on disk), so it is ``skipped`` for ``file_missing``, as a
        worker records it when the file vanishes under it.
    *   A worker's claim (``running``, ADR-0037): ``pending`` — the contract
        has no state for "being analysed".
    *   An analyzer that is not enabled has no entry (contract).
    """
    result: dict[str, v1.AnalysisState] = {}
    for analyzer in sorted(enabled):
        entry = stored.get(analyzer)
        if entry is None:
            result[analyzer] = (
                v1.AnalysisState(state="skipped", reason=REASON_FILE_MISSING)
                if deleted
                else v1.AnalysisState(state="pending")
            )
            continue
        if isinstance(entry, Mapping) and entry.get("state") == "running":
            result[analyzer] = v1.AnalysisState(state="pending")
            continue
        try:
            state = StoredAnalysisState.model_validate(entry)
        except ValidationError as exc:
            logger.warning("api.analysis_state_unreadable", analyzer=analyzer, error=str(exc))
            continue
        result[analyzer] = v1.AnalysisState(
            state=state.state,
            reason=state.reason,
            finished_at=state.finished_at,
            detection_count=state.detection_count,
        )
    return result


def recording_of(
    recording: Recording, detection_count: int, enabled: Collection[str]
) -> v1.Recording:
    """The contract's representation of one ``recordings`` row."""
    available = recording.deleted_at is None
    raw = v1.RecordingFile(
        available=available,
        size_bytes=recording.raw_size_bytes,
        sample_rate_hz=recording.sample_rate_hz,
        audio_url=recording_audio_url(recording.id, "raw") if available else None,
    )
    processed = (
        v1.RecordingFile(
            available=available,
            size_bytes=recording.processed_size_bytes,
            sample_rate_hz=ANALYSIS_SAMPLE_RATE,
            audio_url=recording_audio_url(recording.id, "processed") if available else None,
        )
        if recording.processed_path is not None
        else None
    )
    return v1.Recording(
        id=recording.id,
        microphone_id=recording.microphone_id,
        started_at=recording.started_at,
        duration_s=recording.duration_s,
        clock_synced=recording.clock_synced,
        sample_rate_hz=recording.sample_rate_hz,
        channels=recording.channels,
        raw=raw,
        processed=processed,
        analysis=analysis_of(recording.analysis_state or {}, enabled, not available),
        detection_count=detection_count,
        uploaded_at=recording.uploaded_at,
        deleted_at=recording.deleted_at,
        deletion_reason=recording.deletion_reason,
    )


async def enabled_analyzers(session: AsyncSession) -> set[str]:
    """The analyzers whose module is switched on (ADR-0029)."""
    rows = await session.execute(
        select(Module.id).where(Module.id.in_(ANALYZER_MODULES), Module.enabled.is_(True))
    )
    return set(rows.scalars())


def _statement() -> Select[*tuple[Any, ...]]:
    detection_count = (
        select(func.count())
        .where(Detection.recording_id == Recording.id)
        .correlate(Recording)
        .scalar_subquery()
    )
    return select(Recording, detection_count.label("detection_count"))


@router.get("/recordings", response_model=v1.Page[v1.Recording])
async def list_recordings(
    session: Session,
    from_: From = None,
    to: To = None,
    microphone_id: Annotated[uuid.UUID | None, Query()] = None,
    has_detections: Annotated[bool | None, Query()] = None,
    uploaded: Annotated[bool | None, Query()] = None,
    deleted: Annotated[Literal["exclude", "only", "include"], Query()] = "exclude",
    clock_synced: Annotated[bool | None, Query()] = None,
    sort: Annotated[RecordingSort, Query()] = "-started_at",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.Recording]:
    """Recorded segments, newest first by default."""
    check_range(from_, to)
    statement = _statement()
    if microphone_id is not None:
        statement = statement.where(Recording.microphone_id == microphone_id)
    if from_ is not None:
        statement = statement.where(Recording.started_at >= from_)
    if to is not None:
        statement = statement.where(Recording.started_at < to)
    if has_detections is not None:
        exists = select(Detection.id).where(Detection.recording_id == Recording.id).exists()
        statement = statement.where(exists if has_detections else ~exists)
    if uploaded is not None:
        statement = statement.where(
            Recording.uploaded_at.is_not(None) if uploaded else Recording.uploaded_at.is_(None)
        )
    if deleted == "exclude":
        statement = statement.where(Recording.deleted_at.is_(None))
    elif deleted == "only":
        statement = statement.where(Recording.deleted_at.is_not(None))
    if clock_synced is not None:
        statement = statement.where(Recording.clock_synced.is_(clock_synced))

    enabled = await enabled_analyzers(session)
    items, next_cursor = await fetch_page(
        session,
        statement,
        SORT_ORDERS[sort],
        limit=limit,
        cursor=cursor,
        key_of=lambda row: sort_key(sort, row.Recording),
        item_of=lambda row: recording_of(row.Recording, row.detection_count, enabled),
    )
    return v1.Page[v1.Recording](items=items, next_cursor=next_cursor)


@router.get("/recordings/{recording_id}", response_model=v1.Recording)
async def get_recording(session: Session, recording_id: uuid.UUID) -> v1.Recording:
    """One recording, whether or not its audio is still on disk."""
    row = (await session.execute(_statement().where(Recording.id == recording_id))).first()
    if row is None:
        raise not_found("recording", recording_id)
    return recording_of(row.Recording, row.detection_count, await enabled_analyzers(session))


@router.api_route(
    "/recordings/{recording_id}/audio", methods=["GET", "HEAD"], response_class=Response
)
async def get_recording_audio(
    request: Request,
    session: Session,
    settings: Settings,
    recording_id: uuid.UUID,
    stream: Annotated[StreamKind, Query()] = "processed",
) -> Response:
    """The WAV file of one stream of a recording; ``Range`` requests are served.

    ``processed`` is 48 kHz for listening, ``raw`` the microphone's native
    rate.  A recording whose audio retention deleted is ``410``.
    """
    recording = await session.get(Recording, recording_id)
    if recording is None:
        raise not_found("recording", recording_id)
    if recording.deleted_at is not None:
        raise media_unavailable("audio of this recording")
    relative = recording.processed_path if stream == "processed" else recording.raw_path
    if relative is None:
        raise ApiError(
            404, "not_found", f"Recording {recording_id} has no {stream} stream; ask for raw."
        )
    path = resolve(settings.API_RECORDINGS_PATH, relative)
    if path is None:
        raise media_unavailable("audio of this recording")
    response = await file_response(
        request, path, AUDIO_WAV, missing=media_unavailable("audio of this recording")
    )
    response.headers["Content-Disposition"] = f'inline; filename="{recording_id}_{stream}.wav"'
    return response
