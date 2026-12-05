"""Sync: ``GET /sync`` and ``GET /sync/uploads``.

The upload runs in the Processor's Upload Worker (v0.6.0): it uploads the raw
stream of each recording, oldest first, writes one ``uploads`` row per
attempt and sets ``recordings.uploaded_at`` on success.  Whether it runs at
all is the ``cloud_sync`` row of ``modules``; where it uploads to is the
``sync`` settings section.

Whether an archive exists at all is ``target_state``: ``off`` (module off),
``no_target`` (on, but no ``remote_type``) or ``set``.  Only an archive owes
anything, so the count of waiting recordings is ``None`` unless it is
``set`` — "no archive" never reads as "everything waiting".  An attempt that
never reached the target carries ``"kind": "connection"`` in its JSON
``error_message``; the newest of them is ``last_connection_error_at``, so an
unreachable target shows as that being newer than ``last_success_at``.

The state is read from those rows, and from the Upload Worker's health in
the Processor's heartbeat:

*   ``disabled`` — the module is switched off.
*   ``unconfigured`` — on, but no remote target is set.
*   ``failing`` — the latest attempt failed, or the Upload Worker reports
    itself unhealthy (no target, no encryption key, a crash).
*   ``idle`` — nothing waits.
*   ``waiting_for_window`` — recordings wait, and now is outside the daily
    upload window (UTC, as the Upload Worker reads it).
*   ``uploading`` — recordings wait, and the Upload Worker works through them.

The target is shown without anything secret: user names and passwords are
stored encrypted (``enc:``) and stay so; only an allow-list of plain options
is passed on.
"""

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, time
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import ValidationError
from silvasonic.api.deps import LiveStatus, Session
from silvasonic.api.heartbeats import Heartbeats, components_of
from silvasonic.api.pagination import SortOrder, fetch_page
from silvasonic.api.params import DEFAULT_LIMIT, Cursor, From, Limit, To, check_range
from silvasonic.core.database.models import Module, Recording, SettingsSection, Upload
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.cloud_sync import CONNECTION_ERROR_KIND
from silvasonic.core.schemas.settings import SyncSettings, TimeWindow
from sqlalchemy import Integer, case, func, or_, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Sync"])

#: The module that switches the upload on and off (ADR-0029).
SYNC_MODULE = "cloud_sync"

#: Prefix of a value Fernet-encrypted at rest (``silvasonic.core.crypto``).
ENCRYPTED_PREFIX = "enc:"

#: Keys of ``remote_config`` that hold a secret.
SECRET_KEYS = ("pass", "secret_access_key", "token", "client_secret", "key_file")

#: Keys of ``remote_config`` that may be shown as ``options``.
OPTION_KEYS = ("vendor", "region", "acl", "provider")

#: Keys of ``remote_config`` that name the server, by preference.
URL_KEYS = ("url", "endpoint", "host")

_ATTEMPTED_US = type_coerce(Upload.attempted_at, Integer())

#: The ``kind`` of a failed attempt, read only from a valid JSON ``error_message``.
_ERROR_KIND = case(
    (
        func.json_valid(Upload.error_message) == 1,
        func.json_extract(Upload.error_message, "$.kind"),
    )
)

NEWEST_FIRST = SortOrder(
    "-attempted_at", (_ATTEMPTED_US, Upload.id), (True, True), (int, uuid.UUID)
)


def _plain(value: object) -> str | None:
    """A configuration value that may be shown: a text that is not encrypted."""
    if isinstance(value, str) and value and not value.startswith(ENCRYPTED_PREFIX):
        return value
    return None


def error_text(stored: str | None) -> str | None:
    """The error of an attempt as text.

    The Upload Worker stores a JSON object (``error``, ``duration_s``, and
    ``kind`` for a connection error); its ``error`` is the text.  Anything
    else is passed on as it is.
    """
    if stored is None:
        return None
    try:
        meta = json.loads(stored)
    except ValueError:
        return stored
    if isinstance(meta, dict):
        error = meta.get("error")
        return error if isinstance(error, str) and error else None
    return stored


def target_of(settings: SyncSettings) -> v1.SyncTarget | None:
    """The remote target without its secret, or ``None`` if none is set."""
    if not settings.remote_type:
        return None
    config: Mapping[str, Any] = settings.remote_config
    url = next((text for key in URL_KEYS if (text := _plain(config.get(key)))), None)
    options = {key: text for key in OPTION_KEYS if (text := _plain(config.get(key)))}
    return v1.SyncTarget(
        type=settings.remote_type,
        url=url,
        path=None,
        username=_plain(config.get("user")),
        has_secret=any(config.get(key) for key in SECRET_KEYS),
        options=options,
    )


def within_window(window: TimeWindow | None, now: datetime) -> bool:
    """Whether ``now`` lies in the daily upload window (UTC); ``None`` is always.

    A window may cross midnight (``22:00`` to ``06:00``); one whose start equals
    its end is empty, as the Upload Worker reads it.
    """
    if window is None:
        return True
    start, end = time.fromisoformat(window.start), time.fromisoformat(window.end)
    current = now.astimezone(UTC).time()
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def worker_problem(heartbeats: Heartbeats) -> str | None:
    """What the Upload Worker reports as wrong in the Processor's heartbeat."""
    for beat in heartbeats.of_service("processor"):
        worker = components_of(beat).get("upload_worker")
        if worker is not None and worker.get("healthy") is False:
            return str(worker.get("details") or "unhealthy")
    return None


