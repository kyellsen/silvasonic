"""Gate rule G1: which packages may import which.

The workspace keeps every service and ``core`` in a package of its own, but
Python lets any of them import any other: the boundaries hold only as long
as nobody writes the import.  This test reads every production module
(``*/src/silvasonic``) with ``ast``, no import is executed, and checks the
contracts of the architecture review (2026-12-06, section 7, G1):

*   a service imports no other service;
*   ``core`` imports no service, and ``core.schemas`` not ``core.database``;
*   the Fleet Agent and the Network Helper do not reach ``core.database``
    (``core.database``, ``sqlalchemy``, ``aiosqlite``, ``sqlite3``) through
    any chain of runtime imports — at load time or inside functions — across
    the whole chain (the Recorder is a native Rust binary with no database
    access at all, ADR-0051);
*   the fleet server and any other central application (``central/``) reach,
    directly or transitively through any runtime import (at load time or inside
    functions), only the closed set of shared modules named in
    :data:`CENTRAL_ALLOWED_MODULES` (ADR-0058 §2.3); no station service imports
    a central application, and no central application imports another one;
*   ``silvasonic.analysis`` is imported by the analyzers only (planned,
    R2: the rule holds from its first file), and ``silvasonic.apikit``
    imports neither a service nor a station model.

A direct import counts wherever it stands, inside a function or under
``TYPE_CHECKING`` too.  All transitive rules (database-free services and
central applications) follow every runtime import along the whole chain (both
module-level and inside functions, excluding ``TYPE_CHECKING``-only blocks),
and resolve lazy ``_HOME`` re-exports to their defining module.

A known lazy (function-level) edge that breaks a transitive rule is listed in
:data:`EXCEPTIONS` as a :class:`LazyEdgeException` with the reason and when it
falls; it is excluded from the transitive graph for that rule only, while a
load-time import along the same edge is never excepted.  Each listed edge is
ratcheted individually and fails once it no longer prevents a violation.
"""

from __future__ import annotations

import ast
import functools
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from collections import deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: The packages below ``silvasonic.`` that are no service: shared code, the
#: planned analysis package (R2) and HTTP kit (R3) included.
LIBRARIES = frozenset({"analysis", "apikit", "core"})

#: The station services (``services/``); each is a package below ``silvasonic.``.
#: A service that is retired strikes its line here.
SERVICES = frozenset(
    {
        "api",
        "bats",
        "birdnet",
        "controller",
        "fleet_agent",
        "network_helper",
        "processor",
        "weather",
    }
)

#: Central applications (``central/``); each is a package below ``silvasonic.``.
CENTRAL_APPS = frozenset({"fleet"})

#: Closed list of shared ``silvasonic.*`` modules a central application may
#: reach directly or transitively at load time (ADR-0058 §2.3).
#: Adding a module here is an explicit decision with its reason.
CENTRAL_ALLOWED_MODULES: frozenset[str] = frozenset(
    {
        # HTTP kit shared by the Station API and central applications
        "silvasonic.apikit",
        "silvasonic.apikit.pagination",
        "silvasonic.apikit.params",
        "silvasonic.apikit.problems",
        "silvasonic.apikit.request_id",
        # Package namespace / version root
        "silvasonic.core",
        # Contract schemas (api, fleet, alerts) and the modules their fields need
        "silvasonic.core.schemas",
        "silvasonic.core.schemas.alerts",
        "silvasonic.core.schemas.api",
        "silvasonic.core.schemas.environment",
        "silvasonic.core.schemas.fleet",
        "silvasonic.core.schemas.microphone_judgement",
        "silvasonic.core.schemas.microphones",
        "silvasonic.core.schemas.quantities",
        "silvasonic.core.schemas.species",
        # Shared building blocks: IDs, logging, and DB migration/type modules
        "silvasonic.core.ids",
        "silvasonic.core.logging",
        "silvasonic.core.paths",
        "silvasonic.core.database",
        "silvasonic.core.database.location",
        "silvasonic.core.database.migrate",
        "silvasonic.core.database.schema",
        "silvasonic.core.database.types",
    }
)

#: The database as a module set: what DB-free services must not reach.
DATABASE = ("silvasonic.core.database", "sqlalchemy", "aiosqlite", "sqlite3")

#: Non-literal ``importlib.import_module`` / ``__import__`` call sites allowed
#: in production code, keyed by ``(module, enclosing_scope)`` with the reason.
#: Every entry must still match a call in production code (ratchet).
DYNAMIC_IMPORT_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "silvasonic.core.database",
        "__getattr__",
    ): "lazy package dispatch over _HOME (resolved statically from _HOME)",
    (
        "silvasonic.core.schemas",
        "__getattr__",
    ): "lazy package dispatch over _HOME (resolved statically from _HOME)",
    (
        "silvasonic.bats.service",
        "_lazy",
    ): "lazy ML/numeric/audio loader over _LAZY_IMPORTS (resolved statically from _LAZY_IMPORTS)",
    (
        "silvasonic.birdnet.service",
        "_lazy",
    ): "lazy ML/numeric/audio loader over _LAZY_IMPORTS (resolved statically from _LAZY_IMPORTS)",
}

#: Third-party top-level modules re-exported by design by a declared library.
#: Keys are normalized PyPI distribution names from ``pyproject.toml``; values
#: are top-level import names their public API exposes directly.
REEXPORTED_MODULES: dict[str, frozenset[str]] = {
    # FastAPI is built on Starlette and documents importing ASGI/middleware/exception types from it.
    "fastapi": frozenset({"starlette"}),
    # Pydantic v2 exposes pydantic_core.PydanticCustomError for custom validation errors by design.
    "pydantic": frozenset({"pydantic_core"}),
}


@dataclass(frozen=True)
class LazyEdgeException:
    """One known lazy (non-load-time) edge excluded from a transitive rule.

    Only function-level (non-eager) imports in ``importer`` inside ``scope``
    targeting ``imported`` (by dotted prefix) are excluded from the transitive
    graph when evaluating ``rule_name``.  A load-time (eager) import or a lazy
    import in any other scope is never excepted and stays in the graph.
    """

    rule_name: str
    importer: str
    scope: str
    imported: str


