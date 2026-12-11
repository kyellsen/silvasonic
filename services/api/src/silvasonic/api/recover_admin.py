r"""Station-local administrator recovery command (ADR-0034 §2, B1-F2).

::

    python -m silvasonic.api.recover_admin [--database PATH] [--lock-timeout S] \
        issue-setup-code [--setup-code-path PATH] [--replace]

    python -m silvasonic.api.recover_admin [--database PATH] [--lock-timeout S] \
        reset-password --username NAME [--password-stdin] [--reactivate]

Operates directly on the local station SQLite database file with no network.
Refuses to run when SQLite's write lock cannot be taken within a few seconds
(default 5 s), prints what it did, and appends an ``audit_log`` entry.

Exit codes:
*   ``0``: recovery completed.
*   ``1``: precondition, validation, schema or database error (nothing changed).
*   ``2``: wrong command-line arguments.
*   ``3``: database stayed write-locked beyond ``--lock-timeout``.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import math
import os
import sqlite3
import stat
import sys
import tempfile
import uuid
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import structlog
from silvasonic.api.auth.audit import record_audit_sync
from silvasonic.api.auth.crypto import (
    hash_password_sync,
    hash_token,
    is_valid_utf8,
    validate_password_policy,
)
from silvasonic.api.auth.setup import (
    SetupCodeState,
    active_admin_count_sync,
    generate_setup_code,
    inspect_setup_code_file,
    normalize_setup_code,
)
from silvasonic.api.auth.throttle import (
    clear_setup_throttle_sync,
    revoke_user_trusted_devices_sync,
)
from silvasonic.api.settings import setup_code_path_from_env
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.location import DB_PATH_ENV, database_path
from silvasonic.core.database.models.auth import ApiToken, AuthSession, SpentSetupCode
from silvasonic.core.database.models.system import User
from silvasonic.core.database.schema import SchemaVersionError, check_version
from silvasonic.core.database.session import apply_station_pragmas
from sqlalchemy import create_engine, delete, event, select, update
from sqlalchemy.engine import Connection, CursorResult
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.pool import NullPool

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_LOCKED = 3

#: Default seconds to wait for SQLite's write lock before refusing.
DEFAULT_LOCK_TIMEOUT_S = 5.0


class RecoveryError(RuntimeError):
    """Recovery precondition, validation or database failure; nothing was changed."""


class RecoveryLockedError(RecoveryError):
    """The station database stayed write-locked beyond the configured timeout."""


class RecoveryInputError(RecoveryError):
    """Malformed CLI or stdin input (e.g. lone UTF-16 surrogates or invalid UTF-8)."""


@dataclass(frozen=True)
class RecoverySetupCodeResult:
    """Outcome of issuing a fresh recovery setup code."""

    setup_code_path: Path
    setup_code: str
    replaced: bool
    audit_id: str


@dataclass(frozen=True)
class RecoveryPasswordResetResult:
    """Outcome of resetting a named administrator's password."""

    user_id: uuid.UUID
    username: str
    sessions_revoked: int
    tokens_revoked: int
    reactivated: bool
    audit_id: str
    trusted_devices_revoked: int = 0


def _is_lock_error(error: sqlite3.Error) -> bool:
    name = str(getattr(error, "sqlite_errorname", ""))
    text = str(error).lower()
    return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or "locked" in text or "busy" in text


def _translate_sqlite_error(
    error: sqlite3.Error, database: Path, lock_timeout_s: float
) -> RecoveryError:
    if _is_lock_error(error):
        return RecoveryLockedError(
            f"{database} stayed write-locked for {lock_timeout_s:g} s; "
            "stop busy writers or retry shortly."
        )
    return RecoveryError(f"Database error on {database}: {error}")


def _translate_db_error(
    error: sqlite3.Error | SQLAlchemyError, database: Path, lock_timeout_s: float
) -> RecoveryError:
    if isinstance(error, DBAPIError) and isinstance(error.orig, sqlite3.Error):
        return _translate_sqlite_error(error.orig, database, lock_timeout_s)
    if isinstance(error, sqlite3.Error):
        return _translate_sqlite_error(error, database, lock_timeout_s)
    return RecoveryError(f"Database error on {database}: {error}")


