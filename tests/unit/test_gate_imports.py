"""Gate rule G1: which packages may import which.

The workspace keeps every service and ``core`` in a package of its own, but
Python lets any of them import any other: the boundaries hold only as long
as nobody writes the import.  This test reads every production module
(``*/src/silvasonic``) with ``ast``, no import is executed, and checks the
contracts of the architecture review (2026-12-06, section 7, G1):

*   a service imports no other service;
*   ``core`` imports no service, and ``core.schemas`` not ``core.database``;
*   the Recorder reaches neither the database (``core.database``,
    ``sqlalchemy``, ``aiosqlite``, ``sqlite3``) nor the Station API's
    schemas, and the Fleet Agent not ``core.database``, through any chain
    of imports a module runs when it is loaded;
*   the fleet server imports neither the station's models, its settings
    schemas nor ``core.redis``;
*   ``silvasonic.analysis`` is imported by the analyzers only, and
    ``silvasonic.apikit`` imports no station model (both packages are
    planned, R2 and R3: the rules hold from their first file).

A direct import counts wherever it stands, inside a function or under
``TYPE_CHECKING`` too.  The chains of the Recorder and the Fleet Agent
follow only the imports that run at load time: a lazy import is a decision
the code takes at the call, not a dependency of the process.

A known violation is listed in :data:`EXCEPTIONS`, edge by edge, with the
reason and when it falls.  A new edge is an edit to that list, visible in
review.  Fewer edges always pass, so the work that removes them never waits
for this test; once none of a group's edges is left, the group fails until
it is struck.
"""

from __future__ import annotations

import ast
import textwrap
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: The packages below ``silvasonic.`` that are no service: shared code, the
#: planned analysis package (R2) and HTTP kit (R3) included.
LIBRARIES = frozenset({"analysis", "apikit", "core"})

#: The services; each is a package below ``silvasonic.``.  A service that is
#: retired strikes its line here.
SERVICES = frozenset(
    {
        "api",
        "bats",
        "birdnet",
        "controller",
        "db_viewer",
        "fleet",
        "fleet_agent",
        "processor",
        "recorder",
        "web_mock",
    }
)

#: The database as a module set: what the Recorder and the Fleet Agent must not reach.
DATABASE = ("silvasonic.core.database", "sqlalchemy", "aiosqlite", "sqlite3")

#: Edges that break a rule today, ``(importing module, imported module)``,
#: by group; each group's name says why it is there and when it falls.
EXCEPTIONS: dict[str, frozenset[tuple[str, str]]] = {
    "The fleet server is built on the Station API's HTTP pieces. Falls when they "
    "have moved into silvasonic.apikit (R3) and the fleet server imports no "
    "silvasonic.api module.": frozenset(
        {
            ("silvasonic.fleet.app", "silvasonic.api.problems"),
            ("silvasonic.fleet.app", "silvasonic.api.request_id"),
            ("silvasonic.fleet.csrf", "silvasonic.api.problems"),
            ("silvasonic.fleet.hosts", "silvasonic.api.problems"),
            ("silvasonic.fleet.reports", "silvasonic.api.problems"),
            ("silvasonic.fleet.routes.alerts", "silvasonic.api.pagination"),
            ("silvasonic.fleet.routes.alerts", "silvasonic.api.params"),
            ("silvasonic.fleet.routes.alerts", "silvasonic.api.problems"),
            ("silvasonic.fleet.routes.meta", "silvasonic.api.problems"),
            ("silvasonic.fleet.routes.reports", "silvasonic.api.problems"),
            ("silvasonic.fleet.routes.stations", "silvasonic.api.pagination"),
            ("silvasonic.fleet.routes.stations", "silvasonic.api.params"),
            ("silvasonic.fleet.routes.stations", "silvasonic.api.problems"),
            ("silvasonic.fleet.routes.tokens", "silvasonic.api.pagination"),
            ("silvasonic.fleet.routes.tokens", "silvasonic.api.params"),
            ("silvasonic.fleet.routes.tokens", "silvasonic.api.problems"),
        }
    ),
}


@dataclass(frozen=True)
class Import:
    """One imported name: the module it is in, where, and whether it runs at load time."""

    importer: str
    imported: str
    line: int
    eager: bool


@dataclass(frozen=True)
class Rule:
    """Modules of ``importers`` must not import ``forbidden`` (by dotted prefix)."""

    name: str
    importers: tuple[str, ...]
    forbidden: tuple[str, ...]
    transitive: bool = False
    allowed_importers: tuple[str, ...] = ()


def _under(name: str, prefixes: Iterable[str]) -> bool:
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)


def _package(module: str) -> str:
    """``recorder`` for ``silvasonic.recorder.watchdog``."""
    return module.split(".")[1] if module.count(".") >= 1 else module


