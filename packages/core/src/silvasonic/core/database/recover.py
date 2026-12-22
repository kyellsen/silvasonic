"""Pre-migration database recovery step (ADR-0056 §2.4).

::

    python -m silvasonic.core.database.recover [--database PATH] [--lock-timeout SECONDS]

Runs as ``silvasonic-database-recover.service`` (unprivileged ``User=silvasonic``,
before ``silvasonic-database-migrate.service`` and all five SQLite DB-client
services) at every boot and rollback.

Compares this release's schema head ``H`` with the database's ``PRAGMA
user_version`` ``V``:

*   No database file: does nothing, exits 0 (unless a durable pending-restore
    marker from an interrupted ``os.rename`` fallback needs completion).
*   ``V <= H``: finalizes any interrupted restore recorded in the pending
    marker, otherwise does nothing (whatever ``migration-journal.json`` holds)
    and exits 0; going forward is the migration unit's job.
*   ``V > H``: selects the **single candidate** from ``migration-journal.json``
    — the highest-numbered (``seq``) ``migration`` entry whose ``to_version == V``
    (treating ``intent`` at ``V`` as applied; never searching older entries and
    never substituting an unrecorded backup).  If that candidate is unspent,
    not on ``hold``, started from ``from_version <= H``, and its backup is a
    verified regular station database in the same directory at ``from_version``,
    writes a durable pending-restore marker, sets the newer database and its
    ``-wal``/``-shm`` sidecars aside under a dated name, copies the backup into
    place durably, verifies the restored version, appends a ``restore`` entry
    spending the candidate, and clears the pending marker.
*   Anything else with ``V > H``: refuses with a dedicated exit code and one
    JSON log line stating what resolves the refusal.

This step never deletes user, backup, or set-aside files, never migrates, never
downgrades a schema, and never touches a recording or Recorder.  Only its own
transient temporary copy and pending-restore marker are cleaned up.

Exit codes:

====  =====================================================================
0     No database, ``V <= H`` (nothing to do), or database restored.
1     Unexpected I/O, SQLite, or internal failure during recovery.
2     Wrong CLI arguments.
3     Locked: another process holds the write lock on the database (at ``V > H``).
5     Not enough free space for the copy by the migration step's rule.
6     Foreign or non-regular database file at ``V > H``.
10    No candidate: ``V > H`` and no journal entry has ``to_version == V``
      (or ``migration-journal.json`` is missing).
11    Candidate spent: the newest entry for ``V`` was already spent by a
      ``restore`` entry (one-candidate rule; never falls back).
12    Candidate on hold: ``hold`` is set (``rollback --keep-database``).
13    Candidate started above ``H``: restoring would still leave ``V > H``.
14    Candidate backup invalid: missing, symlink, non-regular, wrong
      ``user_version``, wrong ``application_id``, or corrupt SQLite file.
15    Invalid or unsupported ``migration-journal.json`` while ``V > H``.
====  =====================================================================
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import secrets
import shutil
import sqlite3
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from silvasonic.core.database.location import DB_PATH_ENV, database_path
from silvasonic.core.database.migrate import (
    SET_ASIDE_SUFFIX,
    JournalError,
    _cleanup_stale_journal_temps,
    _current_release,
    _is_lock_error,
    _is_regular_file,
    _next_seq,
    _sync,
    is_bare_filename,
    pending_restore_path,
    read_journal,
    read_pending_restore,
    required_space,
    write_journal_durable,
)
from silvasonic.core.database.schema import (
    STATION_APPLICATION_ID,
    Migration,
    application_id,
    migrations,
    user_version,
)

SERVICE_NAME = "database-recover"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_LOCKED = 3
EXIT_NO_SPACE = 5
EXIT_FOREIGN = 6
EXIT_NO_CANDIDATE = 10
EXIT_CANDIDATE_SPENT = 11
EXIT_CANDIDATE_HOLD = 12
EXIT_CANDIDATE_ABOVE_HEAD = 13
EXIT_BACKUP_INVALID = 14
EXIT_JOURNAL_INVALID = 15

LOCK_TIMEOUT_ENV = "SILVASONIC_DB_RECOVER_LOCK_TIMEOUT_S"
DEFAULT_LOCK_TIMEOUT_S = 30.0

_COPY_CHUNK_BYTES = 1024 * 1024


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def report(event: str, level: str = "info", /, **fields: object) -> None:
    """Write one event as a JSON line matching the services' log schema."""
    record = {
        "event": event,
        "level": level,
        "service": SERVICE_NAME,
        "timestamp": _utc_now_iso(),
        **fields,
    }
    print(json.dumps(record), flush=True)