def _validate_recovery_database(database: Path, *, lock_timeout_s: float) -> None:
    if not math.isfinite(lock_timeout_s) or lock_timeout_s <= 0:
        raise RecoveryError("Lock timeout must be a finite positive number.")
    if not database.is_file():
        raise RecoveryError(f"Station database file does not exist: {database}")
    try:
        probe_fd = os.open(database, os.O_RDWR)
    except OSError as exc:
        raise RecoveryError(f"Station database file is not writable: {database}: {exc}") from exc
    os.close(probe_fd)


def _open_for_recovery(database: Path, *, lock_timeout_s: float) -> sqlite3.Connection:
    _validate_recovery_database(database, lock_timeout_s=lock_timeout_s)
    uri = f"{database.resolve().as_uri()}?mode=rw"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=lock_timeout_s)
        timeout_ms = max(1, int(lock_timeout_s * 1000))
        cursor = conn.cursor()
        try:
            apply_station_pragmas(cursor, busy_timeout_ms=timeout_ms, foreign_keys=True)
        finally:
            cursor.close()
        return conn
    except sqlite3.Error as exc:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        raise _translate_sqlite_error(exc, database, lock_timeout_s) from exc


@contextlib.contextmanager
def _recovery_session(
    database: Path,
    *,
    lock_timeout_s: float,
    commit: bool = True,
) -> Generator[SyncSession]:
    """Open a synchronous SQLAlchemy session inside a ``BEGIN IMMEDIATE`` transaction.

    Validates the database schema version under the write lock, commits (or
    rolls back when *commit* is ``False`` for precondition checks) on clean
    exit, and translates every SQLite/SQLAlchemy error into
    :class:`RecoveryLockedError` or :class:`RecoveryError`.
    """
    engine = create_engine(
        "sqlite://",
        creator=lambda: _open_for_recovery(database, lock_timeout_s=lock_timeout_s),
        poolclass=NullPool,
    )

    def _on_begin(conn: Connection) -> None:
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    event.listen(engine, "begin", _on_begin)
    try:
        with engine.connect() as sa_conn:
            tx = sa_conn.begin()
            try:
                raw_cursor = sa_conn.connection.cursor()
                try:
                    check_version(raw_cursor)
                except SchemaVersionError as exc:
                    raise RecoveryError(str(exc)) from exc
                finally:
                    raw_cursor.close()
                with SyncSession(bind=sa_conn, autoflush=False, expire_on_commit=False) as db:
                    yield db
                    if commit:
                        db.flush()
                if commit:
                    tx.commit()
                else:
                    tx.rollback()
            except BaseException:
                if tx.is_active:
                    with contextlib.suppress(sqlite3.Error, SQLAlchemyError):
                        tx.rollback()
                raise
    except (sqlite3.Error, SQLAlchemyError) as exc:
        raise _translate_db_error(exc, database, lock_timeout_s) from exc
    finally:
        engine.dispose()


def _is_spent_code_hash(db: SyncSession, code_hash: str) -> bool:
    return db.get(SpentSetupCode, code_hash) is not None


def _read_setup_code_hash(path: Path) -> str | None:
    """Return the normalized setup code hash from a regular non-symlink *path*, else ``None``."""
    state, normalized, _ = inspect_setup_code_file(path)
    if state is not SetupCodeState.READY or normalized is None:
        return None
    return hash_token(normalized)


def _file_holds_spent_code(db: SyncSession, path: Path) -> bool:
    """Return ``True`` if *path* is a regular file containing a spent setup code."""
    code_hash = _read_setup_code_hash(path)
    return code_hash is not None and _is_spent_code_hash(db, code_hash)


