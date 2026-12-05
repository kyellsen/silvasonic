"""Schema versions of the station database: numbered SQL files (ADR-0039).

The schema is what the files in ``migrations/`` produce, applied in order.
``PRAGMA user_version`` counts them: a database at version N has had the
files 1 to N applied.

*   **A new file** (version 0) is built by the first connection that opens
    it: every file, in one ``BEGIN IMMEDIATE`` transaction, so services that
    start together wait for each other and none sees a version in between.
*   **An existing database is migrated by one step, never by a service:**
    ``python -m silvasonic.core.database.migrate``.  It applies the pending
    files in one transaction: all of them or none.
*   **A service refuses any other version** than the newest file it ships,
    when it connects and at every ``BEGIN``
    (``silvasonic.core.database.session``).
*   **A file not built from these files is refused**, by services and the
    migration step alike: building version 1 sets ``PRAGMA application_id``
    to :data:`STATION_APPLICATION_ID`, and a database that holds a schema
    without it (the development schemas before the v0.9.0 baseline, a
    database built from an earlier state of the baseline, another program's
    file) raises :class:`ForeignDatabaseError`.  ``user_version`` alone
    cannot tell them apart: several of them are at version 1.

A migration runs on a connection with foreign keys off, because a table
rebuild drops a table other rows refer to, and ``PRAGMA foreign_keys`` has no
effect inside a transaction.  After each file ``PRAGMA foreign_key_check``
must come back empty.

``schema.sql`` beside this module is a snapshot of the newest version,
generated from the files (``silvasonic.core.database.snapshot``).  Nothing
applies it: it is where the schema is read.

This module needs the standard library only, so the migration step starts
without loading SQLAlchemy (``silvasonic.core.database`` imports lazily).

A file that was released is never edited; a change is a new file with the
next number.  The files are SQL only, and only statements that define or
change the schema and its rows (``check_statement``): a ``COMMIT`` or a
``PRAGMA`` in a file would end the one transaction of a run.

**Another database** (the fleet server's) uses the same runner with files of
its own: :func:`load_migrations` reads any directory, and :func:`migrate`
takes the files and the words of its refusal.  It brings its own
``application_id`` as well.  Only :func:`migrations`, ``SCHEMA_VERSION``,
``STATION_APPLICATION_ID``, :func:`check_version`, :func:`ensure_schema` and
the default refusal mean the station database.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache, cached_property
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

MIGRATION_FILE = re.compile(r"^(?P<number>\d{4})_(?P<name>[a-z0-9]+(?:_[a-z0-9]+)*)\.sql$")

MIGRATE_COMMAND = "python -m silvasonic.core.database.migrate"

#: What a statement of a migration file may begin with.  Everything else is
#: refused: transaction control and ``PRAGMA`` would break the one transaction
#: of a run, ``VACUUM`` and ``ATTACH`` cannot run inside one.
ALLOWED_STATEMENTS = frozenset(
    {"ALTER", "CREATE", "DELETE", "DROP", "INSERT", "REPLACE", "UPDATE", "WITH"}
)

_FIRST_WORD = re.compile(r"[A-Za-z]+")

#: The forms of ``ALTER TABLE`` the SQLite of the images knows (3.40).  Any
#: other change of a table is a rebuild (ADR-0039 §2).
_ALTER_TABLE = re.compile(
    r"ALTER\s+TABLE\s+\S+\s+(RENAME\s+TO|(RENAME|ADD|DROP)\s+COLUMN)\s", re.IGNORECASE
)


class SchemaVersionError(RuntimeError):
    """The database is at another schema version than this code.

    Attributes:
        found: The version of the database file.
        expected: The newest version this code ships.
    """

    def __init__(self, found: int, expected: int, message: str | None = None) -> None:
        """Describe the difference and what resolves it, for the station by default."""
        self.found = found
        self.expected = expected
        super().__init__(refusal_message(found, expected) if message is None else message)


#: ``PRAGMA application_id`` of a station database built from the v0.9.0
#: baseline: "SVSN" in ASCII.  It is part of the baseline's identity: a file
#: with any other value is not migrated and not opened.
STATION_APPLICATION_ID = 0x5356534E


class ForeignDatabaseError(SchemaVersionError):
    """The file holds a schema that was not built from these migration files.

    Its ``PRAGMA application_id`` is not the one building version 1 sets.  It
    is a ``SchemaVersionError``, so every service refuses it the same way.

    Attributes:
        found: The version of the database file.
        expected: The newest version this code ships.
        application_id: The ``application_id`` of the file.
        expected_application_id: The one the files set.
    """

    def __init__(
        self,
        found: int,
        expected: int,
        application_id: int,
        expected_application_id: int = STATION_APPLICATION_ID,
        message: str | None = None,
    ) -> None:
        """Describe the file, and what to do with it, for the station by default."""
        self.application_id = application_id
        self.expected_application_id = expected_application_id
        super().__init__(
            found,
            expected,
            foreign_message(found, application_id, expected_application_id)
            if message is None
            else message,
        )


class MigrationError(RuntimeError):
    """A migration file could not be read or applied; nothing was changed."""


def refusal_message(found: int, expected: int) -> str:
    """Say why a database at version ``found`` is refused and what resolves it."""
    if found < expected:
        return (
            f"database schema version {found} is older than this code, which expects "
            f"{expected}: the migration step has not run or has failed. Stop every "
            f"service that opens the database and run `{MIGRATE_COMMAND}` "
            "(services/database/README.md, Schema Management)"
        )
    return (
        f"database schema version {found} is newer than this code, which expects "
        f"{expected}: start the release that wrote it, or restore the backup the "
        "migration step took before it. A database a development version created "
        "before the v0.9.0 baseline froze is deleted once instead "
        "(services/database/README.md, Schema Management)"
    )


def foreign_message(found: int, application_id: int, expected_application_id: int) -> str:
    """Say why a station database file that was not built from the baseline is refused."""
    return (
        f"database file at schema version {found} has application_id "
        f"{application_id:#x}, not {expected_application_id:#x}: it was not built from "
        "the v0.9.0 baseline (a development schema from before it, an earlier state of "
        "the baseline, or another program's file). It is neither migrated nor opened: "
        "move it aside under a dated name and let the station create a new database "
        "(services/database/README.md, Schema Management)"
    )


@dataclass(frozen=True)
class Migration:
    """One numbered SQL file."""

    number: int
    name: str
    sql: str

    @property
    def filename(self) -> str:
        """``NNNN_<name>.sql``."""
        return f"{self.number:04d}_{self.name}.sql"

    @cached_property
    def statements(self) -> tuple[str, ...]:
        """The statements of the file, in order."""
        return split_statements(self.sql, source=self.filename)

    @property
    def sha256(self) -> str:
        """SHA-256 of the file's bytes: a released file must keep it."""
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def _without_leading_comments(sql: str) -> str:
    """``sql``, starting between two statements, from its first token on."""
    rest = sql
    while True:
        rest = rest.lstrip()
        if rest.startswith("--"):
            _, _, rest = rest.partition("\n")
        elif rest.startswith("/*"):
            comment, closed, after = rest.partition("*/")
            if not closed:
                return comment
            rest = after
        else:
            return rest