class RecoverRefusalError(RuntimeError):
    """A structured refusal with its own exit code and resolution guidance."""

    def __init__(
        self,
        event: str,
        exit_code: int,
        message: str,
        *,
        resolution: str,
        fields: dict[str, object] | None = None,
    ) -> None:
        """Store refusal metadata alongside the operator resolution message."""
        self.event = event
        self.exit_code = exit_code
        self.resolution = resolution
        self.fields = dict(fields) if fields else {}
        super().__init__(f"{message}. Resolution: {resolution}")


@dataclass(frozen=True)
class RecoverResult:
    """Outcome of a successful :func:`run` invocation."""

    #: ``"no_database"``, ``"nothing_to_do"``, or ``"restored"``.
    action: str
    before: int | None
    after: int | None
    head: int
    backup: Path | None = None
    set_aside: Path | None = None
    spends_seq: int | None = None


_pending_restore_path = pending_restore_path
_read_pending_restore = read_pending_restore


def _cleanup_stale_recover_temps(database: Path) -> None:
    """Remove leftover ``.<db>.recover.*`` temp copies from a killed prior run."""
    with contextlib.suppress(OSError):
        for leftover in database.parent.glob(f".{database.name}.recover.*"):
            if _is_regular_file(leftover):
                with contextlib.suppress(OSError):
                    leftover.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        for leftover in database.parent.glob(f".{database.name}.recover-pending.tmp.*"):
            if _is_regular_file(leftover):
                with contextlib.suppress(OSError):
                    leftover.unlink(missing_ok=True)


