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
*   ``failing`` — the ``sync`` section is one the model refuses, so the
    Upload Worker uploads nothing (``config_invalid``); or the latest attempt
    failed, or the Upload Worker reports itself unhealthy (no target, no
    encryption key, a crash).
*   ``unconfigured`` — on, but no remote target is set.
*   ``idle`` — nothing waits.
*   ``waiting_for_window`` — recordings wait, and now is outside the daily
    upload window, on the wall clock of ``station.timezone`` (UTC while none
    is set), as the Upload Worker reads it.
*   ``uploading`` — recordings wait, and the Upload Worker works through them.

``archive`` is the archive's budget (ADR-0040 §2.4), read from
``sync.archive`` and the bytes uploaded in its period by the rules of
:mod:`silvasonic.core.archive`, which the Upload Worker paces itself by.  It
is there whether or not an archive exists: ``phase: none`` means no budget,
"no archive" is ``target_state``.  The budget only reports; it holds nothing
back.

The target is shown without anything secret: user names and passwords are
stored encrypted (``enc:``) and stay so; only an allow-list of plain options
is passed on.
"""

import asyncio
import configparser
import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import ValidationError
from silvasonic.api.audit import record_audit
from silvasonic.api.auth import (
    RequireAdmin,
    client_ip_for_log,
    request_id_of,
    require_role,
)
from silvasonic.api.deps import EventFeed, LiveStatus, Session, Settings
from silvasonic.api.heartbeats import Heartbeats, components_of
from silvasonic.api.redaction import is_encrypted, is_secret_key
from silvasonic.api.station_settings import station_timezone
from silvasonic.api.writes import Writers, audit, write
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, From, Limit, To, check_range
from silvasonic.apikit.problems import ApiError, invalid_parameter, not_found
from silvasonic.core.archive import (
    archived_bytes,
    budget_state,
    period_bounds,
    station_zone,
    within_window,
)
from silvasonic.core.crypto import decrypt_value, encrypt_value, load_encryption_key
from silvasonic.core.database.models import Module, Recording, SettingsSection, Upload
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas import api as v1
from silvasonic.core.schemas.cloud_sync import (
    CONNECTION_ERROR_KIND,
    TARGET_FAILING_KIND,
    TARGET_FULL_KIND,
)
from silvasonic.core.schemas.settings import ArchiveSettings, SyncSettings
from sqlalchemy import Integer, case, func, or_, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Sync"], dependencies=[Depends(require_role("viewer"))])

#: The module that switches the upload on and off (ADR-0029).
SYNC_MODULE = "cloud_sync"

#: Keys of ``remote_config`` that may be shown as ``options``.
OPTION_KEYS = ("vendor", "region", "acl", "provider")

#: Keys of ``remote_config`` that name the server, by preference.
URL_KEYS = ("url", "endpoint", "host")

#: Prefix of the Upload Worker's health details when a batch ended early;
#: the rest is the reason (``connection_error``, ``target_full``,
#: ``target_failing``).
WORKER_ERROR_PREFIX = "error: "

#: ``sync.failing``'s ``reason`` for the ``kind`` of a failed upload.
#: ``target_failing`` is the streak of refusals that ended a batch, which the
#: Upload Worker marks afterwards (ADR-0040 §2.4.1).
REASON_OF_KIND: Mapping[str, str] = {
    CONNECTION_ERROR_KIND: "connection_error",
    TARGET_FULL_KIND: "target_full",
    TARGET_FAILING_KIND: "target_failing",
}

#: ``sync.failing``'s ``reason`` for a failed upload of no known kind: a
#: missing file, a checksum mismatch, a refusal of that one file.
UPLOAD_FAILED_REASON = "upload_failed"

#: ``sync.failing``'s ``reason`` when the ``sync`` section is one the model
#: refuses: the Upload Worker uploads nothing until it is corrected.
CONFIG_INVALID_REASON = "config_invalid"

#: Keys of the ``sync`` section a refused one still shows: where it uploads to.
TARGET_KEYS = ("remote_type", "remote_name", "remote_config")

#: ``sync.failing``'s ``reason`` when the Upload Worker reports a problem
#: other than an ended batch (a crash, a missing encryption key).
WORKER_FAILED_REASON = "worker_failed"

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
    if isinstance(value, str) and value and not is_encrypted(value):
        return value
    return None


def without_userinfo(address: str) -> str:
    """``address`` with the user information of its authority masked: ``scheme://***@host``.

    A target URL may carry its user and password (``https://user:pass@host``);
    ``host`` may carry a user (``user@nas``).  Only what follows the last ``@``
    of the authority is shown, as the log lines mask it.
    """
    scheme, separator, rest = address.partition("://")
    if not separator:
        scheme, rest = "", address
    ends = [index for index in (rest.find(mark) for mark in "/?#") if index >= 0]
    at = rest.rfind("@", 0, min(ends, default=len(rest)))
    if at < 0:
        return address
    return f"{scheme}{separator}***@{rest[at + 1 :]}"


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
    if url is not None:
        url = without_userinfo(url)
    options = {key: text for key in OPTION_KEYS if (text := _plain(config.get(key)))}
    return v1.SyncTarget(
        type=settings.remote_type,
        url=url,
        path=_plain(config.get("path")),
        username=_plain(config.get("user")),
        has_secret=any(value for key, value in config.items() if is_secret_key(str(key))),
        options=options,
    )


def worker_problem(heartbeats: Heartbeats) -> str | None:
    """What the Upload Worker reports as wrong in the Processor's heartbeat."""
    for beat in heartbeats.of_service("processor"):
        worker = components_of(beat).get("upload_worker")
        if worker is not None and worker.get("healthy") is False:
            return str(worker.get("details") or "unhealthy")
    return None


def error_kind(stored: str | None) -> str | None:
    """The ``kind`` of a failed attempt's JSON ``error_message``, if it has one."""
    if stored is None:
        return None
    try:
        meta = json.loads(stored)
    except ValueError:
        return None
    kind = meta.get("kind") if isinstance(meta, dict) else None
    return kind if isinstance(kind, str) else None


def failing_reason(problem: str | None, last_failure_kind: str | None) -> str:
    """Why the upload fails (``sync.failing``'s ``params.reason``, an open enum).

    The Upload Worker's own word comes first: the reason it ended its last
    batch with, ``config_invalid`` for a ``sync`` section it refuses, or
    ``worker_failed`` for any other problem it reports.
    Otherwise the ``kind`` of the newest failed upload: ``connection_error``,
    ``target_full``, ``target_failing`` for a streak of refusals, and
    ``upload_failed`` for a failure of no known kind.
    """
    if problem is not None:
        if problem.startswith(WORKER_ERROR_PREFIX):
            return problem.removeprefix(WORKER_ERROR_PREFIX).strip() or WORKER_FAILED_REASON
        return WORKER_FAILED_REASON
    return REASON_OF_KIND.get(last_failure_kind or "", UPLOAD_FAILED_REASON)


def target_only(value: object) -> SyncSettings:
    """What a refused ``sync`` section still says: its target, nothing else.

    The rest stays at the model's defaults for display only; nothing acts on
    it, since the Upload Worker uploads nothing while the section is refused.
    """
    if not isinstance(value, Mapping):
        return SyncSettings()
    target = {key: value[key] for key in TARGET_KEYS if key in value}
    try:
        return SyncSettings.model_validate(target)
    except ValidationError:
        remote_type = value.get("remote_type")
        return SyncSettings(remote_type=remote_type if isinstance(remote_type, str) else None)


async def sync_section(session: AsyncSession) -> tuple[SyncSettings, bool]:
    """The ``sync`` section as the Upload Worker reads it, and whether it is refused.

    The worker's rule: one field the model refuses refuses the section, and
    no default stands in for it (a broken window is not "always", a broken
    budget not "no budget").  A refused section keeps its target
    (:func:`target_only`), so ``target_state`` stays ``set`` and the stop is
    reported as ``failing`` with ``config_invalid``.  A missing row is the
    defaults, not refused.
    """
    row = await session.get(SettingsSection, "sync")
    if row is None:
        return SyncSettings(), False
    try:
        return SyncSettings.model_validate(row.value), False
    except ValidationError:
        return target_only(row.value), True


async def sync_settings(session: AsyncSession) -> SyncSettings:
    """The ``sync`` settings (see :func:`sync_section`); a refused one shows its target only."""
    settings, _ = await sync_section(session)
    return settings


async def station_window_zone(session: AsyncSession) -> tzinfo:
    """The time zone of the upload window: the one of local days and hours."""
    zone, _ = station_zone(await station_timezone(session))
    return zone


def target_state_of(enabled: bool, settings: SyncSettings) -> v1.SyncTargetState:
    """Whether an archive exists: ``off``, ``no_target`` or ``set``."""
    if not enabled:
        return "off"
    return "set" if settings.remote_type else "no_target"


async def module_enabled(session: AsyncSession) -> bool:
    """Whether the ``cloud_sync`` module is switched on."""
    module = await session.get(Module, SYNC_MODULE)
    return module is not None and module.enabled


async def target_state(session: AsyncSession) -> v1.SyncTargetState:
    """Whether an archive exists, read from the module and the ``sync`` section."""
    return target_state_of(await module_enabled(session), await sync_settings(session))


async def archive_of(
    session: AsyncSession, archive: ArchiveSettings, now: datetime
) -> v1.SyncArchive:
    """The archive's budget now: phase, bytes used in the period and the pace."""
    bounds = period_bounds(archive)
    used = await archived_bytes(session, *bounds) if bounds is not None else 0
    state = budget_state(archive, used, now)
    return v1.SyncArchive(
        phase=state.phase.value,
        budget_bytes=state.budget_bytes,
        used_bytes=state.used_bytes,
        allowance_bytes=state.allowance_bytes,
        budget_start=archive.budget_start,
        budget_end=archive.budget_end,
        exhausted_on=state.exhausted_on,
    )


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


async def last_failure_kind(session: AsyncSession) -> str | None:
    """The ``kind`` of the newest failed upload, if any."""
    stored = (
        await session.execute(
            select(Upload.error_message)
            .where(Upload.success.is_(False))
            .order_by(_ATTEMPTED_US.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return error_kind(stored)


async def sync_failing_reason(session: AsyncSession, heartbeats: Heartbeats) -> str:
    """Why the upload fails, for ``sync.failing`` (see :func:`failing_reason`)."""
    if (await sync_section(session))[1]:
        # The section speaks for itself: before the worker says so, and over
        # an older word of its still in the heartbeat.
        return CONFIG_INVALID_REASON
    problem = worker_problem(heartbeats)
    return failing_reason(problem, None if problem else await last_failure_kind(session))


async def sync_status(session: AsyncSession, heartbeats: Heartbeats) -> v1.SyncStatus:
    """The upload state, queue, target and budget."""
    now = datetime.now(UTC)
    enabled = await module_enabled(session)
    settings, invalid = await sync_section(session)
    target = target_of(settings)
    configured = target is not None and bool(settings.remote_config)
    archive_state = target_state_of(enabled, settings)

    # Only an archive owes anything: without one, no recording waits.
    pending_count: int | None = None
    pending_bytes: int | None = None
    if archive_state == "set":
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
    elif invalid:
        state = "failing"
    elif not configured:
        state = "unconfigured"
    elif failing_since_success or worker_problem(heartbeats) is not None:
        state = "failing"
    elif pending_count == 0:
        state = "idle"
    elif not within_window(settings.window, await station_window_zone(session), now):
        state = "waiting_for_window"
    else:
        state = "uploading"

    return v1.SyncStatus(
        enabled=enabled,
        configured=configured,
        target_state=archive_state,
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
        archive=await archive_of(session, settings.archive, now),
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
    """Upload state, queue, target and budget."""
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


# --- Remote target management (/sync/target) ---------------------------------

#: Primary URL key in ``remote_config`` for each backend type.
_URL_KEY_FOR_TYPE: Mapping[str, str] = {
    "s3": "endpoint",
    "sftp": "host",
    "webdav": "url",
}

#: Primary secret key in ``remote_config`` for each backend type.
_SECRET_KEY_FOR_TYPE: Mapping[str, str] = {
    "s3": "secret_access_key",
    "drive": "token",
    "webdav": "pass",
    "sftp": "pass",
}

#: Maximum seconds a ``POST /sync/target/test`` probe may run.
SYNC_TEST_TIMEOUT_S = 15.0


def _validate_target_input(body: v1.SyncTargetInput) -> str:
    """Validate ``SyncTargetInput`` and return the normalized backend type."""
    target_type = body.type.strip().lower()
    if not target_type:
        raise invalid_parameter("/type", "missing", "Sync target type must not be empty.")
    for key, value in body.options.items():
        if is_secret_key(key):
            raise invalid_parameter(
                f"/options/{key}",
                "secret_in_options",
                "Credentials must be supplied in 'secret', not in 'options'.",
            )
        if is_encrypted(value):
            raise invalid_parameter(
                f"/options/{key}",
                "invalid_value",
                "Option values must not use the internal encryption prefix.",
            )
    return target_type


def _build_remote_config(
    target_type: str,
    body: v1.SyncTargetInput,
    existing_config: Mapping[str, Any],
    *,
    encrypt_secret: bool,
) -> dict[str, Any]:
    """Build ``remote_config`` from *body*, preserving or encrypting the secret."""
    config: dict[str, Any] = {}
    url_key = _URL_KEY_FOR_TYPE.get(target_type, "url")
    secret_key = _SECRET_KEY_FOR_TYPE.get(target_type, "pass")

    if body.url is not None and body.url.strip():
        config[url_key] = body.url.strip()
    if body.path is not None and body.path.strip():
        config["path"] = body.path.strip()
    if body.username is not None and body.username.strip():
        username = body.username.strip()
        config["user"] = username
        if target_type == "s3":
            config["access_key_id"] = username
    for key, value in body.options.items():
        config[key] = value

    if body.secret is not None and body.secret != "":
        if encrypt_secret:
            try:
                key = load_encryption_key()
            except RuntimeError as exc:
                raise ApiError(
                    503,
                    "encryption_key_missing",
                    "SILVASONIC_ENCRYPTION_KEY is not configured; cannot store sync credentials.",
                ) from exc
            config[secret_key] = encrypt_value(body.secret, key)
        else:
            config[secret_key] = body.secret
    else:
        for existing_key, existing_value in existing_config.items():
            if is_secret_key(str(existing_key)) and existing_value:
                config[secret_key] = existing_value
                break

    return config


async def probe_sync_target(
    remote_type: str,
    remote_config: Mapping[str, Any],
    *,
    timeout_s: float = SYNC_TEST_TIMEOUT_S,
) -> v1.SyncTestResult:
    """Verify that *remote_type* / *remote_config* is reachable via ``rclone``.

    Writes a temporary ``rclone.conf`` (mode ``0600``) that is deleted on return.
    Never echoes credentials in ``message``.
    """
    started = time.monotonic()
    rclone_bin = shutil.which("rclone")
    if rclone_bin is None:
        return v1.SyncTestResult(
            ok=False,
            duration_ms=int((time.monotonic() - started) * 1000),
            message="rclone is not installed in the API container.",
        )

    decrypted: dict[str, str] = {"type": remote_type}
    remote_path = ""
    key: bytes | None = None
    for cfg_key, cfg_val in remote_config.items():
        if cfg_val is None:
            continue
        text = str(cfg_val)
        if cfg_key == "path":
            remote_path = text.lstrip("/")
            continue
        if is_encrypted(text):
            if key is None:
                try:
                    key = load_encryption_key()
                except RuntimeError:
                    return v1.SyncTestResult(
                        ok=False,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        message="SILVASONIC_ENCRYPTION_KEY is not configured.",
                    )
            try:
                text = decrypt_value(text, key)
            except Exception:
                return v1.SyncTestResult(
                    ok=False,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    message="Stored sync credentials could not be decrypted.",
                )
        decrypted[str(cfg_key)] = text

    with tempfile.TemporaryDirectory(prefix="silvasonic-sync-test-") as tmpdir:
        conf_path = Path(tmpdir) / "rclone.conf"
        parser = configparser.RawConfigParser()
        parser["silvasonic-test"] = decrypted
        fd = os.open(conf_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            parser.write(handle)

        target_spec = f"silvasonic-test:{remote_path}"
        proc = await asyncio.create_subprocess_exec(
            rclone_bin,
            "lsd",
            target_spec,
            "--config",
            str(conf_path),
            "--contimeout",
            "5s",
            "--timeout",
            "10s",
            "--retries",
            "1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.communicate()
            return v1.SyncTestResult(
                ok=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                message="Sync target connection timed out.",
            )

    duration_ms = int((time.monotonic() - started) * 1000)
    if proc.returncode == 0:
        return v1.SyncTestResult(ok=True, duration_ms=duration_ms, message="Target is reachable.")
    first_line = (
        stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()[:1]
        or ["Target check failed."]
    )[0]
    return v1.SyncTestResult(
        ok=False,
        duration_ms=duration_ms,
        message=without_userinfo(first_line)[:200],
    )


@router.get("/sync/target", response_model=v1.SyncTarget)
async def get_sync_target(
    _principal: RequireAdmin,
    session: Session,
) -> v1.SyncTarget:
    """Return the configured remote sync target without its secret."""
    target = target_of(await sync_settings(session))
    if target is None:
        raise not_found("sync_target", "target")
    return target


@router.put("/sync/target", response_model=v1.SyncTarget)
async def replace_sync_target(
    body: v1.SyncTargetInput,
    principal: RequireAdmin,
    request: Request,
    writers: Writers,
    settings: Settings,
    event_hub: EventFeed,
) -> v1.SyncTarget:
    """Configure or replace the remote sync target; omit ``secret`` to keep the stored one."""
    target_type = _validate_target_input(body)
    now = datetime.now(UTC)

    async with write(writers) as db:
        row = await db.get(SettingsSection, "sync")
        existing_value: dict[str, Any] = (
            dict(row.value) if row is not None and isinstance(row.value, Mapping) else {}
        )
        existing_remote = existing_value.get("remote_config")
        existing_config: Mapping[str, Any] = (
            existing_remote if isinstance(existing_remote, Mapping) else {}
        )
        old_type = existing_value.get("remote_type")

        new_config = _build_remote_config(target_type, body, existing_config, encrypt_secret=True)
        existing_value["remote_type"] = target_type
        existing_value.setdefault("remote_name", "silvasonic-remote")
        existing_value["remote_config"] = new_config

        if row is None:
            db.add(SettingsSection(section="sync", value=existing_value, updated_at=now))
        else:
            row.value = existing_value
            row.updated_at = now

        result = target_of(target_only(existing_value))
        assert result is not None  # target_type is guaranteed non-empty

        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="sync.target.updated",
            target_type="sync_target",
            target_id="sync",
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={
                "type": target_type,
                "url": result.url,
                "path": result.path,
                "has_secret": result.has_secret,
                "credentials_updated": bool(body.secret),
            },
            occurred_at=now,
        )

    audit("sync_target", "sync", "remote_type", old_type, target_type, now)
    event_hub.publish(
        "sync.target_updated",
        subject=v1.ResourceRef(type="sync_target", id="sync"),
        data={"type": target_type, "has_secret": result.has_secret},
        time=now,
    )
    return result


@router.delete("/sync/target", status_code=204)
async def delete_sync_target(
    principal: RequireAdmin,
    request: Request,
    writers: Writers,
    settings: Settings,
    event_hub: EventFeed,
) -> None:
    """Remove the configured remote sync target and its encrypted secret."""
    now = datetime.now(UTC)

    async with write(writers) as db:
        row = await db.get(SettingsSection, "sync")
        old_type: object = None
        if row is not None and isinstance(row.value, Mapping):
            updated = dict(row.value)
            old_type = updated.get("remote_type")
            updated["remote_type"] = None
            updated["remote_config"] = {}
            row.value = updated
            row.updated_at = now

        record_audit(
            db,
            actor_type=principal.actor_type,
            actor_id=principal.actor_id,
            actor_name=principal.actor_name,
            action="sync.target.deleted",
            target_type="sync_target",
            target_id="sync",
            outcome="success",
            client_ip=client_ip_for_log(request, settings),
            request_id=request_id_of(request),
            changes={"previous_type": old_type},
            occurred_at=now,
        )

    audit("sync_target", "sync", "remote_type", old_type, None, now)
    event_hub.publish(
        "sync.target_deleted",
        subject=v1.ResourceRef(type="sync_target", id="sync"),
        data={"previous_type": old_type},
        time=now,
    )


@router.post("/sync/target/test", response_model=v1.SyncTestResult)
async def test_sync_target(
    principal: RequireAdmin,
    request: Request,
    session: Session,
    settings: Settings,
    body: Annotated[v1.SyncTargetInput | None, Body()] = None,
) -> v1.SyncTestResult:
    """Test reachability of the supplied or stored remote target without changing state."""
    stored = await sync_settings(session)
    if body is None:
        if not stored.remote_type:
            return v1.SyncTestResult(
                ok=False,
                duration_ms=0,
                message="No sync target is configured.",
            )
        remote_type = stored.remote_type
        remote_config: Mapping[str, Any] = stored.remote_config
    else:
        remote_type = _validate_target_input(body)
        remote_config = _build_remote_config(
            remote_type, body, stored.remote_config, encrypt_secret=False
        )

    result = await probe_sync_target(remote_type, remote_config)

    auth_writers = request.app.state.auth_writers
    if auth_writers is not None:
        async with write(auth_writers) as db:
            record_audit(
                db,
                actor_type=principal.actor_type,
                actor_id=principal.actor_id,
                actor_name=principal.actor_name,
                action="sync.target.tested",
                target_type="sync_target",
                target_id="sync",
                outcome="success" if result.ok else "failure",
                client_ip=client_ip_for_log(request, settings),
                request_id=request_id_of(request),
                changes={"type": remote_type, "ok": result.ok},
            )

    return result
