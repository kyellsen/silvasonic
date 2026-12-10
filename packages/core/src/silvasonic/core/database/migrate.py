"""The migration step: bring the station database to this code's schema (ADR-0039).

::

    python -m silvasonic.core.database.migrate [--database PATH] [--lock-timeout SECONDS]

This step is the only thing that changes a database which holds a schema.
No service does: a service refuses a version it does not ship
(:mod:`silvasonic.core.database.session`).  The step runs before the
database clients start, from an image the station already has.  An update
runs it on its own first, while the old stack keeps running, and restarts
the stack only on exit 0 (``just update``, ``services/database/README.md``):
the old services refuse the database from the commit on, and nothing stops
a Recorder.

What it does, in order:

1.  Opens the file with a lock timeout of its own, far above a service's
    5 s, because another step may be in the middle of a table rebuild.
2.  Takes the write lock and reads the version under it.
3.  If files are pending for a database that holds a schema: checks the free
    space, then writes a dated backup with ``VACUUM INTO``, the database
    exactly as it is before the first statement.  Each migration writes its
    own ``<db>.pre-migration-<YYYYMMDDTHHMMSSZ>`` file beside the database
    and never overwrites an earlier backup.
4.  Applies every pending file and commits once.  If anything fails, the
    database is as it was.

A file that does not exist is created at the newest version; there is
nothing to back up.

Restoring the backup: stop every database client, replace the database file
with the backup and delete the ``-wal`` and ``-shm`` files beside it.  Where
the log of the newer database is left in place, SQLite replays it over the
restored file.

Exit codes, for whoever calls the step:

====  =====================================================================
0     The database is at this code's version: created, migrated, or
      nothing was pending.
1     The migration failed.  The database is at its previous version, and
      the previous images still fit it.
2     Wrong arguments.
3     Locked: the write lock did not come within the lock timeout, another
      step or a service holds it.  Not a failed migration; run it again.
4     The database is newer than this code.  Start the release that wrote
      it, or restore the backup.
5     Not enough free space for the backup and a table rebuild.  Nothing
      was changed.
6     The file was not built from the v0.9.0 baseline (its ``PRAGMA
      application_id``): a development schema from before it, an earlier
      state of the baseline, or another program's file.  Nothing was
      changed; it is never migrated.  Move it aside and let the station
      create a new database.
====  =====================================================================
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from silvasonic.core.database.location import DB_PATH_ENV, database_path
from silvasonic.core.database.schema import (
    STATION_APPLICATION_ID,
    ForeignDatabaseError,
    Migration,
    MigrationError,
    SchemaVersionError,
    enable_wal,
    migrate,
    migrations,
    refusal_message,
)

SERVICE_NAME = "database-migrate"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_LOCKED = 3
EXIT_NEWER = 4
EXIT_NO_SPACE = 5
EXIT_FOREIGN = 6

LOCK_TIMEOUT_ENV = "SILVASONIC_DB_MIGRATE_LOCK_TIMEOUT_S"
DEFAULT_LOCK_TIMEOUT_S = 600.0

BACKUP_SUFFIX = ".pre-migration"

#: Free space the step asks for, as a multiple of the database with its
#: write-ahead log: one for the backup, and for a rebuild of its largest
#: table up to one in the log and one as growth of the file (ADR-0039 §3).
SPACE_FACTOR = 3


def report(event: str, level: str = "info", /, **fields: object) -> None:
    """Write one event as a JSON line with the keys the services' logs carry.

    The step loads no logging library: it runs before every start of the
    database clients and writes two lines at most.
    """
    timestamp = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    record = {
        "event": event,
        "level": level,
        "service": SERVICE_NAME,
        "timestamp": timestamp,
        **fields,
    }
    print(json.dumps(record), flush=True)


class DatabaseLockedError(RuntimeError):
    """The write lock did not come in time: another step or a service holds it."""


class NotEnoughSpaceError(RuntimeError):
    """The file system has no room for the backup and a table rebuild."""


@dataclass(frozen=True)
class MigrationResult:
    """What a run of the step did."""

    before: int
    after: int
    #: The backup written before the first statement; ``None`` if nothing was applied
    #: or the database was new.
    backup: Path | None


def _allocate_backup_path(database: Path) -> Path:
    """Pick an unused dated backup path beside ``database`` (UTC, second precision).

    Uses ``<database.name>.pre-migration-YYYYMMDDTHHMMSSZ`` and appends a
    monotonic ``-1``, ``-2``, … counter suffix on a same-second collision so an
    earlier backup is never overwritten.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{database.name}{BACKUP_SUFFIX}-{stamp}"
    candidate = database.with_name(base)
    counter = 1
    while candidate.exists():
        candidate = database.with_name(f"{base}-{counter}")
        counter += 1
    return candidate