RULES = (
    *(
        Rule(
            f"the service {service} imports no other service",
            (f"silvasonic.{service}",),
            tuple(f"silvasonic.{other}" for other in sorted(SERVICES - {service})),
        )
        for service in sorted(SERVICES)
    ),
    Rule(
        "core imports no service and not the test utilities",
        ("silvasonic.core",),
        tuple(f"silvasonic.{name}" for name in sorted(SERVICES | {"test_utils"})),
    ),
    Rule(
        "core.schemas imports not core.database",
        ("silvasonic.core.schemas",),
        ("silvasonic.core.database",),
    ),
    Rule(
        "the Recorder reaches neither the database nor the Station API's schemas",
        ("silvasonic.recorder",),
        (*DATABASE, "silvasonic.core.schemas.api"),
        transitive=True,
    ),
    Rule(
        "the Fleet Agent reaches not core.database",
        ("silvasonic.fleet_agent",),
        ("silvasonic.core.database",),
        transitive=True,
    ),
    Rule(
        "the fleet server imports no station model, settings schema or core.redis",
        ("silvasonic.fleet",),
        (
            "silvasonic.core.database.models",
            "silvasonic.core.schemas.settings",
            "silvasonic.core.redis",
        ),
    ),
    Rule(
        "silvasonic.analysis is imported by the analyzers only",
        ("silvasonic",),
        ("silvasonic.analysis",),
        allowed_importers=("silvasonic.analysis", "silvasonic.birdnet", "silvasonic.bats"),
    ),
    Rule(
        "silvasonic.apikit imports no station model",
        ("silvasonic.apikit",),
        ("silvasonic.core.database.models",),
    ),
)


def _source_roots() -> list[Path]:
    return sorted(
        path
        for pattern in ("packages/*/src/silvasonic", "services/*/src/silvasonic")
        for path in ROOT.glob(pattern)
    )


def _module_name(path: Path, source_root: Path) -> str:
    parts = ["silvasonic", *path.relative_to(source_root).with_suffix("").parts]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_package(path: Path) -> bool:
    return path.name == "__init__.py"


def imports_of(tree: ast.Module, module: str, *, is_package: bool) -> list[Import]:
    """Every name ``module`` imports, resolved to absolute names.

    ``from a import b`` yields ``a.b``: whether that is a module or a name in
    ``a`` is for the caller to tell, since only the caller knows the modules.
    """
    found: list[Import] = []
    package = module if is_package else module.rpartition(".")[0]

    def visit(node: ast.AST, *, eager: bool) -> None:
        if isinstance(node, ast.Import):
            found.extend(Import(module, alias.name, node.lineno, eager) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, base] if base else anchor)
            found.append(Import(module, base, node.lineno, eager))
            found.extend(
                Import(module, f"{base}.{alias.name}", node.lineno, eager)
                for alias in node.names
                if alias.name != "*"
            )
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            for child in ast.iter_child_nodes(node):
                visit(child, eager=False)
        elif isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            for child in node.body:
                visit(child, eager=False)
            for child in node.orelse:
                visit(child, eager=eager)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, eager=eager)

    visit(tree, eager=True)
    return found


@dataclass
class Graph:
    """The production modules and what each imports."""

    modules: set[str]
    imports: list[Import]

    def resolve(self, name: str) -> str:
        """The module a name stands for: itself, or the module it is defined in."""
        if name in self.modules or not name.startswith("silvasonic."):
            return name
        parent = name.rpartition(".")[0]
        return parent if parent in self.modules else name

    def edges(self) -> set[tuple[str, str, int, bool]]:
        """``(importer, imported module, line, eager)``, a name resolved to its module."""
        return {
            (item.importer, self.resolve(item.imported), item.line, item.eager)
            for item in self.imports
        }

    def chain(self, start: str, forbidden: tuple[str, ...]) -> list[str] | None:
        """The shortest chain of load-time imports from ``start`` to a forbidden name."""
        eager: dict[str, set[str]] = {}
        for importer, imported, _, is_eager in self.edges():
            if is_eager:
                targets = eager.setdefault(importer, set())
                targets.add(imported)
                # Importing a.b.c runs the __init__ of a.b first
                parts = imported.split(".")
                targets.update(
                    ".".join(parts[:end])
                    for end in range(2, len(parts))
                    if ".".join(parts[:end]) in self.modules
                )
        previous: dict[str, str | None] = {start: None}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            if _under(current, forbidden):
                path = [current]
                while (step := previous[path[-1]]) is not None:
                    path.append(step)
                return path[::-1]
            for target in sorted(eager.get(current, ())):
                if target not in previous:
                    previous[target] = current
                    queue.append(target)
        return None


def build_graph(roots: Iterable[Path]) -> Graph:
    modules: set[str] = set()
    imports: list[Import] = []
    for source_root in roots:
        for path in sorted(source_root.rglob("*.py")):
            module = _module_name(path, source_root)
            modules.add(module)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imports.extend(imports_of(tree, module, is_package=_is_package(path)))
    return Graph(modules, imports)


