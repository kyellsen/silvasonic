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
from silvasonic.api.auth.crypto import hash_password_sync, hash_token, validate_password_policy
from silvasonic.api.auth.setup import (
    SETUP_CODE_MAX_LENGTH,
    SetupCodeExistsError,
    create_setup_code_file,
    generate_setup_code,
    normalize_setup_code,
)
from silvasonic.api.settings import ApiSettings
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.location import DB_PATH_ENV, database_path
from silvasonic.core.database.schema import SchemaVersionError, check_version
from silvasonic.core.database.types import to_epoch_us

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


def _open_for_recovery(database: Path, *, lock_timeout_s: float) -> sqlite3.Connection:
    if not math.isfinite(lock_timeout_s) or lock_timeout_s <= 0:
        raise RecoveryError("Lock timeout must be a finite positive number.")
    if not database.is_file():
        raise RecoveryError(f"Station database file does not exist: {database}")
    try:
        probe_fd = os.open(database, os.O_RDWR)
    except OSError as exc:
        raise RecoveryError(f"Station database file is not writable: {database}: {exc}") from exc
    os.close(probe_fd)
    uri = f"{database.resolve().as_uri()}?mode=rw"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=lock_timeout_s)
        timeout_ms = max(1, int(lock_timeout_s * 1000))
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    except sqlite3.Error as exc:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
        raise _translate_sqlite_error(exc, database, lock_timeout_s) from exc


def _begin_immediate(cursor: sqlite3.Cursor, database: Path, lock_timeout_s: float) -> None:
    try:
        cursor.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise _translate_sqlite_error(exc, database, lock_timeout_s) from exc


def _is_spent_code_hash(cursor: sqlite3.Cursor, code_hash: str) -> bool:
    cursor.execute("SELECT 1 FROM spent_setup_codes WHERE code_hash = ?", (code_hash,))
    return cursor.fetchone() is not None


