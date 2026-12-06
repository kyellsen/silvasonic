"""Fast static analysis and unit-test check.

Usage:
    python3 scripts/check.py [paths...]

Runs (in order):
    1. uv lock --check     - lock-file consistency
    2. ruff check          - lint (no autofix)
    3. Type-ignore Syntax  - no ``# type: ignore`` where ty checks
    4. Test Tiers          - one tier marker per test, in its tier's directory
    5. ty check            - static type checking ([tool.ty] in pyproject.toml)
    6. pytest -m unit      - fast isolated tests

Paths narrow ruff and ty to those files or folders; without them both
check the whole workspace (``.``).

Ruff, the type-ignore scan, the tier check and ty always all run so the developer gets
full lint+type feedback in a single pass.  If any fails the pipeline
aborts before moving on to the test stages.
"""

import ast
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from common import ensure_initialized
from memory_cap import run_capped
from pipeline import run_pipeline
from test import cmd_unit

# ── Project root = parent of scripts/ ─────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Stages that may fail without aborting the pipeline.
# Their result is still shown in the summary and affects the exit code.
NON_CRITICAL_STAGES: set[str] = {"Lock-File Check"}

# Stages that always run even if a sibling fails.
# After all ALWAYS_RUN stages have executed, the pipeline aborts if
# any of them failed.
ALWAYS_RUN_STAGES: set[str] = {"Ruff Lint", "Type-ignore Syntax", "Test Tiers", "ty"}

# A mypy-style suppression comment, bare or with codes.
TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore\b")


def make_cmd_runner(cmd: list[str]) -> Callable[[], None]:
    """Create a runner function for simple subprocess commands."""

    def runner() -> None:
        result = subprocess.run(cmd, cwd=PROJECT_ROOT)
        if result.returncode != 0:
            sys.exit(result.returncode)

    return runner


def check_type_ignores() -> None:
    """Fail on a ``type: ignore`` comment in the folders ty checks (``[tool.ty.src]``).

    ty skips one with mypy's codes (``type: ignore[arg-type]``) without a word: it
    neither silences nor reports anything, so a habitual mypy comment would be dead
    text. A bare one it reads as silencing every rule on its line, the next finding
    there included. ``ty: ignore[<rule>]`` names what it silences, and ty reports
    it once it silences nothing. Comments only: a string that quotes one is no
    suppression, so the source is tokenized, not searched.
    """
    import tokenize
    import tomllib

    with (PROJECT_ROOT / "pyproject.toml").open("rb") as f:
        entries: list[str] = tomllib.load(f)["tool"]["ty"]["src"]["include"]
    paths: list[Path] = []
    for entry in entries:
        path = PROJECT_ROOT / entry
        paths.extend([path] if path.is_file() else sorted(path.rglob("*.py")))
    if not paths:
        print("no Python file found -- the check would pass vacuously")
        sys.exit(1)
    wrong = []
    for path in paths:
        with tokenize.open(path) as source:
            for token in tokenize.generate_tokens(source.readline):
                if token.type == tokenize.COMMENT and TYPE_IGNORE.search(token.string):
                    where = f"{path.relative_to(PROJECT_ROOT)}:{token.start[0]}"
                    wrong.append(f"{where}: {token.string}")
    for line in wrong:
        print(line)
    if wrong:
        print("  fix: fix the finding, or silence it with # ty: ignore[<rule>]  # <why>")
        sys.exit(1)
    print(f"{len(paths)} files without a type: ignore")


