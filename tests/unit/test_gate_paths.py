"""Gate rule G8: filesystem path ownership and no hand-built data-root paths (ADR-0042 §2.10).

Tables have G2 (``test_gate_table_writers.py``); files below the station data
root have this gate.  It reads production code (``*/src/silvasonic``, without
the test utilities) with ``ast`` and checks two invariants:

1.  **Resolver ownership:** every call to a path resolver from
    ``silvasonic.core.paths`` or ``silvasonic.core.worker_marker.marker_path``
    comes from a package listed in :data:`RESOLVER_OWNERSHIP` for that
    resolver (and for the named analyzer when calling ``analyzer_dir`` or
    ``models_dir``).  Where the calling function performs a filesystem write
    operation on the resolved path, the package must be in ``writers``, not
    merely ``readers``.
2.  **No hand-built data-root paths:** outside ``silvasonic.core.paths``, no
    production module builds a path under ``/var/lib/silvasonic``, ``/data``,
    ``SILVASONIC_DATA_ROOT``, ``data_root() / ...``, or ``DEFAULT_DATA_DIR / ...``
    unless explicitly listed in :data:`HAND_BUILT_PATH_ALLOWLIST` with its
    reason.

Every entry in :data:`RESOLVER_OWNERSHIP` and :data:`HAND_BUILT_PATH_ALLOWLIST`
is ratcheted: stale entries fail until removed, and any new public resolver
added to ``core/paths.py`` fails until classified here.
"""

from __future__ import annotations

import ast
import textwrap
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: Resolvers whose first positional argument selects an analyzer workspace.
ANALYZER_SCOPED_RESOLVERS: frozenset[str] = frozenset({"analyzer_dir", "models_dir"})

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
        "tempfile.NamedTemporaryFile",
        "tempfile.mkstemp",
    }
)

_WRITE_OPEN_FLAGS = frozenset({"w", "a", "x", "+"})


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
    paths_file = root / "packages" / "core" / "src" / "silvasonic" / "core" / "paths.py"
    tree = ast.parse(paths_file.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
    }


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


def _expr_references_any(node: ast.AST, names: set[str]) -> bool:
    return any(isinstance(sub, ast.Name) and sub.id in names for sub in ast.walk(node))


def _expr_has_resolver_call(node: ast.AST, call_ids: set[int]) -> bool:
    return any(id(sub) in call_ids for sub in ast.walk(node))


def _scan_function_writes(
    func_node: ast.AST,
    resolver_call_nodes: list[tuple[ast.Call, str]],
    module_bindings: dict[str, str],
) -> set[int]:
    """Return node ids of resolver calls whose resulting path is written to in ``func_node``."""
    call_ids = {id(call) for call, _ in resolver_call_nodes}
    tainted_vars: dict[str, set[int]] = {}
    written_ids: set[int] = set()

    def source_ids_of(expr: ast.AST) -> set[int]:
        ids: set[int] = set()
        for sub in ast.walk(expr):
            if id(sub) in call_ids:
                ids.add(id(sub))
            elif isinstance(sub, ast.Name) and sub.id in tainted_vars:
                ids.update(tainted_vars[sub.id])
        return ids

    # Fixed-point over assignments so `d = recorder_dir(); p = d / "x"; p.unlink()` propagates.
    stmts = list(ast.walk(func_node))
    for _ in range(4):
        changed = False
        for node in stmts:
            if isinstance(node, ast.Assign):
                src = source_ids_of(node.value)
                if src:
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            cur = tainted_vars.setdefault(target.id, set())
                            before = len(cur)
                            cur.update(src)
                            if len(cur) != before:
                                changed = True
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                src = source_ids_of(node.value)
                if src and isinstance(node.target, ast.Name):
                    cur = tainted_vars.setdefault(node.target.id, set())
                    before = len(cur)
                    cur.update(src)
                    if len(cur) != before:
                        changed = True
        if not changed:
            break

    for node in stmts:
        if not isinstance(node, ast.Call):
            continue
        # 1. Method call on a path (`p.unlink()`, `p.write_text(...)`, `p.open("w")`)
        if isinstance(node.func, ast.Attribute):
            method = node.func.attr
            recv_ids = source_ids_of(node.func.value)
            if recv_ids and (
                method in _WRITE_PATH_METHODS or (method == "open" and _is_write_open_mode(node, 0))
            ):
                written_ids.update(recv_ids)
                continue

        # 2. Builtin `open(path, "w")`
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            if node.args and _is_write_open_mode(node, 1):
                written_ids.update(source_ids_of(node.args[0]))
            continue

        # 3. Module write functions (`os.unlink`, `shutil.rmtree`, `tempfile.NamedTemporaryFile`)
        chain = _attr_chain(node.func)
        if not chain:
            continue
        root_bound = module_bindings.get(chain[0], chain[0])
        full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
        if full in _WRITE_MODULE_FUNCS:
            for arg in node.args:
                written_ids.update(source_ids_of(arg))
            for kw in node.keywords:
                if kw.arg in {"dir", "dst", "path", "src"}:
                    written_ids.update(source_ids_of(kw.value))

    return written_ids


