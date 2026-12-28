"""Fast quality gate: static checks plus selective boundary gates.

Usage:
    python3 scripts/check.py [--full | --static | --verify] [paths...]

Runs (in order):
    1. uv lock --check     - lock-file consistency
    2. Dep Audit           - pip-audit (added with ``--full``)
    3. Containerfile Lint  - hadolint, ansible-lint, Compose, Caddyfiles (added with ``--full``)
    4. ruff check          - lint (no autofix)
    5. Type-ignore Syntax  - no ``# type: ignore`` where ty checks
    6. Test Tiers          - one tier marker per test, in its tier's directory
    7. Release Consistency - version, ROADMAP.md, README.md, milestone documents
    8. Workflow Audit      - zizmor offline audit of ``.github/``
    9. ty check            - static type checking ([tool.ty] in pyproject.toml)
   10. Rust Static         - ``cargo fmt --check`` and ``cargo clippy -- -D warnings``
   11. Boundary Gates      - selective boundary tests when Python, units, contracts, or ``web/``
                             changed (omitted under ``--verify`` and in ``scripts/ci.py``, where
                             ``Unit Tests`` and the full web pipeline already run them)

Default ``just check`` (and ``--static``) runs the static stages plus selective
Boundary Gates.  ``--verify`` (``just v``) replaces Boundary Gates with the
full Unit Tests, Rust Tests, and Integration Tests.

Paths narrow ruff, ty, and Boundary Gates to those files or folders; without
them ruff and ty check the whole workspace (``.``) and Boundary Gates narrows
by uncommitted and committed-since-merge-base changes (failing closed when clean
at the base).

Ruff, the type-ignore scan, the tier and release checks, the workflow audit,
ty, Rust Static, and Boundary Gates always all run so the developer gets full
lint, type, and boundary feedback in a single pass.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from common import configure_podman_env, configure_test_tmpdir, ensure_initialized
from memory_cap import run_capped
from pipeline import StageNote, StageReturn, run_pipeline
from rust_gate import check_rust_static, run_rust_tests
from test import cmd_unit, configure_blas_env

# ── Project root = parent of scripts/ ─────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Extra tool directory searched after PATH for node/pnpm in non-login shells.
_EXTRA_TOOL_DIRS: tuple[str, ...] = ("/home/linuxbrew/.linuxbrew/bin",)

# Boundary gate test suites run early in ``just check`` (R6).
PYTHON_BOUNDARY_GATES: tuple[str, ...] = (
    "tests/unit/test_gate_imports.py",
    "tests/unit/test_gate_table_writers.py",
    "tests/unit/test_gate_orm_ddl.py",
    "tests/unit/test_gate_central.py",
    "tests/unit/test_gate_paths.py",
    "tests/unit/test_contracts.py",
    "packages/core/tests/unit/test_api_contract_models.py",
)
UNIT_BOUNDARY_GATES: tuple[str, ...] = (
    "tests/unit/test_native_units.py",
    "tests/unit/test_gate_central.py",
)
CONTRACT_BOUNDARY_GATES: tuple[str, ...] = (
    "tests/unit/test_contracts.py",
    "packages/core/tests/unit/test_api_contract_models.py",
)
ALL_PYTHON_BOUNDARY_GATES: tuple[str, ...] = (
    "tests/unit/test_gate_imports.py",
    "tests/unit/test_gate_table_writers.py",
    "tests/unit/test_gate_orm_ddl.py",
    "tests/unit/test_gate_central.py",
    "tests/unit/test_gate_paths.py",
    "tests/unit/test_contracts.py",
    "tests/unit/test_native_units.py",
    "packages/core/tests/unit/test_api_contract_models.py",
)
WEB_BOUNDARY_TEST = "src/lib/boundaries.test.ts"
WEB_GATE_VAR = "SILVASONIC_WEB_GATE"

# Stages that may fail without aborting the pipeline.
# Their result is still shown in the summary and affects the exit code.
NON_CRITICAL_STAGES: set[str] = {"Lock-File Check", "Dep Audit", "Containerfile Lint"}

# Stages that always run even if a sibling fails.
# After all ALWAYS_RUN stages have executed, the pipeline aborts if
# any of them failed.
ALWAYS_RUN_STAGES: set[str] = {
    "Ruff Lint",
    "Type-ignore Syntax",
    "Test Tiers",
    "Release Consistency",
    "Workflow Audit",
    "ty",
    "Rust Static",
    "Boundary Gates",
}

# A mypy-style suppression comment, bare or with codes.
TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore\b")


def venv_tool_cmd(tool: str, *args: str) -> list[str]:
    """Invoke ``tool`` directly from ``PROJECT_ROOT/.venv/bin`` when present, else ``uv run``.

    Avoids spawning a fresh ``uv run`` wrapper per static check stage when the
    project virtualenv already holds the tool binary.
    """
    candidate = PROJECT_ROOT / ".venv" / "bin" / tool
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return [str(candidate), *args]
    return ["uv", "run", tool, *args]


def _run_validation_cmd(cmd: list[str]) -> None:
    """Run a validation subprocess and always print captured output on failure."""
    result = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True)
    stdout = result.stdout or ""
    stderr = result.stderr or ""
    if result.returncode == 0:
        if stdout:
            print(stdout, end="" if stdout.endswith("\n") else "\n")
        if stderr:
            print(stderr, end="" if stderr.endswith("\n") else "\n")
        return

    rendered = " ".join(cmd)
    print(f"  ❌ Command failed (exit {result.returncode}): {rendered}")
    if not stdout.strip() and not stderr.strip():
        print("     (no output)")
    else:
        if stdout.strip():
            print(stdout, end="" if stdout.endswith("\n") else "\n")
        if stderr.strip():
            print(stderr, end="" if stderr.endswith("\n") else "\n")
    sys.exit(result.returncode)


def make_cmd_runner(cmd: list[str]) -> Callable[[], None]:
    """Create a runner function for simple subprocess commands."""

    def runner() -> None:
        _run_validation_cmd(cmd)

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


#: The tier scan, run with the project's interpreter (see its docstring).
TIER_SCAN = "scripts/tier_scan.py"


def check_test_tiers() -> None:
    """Fail unless every test carries exactly one tier marker, the one its directory holds.

    The scan (``scripts/tier_scan.py``) parses the test files, which may use the
    newest syntax of the project's Python: it runs with that interpreter, not
    with the one that started this script (3.12 on the GitHub runner).
    """
    _run_validation_cmd(venv_tool_cmd("python", TIER_SCAN))


#: Where the release's version and the milestones' states are written (release_checklist.md §1).
CORE_INIT = "packages/core/src/silvasonic/core/__init__.py"
MILESTONES = "docs/development/milestones"
_CURRENT, _DONE = "✅ Current", "✅ Done"
_STATUS_LINE = re.compile(r"^> \*\*Status:\*\* (\S+)", re.MULTILINE)
_PLAN_LINK = re.compile(r"^- \*\*\[Milestone ([^\]]+)\]\([^)]*/(milestone_[a-z0-9_]+\.md)\)", re.M)


def _section(text: str, heading: str) -> str:
    """The body of the ``## heading`` section of a Markdown document, up to the next one."""
    _, _, rest = text.partition(f"\n## {heading}\n")
    return rest.split("\n## ", 1)[0]