#: The test tiers: each test carries exactly one of these markers.
TEST_TIERS = frozenset(
    {"unit", "integration", "system", "system_hw_auto", "system_hw_manual", "smoke", "e2e"}
)
#: The tiers a directory may hold, by path prefix (docs/development/testing.md §2).
#: ``tests/system/`` holds all three system tiers: they share its conftest.py.
ROOT_TIER_DIRECTORIES: dict[str, frozenset[str]] = {
    "tests/system/": frozenset({"system", "system_hw_auto", "system_hw_manual"}),
    "tests/smoke/": frozenset({"smoke"}),
    "tests/e2e/": frozenset({"e2e"}),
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


def test_tiers_of(source: str) -> list[tuple[int, str, set[str]]]:
    """Each test of a module as pytest collects it: line, name and tier markers.

    A test is a ``test*`` function at module level or in a ``Test*`` class; its
    markers come from the module's ``pytestmark``, the enclosing classes (their
    decorators, their ``pytestmark``, a base class of the same module) and its
    own decorators.
    """
    tree = ast.parse(source)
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


def check_test_tiers() -> None:
    """Fail unless every test carries exactly one tier marker, the one its directory holds.

    AGENTS.md §6 and docs/development/testing.md §2: a stage selects its tests
    by marker, so a test with two tiers runs in both stages, one with none in
    no stage at all, and one in the wrong directory gets the wrong fixtures.
    The source is parsed, not imported: the check needs no environment and
    runs on any tree.
    """
    import tomllib

    with (PROJECT_ROOT / "pyproject.toml").open("rb") as f:
        roots: list[str] = tomllib.load(f)["tool"]["pytest"]["ini_options"]["testpaths"]
    files = sorted(
        path
        for root in roots
        for path in (PROJECT_ROOT / root).rglob("test_*.py")
        if not _NOT_SOURCE.intersection(path.relative_to(PROJECT_ROOT).parts)
    )
    if not files:
        print("no test file found -- the check would pass vacuously")
        sys.exit(1)
    wrong: list[str] = []
    tests = 0
    for path in files:
        relative = path.relative_to(PROJECT_ROOT).as_posix()
        allowed = _allowed_tiers(relative)
        for line, name, tiers in test_tiers_of(path.read_text(encoding="utf-8")):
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
        sys.exit(1)
    print(f"{tests} tests in {len(files)} files, each in one tier and its directory")


#: pytest's exit code when it collected no test.
PYTEST_NO_TESTS_COLLECTED = 5


def exit_on_pytest_failure(returncode: int, label: str) -> None:
    """Leave the stage on pytest's failure; a stage that collected nothing fails too.

    Every test stage has tests: an empty one means a marker, a path or a whole
    directory went missing, and green would hide it.
    """
    if returncode == PYTEST_NO_TESTS_COLLECTED:
        print(f"  ❌ {label}: no test collected -- a test stage must not pass empty.")
    if returncode != 0:
        sys.exit(returncode)


def _run_pytest_stage(cmd_func: Callable[[], list[str]], label: str) -> int:
    """Run a pytest command, parse JUnit XML for skipped tests, return skip count."""
    import xml.etree.ElementTree as ET

    xml_path = PROJECT_ROOT / f".tmp/junit_{label.strip().replace(' ', '_').lower()}.xml"
    xml_path.parent.mkdir(exist_ok=True)
    if xml_path.exists():
        xml_path.unlink()

    cmd = [*cmd_func(), f"--junitxml={xml_path}"]
    result = run_capped(cmd, stage=label, cwd=PROJECT_ROOT)
    exit_on_pytest_failure(result.returncode, label)

    skipped = 0
    if xml_path.exists():
        try:
            tree = ET.parse(xml_path)
            testsuite = tree.getroot()
            if testsuite.tag == "testsuites" and len(testsuite) > 0:
                testsuite = testsuite[0]
            skipped = int(testsuite.attrib.get("skipped", 0))
        except Exception:
            pass

    return skipped


def main() -> None:
    """Run lock-check, ruff, the type-ignore scan, ty, and unit tests sequentially.

    Non-critical stages (Lock-File Check) may fail without aborting
    the pipeline.  Critical stages abort on first failure.
    """
    ensure_initialized()

    is_verify = "--verify" in sys.argv
    targets: list[str] = [arg for arg in sys.argv[1:] if arg != "--verify"]
    if not targets:
        targets = ["."]

    all_stages: list[tuple[str, Callable[[], int | None]]] = [
        ("Lock-File Check", make_cmd_runner(["uv", "lock", "--check"])),
        ("Ruff Lint", make_cmd_runner(["uv", "run", "ruff", "check", *targets])),
        ("Type-ignore Syntax", check_type_ignores),
        ("Test Tiers", check_test_tiers),
        # What ty checks and by which rules lives in pyproject.toml ([tool.ty]).
        ("ty", make_cmd_runner(["uv", "run", "ty", "check", *targets])),
        ("Unit Tests", lambda: _run_pytest_stage(cmd_unit, "Unit Tests")),
    ]

    if is_verify:
        from test import cmd_integration

        all_stages.append(
            (
                "Integration Tests",
                lambda: _run_pytest_stage(cmd_integration, "Integration Tests"),
            )
        )

    passed = run_pipeline(
        all_stages=all_stages,
        non_critical_stages=NON_CRITICAL_STAGES,
        always_run_stages=ALWAYS_RUN_STAGES,
    )

    if not passed:
        sys.exit(1)


if __name__ == "__main__":
    main()
