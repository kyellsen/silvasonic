"""Audit log writer for authentication events and mutations (ADR-0034)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from silvasonic.api.redaction import is_encrypted, is_secret_key
from silvasonic.core.database.models.auth import AuditLog
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.ids import uuid7
from sqlalchemy.ext.asyncio import AsyncSession

#: Extra auth-specific key substrings beyond :func:`silvasonic.api.redaction.is_secret_key`.
_SECRET_KEYS = ("password", "secret", "token", "setup_code", "hash")

#: Exact boolean/integer counter keys allowed through despite matching secret-key rules.
_SAFE_METADATA_KEYS = frozenset({"tokens_revoked", "sessions_revoked", "password_reset"})


def _is_audit_secret_key(key: str) -> bool:
    lowered = key.lower()
    return is_secret_key(key) or any(marker in lowered for marker in _SECRET_KEYS)


def _sanitize_value(value: Any) -> Any:
    if is_encrypted(value):
        return "[redacted]"
    if isinstance(value, dict):
        return sanitize_changes(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item) for item in value)
    return value


def sanitize_changes(changes: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a copy of *changes* with secret keys and ``enc:`` values redacted recursively."""
    if changes is None:
        return None
    sanitized: dict[str, Any] = {}
    for key, value in changes.items():
        if key in _SAFE_METADATA_KEYS and isinstance(value, bool | int):
            sanitized[key] = value
        elif _is_audit_secret_key(key):
            sanitized[key] = "[redacted]"
        else:
            sanitized[key] = _sanitize_value(value)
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
    """Stage one append-only ``audit_log`` row in an async *session*."""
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
        changes=sanitize_changes(changes),
    )
    session.add(entry)
    return entry


def record_audit_sync(
    cursor: sqlite3.Cursor,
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
) -> str:
    """Insert one ``audit_log`` row on a synchronous SQLite *cursor* and return its hex id."""
    entry_id = uuid7().hex
    ts_us = to_epoch_us(occurred_at or datetime.now(UTC))
    clean_changes = sanitize_changes(changes)
    changes_json = json.dumps(clean_changes, separators=(",", ":")) if clean_changes else None
    cursor.execute(
        "INSERT INTO audit_log ("
        "id, occurred_at, actor_type, actor_id, actor_name, action, "
        "target_type, target_id, outcome, client_ip, request_id, changes"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            entry_id,
            ts_us,
            actor_type,
            actor_id,
            actor_name,
            action,
            target_type,
            target_id,
            outcome,
            client_ip,
            request_id,
            changes_json,
        ),
    )
    return entry_id