async def sync_settings(session: AsyncSession) -> SyncSettings:
    """The ``sync`` settings section; defaults if it is missing or unreadable."""
    row = await session.get(SettingsSection, "sync")
    if row is None:
        return SyncSettings()
    try:
        return SyncSettings.model_validate(row.value)
    except ValidationError:
        return SyncSettings()


async def failing_since(session: AsyncSession) -> datetime | None:
    """The first upload that failed after the last successful one, if any."""
    last_success = select(func.max(_ATTEMPTED_US)).where(Upload.success.is_(True)).scalar_subquery()
    first = (
        await session.execute(
            select(func.min(_ATTEMPTED_US)).where(
                Upload.success.is_(False),
                or_(last_success.is_(None), last_success < _ATTEMPTED_US),
            )
        )
    ).scalar_one()
    return from_epoch_us(int(first)) if first is not None else None


async def sync_status(session: AsyncSession, heartbeats: Heartbeats) -> v1.SyncStatus:
    """The upload state, queue and target."""
    module = await session.get(Module, SYNC_MODULE)
    enabled = module is not None and module.enabled
    settings = await sync_settings(session)
    target = target_of(settings)
    configured = target is not None and bool(settings.remote_config)
    target_state: v1.SyncTargetState = (
        "off" if not enabled else "set" if settings.remote_type else "no_target"
    )

    # Only an archive owes anything: without one, no recording waits.
    pending_count: int | None = None
    pending_bytes: int | None = None
    if target_state == "set":
        count, size = (
            await session.execute(
                select(func.count(), func.coalesce(func.sum(Recording.raw_size_bytes), 0)).where(
                    Recording.uploaded_at.is_(None), Recording.deleted_at.is_(None)
                )
            )
        ).one()
        pending_count, pending_bytes = int(count), int(size)
    last_success = (
        await session.execute(select(func.max(_ATTEMPTED_US)).where(Upload.success.is_(True)))
    ).scalar_one()
    last_connection_error = (
        await session.execute(
            select(func.max(_ATTEMPTED_US)).where(
                Upload.success.is_(False), _ERROR_KIND == CONNECTION_ERROR_KIND
            )
        )
    ).scalar_one()
    last_failure = (
        await session.execute(
            select(Upload).where(Upload.success.is_(False)).order_by(_ATTEMPTED_US.desc()).limit(1)
        )
    ).scalar_one_or_none()

    failing_since_success = last_failure is not None and (
        last_success is None or to_epoch_us(last_failure.attempted_at) > last_success
    )
    state: v1.SyncState
    if not enabled:
        state = "disabled"
    elif not configured:
        state = "unconfigured"
    elif failing_since_success or worker_problem(heartbeats) is not None:
        state = "failing"
    elif pending_count == 0:
        state = "idle"
    elif not within_window(settings.window, datetime.now(UTC)):
        state = "waiting_for_window"
    else:
        state = "uploading"

    return v1.SyncStatus(
        enabled=enabled,
        configured=configured,
        target_state=target_state,
        state=state,
        pending_count=pending_count,
        pending_bytes=pending_bytes,
        last_success_at=from_epoch_us(last_success) if last_success is not None else None,
        last_connection_error_at=(
            from_epoch_us(last_connection_error) if last_connection_error is not None else None
        ),
        last_error=(
            v1.SyncError(
                time=last_failure.attempted_at,
                message=error_text(last_failure.error_message) or "upload failed",
            )
            if last_failure is not None
            else None
        ),
        target=target,
    )


def upload_of(upload: Upload) -> v1.Upload:
    """The contract's representation of one ``uploads`` row."""
    return v1.Upload(
        id=upload.id,
        recording_id=upload.recording_id,
        attempted_at=upload.attempted_at,
        remote_path=upload.remote_path,
        size_bytes=upload.size_bytes,
        success=upload.success,
        error_message=error_text(upload.error_message),
    )


@router.get("/sync", response_model=v1.SyncStatus)
async def get_sync_status(session: Session, heartbeats: LiveStatus) -> v1.SyncStatus:
    """Upload state, queue and target."""
    return await sync_status(session, heartbeats)


@router.get("/sync/uploads", response_model=v1.Page[v1.Upload])
async def list_uploads(
    session: Session,
    success: Annotated[bool | None, Query()] = None,
    recording_id: Annotated[uuid.UUID | None, Query()] = None,
    from_: From = None,
    to: To = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.Upload]:
    """Every upload attempt, newest first."""
    check_range(from_, to)
    statement = select(Upload)
    if success is not None:
        statement = statement.where(Upload.success.is_(success))
    if recording_id is not None:
        statement = statement.where(Upload.recording_id == recording_id)
    if from_ is not None:
        statement = statement.where(Upload.attempted_at >= from_)
    if to is not None:
        statement = statement.where(Upload.attempted_at < to)
    items, next_cursor = await fetch_page(
        session,
        statement,
        NEWEST_FIRST,
        limit=limit,
        cursor=cursor,
        key_of=lambda row: (to_epoch_us(row.Upload.attempted_at), row.Upload.id),
        item_of=lambda row: upload_of(row.Upload),
    )
    return v1.Page[v1.Upload](items=items, next_cursor=next_cursor)
