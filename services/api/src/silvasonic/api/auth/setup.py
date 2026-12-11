"""First-time station setup code provisioning, state detection and atomic claim (ADR-0034 §5.1).

Design invariants (S-2, B1-F1, B1-F2):
*   A station requires setup if and only if it has zero active administrators
    (``role = 'admin' AND active = 1``).  Inactive rows or viewers never close setup.
*   The setup code has 100 bits of entropy from ``secrets``, is written once with
    mode ``0600`` and exclusive creation (``O_CREAT | O_EXCL``), is never
    overwritten, and is never logged in any log record or audit entry.
*   A missing, unconfigured or unreadable setup code file while setup is required
    is reported as an explicit :class:`SetupCodeState` (and ``503
    setup_code_unavailable`` on claim), never as a silent ``401`` wrong code.
*   Claiming runs Argon2id off the event loop, re-checks active admins inside
    SQLite ``BEGIN IMMEDIATE``, inserts admin + initial session + audit row in
    one transaction, and deletes the setup code file after commit.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import structlog
from silvasonic.api.auth.audit import record_audit
from silvasonic.api.auth.crypto import (
    ARGON2ID_HASH_GLOB,
    constant_time_equal,
    hash_password,
    hash_token,
    validate_password_policy,
)
from silvasonic.api.auth.sessions import create_session
from silvasonic.api.station_settings import apply_station_update, validate_station_update
from silvasonic.api.writes import write
from silvasonic.apikit.problems import ApiError, invalid_parameter
from silvasonic.core.database.models.auth import AuthSession, SpentSetupCode
from silvasonic.core.database.models.system import User
from silvasonic.core.database.session import READ_SNAPSHOT
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas import api as v1
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session as SyncSession

log = structlog.get_logger()

#: Unambiguous 32-character base-32 alphabet (omits 0, 1, I, O): 5 bits per symbol.
SETUP_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

#: 20 symbols * 5 bits/symbol = 100 bits of entropy (ADR-0034 §5.1).
SETUP_CODE_LENGTH = 20

#: Maximum accepted length of any raw setup code candidate before normalization (C-3).
SETUP_CODE_MAX_LENGTH = 64

#: Group size for human-typeable formatting (``XXXX-XXXX-XXXX-XXXX-XXXX``).
_GROUP_SIZE = 4


class SetupCodeExistsError(FileExistsError):
    """Raised when attempting to create a setup code file that already exists."""


class SetupCodeState(StrEnum):
    """Explicit visibility of the station's setup code file state (S-2)."""

    NOT_NEEDED = "not_needed"
    READY = "ready"
    NOT_CONFIGURED = "not_configured"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    SPENT = "spent"


#: Fixed client-facing detail messages per unavailable state (C-4).
#: Server file paths and exception classes go to structured logs only.
_PUBLIC_STATE_DETAILS: dict[SetupCodeState, str] = {
    SetupCodeState.NOT_CONFIGURED: (
        "Station setup code is unavailable (not_configured). "
        "Configure a setup code file before claiming this station."
    ),
    SetupCodeState.MISSING: (
        "Station setup code is unavailable (missing). "
        "Provision a setup code file before claiming this station."
    ),
    SetupCodeState.UNREADABLE: (
        "Station setup code is unavailable (unreadable). "
        "Check setup code file permissions and contents."
    ),
    SetupCodeState.SPENT: (
        "Station setup code is unavailable (spent). "
        "Issue a fresh setup code with the station-local recovery command."
    ),
}


@dataclass(frozen=True)
class SetupStatus:
    """Whether the station still needs setup and whether its setup code file is usable."""

    setup_required: bool
    code_state: SetupCodeState
    detail: str | None = None


@dataclass(frozen=True)
class ClaimResult:
    """Result of successfully claiming an unprovisioned station."""

    user: User
    session: AuthSession
    raw_session_token: str


def generate_setup_code() -> str:
    """Generate a 100-bit random setup code formatted in groups of four."""
    chars = [secrets.choice(SETUP_CODE_ALPHABET) for _ in range(SETUP_CODE_LENGTH)]
    groups = ["".join(chars[i : i + _GROUP_SIZE]) for i in range(0, SETUP_CODE_LENGTH, _GROUP_SIZE)]
    return "-".join(groups)


def normalize_setup_code(code: str) -> str:
    """Strip whitespace/hyphens and uppercase for human-friendly constant-time comparison."""
    if len(code) > SETUP_CODE_MAX_LENGTH:
        raise ValueError(
            f"Setup code exceeds maximum length of {SETUP_CODE_MAX_LENGTH} characters."
        )
    return code.strip().replace("-", "").replace(" ", "").upper()