#: Lazy (function-level) edges excluded from a transitive rule today, by group;
#: each group's name says why it is there and when it falls.  An eager
#: (load-time) import or an import in another scope is never excepted.
EXCEPTIONS: dict[str, frozenset[LazyEdgeException]] = {
    (
        "SilvaService._refresh_config in core.service lazily imports core.database "
        "and sqlalchemy only when _config_sections is non-empty; FleetAgentService "
        "leaves it empty (falls once DB config refresh moves out of the shared base class)"
    ): frozenset(
        {
            LazyEdgeException(
                rule_name="the Fleet Agent reaches not core.database",
                importer="silvasonic.core.service",
                scope="SilvaService._refresh_config",
                imported="silvasonic.core.database",
            ),
            LazyEdgeException(
                rule_name="the Fleet Agent reaches not core.database",
                importer="silvasonic.core.service",
                scope="SilvaService._refresh_config",
                imported="sqlalchemy",
            ),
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
    type_checking: bool = False
    scope: str = "<module>"


@dataclass(frozen=True)
class DynamicImport:
    """One ``importlib.import_module`` or ``__import__`` call site."""

    importer: str
    scope: str
    line: int
    call_name: str
    literal_target: str | None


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
    """``processor`` for ``silvasonic.processor.indexer``."""
    return module.split(".")[1] if module.count(".") >= 1 else module


RULES = (
    *(
        Rule(
            f"the service {service} imports no other service or central application",
            (f"silvasonic.{service}",),
            tuple(f"silvasonic.{other}" for other in sorted((SERVICES | CENTRAL_APPS) - {service})),
        )
        for service in sorted(SERVICES)
    ),
    *(
        Rule(
            f"the central application {app} imports no service or other central application",
            (f"silvasonic.{app}",),
            tuple(f"silvasonic.{other}" for other in sorted((SERVICES | CENTRAL_APPS) - {app})),
        )
        for app in sorted(CENTRAL_APPS)
    ),
    Rule(
        "core imports no service, central application or test utilities",
        ("silvasonic.core",),
        tuple(f"silvasonic.{name}" for name in sorted(SERVICES | CENTRAL_APPS | {"test_utils"})),
    ),
    Rule(
        "core.schemas imports not core.database",
        ("silvasonic.core.schemas",),
        ("silvasonic.core.database",),
    ),
    Rule(
        "the Fleet Agent reaches not core.database",
        ("silvasonic.fleet_agent",),
        DATABASE,
        transitive=True,
    ),
    Rule(
        "the Network Helper reaches not core.database",
        ("silvasonic.network_helper",),
        DATABASE,
        transitive=True,
    ),
    Rule(
        "the Controller imports neither podman nor redis",
        ("silvasonic.controller",),
        ("podman", "redis", "silvasonic.core.redis"),
    ),
    Rule(
        "the Controller seeder does not import worker_registry",
        ("silvasonic.controller.seeder",),
        ("silvasonic.controller.worker_registry",),
    ),
    Rule(
        "silvasonic.analysis is imported by the analyzers only",
        ("silvasonic",),
        ("silvasonic.analysis",),
        allowed_importers=("silvasonic.analysis", "silvasonic.birdnet", "silvasonic.bats"),
    ),
    Rule(
        "core.database.pull and core.database.analysis_models are imported by the analyzers and "
        "silvasonic.analysis only",
        ("silvasonic",),
        ("silvasonic.core.database.pull", "silvasonic.core.database.analysis_models"),
        allowed_importers=(
            "silvasonic.analysis",
            "silvasonic.bats",
            "silvasonic.birdnet",
            "silvasonic.core.database.pull",
            "silvasonic.core.database.analysis_models",
        ),
    ),
    Rule(
        "silvasonic.apikit imports no service, central application or station model",
        ("silvasonic.apikit",),
        (
            "silvasonic.core.database.models",
            *(f"silvasonic.{name}" for name in sorted(SERVICES | CENTRAL_APPS)),
        ),
    ),
)


def _source_roots() -> list[Path]:
    return sorted(
        path
        for pattern in (
            "packages/*/src/silvasonic",
            "services/*/src/silvasonic",
            "central/*/src/silvasonic",
        )
        for path in ROOT.glob(pattern)
    )


def _module_name(path: Path, source_root: Path) -> str:
    parts = ["silvasonic", *path.relative_to(source_root).with_suffix("").parts]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_package(path: Path) -> bool:
    return path.name == "__init__.py"


def _extract_dict_literal(tree: ast.Module, target_name: str) -> dict[object, object] | None:
    """Return a top-level literal dict assigned to ``target_name``, if any."""
    for node in tree.body:
        value: ast.expr | None = None
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == target_name for t in node.targets)
        ) or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == target_name
        ):
            value = node.value
        if value is not None:
            try:
                parsed = ast.literal_eval(value)
            except ValueError, SyntaxError:
                return None
            if isinstance(parsed, dict):
                return parsed
    return None


def _extract_lazy_home(tree: ast.Module) -> dict[str, str]:
    """Read a lazy package's ``_HOME: dict[str, str]`` mapping with ``ast``."""
    raw = _extract_dict_literal(tree, "_HOME")
    if not raw:
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _extract_lazy_table_imports(tree: ast.Module, module: str) -> list[Import]:
    """Read ``_LAZY_IMPORTS = {name: (module_name, attr)}`` entries as lazy imports."""
    raw = _extract_dict_literal(tree, "_LAZY_IMPORTS")
    if not raw:
        return []
    found: list[Import] = []
    for spec in raw.values():
        if isinstance(spec, tuple) and spec and isinstance(spec[0], str):
            target = spec[0]
            found.append(Import(module, target, 1, eager=False))
            if len(spec) >= 2 and isinstance(spec[1], str):
                found.append(Import(module, f"{target}.{spec[1]}", 1, eager=False))
    return found


def _resolve_relative_name(name: str, package: str) -> str | None:
    """Resolve a relative module name like ``'.labels'`` against ``package``."""
    stripped = name.lstrip(".")
    level = len(name) - len(stripped)
    if level == 0:
        return name
    if not package:
        return None
    anchor = package.split(".")
    if level - 1 > len(anchor):
        return None
    base_parts = anchor[: len(anchor) - (level - 1)]
    return ".".join([*base_parts, stripped] if stripped else base_parts)


def _attr_chain(node: ast.AST) -> list[str] | None:
    """Return dotted parts ``['a', 'b', 'c']`` for ``a.b.c``, else ``None``."""
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return parts[::-1]
    return None