def scan_module_paths(
    tree: ast.Module,
    module: str,
    known_resolvers: Collection[str],
) -> tuple[list[ResolverCall], list[HandBuiltPath]]:
    """Scan ``tree`` for resolver calls (with read/write classification) and hand-built paths."""
    pkg = _package(module)
    doc_ids = _docstring_ids(tree)

    # Track aliases for core.paths, core.worker_marker, os, shutil, tempfile.
    bindings: dict[str, str] = {}
    for node in ast.walk(tree):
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

    def resolve_called_resolver(call: ast.Call) -> str | None:
        chain = _attr_chain(call.func)
        if not chain:
            return None
        root_bound = bindings.get(chain[0])
        if root_bound is None:
            return None
        full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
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

    # Collect resolver calls grouped by enclosing function (or module top-level).
    scope_calls: dict[int, tuple[ast.AST, list[tuple[ast.Call, str]]]] = {}

    def walk_scopes(node: ast.AST, enclosing: ast.AST) -> None:
        if isinstance(node, ast.Call):
            rname = resolve_called_resolver(node)
            if rname is not None:
                key = resolver_key_for(node, rname)
                bucket = scope_calls.setdefault(id(enclosing), (enclosing, []))
                bucket[1].append((node, key))
        next_enclosing = (
            node if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else enclosing
        )
        for child in ast.iter_child_nodes(node):
            walk_scopes(child, next_enclosing)

    walk_scopes(tree, tree)

    calls: list[ResolverCall] = []
    for enclosing, call_list in scope_calls.values():
        written_ids = _scan_function_writes(enclosing, call_list, bindings)
        for call_node, rkey in call_list:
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
        # Collect Constant node ids that are non-initial f-string segments (`f"{x}/data/..."`)
        # so relative subpaths inside a workspace are not mistaken for absolute `/data/...`.
        non_initial_fstring_parts: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                for idx, part in enumerate(node.values):
                    if idx > 0 and isinstance(part, ast.Constant):
                        non_initial_fstring_parts.add(id(part))

        for node in ast.walk(tree):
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
                        )
                    )
            # 2. Direct os.environ / os.getenv access to SILVASONIC_DATA_ROOT
            elif isinstance(node, ast.Call):
                chain = _attr_chain(node.func)
                if chain:
                    root_bound = bindings.get(chain[0], chain[0])
                    full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
                    if (
                        full in {"os.getenv", "os.environ.get"}
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value == "SILVASONIC_DATA_ROOT"
                    ):
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail="reads SILVASONIC_DATA_ROOT directly outside core.paths",
                            )
                        )
            elif isinstance(node, ast.Subscript):
                chain = _attr_chain(node.value)
                if chain:
                    root_bound = bindings.get(chain[0], chain[0])
                    full = ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
                    if (
                        full == "os.environ"
                        and isinstance(node.slice, ast.Constant)
                        and node.slice.value == "SILVASONIC_DATA_ROOT"
                    ):
                        hand_built.append(
                            HandBuiltPath(
                                module=module,
                                line=node.lineno,
                                detail=(
                                    "reads os.environ['SILVASONIC_DATA_ROOT'] outside core.paths"
                                ),
                            )
                        )
            # 3. Joining subpaths directly onto data_root() or DEFAULT_DATA_DIR via `/`
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                left_has_data_root = False
                for sub in ast.walk(node.left):
                    if isinstance(sub, ast.Call) and resolve_called_resolver(sub) == "data_root":
                        left_has_data_root = True
                        break
                    chain = _attr_chain(sub)
                    if chain:
                        root_bound = bindings.get(chain[0])
                        if root_bound is not None:
                            full = (
                                ".".join([root_bound, *chain[1:]]) if len(chain) > 1 else root_bound
                            )
                            if full == "silvasonic.core.paths.DEFAULT_DATA_DIR":
                                left_has_data_root = True
                                break
                if left_has_data_root:
                    hand_built.append(
                        HandBuiltPath(
                            module=module,
                            line=node.lineno,
                            detail=f"hand-built subpath under data_root: {ast.unparse(node)}",
                        )
                    )

    return calls, hand_built


def evaluate_path_ownership(
    sources: Iterable[tuple[str, ast.Module]],
    known_resolvers: Collection[str],
    *,
    ownership: Mapping[str, PathOwnership] = RESOLVER_OWNERSHIP,
    hand_built_allowlist: Mapping[tuple[str, str], str] = HAND_BUILT_PATH_ALLOWLIST,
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
        calls, hand_built = scan_module_paths(tree, module, known_resolvers)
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
            if key is not None and key in hand_built_allowlist:
                used_hand_built.add(key)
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


_PATH_SCAN_NEEDLES: tuple[str, ...] = (
    "core.paths",
    "core import paths",
    "marker_path",
    "database_path",
    "data_root",
    "DEFAULT_DATA_DIR",
    "SILVASONIC_DATA_ROOT",
    "/var/lib/silvasonic",
    "/data",
)


def _repo_sources(root: Path = ROOT) -> list[tuple[str, ast.Module]]:
    items: list[tuple[str, ast.Module]] = []
    for source_root in _source_roots(root):
        for path in sorted(source_root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if not any(needle in text for needle in _PATH_SCAN_NEEDLES):
                continue
            module = _module_name(path, source_root)
            tree = ast.parse(text)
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
        """Every resolver call is allowed (read vs write) and no data-root path is hand-built."""
        resolvers = public_path_resolvers(ROOT)
        own_v, hb_v, stale_own, stale_hb = evaluate_path_ownership(
            _repo_sources(ROOT),
            resolvers,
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