def violations(graph: Graph, rule: Rule) -> set[tuple[str, str]]:
    """``(importer, imported)`` edges, or the start and end of a chain, that break ``rule``."""
    found: set[tuple[str, str]] = set()
    if rule.transitive:
        for module in sorted(graph.modules):
            if _under(module, rule.importers) and (chain := graph.chain(module, rule.forbidden)):
                found.add((module, " -> ".join(chain[1:])))
        return found
    for importer, imported, _, _ in graph.edges():
        if (
            _under(importer, rule.importers)
            and not _under(importer, rule.allowed_importers)
            and _under(imported, rule.forbidden)
        ):
            found.add((importer, imported))
    return found


def _excepted() -> set[tuple[str, str]]:
    return {edge for edges in EXCEPTIONS.values() for edge in edges}


@pytest.fixture(scope="module")
def graph() -> Graph:
    roots = [root for root in _source_roots() if root.parts[-3] != "test-utils"]
    return build_graph(roots)


@pytest.mark.unit
class TestImportRules:
    """No production module crosses a package boundary the architecture closed."""

    @pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.name)
    def test_rule_holds(self, graph: Graph, rule: Rule) -> None:
        broken = sorted(violations(graph, rule) - _excepted())
        assert not broken, f"{rule.name}:\n" + "\n".join(
            f"{importer} imports {imported}" for importer, imported in broken
        )

    def test_every_exception_still_breaks_a_rule(self, graph: Graph) -> None:
        """A group none of whose edges is left is struck; fewer edges pass."""
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        stale = sorted(name for name, edges in EXCEPTIONS.items() if not edges & broken)
        assert not stale, "exceptions no longer needed; strike them:\n" + "\n".join(stale)

    def test_every_service_has_modules(self, graph: Graph) -> None:
        """The lists name the packages there are: a renamed one would escape the rules."""
        packages = {_package(module) for module in graph.modules if module.count(".") >= 1}
        assert not SERVICES - packages, "services without modules; strike them from SERVICES"
        assert not packages - SERVICES - LIBRARIES, "a new package: add it to SERVICES or LIBRARIES"


def _graph_of(files: dict[str, str]) -> Graph:
    """A graph of modules given as ``{module: source}``; a name ending in ``/`` is a package."""
    modules: set[str] = set()
    imports: list[Import] = []
    for name, source in files.items():
        is_package = name.endswith("/")
        module = name.rstrip("/")
        modules.add(module)
        tree = ast.parse(textwrap.dedent(source))
        imports.extend(imports_of(tree, module, is_package=is_package))
    return Graph(modules, imports)


@pytest.mark.unit
class TestReader:
    """The reader resolves imports as Python does, and tells load time from call time."""

    def test_relative_imports(self) -> None:
        graph = _graph_of(
            {
                "silvasonic.recorder/": "from . import clock\nfrom .clock import now\n",
                "silvasonic.recorder.clock": "from ..core import ids\n",
                "silvasonic.core/": "",
                "silvasonic.core.ids": "",
            }
        )
        edges = {(importer, imported) for importer, imported, _, _ in graph.edges()}
        assert ("silvasonic.recorder", "silvasonic.recorder.clock") in edges
        assert ("silvasonic.recorder.clock", "silvasonic.core.ids") in edges

    def test_a_lazy_import_is_direct_but_not_load_time(self) -> None:
        graph = _graph_of(
            {
                "silvasonic.recorder.main": """
                from typing import TYPE_CHECKING
                if TYPE_CHECKING:
                    from silvasonic.core.schemas import api
                def run():
                    import sqlalchemy
                """,
            }
        )
        rule = Rule("r", ("silvasonic.recorder",), ("sqlalchemy", "silvasonic.core.schemas.api"))
        assert violations(graph, rule) == {
            ("silvasonic.recorder.main", "sqlalchemy"),
            ("silvasonic.recorder.main", "silvasonic.core.schemas.api"),
        }
        assert graph.chain("silvasonic.recorder.main", rule.forbidden) is None

    def test_a_chain_through_core_is_found(self) -> None:
        graph = _graph_of(
            {
                "silvasonic.recorder.main": "from silvasonic.core import heartbeat\n",
                "silvasonic.core/": "",
                "silvasonic.core.heartbeat": "import silvasonic.core.database.session\n",
                "silvasonic.core.database/": "",
                "silvasonic.core.database.session": "import sqlalchemy\n",
            }
        )
        rule = Rule("r", ("silvasonic.recorder",), DATABASE, transitive=True)
        assert violations(graph, rule) == {
            (
                "silvasonic.recorder.main",
                "silvasonic.core.heartbeat -> silvasonic.core.database",
            )
        }