def _type_checking_guard(test: ast.expr) -> bool | None:
    """Return ``True`` for ``TYPE_CHECKING``, ``False`` for ``not TYPE_CHECKING``, else ``None``."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _type_checking_guard(test.operand)
        return None if inner is None else not inner
    chain = _attr_chain(test)
    if chain and chain[-1] == "TYPE_CHECKING":
        return True
    return None


def _scan_module(
    tree: ast.Module, module: str, *, is_package: bool
) -> tuple[list[Import], list[DynamicImport], dict[str, str]]:
    """Collect static imports, dynamic import calls, and ``_HOME`` mappings for ``module``."""
    found: list[Import] = []
    dynamic: list[DynamicImport] = []
    package = module if is_package else module.rpartition(".")[0]
    lazy_home = _extract_lazy_home(tree) if is_package else {}
    found.extend(_extract_lazy_table_imports(tree, module))

    # Track local name -> fully qualified imported module across lexical scopes.
    bindings_stack: list[dict[str, str]] = [{}]
    scope_stack: list[str] = ["<module>"]
    handled_dynamic_ref_ids: set[int] = set()

    def mark_expr_chain(expr: ast.AST) -> None:
        cur: ast.AST = expr
        while isinstance(cur, ast.Attribute):
            handled_dynamic_ref_ids.add(id(cur))
            cur = cur.value
        handled_dynamic_ref_ids.add(id(cur))

    def is_getattr_call(node: ast.Call) -> bool:
        chain = _attr_chain(node.func)
        if not chain:
            return False
        if len(chain) == 1:
            return chain[0] == "getattr" or resolve_binding(chain[0]) == "builtins.getattr"
        root_bound = resolve_binding(chain[0])
        full = ".".join([root_bound, *chain[1:]]) if root_bound is not None else ".".join(chain)
        return full == "builtins.getattr"

    def resolve_binding(local_name: str) -> str | None:
        for frame in reversed(bindings_stack):
            if local_name in frame:
                return frame[local_name]
        return None

    def current_scope() -> str:
        return ".".join(scope_stack[1:]) if len(scope_stack) > 1 else "<module>"

    def call_arg(node: ast.Call, pos: int, kw: str) -> ast.expr | None:
        if len(node.args) > pos:
            return node.args[pos]
        for keyword in node.keywords:
            if keyword.arg == kw:
                return keyword.value
        return None

    def classify_dynamic_call(node: ast.Call) -> str | None:
        chain = _attr_chain(node.func)
        if not chain:
            return None
        if len(chain) == 1:
            local = chain[0]
            if local == "__import__":
                return "__import__"
            bound = resolve_binding(local)
            if bound == "importlib.import_module":
                return "importlib.import_module"
            if bound in {"builtins.__import__", "importlib.__import__"}:
                return "__import__"
            if bound == "runpy.run_module":
                return "runpy.run_module"
            return None
        root_bound = resolve_binding(chain[0])
        full = ".".join([root_bound, *chain[1:]]) if root_bound is not None else ".".join(chain)
        if full == "importlib.import_module":
            return "importlib.import_module"
        if full in {"builtins.__import__", "importlib.__import__"}:
            return "__import__"
        if full == "runpy.run_module":
            return "runpy.run_module"
        return None

    def resolved_dynamic_target(expr: ast.AST) -> str | None:
        """Resolve an expression that aliases importlib, runpy, import_module, or __import__."""
        chain = _attr_chain(expr)
        if not chain:
            return None
        if len(chain) == 1:
            local = chain[0]
            if local == "__import__":
                return "builtins.__import__"
            bound = resolve_binding(local)
            if bound in {
                "importlib",
                "builtins",
                "runpy",
                "importlib.import_module",
                "builtins.__import__",
                "importlib.__import__",
                "runpy.run_module",
            }:
                return bound
            return None
        root_bound = resolve_binding(chain[0])
        full = ".".join([root_bound, *chain[1:]]) if root_bound is not None else ".".join(chain)
        if full in {
            "importlib.import_module",
            "builtins.__import__",
            "importlib.__import__",
            "runpy.run_module",
        }:
            return full
        return None

    def resolved_silvasonic_module(expr: ast.AST) -> str | None:
        """Resolve an expression bound to a ``silvasonic`` module or package."""
        chain = _attr_chain(expr)
        if not chain:
            return None
        root_bound = resolve_binding(chain[0])
        if root_bound is None:
            return None
        full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
        if full == "silvasonic" or full.startswith("silvasonic."):
            return full
        return None

    def visit(node: ast.AST, *, eager: bool, in_tc: bool = False) -> None:
        if isinstance(node, ast.Import):
            scope = current_scope()
            for alias in node.names:
                found.append(Import(module, alias.name, node.lineno, eager, in_tc, scope))
                if alias.asname:
                    bindings_stack[-1][alias.asname] = alias.name
                else:
                    top = alias.name.split(".", 1)[0]
                    bindings_stack[-1][top] = top
        elif isinstance(node, ast.ImportFrom):
            scope = current_scope()
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, base] if base else anchor)
            found.append(Import(module, base, node.lineno, eager, in_tc, scope))
            for alias in node.names:
                if alias.name == "*":
                    found.append(Import(module, f"{base}.*", node.lineno, eager, in_tc, scope))
                    if base in {"importlib", "runpy"}:
                        dynamic.append(
                            DynamicImport(
                                importer=module,
                                scope=scope,
                                line=node.lineno,
                                call_name=f"from {base} import *",
                                literal_target=None,
                            )
                        )
                        if base == "importlib":
                            bindings_stack[-1]["import_module"] = "importlib.import_module"
                        else:
                            bindings_stack[-1]["run_module"] = "runpy.run_module"
                else:
                    full_target = f"{base}.{alias.name}" if base else alias.name
                    found.append(Import(module, full_target, node.lineno, eager, in_tc, scope))
                    local = alias.asname or alias.name
                    bindings_stack[-1][local] = full_target
        elif isinstance(node, ast.Assign):
            dyn_alias = resolved_dynamic_target(node.value)
            if dyn_alias is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bindings_stack[-1][target.id] = dyn_alias
            for child in ast.iter_child_nodes(node):
                visit(child, eager=eager, in_tc=in_tc)
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
            dyn_alias = resolved_dynamic_target(node.value)
            if dyn_alias is not None and isinstance(node.target, ast.Name):
                bindings_stack[-1][node.target.id] = dyn_alias
            for child in ast.iter_child_nodes(node):
                visit(child, eager=eager, in_tc=in_tc)
        elif isinstance(node, ast.Call):
            dyn_kind = classify_dynamic_call(node)
            if dyn_kind is not None:
                mark_expr_chain(node.func)
                name_kw = "mod_name" if dyn_kind == "runpy.run_module" else "name"
                name_expr = call_arg(node, 0, name_kw)
                literal_target: str | None = None
                if isinstance(name_expr, ast.Constant) and isinstance(name_expr.value, str):
                    raw_name = name_expr.value
                    if raw_name.startswith("."):
                        pkg_expr = (
                            call_arg(node, 1, "package")
                            if dyn_kind == "importlib.import_module"
                            else None
                        )
                        if isinstance(pkg_expr, ast.Constant) and isinstance(pkg_expr.value, str):
                            literal_target = _resolve_relative_name(raw_name, pkg_expr.value)
                        elif isinstance(pkg_expr, ast.Name) and pkg_expr.id in {
                            "__package__",
                            "__name__",
                        }:
                            literal_target = _resolve_relative_name(raw_name, package)
                    else:
                        literal_target = raw_name
                dynamic.append(
                    DynamicImport(
                        importer=module,
                        scope=current_scope(),
                        line=node.lineno,
                        call_name=dyn_kind,
                        literal_target=literal_target,
                    )
                )
                if literal_target is not None:
                    found.append(
                        Import(module, literal_target, node.lineno, eager, in_tc, current_scope())
                    )
            elif is_getattr_call(node) and node.args:
                obj_target = resolved_dynamic_target(node.args[0])
                attr_arg = node.args[1] if len(node.args) >= 2 else None
                attr_lit = (
                    attr_arg.value
                    if isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str)
                    else None
                )
                if obj_target == "importlib":
                    dynamic.append(
                        DynamicImport(
                            importer=module,
                            scope=current_scope(),
                            line=node.lineno,
                            call_name="getattr(importlib, ...)",
                            literal_target=None,
                        )
                    )
                elif obj_target == "runpy":
                    dynamic.append(
                        DynamicImport(
                            importer=module,
                            scope=current_scope(),
                            line=node.lineno,
                            call_name="getattr(runpy, ...)",
                            literal_target=None,
                        )
                    )
                elif obj_target == "builtins" and (attr_lit is None or attr_lit == "__import__"):
                    dynamic.append(
                        DynamicImport(
                            importer=module,
                            scope=current_scope(),
                            line=node.lineno,
                            call_name="getattr(builtins, '__import__')",
                            literal_target=None,
                        )
                    )
                elif (
                    attr_lit and (silva_mod := resolved_silvasonic_module(node.args[0])) is not None
                ):
                    found.append(
                        Import(
                            module,
                            f"{silva_mod}.{attr_lit}",
                            node.lineno,
                            eager,
                            in_tc,
                            current_scope(),
                        )
                    )
            for child in ast.iter_child_nodes(node):
                visit(child, eager=eager, in_tc=in_tc)
        elif isinstance(node, ast.Name | ast.Attribute):
            if (
                id(node) not in handled_dynamic_ref_ids
                and not isinstance(node.ctx, ast.Store)
                and (dyn_ref := resolved_dynamic_target(node))
                in {
                    "importlib.import_module",
                    "builtins.__import__",
                    "importlib.__import__",
                    "runpy.run_module",
                }
            ):
                mark_expr_chain(node)
                dynamic.append(
                    DynamicImport(
                        importer=module,
                        scope=current_scope(),
                        line=node.lineno,
                        call_name=dyn_ref,
                        literal_target=None,
                    )
                )
            if isinstance(node, ast.Attribute):
                chain = _attr_chain(node)
                if chain and len(chain) >= 2:
                    root_bound = resolve_binding(chain[0])
                    if root_bound is not None:
                        full = ".".join([root_bound, *chain[1:]])
                        if full.startswith("silvasonic."):
                            found.append(
                                Import(module, full, node.lineno, eager, in_tc, current_scope())
                            )
                visit(node.value, eager=eager, in_tc=in_tc)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            bindings_stack.append({})
            scope_stack.append(node.name)
            try:
                for child in ast.iter_child_nodes(node):
                    visit(child, eager=False, in_tc=in_tc)
            finally:
                scope_stack.pop()
                bindings_stack.pop()
        elif isinstance(node, ast.ClassDef):
            bindings_stack.append({})
            scope_stack.append(node.name)
            try:
                for child in ast.iter_child_nodes(node):
                    visit(child, eager=eager, in_tc=in_tc)
            finally:
                scope_stack.pop()
                bindings_stack.pop()
        elif isinstance(node, ast.Lambda):
            for child in ast.iter_child_nodes(node):
                visit(child, eager=False, in_tc=in_tc)
        elif (
            isinstance(node, ast.If) and (tc_branch := _type_checking_guard(node.test)) is not None
        ):
            if tc_branch:
                for child in node.body:
                    visit(child, eager=False, in_tc=True)
                for child in node.orelse:
                    visit(child, eager=eager, in_tc=in_tc)
            else:
                for child in node.body:
                    visit(child, eager=eager, in_tc=in_tc)
                for child in node.orelse:
                    visit(child, eager=False, in_tc=True)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, eager=eager, in_tc=in_tc)

    visit(tree, eager=True, in_tc=False)
    return found, dynamic, lazy_home


def imports_of(tree: ast.Module, module: str, *, is_package: bool) -> list[Import]:
    """Every name ``module`` imports, resolved to absolute names.

    ``from a import b`` yields ``a.b``: whether that is a module or a name in
    ``a`` is for the caller to tell, since only the caller knows the modules.
    """
    found, _, _ = _scan_module(tree, module, is_package=is_package)
    return found


@dataclass
class Graph:
    """The production modules and what each imports."""

    modules: set[str]
    imports: list[Import]
    lazy_exports: dict[str, dict[str, str]]
    dynamic_imports: list[DynamicImport]

    def resolve(self, name: str) -> str:
        """The module a name stands for: itself, or the module it is defined in."""
        if name in self.modules or not name.startswith("silvasonic."):
            return name
        parts = name.split(".")
        for end in range(len(parts) - 1, 0, -1):
            prefix = ".".join(parts[:end])
            attr = parts[end]
            if prefix in self.lazy_exports and attr in self.lazy_exports[prefix]:
                return self.lazy_exports[prefix][attr]
            if prefix in self.modules:
                return prefix
        return name

    def resolve_all(self, name: str) -> set[str]:
        """Resolve ``name`` to one or more target modules (expanding lazy ``*`` imports)."""
        if name.endswith(".*"):
            pkg = name[:-2]
            if pkg in self.lazy_exports:
                return {pkg, *self.lazy_exports[pkg].values()}
            return {pkg}
        return {self.resolve(name)}

    def edges(self) -> set[tuple[str, str, int, bool]]:
        """``(importer, imported module, line, eager)``, a name resolved to its module."""
        resolved: set[tuple[str, str, int, bool]] = set()
        for item in self.imports:
            for target in self.resolve_all(item.imported):
                resolved.add((item.importer, target, item.line, item.eager))
        return resolved

    def _adjacency(
        self,
        *,
        include_lazy: bool,
        excluded_lazy_edges: Collection[tuple[str, str, str]] = (),
    ) -> dict[str, set[str]]:
        adj: dict[str, set[str]] = {}
        for item in self.imports:
            if item.type_checking:
                continue
            if not include_lazy and not item.eager:
                continue
            for imported in self.resolve_all(item.imported):
                if not item.eager and any(
                    item.importer == exc_importer
                    and item.scope == exc_scope
                    and _under(imported, (exc_imported,))
                    for exc_importer, exc_scope, exc_imported in excluded_lazy_edges
                ):
                    continue
                targets = adj.setdefault(item.importer, set())
                targets.add(imported)
                # Importing a.b.c runs the __init__ of a.b first
                parts = imported.split(".")
                targets.update(
                    ".".join(parts[:end])
                    for end in range(2, len(parts))
                    if ".".join(parts[:end]) in self.modules
                )
        return adj

    def _eager_adjacency(self) -> dict[str, set[str]]:
        return self._adjacency(include_lazy=False)

    def chain(
        self,
        start: str,
        forbidden: tuple[str, ...],
        *,
        include_lazy: bool = False,
        excluded_lazy_edges: Collection[tuple[str, str, str]] = (),
    ) -> list[str] | None:
        """The shortest chain from ``start`` to a forbidden name.

        When ``include_lazy`` is ``False``, follows load-time (eager) edges
        only.  When ``True``, follows every runtime import along the whole
        chain (both top-level and inside functions, excluding ``TYPE_CHECKING``
        and any ``excluded_lazy_edges``).
        """
        adj = self._adjacency(
            include_lazy=include_lazy,
            excluded_lazy_edges=excluded_lazy_edges,
        )
        previous: dict[str, str | None] = {start: None}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            if current != start and _under(current, forbidden):
                path = [current]
                while (step := previous[path[-1]]) is not None:
                    path.append(step)
                return path[::-1]
            for target in sorted(adj.get(current, ())):
                if target not in previous:
                    previous[target] = current
                    queue.append(target)
        return None


def build_graph(roots: Iterable[Path]) -> Graph:
    modules: set[str] = set()
    imports: list[Import] = []
    lazy_exports: dict[str, dict[str, str]] = {}
    dynamic_imports: list[DynamicImport] = []
    for source_root in roots:
        for path in sorted(source_root.rglob("*.py")):
            module = _module_name(path, source_root)
            modules.add(module)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found, dynamic, home = _scan_module(tree, module, is_package=_is_package(path))
            imports.extend(found)
            dynamic_imports.extend(dynamic)
            if home:
                lazy_exports[module] = home
    return Graph(modules, imports, lazy_exports, dynamic_imports)


def violations(
    graph: Graph,
    rule: Rule,
    *,
    excluded_lazy_edges: Collection[tuple[str, str, str]] = (),
) -> set[tuple[str, str]]:
    """``(importer, imported)`` edges, or the start and end of a chain, that break ``rule``."""
    found: set[tuple[str, str]] = set()
    # Direct edges (eager and lazy — including inside functions) always count.
    for importer, imported, _, _ in graph.edges():
        if (
            _under(importer, rule.importers)
            and not _under(importer, rule.allowed_importers)
            and _under(imported, rule.forbidden)
        ):
            found.add((importer, imported))
    if rule.transitive:
        for module in sorted(graph.modules):
            if (
                _under(module, rule.importers)
                and not _under(module, rule.allowed_importers)
                and (
                    chain := graph.chain(
                        module,
                        rule.forbidden,
                        include_lazy=True,
                        excluded_lazy_edges=excluded_lazy_edges,
                    )
                )
            ):
                if len(chain) > 2:
                    found.add((module, " -> ".join(chain[1:])))
                else:
                    found.add((module, chain[1]))
    return found


def dynamic_import_violations(
    graph: Graph,
    allowlist: dict[tuple[str, str], str] = DYNAMIC_IMPORT_ALLOWLIST,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Report ``import_module`` / ``__import__`` with ``silvasonic.`` or unlisted non-literals.

    Returns ``(violations, stale_allowlist_keys)``.
    """
    found: list[str] = []
    matched: set[tuple[str, str]] = set()
    for call in graph.dynamic_imports:
        if call.literal_target is not None:
            if call.literal_target == "silvasonic" or call.literal_target.startswith("silvasonic."):
                found.append(
                    f"{call.importer}:{call.line} ({call.scope}): {call.call_name}("
                    f"{call.literal_target!r}) dynamically imports a silvasonic module"
                )
        else:
            key = (call.importer, call.scope)
            if key in allowlist:
                matched.add(key)
            else:
                found.append(
                    f"{call.importer}:{call.line} ({call.scope}): non-literal "
                    f"{call.call_name}(...) outside DYNAMIC_IMPORT_ALLOWLIST"
                )
    stale = sorted(set(allowlist) - matched)
    return sorted(found), stale