def _roadmap_rows(roadmap: str) -> list[tuple[str, str, str]]:
    """The milestone table of ROADMAP.md: version, milestone and status of each row."""
    rows = []
    for line in _section(roadmap, "Milestone Roadmap").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 3 or not line.startswith("| ") or set(cells[0]) <= {"-"}:
            continue
        if cells[0] == "Version":
            continue
        rows.append((cells[0].strip("*"), cells[1], cells[2]))
    return rows


def release_findings(root: Path) -> list[str]:
    """What disagrees between the version, ROADMAP.md, README.md and the milestone documents.

    R1  the version in packages/core, the root pyproject.toml and uv.lock is one;
    R2  the status lines of ROADMAP.md and README.md name it;
    R3  the table has exactly one ``✅ Current`` row, this version: every row
        before it is ``✅ Done``, none after it Done or Current (any number of
        ``🔨 In Progress`` rows: milestones are built side by side);
    R4  each milestone document linked under "Detailed Implementation Plans"
        opens its status with the emoji of its row (``✅`` for Current and Done).

    The candidate and the final tag of a release sit on one commit (release
    checklist §4), so the documents cannot tell them apart: from the release
    commit on, the current milestone's document says ``✅``, worded freely.
    """
    import tomllib

    found: list[str] = []
    core = re.search(r'^__version__ = "([^"]+)"', (root / CORE_INIT).read_text(), re.M)
    with (root / "pyproject.toml").open("rb") as f:
        project = str(tomllib.load(f)["project"]["version"])
    with (root / "uv.lock").open("rb") as f:
        locked = [
            str(p["version"]) for p in tomllib.load(f)["package"] if p["name"] == "silvasonic"
        ]
    version = core.group(1) if core else None
    versions = {CORE_INIT: version, "pyproject.toml": project, "uv.lock": next(iter(locked), None)}
    if len(set(versions.values())) != 1 or version is None:
        named = ", ".join(f"{where} {value}" for where, value in versions.items())
        found.append(f"R1: the version differs: {named}")
        return found

    for document in ("ROADMAP.md", "README.md"):
        status = re.search(r"^> \*\*Status:\*\* v(\S+) —", (root / document).read_text(), re.M)
        if status is None or status.group(1) != version:
            named = f"v{status.group(1)}" if status else "no version"
            found.append(f"R2: {document}'s status line names {named}, the version is {version}")

    roadmap = (root / "ROADMAP.md").read_text(encoding="utf-8")
    rows = _roadmap_rows(roadmap)
    current = [i for i, (_, _, status) in enumerate(rows) if status == _CURRENT]
    if len(current) != 1:
        found.append(f"R3: the milestone table has {len(current)} rows '{_CURRENT}', wants one")
    else:
        (at,) = current
        if rows[at][0] != f"v{version}":
            found.append(f"R3: '{_CURRENT}' is {rows[at][0]}, the version is {version}")
        for row_version, _, status in rows[:at]:
            if status != _DONE:
                found.append(f"R3: {row_version} comes before the current one: '{status}'")
        for row_version, _, status in rows[at + 1 :]:
            if status in (_DONE, _CURRENT):
                found.append(f"R3: {row_version} comes after the current one: '{status}'")

    for label, filename in _PLAN_LINK.findall(_section(roadmap, "Detailed Implementation Plans")):
        row = next(
            (r for r in rows if r[0] == label or (label[:1] != "v" and r[1].startswith(label))),
            None,
        )
        document = root / MILESTONES / filename
        if row is None:
            found.append(f"R4: the plan 'Milestone {label}' has no row in the table")
            continue
        if not document.is_file():
            found.append(f"R4: {MILESTONES}/{filename} does not exist")
            continue
        wanted = row[2].split(" ", 1)[0]
        status = _STATUS_LINE.search(document.read_text(encoding="utf-8"))
        if status is None or status.group(1) != wanted:
            named = status.group(1) if status else "no status line"
            found.append(f"R4: {MILESTONES}/{filename} says {named}, its row {row[0]} '{row[2]}'")
    return found


