"""The migration step: bring the station database to this code's schema (ADR-0039, ADR-0056).

::

    python -m silvasonic.core.database.migrate [--database PATH] [--lock-timeout SECONDS]
    python -m silvasonic.core.database.migrate --prune-set-aside [--database PATH]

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
    space, writes a dated backup with ``VACUUM INTO``
    (``<db>.pre-migration-<YYYYMMDDTHHMMSSZ>``), and writes a durable
    ``intent`` entry to ``migration-journal.json`` beside the database
    (temporary file, ``fsync``, rename, directory ``fsync``) before the
    migrating transaction commits.  A journal that cannot be written fails
    the migration before it commits.
4.  Applies every pending file and commits once.  If anything fails, the
    database is as it was.
5.  Marks the journal entry ``applied`` durably and prunes older pre-migration
    backups in journal order (removing entries from the journal before
    unlinking their files, keeping the three highest-numbered committed
    migration entries and removing superseded uncommitted ``intent`` entries).

A file that does not exist is created at the newest version; there is
nothing to back up and nothing is written to the journal.  A run with
nothing pending writes nothing to the journal.

``--prune-set-aside`` runs set-aside pruning as a separate entry point after a
completed update: it keeps the one set-aside database named by the highest
``restore`` entry whose file exists (or the newest unnamed one if no entry
names an existing file) and removes older set-aside databases with their
``-wal`` and ``-shm`` sidecars.

Exit codes, for whoever calls the step:

====  =====================================================================
0     The database is at this code's version: created, migrated, or
      nothing was pending (or ``--prune-set-aside`` finished).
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
import datetime as _dt
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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

RELEASE_VERSION_ENV = "SILVASONIC_RELEASE_VERSION"

BACKUP_SUFFIX = ".pre-migration"
SET_ASIDE_SUFFIX = ".rollback"
JOURNAL_FILENAME = "migration-journal.json"
JOURNAL_CONTRACT_VERSION = 1
BACKUP_KEEP_COUNT = 3

#: Free space the step asks for, as a multiple of the database with its
#: write-ahead log: one for the backup, and for a rebuild of its largest
#: table up to one in the log and one as growth of the file (ADR-0039 §3).
SPACE_FACTOR = 3

_BARE_FILENAME_RE = re.compile(
    r"\A(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)\Z"
)
_STAMP_SUFFIX_RE = re.compile(r"\A([0-9]{8}T[0-9]{6}Z)(?:-([0-9]+))?\Z")
_RFC3339_RE = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})\Z"
)


def _utc_now_iso() -> str:
    """Current UTC timestamp in RFC 3339 format with trailing ``Z``."""
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def report(event: str, level: str = "info", /, **fields: object) -> None:
    """Write one event as a JSON line with the keys the services' logs carry.

    The step loads no logging library: it runs before every start of the
    database clients and writes two lines at most.
    """
    record = {
        "event": event,
        "level": level,
        "service": SERVICE_NAME,
        "timestamp": _utc_now_iso(),
        **fields,
    }
    print(json.dumps(record), flush=True)


class DatabaseLockedError(RuntimeError):
    """The write lock did not come in time: another step or a service holds it."""


class NotEnoughSpaceError(RuntimeError):
    """The file system has no room for the backup and a table rebuild."""


class JournalError(MigrationError):
    """``migration-journal.json`` could not be read, validated, or written."""


@dataclass(frozen=True)
class MigrationResult:
    """What a run of the step did."""

    before: int
    after: int
    #: The backup written before the first statement; ``None`` if nothing was applied
    #: or the database was new.
    backup: Path | None
    #: Pre-migration backup files removed by journal-ordered pruning after ``applied``.
    pruned_backups: tuple[Path, ...] = ()


@dataclass(frozen=True)
class SetAsidePruneResult:
    """What a run of :func:`prune_set_aside` kept and removed."""

    kept: Path | None
    removed: tuple[Path, ...]


def journal_path(database: Path) -> Path:
    """Return the path to ``migration-journal.json`` beside ``database``."""
    return database.with_name(JOURNAL_FILENAME)


def is_bare_filename(name: object) -> bool:
    """Return whether ``name`` is a safe bare POSIX filename inside a directory."""
    return (
        isinstance(name, str)
        and 1 <= len(name) <= 255
        and _BARE_FILENAME_RE.fullmatch(name) is not None
    )


def pending_restore_path(database: Path) -> Path:
    """Path to the transient durable pending-restore marker beside ``database``."""
    return database.with_name(f".{database.name}.recover-pending.json")


def read_pending_restore(database: Path) -> dict[str, Any] | None:
    """Read and validate the pending-restore marker if present; return ``None`` if absent."""
    path = pending_restore_path(database)
    if not _is_regular_file(path):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    spends_seq = raw.get("spends_seq")
    from_v = raw.get("from_version")
    to_v = raw.get("to_version")
    backup = raw.get("backup")
    set_aside = raw.get("set_aside")
    recorded_at = raw.get("recorded_at")
    if (
        not _is_int(spends_seq)
        or spends_seq < 1
        or not _is_int(from_v)
        or from_v < 2
        or not _is_int(to_v)
        or to_v < 1
        or to_v >= from_v
        or not is_bare_filename(backup)
        or not is_bare_filename(set_aside)
        or not isinstance(recorded_at, str)
    ):
        return None
    return raw


def _is_valid_rfc3339(value: object) -> bool:
    if not isinstance(value, str) or _RFC3339_RE.fullmatch(value) is None:
        return False
    normalized = value[:-1] + "Z" if value.endswith("z") else value
    try:
        parsed = _dt.datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_regular_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def _validate_journal_doc(doc: object, *, source: Path) -> dict[str, Any]:
    """Validate a parsed ``migration-journal.json`` mapping tolerantly (B-2).

    Ignores unknown top-level and entry keys; refuses unsupported major
    versions (``contract_version > 1``) and structurally invalid entries.
    """
    if not isinstance(doc, dict):
        msg = f"{source}: journal must be a JSON object"
        raise JournalError(msg)

    raw_version = doc.get("contract_version", 1)
    if not _is_int(raw_version) or raw_version < 1:
        msg = f"{source}: contract_version must be an integer >= 1, got {raw_version!r}"
        raise JournalError(msg)
    if raw_version > JOURNAL_CONTRACT_VERSION:
        msg = (
            f"{source}: unsupported migration-journal contract_version {raw_version} "
            f"(this code supports up to {JOURNAL_CONTRACT_VERSION})"
        )
        raise JournalError(msg)

    raw_entries = doc.get("entries", [])
    if not isinstance(raw_entries, list):
        msg = f"{source}: 'entries' must be a JSON array"
        raise JournalError(msg)

    by_seq: dict[int, dict[str, Any]] = {}
    prev_seq = 0
    for idx, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            msg = f"{source}: entries[{idx}] must be an object"
            raise JournalError(msg)
        seq = entry.get("seq")
        if not _is_int(seq) or seq < 1:
            msg = f"{source}: entries[{idx}].seq must be an integer >= 1"
            raise JournalError(msg)
        if seq <= prev_seq:
            msg = f"{source}: entries must have strictly increasing seq ({seq} after {prev_seq})"
            raise JournalError(msg)

        kind = entry.get("kind")
        release = entry.get("release")
        if release is not None and (not isinstance(release, str) or not (1 <= len(release) <= 128)):
            msg = f"{source}: entries[{idx}].release must be a non-empty string or null"
            raise JournalError(msg)
        if not _is_valid_rfc3339(entry.get("recorded_at")):
            msg = f"{source}: entries[{idx}].recorded_at must be an RFC 3339 timestamp"
            raise JournalError(msg)

        if kind == "migration":
            state = entry.get("state")
            if state not in ("intent", "applied"):
                msg = f"{source}: entries[{idx}].state must be 'intent' or 'applied'"
                raise JournalError(msg)
            from_v = entry.get("from_version")
            to_v = entry.get("to_version")
            if not _is_int(from_v) or from_v < 1:
                msg = f"{source}: entries[{idx}].from_version must be an integer >= 1"
                raise JournalError(msg)
            if not _is_int(to_v) or to_v <= from_v:
                msg = f"{source}: entries[{idx}].to_version must be > from_version"
                raise JournalError(msg)
            if not is_bare_filename(entry.get("backup")):
                msg = f"{source}: entries[{idx}].backup must be a bare filename"
                raise JournalError(msg)
            applied_at = entry.get("applied_at")
            if applied_at is not None and not _is_valid_rfc3339(applied_at):
                msg = f"{source}: entries[{idx}].applied_at must be an RFC 3339 timestamp or null"
                raise JournalError(msg)
            hold = entry.get("hold", False)
            if not isinstance(hold, bool):
                msg = f"{source}: entries[{idx}].hold must be a boolean"
                raise JournalError(msg)
        elif kind == "restore":
            spends_seq = entry.get("spends_seq")
            if not _is_int(spends_seq) or spends_seq < 1 or spends_seq >= seq:
                msg = f"{source}: entries[{idx}].spends_seq must be an integer in [1, seq - 1]"
                raise JournalError(msg)
            spent = by_seq.get(spends_seq)
            if spent is not None and spent.get("kind") != "migration":
                msg = (
                    f"{source}: entries[{idx}].spends_seq={spends_seq} "
                    "must reference a migration entry"
                )
                raise JournalError(msg)
            from_v = entry.get("from_version")
            to_v = entry.get("to_version")
            if not _is_int(from_v) or from_v < 2:
                msg = f"{source}: entries[{idx}].from_version must be an integer >= 2"
                raise JournalError(msg)
            if not _is_int(to_v) or to_v < 1 or to_v >= from_v:
                msg = f"{source}: entries[{idx}].to_version must be in [1, from_version - 1]"
                raise JournalError(msg)
            if not is_bare_filename(entry.get("backup")):
                msg = f"{source}: entries[{idx}].backup must be a bare filename"
                raise JournalError(msg)
            if not is_bare_filename(entry.get("set_aside")):
                msg = f"{source}: entries[{idx}].set_aside must be a bare filename"
                raise JournalError(msg)
        else:
            msg = f"{source}: entries[{idx}].kind must be 'migration' or 'restore', got {kind!r}"
            raise JournalError(msg)

        by_seq[seq] = entry
        prev_seq = seq

    return {**doc, "contract_version": raw_version, "entries": list(raw_entries)}


def read_journal(database: Path, *, missing_ok: bool = True) -> dict[str, Any]:
    """Read and tolerantly validate ``migration-journal.json`` beside ``database``."""
    path = journal_path(database)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return {"contract_version": JOURNAL_CONTRACT_VERSION, "entries": []}
        raise
    except OSError as exc:
        msg = f"cannot stat migration journal {path}: {exc}"
        raise JournalError(msg) from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        msg = f"migration journal {path} is a symlink or not a regular file"
        raise JournalError(msg)

    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read migration journal {path}: {exc}"
        raise JournalError(msg) from exc

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        msg = f"malformed JSON in migration journal {path}: {exc}"
        raise JournalError(msg) from exc

    return _validate_journal_doc(parsed, source=path)


def write_journal_durable(
    database: Path,
    doc: dict[str, Any],
    *,
    fault_hook: Callable[[str], None] | None = None,
    before_replace_stage: str | None = None,
    after_write_stage: str | None = None,
) -> Path:
    """Atomically and durably write ``migration-journal.json`` beside ``database``.

    Writes to a fresh temporary file in the same directory, flushes and calls
    ``os.fsync`` on the file, replaces ``migration-journal.json`` via
    ``os.replace``, and ``fsync``s the parent directory.
    """
    target = journal_path(database)
    _validate_journal_doc(doc, source=target)

    try:
        st = os.lstat(target)
    except FileNotFoundError:
        pass
    except OSError as exc:
        msg = f"cannot stat migration journal {target}: {exc}"
        raise JournalError(msg) from exc
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            msg = f"refusing to overwrite symlink or non-regular journal {target}"
            raise JournalError(msg)

    payload = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _cleanup_stale_journal_temps(database)
    tmp_name = f".{JOURNAL_FILENAME}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    tmp_path = target.with_name(tmp_name)
    replaced = False
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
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
        if fault_hook is not None and before_replace_stage is not None:
            fault_hook(before_replace_stage)
        os.replace(tmp_path, target)
        replaced = True
        _sync(target.parent)
    except OSError as exc:
        msg = f"the migration journal {target} could not be written: {exc}"
        raise JournalError(msg) from exc
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    if fault_hook is not None and after_write_stage is not None:
        fault_hook(after_write_stage)
    return target


def _next_seq(entries: Sequence[dict[str, Any]]) -> int:
    return max((int(entry["seq"]) for entry in entries), default=0) + 1


def _current_release(release: str | None) -> str | None:
    if release is not None:
        return release or None
    env_val = os.environ.get(RELEASE_VERSION_ENV, "").strip()
    return env_val or None


def _dated_file_sort_key(
    db_name: str, suffix_tag: str, path: Path
) -> tuple[int, str, int, int, str]:
    """Newest-first sort key for unnamed dated backup or set-aside files."""
    prefix = f"{db_name}{suffix_tag}-"
    tail = path.name[len(prefix) :]
    try:
        mtime_ns = os.lstat(path).st_mtime_ns
    except OSError:
        mtime_ns = 0
    match = _STAMP_SUFFIX_RE.fullmatch(tail)
    if match is not None:
        stamp = match.group(1)
        counter = int(match.group(2)) if match.group(2) is not None else 0
        return (1, stamp, counter, mtime_ns, path.name)
    return (0, "", 0, mtime_ns, path.name)


def _is_superseded_uncommitted_intent(
    entry: dict[str, Any],
    entries: Sequence[dict[str, Any]],
    spent_seqs: set[int],
) -> bool:
    """Whether ``entry`` is an uncommitted ``intent`` superseded by a later run.

    ADR-0056 review Finding 2 / P1 R3 / review_1 L4: once any later migration
    entry is ``applied``, an unspent ``intent`` entry followed by any later
    migration (whether ``applied`` or committed-but-unmarked ``intent``) that
    started below ``entry['to_version']`` never committed and must not displace
    committed backups in the keep window.
    """
    if entry.get("kind") != "migration" or entry.get("state") != "intent":
        return False
    seq = int(entry["seq"])
    if seq in spent_seqs:
        return False
    has_later_applied = any(
        other.get("kind") == "migration"
        and other.get("state") == "applied"
        and int(other["seq"]) > seq
        for other in entries
    )
    if not has_later_applied:
        return False
    target_version = int(entry["to_version"])
    return any(
        other.get("kind") == "migration"
        and int(other["seq"]) > seq
        and int(other["from_version"]) < target_version
        for other in entries
    )


def prune_backups(
    database: Path,
    *,
    keep: int = BACKUP_KEEP_COUNT,
    fault_hook: Callable[[str], None] | None = None,
) -> tuple[Path, ...]:
    """Prune pre-migration backups in journal order (ADR-0056 §2.3, P1 R3).

    Keeps the ``keep`` highest-numbered committed migration entries and their
    backups.  Superseded uncommitted ``intent`` entries do not count toward
    ``keep`` and are removed with their files.  Entries are removed from
    ``migration-journal.json`` durably *before* their backup files are unlinked
    so a crash between the two never leaves an entry without its file.
    """
    db_dir = database.parent
    doc = read_journal(database, missing_ok=True)
    entries: list[dict[str, Any]] = list(doc["entries"])

    spent_seqs: set[int] = {int(e["spends_seq"]) for e in entries if e["kind"] == "restore"}

    superseded_intents: list[dict[str, Any]] = []
    committed_migrations: list[dict[str, Any]] = []
    for entry in entries:
        if entry["kind"] != "migration":
            continue
        if _is_superseded_uncommitted_intent(entry, entries, spent_seqs):
            superseded_intents.append(entry)
        else:
            committed_migrations.append(entry)

    committed_desc = sorted(committed_migrations, key=lambda e: int(e["seq"]), reverse=True)
    kept_migrations = committed_desc[:keep]
    pruned_migrations = committed_desc[keep:] + superseded_intents

    kept_migration_seqs = {int(e["seq"]) for e in kept_migrations}
    kept_backup_names = {str(e["backup"]) for e in kept_migrations}

    new_entries: list[dict[str, Any]] = []
    for entry in entries:
        if entry["kind"] == "migration":
            if int(entry["seq"]) in kept_migration_seqs:
                new_entries.append(entry)
        else:
            spends_seq = int(entry["spends_seq"])
            set_aside_exists = _is_regular_file(db_dir / str(entry["set_aside"]))
            if spends_seq in kept_migration_seqs or set_aside_exists:
                new_entries.append(entry)

    if len(new_entries) != len(entries):
        if fault_hook is not None:
            fault_hook("prune.before_journal_write")
        write_journal_durable(
            database,
            {**doc, "entries": new_entries},
            fault_hook=fault_hook,
            after_write_stage="prune.after_journal_write",
        )

    # Collect files to unlink: pruned entries' backups plus excess unnamed backups.
    # Only files matching ``<db>.pre-migration-*`` (not ``.partial``) are ever unlinked (L3).
    prefix = f"{database.name}{BACKUP_SUFFIX}-"
    to_unlink: list[Path] = []
    seen_names: set[str] = set()
    for entry in pruned_migrations:
        name = str(entry["backup"])
        if name in kept_backup_names or name in seen_names:
            continue
        if not name.startswith(prefix) or name.endswith(".partial"):
            continue
        candidate = db_dir / name
        if _is_regular_file(candidate):
            to_unlink.append(candidate)
            seen_names.add(name)

    unnamed: list[Path] = []
    if db_dir.is_dir():
        for path in db_dir.iterdir():
            name = path.name
            if not name.startswith(prefix) or name.endswith(".partial"):
                continue
            if name in kept_backup_names or name in seen_names:
                continue
            if _is_regular_file(path):
                unnamed.append(path)
    unnamed.sort(key=lambda p: _dated_file_sort_key(database.name, BACKUP_SUFFIX, p), reverse=True)
    remaining_slots = max(0, keep - len(kept_migrations))
    to_unlink.extend(unnamed[remaining_slots:])

    removed: list[Path] = []
    for path in to_unlink:
        path.unlink(missing_ok=True)
        removed.append(path)
    if removed:
        _sync(db_dir)
    if fault_hook is not None:
        fault_hook("prune.after_unlink")
    return tuple(removed)


def prune_set_aside(
    database: Path,
    *,
    fault_hook: Callable[[str], None] | None = None,
) -> SetAsidePruneResult:
    """Keep exactly one set-aside database and remove older ones with sidecars (ADR-0056 P1 R4).

    Selects the file named by the highest-numbered ``restore`` entry whose
    file exists on disk; if no ``restore`` entry names an existing file, keeps
    the newest unnamed ``<db>.rollback-*`` file by timestamp, counter, and
    mtime.  Retains a ``restore`` entry in ``migration-journal.json`` as long
    as its set-aside file exists or the migration entry it spent still exists.
    """
    db_dir = database.parent
    db_name = database.name
    if not db_dir.is_dir():
        return SetAsidePruneResult(kept=None, removed=())

    jp = journal_path(database)
    has_journal = jp.exists() or jp.is_symlink()
    doc: dict[str, Any] | None = read_journal(database, missing_ok=False) if has_journal else None
    entries: list[dict[str, Any]] = list(doc["entries"]) if doc is not None else []

    prefix = f"{db_name}{SET_ASIDE_SUFFIX}-"
    existing_main: dict[str, Path] = {}
    existing_sidecars: list[Path] = []
    for path in db_dir.iterdir():
        name = path.name
        if not name.startswith(prefix):
            continue
        if not _is_regular_file(path):
            continue
        if name.endswith(("-wal", "-shm")):
            existing_sidecars.append(path)
        else:
            existing_main[name] = path

    restore_entries_desc = sorted(
        (e for e in entries if e["kind"] == "restore"),
        key=lambda e: int(e["seq"]),
        reverse=True,
    )

    # Pick the single keeper: pending-restore marker's set-aside first (review_3 L2,
    # strictly newer than any committed restore entry), else highest restore entry
    # whose ``<db>.rollback-*`` file exists on disk, else newest unnamed rollback file.
    # Files outside ``<db>.rollback-*`` are never added or unlinked (review_1 L3).
    pending = read_pending_restore(database)
    pending_set_aside = str(pending["set_aside"]) if pending is not None else None
    keeper_name: str | None = None
    if pending_set_aside is not None and pending_set_aside in existing_main:
        keeper_name = pending_set_aside
    else:
        for entry in restore_entries_desc:
            name = str(entry["set_aside"])
            if name in existing_main:
                keeper_name = name
                break

    if keeper_name is None and existing_main:
        unnamed = sorted(
            existing_main.values(),
            key=lambda p: _dated_file_sort_key(db_name, SET_ASIDE_SUFFIX, p),
            reverse=True,
        )
        keeper_name = unnamed[0].name

    removed: list[Path] = []
    removed_set: set[Path] = set()
    for name, path in sorted(existing_main.items()):
        if name == keeper_name or (pending_set_aside is not None and name == pending_set_aside):
            continue
        for target in (
            path,
            db_dir / f"{name}-wal",
            db_dir / f"{name}-shm",
        ):
            if _is_regular_file(target):
                target.unlink(missing_ok=True)
                removed.append(target)
                removed_set.add(target)

    # Also unlink orphan rollback sidecars whose base is not the keeper or pending target.
    for sidecar in sorted(existing_sidecars):
        if sidecar in removed_set:
            continue
        base_name = sidecar.name[:-4]
        if base_name == keeper_name or (
            pending_set_aside is not None and base_name == pending_set_aside
        ):
            continue
        if _is_regular_file(sidecar):
            sidecar.unlink(missing_ok=True)
            removed.append(sidecar)
            removed_set.add(sidecar)

    if removed:
        _sync(db_dir)
    if fault_hook is not None:
        fault_hook("prune_set_aside.after_unlink")

    if doc is not None:
        migration_seqs = {int(e["seq"]) for e in entries if e["kind"] == "migration"}
        kept_entries: list[dict[str, Any]] = []
        for entry in entries:
            if entry["kind"] == "migration":
                kept_entries.append(entry)
            else:
                spends_seq = int(entry["spends_seq"])
                if spends_seq in migration_seqs or _is_regular_file(
                    db_dir / str(entry["set_aside"])
                ):
                    kept_entries.append(entry)
        if len(kept_entries) != len(entries):
            write_journal_durable(database, {**doc, "entries": kept_entries})

    kept_path = (db_dir / keeper_name) if keeper_name is not None else None
    return SetAsidePruneResult(kept=kept_path, removed=tuple(removed))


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


def _cleanup_stale_journal_temps(database: Path) -> None:
    """Remove any ``.migration-journal.json.tmp.*`` leftovers from a killed process."""
    with contextlib.suppress(OSError):
        for leftover in database.parent.glob(f".{JOURNAL_FILENAME}.tmp.*"):
            if _is_regular_file(leftover):
                with contextlib.suppress(OSError):
                    leftover.unlink(missing_ok=True)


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
    on_applied_error: Callable[[Exception], None] | None = None,
    on_prune_error: Callable[[Exception], None] | None = None,
    identity: int = STATION_APPLICATION_ID,
    release: str | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> MigrationResult:
    """Bring ``database`` to the newest version.

    Assumes nothing about the station: another database passes its own files
    (:func:`~silvasonic.core.database.schema.load_migrations`) and its own
    words for a refusal.  Writes nothing itself to stdout; the step's log
    lines come from :func:`main`.

    Args:
        database: The database file; created if it does not exist.
        lock_timeout_s: How long to wait for the write lock.
        available: The migration files; the station's by default.
        refusal: Words for a database newer than the files; the station's
            by default.
        on_backup: Called with the backup, the version it holds and the
            pending files, after the backup and journal intent are written
            and before the first statement.
        on_applied_error: Called if updating the journal entry from ``intent``
            to ``applied`` fails after commit; reported as a warning without
            failing the committed migration.
        on_prune_error: Called if backup pruning after ``applied`` fails;
            pruning errors are reported and do not fail the migration.
        identity: The ``application_id`` of a database built from the
            files; the station's by default.
        release: Release identifier recorded in the migration journal;
            defaults to ``SILVASONIC_RELEASE_VERSION`` when set.
        fault_hook: Optional test hook called with a stage name at each
            durable write boundary.

    Raises:
        DatabaseLockedError: If the write lock did not come in time.
        ForeignDatabaseError: If the file holds a schema without ``identity``.
        SchemaVersionError: If the database is newer than the newest file.
        NotEnoughSpaceError: If there is no room for backup and rebuild.
        MigrationError: If the backup, journal intent, or a file failed;
            nothing was changed.
    """
    steps = tuple(migrations() if available is None else available)
    resolved_release = _current_release(release)
    backups: list[Path] = []
    intent_seq: list[int] = []

    def back_up(version: int, pending: Sequence[Migration]) -> None:
        # Validate the existing journal before writing a VACUUM INTO copy so a
        # corrupt or unsupported journal never leaves an orphan backup on disk.
        doc = read_journal(database, missing_ok=True)
        check_free_space(database)
        backup = write_backup(database, timeout_s=lock_timeout_s)
        backups.append(backup)
        if fault_hook is not None:
            fault_hook("backup.after_write")

        entries: list[dict[str, Any]] = list(doc["entries"])
        seq = _next_seq(entries)
        entries.append(
            {
                "seq": seq,
                "kind": "migration",
                "state": "intent",
                "from_version": version,
                "to_version": pending[-1].number,
                "backup": backup.name,
                "release": resolved_release,
                "recorded_at": _utc_now_iso(),
                "applied_at": None,
                "hold": False,
            }
        )
        write_journal_durable(
            database,
            {**doc, "entries": entries},
            fault_hook=fault_hook,
            before_replace_stage="journal.intent.before_replace",
            after_write_stage="journal.intent.after_write",
        )
        intent_seq.append(seq)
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

    pruned_backups: tuple[Path, ...] = ()
    if before != 0 and after != before and intent_seq:
        if fault_hook is not None:
            fault_hook("migrate.after_commit")
        seq = intent_seq[0]
        applied_ok = False
        try:
            doc = read_journal(database, missing_ok=False)
            updated_entries: list[dict[str, Any]] = []
            for entry in doc["entries"]:
                if int(entry["seq"]) == seq and entry.get("kind") == "migration":
                    updated_entries.append(
                        {
                            **entry,
                            "state": "applied",
                            "applied_at": _utc_now_iso(),
                        }
                    )
                else:
                    updated_entries.append(entry)
            write_journal_durable(
                database,
                {**doc, "entries": updated_entries},
                fault_hook=fault_hook,
                before_replace_stage="journal.applied.before_replace",
                after_write_stage="journal.applied.after_write",
            )
            applied_ok = True
        except (OSError, JournalError) as exc:
            # The migrating transaction already committed and the durable intent
            # at ``to_version == after`` counts as applied by contract (review_1 L1).
            if on_applied_error is not None:
                on_applied_error(exc)

        if applied_ok:
            try:
                pruned_backups = prune_backups(database, fault_hook=fault_hook)
            except (OSError, JournalError) as exc:
                if on_prune_error is not None:
                    on_prune_error(exc)

    return MigrationResult(
        before=before,
        after=after,
        backup=backups[0] if backups else None,
        pruned_backups=pruned_backups,
    )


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
            "3 locked (run again), 4 database newer than this code, 5 not enough free space, "
            "6 foreign database."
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
    parser.add_argument(
        "--prune-set-aside",
        action="store_true",
        help=(
            "prune older set-aside rollback databases after a completed update "
            "(leaves one set-aside database; does not run any migration)"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None, *, available: Sequence[Migration] | None = None) -> int:
    """Run the step and return its exit code (see the module docstring)."""
    parser = _parser()
    arguments = parser.parse_args(argv)

    database: Path = arguments.database or database_path()

    if arguments.prune_set_aside:
        try:
            prune_res = prune_set_aside(database)
        except (OSError, JournalError) as exc:
            report(
                "migrate.set_aside_prune_failed",
                "warning",
                error=str(exc),
                database=str(database),
            )
            return EXIT_OK
        report(
            "migrate.set_aside_pruned",
            database=str(database),
            kept=str(prune_res.kept) if prune_res.kept else None,
            removed=[str(p) for p in prune_res.removed],
        )
        return EXIT_OK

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

    def report_applied_error(error: Exception) -> None:
        report("migrate.journal_applied_failed", "warning", error=str(error), **context)

    def report_prune_error(error: Exception) -> None:
        report("migrate.prune_failed", "warning", error=str(error), **context)

    try:
        result = run(
            database,
            lock_timeout_s=lock_timeout_s,
            available=available,
            on_backup=_report_backup,
            on_applied_error=report_applied_error,
            on_prune_error=report_prune_error,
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
        if result.pruned_backups:
            report(
                "migrate.backups_pruned",
                removed=[str(p) for p in result.pruned_backups],
                **context,
            )
        report(
            "migrate.migrated",
            before=result.before,
            version=result.after,
            backup=str(result.backup) if result.backup else None,
            **(
                {"pruned_backups": [str(p) for p in result.pruned_backups]}
                if result.pruned_backups
                else {}
            ),
            **context,
        )
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover — entry point
    raise SystemExit(main())