def central_disallowed_reaches(
    graph: Graph,
    central_apps: Collection[str] = CENTRAL_APPS,
    allowed: Collection[str] = CENTRAL_ALLOWED_MODULES,
) -> set[tuple[str, str]]:
    """Direct or transitive ``silvasonic.*`` reaches outside ``allowed``."""
    allowed_set = set(allowed)
    found: set[tuple[str, str]] = set()
    runtime = graph._adjacency(include_lazy=True)

    for app in sorted(central_apps):
        own_prefix = (f"silvasonic.{app}",)
        # 1. Direct imports (including lazy / TYPE_CHECKING and resolved _HOME targets)
        direct_by_importer: dict[str, set[str]] = {}
        for importer, imported, _, _ in graph.edges():
            if _under(importer, own_prefix) and imported.startswith("silvasonic."):
                direct_by_importer.setdefault(importer, set()).add(imported)
                if not _under(imported, own_prefix) and imported not in allowed_set:
                    found.add((importer, imported))

        # 2. Transitive chains following all runtime imports (module-level and inside functions)
        app_modules = sorted(m for m in graph.modules if _under(m, own_prefix))
        for start in app_modules:
            start_targets = set(runtime.get(start, ())) | direct_by_importer.get(start, set())
            previous: dict[str, str | None] = {start: None}
            queue = deque([start])
            while queue:
                current = queue.popleft()
                if (
                    current != start
                    and current.startswith("silvasonic.")
                    and not _under(current, own_prefix)
                    and current not in allowed_set
                ):
                    path = [current]
                    while (step := previous[path[-1]]) is not None:
                        path.append(step)
                    found.add((start, " -> ".join(path[::-1][1:])))
                    continue
                neighbors = start_targets if current == start else runtime.get(current, ())
                for target in sorted(neighbors):
                    if target not in previous and target.startswith("silvasonic."):
                        previous[target] = current
                        queue.append(target)

    return found


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_dist_name(requirement: str) -> str:
    match = re.match(r"^\s*([A-Za-z0-9_.-]+)", requirement)
    return _normalize_dist_name(match.group(1)) if match else ""


def _declared_distributions(pyproject_path: Path) -> set[str]:
    with pyproject_path.open("rb") as handle:
        data = tomllib.load(handle)
    project = data.get("project", {})
    raw: list[str] = []
    deps = project.get("dependencies", [])
    if isinstance(deps, list):
        raw.extend(item for item in deps if isinstance(item, str))
    opt_deps = project.get("optional-dependencies", {})
    if isinstance(opt_deps, dict):
        for group in opt_deps.values():
            if isinstance(group, list):
                raw.extend(item for item in group if isinstance(item, str))
    return {name for req in raw if (name := _requirement_dist_name(req))}


@functools.lru_cache(maxsize=1)
def _cached_packages_distributions() -> Mapping[str, Sequence[str]]:
    return importlib.metadata.packages_distributions()