def create_setup_code_file(path: Path) -> str:
    """Create a fresh ``0600`` setup code file exclusively at *path* and return the code.

    Never overwrites an existing file (raises :class:`SetupCodeExistsError`) and
    never logs the generated code.
    """
    if not path.is_symlink() and path.is_dir():
        raise IsADirectoryError(errno.EISDIR, "Setup code path is a directory", str(path))
    code = generate_setup_code()
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        try:
            st = os.lstat(path)
        except OSError:
            raise SetupCodeExistsError(f"Setup code file already exists: {path}") from exc
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(
                errno.EISDIR, "Setup code path is a directory", str(path)
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, "Setup code path must not be a symlink", str(path)) from exc
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Setup code path is not a regular file", str(path)) from exc
        raise SetupCodeExistsError(f"Setup code file already exists: {path}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(code + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise
    log.info("auth.setup_code_created", path=str(path))
    return code


def inspect_setup_code_file(path: Path | None) -> tuple[SetupCodeState, str | None, str | None]:
    """Read a regular non-symlink *path* without blocking and classify its state.

    Returns ``(code_state, normalized_code_or_none, internal_error_for_log_or_none)``.
    The third item is for server logs only and must never be surfaced to clients (C-4).
    Opens with ``O_RDONLY | O_NONBLOCK | O_NOFOLLOW`` and checks ``S_ISREG`` on the
    opened descriptor so a FIFO cannot block the event loop and a symlink is never
    followed (L-1).
    """
    if path is None:
        return SetupCodeState.NOT_CONFIGURED, None, None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            return SetupCodeState.UNREADABLE, None, "IsADirectoryError"
        if not stat.S_ISREG(st.st_mode):
            return SetupCodeState.UNREADABLE, None, "not_a_regular_file"
        opened_fd = fd
        fd = None  # Ownership transfers to os.fdopen() below.
        with os.fdopen(opened_fd, "r", encoding="utf-8") as handle:
            raw = handle.read(SETUP_CODE_MAX_LENGTH + 1)
    except FileNotFoundError as exc:
        return SetupCodeState.MISSING, None, exc.__class__.__name__
    except (OSError, UnicodeDecodeError) as exc:
        return SetupCodeState.UNREADABLE, None, exc.__class__.__name__
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
    if len(raw) > SETUP_CODE_MAX_LENGTH:
        return SetupCodeState.UNREADABLE, None, "file_too_large"
    normalized = normalize_setup_code(raw)
    if not normalized:
        return SetupCodeState.UNREADABLE, None, "empty_file"
    return SetupCodeState.READY, normalized, None


def _log_setup_code_unavailable(
    state: SetupCodeState,
    setup_code_path: Path | None,
    internal_error: str | None,
) -> None:
    """Log full server-side diagnostics (path + exception class) without leaking the code."""
    fields: dict[str, object] = {
        "reason": state.value,
        "path": str(setup_code_path) if setup_code_path is not None else None,
    }
    if internal_error is not None:
        fields["error"] = internal_error
    log.warning("auth.setup_code_unavailable", **fields)


def _public_unavailable_detail(state: SetupCodeState) -> str:
    return _PUBLIC_STATE_DETAILS.get(
        state,
        f"Station setup code is unavailable ({state.value}).",
    )


def usable_admin_clause() -> ColumnElement[bool]:
    """SQLAlchemy predicate for an administrator who can sign in (L-2).

    Shared across setup-status detection, station claiming, and offline
    administrator recovery so every count agrees with migrations 0004/0005
    (``password_hash GLOB '$argon2id$*'``) and :func:`verify_password`.
    """
    return and_(
        User.role == "admin",
        User.active.is_(True),
        User.password_hash.op("GLOB")(ARGON2ID_HASH_GLOB),
    )


async def active_admin_count(db: AsyncSession) -> int:
    """Return the number of active administrators who can sign in (``$argon2id$`` hash)."""
    count = (
        await db.execute(select(func.count()).select_from(User).where(usable_admin_clause()))
    ).scalar_one()
    return int(count)


def active_admin_count_sync(db: SyncSession) -> int:
    """Synchronous mirror of :func:`active_admin_count` for station-local recovery CLI."""
    count = db.execute(
        select(func.count()).select_from(User).where(usable_admin_clause())
    ).scalar_one()
    return int(count)


async def is_setup_required(db: AsyncSession) -> bool:
    """Return ``True`` if and only if the station has zero active administrators (S-2)."""
    return await active_admin_count(db) == 0


async def _is_code_spent(db: AsyncSession, normalized_code: str) -> bool:
    """Return ``True`` if *normalized_code* was already accepted by a committed claim."""
    return await db.get(SpentSetupCode, hash_token(normalized_code)) is not None


async def get_setup_status(db: AsyncSession, setup_code_path: Path | None) -> SetupStatus:
    """Report whether setup is required and the exact availability of the setup code file."""
    if not await is_setup_required(db):
        return SetupStatus(setup_required=False, code_state=SetupCodeState.NOT_NEEDED)

    state, expected, internal_error = inspect_setup_code_file(setup_code_path)
    if (
        state is SetupCodeState.READY
        and expected is not None
        and await _is_code_spent(db, expected)
    ):
        state = SetupCodeState.SPENT
        internal_error = None
    if state is not SetupCodeState.READY:
        _log_setup_code_unavailable(state, setup_code_path, internal_error)
        return SetupStatus(
            setup_required=True,
            code_state=state,
            detail=_public_unavailable_detail(state),
        )
    return SetupStatus(setup_required=True, code_state=state, detail=None)


async def _require_usable_setup_code(db: AsyncSession, setup_code_path: Path | None) -> str:
    """Return the normalized unspent setup code from *setup_code_path* or raise ``503`` + log."""
    state, expected, internal_error = inspect_setup_code_file(setup_code_path)
    if (
        state is SetupCodeState.READY
        and expected is not None
        and await _is_code_spent(db, expected)
    ):
        state = SetupCodeState.SPENT
        internal_error = None
    if state is not SetupCodeState.READY or expected is None or setup_code_path is None:
        _log_setup_code_unavailable(state, setup_code_path, internal_error)
        raise ApiError(
            503,
            "setup_code_unavailable",
            _public_unavailable_detail(state),
        )
    return expected


async def verify_setup_code(
    db: AsyncSession,
    provided_code: str,
    setup_code_path: Path | None,
) -> bool:
    """Compare *provided_code* against *setup_code_path* in constant time while setup is needed.

    Returns ``False`` when setup is no longer needed or the normalized code does
    not match.  Raises ``ApiError(503, "setup_code_unavailable")`` and logs
    ``auth.setup_code_unavailable`` when setup is required but the setup code
    file is unconfigured, missing, unreadable, or spent (S-2, C-1).  Never logs
    either code.
    """
    if not await is_setup_required(db):
        return False
    expected = await _require_usable_setup_code(db, setup_code_path)
    if len(provided_code) > SETUP_CODE_MAX_LENGTH:
        return False
    candidate = normalize_setup_code(provided_code)
    if not candidate:
        return False
    return constant_time_equal(candidate, expected)


def _delete_setup_code_after_claim(path: Path) -> None:
    """Delete the spent setup code file after the claim transaction committed.

    Once the first active admin is committed to SQLite, setup is closed for good.
    A post-commit unlink failure (for example ``EBUSY`` on a Linux single-file
    bind mount or ``EROFS``/``EACCES``/``EPERM`` on a read-only mount) is logged
    and never aborts the already-committed claim or drops the admin's session.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning(
            "auth.setup_code_delete_failed",
            path=str(path),
            errno=exc.errno,
            error=exc.__class__.__name__,
        )


async def claim_station(
    writers: async_sessionmaker[AsyncSession],
    *,
    setup_code: str,
    setup_code_path: Path | None,
    username: str,
    password: str,
    display_name: str | None = None,
    language: str | None = None,
    station_update: v1.StationUpdate | Mapping[str, Any] | None = None,
    user_agent: str | None = None,
    client_ip: str | None = None,
    request_id: str | None = None,
    now: datetime | None = None,
) -> ClaimResult:
    """Claim an unprovisioned station and create its first administrator atomically (S-2, R3).

    Raises:
        ApiError:
            * ``409 setup_completed`` when an active administrator already exists.
            * ``503 setup_code_unavailable`` when setup is required but the code
              file is unconfigured, missing or unreadable.
            * ``401 invalid_credentials`` when the supplied code does not match.
            * ``422 validation_failed`` when username/password/station fails validation.
    """
    ts = now or datetime.now(UTC)

    # 1. Preliminary lock-free check before spending Argon2id CPU.
    async with writers() as read_db:
        await read_db.connection(execution_options={READ_SNAPSHOT: True})
        if not await is_setup_required(read_db):
            raise ApiError(409, "setup_completed", "This station has already been set up.")
        expected_code = await _require_usable_setup_code(read_db, setup_code_path)
    assert setup_code_path is not None

    candidate = "" if len(setup_code) > SETUP_CODE_MAX_LENGTH else normalize_setup_code(setup_code)
    if not candidate or not constant_time_equal(candidate, expected_code):
        async with write(writers) as db:
            record_audit(
                db,
                actor_type="system",
                actor_id=None,
                actor_name=None,
                action="setup.failed",
                outcome="failed",
                client_ip=client_ip,
                request_id=request_id,
                occurred_at=ts,
            )
        log.warning("auth.setup_failed", reason="invalid_setup_code")
        raise ApiError(401, "invalid_credentials", "Invalid setup code.")

    clean_username = username.strip()
    if not clean_username or len(clean_username) > 64:
        raise invalid_parameter(
            "/admin/username",
            "invalid_value",
            "Administrator username must be between 1 and 64 characters.",
        )
    validate_password_policy(password, username=clean_username, pointer="/admin/password")
    validated_station = (
        validate_station_update(station_update, pointer_prefix="/station")
        if station_update is not None
        else None
    )

    # 2. Hash off the event loop and outside any SQLite write lock.
    password_hash = await hash_password(password)

    # 3. Single atomic BEGIN IMMEDIATE transaction: re-check active admins AND re-verify
    #    setup_code_path under SQLite's write lock so a concurrent `recover_admin --replace`
    #    rotation during Argon2id hashing cannot be bypassed.
    admin: User | None = None
    session_row: AuthSession | None = None
    raw_session_token: str | None = None
    unavailable: tuple[SetupCodeState, str | None] | None = None
    rotated_mismatch = False
    async with write(writers) as db:
        if await active_admin_count(db) > 0:
            raise ApiError(409, "setup_completed", "This station has already been set up.")

        state_now, expected_now, internal_error_now = inspect_setup_code_file(setup_code_path)
        if (
            state_now is SetupCodeState.READY
            and expected_now is not None
            and await _is_code_spent(db, expected_now)
        ):
            state_now = SetupCodeState.SPENT
            internal_error_now = None
        if state_now is not SetupCodeState.READY or expected_now is None:
            unavailable = (state_now, internal_error_now)
        elif not constant_time_equal(candidate, expected_now):
            rotated_mismatch = True
            record_audit(
                db,
                actor_type="system",
                actor_id=None,
                actor_name=None,
                action="setup.failed",
                outcome="failed",
                client_ip=client_ip,
                request_id=request_id,
                occurred_at=ts,
            )
        else:
            existing_same_name = (
                await db.execute(select(User).where(User.username == clean_username))
            ).scalar_one_or_none()
            if existing_same_name is not None:
                raise ApiError(
                    409,
                    "conflict",
                    f"Username {clean_username!r} is already taken.",
                )

            admin = User(
                id=uuid7(),
                username=clean_username,
                password_hash=password_hash,
                role="admin",
                active=True,
                display_name=display_name,
                language=language,
                totp_enabled=False,
                last_login_at=ts,
                created_at=ts,
                updated_at=ts,
            )
            db.add(admin)
            await db.flush()

            session_row, raw_session_token = create_session(
                db,
                admin,
                auth_method="password",
                user_agent=user_agent,
                client_ip=client_ip,
                now=ts,
            )

            if validated_station is not None:
                await apply_station_update(
                    db,
                    validated_station,
                    validated=True,
                    create_if_missing=True,
                    now=ts,
                    pointer_prefix="/station",
                )

            db.add(SpentSetupCode(code_hash=hash_token(expected_now), spent_at=ts))

            record_audit(
                db,
                actor_type="user",
                actor_id=str(admin.id),
                actor_name=admin.username,
                action="setup.completed",
                target_type="user",
                target_id=str(admin.id),
                outcome="success",
                client_ip=client_ip,
                request_id=request_id,
                changes={"username": admin.username, "role": "admin"},
                occurred_at=ts,
            )

    if unavailable is not None:
        state_now, internal_error_now = unavailable
        _log_setup_code_unavailable(state_now, setup_code_path, internal_error_now)
        raise ApiError(
            503,
            "setup_code_unavailable",
            _public_unavailable_detail(state_now),
        )
    if rotated_mismatch:
        log.warning("auth.setup_failed", reason="invalid_setup_code")
        raise ApiError(401, "invalid_credentials", "Invalid setup code.")

    assert admin is not None
    assert session_row is not None
    assert raw_session_token is not None

    # 4. Transaction committed: delete the spent setup code file.
    _delete_setup_code_after_claim(setup_code_path)
    log.info("auth.setup_completed", user_id=str(admin.id), username=admin.username)
    return ClaimResult(user=admin, session=session_row, raw_session_token=raw_session_token)