def _file_holds_spent_code(cursor: sqlite3.Cursor, path: Path) -> bool:
    """Return ``True`` if *path* is a regular file containing a spent setup code."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = handle.read(SETUP_CODE_MAX_LENGTH + 1)
    except OSError, UnicodeDecodeError:
        return False
    if len(raw) > SETUP_CODE_MAX_LENGTH:
        return False
    normalized = normalize_setup_code(raw)
    if not normalized:
        return False
    return _is_spent_code_hash(cursor, hash_token(normalized))


def _generate_unspent_setup_code(cursor: sqlite3.Cursor) -> str:
    """Generate a fresh 100-bit setup code guaranteed not to be in ``spent_setup_codes``."""
    while True:
        code = generate_setup_code()
        if not _is_spent_code_hash(cursor, hash_token(normalize_setup_code(code))):
            return code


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
    """Best-effort rollback restore if SQLite ``COMMIT`` fails after ``os.replace``."""
    if backup_symlink is not None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        os.symlink(backup_symlink, path)
        return
    if backup_bytes is None:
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


def recover_issue_setup_code(
    database: Path,
    setup_code_path: Path,
    *,
    replace: bool = False,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    now: datetime | None = None,
) -> RecoverySetupCodeResult:
    """Issue a fresh setup code file for a station that has no active administrator (S-4).

    Never overwrites an existing code file unless *replace* is explicitly ``True``.
    """
    if setup_code_path.is_dir():
        raise RecoveryError(f"Setup code path is a directory: {setup_code_path}")

    ts = now or datetime.now(UTC)
    conn = _open_for_recovery(database, lock_timeout_s=lock_timeout_s)
    created_new_file = False
    replaced_on_disk = False
    staged_tmp: str | None = None
    backup_symlink: str | None = None
    backup_bytes: bytes | None = None
    backup_mode = 0o600
    try:
        cursor = conn.cursor()
        try:
            _begin_immediate(cursor, database, lock_timeout_s)
            try:
                check_version(cursor)
            except SchemaVersionError as exc:
                raise RecoveryError(str(exc)) from exc

            cursor.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1")
            active_admins = int(cursor.fetchone()[0])
            if active_admins > 0:
                raise RecoveryError(
                    f"Station already has {active_admins} active administrator(s); "
                    "use `reset-password` instead."
                )

            existed_before = os.path.lexists(setup_code_path)
            replaced_spent = False
            if existed_before and not replace:
                if _file_holds_spent_code(cursor, setup_code_path):
                    replaced_spent = True
                else:
                    raise RecoveryError(
                        f"Setup code file already exists at {setup_code_path}; "
                        "pass --replace to issue a fresh code."
                    )

            replacing_existing = existed_before and (replace or replaced_spent)
            audit_changes: dict[str, object] = {
                "path": str(setup_code_path),
                "replaced": replacing_existing,
            }
            if replaced_spent:
                audit_changes["replaced_spent"] = True

            audit_id = record_audit_sync(
                cursor,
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

            fresh_code = _generate_unspent_setup_code(cursor)
            if replacing_existing:
                if setup_code_path.is_symlink():
                    backup_symlink = os.readlink(setup_code_path)
                else:
                    with contextlib.suppress(OSError):
                        backup_mode = stat.S_IMODE(setup_code_path.stat().st_mode)
                        backup_bytes = setup_code_path.read_bytes()
                try:
                    staged_tmp = _stage_setup_code_file(setup_code_path, fresh_code)
                except OSError as exc:
                    raise RecoveryError(
                        f"Failed to write setup code file {setup_code_path}: {exc}"
                    ) from exc
                try:
                    os.replace(staged_tmp, setup_code_path)
                except OSError as exc:
                    raise RecoveryError(
                        f"Failed to replace setup code file {setup_code_path}: {exc}"
                    ) from exc
                staged_tmp = None
                replaced_on_disk = True
                code = fresh_code
            else:
                try:
                    code = create_setup_code_file(setup_code_path)
                    while _is_spent_code_hash(cursor, hash_token(normalize_setup_code(code))):
                        setup_code_path.unlink(missing_ok=True)
                        code = create_setup_code_file(setup_code_path)
                    created_new_file = True
                except (SetupCodeExistsError, OSError) as exc:
                    raise RecoveryError(
                        f"Failed to write setup code file {setup_code_path}: {exc}"
                    ) from exc

            cursor.execute("COMMIT")
            return RecoverySetupCodeResult(
                setup_code_path=setup_code_path,
                setup_code=code,
                replaced=replacing_existing,
                audit_id=audit_id,
            )
        except BaseException as exc:
            with contextlib.suppress(sqlite3.Error):
                cursor.execute("ROLLBACK")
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
            if isinstance(exc, sqlite3.Error):
                raise _translate_sqlite_error(exc, database, lock_timeout_s) from exc
            raise
        finally:
            cursor.close()
    finally:
        conn.close()


def recover_reset_admin_password(
    database: Path,
    username: str,
    new_password: str,
    *,
    reactivate: bool = False,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    now: datetime | None = None,
) -> RecoveryPasswordResetResult:
    """Reset *username*'s password and revoke all of their sessions and personal tokens (S-4)."""
    clean_username = username.strip()
    if not clean_username:
        raise RecoveryError("Administrator username must not be empty.")
    try:
        validate_password_policy(new_password, username=clean_username, pointer="/password")
    except ApiError as exc:
        raise RecoveryError(exc.detail) from exc

    # Hash before acquiring the write lock so SQLite is held only for the fast UPDATE/DELETE.
    new_hash = hash_password_sync(new_password)
    ts = now or datetime.now(UTC)
    ts_us = to_epoch_us(ts)

    conn = _open_for_recovery(database, lock_timeout_s=lock_timeout_s)
    try:
        cursor = conn.cursor()
        try:
            _begin_immediate(cursor, database, lock_timeout_s)
            try:
                check_version(cursor)
            except SchemaVersionError as exc:
                raise RecoveryError(str(exc)) from exc

            cursor.execute(
                "SELECT id, role, active FROM users WHERE username = ?",
                (clean_username,),
            )
            row = cursor.fetchone()
            if row is None:
                raise RecoveryError(f"Administrator account {clean_username!r} was not found.")

            user_id_hex, role, active_int = str(row[0]), str(row[1]), int(row[2])
            if role != "admin":
                raise RecoveryError(
                    f"Account {clean_username!r} has role {role!r}, not 'admin'; "
                    "admin recovery resets administrator accounts only."
                )
            if active_int == 0 and not reactivate:
                raise RecoveryError(
                    f"Administrator account {clean_username!r} is inactive; "
                    "pass --reactivate to re-enable it or use `issue-setup-code`."
                )

            was_reactivated = active_int == 0 and reactivate
            cursor.execute(
                "UPDATE users SET password_hash = ?, active = 1, updated_at = ? WHERE id = ?",
                (new_hash, ts_us, user_id_hex),
            )
            cursor.execute("DELETE FROM sessions WHERE user_id = ?", (user_id_hex,))
            sessions_revoked = max(0, int(cursor.rowcount))

            # Filter on user_id directly so SQLite seeks ix_api_tokens_user_id;
            # CONSTRAINT api_tokens_owner_user guarantees non-NULL user_id implies
            # owner_type = 'user' (station tokens have NULL user_id).
            cursor.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (ts_us, user_id_hex),
            )
            tokens_revoked = max(0, int(cursor.rowcount))

            user_uuid = uuid.UUID(user_id_hex)
            changes: dict[str, object] = {
                "username": clean_username,
                "sessions_revoked": sessions_revoked,
                "tokens_revoked": tokens_revoked,
            }
            if was_reactivated:
                changes["reactivated"] = True

            audit_id = record_audit_sync(
                cursor,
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
            cursor.execute("COMMIT")
            return RecoveryPasswordResetResult(
                user_id=user_uuid,
                username=clean_username,
                sessions_revoked=sessions_revoked,
                tokens_revoked=tokens_revoked,
                reactivated=was_reactivated,
                audit_id=audit_id,
            )
        except BaseException as exc:
            with contextlib.suppress(sqlite3.Error):
                cursor.execute("ROLLBACK")
            if isinstance(exc, sqlite3.Error):
                raise _translate_sqlite_error(exc, database, lock_timeout_s) from exc
            raise
        finally:
            cursor.close()
    finally:
        conn.close()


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
                code_path: Path | None = args.setup_code_path or ApiSettings().API_SETUP_CODE_PATH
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
                f"revoked {reset_result.sessions_revoked} session(s) and "
                f"{reset_result.tokens_revoked} personal token(s) "
                f"(audit {reset_result.audit_id})."
            )
            return EXIT_OK
        except RecoveryLockedError as exc:
            print(f"Refused (database locked): {exc}", file=sys.stderr)
            return EXIT_LOCKED
        except RecoveryError as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover — CLI entry point
    raise SystemExit(main())