def check_release_consistency() -> None:
    """Fail when the version, ROADMAP.md, README.md and the milestone documents disagree."""
    found = release_findings(PROJECT_ROOT)
    for line in found:
        print(line)
    if found:
        print("  fix: docs/development/release_checklist.md §1 says what each place holds")
        sys.exit(1)
    print("version, ROADMAP.md, README.md and the milestone documents agree")


def _normalize_rel_path(raw: str) -> str | None:
    """Normalize ``raw`` relative to :data:`PROJECT_ROOT`; ``None`` if outside the project."""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    candidate = Path(cleaned)
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(PROJECT_ROOT.resolve())
        except ValueError:
            return None
        rel_str = rel.as_posix()
        return "." if rel_str == "." else rel_str
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned == ".." or cleaned.startswith("../"):
        try:
            rel = (PROJECT_ROOT / cleaned).resolve().relative_to(PROJECT_ROOT.resolve())
        except ValueError:
            return None
        rel_str = rel.as_posix()
        return "." if rel_str == "." else rel_str
    return cleaned.lstrip("/")


def select_boundary_gates(changed_paths: Sequence[str] | None) -> tuple[tuple[str, ...], bool]:
    """Return ``(python_gate_files, run_web_boundaries)`` for ``changed_paths``.

    ``None`` fails closed and selects every boundary gate.  An explicit path list
    runs only the boundary gates affected by Python, systemd units/deploy,
    contracts/OpenAPI, or ``web/`` changes.  Paths outside :data:`PROJECT_ROOT`
    select nothing.
    """
    if changed_paths is None:
        return ALL_PYTHON_BOUNDARY_GATES, True

    py_selected: set[str] = set()
    run_web = False

    for raw in changed_paths:
        norm = _normalize_rel_path(raw)
        if norm is None:
            continue
        if not norm or norm == ".":
            return ALL_PYTHON_BOUNDARY_GATES, True

        if norm == "web" or norm.startswith("web/"):
            run_web = True
            if norm in {"web/src/lib/api/schema.d.ts", "web/src/lib/api/fleet-schema.d.ts"}:
                py_selected.update(CONTRACT_BOUNDARY_GATES)
            continue

        if (
            norm == "deploy"
            or norm.startswith("deploy/")
            or norm == "tests/unit/test_native_units.py"
        ):
            py_selected.update(UNIT_BOUNDARY_GATES)
            if norm.endswith((".py", ".pyi")):
                py_selected.add("tests/unit/test_gate_central.py")
            continue

        if (
            norm == "contracts"
            or norm.startswith("contracts/")
            or norm == "docs/api"
            or norm.startswith("docs/api/")
        ):
            py_selected.update(CONTRACT_BOUNDARY_GATES)
            continue

        if (
            norm.endswith((".py", ".pyi", ".sql"))
            or norm == "pyproject.toml"
            or norm.endswith("/pyproject.toml")
            or norm == "uv.lock"
            or norm in {"packages", "services", "central", "scripts", "tests"}
            or norm.startswith(("packages/", "services/", "central/", "scripts/", "tests/"))
        ):
            py_selected.update(PYTHON_BOUNDARY_GATES)
            if norm == "scripts/build_venv.py":
                py_selected.update(UNIT_BOUNDARY_GATES)

    ordered = tuple(gate for gate in ALL_PYTHON_BOUNDARY_GATES if gate in py_selected)
    return ordered, run_web


