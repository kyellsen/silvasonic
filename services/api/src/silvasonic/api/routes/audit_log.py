"""Audit log HTTP route: ``GET /api/v1/audit-log`` (ADR-0034).

Serves newest-first (``occurred_at DESC, id DESC``) keyset-paginated audit
entries to administrators, with index-backed filters for ``actor_id``,
``action`` (exact match or trailing-dot prefix, e.g. ``settings.``),
``from`` (inclusive), and ``to`` (exclusive).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from silvasonic.api.auth.deps import require_role
from silvasonic.apikit.pagination import SortOrder, decode_cursor, encode_cursor
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, From, Limit, To, check_range
from silvasonic.core.database.models.auth import AuditLog
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from sqlalchemy import Integer, Select, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

router = APIRouter(tags=["Events"])

_OCCURRED_US = type_coerce(AuditLog.occurred_at, Integer())
AUDIT_LOG_ORDER = SortOrder(
    "audit-log",
    (_OCCURRED_US, AuditLog.id),
    (True, True),
    (int, uuid.UUID),
)


def _as_actor_type(value: str) -> v1.AuditActorType:
    if value == "user":
        return "user"
    if value == "token":
        return "token"
    if value == "system":
        return "system"
    if value == "fleet":
        return "fleet"
    raise ValueError(f"Unsupported audit actor_type: {value!r}")


def _as_outcome(value: str) -> v1.AuditOutcome:
    if value == "success":
        return "success"
    if value == "denied":
        return "denied"
    if value == "failed":
        return "failed"
    raise ValueError(f"Unsupported audit outcome: {value!r}")


def audit_entry_to_schema(row: AuditLog) -> v1.AuditEntry:
    """Serialize an :class:`AuditLog` ORM row into the contract's ``v1.AuditEntry``."""
    target = (
        v1.ResourceRef(type=row.target_type, id=row.target_id)
        if row.target_type is not None and row.target_id is not None
        else None
    )
    return v1.AuditEntry(
        id=row.id,
        time=row.occurred_at,
        actor=v1.AuditActor(
            type=_as_actor_type(row.actor_type),
            id=row.actor_id,
            name=row.actor_name,
        ),
        action=row.action,
        target=target,
        outcome=_as_outcome(row.outcome),
        client_ip=row.client_ip,
        request_id=row.request_id,
        changes=row.changes,
    )


def audit_log_statement(
    *,
    actor_id: str | None = None,
    action: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    cursor: str | None = None,
) -> Select[AuditLog]:
    """Build the index-backed ``audit_log`` query for ``GET /audit-log``."""
    stmt = select(AuditLog)
    if actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if action is not None:
        if action.endswith("."):
            upper = action[:-1] + chr(ord(action[-1]) + 1)
            stmt = stmt.where(AuditLog.action >= action, AuditLog.action < upper)
        else:
            stmt = stmt.where(AuditLog.action == action)
    if since is not None:
        stmt = stmt.where(AuditLog.occurred_at >= since)
    if until is not None:
        stmt = stmt.where(AuditLog.occurred_at < until)
    if cursor is not None:
        key = decode_cursor(cursor, AUDIT_LOG_ORDER)
        stmt = stmt.where(AUDIT_LOG_ORDER.from_key(key), AUDIT_LOG_ORDER.after(key))
    return stmt


@router.get(
    "/audit-log",
    response_model=v1.Page[v1.AuditEntry],
    dependencies=[Depends(require_role("admin"))],
)
async def list_audit_log(
    request: Request,
    actor_id: Annotated[str | None, Query()] = None,
    action: Annotated[str | None, Query()] = None,
    since: From = None,
    until: To = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.AuditEntry]:
    """List audit log entries newest first with index-backed filters."""
    check_range(since, until)
    stmt = (
        audit_log_statement(
            actor_id=actor_id,
            action=action,
            since=since,
            until=until,
            cursor=cursor,
        )
        .order_by(*AUDIT_LOG_ORDER.order_by())
        .limit(limit + 1)
    )
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as db:
        rows = list((await db.execute(stmt)).scalars().all())

    next_cursor = (
        encode_cursor(
            AUDIT_LOG_ORDER, (to_epoch_us(rows[limit - 1].occurred_at), rows[limit - 1].id)
        )
        if len(rows) > limit
        else None
    )
    items = [audit_entry_to_schema(row) for row in rows[:limit]]
    return v1.Page[v1.AuditEntry](items=items, next_cursor=next_cursor)
