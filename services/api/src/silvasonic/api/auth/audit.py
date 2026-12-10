"""Audit log writer for authentication events and mutations (ADR-0034)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from silvasonic.api.redaction import is_encrypted, is_secret_key
from silvasonic.core.database.models.auth import AuditLog
from silvasonic.core.ids import uuid7
from sqlalchemy import ColumnElement, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session as SyncSession

#: Audit action recorded for denied authorization checks (M-6).
AUDIT_ACTION_DENIED = "denied"

#: Action suffixes that identify refusal or failed authentication/setup rows (M-6).
#: Includes ``_failed`` (e.g. ``auth.login_failed``), ``.failed`` (``setup.failed``),
#: and ``.denied`` (namespaced authorization denials).
AUDIT_REFUSAL_SUFFIXES: tuple[str, ...] = ("_failed", ".failed", ".denied")

#: Extra auth-specific key substrings beyond :func:`silvasonic.api.redaction.is_secret_key`.
_SECRET_KEYS = ("password", "secret", "token", "setup_code", "hash")

#: Exact boolean/integer counter keys allowed through despite matching secret-key rules.
_SAFE_METADATA_KEYS = frozenset(
    {"tokens_revoked", "sessions_revoked", "trusted_devices_revoked", "password_reset"}
)


def is_refusal_audit_action(action: str) -> bool:
    """Return ``True`` if *action* records a refusal or failed auth/setup attempt (M-6)."""
    return action == AUDIT_ACTION_DENIED or action.endswith(AUDIT_REFUSAL_SUFFIXES)


def audit_refusal_clause() -> ColumnElement[bool]:
    """Single shared SQLAlchemy predicate for refusal rows in ``audit_log`` (M-6).

    Refusal rows (``denied`` and ``*_failed`` / ``*.failed`` / ``*.denied``) are
    capped apart from operational mutation rows in retention so a flood of
    refusals can never push out records of what was done.
    """
    return or_(
        AuditLog.action == AUDIT_ACTION_DENIED,
        AuditLog.action.op("GLOB")("*_failed"),
        AuditLog.action.op("GLOB")("*.failed"),
        AuditLog.action.op("GLOB")("*.denied"),
    )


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
    session: SyncSession,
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
    """Stage and flush one ``audit_log`` row on a synchronous SQLAlchemy *session*."""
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
    session.flush()
    return entry.id.hex