def check_statement(statement: str, *, source: str = "sql") -> None:
    """Refuse a statement a migration file must not hold.

    Raises:
        MigrationError: If the statement begins with a word that is not in
            ``ALLOWED_STATEMENTS``, or is an ``ALTER TABLE`` in a form the
            SQLite of the images does not know.
    """
    body = _without_leading_comments(statement)
    keyword = _FIRST_WORD.match(body)
    first = keyword.group().upper() if keyword else ""
    if first not in ALLOWED_STATEMENTS:
        msg = (
            f"{source}: a migration file holds only {', '.join(sorted(ALLOWED_STATEMENTS))} "
            f"statements, not {body[:60]!r}"
        )
        raise MigrationError(msg)
    if first == "ALTER" and _ALTER_TABLE.match(body) is None:
        msg = (
            f"{source}: only ALTER TABLE ... RENAME TO, RENAME COLUMN, ADD COLUMN and "
            f"DROP COLUMN exist in the SQLite of the images; rebuild the table instead of "
            f"{body[:60]!r}"
        )
        raise MigrationError(msg)


def split_statements(sql: str, *, source: str = "sql") -> tuple[str, ...]:
    """Split a migration file into its statements.

    The end of a statement is what ``sqlite3.complete_statement`` says it is,
    so a ``;`` or a ``--`` inside a string literal and the body of a trigger
    are left whole.  Comments are not removed: SQLite ignores them, and those
    inside a ``CREATE`` statement stay in the stored schema.

    Each statement must end on a line of its own; two statements on one line
    would be handed over as one and refused when applied.

    Raises:
        MigrationError: If the text ends inside a statement, or holds a
            statement ``check_statement`` refuses.
    """
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            check_statement(statement, source=source)
            statements.append(statement)
            buffer = ""
    if _without_leading_comments(buffer):
        msg = f"{source} ends inside a statement: {buffer.strip()[:80]!r}"
        raise MigrationError(msg)
    return tuple(statements)


