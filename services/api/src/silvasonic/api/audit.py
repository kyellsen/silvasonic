"""Audit log writer for authentication events and mutations (ADR-0034)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from silvasonic.core.database.models.auth import AuditLog
from silvasonic.core.ids import uuid7
from sqlalchemy.ext.asyncio import AsyncSession

#: Substrings of field names that must never be persisted in ``audit_log.changes``.
_SECRET_KEYS = ("password", "secret", "token", "setup_code", "hash")


def _sanitize_changes(changes: dict[str, Any] | None) -> dict[str, Any] | None:
    if changes is None:
        return None
    sanitized: dict[str, Any] = {}
    for key, value in changes.items():
        if any(marker in key.lower() for marker in _SECRET_KEYS):
            sanitized[key] = "[redacted]"
        elif isinstance(value, dict):
            sanitized[key] = _sanitize_changes(value)
        else:
            sanitized[key] = value
    return sanitized


def record_audit(
    session: AsyncSession,
    *,
    actor_type: str,
    actor_id: str | None,
    actor_name: str | None,
    action: str,
    outcome: str,
    target_type: str | None = None,
    target_id: str | None = None,
    client_ip: str | None = None,
    request_id: str | None = None,
    changes: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> AuditLog:
    """Stage one append-only ``audit_log`` row in *session*."""
    entry = AuditLog(
        id=uuid7(),
        occurred_at=occurred_at or datetime.now(UTC),
        actor_type=actor_type,
        actor_id=actor_id,
        actor_name=actor_name,
        action=action,
        target_type=target_type,
        target_id=target_id,
        outcome=outcome,
        client_ip=client_ip,
        request_id=request_id,
        changes=_sanitize_changes(changes),
    )
    session.add(entry)
    return entry