def _write_pending_restore(database: Path, record: dict[str, Any]) -> Path:
    """Durably write the pending-restore marker before swapping ``database``."""
    target = _pending_restore_path(database)
    tmp_path = database.with_name(
        f".{database.name}.recover-pending.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    )
    payload = (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    replaced = False
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        os.replace(tmp_path, target)
        replaced = True
        _sync(target.parent)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
    return target


def _clear_pending_restore(database: Path) -> None:
    """Remove the pending-restore marker and fsync its parent directory."""
    path = _pending_restore_path(database)
    if _is_regular_file(path):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
            _sync(path.parent)


def _exists_in_dir(name: str, dir_fd: int) -> bool:
    try:
        os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    return True


def _allocate_set_aside_name(db_name: str, dir_fd: int) -> str:
    """Pick a unique dated set-aside filename inside ``dir_fd``."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{db_name}{SET_ASIDE_SUFFIX}-{stamp}"
    candidate = base
    counter = 1
    while (
        _exists_in_dir(candidate, dir_fd)
        or _exists_in_dir(candidate + "-wal", dir_fd)
        or _exists_in_dir(candidate + "-shm", dir_fd)
    ):
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate


def _sqlite_readonly_uri(path: Path) -> str:
    return f"file:{quote(str(path), safe='/')}?mode=ro"


def _read_database_readonly(
    database: Path, *, lock_timeout_s: float
) -> tuple[int, int, bool] | None:
    """Inspect ``(user_version, application_id, is_symlink)`` without taking a write lock.

    Returns ``None`` when ``database`` does not exist at all.  Follows symlinks
    when reading so a symlinked database at ``V <= H`` succeeds (matching
    ``migrate.py``), while returning ``is_symlink=True`` so ``V > H`` still
    refuses to rename or replace a symlink.
    """
    try:
        lst = os.lstat(database)
    except FileNotFoundError:
        return None
    except OSError as exc:
        msg = f"cannot stat database {database}: {exc}"
        raise RuntimeError(msg) from exc

    is_symlink = stat.S_ISLNK(lst.st_mode)
    try:
        st = os.stat(database) if is_symlink else lst
    except FileNotFoundError as exc:
        raise RecoverRefusalError(
            "recover.database_foreign",
            EXIT_FOREIGN,
            f"database path {database} is a dangling symbolic link",
            resolution="replace the broken database symlink with the real station SQLite file",
        ) from exc
    except OSError as exc:
        msg = f"cannot stat database {database}: {exc}"
        raise RuntimeError(msg) from exc

    if not stat.S_ISREG(st.st_mode):
        raise RecoverRefusalError(
            "recover.database_foreign",
            EXIT_FOREIGN,
            f"database path {database} is not a regular file",
            resolution="replace the non-regular database path with the real station SQLite file",
        )

    connection = sqlite3.connect(
        _sqlite_readonly_uri(database), uri=True, isolation_level=None, timeout=lock_timeout_s
    )
    try:
        cursor = connection.cursor()
        try:
            version = user_version(cursor)
            app_id = application_id(cursor)
            return version, app_id, is_symlink
        finally:
            cursor.close()
    finally:
        connection.close()


def _acquire_write_lock_and_reread(database: Path, *, lock_timeout_s: float) -> tuple[int, int]:
    """Verify no writer holds the write lock at ``V > H`` and re-read version/identity."""
    connection = sqlite3.connect(database, isolation_level=None, timeout=lock_timeout_s)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            try:
                version = user_version(cursor)
                app_id = application_id(cursor)
            finally:
                with contextlib.suppress(sqlite3.Error):
                    cursor.execute("ROLLBACK")
            return version, app_id
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                raise RecoverRefusalError(
                    "recover.locked",
                    EXIT_LOCKED,
                    f"{database} stayed locked for {lock_timeout_s:g} s: "
                    "another process holds the write lock",
                    resolution="stop database clients or wait for the active step, then re-run",
                ) from exc
            raise
        finally:
            cursor.close()
    finally:
        connection.close()


def _finalize_pending_restore(
    database: Path,
    pending: dict[str, Any],
    *,
    head: int,
    fault_hook: Callable[[str], None] | None = None,
) -> RecoverResult | None:
    """Append the ``restore`` entry for an interrupted post-swap restore and clean up.

    Returns a ``RecoverResult(action="restored", ...)`` if the ``restore`` entry
    was newly appended, or ``None`` if it had already been recorded (caller
    proceeds to ``nothing_to_do``).
    """
    _cleanup_stale_recover_temps(database)
    _cleanup_stale_journal_temps(database)

    doc = read_journal(database, missing_ok=False)
    entries: list[dict[str, Any]] = list(doc["entries"])
    spends_seq = int(pending["spends_seq"])
    set_aside_name = str(pending["set_aside"])

    already_recorded = any(
        e.get("kind") == "restore"
        and int(e["spends_seq"]) == spends_seq
        and str(e["set_aside"]) == set_aside_name
        for e in entries
    )
    if already_recorded:
        _clear_pending_restore(database)
        return None

    restore_entry = {
        "seq": _next_seq(entries),
        "kind": "restore",
        "spends_seq": spends_seq,
        "from_version": int(pending["from_version"]),
        "to_version": int(pending["to_version"]),
        "backup": str(pending["backup"]),
        "set_aside": set_aside_name,
        "release": pending.get("release"),
        "recorded_at": str(pending["recorded_at"]),
    }
    write_journal_durable(
        database,
        {**doc, "entries": [*entries, restore_entry]},
        fault_hook=fault_hook,
        before_replace_stage="recover.before_journal_write",
        after_write_stage="recover.after_journal_write",
    )
    _clear_pending_restore(database)
    return RecoverResult(
        action="restored",
        before=int(pending["from_version"]),
        after=int(pending["to_version"]),
        head=head,
        backup=database.parent / str(pending["backup"]),
        set_aside=database.parent / set_aside_name,
        spends_seq=spends_seq,
    )


def _verify_backup(
    database: Path,
    candidate: dict[str, Any],
    *,
    identity: int,
) -> tuple[Path, os.stat_result]:
    """Verify the candidate's backup file exists, is regular, and matches recorded version."""
    backup_name = candidate["backup"]
    expected_version = int(candidate["from_version"])
    seq = int(candidate["seq"])

    if not is_bare_filename(backup_name):
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"candidate entry seq={seq} backup name {backup_name!r} is outside {database.parent}",
            resolution=(
                f"start the release that wrote version {candidate['to_version']} "
                "or repair the journal backup reference"
            ),
            fields={"candidate_seq": seq, "backup": str(backup_name)},
        )

    backup_path = database.parent / backup_name
    try:
        st = os.lstat(backup_path)
    except FileNotFoundError as exc:
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"candidate entry seq={seq} backup {backup_path} is missing",
            resolution=(
                f"start the release that wrote version {candidate['to_version']} "
                f"or restore a verified version {expected_version} backup manually"
            ),
            fields={"candidate_seq": seq, "backup": str(backup_path)},
        ) from exc
    except OSError as exc:
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"cannot stat candidate entry seq={seq} backup {backup_path}: {exc}",
            resolution=f"check permissions on {backup_path} or start the newer release",
            fields={"candidate_seq": seq, "backup": str(backup_path)},
        ) from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"candidate entry seq={seq} backup {backup_path} is a symlink or not a regular file",
            resolution=(
                f"remove the non-regular backup path or start the release that wrote "
                f"version {candidate['to_version']}"
            ),
            fields={"candidate_seq": seq, "backup": str(backup_path)},
        )

    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(backup_path), uri=True, isolation_level=None)
        try:
            cur = conn.cursor()
            try:
                found_version = user_version(cur)
                found_app_id = application_id(cur)
            finally:
                cur.close()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"candidate entry seq={seq} backup {backup_path} cannot be opened as SQLite: {exc}",
            resolution=(
                f"start the release that wrote version {candidate['to_version']} "
                "or provide a verified backup"
            ),
            fields={"candidate_seq": seq, "backup": str(backup_path)},
        ) from exc

    if found_app_id != identity:
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"candidate entry seq={seq} backup {backup_path} has application_id "
            f"{found_app_id:#x}, expected {identity:#x}",
            resolution=(
                f"start the release that wrote version {candidate['to_version']} "
                "or restore a verified station backup"
            ),
            fields={
                "candidate_seq": seq,
                "backup": str(backup_path),
                "application_id": found_app_id,
            },
        )

    if found_version != expected_version:
        raise RecoverRefusalError(
            "recover.backup_invalid",
            EXIT_BACKUP_INVALID,
            f"candidate entry seq={seq} backup {backup_path} reports user_version "
            f"{found_version}, expected {expected_version}",
            resolution=(
                f"start the release that wrote version {candidate['to_version']} "
                f"or restore a verified version {expected_version} backup"
            ),
            fields={
                "candidate_seq": seq,
                "backup": str(backup_path),
                "backup_version": found_version,
                "expected_backup_version": expected_version,
            },
        )

    return backup_path, st


