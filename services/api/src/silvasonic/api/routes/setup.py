"""Setup: ``POST /setup`` — claim a fresh station and create its first admin (ADR-0034 §5.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, Request, Response
from silvasonic.api.audit import record_audit
from silvasonic.api.auth import (
    DEVICE_COOKIE,
    SESSION_ABSOLUTE_TTL,
    AuthWriters,
    client_ip_for_log,
    effective_session_expiry,
    request_id_of,
    set_device_cookie,
    set_session_cookie,
    trusted_client_ip,
)
from silvasonic.api.auth_crypto import (
    constant_time_equal,
    generate_device_id,
    generate_session_token,
    hash_password,
    validate_password_policy,
)
from silvasonic.api.auth_throttle import check_throttle, clear_device_throttle, record_failure
from silvasonic.api.deps import Settings
from silvasonic.api.localization import STATION_LANGUAGE
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError, invalid_parameter
from silvasonic.core.database.models.auth import AuthSession
from silvasonic.core.database.models.system import SettingsSection, User
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Setup"])

#: Pseudo-username used to throttle wrong ``setup_code`` attempts.
_SETUP_THROTTLE_KEY = "__setup__"


def _read_setup_code(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        code = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return code or None


def _user_schema(user: User) -> v1.User:
    return v1.User(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=cast(v1.Role, user.role),
        active=user.active,
        language=user.language,
        totp_enabled=user.totp_enabled,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


async def _apply_station_update(db: AsyncSession, patch: v1.StationUpdate, now: datetime) -> None:
    """Apply initial ``StationUpdate`` fields to the ``station`` settings row."""
    if patch.language is not None and patch.language != STATION_LANGUAGE:
        raise invalid_parameter(
            "/station/language",
            "not_allowed",
            f"Only {STATION_LANGUAGE!r} is supported by this station.",
        )
    row = await db.get(SettingsSection, "station")
    current: dict[str, Any] = dict(row.value) if row is not None else {}
    if not current.get("id"):
        current["id"] = str(uuid7())
    if "name" in patch.model_fields_set and patch.name is not None:
        current["name"] = patch.name
    if "location" in patch.model_fields_set:
        if patch.location is None:
            current["latitude"] = None
            current["longitude"] = None
        else:
            current["latitude"] = patch.location.latitude
            current["longitude"] = patch.location.longitude
    if "timezone" in patch.model_fields_set:
        current["timezone"] = patch.timezone

    if row is None:
        current.setdefault("name", "Silvasonic")
        current.setdefault("latitude", None)
        current.setdefault("longitude", None)
        current.setdefault("timezone", None)
        db.add(SettingsSection(section="station", value=current, updated_at=now))
    else:
        row.value = current
        row.updated_at = now


@router.post("/setup", response_model=v1.Session, status_code=201)
async def complete_setup(
    body: v1.SetupRequest,
    request: Request,
    response: Response,
    writers: AuthWriters,
    settings: Settings,
) -> v1.Session:
    """Claim a fresh station and create its first administrator (ADR-0034 §5.1)."""
    device_id = request.cookies.get(DEVICE_COOKIE)
    trusted_ip = trusted_client_ip(request, settings)
    client_ip = client_ip_for_log(request, settings)
    req_id = request_id_of(request)
    now = datetime.now(UTC)

    # Check if already claimed BEFORE anything else (always 409 setup_completed once spent)
    async with write(writers) as db:
        user_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
        if user_count > 0:
            raise ApiError(
                409,
                "setup_completed",
                "This station has already been set up.",
            )
        await check_throttle(
            db,
            _SETUP_THROTTLE_KEY,
            device_id=device_id,
            trusted_ip=trusted_ip,
            now=now,
        )

    expected_code = _read_setup_code(settings.API_SETUP_CODE_PATH)
    provided_code = body.setup_code.strip()
    if expected_code is None or not constant_time_equal(provided_code, expected_code):
        async with write(writers) as db:
            await record_failure(
                db,
                _SETUP_THROTTLE_KEY,
                device_id=device_id,
                trusted_ip=trusted_ip,
                now=now,
            )
            record_audit(
                db,
                actor_type="system",
                actor_id=None,
                actor_name=None,
                action="setup.failed",
                outcome="failed",
                client_ip=client_ip,
                request_id=req_id,
                occurred_at=now,
            )
        raise ApiError(401, "invalid_credentials", "Invalid setup code.")

    username = body.admin.username.strip()
    if not username:
        raise invalid_parameter("/admin/username", "missing", "Username must not be empty.")
    validate_password_policy(body.admin.password, username=username, pointer="/admin/password")

    password_hash = hash_password(body.admin.password)
    raw_session_token, session_hash = generate_session_token()
    new_device_id = device_id or generate_device_id()

    async with write(writers) as db:
        # Re-check atomically inside the write transaction to avoid race conditions
        user_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
        if user_count > 0:
            raise ApiError(
                409,
                "setup_completed",
                "This station has already been set up.",
            )

        await _apply_station_update(db, body.station, now)

        admin_user = User(
            id=uuid7(),
            username=username,
            password_hash=password_hash,
            active=True,
            role="admin",
            display_name=None,
            language=None,
            totp_enabled=False,
            last_login_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(admin_user)
        await db.flush()

        session_row = AuthSession(
            id=uuid7(),
            token_hash=session_hash,
            user_id=admin_user.id,
            auth_method="password",
            created_at=now,
            last_used_at=now,
            expires_at=now + SESSION_ABSOLUTE_TTL,
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip,
        )
        db.add(session_row)
        await clear_device_throttle(db, _SETUP_THROTTLE_KEY, device_id=device_id)
        record_audit(
            db,
            actor_type="user",
            actor_id=str(admin_user.id),
            actor_name=admin_user.username,
            action="setup.completed",
            target_type="user",
            target_id=str(admin_user.id),
            outcome="success",
            client_ip=client_ip,
            request_id=req_id,
            changes={"username": admin_user.username, "role": "admin"},
            occurred_at=now,
        )

    set_session_cookie(response, raw_session_token, request, settings)
    set_device_cookie(response, new_device_id, request, settings)
    return v1.Session(
        id=session_row.id,
        user=_user_schema(admin_user),
        auth_method=session_row.auth_method,
        created_at=session_row.created_at,
        last_used_at=session_row.last_used_at,
        expires_at=effective_session_expiry(session_row),
        current=True,
        client=v1.SessionClient(user_agent=session_row.user_agent, ip=session_row.client_ip),
    )