def undeclared_dependency_violations(
    root: Path = ROOT,
    *,
    graph: Graph | None = None,
    reexported: Mapping[str, Collection[str]] = REEXPORTED_MODULES,
    packages_to_dists: Mapping[str, Sequence[str]] | None = None,
) -> list[str]:
    """Report third-party modules imported by a package without declaring them in pyproject.toml."""
    pkg_dist_map = (
        _cached_packages_distributions() if packages_to_dists is None else packages_to_dists
    )
    stdlib = sys.stdlib_module_names
    found: list[str] = []

    imports_by_module: dict[str, list[Import]] | None = None
    if graph is not None:
        imports_by_module = {}
        for item in graph.imports:
            imports_by_module.setdefault(item.importer, []).append(item)

    pkg_dirs = sorted(
        path
        for pattern in ("packages/*", "services/*", "central/*")
        for path in root.glob(pattern)
        if path.is_dir()
    )
    for pkg_dir in pkg_dirs:
        pyproject = pkg_dir / "pyproject.toml"
        src_root = pkg_dir / "src" / "silvasonic"
        if not pyproject.is_file() or not src_root.is_dir():
            continue

        declared = _declared_distributions(pyproject)
        reexported_mods: set[str] = set()
        for dist in declared:
            reexported_mods.update(reexported.get(dist, ()))

        rel_pkg = pkg_dir.relative_to(root).as_posix()
        seen_missing: set[tuple[str, str]] = set()
        for path in sorted(src_root.rglob("*.py")):
            module = _module_name(path, src_root)
            # The shared graph holds production modules only; the others are read here.
            if graph is not None and imports_by_module is not None and module in graph.modules:
                imports = imports_by_module.get(module, [])
            else:
                tree = ast.parse(path.read_text(encoding="utf-8"))
                imports, _, _ = _scan_module(tree, module, is_package=_is_package(path))
            for item in imports:
                top = item.imported.split(".", 1)[0]
                if not top or top == "silvasonic" or top in stdlib:
                    continue
                if top in reexported_mods:
                    continue
                dists = [_normalize_dist_name(d) for d in pkg_dist_map.get(top, ())]
                if not dists:
                    dists = [_normalize_dist_name(top)]
                if any(d in declared for d in dists):
                    continue
                key = (module, top)
                if key not in seen_missing:
                    seen_missing.add(key)
                    found.append(
                        f"{rel_pkg}: {module}:{item.line} imports undeclared third-party "
                        f"module {top!r} (distribution(s): {', '.join(dists)})"
                    )

    return sorted(found)


def _excluded_lazy_edges(
    rule_name: str,
    *,
    skip: LazyEdgeException | None = None,
) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (exc.importer, exc.scope, exc.imported)
        for edges in EXCEPTIONS.values()
        for exc in edges
        if exc.rule_name == rule_name and exc != skip
    )


def checked_violations(graph: Graph, rule: Rule) -> set[tuple[str, str]]:
    """Violations of ``rule`` after excluding its :data:`EXCEPTIONS` lazy edges."""
    return violations(
        graph,
        rule,
        excluded_lazy_edges=_excluded_lazy_edges(rule.name),
    )


def _repo_pythonpath() -> str:
    src_dirs = [
        str(path)
        for pattern in ("packages/*/src", "services/*/src", "central/*/src")
        for path in sorted(ROOT.glob(pattern))
        if path.is_dir()
    ]
    existing = os.environ.get("PYTHONPATH", "")
    return os.pathsep.join([*src_dirs, existing] if existing else src_dirs)


@pytest.fixture(scope="module")
def graph() -> Graph:
    roots = [root for root in _source_roots() if root.parts[-3] != "test-utils"]
    return build_graph(roots)


