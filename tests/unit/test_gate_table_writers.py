"""Gate rule G2: which module writes which table.

Every service with database access mounts the same SQLite file (ADR-0037),
so nothing but review keeps a table to the modules meant to write it.  This
test reads the production code (``*/src/silvasonic``, without the test
utilities) and finds every write:

*   an ORM statement on a model: ``insert``, ``update``, ``delete``,
    ``sqlite_insert`` or ``Model.__table__.insert()``;
*   a model constructed (``Recording(...)``): a new row, wherever it is
    added to the session;
*   an attribute assigned on a row the same function loaded with
    ``session.get``, a ``select(Model)`` or a loop over its scalars, or that
    its signature or an annotation types as a model;
*   a raw SQL text that inserts, updates or deletes, with the table it names;
*   SQL that is not a literal (``text(variable)``): it can write any table.

The writes found, by table and module, must be exactly :data:`TABLE_WRITERS`
plus :data:`DEVIATIONS`: a new writer is an edit to that list, visible in
review, and a writer that is gone is struck from it.  Writes only a trigger
makes (``switches``, ``settings.revision``) belong to the migrations.

A static scan cannot see every attribute write: a row passed through another
variable, or loaded in one function and changed in another, is missed.  The
ratchet :data:`RAW_DATA_STATEMENTS` holds the number of raw SQL data
statements, the ones that bypass the models, where it is today.
"""

from __future__ import annotations

import ast
import re
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from silvasonic.core.database.models import Base as StationBase
from silvasonic.fleet.models import Base as FleetBase
from sqlalchemy import Table

ROOT = Path(__file__).resolve().parents[2]

#: Where production code lives; the test utilities are not production.
SOURCE_ROOTS = sorted(
    path
    for pattern in ("packages/*/src/silvasonic", "services/*/src/silvasonic")
    for path in ROOT.glob(pattern)
    if path.parts[-3] != "test-utils"
)

ANY_TABLE = "*"