def _changed_paths_for_boundary_gates(targets: Sequence[str]) -> list[str] | None:
    """Resolve uncommitted and committed-since-merge-base paths for boundary gates."""
    non_empty = [t for t in targets if t.strip()]
    if non_empty:
        normalized = [_normalize_rel_path(t) for t in non_empty]
        if normalized != ["."]:
            return non_empty
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain=v1", "-uall", "-z"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if status.returncode != 0:
        return None
    paths: set[str] = set()
    tokens = status.stdout.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        if path:
            paths.add(path)
        if "R" in xy or "C" in xy:
            if idx < len(tokens) and tokens[idx]:
                paths.add(tokens[idx])
            idx += 1

    # Also include committed changes since the merge base with main so a clean tree
    # (pre-push) or a dirty doc file still reflects the branch's real changes.
    import tiers

    base = tiers.default_push_base(cwd=PROJECT_ROOT)
    if base:
        committed = tiers.changed_paths(base, "HEAD", cwd=PROJECT_ROOT)
        if committed is None:
            return None
        paths.update(committed)

    return sorted(paths) if paths else None


def _env_with_extra_tools() -> dict[str, str]:
    env = dict(os.environ)
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for directory in _EXTRA_TOOL_DIRS:
        if directory not in parts and Path(directory).is_dir():
            parts.append(directory)
    env["PATH"] = os.pathsep.join(parts)
    return env