def load_migrations(directory: Traversable | Path) -> tuple[Migration, ...]:
    """Read the migration files of ``directory``, in order.

    Raises:
        MigrationError: If a ``.sql`` file is not named ``NNNN_<name>.sql``,
            the numbers are not 1, 2, 3, … without a gap or a duplicate, or a
            file holds a statement it must not (``split_statements``).
    """
    found: list[Migration] = []
    for entry in directory.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = MIGRATION_FILE.match(entry.name)
        if match is None:
            msg = f"migration file {entry.name!r} is not named NNNN_<name>.sql"
            raise MigrationError(msg)
        found.append(
            Migration(
                number=int(match["number"]),
                name=match["name"],
                sql=entry.read_text(encoding="utf-8"),
            )
        )
    found.sort(key=lambda migration: (migration.number, migration.name))
    numbers = [migration.number for migration in found]
    if numbers != list(range(1, len(found) + 1)):
        msg = f"migration files must be numbered 1 to {len(found)} without a gap, found {numbers}"
        raise MigrationError(msg)
    for migration in found:
        _ = migration.statements  # read every file now, not in the middle of a run
    return tuple(found)


@cache
def migrations() -> tuple[Migration, ...]:
    """The migration files this code ships."""
    return load_migrations(files("silvasonic.core.database").joinpath("migrations"))


#: The newest schema version this code ships, and the only one it accepts.
SCHEMA_VERSION: int = len(migrations())


