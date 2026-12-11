"""First-time station setup route: ``POST /api/v1/setup`` (ADR-0034 §5.1).

Claims an unprovisioned station, creates its first administrator and initial
browser session, issues a server-verified ``silvasonic_device`` cookie, and
clears setup throttling.  Enforces CSRF (L-5) before throttling, throttles
under ``__setup__`` (20/IP, 30 global, no device exemption) before checking
the setup code or running Argon2id, and bounds failed-auth ``audit_log`` rows
through the shared 20/min global cap.
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, Request, Response
from silvasonic.api.auth.deps import require_csrf
from silvasonic.api.auth.middleware import (
    client_ip_from_request,
    is_https_request,
    set_device_cookie,
    set_session_cookie,
)
from silvasonic.api.auth.setup import (
    SetupCodeState,
    claim_station,
    get_setup_status,
    is_setup_required,
    verify_setup_code,
)
from silvasonic.api.auth.throttle import (
    acquire_setup_throttle,
    clear_setup_throttle,
    issue_trusted_device,
    rollback_unjudged_throttle_lease,
)
from silvasonic.api.deps import Settings
from silvasonic.api.routes.auth import (
    current_utc_time,
    record_failed_auth_audit,
    request_id_from_request,
    session_to_schema,
    user_agent_from_request,
)
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.schema import SchemaVersionError
from silvasonic.core.schemas import api as v1
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger()

router = APIRouter(tags=["Setup"])

#: Operational ``audit_log`` actions written by ``POST /setup``.
SETUP_OPERATIONAL_AUDIT_ACTIONS: frozenset[str] = frozenset({"setup.completed"})

#: Refusal / failed ``audit_log`` actions written by ``POST /setup`` (M-6).
SETUP_REFUSAL_AUDIT_ACTIONS: frozenset[str] = frozenset({"auth.setup_failed", "setup.failed"})


@router.post(
    "/setup",
    status_code=201,
    response_model=v1.Session,
    dependencies=[Depends(require_csrf)],
)
async def complete_setup(
    body: v1.SetupRequest,
    request: Request,
    response: Response,
    settings: Settings,
) -> v1.Session:
    """Claim an unprovisioned station and create its first administrator."""
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    auth_writers: async_sessionmaker[AsyncSession] = request.app.state.auth_writers
    client_ip = client_ip_from_request(request)
    user_agent = user_agent_from_request(request)
    request_id = request_id_from_request(request)
    now = current_utc_time(request)

    # Read-only pre-check before touching auth_throttle: keeps anonymous floods
    # on a claimed station (409) or one without a usable setup code file (503)
    # completely write-free while throttling still runs before comparing codes.
    async with sessions() as read_db:
        setup_status = await get_setup_status(read_db, settings.API_SETUP_CODE_PATH)
    if not setup_status.setup_required:
        raise ApiError(409, "setup_completed", "This station has already been set up.")
    if setup_status.code_state is not SetupCodeState.READY:
        raise ApiError(
            503,
            "setup_code_unavailable",
            setup_status.detail
            or f"Station setup code is unavailable ({setup_status.code_state.value}).",
        )

    try:
        lease = await acquire_setup_throttle(
            auth_writers,
            client_ip=client_ip,
            now=now,
        )
    except ApiError as exc:
        if exc.status == 429:
            await record_failed_auth_audit(
                request,
                actor_type="system",
                actor_id=None,
                actor_name=None,
                action="auth.setup_failed",
                client_ip=client_ip,
                request_id=request_id,
                changes={"reason": "rate_limited"},
                now=now,
            )
        raise

    try:
        async with sessions() as read_db:
            if not await is_setup_required(read_db):
                raise ApiError(409, "setup_completed", "This station has already been set up.")
            code_ok = await verify_setup_code(
                read_db,
                body.setup_code,
                settings.API_SETUP_CODE_PATH,
            )
    except ApiError as exc:
        if exc.status in (409, 503):
            await rollback_unjudged_throttle_lease(auth_writers, lease, now=now)
        raise

    if not code_ok:
        await record_failed_auth_audit(
            request,
            actor_type="system",
            actor_id=None,
            actor_name=None,
            action="auth.setup_failed",
            client_ip=client_ip,
            request_id=request_id,
            changes={"reason": "invalid_setup_code"},
            now=now,
        )
        logger.warning("auth.setup_failed", reason="invalid_setup_code")
        raise ApiError(401, "invalid_credentials", "Invalid setup code.")

    try:
        claimed = await claim_station(
            auth_writers,
            setup_code=body.setup_code,
            setup_code_path=settings.API_SETUP_CODE_PATH,
            username=body.admin.username,
            password=body.admin.password,
            station_update=body.station,
            user_agent=user_agent,
            client_ip=client_ip,
            request_id=request_id,
            now=now,
        )
    except ApiError as exc:
        if exc.status in (409, 422, 503):
            await rollback_unjudged_throttle_lease(auth_writers, lease, now=now)
        raise

    raw_device_cookie: str | None = None
    try:
        async with write(auth_writers) as db:
            _, raw_device_cookie = await issue_trusted_device(db, claimed.user.id, now=now)
            await clear_setup_throttle(db)
    except (ApiError, SQLAlchemyError, SchemaVersionError) as exc:
        logger.warning("auth.setup_post_claim_write_failed", error=type(exc).__name__)

    is_https = is_https_request(request)
    set_session_cookie(response, claimed.raw_session_token, is_https=is_https)
    if raw_device_cookie is not None:
        set_device_cookie(response, raw_device_cookie, is_https=is_https)
    return session_to_schema(claimed.session, claimed.user, current_session_id=claimed.session.id)
