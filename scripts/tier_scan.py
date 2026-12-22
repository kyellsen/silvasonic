"""The tier scan: every test carries exactly one tier marker, the one its directory holds.

AGENTS.md §6 and docs/development/testing.md §2: a stage selects its tests by
marker, so a test with two tiers runs in both stages, one with none in no
stage at all, and one in the wrong directory gets the wrong fixtures.

The test files are the project's source (``.python-version``) and may use its
newest syntax, such as ``except A, B:`` (PEP 758, Python 3.14). ``just`` starts
the gate with the system's ``python3`` (``BOOTSTRAP_PYTHON``), 3.12 on the
GitHub runner, which cannot parse them. The stage Test Tiers therefore runs
this module with the project's interpreter, ``uv run python
scripts/tier_scan.py`` (``check.check_test_tiers``), like ruff and ty; it parses
the source and imports nothing of it.

Usage:
    uv run python scripts/tier_scan.py [root]
"""

import ast
import sys
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: The test tiers: each test carries exactly one of these markers.
TEST_TIERS = frozenset(
    {
        "unit",
        "integration",
        "system",
        "system_hw_auto",
        "system_hw_manual",
        "smoke",
        "e2e",
        "box",
        "vm",
    }
)
#: The tiers a directory may hold, by path prefix (docs/development/testing.md §2).
#: ``tests/system/`` holds all three system tiers: they share its conftest.py.
ROOT_TIER_DIRECTORIES: dict[str, frozenset[str]] = {
    "tests/system/": frozenset({"system", "system_hw_auto", "system_hw_manual"}),
    "tests/smoke/": frozenset({"smoke"}),
    "tests/e2e/": frozenset({"e2e"}),
    "tests/box/": frozenset({"box"}),
    "tests/vm/": frozenset({"vm"}),
}
#: Tiers a ``tests/<tier>/`` directory holds anywhere: in the root, a service, a package.
NESTED_TIER_DIRECTORIES: dict[str, frozenset[str]] = {
    "tests/unit/": frozenset({"unit"}),
    "tests/integration/": frozenset({"integration"}),
}
#: Directories no test file is looked for in.
_NOT_SOURCE = frozenset({".venv", "node_modules", "__pycache__", ".tmp"})


def _allowed_tiers(relative: str) -> frozenset[str] | None:
    """The tiers a test file at ``relative`` (POSIX, from the root) may carry."""
    for prefix, tiers in ROOT_TIER_DIRECTORIES.items():
        if relative.startswith(prefix):
            return tiers
    for part, tiers in NESTED_TIER_DIRECTORIES.items():
        if relative.startswith(part) or f"/{part}" in relative:
            return tiers
    return None


def _marks(node: ast.expr) -> set[str]:
    """The marker names an expression applies: ``pytest.mark.x``, called or not, or a list."""
    if isinstance(node, ast.List | ast.Tuple):
        return set().union(*(_marks(element) for element in node.elts))
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute) and (
        (isinstance(node.value, ast.Attribute) and node.value.attr == "mark")
        or (isinstance(node.value, ast.Name) and node.value.id == "mark")
    ):
        return {node.attr}
    return set()


def _pytestmark(body: list[ast.stmt]) -> set[str]:
    """The markers a module or class body assigns to ``pytestmark``."""
    found: set[str] = set()
    for statement in body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            found |= _marks(value)
    return found


def test_tiers_of(source: str, filename: str = "<test file>") -> list[tuple[int, str, set[str]]]:
    """Each test of a module as pytest collects it: line, name and tier markers.

    A test is a ``test*`` function at module level or in a ``Test*`` class; its
    markers come from the module's ``pytestmark``, the enclosing classes (their
    decorators, their ``pytestmark``, a base class of the same module) and its
    own decorators. A file that does not parse raises ``SyntaxError``.
    """
    tree = ast.parse(source, filename=filename)
    module_marks = _pytestmark(tree.body)
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    found: list[tuple[int, str, set[str]]] = []

    def class_marks(node: ast.ClassDef, seen: frozenset[str] = frozenset()) -> set[str]:
        marks = _pytestmark(node.body).union(*(_marks(d) for d in node.decorator_list))
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id in classes and base.id not in seen:
                marks |= class_marks(classes[base.id], seen | {node.name})
        return marks

    def visit(body: list[ast.stmt], inherited: set[str], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    own = set().union(*(_marks(d) for d in node.decorator_list))
                    tiers = (inherited | own) & TEST_TIERS
                    found.append((node.lineno, f"{prefix}{node.name}", tiers))
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                visit(node.body, inherited | class_marks(node), f"{prefix}{node.name}::")

    visit(tree.body, module_marks, "")
    return found


def scan(root: Path) -> int:
    """Print what is wrong with the tiers under ``root``; 0 when nothing is, else 1."""
    with (root / "pyproject.toml").open("rb") as f:
        roots: list[str] = tomllib.load(f)["tool"]["pytest"]["ini_options"]["testpaths"]
    files = sorted(
        path
        for testpath in roots
        for path in (root / testpath).rglob("test_*.py")
        if not _NOT_SOURCE.intersection(path.relative_to(root).parts)
    )
    if not files:
        print("no test file found -- the check would pass vacuously")
        return 1
    wrong: list[str] = []
    tests = 0
    for path in files:
        relative = path.relative_to(root).as_posix()
        allowed = _allowed_tiers(relative)
        try:
            tests_of = test_tiers_of(path.read_text(encoding="utf-8"), relative)
        except SyntaxError as exc:
            wrong.append(f"{relative}:{exc.lineno}: cannot be parsed: {exc.msg}")
            continue
        for line, name, tiers in tests_of:
            tests += 1
            where = f"{relative}:{line}: {name}"
            if len(tiers) != 1:
                named = ", ".join(sorted(tiers)) or "none"
                wrong.append(f"{where}: {len(tiers)} tier markers ({named}), wants exactly one")
            elif allowed is None:
                wrong.append(f"{where}: not in a tier directory")
            elif not tiers <= allowed:
                (tier,) = tiers
                wrong.append(
                    f"{where}: marked {tier}, its directory holds {', '.join(sorted(allowed))}"
                )
    for entry in wrong:
        print(entry)
    if wrong:
        print("  fix: one tier marker per test, in its tier's directory (testing.md §2)")
        return 1
    print(f"{tests} tests in {len(files)} files, each in one tier and its directory")
    return 0


if __name__ == "__main__":
    sys.exit(scan(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else PROJECT_ROOT))