def _capture_backup(path: Path) -> tuple[bytes | None, int, str | None]:
    """Snapshot an existing symlink target or regular file contents/mode before replacing."""
    try:
        st = os.lstat(path)
    except OSError:
        return None, 0o600, None
    if stat.S_ISLNK(st.st_mode):
        with contextlib.suppress(OSError):
            return None, 0o600, os.readlink(path)
        return None, 0o600, None
    if stat.S_ISREG(st.st_mode):
        mode = stat.S_IMODE(st.st_mode)
        with contextlib.suppress(OSError):
            return path.read_bytes(), mode, None
        return None, mode, None
    return None, 0o600, None


def _stage_setup_code_file(path: Path, code: str) -> str:
    """Stage *code* in a mode-``0600`` temp file beside *path* and return its path.

    The caller moves the returned temp path into place with ``os.replace`` while
    holding SQLite's write lock so a replace failure rolls back the audit row.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".setup-code.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(code + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return tmp_name


def _restore_setup_code_file(
    path: Path,
    *,
    backup_bytes: bytes | None,
    backup_mode: int,
    backup_symlink: str | None,
) -> None:
    """Best-effort rollback restore if SQLite ``COMMIT`` fails after ``os.replace``.

    If the prior file was unreadable (no backup bytes or symlink target could
    be captured), unlink *path* so no newly placed unaudited code stays on disk.
    """
    if backup_symlink is not None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        os.symlink(backup_symlink, path)
        return
    if backup_bytes is None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".setup-code-restore.")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), backup_mode)
            handle.write(backup_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _check_issue_preconditions(
    db: SyncSession,
    setup_code_path: Path,
    *,
    replace: bool,
) -> tuple[bool, bool]:
    """Verify setup-code invariants and return ``(existed_before, replaced_spent)``."""
    active_admins = active_admin_count_sync(db)
    if active_admins > 0:
        raise RecoveryError(
            f"Station already has {active_admins} active administrator(s); "
            "use `reset-password` instead."
        )

    existed_before = os.path.lexists(setup_code_path)
    replaced_spent = False
    if existed_before and not replace:
        if _file_holds_spent_code(db, setup_code_path):
            replaced_spent = True
        else:
            raise RecoveryError(
                f"Setup code file already exists at {setup_code_path}; "
                "pass --replace to issue a fresh code."
            )
    return existed_before, replaced_spent


def _generate_unspent_setup_code(db: SyncSession) -> tuple[str, str]:
    """Generate a setup code and its normalized hash not present in ``spent_setup_codes``."""
    while True:
        code = generate_setup_code()
        code_hash = hash_token(normalize_setup_code(code))
        if not _is_spent_code_hash(db, code_hash):
            return code, code_hash


def recover_issue_setup_code(
    database: Path,
    setup_code_path: Path,
    *,
    replace: bool = False,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    now: datetime | None = None,
) -> RecoverySetupCodeResult:
    """Issue a fresh setup code file for a station that has no active administrator (S-4).

    Automatically replaces a regular file holding a spent setup code; otherwise
    refuses to overwrite an existing file or symlink unless *replace* is ``True``.
    Database preconditions (write lock obtainable, schema version, zero active
    admins, file overwrite eligibility) are verified before creating parent
    directories or staging any temp file (L-4). Staging and ``fsync`` run
    outside SQLite's write lock so ``BEGIN IMMEDIATE`` holds only the invariant
    check, audit insert and atomic path placement.
    """
    if setup_code_path.is_dir():
        raise RecoveryError(f"Setup code path is a directory: {setup_code_path}")
    _validate_recovery_database(database, lock_timeout_s=lock_timeout_s)

    ts = now or datetime.now(UTC)

    # 1. Verify DB preconditions and existing-file state under a short
    #    BEGIN IMMEDIATE / ROLLBACK before creating directories or staging files.
    with _recovery_session(database, lock_timeout_s=lock_timeout_s, commit=False) as db:
        _check_issue_preconditions(db, setup_code_path, replace=replace)
        fresh_code, fresh_code_hash = _generate_unspent_setup_code(db)

    # 2. Capture rollback backup and stage + fsync outside SQLite's write lock.
    backup_bytes: bytes | None = None
    backup_mode = 0o600
    backup_symlink: str | None = None
    if os.path.lexists(setup_code_path):
        backup_bytes, backup_mode, backup_symlink = _capture_backup(setup_code_path)

    while True:
        try:
            staged_tmp: str | None = _stage_setup_code_file(setup_code_path, fresh_code)
        except OSError as exc:
            raise RecoveryError(
                f"Failed to write setup code file {setup_code_path}: {exc}"
            ) from exc

        created_new_file = False
        replaced_on_disk = False
        collided_spent = False
        replacing_existing = False
        audit_id = ""
        try:
            # 3. Short BEGIN IMMEDIATE transaction: re-check invariants, flush audit, place file.
            with _recovery_session(database, lock_timeout_s=lock_timeout_s) as db:
                existed_before, replaced_spent = _check_issue_preconditions(
                    db, setup_code_path, replace=replace
                )
                if _is_spent_code_hash(db, fresh_code_hash):
                    collided_spent = True
                    fresh_code, fresh_code_hash = _generate_unspent_setup_code(db)
                else:
                    replacing_existing = existed_before and (replace or replaced_spent)
                    clear_setup_throttle_sync(db)
                    audit_changes: dict[str, object] = {
                        "path": str(setup_code_path),
                        "replaced": replacing_existing,
                    }
                    if replaced_spent:
                        audit_changes["replaced_spent"] = True

                    audit_id = record_audit_sync(
                        db,
                        actor_type="system",
                        actor_id=None,
                        actor_name="recover_admin",
                        action="auth.recovery_setup_code_issued",
                        target_type="system",
                        target_id="setup_code",
                        outcome="success",
                        changes=audit_changes,
                        occurred_at=ts,
                    )

                    # Place the staged file immediately before COMMIT rather than after:
                    # if os.replace/os.link fails (for example EBUSY on a bind-mounted
                    # file or EEXIST from a racing creator), raising here rolls back
                    # SQLite so no false outcome='success' audit row commits. Conversely,
                    # if COMMIT itself fails after placement, the except block below
                    # restores the prior regular file/symlink or unlinks an unreadable
                    # or newly created file so no unaudited code remains on disk.
                    assert staged_tmp is not None
                    if replacing_existing:
                        try:
                            os.replace(staged_tmp, setup_code_path)
                        except OSError as exc:
                            raise RecoveryError(
                                f"Failed to replace setup code file {setup_code_path}: {exc}"
                            ) from exc
                        staged_tmp = None
                        replaced_on_disk = True
                    else:
                        try:
                            os.link(staged_tmp, setup_code_path)
                            created_new_file = True
                        except FileExistsError as exc:
                            raise RecoveryError(
                                f"Setup code file already exists at {setup_code_path}; "
                                "pass --replace to issue a fresh code."
                            ) from exc
                        except OSError as exc:
                            raise RecoveryError(
                                f"Failed to write setup code file {setup_code_path}: {exc}"
                            ) from exc
                        with contextlib.suppress(OSError):
                            os.unlink(staged_tmp)
                        staged_tmp = None

            if collided_spent:
                if staged_tmp is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(staged_tmp)
                continue

            return RecoverySetupCodeResult(
                setup_code_path=setup_code_path,
                setup_code=fresh_code,
                replaced=replacing_existing,
                audit_id=audit_id,
            )
        except BaseException:
            if staged_tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(staged_tmp)
            if replaced_on_disk:
                with contextlib.suppress(OSError):
                    _restore_setup_code_file(
                        setup_code_path,
                        backup_bytes=backup_bytes,
                        backup_mode=backup_mode,
                        backup_symlink=backup_symlink,
                    )
            if created_new_file:
                with contextlib.suppress(OSError):
                    setup_code_path.unlink(missing_ok=True)
            raise


def recover_reset_admin_password(
    database: Path,
    username: str,
    new_password: str,
    *,
    reactivate: bool = False,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    now: datetime | None = None,
) -> RecoveryPasswordResetResult:
    """Reset *username*'s password and revoke sessions, personal tokens and trusted devices."""
    if not is_valid_utf8(username):
        raise RecoveryInputError(
            "Administrator username must be valid UTF-8 without lone surrogate characters."
        )
    if not is_valid_utf8(new_password):
        raise RecoveryInputError("Password must be valid UTF-8 without lone surrogate characters.")
    clean_username = username.strip()
    if not clean_username:
        raise RecoveryError("Administrator username must not be empty.")
    try:
        validate_password_policy(new_password, username=clean_username, pointer="/password")
    except ApiError as exc:
        if exc.errors and exc.errors[0].code == "invalid_format":
            raise RecoveryInputError(exc.detail or "Invalid password format.") from exc
        raise RecoveryError(exc.detail) from exc

    # Hash before acquiring the write lock so SQLite is held only for the fast UPDATE/DELETE.
    new_hash = hash_password_sync(new_password)
    ts = now or datetime.now(UTC)

    with _recovery_session(database, lock_timeout_s=lock_timeout_s) as db:
        user = db.execute(select(User).where(User.username == clean_username)).scalar_one_or_none()
        if user is None:
            raise RecoveryError(f"Administrator account {clean_username!r} was not found.")

        if user.role != "admin":
            raise RecoveryError(
                f"Account {clean_username!r} has role {user.role!r}, not 'admin'; "
                "admin recovery resets administrator accounts only."
            )
        if not user.active and not reactivate:
            raise RecoveryError(
                f"Administrator account {clean_username!r} is inactive; "
                "pass --reactivate to re-enable it or use `issue-setup-code`."
            )

        was_reactivated = not user.active and reactivate
        db.execute(
            update(User)
            .where(User.id == user.id)
            .values(password_hash=new_hash, active=True, updated_at=ts),
            execution_options={"synchronize_session": False},
        )
        sessions_result = db.execute(
            delete(AuthSession).where(AuthSession.user_id == user.id),
            execution_options={"synchronize_session": False},
        )
        assert isinstance(sessions_result, CursorResult)
        sessions_revoked = max(0, int(sessions_result.rowcount or 0))

        # Filter on user_id directly so SQLite seeks ix_api_tokens_user_id;
        # CONSTRAINT api_tokens_owner_user guarantees non-NULL user_id implies
        # owner_type = 'user' (station tokens have NULL user_id).
        tokens_result = db.execute(
            update(ApiToken)
            .where(ApiToken.user_id == user.id, ApiToken.revoked_at.is_(None))
            .values(revoked_at=ts),
            execution_options={"synchronize_session": False},
        )
        assert isinstance(tokens_result, CursorResult)
        tokens_revoked = max(0, int(tokens_result.rowcount or 0))
        trusted_devices_revoked = revoke_user_trusted_devices_sync(db, user.id)

        user_uuid = user.id
        changes: dict[str, object] = {
            "username": clean_username,
            "sessions_revoked": sessions_revoked,
            "tokens_revoked": tokens_revoked,
            "trusted_devices_revoked": trusted_devices_revoked,
        }
        if was_reactivated:
            changes["reactivated"] = True

        audit_id = record_audit_sync(
            db,
            actor_type="system",
            actor_id=None,
            actor_name="recover_admin",
            action="auth.recovery_password_reset",
            target_type="user",
            target_id=str(user_uuid),
            outcome="success",
            changes=changes,
            occurred_at=ts,
        )

    return RecoveryPasswordResetResult(
        user_id=user_uuid,
        username=clean_username,
        sessions_revoked=sessions_revoked,
        tokens_revoked=tokens_revoked,
        reactivated=was_reactivated,
        audit_id=audit_id,
        trusted_devices_revoked=trusted_devices_revoked,
    )


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("lock timeout must be a finite positive number")
    return seconds