def _copy_and_swap_database(
    database: Path,
    backup_name: str,
    *,
    spends_seq: int,
    from_version: int,
    to_version: int,
    release: str | None,
    reuse_set_aside_name: str | None = None,
    reuse_recorded_at: str | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> tuple[Path, str]:
    """Copy ``backup_name`` into place durably, setting ``database`` and sidecars aside."""
    _cleanup_stale_recover_temps(database)
    db_dir = database.parent
    db_name = database.name
    dir_fd = os.open(db_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{db_name}.recover.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    recorded_at = _utc_now_iso()
    try:
        st_db = os.lstat(db_name, dir_fd=dir_fd)
        if stat.S_ISLNK(st_db.st_mode) or not stat.S_ISREG(st_db.st_mode):
            raise RecoverRefusalError(
                "recover.database_foreign",
                EXIT_FOREIGN,
                f"refusing non-regular database file {database}",
                resolution="inspect the database path and replace it with a regular SQLite file",
            )
        orig_mode = st_db.st_mode & 0o777
        orig_gid = st_db.st_gid

        b_fd = os.open(backup_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            b_st = os.fstat(b_fd)
            if not stat.S_ISREG(b_st.st_mode):
                raise RecoverRefusalError(
                    "recover.backup_invalid",
                    EXIT_BACKUP_INVALID,
                    f"backup {db_dir / backup_name} is not a regular file",
                    resolution="start the newer release or provide a verified regular backup file",
                )
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                orig_mode & 0o600,
                dir_fd=dir_fd,
            )
            try:
                with os.fdopen(b_fd, "rb") as src_fh, os.fdopen(tmp_fd, "wb") as dst_fh:
                    b_fd = -1
                    tmp_fd = -1
                    while True:
                        chunk = src_fh.read(_COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    if os.fstat(dst_fh.fileno()).st_gid != orig_gid:
                        with contextlib.suppress(PermissionError):
                            os.fchown(dst_fh.fileno(), -1, orig_gid)
                    os.fchmod(dst_fh.fileno(), orig_mode)
                    os.fsync(dst_fh.fileno())
            finally:
                if tmp_fd >= 0:
                    os.close(tmp_fd)
        finally:
            if b_fd >= 0:
                os.close(b_fd)

        if fault_hook is not None:
            fault_hook("recover.after_copy_tmp")

        # Review 3 L1: when re-running after a kill between sidecar move and replace,
        # reuse the pending marker's set-aside name so already-moved ``-wal``/``-shm``
        # stay paired with the filename recorded in the ``restore`` entry.
        already_linked = False
        if reuse_set_aside_name is not None and is_bare_filename(reuse_set_aside_name):
            if _exists_in_dir(reuse_set_aside_name, dir_fd):
                st_sa = os.lstat(reuse_set_aside_name, dir_fd=dir_fd)
                if (
                    not stat.S_ISLNK(st_sa.st_mode)
                    and stat.S_ISREG(st_sa.st_mode)
                    and st_sa.st_dev == st_db.st_dev
                    and st_sa.st_ino == st_db.st_ino
                ):
                    set_aside_name = reuse_set_aside_name
                    already_linked = True
                else:
                    set_aside_name = _allocate_set_aside_name(db_name, dir_fd)
            else:
                set_aside_name = reuse_set_aside_name
        else:
            set_aside_name = _allocate_set_aside_name(db_name, dir_fd)

        if reuse_recorded_at is not None and set_aside_name == reuse_set_aside_name:
            recorded_at = reuse_recorded_at

        # Durable pending-restore marker written BEFORE swapping so a crash after
        # os.replace still finalizes the restore entry on next boot (review M1).
        _write_pending_restore(
            database,
            {
                "spends_seq": spends_seq,
                "from_version": from_version,
                "to_version": to_version,
                "backup": backup_name,
                "set_aside": set_aside_name,
                "release": release,
                "recorded_at": recorded_at,
            },
        )

        # Hard-link first so ``db_name`` never ceases to exist across a power cut.
        if not already_linked:
            try:
                os.link(db_name, set_aside_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                    raise
                os.rename(db_name, set_aside_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

        if fault_hook is not None:
            fault_hook("recover.after_link_set_aside")

        for suffix in ("-wal", "-shm"):
            side = db_name + suffix
            if not _exists_in_dir(side, dir_fd):
                continue
            st_side = os.lstat(side, dir_fd=dir_fd)
            if stat.S_ISLNK(st_side.st_mode) or not stat.S_ISREG(st_side.st_mode):
                raise RecoverRefusalError(
                    "recover.database_foreign",
                    EXIT_FOREIGN,
                    f"refusing non-regular SQLite sidecar {db_dir / side}",
                    resolution="inspect the SQLite sidecar path and remove any unexpected symlink",
                )
            dst_side = set_aside_name + suffix
            if _exists_in_dir(dst_side, dir_fd):
                # Previous run already moved the live sidecar to ``dst_side``; never clobber it.
                with contextlib.suppress(OSError):
                    os.unlink(side, dir_fd=dir_fd)
            else:
                os.rename(side, dst_side, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

        if fault_hook is not None:
            fault_hook("recover.after_move_sidecars")

        os.replace(tmp_name, db_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)

    if fault_hook is not None:
        fault_hook("recover.after_replace_db")

    return db_dir / set_aside_name, recorded_at


def _complete_missing_db_pending_restore(
    database: Path,
    pending: dict[str, Any],
    *,
    head: int,
    identity: int,
    fault_hook: Callable[[str], None] | None = None,
    on_finalize_error: Callable[[Exception], None] | None = None,
) -> RecoverResult:
    """Finish an interrupted ``os.rename``-fallback restore when ``database`` is absent (M1)."""
    target_version = int(pending["to_version"])
    from_version = int(pending["from_version"])
    spends_seq = int(pending["spends_seq"])
    backup_name = str(pending["backup"])
    set_aside_name = str(pending["set_aside"])

    if target_version > head:
        raise RecoverRefusalError(
            "recover.candidate_above_head",
            EXIT_CANDIDATE_ABOVE_HEAD,
            f"interrupted restore pending entry seq={spends_seq} targets version {target_version}, "
            f"which is newer than this code ({head})",
            resolution=(
                f"start a release whose schema head is at least {target_version} "
                f"or restore a verified version {head} backup manually"
            ),
            fields={
                "candidate_seq": spends_seq,
                "candidate_from_version": target_version,
            },
        )

    backup_path, backup_st = _verify_backup(
        database,
        {
            "seq": spends_seq,
            "from_version": target_version,
            "to_version": from_version,
            "backup": backup_name,
        },
        identity=identity,
    )

    db_dir = database.parent
    set_aside_path = db_dir / set_aside_name
    required = max(backup_st.st_size, required_space(set_aside_path))
    free = shutil.disk_usage(db_dir).free
    if free < required:
        raise RecoverRefusalError(
            "recover.not_enough_space",
            EXIT_NO_SPACE,
            f"{free} bytes free in {db_dir}, finishing interrupted restore of {backup_name} "
            f"needs at least {required} bytes",
            resolution=f"free space in {db_dir} and re-run database recovery",
            fields={"free_bytes": free, "required_bytes": required},
        )

    _cleanup_stale_recover_temps(database)
    db_name = database.name
    dir_fd = os.open(db_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{db_name}.recover.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        orig_mode = 0o644
        orig_gid: int | None = None
        if _exists_in_dir(set_aside_name, dir_fd):
            st_sa = os.lstat(set_aside_name, dir_fd=dir_fd)
            if not stat.S_ISLNK(st_sa.st_mode) and stat.S_ISREG(st_sa.st_mode):
                orig_mode = st_sa.st_mode & 0o777
                orig_gid = st_sa.st_gid

        b_fd = os.open(backup_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            b_st = os.fstat(b_fd)
            if not stat.S_ISREG(b_st.st_mode):
                raise RecoverRefusalError(
                    "recover.backup_invalid",
                    EXIT_BACKUP_INVALID,
                    f"backup {backup_path} is not a regular file",
                    resolution="start the newer release or provide a verified regular backup file",
                )
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                orig_mode & 0o600,
                dir_fd=dir_fd,
            )
            try:
                with os.fdopen(b_fd, "rb") as src_fh, os.fdopen(tmp_fd, "wb") as dst_fh:
                    b_fd = -1
                    tmp_fd = -1
                    while True:
                        chunk = src_fh.read(_COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    if orig_gid is not None and os.fstat(dst_fh.fileno()).st_gid != orig_gid:
                        with contextlib.suppress(PermissionError):
                            os.fchown(dst_fh.fileno(), -1, orig_gid)
                    os.fchmod(dst_fh.fileno(), orig_mode)
                    os.fsync(dst_fh.fileno())
            finally:
                if tmp_fd >= 0:
                    os.close(tmp_fd)
        finally:
            if b_fd >= 0:
                os.close(b_fd)

        for suffix in ("-wal", "-shm"):
            side = db_name + suffix
            if not _exists_in_dir(side, dir_fd):
                continue
            st_side = os.lstat(side, dir_fd=dir_fd)
            if stat.S_ISLNK(st_side.st_mode) or not stat.S_ISREG(st_side.st_mode):
                raise RecoverRefusalError(
                    "recover.database_foreign",
                    EXIT_FOREIGN,
                    f"refusing non-regular SQLite sidecar {db_dir / side}",
                    resolution="inspect the SQLite sidecar path and remove any unexpected symlink",
                )
            dst_side = set_aside_name + suffix
            if not _exists_in_dir(dst_side, dir_fd):
                os.rename(side, dst_side, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

        os.replace(tmp_name, db_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)

    verify_conn = sqlite3.connect(_sqlite_readonly_uri(database), uri=True, isolation_level=None)
    try:
        cur = verify_conn.cursor()
        try:
            restored_version = user_version(cur)
            restored_app_id = application_id(cur)
        finally:
            cur.close()
    finally:
        verify_conn.close()

    if restored_version != target_version or restored_app_id != identity:
        msg = (
            f"restored database {database} verified as version={restored_version}, "
            f"application_id={restored_app_id:#x}, expected version={target_version}, "
            f"application_id={identity:#x}"
        )
        raise RuntimeError(msg)

    try:
        finalized = _finalize_pending_restore(database, pending, head=head, fault_hook=fault_hook)
        if finalized is not None:
            return finalized
    except (OSError, JournalError) as exc:
        if on_finalize_error is not None:
            on_finalize_error(exc)

    return RecoverResult(
        action="restored",
        before=from_version,
        after=restored_version,
        head=head,
        backup=backup_path,
        set_aside=set_aside_path,
        spends_seq=spends_seq,
    )


def run(
    database: Path,
    *,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    available: Sequence[Migration] | None = None,
    identity: int = STATION_APPLICATION_ID,
    release: str | None = None,
    fault_hook: Callable[[str], None] | None = None,
    on_finalize_error: Callable[[Exception], None] | None = None,
) -> RecoverResult:
    """Execute the ADR-0056 §2.4 recovery decision table on ``database``."""
    steps = tuple(migrations() if available is None else available)
    head = len(steps)

    inspected = _read_database_readonly(database, lock_timeout_s=lock_timeout_s)
    pending = _read_pending_restore(database)

    if inspected is None:
        if pending is not None:
            return _complete_missing_db_pending_restore(
                database,
                pending,
                head=head,
                identity=identity,
                fault_hook=fault_hook,
                on_finalize_error=on_finalize_error,
            )
        return RecoverResult(action="no_database", before=None, after=None, head=head)

    version, app_id, is_symlink = inspected
    if version <= head:
        if pending is not None:
            if int(pending["to_version"]) == version:
                try:
                    finalized = _finalize_pending_restore(
                        database, pending, head=head, fault_hook=fault_hook
                    )
                    if finalized is not None:
                        return finalized
                except (OSError, JournalError) as exc:
                    # ADR-0056 §2.4 row 2: V <= H must succeed whatever the journal holds (L2).
                    if on_finalize_error is not None:
                        on_finalize_error(exc)
            else:
                _clear_pending_restore(database)
        return RecoverResult(action="nothing_to_do", before=version, after=version, head=head)

    if is_symlink:
        raise RecoverRefusalError(
            "recover.database_foreign",
            EXIT_FOREIGN,
            f"database path {database} is a symbolic link (at version {version} > {head})",
            resolution=(
                "replace the symlinked database path with the real station SQLite file "
                f"or start the release that wrote version {version}"
            ),
            fields={"found": version},
        )

    # Take BEGIN IMMEDIATE only when V > H so V <= H never fails on a concurrent lock (L6).
    version, app_id = _acquire_write_lock_and_reread(database, lock_timeout_s=lock_timeout_s)
    if version <= head:
        return RecoverResult(action="nothing_to_do", before=version, after=version, head=head)

    if app_id != identity:
        raise RecoverRefusalError(
            "recover.database_foreign",
            EXIT_FOREIGN,
            f"database at version {version} has application_id {app_id:#x}, expected {identity:#x}",
            resolution=(
                "move the foreign database file aside under a dated name and restart "
                "so the station creates a fresh database"
            ),
            fields={"found": version, "application_id": app_id},
        )

    try:
        doc = read_journal(database, missing_ok=False)
    except FileNotFoundError as exc:
        raise RecoverRefusalError(
            "recover.no_candidate",
            EXIT_NO_CANDIDATE,
            f"database version {version} is newer than this code ({head}) and "
            "no migration-journal.json exists",
            resolution=(
                f"start the release that wrote version {version}, or restore a "
                f"verified version {head} backup manually"
            ),
            fields={"found": version},
        ) from exc
    except JournalError as exc:
        raise RecoverRefusalError(
            "recover.journal_invalid",
            EXIT_JOURNAL_INVALID,
            str(exc),
            resolution=(
                f"inspect and repair migration-journal.json, or start the release "
                f"that wrote version {version}"
            ),
            fields={"found": version},
        ) from exc

    entries: list[dict[str, Any]] = list(doc["entries"])
    spent_seqs = {int(e["spends_seq"]) for e in entries if e["kind"] == "restore"}
    matching = [e for e in entries if e["kind"] == "migration" and int(e["to_version"]) == version]
    if not matching:
        raise RecoverRefusalError(
            "recover.no_candidate",
            EXIT_NO_CANDIDATE,
            f"database version {version} is newer than this code ({head}) and "
            f"no journal entry targets version {version}",
            resolution=(
                f"start the release that wrote version {version}, or restore a "
                f"verified version {head} backup manually"
            ),
            fields={"found": version},
        )

    # One-candidate rule: highest seq targeting V, never searching older entries.
    candidate = max(matching, key=lambda e: int(e["seq"]))
    cand_seq = int(candidate["seq"])
    cand_from = int(candidate["from_version"])

    if cand_seq in spent_seqs:
        raise RecoverRefusalError(
            "recover.candidate_spent",
            EXIT_CANDIDATE_SPENT,
            f"candidate migration entry seq={cand_seq} for version {version} "
            "was already spent by an earlier restore",
            resolution=(
                f"start the release that wrote version {version}, or restore a "
                "verified backup manually (older backups are never substituted)"
            ),
            fields={"found": version, "candidate_seq": cand_seq},
        )

    if bool(candidate.get("hold", False)):
        raise RecoverRefusalError(
            "recover.candidate_hold",
            EXIT_CANDIDATE_HOLD,
            f"candidate migration entry seq={cand_seq} for version {version} is on hold",
            resolution=(
                f"start the release that wrote version {version}, or clear 'hold' "
                "in migration-journal.json if you intend to restore the backup"
            ),
            fields={"found": version, "candidate_seq": cand_seq},
        )

    if cand_from > head:
        raise RecoverRefusalError(
            "recover.candidate_above_head",
            EXIT_CANDIDATE_ABOVE_HEAD,
            f"candidate migration entry seq={cand_seq} started from version {cand_from}, "
            f"which is still newer than this code ({head})",
            resolution=(
                f"start a release whose schema head is at least {cand_from} "
                f"(or {version}), or restore a verified version {head} backup manually"
            ),
            fields={
                "found": version,
                "candidate_seq": cand_seq,
                "candidate_from_version": cand_from,
            },
        )

    backup_path, backup_st = _verify_backup(database, candidate, identity=identity)

    required = max(backup_st.st_size, required_space(database))
    free = shutil.disk_usage(database.parent).free
    if free < required:
        raise RecoverRefusalError(
            "recover.not_enough_space",
            EXIT_NO_SPACE,
            f"{free} bytes free in {database.parent}, restoring {backup_path.name} "
            f"needs at least {required} bytes",
            resolution=f"free space in {database.parent} and re-run database recovery",
            fields={
                "found": version,
                "free_bytes": free,
                "required_bytes": required,
            },
        )

    reuse_set_aside_name: str | None = None
    reuse_recorded_at: str | None = None
    if (
        pending is not None
        and int(pending["spends_seq"]) == cand_seq
        and int(pending["from_version"]) == version
        and int(pending["to_version"]) == cand_from
        and str(pending["backup"]) == backup_path.name
    ):
        reuse_set_aside_name = str(pending["set_aside"])
        reuse_recorded_at = str(pending["recorded_at"])
    elif pending is not None:
        _clear_pending_restore(database)

    resolved_release = _current_release(release)
    set_aside, recorded_at = _copy_and_swap_database(
        database,
        backup_path.name,
        spends_seq=cand_seq,
        from_version=version,
        to_version=cand_from,
        release=resolved_release,
        reuse_set_aside_name=reuse_set_aside_name,
        reuse_recorded_at=reuse_recorded_at,
        fault_hook=fault_hook,
    )

    # Verify restored database version and identity before appending the restore entry.
    verify_conn = sqlite3.connect(_sqlite_readonly_uri(database), uri=True, isolation_level=None)
    try:
        cur = verify_conn.cursor()
        try:
            restored_version = user_version(cur)
            restored_app_id = application_id(cur)
        finally:
            cur.close()
    finally:
        verify_conn.close()

    if restored_version != cand_from or restored_app_id != identity:
        msg = (
            f"restored database {database} verified as version={restored_version}, "
            f"application_id={restored_app_id:#x}, expected version={cand_from}, "
            f"application_id={identity:#x}"
        )
        raise RuntimeError(msg)

    restore_entry = {
        "seq": _next_seq(entries),
        "kind": "restore",
        "spends_seq": cand_seq,
        "from_version": version,
        "to_version": restored_version,
        "backup": backup_path.name,
        "set_aside": set_aside.name,
        "release": resolved_release,
        "recorded_at": recorded_at,
    }
    write_journal_durable(
        database,
        {**doc, "entries": [*entries, restore_entry]},
        fault_hook=fault_hook,
        before_replace_stage="recover.before_journal_write",
        after_write_stage="recover.after_journal_write",
    )
    _clear_pending_restore(database)

    return RecoverResult(
        action="restored",
        before=version,
        after=restored_version,
        head=head,
        backup=backup_path,
        set_aside=set_aside,
        spends_seq=cand_seq,
    )


def _lock_timeout(value: str) -> float:
    seconds = float(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("the lock timeout must be positive")
    return seconds


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m silvasonic.core.database.recover",
        description=(
            "Restore the station database from the migration journal when it is newer "
            "than this release's schema head."
        ),
        epilog=(
            "Exit codes: 0 ok/restored, 1 failed, 2 usage, 3 locked, 5 no space, "
            "6 foreign DB, 10 no candidate, 11 candidate spent, 12 candidate hold, "
            "13 candidate above head, 14 backup invalid, 15 journal invalid."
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
    """Run database recovery and return its exit code."""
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

    def report_finalize_error(error: Exception) -> None:
        report("recover.pending_finalize_failed", "warning", error=str(error), **context)

    try:
        result = run(
            database,
            lock_timeout_s=lock_timeout_s,
            available=available,
            on_finalize_error=report_finalize_error,
        )
    except RecoverRefusalError as exc:
        report(
            exc.event,
            "error",
            error=str(exc),
            resolution=exc.resolution,
            exit_code=exc.exit_code,
            **context,
            **exc.fields,
        )
        return exc.exit_code
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        report(
            "recover.failed",
            "error",
            error=str(exc),
            resolution="inspect the database directory and logs, then re-run recovery",
            exit_code=EXIT_FAILED,
            **context,
        )
        return EXIT_FAILED

    if result.action == "no_database":
        report("recover.no_database", **context)
    elif result.action == "nothing_to_do":
        report("recover.nothing_to_do", version=result.after, **context)
    else:
        report(
            "recover.restored",
            before=result.before,
            version=result.after,
            backup=str(result.backup) if result.backup else None,
            set_aside=str(result.set_aside) if result.set_aside else None,
            spends_seq=result.spends_seq,
            **context,
        )
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover — entry point
    raise SystemExit(main())