def enable_wal(cursor: Any, *, timeout_s: float) -> None:
    """Switch the file to WAL mode, waiting out a concurrent switch.

    WAL mode is stored in the file, so only the first connection to a new
    database changes it.  That change needs an exclusive lock and, unlike
    other statements, does not wait for one: services that open a new
    database at the same moment would fail with "database is locked".

    Args:
        cursor: A DBAPI cursor of the connection.
        timeout_s: How long to wait for a concurrent switch to end.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        cursor.execute("PRAGMA journal_mode")
        if str(cursor.fetchone()[0]).lower() == "wal":
            return
        try:
            cursor.execute("PRAGMA journal_mode = WAL")
            # Read the answer: a statement left in progress fails a later COMMIT.
            cursor.fetchall()
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)  # only on a station's very first start


def user_version(cursor: Any) -> int:
    """The schema version the database file records."""
    cursor.execute("PRAGMA user_version")
    return int(cursor.fetchone()[0])


def application_id(cursor: Any) -> int:
    """The ``PRAGMA application_id`` the database file records; 0 if none was set."""
    cursor.execute("PRAGMA application_id")
    return int(cursor.fetchone()[0])


def check_identity(
    version: int,
    found_id: int,
    *,
    head: int,
    expected_id: int = STATION_APPLICATION_ID,
) -> None:
    """Refuse a file that holds a schema without the files' ``application_id``.

    A new file (version 0, no ``application_id``) passes: building it sets one.

    Raises:
        ForeignDatabaseError: If the identity does not match.
    """
    if found_id == expected_id or (version == 0 and found_id == 0):
        return
    if expected_id == STATION_APPLICATION_ID:
        raise ForeignDatabaseError(version, head, found_id)
    msg = (
        f"database file at schema version {version} has application_id {found_id:#x}, "
        f"not {expected_id:#x}: it was not built from these migration files"
    )
    raise ForeignDatabaseError(version, head, found_id, expected_id, msg)


def _apply(cursor: Any, pending: Sequence[Migration]) -> None:
    """Run ``pending`` inside the transaction the cursor has open."""
    for migration in pending:
        for statement in migration.statements:
            try:
                cursor.execute(statement)
            except sqlite3.Error as exc:
                msg = f"{migration.filename}: {exc} in statement {statement[:120]!r}"
                raise MigrationError(msg) from exc
        cursor.execute("PRAGMA foreign_key_check")
        violations = cursor.fetchall()
        if violations:
            tables = sorted({str(row[0]) for row in violations})
            msg = (
                f"after {migration.filename}, {len(violations)} row(s) hold a broken "
                f"reference in {', '.join(tables)}"
            )
            raise MigrationError(msg)
        cursor.execute(f"PRAGMA user_version = {migration.number}")


def _require_foreign_keys_off(cursor: Any) -> None:
    cursor.execute("PRAGMA foreign_keys")
    if int(cursor.fetchone()[0]) != 0:
        msg = "the schema is built and migrated on a connection with foreign keys off"
        raise MigrationError(msg)


def migrate(
    dbapi_connection: Any,
    available: Sequence[Migration] | None = None,
    *,
    only_new: bool = False,
    before_apply: Any = None,
    refusal: Callable[[int, int], str] = refusal_message,
    identity: int = STATION_APPLICATION_ID,
) -> tuple[int, int]:
    """Bring the database to the newest version, in one transaction.

    Takes the write lock, reads the version again under it and applies every
    pending file; one ``COMMIT`` after the last.  If anything fails, the
    transaction is rolled back and the database is as it was.

    Args:
        dbapi_connection: A DBAPI connection in autocommit mode
            (``isolation_level = None``) with foreign keys off.
        available: The migration files; those this code ships by default.
        only_new: Apply nothing unless the database is new (version 0).
        before_apply: Called with ``(version, pending)`` under the lock,
            before the first statement, when there is something to apply to
            a database that holds a schema.  The migration step takes its
            backup there.  An exception it raises ends the run unchanged.
        refusal: Says, from the version found and the newest file, why a
            database newer than the files is refused and what resolves it.
            The station's words by default; another database brings its own.
        identity: The ``application_id`` building version 1 sets and every
            later run requires; the station's by default.

    Returns:
        The version before and the version after.

    Raises:
        ForeignDatabaseError: If the file holds a schema without ``identity``.
        SchemaVersionError: If the database is newer than the newest file.
        MigrationError: If a file fails or leaves a broken reference.
        sqlite3.OperationalError: If the write lock does not come in time.
    """
    steps = tuple(migrations() if available is None else available)
    head = len(steps)
    cursor = dbapi_connection.cursor()
    try:
        _require_foreign_keys_off(cursor)
        cursor.execute("BEGIN IMMEDIATE")
        try:
            before = user_version(cursor)
            check_identity(before, application_id(cursor), head=head, expected_id=identity)
            if before > head:
                raise SchemaVersionError(before, head, refusal(before, head))
            pending = steps[before:]
            if only_new and before != 0:
                pending = ()
            if pending and before != 0 and before_apply is not None:
                before_apply(before, pending)
            _apply(cursor, pending)
            if before == 0 and pending:
                # In the transaction: a file is new and marked, or neither
                cursor.execute(f"PRAGMA application_id = {identity}")
            after = user_version(cursor)
            cursor.execute("COMMIT")
        except BaseException:
            # A failed COMMIT may have ended the transaction already; the
            # error that matters is the one being raised.
            with contextlib.suppress(sqlite3.Error):
                cursor.execute("ROLLBACK")
            raise
        return before, after
    finally:
        cursor.close()


def check_version(cursor: Any) -> None:
    """Refuse a database that is not at ``SCHEMA_VERSION`` or not built from the baseline.

    Raises:
        ForeignDatabaseError: If the file lacks ``STATION_APPLICATION_ID``.
        SchemaVersionError: On any other difference.
    """
    version = user_version(cursor)
    check_identity(version, application_id(cursor), head=SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise SchemaVersionError(version, SCHEMA_VERSION)


def ensure_schema(dbapi_connection: Any) -> None:
    """Build the schema if the database is new; refuse any other version.

    A service never migrates a database that holds a schema: that is the
    migration step's work.

    Args:
        dbapi_connection: A DBAPI connection in autocommit mode
            (``isolation_level = None``) with foreign keys off, as the
            engine's connect hook has it before it switches them on.

    Raises:
        ForeignDatabaseError: If the file holds a schema not built from the baseline.
        SchemaVersionError: If the file is at another version than
            ``SCHEMA_VERSION``.
    """
    cursor = dbapi_connection.cursor()
    try:
        if user_version(cursor) == 0:
            # Another service may build it while this one waits for the lock:
            # the version is read again under the lock.
            migrate(dbapi_connection, only_new=True)
        check_version(cursor)
    finally:
        cursor.close()
