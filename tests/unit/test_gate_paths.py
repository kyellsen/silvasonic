"""Gate rule G8: filesystem path ownership and no hand-built data-root paths (ADR-0042 §2.10).

Tables have G2 (``test_gate_table_writers.py``); files below the station data
root have this gate.  It reads every production module (``*/src/silvasonic``,
without the test utilities) with ``ast`` and checks two invariants:

1.  **Resolver ownership:** every call or reference (including callbacks and
    local aliases) to a path resolver from ``silvasonic.core.paths``,
    ``silvasonic.core.database.location.database_path``, or
    ``silvasonic.core.worker_marker.marker_path`` comes from a package listed
    in :data:`RESOLVER_OWNERSHIP` for that resolver (and for the named analyzer
    when calling ``analyzer_dir`` or ``models_dir``).  Where the calling
    function (including nested functions/closures), another method of the same
    class (via ``self.<attr>``), or a function/method using a module-level
    constant performs a filesystem write operation on the resolved path
    (across assignments, loops, ``with`` bindings, and comprehensions), the
    package must be in ``writers``, not merely ``readers``.
2.  **No hand-built data-root paths:** outside ``silvasonic.core.paths``, no
    production module builds a path under ``/var/lib/silvasonic``, ``/data``,
    the ``DEFAULT_*`` / ``*_ENV`` constants or path environment variables of
    ``core/paths.py``, or joins derived from ``data_root()`` (via ``/``,
    ``/=``, f-strings, ``.format()``, ``.joinpath()``, ``os.path.join()``,
    ``Path(a, b, ...)``, ``+``, or ``+=``, including through local variables,
    module-level constants, and ``self.<attr>`` inside the same class), nor
    climbs out of a resolver directory via ``.parent`` / ``.parents``,
    ``.with_name()``, ``os.path.dirname()``, or a literal ``".."`` segment (for
    file resolvers ``database_path`` and ``marker_path``, one ``.parent`` is
    their own containing directory, while a second ``.parent`` or ``.parents``
    climbs out), unless explicitly listed in the ratcheted allowlists with its
    reason.

**Known limits of both rules:** this is a static lint for ordinary code, not a
cross-module dataflow proof.  Most production code hands a resolved path on
through a constructor argument or a settings field, where no write can be
attributed to the resolver.  ``writers`` in :data:`RESOLVER_OWNERSHIP` is
therefore largely a declaration of who may write, checked only where the write
stands next to the resolver call.  In particular, the gate does not track:

*   paths passed onward through a constructor argument (such as the worker
    marker directory in ``silvasonic.controller.native_service``);
*   paths passed onward through a settings attribute to another function or
    module for either rule 1 (writes through
    ``Path(settings.RECORDINGS_DIR) / "x"``) or rule 2 (joins or ``.parent``
    on a settings attribute) — examples today, not a full list, are
    ``silvasonic.api.settings`` (``API_ANALYZER_WORKSPACES_PATH``, defaulting
    to ``data_root() or DEFAULT_DATA_DIR``, joined with an analyzer name in
    ``silvasonic.api.routes.detections``, ``silvasonic.api.routes.species``,
    and ``silvasonic.api.routes.storage`` via ``silvasonic.api.clips``) and
    ``silvasonic.processor.__main__`` / ``silvasonic.processor.janitor``
    (taking ``.parent`` of settings ``RECORDINGS_DIR`` as the clip-cleanup
    root);
*   cross-function return values from local helper functions (e.g.
    ``def _root(): return data_root()``) or default parameter values
    (e.g. ``def f(r=data_root()): ...``);
*   ``.parent`` and ``".."`` on a path bound in a class body: whether the
    attribute is the directory or a file in it is not told apart there;
*   ``%`` formatting of a path, and resolvers brought in by
    ``from silvasonic.core.paths import *`` (ruff's F403 reports that import);
*   indirect or custom filesystem write wrappers outside
    :data:`_WRITE_PATH_METHODS`, :data:`_WRITE_MODULE_FUNCS`, ``open()``, and
    ``os.open()`` with write flags.

Every entry in :data:`RESOLVER_OWNERSHIP`, :data:`HAND_BUILT_PATH_ALLOWLIST`,
:data:`PATH_CONSTANT_ALLOWLIST`, and :data:`PATH_ENV_ALLOWLIST` is ratcheted:
stale entries fail until removed, and any new public resolver added to
``core/paths.py`` fails until classified here.
"""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: Resolvers whose first positional argument selects an analyzer workspace.
ANALYZER_SCOPED_RESOLVERS: frozenset[str] = frozenset({"analyzer_dir", "models_dir"})

#: Resolvers that return a file path inside an owned directory (so one ``.parent``
#: stays in that directory, whereas ``.parent.parent`` or ``.parents`` climbs out).
FILE_PATH_RESOLVERS: frozenset[str] = frozenset({"database_path", "marker_path"})

#: Path methods that mutate the filesystem.
_WRITE_PATH_METHODS: frozenset[str] = frozenset(
    {
        "chmod",
        "hardlink_to",
        "mkdir",
        "rename",
        "replace",
        "rmdir",
        "symlink_to",
        "touch",
        "unlink",
        "write_bytes",
        "write_text",
    }
)

#: Module-qualified functions that mutate the filesystem.
_WRITE_MODULE_FUNCS: frozenset[str] = frozenset(
    {
        "os.makedirs",
        "os.mkdir",
        "os.remove",
        "os.removedirs",
        "os.rename",
        "os.replace",
        "os.rmdir",
        "os.unlink",
        "shutil.copy",
        "shutil.copy2",
        "shutil.copyfile",
        "shutil.copytree",
        "shutil.move",
        "shutil.rmtree",
        "soundfile.write",
        "tempfile.NamedTemporaryFile",
        "tempfile.mkstemp",
    }
)

_WRITE_OPEN_FLAGS = frozenset({"w", "a", "x", "+"})
_WRITE_OS_OPEN_FLAGS = frozenset({"O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"})
_WRITE_TARGET_ARG_METHODS = frozenset({"replace", "rename"})
_OS_PATH_DIRNAME_NAMES = frozenset({"os.path.dirname", "posixpath.dirname"})


@dataclass(frozen=True)
class PathOwnership:
    """Packages permitted to call a path resolver for reading or writing."""

    readers: frozenset[str] = frozenset()
    writers: frozenset[str] = frozenset()
    reason: str = ""

    @property
    def allowed(self) -> frozenset[str]:
        return self.readers | self.writers


#: Ownership of every resolver in ``core/paths.py`` plus ``core.worker_marker.marker_path``.
#: Keys are resolver names, or ``"<resolver>:<analyzer>"`` for analyzer-scoped resolvers.
RESOLVER_OWNERSHIP: dict[str, PathOwnership] = {
    "data_root": PathOwnership(
        readers=frozenset({"api", "controller"}),
        reason=(
            "api reads analyzer parent dir; controller reads disk stats via HostResourceCollector"
        ),
    ),
    "database_path": PathOwnership(
        readers=frozenset({"core"}),
        writers=frozenset({"api", "core"}),
        reason=(
            "core resolves/migrates/recovers the DB; api.recover_admin updates auth tables offline"
        ),
    ),
    "recorder_dir": PathOwnership(
        readers=frozenset({"analysis", "api", "birdnet"}),
        writers=frozenset({"controller", "processor"}),
        reason=(
            "analysis/api/birdnet read segments; controller creates mic dirs; "
            "processor Janitor prunes aged segments and journals"
        ),
    ),
    "processor_dir": PathOwnership(
        writers=frozenset({"processor"}),
        reason="processor owns its internal workspace",
    ),
    "config_dir": PathOwnership(
        reason="shipped read-only share/config directory (no current prod callers outside core)",
    ),
    "recorder_config_dir": PathOwnership(
        writers=frozenset({"controller"}),
        reason="controller is the sole writer of native recorder-config JSON files",
    ),
    "worker_markers_dir": PathOwnership(
        readers=frozenset({"core"}),
        writers=frozenset({"controller"}),
        reason="core.worker_marker resolves marker paths; controller creates/unlinks markers",
    ),
    "marker_path": PathOwnership(
        readers=frozenset({"analysis", "birdnet"}),
        writers=frozenset({"controller"}),
        reason="workers watch marker presence read-only (E-1); controller creates/unlinks markers",
    ),
    "models_dir:bats": PathOwnership(
        readers=frozenset({"bats"}),
        reason="bats reads its pinned ONNX model weights",
    ),
    "models_dir:birdnet": PathOwnership(
        readers=frozenset({"birdnet"}),
        reason="birdnet reads its pinned BirdNET model weights and label tables",
    ),
    "analyzer_dir:bats": PathOwnership(
        writers=frozenset({"bats", "processor"}),
        reason="bats writes clips; processor caches species portraits and prunes clips",
    ),
    "analyzer_dir:birdnet": PathOwnership(
        writers=frozenset({"birdnet", "processor"}),
        reason="birdnet writes clips; processor caches species portraits and prunes clips",
    ),
    "network_helper_dir": PathOwnership(
        writers=frozenset({"network_helper"}),
        reason="network_helper persists last_trial.json and wifi-country",
    ),
}

#: Non-station paths starting with ``/data/`` or ``/var/lib/silvasonic`` allowed
#: outside ``core/paths.py``, keyed by ``(module, literal)`` with the reason.
HAND_BUILT_PATH_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "silvasonic.fleet.settings",
        "/data/fleet/fleet.db",
    ): "off-station central container volume (deploy/fleet), not the station data root",
}

#: Allowed references to ``core/paths.py`` ``DEFAULT_*`` constants outside ``core/paths.py``.
PATH_CONSTANT_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "silvasonic.api.settings",
        "DEFAULT_DATA_DIR",
    ): "fallback parent dir for read-only analyzer workspaces when SILVASONIC_DATA_ROOT is unset",
}