def _cleanup_stale_partials(database: Path) -> None:
    """Remove any ``.partial`` backup leftovers from an earlier interrupted run."""
    with contextlib.suppress(OSError):
        for leftover in database.parent.glob(f"{database.name}{BACKUP_SUFFIX}*.partial"):
            with contextlib.suppress(OSError):
                leftover.unlink(missing_ok=True)


def database_size(database: Path) -> int:
    """Bytes of the database file and its write-ahead log."""
    size = 0
    for path in (database, database.with_name(database.name + "-wal")):
        with contextlib.suppress(FileNotFoundError):
            size += path.stat().st_size
    return size


def required_space(database: Path) -> int:
    """Bytes that must be free before a migration of ``database`` starts."""
    return SPACE_FACTOR * database_size(database)


def check_free_space(database: Path) -> None:
    """Refuse to start without room for the backup and a table rebuild.

    Raises:
        NotEnoughSpaceError: If the file system of the database has less
            free space than :func:`required_space`.
    """
    required = required_space(database)
    free = shutil.disk_usage(database.parent).free
    if free < required:
        msg = (
            f"{free} bytes free in {database.parent}, the migration of {database.name} "
            f"needs up to {required} (backup and table rebuild)"
        )
        raise NotEnoughSpaceError(msg)


def _sync(path: Path) -> None:
    """Flush a file or a directory to the disk."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_backup(database: Path, *, timeout_s: float) -> Path:
    """Copy the database as its last commit left it and return the copy's path.

    Reads on a connection of its own, so it works while the caller holds the
    write lock: the copy is the state before the caller's transaction.  Writes
    to a unique dated path (``<db>.pre-migration-YYYYMMDDTHHMMSSZ``, with a
    ``-<n>`` suffix on same-second collisions) via a ``.partial`` sibling
    renamed into place when complete, so an earlier backup is never
    overwritten.

    Raises:
        MigrationError: If the copy cannot be written.
    """
    _cleanup_stale_partials(database)
    target = _allocate_backup_path(database)
    partial = target.with_name(target.name + ".partial")
    try:
        partial.unlink(missing_ok=True)
        reader = sqlite3.connect(database, isolation_level=None, timeout=timeout_s)
        try:
            reader.execute("VACUUM INTO ?", (str(partial),))
        finally:
            reader.close()
        _sync(partial)
        os.replace(partial, target)
        _sync(target.parent)
    except (sqlite3.Error, OSError) as exc:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        msg = f"the backup {target} could not be written: {exc}"
        raise MigrationError(msg) from exc
    return target


def _is_lock_error(error: sqlite3.Error) -> bool:
    """Whether SQLite gave up waiting for a lock another connection holds."""
    name = str(getattr(error, "sqlite_errorname", ""))
    return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) and "locked" in str(error)


def run(
    database: Path,
    *,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    available: Sequence[Migration] | None = None,
    refusal: Callable[[int, int], str] = refusal_message,
    on_backup: Callable[[Path, int, Sequence[Migration]], None] | None = None,
    identity: int = STATION_APPLICATION_ID,
) -> MigrationResult:
    """Bring ``database`` to the newest version.

    Assumes nothing about the station: another database passes its own files
    (:func:`~silvasonic.core.database.schema.load_migrations`) and its own
    words for a refusal.  Writes nothing itself; the step's lines come from
    :func:`main`.

    Args:
        database: The database file; created if it does not exist.
        lock_timeout_s: How long to wait for the write lock.
        available: The migration files; the station's by default.
        refusal: Words for a database newer than the files; the station's
            by default.
        on_backup: Called with the backup, the version it holds and the
            pending files, after the backup is written and before the
            first statement.
        identity: The ``application_id`` of a database built from the
            files; the station's by default.

    Raises:
        DatabaseLockedError: If the write lock did not come in time.
        ForeignDatabaseError: If the file holds a schema without ``identity``.
        SchemaVersionError: If the database is newer than the newest file.
        NotEnoughSpaceError: If there is no room for backup and rebuild.
        MigrationError: If the backup or a file failed; nothing was changed.
    """
    steps = tuple(migrations() if available is None else available)
    backups: list[Path] = []

    def back_up(version: int, pending: Sequence[Migration]) -> None:
        check_free_space(database)
        backup = write_backup(database, timeout_s=lock_timeout_s)
        backups.append(backup)
        if on_backup is not None:
            on_backup(backup, version, pending)

    connection = sqlite3.connect(database, isolation_level=None, timeout=lock_timeout_s)
    try:
        cursor = connection.cursor()
        try:
            enable_wal(cursor, timeout_s=lock_timeout_s)
            before, after = migrate(
                connection, steps, before_apply=back_up, refusal=refusal, identity=identity
            )
            if after != before:
                # A rebuild leaves its rows in the log; move them into the file.
                with contextlib.suppress(sqlite3.Error):
                    cursor.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                msg = (
                    f"{database} stayed locked for {lock_timeout_s:g} s: another migration "
                    "step or a service holds the write lock"
                )
                raise DatabaseLockedError(msg) from exc
            raise
        finally:
            cursor.close()
    finally:
        connection.close()
    return MigrationResult(before=before, after=after, backup=backups[0] if backups else None)


def _report_backup(backup: Path, version: int, pending: Sequence[Migration]) -> None:
    """The step's line for a backup: written before the first statement runs."""
    report(
        "migrate.backup_written",
        backup=str(backup),
        size_bytes=backup.stat().st_size,
        version=version,
        pending=[migration.filename for migration in pending],
    )


