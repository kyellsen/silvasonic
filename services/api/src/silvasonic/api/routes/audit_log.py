"""Audit log: ``GET /audit-log`` — who changed or accessed what (ADR-0034)."""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Query
from silvasonic.api.auth import RequireAdmin
from silvasonic.api.deps import Session
from silvasonic.apikit.pagination import SortOrder, fetch_page
from silvasonic.apikit.params import DEFAULT_LIMIT, Cursor, From, Limit, To, check_range
from silvasonic.core.database.models.auth import AuditLog
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.schemas import api as v1
from sqlalchemy import Integer, select, type_coerce

router = APIRouter(tags=["Events"])

_OCCURRED_US = type_coerce(AuditLog.occurred_at, Integer)
_AUDIT_ORDER = SortOrder("-time", (_OCCURRED_US, AuditLog.id), (True, True), (int, uuid.UUID))


def _entry_schema(row: AuditLog) -> v1.AuditEntry:
    target = (
        v1.ResourceRef(type=row.target_type, id=row.target_id)
        if row.target_type is not None and row.target_id is not None
        else None
    )
    return v1.AuditEntry(
        id=row.id,
        time=row.occurred_at,
        actor=v1.AuditActor(
            type=cast(v1.AuditActorType, row.actor_type),
            id=row.actor_id,
            name=row.actor_name,
        ),
        action=row.action,
        target=target,
        outcome=cast(v1.AuditOutcome, row.outcome),
        client_ip=row.client_ip,
        request_id=row.request_id,
        changes=row.changes,
    )


@router.get("/audit-log", response_model=v1.Page[v1.AuditEntry])
async def list_audit_log(
    _principal: RequireAdmin,
    session: Session,
    actor_id: Annotated[str | None, Query()] = None,
    action: Annotated[str | None, Query()] = None,
    from_: From = None,
    to: To = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = None,
) -> v1.Page[v1.AuditEntry]:
    """List station audit log entries, newest first (admin only)."""
    check_range(from_, to)
    stmt = select(AuditLog)
    if actor_id is not None:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if action is not None:
        if action.endswith("."):
            stmt = stmt.where(AuditLog.action.startswith(action))
        else:
            stmt = stmt.where(AuditLog.action == action)
    if from_ is not None:
        stmt = stmt.where(AuditLog.occurred_at >= from_)
    if to is not None:
        stmt = stmt.where(AuditLog.occurred_at < to)

    items, next_cursor = await fetch_page(
        session,
        stmt,
        _AUDIT_ORDER,
        limit=limit,
        cursor=cursor,
        key_of=lambda row: (to_epoch_us(row[0].occurred_at), row[0].id),
        item_of=lambda row: _entry_schema(row[0]),
    )
    return v1.Page(items=items, next_cursor=next_cursor)