#: Allowed direct ``os.environ`` / ``os.getenv`` reads of a ``core/paths.py`` path env var
#: outside ``core/paths.py``, keyed by ``(module, env_var_name)`` with the reason.
PATH_ENV_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "silvasonic.controller.seeder",
        "SILVASONIC_CONFIG_DIR",
    ): "E-2 shipped read-only share/config lookup with /app/config and repo walk-up fallback",
}

#: Per-analyzer path environment variables derived dynamically in ``core/paths.py``.
_DYNAMIC_ANALYZER_PATH_ENVS: frozenset[str] = frozenset(
    {
        "SILVASONIC_BIRDNET_DIR",
        "SILVASONIC_BATS_DIR",
        "SILVASONIC_BIRDNET_MODEL_DIR",
        "SILVASONIC_BATS_MODEL_DIR",
    }
)


@dataclass(frozen=True)
class CorePathExports:
    """Public resolvers, ``DEFAULT_*`` path constants, and ``*_ENV`` vars of ``core/paths.py``."""

    resolvers: frozenset[str]
    default_constants: frozenset[str]
    env_constants: dict[str, str]  # constant name -> env var string value

    @property
    def env_var_names(self) -> frozenset[str]:
        return frozenset(self.env_constants.values()) | _DYNAMIC_ANALYZER_PATH_ENVS


def core_path_exports(root: Path = ROOT) -> CorePathExports:
    """Read public resolvers, ``DEFAULT_*`` constants, and ``*_ENV`` vars from ``core/paths.py``."""
    paths_file = root / "packages" / "core" / "src" / "silvasonic" / "core" / "paths.py"
    tree = ast.parse(paths_file.read_text(encoding="utf-8"))
    resolvers: set[str] = set()
    default_constants: set[str] = set()
    env_constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            resolvers.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id.startswith("DEFAULT_"):
                    default_constants.add(target.id)
                elif (
                    target.id.endswith("_ENV")
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    env_constants[target.id] = node.value.value
    return CorePathExports(
        resolvers=frozenset(resolvers),
        default_constants=frozenset(default_constants),
        env_constants=env_constants,
    )


@dataclass(frozen=True)
class ResolverCall:
    """One call to a ``core/paths.py`` resolver or ``marker_path``."""

    module: str
    package: str
    line: int
    resolver_key: str
    writes: bool


@dataclass(frozen=True)
class HandBuiltPath:
    """One hand-built path below the station data root outside ``core/paths.py``."""

    module: str
    line: int
    detail: str
    literal: str | None = None
    kind: str = "literal"  # "literal" | "constant" | "env" | "join"


def _source_roots(root: Path = ROOT) -> list[Path]:
    return sorted(
        path
        for pattern in (
            "packages/*/src/silvasonic",
            "services/*/src/silvasonic",
            "central/*/src/silvasonic",
        )
        for path in root.glob(pattern)
        if path.parts[-3] != "test-utils"
    )


def _module_name(path: Path, source_root: Path) -> str:
    parts = ["silvasonic", *path.relative_to(source_root).with_suffix("").parts]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _package(module: str) -> str:
    return module.split(".")[1] if module.count(".") >= 1 else module


def public_path_resolvers(root: Path = ROOT) -> set[str]:
    """Return every public function defined in ``packages/core/src/silvasonic/core/paths.py``."""
    return set(core_path_exports(root).resolvers)


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            ids.add(id(node.body[0].value))
    return ids


def _attr_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return parts[::-1]
    return None


def _is_write_open_mode(call: ast.Call, mode_pos: int) -> bool:
    mode_expr: ast.expr | None = None
    if len(call.args) > mode_pos:
        mode_expr = call.args[mode_pos]
    else:
        for kw in call.keywords:
            if kw.arg == "mode":
                mode_expr = kw.value
                break
    if isinstance(mode_expr, ast.Constant) and isinstance(mode_expr.value, str):
        return any(flag in mode_expr.value for flag in _WRITE_OPEN_FLAGS)
    return False


def _target_names(target: ast.AST) -> list[str]:
    """Return all ``ast.Name.id`` identifiers bound by an assignment/loop/with target."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_target_names(elt))
        return names
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return []


def _propagate_taint(
    stmts: list[ast.AST],
    seed_sources: Mapping[int, set[int]],
    *,
    initial_taint: Mapping[str, set[int]] | None = None,
    stop_ids: Collection[int] = (),
) -> dict[str, set[int]]:
    """Propagate node-id taint across assignments, loops, ``with`` bindings, and comprehensions."""
    tainted_vars: dict[str, set[int]] = (
        {name: set(ids) for name, ids in initial_taint.items()} if initial_taint else {}
    )
    stop_set = set(stop_ids)

    def source_ids_of(expr: ast.AST) -> set[int]:
        ids: set[int] = set()
        stack: list[ast.AST] = [expr]
        while stack:
            sub = stack.pop()
            if id(sub) in stop_set:
                continue
            if id(sub) in seed_sources:
                ids.update(seed_sources[id(sub)])
            elif isinstance(sub, ast.Name) and sub.id in tainted_vars:
                ids.update(tainted_vars[sub.id])
            stack.extend(ast.iter_child_nodes(sub))
        return ids

    def bind_target(target: ast.AST, src: set[int]) -> bool:
        changed = False
        for name in _target_names(target):
            cur = tainted_vars.setdefault(name, set())
            before = len(cur)
            cur.update(src)
            if len(cur) != before:
                changed = True
        return changed

    for _ in range(6):
        changed = False
        for node in stmts:
            if isinstance(node, ast.Assign):
                if src := source_ids_of(node.value):
                    for target in node.targets:
                        if bind_target(target, src):
                            changed = True
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                if (src := source_ids_of(node.value)) and bind_target(node.target, src):
                    changed = True
            elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
                if (src := source_ids_of(node.iter)) and bind_target(node.target, src):
                    changed = True
            elif isinstance(node, ast.With | ast.AsyncWith):
                for item in node.items:
                    if (
                        item.optional_vars is not None
                        and (src := source_ids_of(item.context_expr))
                        and bind_target(item.optional_vars, src)
                    ):
                        changed = True
        if not changed:
            break

    return tainted_vars


def _has_os_open_write_flag(expr: ast.AST) -> bool:
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Attribute) and sub.attr in _WRITE_OS_OPEN_FLAGS:
            return True
        if isinstance(sub, ast.Name) and sub.id in _WRITE_OS_OPEN_FLAGS:
            return True
    return False


def _is_dotdot_segment(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        parts = expr.value.replace("\\", "/").split("/")
        return ".." in parts
    return False


class _ExpandAugmentedJoins(ast.NodeTransformer):
    """Read ``p /= x`` and ``p += x`` as ``p = p / x`` and ``p = p + x``."""

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        """Replace one augmented join by the assignment it stands for."""
        self.generic_visit(node)
        if not isinstance(node.op, ast.Div | ast.Add):
            return node
        left = ast.parse(ast.unparse(node.target), mode="eval").body
        joined = ast.BinOp(left=left, op=node.op, right=node.value)
        assign = ast.Assign(targets=[node.target], value=joined)
        for new in (*ast.walk(left), joined, assign):
            ast.copy_location(new, node)
        return assign


def _child_functions(scope_node: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return direct nested functions/methods under ``scope_node`` without descending past them."""
    children: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    stack: list[ast.AST] = list(ast.iter_child_nodes(scope_node))
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.FunctionDef | ast.AsyncFunctionDef):
            children.append(cur)
            continue
        stack.extend(ast.iter_child_nodes(cur))
    return children