#: The modules that may write each table, by module below ``silvasonic.``.
TABLE_WRITERS: dict[str, frozenset[str]] = {
    "alerts": frozenset({"fleet.alerting", "fleet.watch"}),
    "analysis_models": frozenset({"core.database.analysis_models"}),
    # api.auth.tokens creates, touches and revokes personal and fleet-agent
    # tokens; api.recover_admin revokes an administrator's personal tokens on
    # offline password recovery.
    "api_tokens": frozenset({"api.auth.tokens", "api.recover_admin"}),
    # api.auth.audit appends entries (async and sync recovery);
    # api.auth.retention prunes entries past the 365-day age or 100,000-row cap.
    "audit_log": frozenset({"api.auth.audit", "api.auth.retention"}),
    # api.auth.throttle records sliding-window failures and clears setup buckets;
    # api.auth.retention prunes stale throttle buckets (24 h) and enforces the row cap.
    "auth_throttle": frozenset({"api.auth.retention", "api.auth.throttle"}),
    "daily_counts": frozenset({"fleet.reports"}),
    # core.database.rollups adds counts on analysis;
    # processor.indexer: time correction of segments recorded with an unsynced clock (rc5).
    "detection_rollups": frozenset({"core.database.rollups", "processor.indexer"}),
    # The analyzers build the rows; core.database.rollups adds them in the
    # transaction that marks the recording analyzed (core.database.pull).
    # The Station API writes only the review columns (PATCH /detections/{id}).
    # processor.indexer: time correction of segments recorded with an unsynced clock (rc5).
    "detections": frozenset(
        {
            "api.routes.detections",
            "bats.detections",
            "birdnet.service",
            "processor.database_maintenance",
            "processor.indexer",
            "processor.janitor",
        }
    ),
    # core.database.environment is the single writer for the long-form
    # environmental tables (ADR-0053 §2.3).
    "environment_fetches": frozenset({"core.database.environment"}),
    "environment_observations": frozenset({"core.database.environment"}),
    "environment_series": frozenset({"core.database.environment"}),
    "environment_sources": frozenset({"core.database.environment"}),
    "microphone_profiles": frozenset({"controller.seeder"}),
    # By column: the Station API writes what a client sets — name, enabled,
    # enrollment_state, profile_slug (PATCH /microphones/{microphone_id});
    # the Controller's scan writes what it finds (connection, last seen,
    # hardware), profile_slug and enrollment_state only on a pending row,
    # and workspace_name alone.
    "microphones": frozenset({"api.routes.microphones", "controller.microphone_repository"}),
    # The seeder writes the modules' first state, the Station API switches them.
    "modules": frozenset({"api.routes.modules", "controller.seeder"}),
    "recordings": frozenset(
        {
            "core.database.pull",
            "processor.indexer",
            "processor.janitor",
            "processor.modules.audit_logger",
            "processor.reconciliation",
        }
    ),
    "report_samples": frozenset({"fleet.reports", "fleet.watch"}),
    # api.auth.sessions creates, touches and revokes browser sessions;
    # api.auth.retention prunes absolute- and idle-expired sessions;
    # api.recover_admin revokes an administrator's sessions on offline recovery.
    "sessions": frozenset({"api.auth.retention", "api.auth.sessions", "api.recover_admin"}),
    # The seeder writes every section's first state and the infrastructure
    # values from .env; api.station_settings validates and writes the station
    # section for both PATCH /station and the initial claim in api.auth.setup;
    # api.routes.settings writes PATCH /settings/{section}.
    "settings": frozenset({"api.routes.settings", "api.station_settings", "controller.seeder"}),
    "species": frozenset({"bats.species", "birdnet.species", "core.enrichment.wiki_enricher"}),
    # api.auth.setup records the SHA-256 of each setup code consumed by a
    # committed station claim so spent files cannot be replayed.
    "spent_setup_codes": frozenset({"api.auth.setup"}),
    "station_tokens": frozenset({"fleet.reports", "fleet.tokens"}),
    "stations": frozenset({"fleet.reports", "fleet.routes.stations"}),
    # api.auth.throttle issues, updates failure counters, deletes on 10th failure,
    # and revokes per user (called by credentials.py and recover_admin.py);
    # api.routes.auth deletes the presented row in place during trusted sign-in rotation;
    # api.auth.retention prunes expired devices and enforces the 5,000-row cap.
    "trusted_devices": frozenset({"api.auth.retention", "api.auth.throttle", "api.routes.auth"}),
    "uploads": frozenset({"processor.modules.audit_logger"}),
    # api.auth.setup creates the first administrator on claim;
    # api.auth.credentials updates password_hash on password change/reset;
    # api.routes.auth updates last_login_at (and password_hash on Argon2id rehash) on sign-in;
    # api.routes.users creates, updates and deletes accounts via /users*;
    # api.recover_admin resets an administrator's password offline.
    "users": frozenset(
        {
            "api.auth.credentials",
            "api.auth.setup",
            "api.recover_admin",
            "api.routes.auth",
            "api.routes.users",
        }
    ),
}

#: Writers the architecture does not want, each with the reason and when it
#: falls (architecture review 2026-12-06, R11).  An entry whose writes are
#: gone fails test_every_listed_writer_still_writes: the work that removes
#: a writer strikes its line here, and nothing else.
DEVIATIONS: dict[tuple[str, str], str] = {
    (ANY_TABLE, "db_viewer.__main__"): (
        "the development viewer passes SQL typed into a form to its session; R11 "
        "opens that session read-only, so SQLite refuses a write, but the scan "
        "still sees free SQL. Falls when the form is gone."
    ),
}

#: Raw SQL data statements (texts that begin with SELECT, INSERT, UPDATE,
#: DELETE, WITH or REPLACE) in production code, today.  More fails; fewer
#: passes, so that the work that removes one never waits for this line:
#: lower it with that work if you can.
RAW_DATA_STATEMENTS = 20

_MODEL_TABLES: dict[str, str] = {
    mapper.class_.__name__: table.name
    for base in (StationBase, FleetBase)
    for mapper in base.registry.mappers
    if isinstance(table := mapper.local_table, Table)
}
_MODEL_MODULES = ("silvasonic.core.database", "silvasonic.fleet")

_WRITE_CALLS = frozenset({"insert", "update", "delete", "sqlite_insert"})
_TABLE_METHODS = frozenset({"insert", "update", "delete"})
#: A data statement: its keyword, in capitals as the code writes SQL, and more
#: after it (a lone word is a list of keywords, not a statement).
_SQL_DATA = re.compile(r"^\s*(?:SELECT|INSERT|UPDATE|DELETE|WITH|REPLACE)\s+\S")
_SQL_WRITE = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+"
    r"(\"?)(?P<table>\{[^}]*\}|\w+)\1",
    re.IGNORECASE,
)
_LOADS = re.compile(r"\.(?:scalar_one|scalar_one_or_none|scalar|first|one|one_or_none)\(")
_TEMPLATE = "{}"