def _non_empty_path(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("path must not be empty")
    return Path(value)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.api.recover_admin",
        description="Station-local administrator recovery directly against the SQLite database.",
    )
    parser.add_argument(
        "--database",
        type=_non_empty_path,
        default=None,
        help=f"Station SQLite database file (default: {DB_PATH_ENV}).",
    )
    parser.add_argument(
        "--lock-timeout",
        type=_positive_seconds,
        default=DEFAULT_LOCK_TIMEOUT_S,
        metavar="SECONDS",
        help=f"Seconds to wait for SQLite's write lock (default: {DEFAULT_LOCK_TIMEOUT_S:g}).",
    )

    sub = parser.add_subparsers(dest="mode", required=True)

    issue = sub.add_parser(
        "issue-setup-code",
        help="Issue a fresh setup code when the station has no active administrator.",
    )
    issue.add_argument(
        "--setup-code-path",
        type=_non_empty_path,
        default=None,
        help="Destination file path (default: SILVASONIC_API_SETUP_CODE_PATH).",
    )
    issue.add_argument(
        "--replace",
        action="store_true",
        help="Replace an existing setup code file atomically.",
    )

    reset = sub.add_parser(
        "reset-password",
        help="Reset the password of a named administrator and revoke their sessions and tokens.",
    )
    reset.add_argument("--username", required=True, help="Username of the administrator account.")
    reset.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from stdin instead of prompting interactively.",
    )
    reset.add_argument(
        "--reactivate",
        action="store_true",
        help="Also re-enable the administrator account if it was deactivated.",
    )
    return parser