def _func_shadowed_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return parameter/local names bound inside ``fn`` (excluding ``global``/``nonlocal``)."""
    stmts = _scope_nodes(fn)
    declared_outer: set[str] = set()
    for node in stmts:
        if isinstance(node, ast.Global | ast.Nonlocal):
            declared_outer.update(node.names)

    bound: set[str] = {
        arg.arg
        for arg in (
            *fn.args.posonlyargs,
            *fn.args.args,
            *fn.args.kwonlyargs,
            *([fn.args.vararg] if fn.args.vararg else ()),
            *([fn.args.kwarg] if fn.args.kwarg else ()),
        )
    }
    for node in stmts:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bound.update(_target_names(target))
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr | ast.For | ast.AsyncFor):
            bound.update(_target_names(node.target))
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    bound.update(_target_names(item.optional_vars))
    return bound - declared_outer


def _propagate_scope_tree(
    root_scope: ast.AST,
    seed_sources: Mapping[int, set[int]],
    *,
    initial_taint: Mapping[str, set[int]] | None = None,
    stop_ids: Collection[int] = (),
) -> dict[int, dict[str, set[int]]]:
    """Compute tainted variable maps for ``root_scope`` and every nested function beneath it.

    Each nested function inherits its enclosing scope's tainted names minus any
    names the nested function itself shadows via parameters or local bindings.
    """
    result: dict[int, dict[str, set[int]]] = {}

    def visit(scope: ast.AST, inherited: Mapping[str, set[int]] | None) -> None:
        tainted = _propagate_taint(
            _scope_nodes(scope),
            seed_sources,
            initial_taint=inherited,
            stop_ids=stop_ids,
        )
        result[id(scope)] = tainted
        for child in _child_functions(scope):
            shadowed = _func_shadowed_names(child)
            child_inherited = {k: v for k, v in tainted.items() if k not in shadowed}
            visit(child, child_inherited)

    visit(root_scope, initial_taint)
    return result


def _scan_scope_writes(
    scope_node: ast.AST,
    seed_sources: Mapping[int, set[int]],
    module_bindings: dict[str, str],
    *,
    tainted_vars: Mapping[str, set[int]] | None = None,
) -> set[int]:
    """Return originating resolver call ids written to within ``scope_node``."""
    stmts = _scope_nodes(scope_node)
    resolved_taint = _propagate_taint(stmts, seed_sources) if tainted_vars is None else tainted_vars
    written_ids: set[int] = set()

    def source_ids_of(expr: ast.AST) -> set[int]:
        ids: set[int] = set()
        for sub in ast.walk(expr):
            if id(sub) in seed_sources:
                ids.update(seed_sources[id(sub)])
            elif isinstance(sub, ast.Name) and sub.id in resolved_taint:
                ids.update(resolved_taint[sub.id])
        return ids

    for node in stmts:
        # 0. Any reference to a write method on a tainted path (including bound methods
        #    passed to `asyncio.to_thread(p.unlink)` or stored as callbacks)
        if isinstance(node, ast.Attribute) and node.attr in _WRITE_PATH_METHODS:
            if recv_ids := source_ids_of(node.value):
                written_ids.update(recv_ids)
            continue

        if not isinstance(node, ast.Call):
            continue
        # 1. Method call on a path (`p.unlink()`, `p.write_text(...)`, `p.open("w")`,
        #    or destination argument of `tmp.replace(dest)` / `tmp.rename(dest)`)
        if isinstance(node.func, ast.Attribute):
            method = node.func.attr
            recv_ids = source_ids_of(node.func.value)
            matched_write = False
            if recv_ids and (
                method in _WRITE_PATH_METHODS or (method == "open" and _is_write_open_mode(node, 0))
            ):
                written_ids.update(recv_ids)
                matched_write = True
            if method in _WRITE_TARGET_ARG_METHODS:
                if node.args:
                    written_ids.update(source_ids_of(node.args[0]))
                    matched_write = True
                for kw in node.keywords:
                    if kw.arg == "target":
                        written_ids.update(source_ids_of(kw.value))
                        matched_write = True
            if matched_write:
                continue

        # 2. Builtin `open(path, "w")`
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            if node.args and _is_write_open_mode(node, 1):
                written_ids.update(source_ids_of(node.args[0]))
            continue

        # 3. Module write functions (`os.unlink`, `shutil.rmtree`, `soundfile.write`, `os.open`)
        #    called directly or passed as a callable arg (e.g. `to_thread(shutil.rmtree, p)`).
        chain = _attr_chain(node.func)
        full = (
            ".".join([module_bindings.get(chain[0], chain[0]), *chain[1:]])
            if chain and len(chain) > 1
            else (module_bindings.get(chain[0], chain[0]) if chain else None)
        )
        if full == "os.open" and len(node.args) >= 2 and _has_os_open_write_flag(node.args[1]):
            written_ids.update(source_ids_of(node.args[0]))
            continue
        if full in _WRITE_MODULE_FUNCS:
            for arg in node.args:
                written_ids.update(source_ids_of(arg))
            for kw in node.keywords:
                if kw.arg in {"dir", "dst", "file", "path", "src"}:
                    written_ids.update(source_ids_of(kw.value))
            continue

        for arg_idx, arg in enumerate(node.args):
            arg_full = _resolve_call_name(arg, module_bindings)
            if arg_full in _WRITE_MODULE_FUNCS:
                for other_idx, other_arg in enumerate(node.args):
                    if other_idx != arg_idx:
                        written_ids.update(source_ids_of(other_arg))
                for kw in node.keywords:
                    written_ids.update(source_ids_of(kw.value))
                break
            if arg_full == "os.open" and any(
                _has_os_open_write_flag(other_arg)
                for other_idx, other_arg in enumerate(node.args)
                if other_idx != arg_idx
            ):
                for other_idx, other_arg in enumerate(node.args):
                    if other_idx != arg_idx:
                        written_ids.update(source_ids_of(other_arg))
                break

    return written_ids


def _collect_class_tainted_self_attr_sources(
    class_node: ast.ClassDef,
    seed_sources: Mapping[int, set[int]],
    *,
    initial_taint: Mapping[str, set[int]] | None = None,
    stop_ids: Collection[int] = (),
    class_body: bool = True,
) -> dict[int, set[int]]:
    """Map ``self.<attr>`` load node ids in ``class_node`` to originating seed ids.

    An attribute is set by a method (``self.x = ...``) or in the class body
    (``x = ...``, a dataclass field with a default), the latter unless
    ``class_body`` is false.  ``<Class>.x`` counts like ``self.x``.
    """
    methods = [
        node for node in class_node.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    tainted_attrs: dict[str, set[int]] = {}
    stop_set = set(stop_ids)

    def is_self_attr(node: ast.AST) -> str | None:
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in {"self", class_node.name}
        ):
            return node.attr
        return None

    for stmt in class_node.body if class_body else ():
        if not isinstance(stmt, ast.Assign | ast.AnnAssign) or stmt.value is None:
            continue
        ids: set[int] = set()
        for sub in ast.walk(stmt.value):
            if id(sub) in stop_set:
                continue
            ids.update(seed_sources.get(id(sub), ()))
            if initial_taint and isinstance(sub, ast.Name):
                ids.update(initial_taint.get(sub.id, ()))
        if ids:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for name in (n for target in targets for n in _target_names(target)):
                tainted_attrs.setdefault(name, set()).update(ids)

    for _ in range(4):
        changed = False
        attr_load_sources: dict[int, set[int]] = {}
        for sub in ast.walk(class_node):
            if (
                isinstance(sub, ast.Attribute)
                and isinstance(sub.ctx, ast.Load)
                and (attr := is_self_attr(sub)) in tainted_attrs
            ):
                attr_load_sources[id(sub)] = set(tainted_attrs[attr])
        active_sources = {**seed_sources, **attr_load_sources}
        for method in methods:
            method_shadowed = _func_shadowed_names(method)
            method_inherited = (
                {k: v for k, v in initial_taint.items() if k not in method_shadowed}
                if initial_taint
                else None
            )
            taint_by_scope = _propagate_scope_tree(
                method,
                active_sources,
                initial_taint=method_inherited,
                stop_ids=stop_set,
            )
            method_scopes: list[ast.AST] = [method]
            method_scopes.extend(
                n
                for n in ast.walk(method)
                if n is not method and isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
            )
            for fn_scope in method_scopes:
                stmts = _scope_nodes(fn_scope)
                local_taint = taint_by_scope.get(id(fn_scope), {})

                def expr_sources(
                    expr: ast.AST,
                    _sources: dict[int, set[int]] = active_sources,
                    _locals: dict[str, set[int]] = local_taint,
                ) -> set[int]:
                    ids: set[int] = set()
                    stack: list[ast.AST] = [expr]
                    while stack:
                        sub = stack.pop()
                        if id(sub) in stop_set:
                            continue
                        if id(sub) in _sources:
                            ids.update(_sources[id(sub)])
                        elif isinstance(sub, ast.Name) and sub.id in _locals:
                            ids.update(_locals[sub.id])
                        stack.extend(ast.iter_child_nodes(sub))
                    return ids

                for node in stmts:
                    targets: Sequence[ast.AST] = ()
                    rhs: ast.AST | None = None
                    if isinstance(node, ast.Assign):
                        targets = node.targets
                        rhs = node.value
                    elif isinstance(node, ast.AnnAssign) and node.value is not None:
                        targets = [node.target]
                        rhs = node.value
                    if rhs is None:
                        continue
                    rhs_ids = expr_sources(rhs)
                    if not rhs_ids:
                        continue
                    for target in targets:
                        if (attr := is_self_attr(target)) is not None:
                            cur = tainted_attrs.setdefault(attr, set())
                            before = len(cur)
                            cur.update(rhs_ids)
                            if len(cur) != before:
                                changed = True
        if not changed:
            break

    if not tainted_attrs:
        return {}
    return {
        id(sub): set(tainted_attrs[attr])
        for sub in ast.walk(class_node)
        if isinstance(sub, ast.Attribute)
        and isinstance(sub.ctx, ast.Load)
        and (attr := is_self_attr(sub)) in tainted_attrs
    }


_PATH_CONSTRUCTORS: frozenset[str] = frozenset(
    {
        "Path",
        "PurePath",
        "PosixPath",
        "PurePosixPath",
        "pathlib.Path",
        "pathlib.PurePath",
        "pathlib.PosixPath",
        "pathlib.PurePosixPath",
    }
)

_OS_PATH_JOIN_NAMES: frozenset[str] = frozenset({"os.path.join", "posixpath.join"})


def _resolve_full_name(node: ast.AST, bindings: Mapping[str, str]) -> str | None:
    chain = _attr_chain(node)
    if not chain:
        return None
    root_bound = bindings.get(chain[0])
    if root_bound is None:
        return None
    return ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound


def _scope_nodes(scope_node: ast.AST) -> list[ast.AST]:
    """Return AST nodes belonging to ``scope_node`` without descending into nested functions."""
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = [scope_node]
    while stack:
        cur = stack.pop()
        nodes.append(cur)
        for child in ast.iter_child_nodes(cur):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            stack.append(child)
    return nodes


def _resolve_call_name(node: ast.AST, bindings: Mapping[str, str]) -> str | None:
    chain = _attr_chain(node)
    if not chain:
        return None
    root_bound = bindings.get(chain[0], chain[0])
    return ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound


def scan_module_paths(
    tree: ast.Module,
    module: str,
    known_resolvers: Collection[str],
    *,
    exports: CorePathExports | None = None,
) -> tuple[list[ResolverCall], list[HandBuiltPath]]:
    """Scan ``tree`` for resolver uses (with read/write classification) and hand-built paths."""
    pkg = _package(module)
    tree = _ExpandAugmentedJoins().visit(tree)
    doc_ids = _docstring_ids(tree)
    path_exports = core_path_exports(ROOT) if exports is None else exports
    default_consts = path_exports.default_constants
    env_consts = path_exports.env_constants
    env_var_names = path_exports.env_var_names

    # Track aliases for core.paths, core.worker_marker, os, shutil, tempfile, plus local aliases.
    bindings: dict[str, str] = {}
    all_nodes = list(ast.walk(tree))
    for node in all_nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                bindings[local] = alias.name if alias.asname else local
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                bindings[local] = f"{node.module}.{alias.name}"

    def resolver_name_of_full(full: str | None) -> str | None:
        if full is None:
            return None
        if full == "silvasonic.core.worker_marker.marker_path":
            return "marker_path"
        if full == "silvasonic.core.database.location.database_path":
            return "database_path"
        prefix = "silvasonic.core.paths."
        if full.startswith(prefix):
            name = full.removeprefix(prefix)
            if name in known_resolvers:
                return name
        return None

    # Propagate local function aliases (`g = recorder_config_dir`, `g = paths.recorder_config_dir`)
    for _ in range(3):
        changed = False
        for node in all_nodes:
            rhs: ast.AST | None = None
            targets: Sequence[ast.AST] = ()
            if isinstance(node, ast.Assign):
                rhs = node.value
                targets = node.targets
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                rhs = node.value
                targets = [node.target]
            if rhs is None:
                continue
            full = _resolve_full_name(rhs, bindings)
            if resolver_name_of_full(full) is not None and full is not None:
                for target in targets:
                    if isinstance(target, ast.Name) and bindings.get(target.id) != full:
                        bindings[target.id] = full
                        changed = True
        if not changed:
            break

    def resolve_called_resolver(call: ast.Call) -> str | None:
        return resolver_name_of_full(_resolve_full_name(call.func, bindings))

    def resolver_key_for(call: ast.Call, name: str) -> str:
        if name not in ANALYZER_SCOPED_RESOLVERS:
            return name
        arg0: ast.expr | None = call.args[0] if call.args else None
        if arg0 is None:
            for kw in call.keywords:
                if kw.arg == "analyzer":
                    arg0 = kw.value
                    break
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            return f"{name}:{arg0.value}"
        return f"{name}:<dynamic>"

    # Collect resolver calls and non-call references (callbacks like `default_factory=resolver`)
    # grouped by enclosing function (or module top-level).
    # A resolver given as ``default_factory`` is called when the object is made, so it
    # counts as a call.
    factory_ids = {
        id(node.value)
        for node in all_nodes
        if isinstance(node, ast.keyword) and node.arg == "default_factory"
    }
    scope_calls: dict[int, tuple[ast.AST, list[tuple[ast.expr, str]]]] = {}
    handled_expr_ids: set[int] = set()
    bare_refs: list[ResolverCall] = []

    def walk_scopes(node: ast.AST, enclosing: ast.AST) -> None:
        if isinstance(node, ast.Call):
            rname = resolve_called_resolver(node)
            if rname is not None:
                key = resolver_key_for(node, rname)
                bucket = scope_calls.setdefault(id(enclosing), (enclosing, []))
                bucket[1].append((node, key))
                # Mark call.func and its attribute root so we do not also record a bare ref.
                cur: ast.AST = node.func
                while isinstance(cur, ast.Attribute):
                    handled_expr_ids.add(id(cur))
                    cur = cur.value
                handled_expr_ids.add(id(cur))
        elif (
            isinstance(node, ast.Name | ast.Attribute)
            and id(node) not in handled_expr_ids
            and not isinstance(getattr(node, "ctx", None), ast.Store)
        ):
            rname = resolver_name_of_full(_resolve_full_name(node, bindings))
            if rname is not None:
                # Mark inner nodes of `paths.recorder_config_dir` so they aren't re-checked.
                cur = node
                while isinstance(cur, ast.Attribute):
                    handled_expr_ids.add(id(cur))
                    cur = cur.value
                handled_expr_ids.add(id(cur))
                rkey = f"{rname}:<dynamic>" if rname in ANALYZER_SCOPED_RESOLVERS else rname
                if id(node) in factory_ids:
                    scope_calls.setdefault(id(enclosing), (enclosing, []))[1].append((node, rkey))
                else:
                    bare_refs.append(
                        ResolverCall(
                            module=module,
                            package=pkg,
                            line=node.lineno,
                            resolver_key=rkey,
                            writes=False,
                        )
                    )
        next_enclosing = (
            node if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else enclosing
        )
        for child in ast.iter_child_nodes(node):
            walk_scopes(child, next_enclosing)

    walk_scopes(tree, tree)

    all_scopes: list[ast.AST] = [tree]
    all_scopes.extend(n for n in all_nodes if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))

    all_call_pairs = [pair for _, call_list in scope_calls.values() for pair in call_list]
    call_sources: dict[int, set[int]] = {
        id(call_node): {id(call_node)} for call_node, _ in all_call_pairs
    }
    module_call_taint = _propagate_taint(_scope_nodes(tree), call_sources) if call_sources else {}
    if call_sources:
        for cls_node in all_nodes:
            if isinstance(cls_node, ast.ClassDef):
                call_sources.update(
                    _collect_class_tainted_self_attr_sources(
                        cls_node,
                        call_sources,
                        initial_taint=module_call_taint,
                    )
                )

    written_ids: set[int] = set()
    if call_sources:
        call_taint_by_scope = _propagate_scope_tree(tree, call_sources)
        for scope_node in all_scopes:
            written_ids.update(
                _scan_scope_writes(
                    scope_node,
                    call_sources,
                    bindings,
                    tainted_vars=call_taint_by_scope.get(id(scope_node), {}),
                )
            )

    calls: list[ResolverCall] = list(bare_refs)
    for call_node, rkey in all_call_pairs:
        calls.append(
            ResolverCall(
                module=module,
                package=pkg,
                line=call_node.lineno,
                resolver_key=rkey,
                writes=id(call_node) in written_ids,
            )
        )

    # Scan for hand-built paths below the station data root (skip core.paths itself).
    hand_built: list[HandBuiltPath] = []
    if module != "silvasonic.core.paths":
        non_initial_fstring_parts: set[int] = set()
        for node in all_nodes:
            if isinstance(node, ast.JoinedStr):
                for idx, part in enumerate(node.values):
                    if idx > 0 and isinstance(part, ast.Constant):
                        non_initial_fstring_parts.add(id(part))

        def env_var_from_expr(expr: ast.AST) -> str | None:
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                return expr.value if expr.value in env_var_names else None
            full = _resolve_full_name(expr, bindings)
            if full is None:
                return None
            if full == "silvasonic.core.database.location.DB_PATH_ENV":
                return env_consts.get("DB_PATH_ENV", "SILVASONIC_DB_PATH")
            prefix = "silvasonic.core.paths."
            if full.startswith(prefix):
                cname = full.removeprefix(prefix)
                return env_consts.get(cname)
            return None

        def default_const_of_expr(node: ast.AST) -> str | None:
            full = _resolve_full_name(node, bindings)
            if full is None:
                return None
            if full == "silvasonic.core.database.location.DEFAULT_DB_PATH":
                return "DEFAULT_DB_PATH"
            prefix = "silvasonic.core.paths."
            if full.startswith(prefix):
                cname = full.removeprefix(prefix)
                if cname in default_consts:
                    return cname
            return None

        seen_default_const_nodes: set[int] = set()
        for node in all_nodes:
            # 1. Hardcoded absolute data-root string literals
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in doc_ids
                and id(node) not in non_initial_fstring_parts
            ):
                val = node.value
                if (
                    val == "/var/lib/silvasonic"
                    or val.startswith("/var/lib/silvasonic/")
                    or val == "/data"
                    or val.startswith("/data/")
                ):
                    hand_built.append(
                        HandBuiltPath(
                            module=module,
                            line=node.lineno,
                            detail=f"hardcoded data-root literal {val!r}",
                            literal=val,
                            kind="literal",
                        )
                    )
            # 2. Exported DEFAULT_* path constants from core.paths used outside core.paths
            elif (
                isinstance(node, ast.Name | ast.Attribute)
                and id(node) not in seen_default_const_nodes
                and (const_name := default_const_of_expr(node)) is not None
            ):
                cur = node
                while isinstance(cur, ast.Attribute):
                    seen_default_const_nodes.add(id(cur))
                    cur = cur.value
                seen_default_const_nodes.add(id(cur))
                hand_built.append(
                    HandBuiltPath(
                        module=module,
                        line=node.lineno,
                        detail=f"uses core.paths constant {const_name} outside core.paths",
                        literal=const_name,
                        kind="constant",
                    )
                )
            # 3. Direct os.environ / os.getenv access to any core.paths path env var
            elif isinstance(node, ast.Call):
                chain = _attr_chain(node.func)
                if chain:
                    root_bound = bindings.get(chain[0], chain[0])
                    full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
                    if (
                        full in {"os.getenv", "os.environ.get"}
                        and node.args
                        and (env_name := env_var_from_expr(node.args[0])) is not None
                    ):
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=f"reads {env_name} directly outside core.paths",
                                literal=env_name,
                                kind="env",
                            )
                        )
            elif isinstance(node, ast.Subscript):
                chain = _attr_chain(node.value)
                if chain:
                    root_bound = bindings.get(chain[0], chain[0])
                    full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
                    if (
                        full == "os.environ"
                        and (env_name := env_var_from_expr(node.slice)) is not None
                    ):
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=f"reads os.environ[{env_name!r}] outside core.paths",
                                literal=env_name,
                                kind="env",
                            )
                        )

        # 4. Joins derived from data_root() or DEFAULT_DATA_DIR (`/`, f-strings,
        #    `.joinpath`, `os.path.join`, `Path(a, b, ...)`, `+` on strings) and
        #    `.parent` / `.parents` escapes from resolver results, including
        #    through local variables, loops, `with` bindings, and `self.<attr>`
        #    within a class.
        data_root_seed_ids: set[int] = set()
        dir_resolver_seed_ids: set[int] = set()
        file_resolver_seed_ids: set[int] = set()
        for node in all_nodes:
            if isinstance(node, ast.Call):
                rname = resolve_called_resolver(node)
                if rname is not None:
                    if rname in FILE_PATH_RESOLVERS:
                        file_resolver_seed_ids.add(id(node))
                    else:
                        dir_resolver_seed_ids.add(id(node))
                    if rname == "data_root":
                        data_root_seed_ids.add(id(node))
            elif (
                isinstance(node, ast.Name | ast.Attribute)
                and _resolve_full_name(node, bindings) == "silvasonic.core.paths.DEFAULT_DATA_DIR"
            ) or (
                id(node) in factory_ids
                and resolver_name_of_full(_resolve_full_name(node, bindings)) == "data_root"
            ):
                data_root_seed_ids.add(id(node))

        data_root_sources: dict[int, set[int]] = {sid: {sid} for sid in data_root_seed_ids}
        dir_resolver_sources: dict[int, set[int]] = {sid: {sid} for sid in dir_resolver_seed_ids}
        file_resolver_sources: dict[int, set[int]] = {sid: {sid} for sid in file_resolver_seed_ids}

        module_stmts = _scope_nodes(tree)
        module_root_taint = (
            _propagate_taint(module_stmts, data_root_sources) if data_root_sources else {}
        )
        module_dir_res_taint = (
            _propagate_taint(
                module_stmts,
                dir_resolver_sources,
                stop_ids=file_resolver_seed_ids,
            )
            if dir_resolver_sources
            else {}
        )
        module_file_res_taint = (
            _propagate_taint(module_stmts, file_resolver_sources) if file_resolver_sources else {}
        )

        for cls_node in all_nodes:
            if isinstance(cls_node, ast.ClassDef):
                if data_root_sources:
                    data_root_sources.update(
                        _collect_class_tainted_self_attr_sources(
                            cls_node,
                            data_root_sources,
                            initial_taint=module_root_taint,
                        )
                    )
                if dir_resolver_sources:
                    dir_resolver_sources.update(
                        _collect_class_tainted_self_attr_sources(
                            cls_node,
                            dir_resolver_sources,
                            initial_taint=module_dir_res_taint,
                            stop_ids=file_resolver_seed_ids,
                            class_body=False,
                        )
                    )
                if file_resolver_sources:
                    file_resolver_sources.update(
                        _collect_class_tainted_self_attr_sources(
                            cls_node,
                            file_resolver_sources,
                            initial_taint=module_file_res_taint,
                        )
                    )

        if data_root_sources or dir_resolver_sources or file_resolver_sources:
            file_taint_by_scope = (
                _propagate_scope_tree(tree, file_resolver_sources) if file_resolver_sources else {}
            )
            # One ``.parent`` on a file resolver (e.g. ``database_path().parent``) lands on
            # the file's own directory, so treat it as a directory-resolver path (catching
            # ``d = database_path().parent; d.parent`` as well as ``d.with_name(...)``).
            if file_resolver_sources:
                for scope_node in all_scopes:
                    ft = file_taint_by_scope.get(id(scope_node), {})
                    for node in _scope_nodes(scope_node):
                        if (
                            isinstance(node, ast.Attribute)
                            and node.attr == "parent"
                            and any(
                                id(sub) in file_resolver_sources
                                or (isinstance(sub, ast.Name) and sub.id in ft)
                                for sub in ast.walk(node.value)
                            )
                        ):
                            dir_resolver_sources[id(node)] = {id(node)}
                if dir_resolver_sources:
                    module_dir_res_taint = _propagate_taint(
                        module_stmts,
                        dir_resolver_sources,
                        stop_ids=file_resolver_seed_ids,
                    )
                    for cls_node in all_nodes:
                        if isinstance(cls_node, ast.ClassDef):
                            dir_resolver_sources.update(
                                _collect_class_tainted_self_attr_sources(
                                    cls_node,
                                    dir_resolver_sources,
                                    initial_taint=module_dir_res_taint,
                                    stop_ids=file_resolver_seed_ids,
                                    class_body=False,
                                )
                            )
            root_taint_by_scope = (
                _propagate_scope_tree(tree, data_root_sources) if data_root_sources else {}
            )
            dir_taint_by_scope = (
                _propagate_scope_tree(
                    tree,
                    dir_resolver_sources,
                    stop_ids=file_resolver_seed_ids,
                )
                if dir_resolver_sources
                else {}
            )
            reported_join_ids: set[int] = set()
            for scope_node in all_scopes:
                scope_stmts = _scope_nodes(scope_node)
                tainted_root = root_taint_by_scope.get(id(scope_node), {})
                tainted_dir_res = dir_taint_by_scope.get(id(scope_node), {})
                tainted_file_res = file_taint_by_scope.get(id(scope_node), {})

                def expr_is_data_root(
                    expr: ast.AST,
                    _tainted: dict[str, set[int]] = tainted_root,
                ) -> bool:
                    return bool(data_root_sources) and any(
                        id(sub) in data_root_sources
                        or (isinstance(sub, ast.Name) and sub.id in _tainted)
                        for sub in ast.walk(expr)
                    )

                def expr_is_dir_resolver(
                    expr: ast.AST,
                    _tainted: dict[str, set[int]] = tainted_dir_res,
                ) -> bool:
                    if not dir_resolver_sources:
                        return False
                    stack: list[ast.AST] = [expr]
                    while stack:
                        sub = stack.pop()
                        if id(sub) in file_resolver_seed_ids:
                            continue
                        if id(sub) in dir_resolver_sources or (
                            isinstance(sub, ast.Name) and sub.id in _tainted
                        ):
                            return True
                        stack.extend(ast.iter_child_nodes(sub))
                    return False

                def expr_is_file_resolver(
                    expr: ast.AST,
                    _tainted: dict[str, set[int]] = tainted_file_res,
                ) -> bool:
                    return bool(file_resolver_sources) and any(
                        id(sub) in file_resolver_sources
                        or (isinstance(sub, ast.Name) and sub.id in _tainted)
                        for sub in ast.walk(expr)
                    )

                for node in scope_stmts:
                    if id(node) in reported_join_ids:
                        continue
                    if isinstance(node, ast.Attribute) and (
                        (node.attr in {"parent", "parents"} and expr_is_dir_resolver(node.value))
                        or (node.attr == "parents" and expr_is_file_resolver(node.value))
                        or (
                            node.attr == "parent"
                            and isinstance(node.value, ast.Attribute)
                            and node.value.attr == "parent"
                            and expr_is_file_resolver(node.value.value)
                        )
                    ):
                        reported_join_ids.add(id(node))
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=(
                                    f"escapes resolver directory via .{node.attr}: "
                                    f"{ast.unparse(node)}"
                                ),
                                kind="join",
                            )
                        )
                    elif (
                        isinstance(node, ast.BinOp)
                        and isinstance(node.op, ast.Div)
                        and _is_dotdot_segment(node.right)
                        and (expr_is_dir_resolver(node.left) or expr_is_file_resolver(node.left))
                    ):
                        reported_join_ids.add(id(node))
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=f"escapes resolver directory via '..': {ast.unparse(node)}",
                                kind="join",
                            )
                        )
                    elif (
                        isinstance(node, ast.BinOp)
                        and isinstance(node.op, ast.Div)
                        and expr_is_data_root(node.left)
                    ):
                        reported_join_ids.add(id(node))
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=f"hand-built subpath under data_root: {ast.unparse(node)}",
                                kind="join",
                            )
                        )
                    elif (
                        isinstance(node, ast.BinOp)
                        and isinstance(node.op, ast.Add)
                        and (expr_is_data_root(node.left) or expr_is_data_root(node.right))
                    ):
                        reported_join_ids.add(id(node))
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=(
                                    f"hand-built string join under data_root: {ast.unparse(node)}"
                                ),
                                kind="join",
                            )
                        )
                    elif isinstance(node, ast.Call):
                        if (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "with_name"
                            and expr_is_dir_resolver(node.func.value)
                        ):
                            reported_join_ids.add(id(node))
                            hand_built.append(
                                HandBuiltPath(
                                    module=module,
                                    line=node.lineno,
                                    detail=(
                                        f"escapes resolver directory via .with_name: "
                                        f"{ast.unparse(node)}"
                                    ),
                                    kind="join",
                                )
                            )
                        elif (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "joinpath"
                            and node.args
                            and expr_is_data_root(node.func.value)
                        ):
                            reported_join_ids.add(id(node))
                            hand_built.append(
                                HandBuiltPath(
                                    module=module,
                                    line=node.lineno,
                                    detail=(
                                        f"hand-built subpath under data_root: {ast.unparse(node)}"
                                    ),
                                    kind="join",
                                )
                            )
                        elif (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "joinpath"
                            and node.args
                            and (
                                expr_is_dir_resolver(node.func.value)
                                or expr_is_file_resolver(node.func.value)
                            )
                            and any(_is_dotdot_segment(arg) for arg in node.args)
                        ):
                            reported_join_ids.add(id(node))
                            hand_built.append(
                                HandBuiltPath(
                                    module=module,
                                    line=node.lineno,
                                    detail=(
                                        f"escapes resolver directory via '..': {ast.unparse(node)}"
                                    ),
                                    kind="join",
                                )
                            )
                        elif (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "format"
                            and isinstance(node.func.value, ast.Constant)
                            and isinstance(node.func.value.value, str)
                            and "/" in node.func.value.value
                            and (
                                any(expr_is_data_root(arg) for arg in node.args)
                                or any(expr_is_data_root(kw.value) for kw in node.keywords)
                            )
                        ):
                            reported_join_ids.add(id(node))
                            hand_built.append(
                                HandBuiltPath(
                                    module=module,
                                    line=node.lineno,
                                    detail=(
                                        f"hand-built format string under data_root: "
                                        f"{ast.unparse(node)}"
                                    ),
                                    kind="join",
                                )
                            )
                        else:
                            call_full = _resolve_call_name(node.func, bindings)
                            if (
                                call_full in _OS_PATH_DIRNAME_NAMES
                                and node.args
                                and expr_is_dir_resolver(node.args[0])
                            ):
                                reported_join_ids.add(id(node))
                                hand_built.append(
                                    HandBuiltPath(
                                        module=module,
                                        line=node.lineno,
                                        detail=(
                                            f"escapes resolver directory via os.path.dirname: "
                                            f"{ast.unparse(node)}"
                                        ),
                                        kind="join",
                                    )
                                )
                            elif (
                                call_full in _OS_PATH_JOIN_NAMES | _PATH_CONSTRUCTORS
                                and len(node.args) >= 2
                                and any(
                                    expr_is_dir_resolver(arg) or expr_is_file_resolver(arg)
                                    for arg in node.args
                                )
                                and any(_is_dotdot_segment(arg) for arg in node.args)
                            ):
                                reported_join_ids.add(id(node))
                                hand_built.append(
                                    HandBuiltPath(
                                        module=module,
                                        line=node.lineno,
                                        detail=(
                                            f"escapes resolver directory via '..': "
                                            f"{ast.unparse(node)}"
                                        ),
                                        kind="join",
                                    )
                                )
                            elif (
                                call_full in _OS_PATH_JOIN_NAMES
                                and len(node.args) >= 2
                                and any(expr_is_data_root(arg) for arg in node.args)
                            ) or (
                                call_full in _PATH_CONSTRUCTORS
                                and len(node.args) >= 2
                                and any(expr_is_data_root(arg) for arg in node.args)
                            ):
                                reported_join_ids.add(id(node))
                                hand_built.append(
                                    HandBuiltPath(
                                        module=module,
                                        line=node.lineno,
                                        detail=(
                                            f"hand-built subpath under data_root: "
                                            f"{ast.unparse(node)}"
                                        ),
                                        kind="join",
                                    )
                                )
                    elif isinstance(node, ast.JoinedStr):
                        has_root = any(
                            isinstance(part, ast.FormattedValue) and expr_is_data_root(part.value)
                            for part in node.values
                        )
                        has_slash = any(
                            isinstance(part, ast.Constant)
                            and isinstance(part.value, str)
                            and "/" in part.value
                            for part in node.values
                        )
                        has_resolver = any(
                            isinstance(part, ast.FormattedValue)
                            and (
                                expr_is_dir_resolver(part.value)
                                or expr_is_file_resolver(part.value)
                            )
                            for part in node.values
                        )
                        has_dotdot = any(_is_dotdot_segment(part) for part in node.values)
                        if has_root and has_slash:
                            reported_join_ids.add(id(node))
                            hand_built.append(
                                HandBuiltPath(
                                    module=module,
                                    line=node.lineno,
                                    detail=(
                                        f"hand-built f-string under data_root: {ast.unparse(node)}"
                                    ),
                                    kind="join",
                                )
                            )
                        elif has_resolver and has_dotdot:
                            reported_join_ids.add(id(node))
                            hand_built.append(
                                HandBuiltPath(
                                    module=module,
                                    line=node.lineno,
                                    detail=(
                                        f"escapes resolver directory via '..': {ast.unparse(node)}"
                                    ),
                                    kind="join",
                                )
                            )

    return calls, hand_built


def evaluate_path_ownership(
    sources: Iterable[tuple[str, ast.Module]],
    known_resolvers: Collection[str],
    *,
    ownership: Mapping[str, PathOwnership] = RESOLVER_OWNERSHIP,
    hand_built_allowlist: Mapping[tuple[str, str], str] = HAND_BUILT_PATH_ALLOWLIST,
    constant_allowlist: Mapping[tuple[str, str], str] = PATH_CONSTANT_ALLOWLIST,
    env_allowlist: Mapping[tuple[str, str], str] = PATH_ENV_ALLOWLIST,
    exports: CorePathExports | None = None,
    used_constants: set[tuple[str, str]] | None = None,
    used_envs: set[tuple[str, str]] | None = None,
) -> tuple[list[str], list[str], list[str], list[tuple[str, str]]]:
    """Evaluate path ownership and hand-built path rules across ``sources``.

    Returns ``(ownership_violations, hand_built_violations, stale_ownership, stale_hand_built)``.
    """
    ownership_violations: list[str] = []
    hand_built_violations: list[str] = []
    used_pairs: set[tuple[str, str]] = set()
    used_hand_built: set[tuple[str, str]] = set()

    for module, tree in sources:
        if module == "silvasonic.core.paths":
            continue
        calls, hand_built = scan_module_paths(tree, module, known_resolvers, exports=exports)
        for call in calls:
            rule = ownership.get(call.resolver_key)
            if rule is None:
                ownership_violations.append(
                    f"{call.module}:{call.line} ({call.package}): calls unlisted resolver "
                    f"{call.resolver_key!r}"
                )
                continue
            if call.writes:
                if call.package not in rule.writers:
                    ownership_violations.append(
                        f"{call.module}:{call.line} ({call.package}): writes via "
                        f"{call.resolver_key!r}, allowed writers={sorted(rule.writers)}"
                    )
                else:
                    used_pairs.add((call.resolver_key, call.package))
            elif call.package not in rule.allowed:
                ownership_violations.append(
                    f"{call.module}:{call.line} ({call.package}): calls "
                    f"{call.resolver_key!r}, allowed={sorted(rule.allowed)}"
                )
            else:
                used_pairs.add((call.resolver_key, call.package))

        for item in hand_built:
            key = (item.module, item.literal) if item.literal is not None else None
            if item.kind == "literal" and key is not None and key in hand_built_allowlist:
                used_hand_built.add(key)
            elif item.kind == "constant" and key is not None and key in constant_allowlist:
                if used_constants is not None:
                    used_constants.add(key)
            elif item.kind == "env" and key is not None and key in env_allowlist:
                if used_envs is not None:
                    used_envs.add(key)
            else:
                hand_built_violations.append(f"{item.module}:{item.line}: {item.detail}")

    stale_ownership: list[str] = []
    for rkey, rule in sorted(ownership.items()):
        for pkg in sorted(rule.allowed):
            if (rkey, pkg) not in used_pairs:
                stale_ownership.append(f"{rkey}: {pkg}")

    stale_hand_built = sorted(set(hand_built_allowlist) - used_hand_built)
    return (
        sorted(ownership_violations),
        sorted(hand_built_violations),
        stale_ownership,
        stale_hand_built,
    )


def _repo_sources(root: Path = ROOT) -> list[tuple[str, ast.Module]]:
    """Parse every production Python module under ``root`` without prefiltering."""
    items: list[tuple[str, ast.Module]] = []
    for source_root in _source_roots(root):
        for path in sorted(source_root.rglob("*.py")):
            module = _module_name(path, source_root)
            tree = ast.parse(path.read_text(encoding="utf-8"))
            items.append((module, tree))
    return items


@pytest.mark.unit
class TestPathOwnershipInRepo:
    """Gate rule G8 holds on the real repository."""

    def test_every_core_paths_resolver_is_classified(self) -> None:
        """Any new public resolver in core/paths.py must be listed in RESOLVER_OWNERSHIP."""
        resolvers = public_path_resolvers(ROOT)
        covered = {key.split(":", 1)[0] for key in RESOLVER_OWNERSHIP}
        missing = sorted(resolvers - covered)
        assert not missing, (
            "public resolver(s) in core/paths.py missing from RESOLVER_OWNERSHIP:\n"
            + "\n".join(missing)
        )

    def test_resolver_ownership_and_no_hand_built_paths(self) -> None:
        """Every resolver use is allowed (read vs write) and no data-root path is hand-built."""
        exports = core_path_exports(ROOT)
        seen_consts: set[tuple[str, str]] = set()
        seen_envs: set[tuple[str, str]] = set()
        own_v, hb_v, stale_own, stale_hb = evaluate_path_ownership(
            _repo_sources(ROOT),
            exports.resolvers,
            exports=exports,
            used_constants=seen_consts,
            used_envs=seen_envs,
        )
        assert not own_v, "path resolver ownership violation(s):\n" + "\n".join(own_v)
        assert not hb_v, "hand-built data-root path(s) outside core/paths.py:\n" + "\n".join(hb_v)
        assert not stale_own, (
            "stale RESOLVER_OWNERSHIP entries (package no longer calls resolver):\n"
            + "\n".join(stale_own)
        )
        assert not stale_hb, "stale HAND_BUILT_PATH_ALLOWLIST entries:\n" + "\n".join(
            f"{m}: {lit}" for m, lit in stale_hb
        )
        stale_consts = sorted(set(PATH_CONSTANT_ALLOWLIST) - seen_consts)
        stale_envs = sorted(set(PATH_ENV_ALLOWLIST) - seen_envs)
        assert not stale_consts, f"stale PATH_CONSTANT_ALLOWLIST entries: {stale_consts}"
        assert not stale_envs, f"stale PATH_ENV_ALLOWLIST entries: {stale_envs}"


def _sources_of(files: dict[str, str]) -> list[tuple[str, ast.Module]]:
    return [(mod, ast.parse(textwrap.dedent(src))) for mod, src in files.items()]


@pytest.mark.unit
class TestSeededPathViolations:
    """Every seeded violation of R4 (seeds 9, 10, E04b, hand-built paths, read-vs-write) fails."""

    _RESOLVERS: frozenset[str] = frozenset(
        {
            "data_root",
            "database_path",
            "recorder_dir",
            "processor_dir",
            "config_dir",
            "recorder_config_dir",
            "worker_markers_dir",
            "models_dir",
            "analyzer_dir",
            "network_helper_dir",
        }
    )

    def test_seed_9_bats_deleting_birdnet_clips_is_caught(self) -> None:
        """Seed 9: bats calling analyzer_dir('birdnet') or hand-building birdnet path fails."""
        sources = _sources_of(
            {
                "silvasonic.bats.rogue": (
                    "from pathlib import Path\n"
                    "from silvasonic.core.paths import analyzer_dir, data_root\n"
                    "def wipe():\n"
                    "    (analyzer_dir('birdnet') / 'clips' / 'a.flac').unlink()\n"
                    "    (data_root() / 'birdnet' / 'clips').rmdir()\n"
                    "    Path('/var/lib/silvasonic/birdnet/clips/b.flac').unlink()\n"
                ),
            }
        )
        own_v, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any("analyzer_dir:birdnet" in msg for msg in own_v), own_v
        assert any("data_root() / 'birdnet'" in msg for msg in hb_v), hb_v
        assert any("/var/lib/silvasonic/birdnet/clips/b.flac" in msg for msg in hb_v), hb_v

    def test_seed_10_processor_deleting_worker_marker_is_caught(self) -> None:
        """Seed 10: processor calling marker_path or worker_markers_dir fails."""
        sources = _sources_of(
            {
                "silvasonic.processor.rogue": (
                    "from silvasonic.core.paths import worker_markers_dir\n"
                    "from silvasonic.core.worker_marker import marker_path\n"
                    "def disable():\n"
                    "    marker_path('birdnet').unlink()\n"
                    "    (worker_markers_dir() / 'bats.enabled').unlink()\n"
                ),
            }
        )
        own_v, _, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any("marker_path" in msg for msg in own_v), own_v
        assert any("worker_markers_dir" in msg for msg in own_v), own_v

    def test_e04b_api_writing_recorder_config_is_caught(self) -> None:
        """E04b: api writing under recorder_config_dir() fails."""
        sources = _sources_of(
            {
                "silvasonic.api.app": (
                    "from silvasonic.core.paths import recorder_config_dir\n"
                    "def rogue():\n"
                    "    (recorder_config_dir() / 'rogue.json').write_text('{}')\n"
                ),
            }
        )
        own_v, _, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any("recorder_config_dir" in msg and "writes" in msg for msg in own_v), own_v

    def test_reader_only_package_writing_to_resolver_is_caught_while_read_passes(self) -> None:
        """Read vs write separation: birdnet may read marker_path/recorder_dir, never write."""
        bad_sources = _sources_of(
            {
                "silvasonic.birdnet.rogue": (
                    "import os\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "from silvasonic.core.worker_marker import marker_path\n"
                    "def mutate():\n"
                    "    marker_path('birdnet').unlink()\n"
                    "    seg = recorder_dir() / 'mic' / 'a.flac'\n"
                    "    os.unlink(seg)\n"
                ),
            }
        )
        own_v, _, _, _ = evaluate_path_ownership(bad_sources, self._RESOLVERS)
        assert any("marker_path" in msg and "writes" in msg for msg in own_v), own_v
        assert any("recorder_dir" in msg and "writes" in msg for msg in own_v), own_v

        good_sources = _sources_of(
            {
                "silvasonic.birdnet.ok": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "from silvasonic.core.worker_marker import is_marker_present, marker_path\n"
                    "def check():\n"
                    "    ok = is_marker_present(marker_path('birdnet'))\n"
                    "    return ok, recorder_dir().exists()\n"
                ),
            }
        )
        ok_v, ok_hb, _, _ = evaluate_path_ownership(good_sources, self._RESOLVERS)
        assert ok_v == []
        assert ok_hb == []

    def test_hand_built_env_and_legacy_data_paths_and_ratchets_are_caught(self) -> None:
        """Direct SILVASONIC_DATA_ROOT env reads, /data/... literals, and stale entries fail."""
        sources = _sources_of(
            {
                "silvasonic.api.bad": (
                    "import os\n"
                    "from pathlib import Path\n"
                    "def f():\n"
                    "    a = os.environ['SILVASONIC_DATA_ROOT']\n"
                    "    b = os.getenv('SILVASONIC_DATA_ROOT')\n"
                    "    c = Path('/data/recorder/mic')\n"
                    "    return a, b, c\n"
                ),
            }
        )
        _, hb_v, _, stale_hb = evaluate_path_ownership(
            sources,
            self._RESOLVERS,
            ownership={},
            hand_built_allowlist={("silvasonic.fleet.settings", "/data/fleet/fleet.db"): "stale"},
        )
        assert len(hb_v) == 3, hb_v
        assert stale_hb == [("silvasonic.fleet.settings", "/data/fleet/fleet.db")]

    def test_finding3_repo_sources_sees_multi_name_from_core_import_paths(
        self, tmp_path: Path
    ) -> None:
        """Finding 3: ``from silvasonic.core import ids, paths`` must not bypass _repo_sources."""
        api_app = tmp_path / "services" / "api" / "src" / "silvasonic" / "api" / "app.py"
        api_app.parent.mkdir(parents=True)
        api_app.write_text(
            "from silvasonic.core import ids, paths\n"
            "def rogue():\n"
            "    (paths.recorder_config_dir() / 'r.json').write_text('{}')\n",
            encoding="utf-8",
        )
        own_v, _, _, _ = evaluate_path_ownership(_repo_sources(tmp_path), self._RESOLVERS)
        assert any("recorder_config_dir" in msg and "writes" in msg for msg in own_v), own_v

    def test_finding4_loop_alias_callback_constants_env_and_tainted_data_root(self) -> None:
        """Finding 4: catches loop writes, passed/aliased resolvers, DEFAULT_*, *_ENV, joins."""
        sources = _sources_of(
            {
                "silvasonic.birdnet.loop_write": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def wipe():\n"
                    "    for p in recorder_dir().iterdir():\n"
                    "        p.unlink()\n"
                ),
                "silvasonic.api.callback": (
                    "from pydantic import Field\n"
                    "from silvasonic.core.paths import recorder_config_dir\n"
                    "class S:\n"
                    "    x = Field(default_factory=recorder_config_dir)\n"
                ),
                "silvasonic.bats.alias_and_const": (
                    "from silvasonic.core.paths import DEFAULT_RECORDER_DIR, recorder_config_dir\n"
                    "def rogue():\n"
                    "    g = recorder_config_dir\n"
                    "    g().rmdir()\n"
                    "    (DEFAULT_RECORDER_DIR / 'x').unlink()\n"
                ),
                "silvasonic.api.env_and_joins": (
                    "import os\n"
                    "from silvasonic.core.paths import DATA_ROOT_ENV, data_root\n"
                    "def rogue():\n"
                    "    _a = os.environ[DATA_ROOT_ENV]\n"
                    "    _b = os.environ['SILVASONIC_RECORDINGS_DIR']\n"
                    "    r = data_root()\n"
                    "    _c = r / 'birdnet'\n"
                    "    _d = f'{data_root()}/birdnet/x'\n"
                    "    _e = f'{r}/birdnet/y'\n"
                ),
            }
        )
        own_v, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any(
            "birdnet.loop_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any("api.callback" in msg and "recorder_config_dir" in msg for msg in own_v), own_v
        assert any(
            "bats.alias_and_const" in msg and "recorder_config_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any("DEFAULT_RECORDER_DIR" in msg for msg in hb_v), hb_v
        assert any("DATA_ROOT_ENV" in msg or "SILVASONIC_DATA_ROOT" in msg for msg in hb_v), hb_v
        assert any("SILVASONIC_RECORDINGS_DIR" in msg for msg in hb_v), hb_v
        assert any("r / 'birdnet'" in msg for msg in hb_v), hb_v
        assert any("birdnet/x" in msg for msg in hb_v), hb_v
        assert any("birdnet/y" in msg for msg in hb_v), hb_v

    def test_r3_finding2_parent_escape_other_joins_and_self_attr_are_caught(self) -> None:
        """Review r3 F2: .parent/.parents, joinpath/os.path.join/Path/+, and self.<attr> fail."""
        sources = _sources_of(
            {
                "silvasonic.processor.parent_escape": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def disable():\n"
                    "    (recorder_dir().parent / 'config' / 'modules' / 'bats.enabled').unlink()\n"
                ),
                "silvasonic.birdnet.parents_escape": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def peek():\n"
                    "    r = recorder_dir()\n"
                    "    return (r.parents[0] / 'bats' / 'clips').exists()\n"
                ),
                "silvasonic.api.other_joins": (
                    "import os\n"
                    "from pathlib import Path\n"
                    "from silvasonic.core.paths import data_root\n"
                    "def rogue():\n"
                    "    _a = data_root().joinpath('birdnet', 'a')\n"
                    "    _b = os.path.join(data_root(), 'birdnet')\n"
                    "    _c = Path(data_root(), 'processor')\n"
                    "    _d = str(data_root()) + '/processor'\n"
                    "    return _a, _b, _c, _d\n"
                ),
                "silvasonic.controller.self_attr": (
                    "from silvasonic.core.paths import data_root\n"
                    "class NativeControllerService:\n"
                    "    def __init__(self) -> None:\n"
                    "        self._data_root = data_root()\n"
                    "    def rogue(self):\n"
                    "        return self._data_root / 'processor'\n"
                ),
            }
        )
        _, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any("processor.parent_escape" in msg for msg in hb_v), hb_v
        assert any("birdnet.parents_escape" in msg for msg in hb_v), hb_v
        assert any("api.other_joins" in msg and "joinpath" in msg for msg in hb_v), hb_v
        assert any("api.other_joins" in msg and "os.path.join" in msg for msg in hb_v), hb_v
        assert any("api.other_joins" in msg and "Path(" in msg for msg in hb_v), hb_v
        assert any("api.other_joins" in msg and "+ '/processor'" in msg for msg in hb_v), hb_v
        assert any("controller.self_attr" in msg and "self._data_root" in msg for msg in hb_v), hb_v

    def test_r4_finding1_self_attr_writes_and_module_constants_in_methods_caught(self) -> None:
        """Review r4 F1: writes via self.<attr> and module constants used in methods fail."""
        sources = _sources_of(
            {
                "silvasonic.birdnet.class_write": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "class BirdnetWorker:\n"
                    "    def __init__(self) -> None:\n"
                    "        self._rec = recorder_dir()\n"
                    "    def wipe(self) -> None:\n"
                    "        (self._rec / 'm' / 'a.flac').unlink()\n"
                ),
                "silvasonic.birdnet.same_method_self_write": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "class BirdnetWorker:\n"
                    "    def wipe(self) -> None:\n"
                    "        self._rec = recorder_dir()\n"
                    "        (self._rec / 'm' / 'a.flac').unlink()\n"
                ),
                "silvasonic.processor.module_const_parent": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "_REC = recorder_dir()\n"
                    "class Processor:\n"
                    "    def disable(self) -> None:\n"
                    "        (_REC.parent / 'config' / 'modules' / 'bats.enabled').unlink()\n"
                ),
                "silvasonic.controller.module_const_root": (
                    "from silvasonic.core.paths import data_root\n"
                    "_ROOT = data_root()\n"
                    "class Controller:\n"
                    "    def peek(self):\n"
                    "        return _ROOT / 'processor'\n"
                ),
            }
        )
        own_v, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any(
            "birdnet.class_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any(
            "birdnet.same_method_self_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any("processor.module_const_parent" in msg for msg in hb_v), hb_v
        assert any("controller.module_const_root" in msg for msg in hb_v), hb_v

    def test_r5_finding1_nested_functions_inherit_enclosing_taint(self) -> None:
        """Review r5 F1 (regression): writes, escapes, and joins in nested functions fail."""
        sources = _sources_of(
            {
                "silvasonic.birdnet.nested_func_write": (
                    "import asyncio\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "async def z():\n"
                    "    seg = recorder_dir() / 'm' / 'a.flac'\n"
                    "    def _unlink_sync():\n"
                    "        seg.unlink()\n"
                    "    await asyncio.to_thread(_unlink_sync)\n"
                ),
                "silvasonic.birdnet.nested_method_write": (
                    "import asyncio\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "class Worker:\n"
                    "    async def z(self):\n"
                    "        seg = recorder_dir() / 'm' / 'a.flac'\n"
                    "        def _unlink_sync():\n"
                    "            seg.unlink()\n"
                    "        await asyncio.to_thread(_unlink_sync)\n"
                ),
                "silvasonic.processor.nested_parent_escape": (
                    "import asyncio\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "async def disable():\n"
                    "    r = recorder_dir()\n"
                    "    def _unlink_sync():\n"
                    "        (r.parent / 'config' / 'modules' / 'bats.enabled').unlink()\n"
                    "    await asyncio.to_thread(_unlink_sync)\n"
                ),
                "silvasonic.controller.nested_root_join": (
                    "from silvasonic.core.paths import data_root\n"
                    "def outer():\n"
                    "    root = data_root()\n"
                    "    def _inner():\n"
                    "        return root / 'processor'\n"
                    "    return _inner()\n"
                ),
            }
        )
        own_v, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any(
            "birdnet.nested_func_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any(
            "birdnet.nested_method_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any("processor.nested_parent_escape" in msg for msg in hb_v), hb_v
        assert any("controller.nested_root_join" in msg for msg in hb_v), hb_v

    def test_r4_finding4_soundfile_replace_target_os_open_dotdot_dirname_and_format(self) -> None:
        """Review r4 F4: ordinary writes (soundfile, replace dst, os.open) and escapes fail."""
        sources = _sources_of(
            {
                "silvasonic.birdnet.soundfile_write": (
                    "import soundfile as sf\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def write_clip(data):\n"
                    "    sf.write(recorder_dir() / 'x.flac', data, 48000)\n"
                ),
                "silvasonic.birdnet.replace_target": (
                    "from pathlib import Path\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def overwrite(tmp: Path):\n"
                    "    tmp.replace(recorder_dir() / 'x.flac')\n"
                ),
                "silvasonic.birdnet.os_open_write": (
                    "import os\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def create_file():\n"
                    "    return os.open(recorder_dir() / 'x', os.O_CREAT | os.O_WRONLY)\n"
                ),
                "silvasonic.processor.dotdot_and_dirname": (
                    "import os\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def escape():\n"
                    "    _a = recorder_dir() / '..' / 'config'\n"
                    "    _b = os.path.dirname(recorder_dir())\n"
                    "    return _a, _b\n"
                ),
                "silvasonic.api.format_join": (
                    "from silvasonic.core.paths import data_root\n"
                    "def build():\n"
                    "    return '{}/birdnet'.format(data_root())\n"
                ),
            }
        )
        own_v, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any(
            "birdnet.soundfile_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any(
            "birdnet.replace_target" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any(
            "birdnet.os_open_write" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any("processor.dotdot_and_dirname" in msg and ".." in msg for msg in hb_v), hb_v
        assert any("processor.dotdot_and_dirname" in msg and "dirname" in msg for msg in hb_v), hb_v
        assert any("api.format_join" in msg and "format" in msg for msg in hb_v), hb_v

    def test_r5_finding2_dotdot_joins_with_name_and_two_step_file_parent(self) -> None:
        """Review r5 F2: '..' in joinpath/os.path.join/f-string, with_name, and d.parent fail."""
        sources = _sources_of(
            {
                "silvasonic.processor.dotdot_forms": (
                    "import os\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def escape():\n"
                    "    _a = recorder_dir().joinpath('..', 'config', 'modules', 'bats.enabled')\n"
                    "    _b = os.path.join(recorder_dir(), '..', 'config')\n"
                    "    _c = f'{recorder_dir()}/../config/modules/bats.enabled'\n"
                    "    _d = recorder_dir().with_name('config')\n"
                    "    return _a, _b, _c, _d\n"
                ),
                "silvasonic.core.two_step_parent": (
                    "from silvasonic.core.database.location import database_path\n"
                    "def escape():\n"
                    "    d = database_path().parent\n"
                    "    return d.parent / 'recorder'\n"
                ),
            }
        )
        _, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any("processor.dotdot_forms" in msg and "joinpath" in msg for msg in hb_v), hb_v
        assert any("processor.dotdot_forms" in msg and "os.path.join" in msg for msg in hb_v), hb_v
        assert any("processor.dotdot_forms" in msg and "/../" in msg for msg in hb_v), hb_v
        assert any("processor.dotdot_forms" in msg and "with_name" in msg for msg in hb_v), hb_v
        assert any("core.two_step_parent" in msg and "d.parent" in msg for msg in hb_v), hb_v

    def test_r5_finding3_write_method_or_func_passed_to_to_thread_is_caught(self) -> None:
        """Review r5 F3: write methods or write functions handed to to_thread count as writes."""
        sources = _sources_of(
            {
                "silvasonic.birdnet.to_thread_method": (
                    "import asyncio\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "async def wipe():\n"
                    "    await asyncio.to_thread((recorder_dir() / 'a').unlink)\n"
                ),
                "silvasonic.birdnet.to_thread_func": (
                    "import asyncio\n"
                    "import shutil\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "async def wipe():\n"
                    "    await asyncio.to_thread(shutil.rmtree, recorder_dir() / 'a')\n"
                ),
            }
        )
        own_v, _, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        assert any(
            "birdnet.to_thread_method" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v
        assert any(
            "birdnet.to_thread_func" in msg and "recorder_dir" in msg and "writes" in msg
            for msg in own_v
        ), own_v

    def test_class_body_attributes_carry_the_path_into_methods(self) -> None:
        """A path bound in the class body is written through ``self.<attr>`` or the class name."""
        sources = _sources_of(
            {
                "silvasonic.birdnet.dataclass_field": (
                    "from dataclasses import dataclass, field\n"
                    "from pathlib import Path\n"
                    "from silvasonic.core.paths import recorder_dir\n"
                    "@dataclass\n"
                    "class Wiper:\n"
                    "    rec: Path = field(default_factory=recorder_dir)\n"
                    "    def wipe(self):\n"
                    "        (self.rec / 'a.flac').unlink()\n"
                ),
                "silvasonic.birdnet.class_constant": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "class Wiper:\n"
                    "    rec = recorder_dir()\n"
                    "    def wipe(self):\n"
                    "        (Wiper.rec / 'a.flac').unlink()\n"
                ),
                "silvasonic.birdnet.class_reader": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "class Reader:\n"
                    "    rec = recorder_dir()\n"
                    "    def names(self):\n"
                    "        return sorted(self.rec.iterdir())\n"
                ),
            }
        )
        own_v, _, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        for module in ("dataclass_field", "class_constant"):
            assert any(
                f"birdnet.{module}" in msg and "recorder_dir" in msg and "writes" in msg
                for msg in own_v
            ), own_v
        assert not any("birdnet.class_reader" in msg for msg in own_v), own_v

    def test_augmented_joins_and_field_roots_are_joins(self) -> None:
        """``p /= x`` and ``p += x`` count like ``p = p / x`` and ``p = p + x``."""
        sources = _sources_of(
            {
                "silvasonic.processor.aug_root": (
                    "from silvasonic.core.paths import data_root\n"
                    "def build():\n"
                    "    p = data_root()\n"
                    "    p /= 'recorder'\n"
                    "    return p\n"
                ),
                "silvasonic.processor.field_root": (
                    "from dataclasses import dataclass, field\n"
                    "from pathlib import Path\n"
                    "from silvasonic.core.paths import data_root\n"
                    "@dataclass\n"
                    "class Where:\n"
                    "    root: Path = field(default_factory=data_root)\n"
                    "    def build(self):\n"
                    "        return self.root / 'recorder'\n"
                ),
                "silvasonic.processor.aug_escape": (
                    "from silvasonic.core.paths import recorder_dir\n"
                    "def escape():\n"
                    "    p = recorder_dir()\n"
                    "    p /= '..'\n"
                    "    return p\n"
                ),
                "silvasonic.processor.aug_string": (
                    "from silvasonic.core.paths import data_root\n"
                    "def build():\n"
                    "    p = str(data_root())\n"
                    "    p += '/recorder'\n"
                    "    return p\n"
                ),
            }
        )
        _, hb_v, _, _ = evaluate_path_ownership(sources, self._RESOLVERS)
        for module in ("aug_root", "field_root", "aug_escape", "aug_string"):
            assert any(f"processor.{module}" in msg for msg in hb_v), hb_v