@dataclass(frozen=True)
class Write:
    """One write: the table, the module and where."""

    table: str
    module: str
    site: str


def _module(path: Path, source_root: Path) -> str:
    parts = list(path.relative_to(source_root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _text(node: ast.AST) -> str | None:
    """A string literal, an f-string or a concatenation, ``{}`` for each value."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(value.value) if isinstance(value, ast.Constant) else _TEMPLATE
            for value in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is not None or right is not None:
            return (left or _TEMPLATE) + (right or _TEMPLATE)
    return None


def _root(node: ast.AST) -> str | None:
    """The name a chain of calls and attributes starts from.

    ``result`` in ``result.scalars().first()``.
    """
    while True:
        if isinstance(node, ast.Await):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        else:
            return node.id if isinstance(node, ast.Name) else None


class _Scanner:
    """The writes of one module."""

    def __init__(self, tree: ast.Module, module: str, rel: str) -> None:
        self.tree = tree
        self.module = module
        self.rel = rel
        self.models: dict[str, str] = {}
        self.model_modules: set[str] = set()
        self.raw_data: list[str] = []
        self.parents: dict[int, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[id(child)] = node
        self._read_imports()
        # Module-level SQL constants: text(_QUERY) runs a literal
        self.constants = {
            target.id
            for node in tree.body
            if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name) and _text(node.value) is not None
        }

    def _read_imports(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if not node.module.startswith(_MODEL_MODULES):
                    continue
                for alias in node.names:
                    local = alias.asname or alias.name
                    if alias.name in _MODEL_TABLES:
                        self.models[local] = _MODEL_TABLES[alias.name]
                    elif alias.name == "models":
                        self.model_modules.add(local)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(_MODEL_MODULES) and alias.name.endswith("models"):
                        self.model_modules.add(alias.asname or alias.name)

    def table_of(self, node: ast.AST) -> str | None:
        """The table a model name, ``models.Model`` or ``Model.__table__`` stands for."""
        if isinstance(node, ast.Name):
            return self.models.get(node.id)
        if isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in self.model_modules
                and node.attr in _MODEL_TABLES
            ):
                return _MODEL_TABLES[node.attr]
            if node.attr == "__table__":
                return self.table_of(node.value)
        return None

    def _tables_in(self, node: ast.AST) -> set[str]:
        return {table for sub in ast.walk(node) if (table := self.table_of(sub))}

    def _write(self, table: str, node: ast.AST) -> Write:
        return Write(table, self.module, f"{self.rel}:{getattr(node, 'lineno', 0)}")

    def writes(self) -> Iterator[Write]:
        yield from self._statements()
        yield from self._raw_sql()
        for function in ast.walk(self.tree):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                yield from self._attribute_writes(function)

    def _statements(self) -> Iterator[Write]:
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id in _WRITE_CALLS and node.args:
                if table := self.table_of(node.args[0]):
                    yield self._write(table, node)
            elif (
                isinstance(func, ast.Attribute)
                and func.attr in _TABLE_METHODS
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "__table__"
                and (table := self.table_of(func.value))
            ):
                yield self._write(table, node)
            elif table := self.table_of(func):
                yield self._write(table, node)  # a new row
            elif (
                isinstance(func, ast.Name)
                and func.id == "text"
                and node.args
                and _text(node.args[0]) is None
                and not (isinstance(node.args[0], ast.Name) and node.args[0].id in self.constants)
            ):
                yield self._write(ANY_TABLE, node)

    def _raw_sql(self) -> Iterator[Write]:
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(self.tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        for node in ast.walk(self.tree):
            if id(node) in docstrings or not isinstance(
                node, ast.Constant | ast.JoinedStr | ast.BinOp
            ):
                continue
            parent = self.parents.get(id(node))
            if isinstance(parent, ast.JoinedStr | ast.BinOp) and _text(parent) is not None:
                continue  # part of a larger text, counted there
            text = _text(node)
            if text is None or not _SQL_DATA.match(text):
                continue
            self.raw_data.append(f"{self.rel}:{node.lineno}")
            for match in _SQL_WRITE.finditer(text):
                table = match["table"]
                yield self._write(ANY_TABLE if table.startswith("{") else table.lower(), node)

    def _attribute_writes(
        self, function: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> Iterator[Write]:
        rows: dict[str, str] = {}  # names holding a row of a table
        results: dict[str, str] = {}  # names holding the result of a select of one model
        arguments = [*function.args.args, *function.args.kwonlyargs]
        for argument in arguments:
            if argument.annotation is not None:
                self._bind(rows, argument.arg, self._tables_in(argument.annotation))
        bindings = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.AnnAssign | ast.Assign | ast.For | ast.AsyncFor)
        ]
        for node in sorted(bindings, key=lambda node: (node.lineno, node.col_offset)):
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                self._bind(rows, node.target.id, self._tables_in(node.annotation))
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name, value = node.targets[0].id, node.value
                if loaded := self._loaded(value):
                    self._bind(rows, name, loaded)
                elif (root := _root(value)) in results and _LOADS.search(ast.unparse(value)):
                    rows[name] = results[root]
                else:
                    self._bind(results, name, self._selected(value))
            elif (
                isinstance(node, ast.For | ast.AsyncFor)
                and isinstance(node.target, ast.Name)
                and ".scalars(" in ast.unparse(node.iter)
            ):
                if (root := _root(node.iter)) in results:
                    rows[node.target.id] = results[root]
                else:
                    self._bind(rows, node.target.id, self._tables_in(node.iter))
        for node in ast.walk(function):
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AugAssign | ast.AnnAssign):
                targets = [node.target]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "setattr"
                and node.args
            ):
                targets = [ast.Attribute(value=node.args[0], attr="?", lineno=node.lineno)]
            for target in targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in rows
                ):
                    yield self._write(rows[target.value.id], target)

    def _loaded(self, value: ast.expr) -> set[str]:
        """The table of a row an expression loads: ``session.get`` or a ``select`` to one row."""
        for node in ast.walk(value):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            table = self.table_of(node.args[0])
            if table and isinstance(func, ast.Attribute) and func.attr == "get":
                return {table}
            if (
                table
                and isinstance(func, ast.Name)
                and func.id == "select"
                and len(node.args) == 1
                and _LOADS.search(ast.unparse(value))
            ):
                return {table}
        return set()

    def _selected(self, value: ast.expr) -> set[str]:
        """The table of a ``select(Model)`` in an expression, which loads its rows later."""
        return {
            table
            for node in ast.walk(value)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "select"
            and len(node.args) == 1
            and (table := self.table_of(node.args[0]))
        }

    @staticmethod
    def _bind(rows: dict[str, str], name: str, tables: set[str]) -> None:
        if len(tables) == 1:
            rows[name] = next(iter(tables))


def _scan() -> tuple[list[Write], list[str]]:
    writes: list[Write] = []
    raw_data: list[str] = []
    for source_root in SOURCE_ROOTS:
        for path in sorted(source_root.rglob("*.py")):
            module = _module(path, source_root)
            if module.startswith(("core.database.models", "fleet.models")):
                continue  # the model definitions themselves
            scanner = _Scanner(
                ast.parse(path.read_text(encoding="utf-8")),
                module,
                path.relative_to(ROOT).as_posix(),
            )
            writes.extend(scanner.writes())
            raw_data.extend(scanner.raw_data)
    return writes, raw_data


Scanned = tuple[list[Write], list[str]]


@pytest.fixture(scope="module")
def scanned() -> Scanned:
    return _scan()


def _allowed() -> set[tuple[str, str]]:
    allowed = {(table, module) for table, modules in TABLE_WRITERS.items() for module in modules}
    return allowed | set(DEVIATIONS)


@pytest.mark.unit
class TestTableWriters:
    """Each table is written by the modules listed for it, and only by them."""

    def test_every_writer_is_listed(self, scanned: Scanned) -> None:
        writes, _ = scanned
        unlisted = sorted(
            {
                f"{write.table} <- {write.module} ({write.site})"
                for write in writes
                if (write.table, write.module) not in _allowed()
            }
        )
        assert not unlisted, (
            "writes by modules not in TABLE_WRITERS; list the module if it is meant "
            "to write the table:\n" + "\n".join(unlisted)
        )

    def test_every_listed_writer_still_writes(self, scanned: Scanned) -> None:
        writes, _ = scanned
        found = {(write.table, write.module) for write in writes}
        stale = sorted(f"{table} <- {module}" for table, module in _allowed() - found)
        assert not stale, "listed writers that write nothing any more; strike them:\n" + "\n".join(
            stale
        )

    def test_every_table_is_known(self) -> None:
        """The list names the tables of the models, nothing else."""
        assert set(TABLE_WRITERS) <= set(_MODEL_TABLES.values())

    def test_raw_data_statements_do_not_grow(self, scanned: Scanned) -> None:
        """A text that begins with SELECT, INSERT, UPDATE, DELETE, WITH or REPLACE counts once."""
        _, raw_data = scanned
        sites = "\n".join(raw_data)
        assert len(raw_data) <= RAW_DATA_STATEMENTS, (
            f"{len(raw_data)} raw SQL data statements, {RAW_DATA_STATEMENTS} allowed: "
            f"write the new query with the models:\n{sites}"
        )


def _found(model: str, source: str) -> list[str]:
    """The tables the scanner finds written in ``source``, which imports ``model``."""
    header = f"from silvasonic.core.database.models import {model}\n" if model else ""
    tree = ast.parse(header + textwrap.dedent(source))
    return sorted(write.table for write in _Scanner(tree, "example", "example.py").writes())


@pytest.mark.unit
class TestScanner:
    """The scan finds each form of write, and no read."""

    @pytest.mark.parametrize(
        ("model", "source", "tables"),
        [
            pytest.param("Recording", "insert(Recording)", ["recordings"], id="insert"),
            pytest.param("Microphone as Mic", "update(Mic)", ["microphones"], id="aliased"),
            pytest.param("Upload", "Upload.__table__.delete()", ["uploads"], id="table-method"),
            pytest.param(
                "",
                "from silvasonic.fleet import models\nmodels.Station(id=1)",
                ["stations"],
                id="new-row-by-module",
            ),
            pytest.param(
                "Module",
                """
                async def switch(session):
                    row = await session.get(Module, "birdnet")
                    row.enabled = False
                """,
                ["modules"],
                id="loaded-by-get",
            ),
            pytest.param(
                "SettingsSection",
                """
                async def save(session):
                    result = await session.execute(select(SettingsSection))
                    saved = result.scalar_one_or_none()
                    saved.value = {}
                """,
                ["settings"],
                id="loaded-from-a-result",
            ),
            pytest.param(
                "Species",
                """
                async def rename(session):
                    for row in (await session.execute(select(Species))).scalars():
                        setattr(row, "name", "x")
                """,
                ["species"],
                id="loop-and-setattr",
            ),
            pytest.param(
                "User",
                """
                def reset(user: User):
                    user.password_hash = "x"
                """,
                ["users"],
                id="typed-argument",
            ),
            pytest.param(
                "", 'text("UPDATE recordings SET deleted_at = 1")', ["recordings"], id="raw-update"
            ),
            pytest.param(
                "",
                'query = "INSERT OR IGNORE INTO species (id) VALUES (1)"',
                ["species"],
                id="raw-insert",
            ),
            pytest.param("", 'query = f"DELETE FROM {table}"', [ANY_TABLE], id="raw-any-table"),
            pytest.param("", "def run(query):\n    text(query)", [ANY_TABLE], id="free-sql"),
        ],
    )
    def test_a_write_is_found(self, model: str, source: str, tables: list[str]) -> None:
        assert _found(model, source) == tables

    @pytest.mark.parametrize(
        ("model", "source"),
        [
            pytest.param("Recording", "select(Recording)", id="select"),
            pytest.param(
                "Recording",
                """
                async def read(session):
                    row = await session.get(Recording, 1)
                    duration = row.duration_s
                """,
                id="loaded-and-read",
            ),
            pytest.param("", 'text("SELECT * FROM recordings WHERE id = :id")', id="raw-select"),
            pytest.param("", '_QUERY = "SELECT 1"\ntext(_QUERY)', id="sql-constant"),
            pytest.param("", 'ALLOWED = frozenset({"INSERT", "UPDATE", "DELETE"})', id="keywords"),
            pytest.param("", 'def f():\n    """UPDATE the rows."""', id="docstring"),
        ],
    )
    def test_a_read_is_no_write(self, model: str, source: str) -> None:
        assert _found(model, source) == []