def _lock_timeout(value: str) -> float:
    seconds = float(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("the lock timeout must be positive")
    return seconds


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.core.database.migrate",
        description="Bring the station database to the schema version this code ships.",
        epilog=(
            "Exit codes: 0 at this code's version, 1 failed and unchanged, 2 wrong arguments, "
            "3 locked (run again), 4 database newer than this code, 5 not enough free space."
        ),
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help=f"the database file (default: {DB_PATH_ENV})",
    )
    parser.add_argument(
        "--lock-timeout",
        type=_lock_timeout,
        default=None,
        metavar="SECONDS",
        help=(
            "how long to wait for the write lock "
            f"(default: {LOCK_TIMEOUT_ENV} or {DEFAULT_LOCK_TIMEOUT_S:g})"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None, *, available: Sequence[Migration] | None = None) -> int:
    """Run the step and return its exit code (see the module docstring)."""
    parser = _parser()
    arguments = parser.parse_args(argv)

    database: Path = arguments.database or database_path()
    lock_timeout_s: float | None = arguments.lock_timeout
    if lock_timeout_s is None:
        try:
            lock_timeout_s = _lock_timeout(
                os.environ.get(LOCK_TIMEOUT_ENV, str(DEFAULT_LOCK_TIMEOUT_S))
            )
        except ValueError, argparse.ArgumentTypeError:
            parser.error(f"{LOCK_TIMEOUT_ENV} must be a positive number of seconds")

    head = len(migrations() if available is None else available)
    context: dict[str, object] = {"database": str(database), "expected": head}

    def failed(event: str, code: int, error: Exception, **fields: object) -> int:
        report(event, "error", error=str(error), exit_code=code, **context, **fields)
        return code

    try:
        result = run(
            database, lock_timeout_s=lock_timeout_s, available=available, on_backup=_report_backup
        )
    except DatabaseLockedError as exc:
        return failed("migrate.locked", EXIT_LOCKED, exc)
    except ForeignDatabaseError as exc:
        return failed(
            "migrate.database_foreign",
            EXIT_FOREIGN,
            exc,
            found=exc.found,
            application_id=exc.application_id,
        )
    except SchemaVersionError as exc:
        return failed("migrate.database_newer", EXIT_NEWER, exc, found=exc.found)
    except NotEnoughSpaceError as exc:
        return failed("migrate.not_enough_space", EXIT_NO_SPACE, exc)
    except (MigrationError, sqlite3.Error, OSError) as exc:
        return failed("migrate.failed", EXIT_FAILED, exc)

    if result.before == result.after:
        report("migrate.nothing_pending", version=result.after, **context)
    elif result.before == 0:
        report("migrate.created", version=result.after, **context)
    else:
        report(
            "migrate.migrated",
            before=result.before,
            version=result.after,
            backup=str(result.backup) if result.backup else None,
            **context,
        )
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover — entry point
    raise SystemExit(main())