def _web_boundary_cmd(env: dict[str, str]) -> list[str] | None:
    """Return the fast command for ``boundaries.test.ts``, or ``None`` if unavailable."""
    local_vitest = PROJECT_ROOT / "web" / "node_modules" / ".bin" / "vitest"
    if local_vitest.is_file() and os.access(local_vitest, os.X_OK):
        return [str(local_vitest), "run", WEB_BOUNDARY_TEST]
    pnpm = shutil.which("pnpm", path=env.get("PATH"))
    if pnpm and (PROJECT_ROOT / "web" / "node_modules").is_dir():
        return [pnpm, "exec", "vitest", "run", WEB_BOUNDARY_TEST]
    return None


def _ensure_web_boundary_cmd(env: dict[str, str]) -> list[str] | None:
    """Locate vitest for the web boundary test, installing from the offline store if needed."""
    cmd = _web_boundary_cmd(env)
    if cmd is not None:
        return cmd
    web_dir = PROJECT_ROOT / "web"
    if not (web_dir / "package.json").is_file() or (web_dir / "node_modules").is_dir():
        return None
    pnpm = shutil.which("pnpm", path=env.get("PATH"))
    if pnpm is None:
        return None
    install = subprocess.run(
        [pnpm, "install", "--frozen-lockfile", "--prefer-offline"],
        cwd=web_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if install.returncode != 0:
        return None
    return _web_boundary_cmd(env)


_UNSET_PATHS: tuple[str, ...] = ("<unset>",)


def check_boundary_gates(
    changed_paths: Sequence[str] | None = _UNSET_PATHS,
    *,
    targets: Sequence[str] = (".",),
) -> StageNote | None:
    """Run selected Python and web boundary gates early (concurrently when both apply)."""
    resolved_paths = (
        _changed_paths_for_boundary_gates(targets)
        if changed_paths is _UNSET_PATHS
        else changed_paths
    )
    py_gates, run_web = select_boundary_gates(resolved_paths)
    if not py_gates and not run_web:
        outside = [p for p in (resolved_paths or ()) if _normalize_rel_path(p) is None]
        if outside and len(outside) == len([p for p in (resolved_paths or ()) if p.strip()]):
            print(f"path(s) outside project root ({', '.join(outside)}) — skipping boundary gates")
            return StageNote("outside project root")
        print("no Python, unit, contract, or web/ changes — skipping boundary gates")
        return StageNote("no matching changes")

    # Resolve web tooling before spawning any subprocess so a missing web install
    # never leaves a piped pytest child unread or hides its output.
    web_env: dict[str, str] | None = None
    web_cmd: list[str] | None = None
    web_skipped_note: StageNote | None = None
    if run_web:
        if os.environ.get(WEB_GATE_VAR, "").strip().lower() == "skip":
            print(f"  ⚠️  {WEB_GATE_VAR}=skip: skipping web boundary gate.")
            web_skipped_note = StageNote(f"web skipped by {WEB_GATE_VAR}=skip")
        else:
            web_env = _env_with_extra_tools()
            web_cmd = _ensure_web_boundary_cmd(web_env)
            if web_cmd is None:
                print(
                    "  ❌ web/node_modules (vitest) not found: run 'pnpm --dir web install' "
                    f"or set {WEB_GATE_VAR}=skip."
                )
                sys.exit(1)

    procs: list[tuple[str, list[str], subprocess.Popen[str]]] = []

    if py_gates:
        py_env = {
            **os.environ,
            "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS") or "1",
            "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS") or "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        basetemp = PROJECT_ROOT / ".tmp" / "pt-gates"
        basetemp.parent.mkdir(parents=True, exist_ok=True)
        py_cmd = [
            *venv_tool_cmd("pytest", *py_gates),
            "-p",
            "no:cov",
            "-p",
            "no:cacheprovider",
            f"--basetemp={basetemp}",
            "-q",
        ]
        procs.append(
            (
                "Python boundary gates",
                py_cmd,
                subprocess.Popen(
                    py_cmd,
                    cwd=PROJECT_ROOT,
                    env=py_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
            )
        )

    if web_cmd is not None and web_env is not None:
        procs.append(
            (
                "Web boundary gate",
                web_cmd,
                subprocess.Popen(
                    web_cmd,
                    cwd=PROJECT_ROOT / "web",
                    env=web_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
            )
        )

    failed_code = 0
    for label, cmd, proc in procs:
        stdout, stderr = proc.communicate()
        if proc.returncode != 0:
            failed_code = failed_code or proc.returncode
            print(f"  ❌ {label} failed (exit {proc.returncode}): {' '.join(cmd)}")
            if stdout.strip():
                print(stdout, end="" if stdout.endswith("\n") else "\n")
            if stderr.strip():
                print(stderr, end="" if stderr.endswith("\n") else "\n")
        else:
            summary = next(
                (line.strip() for line in reversed(stdout.splitlines()) if line.strip()),
                "ok",
            )
            print(f"  {label}: {summary}")

    if failed_code != 0:
        sys.exit(failed_code)
    return web_skipped_note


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

    configure_podman_env()
    configure_blas_env()
    configure_test_tmpdir()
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
    """Run the fast quality gate (static checks plus selective boundary gates).

    Flags:
        --full    Include non-critical full static checks (Dep Audit and
                  Containerfile Lint) alongside Boundary Gates.
        --static  Backwards-compatible alias for the default mode.
        --verify  Replace Boundary Gates with full unit, Rust, and integration
                  tests (``just v``).

    Non-critical stages (Lock-File Check, Dep Audit, Containerfile Lint) may
    fail without aborting the pipeline.  Critical stages abort on failure.
    """
    ensure_initialized()

    is_static = "--static" in sys.argv
    is_full = "--full" in sys.argv
    is_verify = "--verify" in sys.argv
    if is_verify and (is_static or is_full):
        print("Error: --verify cannot be combined with --static or --full.", file=sys.stderr)
        sys.exit(2)

    flags = {"--verify", "--static", "--full"}
    targets: list[str] = [arg for arg in sys.argv[1:] if arg not in flags]
    if not targets:
        targets = ["."]

    all_stages: list[tuple[str, Callable[[], StageReturn]]] = [
        ("Lock-File Check", make_cmd_runner(["uv", "lock", "--check"])),
    ]
    if is_full:
        import ci as ci_module

        all_stages.append(("Dep Audit", ci_module._stage_dep_audit))
        all_stages.append(("Containerfile Lint", ci_module._stage_containerfile_lint))

    all_stages.extend(
        [
            ("Ruff Lint", make_cmd_runner(venv_tool_cmd("ruff", "check", *targets))),
            ("Type-ignore Syntax", check_type_ignores),
            ("Test Tiers", check_test_tiers),
            ("Release Consistency", check_release_consistency),
            (
                "Workflow Audit",
                make_cmd_runner(venv_tool_cmd("zizmor", "--offline", "--quiet", ".github/")),
            ),
            # What ty checks and by which rules lives in pyproject.toml ([tool.ty]).
            ("ty", make_cmd_runner(venv_tool_cmd("ty", "check", *targets))),
            ("Rust Static", check_rust_static),
        ]
    )

    if not is_verify:
        all_stages.append(("Boundary Gates", lambda: check_boundary_gates(targets=targets)))

    if is_verify:
        from test import cmd_integration

        all_stages.append(("Unit Tests", lambda: _run_pytest_stage(cmd_unit, "Unit Tests")))
        all_stages.append(("Rust Tests", run_rust_tests))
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