@pytest.mark.unit
class TestImportRules:
    """No production module crosses a package boundary the architecture closed."""

    @pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.name)
    def test_rule_holds(self, graph: Graph, rule: Rule) -> None:
        broken = sorted(checked_violations(graph, rule))
        assert not broken, f"{rule.name}:\n" + "\n".join(
            f"{importer} imports {imported}" for importer, imported in broken
        )

    def test_central_applications_reach_only_closed_allowlist(self, graph: Graph) -> None:
        """ADR-0058 §2.3: central apps reach only CENTRAL_ALLOWED_MODULES (direct + transitive)."""
        broken = sorted(central_disallowed_reaches(graph))
        assert not broken, (
            "central application reaches module outside CENTRAL_ALLOWED_MODULES:\n"
            + "\n".join(f"{importer} reaches {target}" for importer, target in broken)
        )

    def test_no_forbidden_dynamic_imports(self, graph: Graph) -> None:
        """R1: no silvasonic.* dynamic import and no unlisted non-literal dynamic import."""
        broken, stale = dynamic_import_violations(graph)
        assert not broken, "forbidden dynamic import(s):\n" + "\n".join(broken)
        assert not stale, (
            "DYNAMIC_IMPORT_ALLOWLIST entries no longer match; strike them:\n"
            + "\n".join(f"{mod}:{scope}" for mod, scope in stale)
        )

    def test_every_package_declares_its_third_party_imports(self, graph: Graph) -> None:
        """R2: every package declares every third-party module it imports in its pyproject.toml."""
        broken = undeclared_dependency_violations(ROOT, graph=graph)
        assert not broken, (
            "package imports third-party module not declared in its own pyproject.toml:\n"
            + "\n".join(broken)
        )

    def test_every_exception_still_breaks_a_rule(self, graph: Graph) -> None:
        """Every listed lazy edge exception must still prevent a real violation (ratchet)."""
        rules_by_name = {rule.name: rule for rule in RULES}
        stale: list[str] = []
        for group_name, edges in EXCEPTIONS.items():
            for exc in sorted(edges, key=lambda e: (e.rule_name, e.importer, e.scope, e.imported)):
                rule = rules_by_name.get(exc.rule_name)
                assert rule is not None and rule.transitive, (
                    f"exception {exc!r} must target a transitive rule in RULES"
                )
                with_all = checked_violations(graph, rule)
                without_exc = violations(
                    graph,
                    rule,
                    excluded_lazy_edges=_excluded_lazy_edges(rule.name, skip=exc),
                )
                if not (without_exc - with_all):
                    stale.append(f"{exc.importer}:{exc.scope} -> {exc.imported} ({group_name})")
        assert not stale, "exceptions no longer needed; strike them:\n" + "\n".join(stale)

    def test_lazy_packages_are_resolved(self, graph: Graph) -> None:
        """The rules see through ``core.schemas`` and ``core.database`` only via their ``_HOME``.

        A renamed or computed table would hide every name behind the package, silently.
        """
        for package in ("silvasonic.core.schemas", "silvasonic.core.database"):
            assert graph.lazy_exports.get(package), f"{package}: no literal _HOME table found"

    def test_every_service_has_modules(self, graph: Graph) -> None:
        """The lists name the packages there are: a renamed one would escape the rules."""
        packages = {_package(module) for module in graph.modules if module.count(".") >= 1}
        assert not SERVICES - packages, "services without modules; strike them from SERVICES"
        assert not CENTRAL_APPS - packages, (
            "central apps without modules; strike them from CENTRAL_APPS"
        )
        assert not packages - SERVICES - CENTRAL_APPS - LIBRARIES, (
            "a new package: add it to SERVICES, CENTRAL_APPS or LIBRARIES"
        )

    def test_starting_fleet_server_does_not_load_station_settings_schema(
        self, tmp_path: Path
    ) -> None:
        """ADR-0058 §2.3: starting the fleet server never loads station settings or models."""
        db_path = tmp_path / "fleet.db"
        marker = "__FLEET_MODULES__:"
        probe = (
            "import asyncio, json, sys\n"
            "from pathlib import Path\n"
            "import silvasonic.fleet.__main__\n"
            "from silvasonic.fleet.app import FleetServer, admin_app, public_app\n"
            "from silvasonic.fleet.settings import FleetServerSettings\n"
            "async def boot() -> None:\n"
            f"    server = FleetServer(FleetServerSettings(DB_PATH=Path({str(db_path)!r})))\n"
            "    assert public_app(server) is not None and admin_app(server) is not None\n"
            "    async with server.running():\n"
            "        pass\n"
            "asyncio.run(boot())\n"
            "loaded = sorted(\n"
            "    m for m in sys.modules if m == 'silvasonic' or m.startswith('silvasonic.')\n"
            ")\n"
            f"print({marker!r} + json.dumps(loaded))\n"
        )
        env = {**os.environ, "PYTHONPATH": _repo_pythonpath(), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"fleet startup probe failed:\n{proc.stderr}"
        payload_line = next(
            (line for line in proc.stdout.splitlines() if line.startswith(marker)),
            None,
        )
        assert payload_line is not None, f"missing probe output:\n{proc.stdout}"
        loaded = set(json.loads(payload_line.removeprefix(marker)))
        assert "silvasonic.core.schemas.settings" not in loaded
        assert "silvasonic.core.database.models" not in loaded
        outside = sorted(
            m
            for m in loaded
            if m != "silvasonic"
            and not _under(m, ("silvasonic.fleet",))
            and m not in CENTRAL_ALLOWED_MODULES
        )
        assert not outside, (
            "starting fleet server loaded silvasonic modules outside CENTRAL_ALLOWED_MODULES:\n"
            + "\n".join(outside)
        )

    def test_every_core_schemas_public_name_is_importable(self) -> None:
        """Making core.schemas.__init__ lazy keeps every public name in __all__ importable."""
        import silvasonic.core.schemas as schemas_pkg

        assert schemas_pkg.__all__
        for name in schemas_pkg.__all__:
            assert getattr(schemas_pkg, name) is not None


def _graph_of(files: dict[str, str]) -> Graph:
    """A graph of modules given as ``{module: source}``; a name ending in ``/`` is a package."""
    modules: set[str] = set()
    imports: list[Import] = []
    lazy_exports: dict[str, dict[str, str]] = {}
    dynamic_imports: list[DynamicImport] = []
    for name, source in files.items():
        is_package = name.endswith("/")
        module = name.rstrip("/")
        modules.add(module)
        tree = ast.parse(textwrap.dedent(source))
        found, dynamic, home = _scan_module(tree, module, is_package=is_package)
        imports.extend(found)
        dynamic_imports.extend(dynamic)
        if home:
            lazy_exports[module] = home
    return Graph(modules, imports, lazy_exports, dynamic_imports)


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

    def test_controller_seeder_cannot_import_worker_registry(self) -> None:
        """R4: gate rules catch a re-introduced seeder -> worker_registry import."""
        graph = _graph_of(
            {
                "silvasonic.controller/": "",
                "silvasonic.controller.seeder": (
                    "from silvasonic.controller.worker_registry import SYSTEM_WORKERS\n"
                ),
                "silvasonic.controller.worker_registry": "SYSTEM_WORKERS = {}\n",
            }
        )
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert ("silvasonic.controller.seeder", "silvasonic.controller.worker_registry") in broken

    def test_central_closed_allowlist_catches_direct_and_transitive_reaches(self) -> None:
        """ADR-0058 §2.3: catches both direct unlisted imports and transitive eager chains."""
        graph = _graph_of(
            {
                "silvasonic.fleet/": "",
                "silvasonic.fleet.app": (
                    "from silvasonic.core.schemas import fleet\n"
                    "def f():\n"
                    "    from silvasonic.core import redis\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.redis": "",
                "silvasonic.core.schemas/": "from . import settings\n",
                "silvasonic.core.schemas.fleet": "",
                "silvasonic.core.schemas.settings": "",
            }
        )
        found = central_disallowed_reaches(graph)
        assert ("silvasonic.fleet.app", "silvasonic.core.redis") in found
        assert (
            "silvasonic.fleet.app",
            "silvasonic.core.schemas -> silvasonic.core.schemas.settings",
        ) in found

    def test_service_cannot_import_central_and_central_cannot_import_central(self) -> None:
        """ADR-0058 §2.3: station services and distinct central apps stay isolated."""
        graph = _graph_of(
            {
                "silvasonic.api/": "",
                "silvasonic.api.app": "import silvasonic.fleet.app\n",
                "silvasonic.fleet/": "",
                "silvasonic.fleet.app": "import silvasonic.atlas.app\n",
                "silvasonic.atlas/": "",
                "silvasonic.atlas.app": "",
            }
        )
        api_broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert ("silvasonic.api.app", "silvasonic.fleet.app") in api_broken
        central_broken = central_disallowed_reaches(graph, central_apps={"fleet", "atlas"})
        assert ("silvasonic.fleet.app", "silvasonic.atlas.app") in central_broken

    def test_r1_fleet_agent_held_to_database_and_transitive_sees_function_imports(self) -> None:
        """R1 (seeds 5, E03a, E03b): fleet_agent forbids DATABASE; chains see function imports."""
        graph = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.agent": (
                    "import sqlalchemy\ndef helper():\n    import sqlite3\n"
                ),
                "silvasonic.network_helper/": "",
                "silvasonic.network_helper.service": ("def run():\n    import sqlite3\n"),
                "silvasonic.network_helper.chain": (
                    "def run():\n    import silvasonic.core.db_wrapper\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.db_wrapper": "import sqlalchemy\n",
            }
        )
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert any(
            imp == "silvasonic.fleet_agent.agent" and "sqlalchemy" in tgt for imp, tgt in broken
        ), broken
        assert any(
            imp == "silvasonic.fleet_agent.agent" and "sqlite3" in tgt for imp, tgt in broken
        ), broken
        assert any(
            imp == "silvasonic.network_helper.service" and "sqlite3" in tgt for imp, tgt in broken
        ), broken
        assert any(
            imp == "silvasonic.network_helper.chain" and "sqlalchemy" in tgt for imp, tgt in broken
        ), broken

    def test_r1_dynamic_imports_caught_for_silvasonic_and_database(self) -> None:
        """R1 (seed 2): importlib.import_module and __import__ are seen by the graph."""
        graph = _graph_of(
            {
                "silvasonic.bats/": "",
                "silvasonic.bats.bad": (
                    "import importlib\n"
                    "def f():\n"
                    "    importlib.import_module('silvasonic.birdnet.labels')\n"
                    "    __import__('silvasonic.birdnet.engine')\n"
                ),
                "silvasonic.birdnet/": "",
                "silvasonic.birdnet.labels": "",
                "silvasonic.birdnet.engine": "",
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.bad": (
                    "import importlib\ndef f():\n    importlib.import_module('sqlite3')\n"
                ),
            }
        )
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert ("silvasonic.bats.bad", "silvasonic.birdnet.labels") in broken
        assert ("silvasonic.bats.bad", "silvasonic.birdnet.engine") in broken
        assert any(
            imp == "silvasonic.fleet_agent.bad" and "sqlite3" in tgt for imp, tgt in broken
        ), broken

    def test_r1_dynamic_import_violations_and_allowlist_ratchet(self) -> None:
        """R1 (seed 2): silvasonic.* literals and unlisted non-literals are reported."""
        graph = _graph_of(
            {
                "silvasonic.bats/": "",
                "silvasonic.bats.bad": (
                    "import importlib\n"
                    "from importlib import import_module\n"
                    "def f(name: str):\n"
                    "    importlib.import_module('silvasonic.birdnet.labels')\n"
                    "    import_module('.labels', package='silvasonic.birdnet')\n"
                    "    __import__('silvasonic.core.ids')\n"
                    "    importlib.import_module(name)\n"
                ),
                "silvasonic.network_helper/": "",
                "silvasonic.network_helper.ok": (
                    "import importlib\n"
                    "def connect():\n"
                    "    importlib.import_module('dbus_fast.aio')\n"
                ),
            }
        )
        found, stale = dynamic_import_violations(
            graph,
            allowlist={("silvasonic.core.schemas", "__getattr__"): "stale"},
        )
        assert any("silvasonic.birdnet.labels" in msg for msg in found), found
        assert any("silvasonic.core.ids" in msg for msg in found), found
        assert any("non-literal importlib.import_module" in msg for msg in found), found
        assert not any("network_helper.ok" in msg for msg in found), found
        assert stale == [("silvasonic.core.schemas", "__getattr__")]

    def test_r3_pull_and_analysis_models_restricted_to_analyzers_and_analysis(self) -> None:
        """R3 (seed 8): only analyzers and silvasonic.analysis may import pull/analysis_models."""
        graph = _graph_of(
            {
                "silvasonic.api/": "",
                "silvasonic.api.bad": (
                    "from silvasonic.core.database.pull import release_exhausted\n"
                    "from silvasonic.core.database.analysis_models import register_analysis_model\n"
                ),
                "silvasonic.bats/": "",
                "silvasonic.bats.ok": (
                    "from silvasonic.core.database.pull import count_pending\n"
                    "from silvasonic.core.database.analysis_models import register_analysis_model\n"
                ),
                "silvasonic.birdnet/": "",
                "silvasonic.birdnet.ok": ("from silvasonic.core.database.pull import claim_next\n"),
                "silvasonic.analysis/": "",
                "silvasonic.analysis.ok": ("from silvasonic.core.database.pull import finish\n"),
                "silvasonic.core/": "",
                "silvasonic.core.database/": "",
                "silvasonic.core.database.pull": "",
                "silvasonic.core.database.analysis_models": "",
            }
        )
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert ("silvasonic.api.bad", "silvasonic.core.database.pull") in broken
        assert ("silvasonic.api.bad", "silvasonic.core.database.analysis_models") in broken
        assert not any(imp.endswith(".ok") for imp, _ in broken), broken

    def test_m1_lazy_package_home_resolution_catches_all_spellings(self) -> None:
        """R8 M1: names from lazy core.schemas / core.database resolve to their home module."""
        schemas_init = (
            "_HOME: dict[str, str] = {\n"
            "    'StationSettings': 'silvasonic.core.schemas.settings',\n"
            "    'MicrophoneProfile': 'silvasonic.core.schemas.microphones',\n"
            "}\n"
        )
        db_init = "_HOME = {\n    'get_session': 'silvasonic.core.database.session',\n}\n"
        graph = _graph_of(
            {
                "silvasonic.core/": "",
                "silvasonic.core.schemas/": schemas_init,
                "silvasonic.core.schemas.settings": "",
                "silvasonic.core.schemas.microphones": "",
                "silvasonic.core.schemas.api": (
                    "from silvasonic.core.schemas import StationSettings\n"
                ),
                "silvasonic.core.database/": db_init,
                "silvasonic.core.database.session": "",
                "silvasonic.fleet/": "",
                "silvasonic.fleet.func_schema": (
                    "def f():\n    from silvasonic.core.schemas import StationSettings\n"
                ),
                "silvasonic.fleet.unreferenced": (
                    "from silvasonic.core.schemas import StationSettings\n"
                ),
                "silvasonic.fleet.func_db": (
                    "def f():\n    from silvasonic.core.database import get_session\n"
                ),
                "silvasonic.fleet.star": "from silvasonic.core.schemas import *\n",
                "silvasonic.fleet.attr": (
                    "import silvasonic.core.schemas as s\ndef f():\n    return s.StationSettings\n"
                ),
                "silvasonic.fleet.via_allowed": "from silvasonic.core.schemas import api\n",
                "silvasonic.fleet.allowed_lazy": (
                    "from silvasonic.core.schemas import MicrophoneProfile\n"
                ),
            }
        )
        found = central_disallowed_reaches(graph)
        assert ("silvasonic.fleet.func_schema", "silvasonic.core.schemas.settings") in found
        assert ("silvasonic.fleet.unreferenced", "silvasonic.core.schemas.settings") in found
        assert ("silvasonic.fleet.func_db", "silvasonic.core.database.session") in found
        assert ("silvasonic.fleet.star", "silvasonic.core.schemas.settings") in found
        assert ("silvasonic.fleet.attr", "silvasonic.core.schemas.settings") in found
        assert (
            "silvasonic.fleet.via_allowed",
            "silvasonic.core.schemas.api -> silvasonic.core.schemas.settings",
        ) in found
        assert not any(imp == "silvasonic.fleet.allowed_lazy" for imp, _ in found), found

    def test_r3_finding3_central_chain_follows_function_imports_in_shared_modules(self) -> None:
        """Review r3 F3: central reachability follows function-level imports across the chain."""
        schemas_init = (
            "_HOME: dict[str, str] = {\n"
            "    'StationSettings': 'silvasonic.core.schemas.settings',\n"
            "}\n"
        )
        graph = _graph_of(
            {
                "silvasonic.core/": "",
                "silvasonic.core.schemas/": schemas_init,
                "silvasonic.core.schemas.settings": "",
                "silvasonic.core.schemas.api": (
                    "def helper():\n    from silvasonic.core.schemas import StationSettings\n"
                ),
                "silvasonic.core.logging": ("def emit():\n    from silvasonic.core import redis\n"),
                "silvasonic.core.redis": "",
                "silvasonic.fleet/": "",
                "silvasonic.fleet.via_allowed_lazy": (
                    "from silvasonic.core.schemas import api\nimport silvasonic.core.logging\n"
                ),
            }
        )
        found = central_disallowed_reaches(graph)
        assert (
            "silvasonic.fleet.via_allowed_lazy",
            "silvasonic.core.schemas.api -> silvasonic.core.schemas.settings",
        ) in found, found
        assert (
            "silvasonic.fleet.via_allowed_lazy",
            "silvasonic.core.logging -> silvasonic.core.redis",
        ) in found, found

    def test_r2_undeclared_third_party_import_caught(self, tmp_path: Path) -> None:
        """R2 (seed 12 / E05b): undeclared third-party imports fail; re-exports pass."""
        api_dir = tmp_path / "services" / "api"
        src_dir = api_dir / "src" / "silvasonic" / "api"
        src_dir.mkdir(parents=True)
        (api_dir / "pyproject.toml").write_text(
            '[project]\nname = "silvasonic-api"\n'
            'dependencies = ["fastapi>=0.115.0", "pydantic>=2.0.0"]\n',
            encoding="utf-8",
        )
        (src_dir / "__init__.py").write_text("", encoding="utf-8")
        (src_dir / "app.py").write_text(
            "import importlib\n"
            "import json\n"
            "import onnxruntime\n"
            "from starlette.responses import Response\n"
            "from pydantic_core import PydanticCustomError\n"
            "def f():\n"
            "    importlib.import_module('anyio')\n",
            encoding="utf-8",
        )
        broken = undeclared_dependency_violations(tmp_path)
        assert any("'onnxruntime'" in msg for msg in broken), broken
        assert any("'anyio'" in msg for msg in broken), broken
        assert not any("'starlette'" in msg for msg in broken), broken
        assert not any("'pydantic_core'" in msg for msg in broken), broken
        assert not any("'json'" in msg for msg in broken), broken

    def test_finding5_transitive_chain_sees_function_imports_in_later_modules(self) -> None:
        """Finding 5: transitive rules follow function-level imports across the whole chain."""
        graph = _graph_of(
            {
                "silvasonic.network_helper/": "",
                "silvasonic.network_helper.zz": "import silvasonic.core.zzz\n",
                "silvasonic.core/": "",
                "silvasonic.core.zzz": "def g():\n    import sqlalchemy\n",
            }
        )
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert any(
            imp == "silvasonic.network_helper.zz"
            and "silvasonic.core.zzz" in tgt
            and "sqlalchemy" in tgt
            for imp, tgt in broken
        ), broken

    def test_finding9a_aliased_import_module_and_dunder_import_caught(self) -> None:
        """Finding 9a: local aliases of importlib.import_module / __import__ are caught."""
        graph = _graph_of(
            {
                "silvasonic.bats/": "",
                "silvasonic.bats.aliased": (
                    "import importlib\n"
                    "def f():\n"
                    "    im = importlib.import_module\n"
                    "    im('silvasonic.birdnet.labels')\n"
                    "    bi = __import__\n"
                    "    bi('silvasonic.birdnet.engine')\n"
                ),
                "silvasonic.birdnet/": "",
                "silvasonic.birdnet.labels": "",
                "silvasonic.birdnet.engine": "",
            }
        )
        dyn_v, _ = dynamic_import_violations(graph, allowlist={})
        assert any("silvasonic.birdnet.labels" in msg for msg in dyn_v), dyn_v
        assert any("silvasonic.birdnet.engine" in msg for msg in dyn_v), dyn_v
        broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert ("silvasonic.bats.aliased", "silvasonic.birdnet.labels") in broken
        assert ("silvasonic.bats.aliased", "silvasonic.birdnet.engine") in broken

    def test_r3_finding1_exception_does_not_hide_load_time_db_import(self) -> None:
        """Review r3 F1 (scenario A): load-time DB import in core.service is never excepted."""
        graph = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.__main__": (
                    "from silvasonic.core.service import SilvaService\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.service": (
                    "import silvasonic.core.database.session\n"
                    "import sqlalchemy\n"
                    "class SilvaService:\n"
                    "    pass\n"
                ),
                "silvasonic.core.database/": "",
                "silvasonic.core.database.session": "import sqlalchemy\n",
            }
        )
        fleet_rule = next(r for r in RULES if r.name == "the Fleet Agent reaches not core.database")
        broken = checked_violations(graph, fleet_rule)
        assert broken, "load-time DB import in core.service must not be hidden by EXCEPTIONS"

    def test_r3_finding1_exception_does_not_hide_second_chain_from_fleet_agent(self) -> None:
        """Review r3 F1 (scenario B): an excepted lazy edge must not mask another DB chain."""
        graph = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.__main__": (
                    "from silvasonic.core.service import SilvaService\n"
                    "def run():\n"
                    "    import silvasonic.core.z_helper\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.service": (
                    "class SilvaService:\n"
                    "    async def _refresh_config(self):\n"
                    "        from silvasonic.core.database.session import get_read_session\n"
                    "        from sqlalchemy import select\n"
                ),
                "silvasonic.core.z_helper": "def f():\n    import sqlite3\n",
                "silvasonic.core.database/": "",
                "silvasonic.core.database.session": "import sqlalchemy\n",
            }
        )
        fleet_rule = next(r for r in RULES if r.name == "the Fleet Agent reaches not core.database")
        broken = checked_violations(graph, fleet_rule)
        assert any(
            imp == "silvasonic.fleet_agent.__main__"
            and "silvasonic.core.z_helper" in tgt
            and "sqlite3" in tgt
            for imp, tgt in broken
        ), broken

    def test_r3_finding1_lazy_only_excepted_edge_passes_and_mixed_eager_fails(self) -> None:
        """Review r3 F1 control: lazy-only core.service passes; adding an eager import fails."""
        fleet_rule = next(r for r in RULES if r.name == "the Fleet Agent reaches not core.database")
        lazy_only = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.__main__": (
                    "from silvasonic.core.service import SilvaService\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.service": (
                    "class SilvaService:\n"
                    "    async def _refresh_config(self):\n"
                    "        from silvasonic.core.database.session import get_read_session\n"
                    "        from sqlalchemy import select\n"
                ),
                "silvasonic.core.database/": "",
                "silvasonic.core.database.session": "import sqlalchemy\n",
            }
        )
        assert checked_violations(lazy_only, fleet_rule) == set()

        mixed = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.__main__": (
                    "from silvasonic.core.service import SilvaService\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.service": (
                    "import sqlalchemy\n"
                    "class SilvaService:\n"
                    "    async def _refresh_config(self):\n"
                    "        from silvasonic.core.database.session import get_read_session\n"
                    "        from sqlalchemy import select\n"
                ),
                "silvasonic.core.database/": "",
                "silvasonic.core.database.session": "import sqlalchemy\n",
            }
        )
        assert checked_violations(mixed, fleet_rule)

    def test_r3_finding7_dynamic_import_as_value_or_getattr_caught(self) -> None:
        """Review r3 F7: passing import_module/__import__ as a value or via getattr fails."""
        graph = _graph_of(
            {
                "silvasonic.bats/": "",
                "silvasonic.bats.partial_ref": (
                    "import functools\n"
                    "import importlib\n"
                    "def f():\n"
                    "    return functools.partial("
                    "importlib.import_module, 'silvasonic.birdnet.labels')\n"
                ),
                "silvasonic.bats.attr_ref": (
                    "import importlib\n"
                    "class C:\n"
                    "    def __init__(self):\n"
                    "        self.i = importlib.import_module\n"
                ),
                "silvasonic.bats.default_arg": (
                    "import importlib\ndef f(fn=importlib.import_module):\n    return fn\n"
                ),
                "silvasonic.bats.getattr_ref": (
                    "import builtins\n"
                    "import importlib\n"
                    "def f():\n"
                    "    getattr(importlib, 'import_module')('silvasonic.birdnet.labels')\n"
                    "    getattr(builtins, '__import__')('silvasonic.birdnet.engine')\n"
                ),
            }
        )
        dyn_v, _ = dynamic_import_violations(graph, allowlist={})
        assert any("bats.partial_ref" in msg for msg in dyn_v), dyn_v
        assert any("bats.attr_ref" in msg for msg in dyn_v), dyn_v
        assert any("bats.default_arg" in msg for msg in dyn_v), dyn_v
        assert any("bats.getattr_ref" in msg and "importlib" in msg for msg in dyn_v), dyn_v
        assert any("bats.getattr_ref" in msg and "__import__" in msg for msg in dyn_v), dyn_v

    def test_r4_finding2_lazy_edge_exception_is_scoped_to_named_function(self) -> None:
        """Review r4 F2: a DB import in another method of core.service is not excepted."""
        fleet_rule = next(r for r in RULES if r.name == "the Fleet Agent reaches not core.database")
        graph = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.__main__": (
                    "from silvasonic.core.service import SilvaService\n"
                ),
                "silvasonic.core/": "",
                "silvasonic.core.service": (
                    "class SilvaService:\n"
                    "    async def _refresh_config(self):\n"
                    "        from silvasonic.core.database.session import get_read_session\n"
                    "        from sqlalchemy import select\n"
                    "    async def _setup(self):\n"
                    "        from silvasonic.core.database.session import get_read_session\n"
                ),
                "silvasonic.core.database/": "",
                "silvasonic.core.database.session": "import sqlalchemy\n",
            }
        )
        broken = checked_violations(graph, fleet_rule)
        assert broken, "DB import in SilvaService._setup must not be hidden by _refresh_config"

    def test_r4_finding3_getattr_lazy_pkg_importlib_star_and_runpy_caught(self) -> None:
        """Review r4 F3: getattr on lazy pkg, from importlib import *, and runpy.run_module fail."""
        schemas_init = (
            "_HOME: dict[str, str] = {\n"
            "    'StationSettings': 'silvasonic.core.schemas.settings',\n"
            "}\n"
        )
        graph = _graph_of(
            {
                "silvasonic.core/": "",
                "silvasonic.core.schemas/": schemas_init,
                "silvasonic.core.schemas.settings": "",
                "silvasonic.fleet/": "",
                "silvasonic.fleet.getattr_schema": (
                    "from silvasonic.core import schemas\n"
                    "def f():\n"
                    "    return getattr(schemas, 'StationSettings')\n"
                ),
                "silvasonic.birdnet/": "",
                "silvasonic.birdnet.labels": "",
                "silvasonic.bats/": "",
                "silvasonic.bats.star_importlib": (
                    "from importlib import *\n"
                    "def f():\n"
                    "    return import_module('silvasonic.birdnet.labels')\n"
                ),
                "silvasonic.bats.runpy_call": (
                    "import runpy\ndef f():\n    return runpy.run_module('silvasonic.birdnet')\n"
                ),
            }
        )
        central_broken = central_disallowed_reaches(graph)
        assert (
            "silvasonic.fleet.getattr_schema",
            "silvasonic.core.schemas.settings",
        ) in central_broken, central_broken

        dyn_v, _ = dynamic_import_violations(graph, allowlist={})
        assert any("bats.star_importlib" in msg for msg in dyn_v), dyn_v
        assert any("bats.runpy_call" in msg and "silvasonic.birdnet" in msg for msg in dyn_v), dyn_v

        rule_broken = set().union(*(violations(graph, rule) for rule in RULES))
        assert ("silvasonic.bats.star_importlib", "silvasonic.birdnet.labels") in rule_broken
        assert ("silvasonic.bats.runpy_call", "silvasonic.birdnet") in rule_broken

    def test_r5_finding6_if_not_type_checking_runs_at_load_time(self) -> None:
        """Review r5 F6: `if not TYPE_CHECKING:` body runs at load time; its `else` is TC-only."""
        fleet_rule = next(r for r in RULES if r.name == "the Fleet Agent reaches not core.database")
        graph_body = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.agent": "import silvasonic.core.heartbeat\n",
                "silvasonic.core/": "",
                "silvasonic.core.heartbeat": (
                    "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    import sqlite3\n"
                ),
            }
        )
        broken = checked_violations(graph_body, fleet_rule)
        assert any(
            imp == "silvasonic.fleet_agent.agent"
            and "silvasonic.core.heartbeat" in tgt
            and "sqlite3" in tgt
            for imp, tgt in broken
        ), broken

        graph_else = _graph_of(
            {
                "silvasonic.fleet_agent/": "",
                "silvasonic.fleet_agent.agent": "import silvasonic.core.heartbeat\n",
                "silvasonic.core/": "",
                "silvasonic.core.heartbeat": (
                    "from typing import TYPE_CHECKING\n"
                    "if not TYPE_CHECKING:\n"
                    "    x = 1\n"
                    "else:\n"
                    "    import sqlite3\n"
                ),
            }
        )
        assert checked_violations(graph_else, fleet_rule) == set()

    def test_dunder_import_of_importlib_is_caught(self) -> None:
        """``importlib.__import__`` is the same function under a third name."""
        for source in (
            "import importlib\nimportlib.__import__('silvasonic.birdnet.labels')\n",
            "from importlib import __import__ as load\nload('silvasonic.birdnet.labels')\n",
            "import importlib\nload = importlib.__import__\n",
        ):
            _, dynamic, _ = _scan_module(ast.parse(source), "silvasonic.api.seed", is_package=False)
            assert dynamic, source