def _read_new_password(*, from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("New administrator password: ")
    second = getpass.getpass("Confirm new administrator password: ")
    if first != second:
        raise RecoveryError("Passwords did not match.")
    return first


@contextlib.contextmanager
def _cli_logging_to_stderr() -> Generator[None]:
    """Route unconfigured structlog output to stderr so CLI stdout stays clean."""
    if structlog.is_configured():
        yield
        return
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    try:
        yield
    finally:
        structlog.reset_defaults()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the station-local recovery CLI and return an exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    database: Path = args.database or database_path()

    with _cli_logging_to_stderr():
        try:
            if args.mode == "issue-setup-code":
                code_path: Path | None = args.setup_code_path or setup_code_path_from_env()
                if code_path is None:
                    print(
                        "Error: specify --setup-code-path or set SILVASONIC_API_SETUP_CODE_PATH.",
                        file=sys.stderr,
                    )
                    return EXIT_USAGE
                issue_result = recover_issue_setup_code(
                    database,
                    code_path,
                    replace=bool(args.replace),
                    lock_timeout_s=float(args.lock_timeout),
                )
                verb = "Replaced" if issue_result.replaced else "Issued"
                print(
                    f"{verb} recovery setup code at {issue_result.setup_code_path} "
                    f"(audit {issue_result.audit_id}):"
                )
                print(issue_result.setup_code)
                return EXIT_OK

            new_password = _read_new_password(from_stdin=bool(args.password_stdin))
            reset_result = recover_reset_admin_password(
                database,
                str(args.username),
                new_password,
                reactivate=bool(args.reactivate),
                lock_timeout_s=float(args.lock_timeout),
            )
            suffix = " (account reactivated)" if reset_result.reactivated else ""
            print(
                f"Reset password for administrator {reset_result.username!r}{suffix}; "
                f"revoked {reset_result.sessions_revoked} session(s), "
                f"{reset_result.tokens_revoked} personal token(s) and "
                f"{reset_result.trusted_devices_revoked} trusted device(s) "
                f"(audit {reset_result.audit_id})."
            )
            return EXIT_OK
        except (RecoveryInputError, UnicodeError) as exc:
            detail = (
                str(exc)
                if isinstance(exc, RecoveryInputError)
                else "Input must be valid UTF-8 without lone surrogate characters."
            )
            print(f"Error: {detail}", file=sys.stderr)
            return EXIT_USAGE
        except RecoveryLockedError as exc:
            print(f"Refused (database locked): {exc}", file=sys.stderr)
            return EXIT_LOCKED
        except RecoveryError as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover — CLI entry point
    raise SystemExit(main())
