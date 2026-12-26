"""Unit tests for scripts/check.py — the type-ignore scan, the tier check, empty stages.

ty skips a mypy-coded ``# type: ignore[...]`` without a word and reads a bare
one as silencing its whole line, so the gate refuses both in the folders
``[tool.ty.src]`` includes.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import check
import pytest
import tier_scan


def _project(tmp_path: Path, source: str) -> Path:
    """A project whose ty include holds one package module and one root file."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ty.src]\ninclude = ["conftest.py", "pkg"]\n', encoding="utf-8"
    )
    (tmp_path / "conftest.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(source, encoding="utf-8")
    return tmp_path


@pytest.mark.unit
class TestCheckTypeIgnores:
    """The Type-ignore Syntax stage."""

    @pytest.mark.parametrize(
        "comment", ["# type: ignore", "# type: ignore[assignment]", "#type:ignore[misc]"]
    )
    def test_refuses_a_type_ignore_comment(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        comment: str,
    ) -> None:
        """Bare or with mypy's codes, the comment fails the stage and is named."""
        monkeypatch.setattr(check, "PROJECT_ROOT", _project(tmp_path, f"x = 1  {comment}\n"))
        with pytest.raises(SystemExit, match="1"):
            check.check_type_ignores()
        assert f"pkg/mod.py:1: {comment}" in capsys.readouterr().out

    def test_passes_a_ty_ignore_and_a_quoted_type_ignore(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Only comments count, and ty's own suppression is the one to use."""
        source = 'x: int = "a"  # ty: ignore[invalid-assignment]\nhint = "# type: ignore"\n'
        monkeypatch.setattr(check, "PROJECT_ROOT", _project(tmp_path, source))
        check.check_type_ignores()
        assert "2 files without a type: ignore" in capsys.readouterr().out

    def test_fails_when_the_include_holds_no_python_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An include that matches nothing would pass vacuously."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.ty.src]\ninclude = ["missing"]\n', encoding="utf-8"
        )
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        with pytest.raises(SystemExit, match="1"):
            check.check_type_ignores()


def _tiered(tmp_path: Path, files: dict[str, str]) -> Path:
    """A project whose testpaths are ``tests`` and ``services``, holding ``files``."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests", "services"]\n', encoding="utf-8"
    )
    for relative, source in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return tmp_path


@pytest.mark.unit
class TestTestTiersOf:
    """The markers the parser finds, the way pytest applies them."""

    def test_module_class_base_and_function_markers_add_up(self) -> None:
        """``pytestmark`` of module and class, class decorators, bases, own decorators."""
        source = (
            "import pytest\n"
            "pytestmark = [pytest.mark.integration, pytest.mark.timeout(5)]\n"
            "@pytest.mark.system\n"
            "class Base:\n"
            "    pass\n"
            "class TestA(Base):\n"
            "    pytestmark = pytest.mark.smoke\n"
            "    @pytest.mark.e2e\n"
            "    async def test_one(self): ...\n"
            "@pytest.mark.unit()\n"
            "def test_two(): ...\n"
            "def helper_test(): ...\n"
            "class Helper:\n"
            "    def test_not_collected(self): ...\n"
        )
        found = {name: tiers for _, name, tiers in tier_scan.test_tiers_of(source)}
        assert found == {
            "TestA::test_one": {"integration", "system", "smoke", "e2e"},
            "test_two": {"integration", "unit"},
        }

    def test_other_markers_are_no_tiers(self) -> None:
        """``skipif``, ``parametrize`` and the like are not counted."""
        source = (
            "import pytest\n"
            "@pytest.mark.skipif(True, reason='x')\n"
            "@pytest.mark.parametrize('a', [1])\n"
            "def test_it(a): ...\n"
        )
        assert tier_scan.test_tiers_of(source) == [(4, "test_it", set())]


@pytest.mark.unit
class TestCheckTestTiers:
    """The Test Tiers stage."""

    def test_passes_one_tier_in_its_directory(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Root and service directories, the three system tiers side by side."""
        files = {
            "services/svc/tests/unit/test_a.py": (
                "import pytest\n@pytest.mark.unit\ndef test_a(): ...\n"
            ),
            "tests/integration/test_b.py": (
                "import pytest\npytestmark = pytest.mark.integration\ndef test_b(): ...\n"
            ),
            "tests/system/test_c.py": (
                "import pytest\n@pytest.mark.system\ndef test_c(): ...\n"
                "@pytest.mark.system_hw_manual\ndef test_d(): ...\n"
            ),
            "tests/system/test_dir/.venv/test_ignored.py": "def test_x(): ...\n",
        }
        assert tier_scan.scan(_tiered(tmp_path, files)) == 0
        assert "4 tests in 3 files" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("relative", "source", "message"),
        [
            (
                "services/svc/tests/integration/test_a.py",
                "import pytest\npytestmark = [pytest.mark.integration]\n"
                "@pytest.mark.system_hw_auto\ndef test_a(): ...\n",
                "test_a.py:4: test_a: 2 tier markers (integration, system_hw_auto)",
            ),
            (
                "tests/unit/test_a.py",
                "def test_a(): ...\n",
                "test_a.py:1: test_a: 0 tier markers (none)",
            ),
            (
                "services/svc/tests/unit/test_a.py",
                "import pytest\n@pytest.mark.integration\ndef test_a(): ...\n",
                "test_a: marked integration, its directory holds unit",
            ),
            (
                "tests/smoke/test_a.py",
                "import pytest\n@pytest.mark.system\ndef test_a(): ...\n",
                "test_a: marked system, its directory holds smoke",
            ),
            (
                "services/svc/tests/test_a.py",
                "import pytest\n@pytest.mark.unit\ndef test_a(): ...\n",
                "test_a: not in a tier directory",
            ),
        ],
    )
    def test_refuses_and_names_the_test(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        relative: str,
        source: str,
        message: str,
    ) -> None:
        """Two tiers, none, the wrong directory, no tier directory at all."""
        assert tier_scan.scan(_tiered(tmp_path, {relative: source})) == 1
        assert message in capsys.readouterr().out

    def test_fails_when_there_is_no_test_file(self, tmp_path: Path) -> None:
        """Testpaths without a test would pass vacuously."""
        assert tier_scan.scan(_tiered(tmp_path, {})) == 1

    def test_reads_the_projects_newest_syntax(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``except A, B:`` (PEP 758, Python 3.14), which the GitHub runner's 3.12 cannot parse."""
        source = (
            "import pytest\n@pytest.mark.unit\ndef test_a():\n"
            "    try:\n        pass\n    except ValueError, TypeError:\n        pass\n"
        )
        assert tier_scan.scan(_tiered(tmp_path, {"tests/unit/test_a.py": source})) == 0
        assert "1 tests in 1 files" in capsys.readouterr().out

    def test_names_a_file_that_does_not_parse(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With its path and line, not as ``<unknown>``."""
        source = "import pytest\n\n@pytest.mark.unit\ndef test_a(:\n    pass\n"
        assert tier_scan.scan(_tiered(tmp_path, {"tests/unit/test_a.py": source})) == 1
        out = capsys.readouterr().out
        assert "tests/unit/test_a.py:4: cannot be parsed" in out
        assert "<unknown>" not in out


def _executable(path: Path) -> Path:
    """Create a minimal executable file at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.unit
class TestTheStageRunsTheProjectsInterpreter:
    """``just`` starts check.py and ci.py with the system's python3; the scan must not run there."""

    def test_runs_the_scan_directly_from_venv_when_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Uses ``.venv/bin/python`` directly when present instead of wrapping in ``uv run``."""
        venv_python = _executable(tmp_path / ".venv" / "bin" / "python")
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("check.subprocess.run", return_value=done) as run:
            check.check_test_tiers()
        run.assert_called_once_with(
            [str(venv_python), "scripts/tier_scan.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    def test_falls_back_to_uv_run_when_venv_python_is_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``.venv/bin/python``, falls back to ``uv run python`` from the project root."""
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("check.subprocess.run", return_value=done) as run:
            check.check_test_tiers()
        run.assert_called_once_with(
            ["uv", "run", "python", "scripts/tier_scan.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert (Path(__file__).resolve().parents[2] / check.TIER_SCAN).is_file()

    def test_a_finding_fails_the_stage_and_prints_output(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The scan's exit code is the stage's and its captured output is printed."""
        done = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="tests/unit/bad.py:1: 0 tier markers\n", stderr=""
        )
        with (
            patch("check.subprocess.run", return_value=done),
            pytest.raises(SystemExit, match="1"),
        ):
            check.check_test_tiers()
        out = capsys.readouterr().out
        assert "tests/unit/bad.py:1: 0 tier markers" in out

    def test_check_does_not_parse_python_itself(self) -> None:
        """No ``ast`` in check.py: whatever it parses in-process, 3.12 parses too."""
        assert "import ast" not in (check.PROJECT_ROOT / "scripts" / "check.py").read_text(
            encoding="utf-8"
        )


@pytest.mark.unit
class TestExitOnPytestFailure:
    """A test stage fails on pytest's failure and on an empty collection."""

    def test_passes_zero(self) -> None:
        """Exit 0 leaves the stage running."""
        check.exit_on_pytest_failure(0, "Unit Tests")

    @pytest.mark.parametrize("code", [1, 2, check.PYTEST_NO_TESTS_COLLECTED])
    def test_fails_every_other_code(self, code: int, capsys: pytest.CaptureFixture[str]) -> None:
        """Exit 5, no test collected, is a failure and says so."""
        with pytest.raises(SystemExit) as ended:
            check.exit_on_pytest_failure(code, "E2E Tests")
        assert ended.value.code == code
        empty = "E2E Tests: no test collected" in capsys.readouterr().out
        assert empty is (code == check.PYTEST_NO_TESTS_COLLECTED)


_ROADMAP = """# Roadmap

> **Status:** v0.2.0 — Two ✅ · in progress: v0.3.0 — Three

## Milestone Roadmap

| Version    | Milestone | Status         |
| ---------- | --------- | -------------- |
| **v0.1.0** | One       | ✅ Done        |
| **v0.2.0** | Two       | ✅ Current     |
| v0.3.0     | Three     | 🔨 In Progress |
| *(next free)* | Fleet Stage 1 — side work | 🧩 Begun |
| v0.4.0     | Four      | 🔨 In Progress |

## Detailed Implementation Plans

- **[Milestone v0.1.0](https://x/docs/development/milestones/milestone_0_1_0.md)** — one
- **[Milestone v0.2.0](https://x/docs/development/milestones/milestone_0_2_0.md)** — two
- **[Milestone Fleet Stage 1](https://x/docs/development/milestones/milestone_fleet.md)** — f

## See Also
"""
_DOCUMENTS = {
    "milestone_0_1_0.md": "✅ Done",
    "milestone_0_2_0.md": "✅ Released as v0.2.0 (candidate; the final tag follows)",
    "milestone_fleet.md": "🧩 Begun — phases 1 to 5",
}


def _release(tmp_path: Path, version: str = "0.2.0") -> Path:
    """A project whose version, ROADMAP.md, README.md and milestones agree but for ``version``."""
    files = {
        "packages/core/src/silvasonic/core/__init__.py": f'__version__ = "{version}"\n',
        "pyproject.toml": '[project]\nname = "silvasonic"\nversion = "0.2.0"\n',
        "uv.lock": '[[package]]\nname = "other"\nversion = "9"\n\n'
        '[[package]]\nname = "silvasonic"\nversion = "0.2.0"\n',
        "README.md": "# S\n\n> **Status:** v0.2.0 — Two ✅\n",
        "ROADMAP.md": _ROADMAP,
        **{
            f"docs/development/milestones/{name}": f"# M\n\n> **Status:** {status}\n"
            for name, status in _DOCUMENTS.items()
        },
    }
    for relative, text in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.unit
class TestReleaseConsistency:
    """The stage Release Consistency, R1 to R4."""

    def test_an_agreeing_project_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two In Progress rows are allowed; the candidate's document is worded freely."""
        monkeypatch.setattr(check, "PROJECT_ROOT", _release(tmp_path))
        check.check_release_consistency()
        assert "agree" in capsys.readouterr().out

    def test_r1_a_version_that_differs(self, tmp_path: Path) -> None:
        """The core package says one version, pyproject.toml and uv.lock another."""
        found = check.release_findings(_release(tmp_path, version="0.3.0"))
        assert len(found) == 1
        assert found[0].startswith("R1: the version differs")

    def test_r2_a_status_line_that_names_another_version(self, tmp_path: Path) -> None:
        """ROADMAP.md's status line still names the previous release."""
        root = _release(tmp_path)
        roadmap = root / "ROADMAP.md"
        roadmap.write_text(roadmap.read_text().replace("**Status:** v0.2.0", "**Status:** v0.1.0"))
        assert check.release_findings(root) == [
            "R2: ROADMAP.md's status line names v0.1.0, the version is 0.2.0"
        ]

    @pytest.mark.parametrize(
        ("old", "new", "finding"),
        [
            ("| ✅ Current     |", "| 🔨 In Progress |", "R3: the milestone table has 0 rows"),
            ("| ✅ Done        |", "| 🔨 In Progress |", "R3: v0.1.0 comes before the current one"),
            ("| Four      | 🔨 In Progress |", "| Four | ✅ Done |", "R3: v0.4.0 comes after"),
        ],
    )
    def test_r3_the_table(self, tmp_path: Path, old: str, new: str, finding: str) -> None:
        """One Current row, Done before it, neither Done nor Current after it."""
        root = _release(tmp_path)
        roadmap = root / "ROADMAP.md"
        text = roadmap.read_text()
        assert old in text
        roadmap.write_text(text.replace(old, new, 1))
        assert any(line.startswith(finding) for line in check.release_findings(root))

    def test_r4_a_document_whose_status_is_not_its_rows(self, tmp_path: Path) -> None:
        """The fleet's document says In Progress, its row Begun; matched by its name."""
        root = _release(tmp_path)
        (root / "docs/development/milestones/milestone_fleet.md").write_text(
            "> **Status:** 🚧 In progress\n"
        )
        assert check.release_findings(root) == [
            "R4: docs/development/milestones/milestone_fleet.md says 🚧, "
            "its row (next free) '🧩 Begun'"
        ]

    def test_r4_a_linked_document_that_is_missing(self, tmp_path: Path) -> None:
        """A plan link that leads nowhere."""
        root = _release(tmp_path)
        (root / "docs/development/milestones/milestone_0_1_0.md").unlink()
        assert check.release_findings(root) == [
            "R4: docs/development/milestones/milestone_0_1_0.md does not exist"
        ]

    def test_the_stage_fails_on_a_finding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A finding fails the stage."""
        monkeypatch.setattr(check, "PROJECT_ROOT", _release(tmp_path, version="0.3.0"))
        with pytest.raises(SystemExit, match="1"):
            check.check_release_consistency()


@pytest.mark.unit
class TestWorkflowAuditStage:
    """The Workflow Audit stage runs zizmor offline over ``.github/``."""

    def test_included_in_static_stages_with_venv_tools(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--static`` invokes ``.venv/bin/{ruff,zizmor,ty}`` directly when present."""
        venv_bin = tmp_path / ".venv" / "bin"
        ruff_bin = _executable(venv_bin / "ruff")
        zizmor_bin = _executable(venv_bin / "zizmor")
        ty_bin = _executable(venv_bin / "ty")
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)

        captured: dict[str, object] = {}

        def fake_pipeline(
            all_stages: list[tuple[str, object]],
            *,
            always_run_stages: set[str],
            **_kwargs: object,
        ) -> bool:
            captured["stages"] = dict(all_stages)
            captured["always_run"] = always_run_stages
            return True

        monkeypatch.setattr(check.sys, "argv", ["scripts/check.py", "--static"])
        with (
            patch.object(check, "ensure_initialized"),
            patch.object(check, "run_pipeline", side_effect=fake_pipeline),
        ):
            check.main()

        stages = captured["stages"]
        assert isinstance(stages, dict)
        assert "Workflow Audit" in stages
        assert "Workflow Audit" in check.ALWAYS_RUN_STAGES

        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        for stage_name, expected_cmd in (
            ("Ruff Lint", [str(ruff_bin), "check", "."]),
            ("Workflow Audit", [str(zizmor_bin), "--offline", "--quiet", ".github/"]),
            ("ty", [str(ty_bin), "check", "."]),
        ):
            with patch("check.subprocess.run", return_value=done) as run:
                stages[stage_name]()
            run.assert_called_once_with(
                expected_cmd,
                cwd=tmp_path,
                capture_output=True,
                text=True,
            )

    def test_falls_back_to_uv_run_when_venv_tools_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``.venv/bin/``, static stages fall back to ``uv run``."""
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        captured: dict[str, object] = {}

        def fake_pipeline(
            all_stages: list[tuple[str, object]],
            **_kwargs: object,
        ) -> bool:
            captured["stages"] = dict(all_stages)
            return True

        monkeypatch.setattr(check.sys, "argv", ["scripts/check.py", "--static"])
        with (
            patch.object(check, "ensure_initialized"),
            patch.object(check, "run_pipeline", side_effect=fake_pipeline),
        ):
            check.main()

        stages = captured["stages"]
        assert isinstance(stages, dict)
        done = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        for stage_name, expected_cmd in (
            ("Ruff Lint", ["uv", "run", "ruff", "check", "."]),
            ("Workflow Audit", ["uv", "run", "zizmor", "--offline", "--quiet", ".github/"]),
            ("ty", ["uv", "run", "ty", "check", "."]),
        ):
            with patch("check.subprocess.run", return_value=done) as run:
                stages[stage_name]()
            run.assert_called_once_with(
                expected_cmd,
                cwd=tmp_path,
                capture_output=True,
                text=True,
            )


@pytest.mark.unit
class TestValidationCommandFailureOutput:
    """Every failing validation stage prints its command, exit code and captured output."""

    def test_prints_captured_stdout_and_stderr_on_failure(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        done = subprocess.CompletedProcess(
            args=["ruff", "check", "."],
            returncode=1,
            stdout="scripts/foo.py:10: F401 unused import\n",
            stderr="warning: config notice\n",
        )
        runner = check.make_cmd_runner(["ruff", "check", "."])
        with (
            patch("check.subprocess.run", return_value=done),
            pytest.raises(SystemExit) as ended,
        ):
            runner()

        assert ended.value.code == 1
        out = capsys.readouterr().out
        assert "ruff check ." in out
        assert "exit 1" in out
        assert "scripts/foo.py:10: F401 unused import" in out
        assert "warning: config notice" in out

    def test_prints_explicit_notice_when_failing_command_produces_no_output(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        done = subprocess.CompletedProcess(
            args=["zizmor", "--offline"], returncode=2, stdout="", stderr="   \n"
        )
        runner = check.make_cmd_runner(["zizmor", "--offline"])
        with (
            patch("check.subprocess.run", return_value=done),
            pytest.raises(SystemExit) as ended,
        ):
            runner()

        assert ended.value.code == 2
        out = capsys.readouterr().out
        assert "zizmor --offline" in out
        assert "exit 2" in out
        assert "no output" in out.lower()


@pytest.mark.unit
class TestRootConftestSlimming:
    """Root conftest avoids container imports and event loops on unit runs."""

    def test_importing_root_conftest_does_not_import_container_libraries(self) -> None:
        root = Path(__file__).resolve().parents[2]
        probe = (
            f"import sys; sys.path.insert(0, {str(root)!r}); "
            "import conftest; "
            "forbidden = ('silvasonic.test_utils.containers', 'testcontainers', "
            "'docker', 'redis'); "
            "loaded = [m for m in forbidden if any("
            "k == m or k.startswith(m + '.') for k in sys.modules)]; "
            "print(','.join(loaded))"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            env=dict(os.environ),
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == ""

    def test_sync_unit_test_does_not_spin_up_asyncio_event_loop(
        self, request: pytest.FixtureRequest
    ) -> None:
        root = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root))
        try:
            import conftest as root_conftest
        finally:
            sys.path.remove(str(root))

        fn = inspect.unwrap(root_conftest._close_default_database_engine)
        assert not inspect.iscoroutinefunction(fn)
        assert not inspect.isasyncgenfunction(fn)
        assert "_function_scoped_runner" not in request.fixturenames

        # Unit item skips async DB disposal; integration item requests it.
        unit_req = MagicMock()
        unit_req.node.get_closest_marker.return_value = None
        fn(unit_req)
        unit_req.getfixturevalue.assert_not_called()

        int_req = MagicMock()
        int_req.node.get_closest_marker.return_value = object()
        fn(int_req)
        int_req.getfixturevalue.assert_called_once_with("_dispose_default_database_engine_async")

    def test_root_conftest_has_no_report_header_subprocess_hook(self) -> None:
        root = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root))
        try:
            import conftest as root_conftest
        finally:
            sys.path.remove(str(root))

        assert not hasattr(root_conftest, "pytest_report_header")

    @pytest.mark.parametrize(
        ("fixture_name", "args"),
        [
            ("shared_network", ()),
            ("station_db", (MagicMock(),)),
            ("redis_container", (object(),)),
        ],
    )
    def test_container_fixtures_delegate_to_test_utils(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fixture_name: str,
        args: tuple[object, ...],
    ) -> None:
        """Root conftest container fixtures delegate lazily to silvasonic.test_utils.containers."""
        root = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root))
        try:
            import conftest as root_conftest
        finally:
            sys.path.remove(str(root))

        sentinel = object()
        events: list[tuple[str, tuple[object, ...]]] = []

        @pytest.fixture(scope="session")
        def fake_fixture(*received: object) -> Any:
            events.append(("enter", received))
            try:
                yield sentinel
            finally:
                events.append(("exit", received))

        fake_containers = SimpleNamespace(**{fixture_name: fake_fixture})
        monkeypatch.setitem(sys.modules, "silvasonic.test_utils.containers", fake_containers)

        wrapper = inspect.unwrap(getattr(root_conftest, fixture_name))
        gen = wrapper(*args)
        assert next(gen) is sentinel
        with pytest.raises(StopIteration):
            next(gen)
        assert events == [("enter", args), ("exit", args)]


@pytest.mark.unit
class TestBoundaryGatesStage:
    """R6: boundary gates run early in ``just check`` and are not duplicated in ``just ci``."""

    def test_check_static_includes_boundary_gates_while_verify_and_ci_do_not(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``just check`` runs Boundary Gates; ``--verify`` and ``just ci`` skip duplicates."""
        import ci as ci_module

        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        static_stages: dict[str, object] = {}
        verify_stages: dict[str, object] = {}

        def capture(bucket: dict[str, object]) -> Any:
            def fake_pipeline(all_stages: list[tuple[str, object]], **_kwargs: object) -> bool:
                bucket.update(dict(all_stages))
                return True

            return fake_pipeline

        monkeypatch.setattr(check.sys, "argv", ["scripts/check.py", "--static"])
        with (
            patch.object(check, "ensure_initialized"),
            patch.object(check, "run_pipeline", side_effect=capture(static_stages)),
        ):
            check.main()

        monkeypatch.setattr(check.sys, "argv", ["scripts/check.py", "--verify"])
        with (
            patch.object(check, "ensure_initialized"),
            patch.object(check, "run_pipeline", side_effect=capture(verify_stages)),
        ):
            check.main()

        assert "Boundary Gates" in static_stages
        assert "Boundary Gates" in check.ALWAYS_RUN_STAGES
        assert "Boundary Gates" not in verify_stages
        assert "Boundary Gates" not in ci_module.ALWAYS_RUN_STAGES
        assert "Boundary Gates" not in ci_module._PUSH_GATE_STAGES
        ci_source = (Path(__file__).resolve().parents[2] / "scripts" / "ci.py").read_text(
            encoding="utf-8"
        )
        assert '"Boundary Gates"' not in ci_source

    def test_select_boundary_gates_narrows_by_changed_paths_and_fails_closed(self) -> None:
        """Selects only matching boundary gates for Python, units, contracts, or web/ changes."""
        select = check.select_boundary_gates

        py_docs, web_docs = select(["README.md", "docs/adr/0001-something.md"])
        assert py_docs == ()
        assert web_docs is False

        py_only, web_py = select(["services/api/src/silvasonic/api/app.py"])
        assert "tests/unit/test_gate_imports.py" in py_only
        assert "tests/unit/test_gate_table_writers.py" in py_only
        assert "tests/unit/test_gate_orm_ddl.py" in py_only
        assert "tests/unit/test_gate_central.py" in py_only
        assert "tests/unit/test_gate_paths.py" in py_only
        assert "tests/unit/test_contracts.py" in py_only
        assert "packages/core/tests/unit/test_api_contract_models.py" in py_only
        assert web_py is False

        py_unit, web_unit = select(["deploy/native/stage2/systemd/silvasonic-api.service"])
        assert "tests/unit/test_native_units.py" in py_unit
        assert "tests/unit/test_gate_central.py" in py_unit
        assert web_unit is False

        py_contract, web_contract = select(["contracts/recorder-config/schema.json"])
        assert "tests/unit/test_contracts.py" in py_contract
        assert "packages/core/tests/unit/test_api_contract_models.py" in py_contract
        assert web_contract is False

        py_openapi, web_openapi = select(["docs/api/openapi.yaml"])
        assert "tests/unit/test_contracts.py" in py_openapi
        assert "packages/core/tests/unit/test_api_contract_models.py" in py_openapi
        assert web_openapi is False

        py_web, web_web = select(["web/src/lib/fleet/StationCard.svelte"])
        assert py_web == ()
        assert web_web is True

        py_all, web_all = select(None)
        assert "tests/unit/test_gate_imports.py" in py_all
        assert "tests/unit/test_native_units.py" in py_all
        assert "tests/unit/test_contracts.py" in py_all
        assert web_all is True

    def test_check_boundary_gates_skips_docs_only_without_spawning_subprocesses(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("check.subprocess.Popen") as popen:
            note = check.check_boundary_gates(changed_paths=["README.md"])
        popen.assert_not_called()
        assert note is not None
        assert "skipping boundary gates" in capsys.readouterr().out

    def test_check_boundary_gates_runs_python_and_web_and_fails_on_red(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest_bin = _executable(tmp_path / ".venv" / "bin" / "pytest")
        vitest_bin = _executable(tmp_path / "web" / "node_modules" / ".bin" / "vitest")
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv(check.WEB_GATE_VAR, raising=False)

        spawned: list[list[str]] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> MagicMock:
            spawned.append(cmd)
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate.return_value = ("ok\n", "")
            return proc

        with patch("check.subprocess.Popen", side_effect=fake_popen):
            note = check.check_boundary_gates(changed_paths=None)

        assert note is None
        assert len(spawned) == 2
        assert spawned[0][0] == str(pytest_bin)
        assert spawned[1] == [str(vitest_bin), "run", check.WEB_BOUNDARY_TEST]

        def failing_popen(cmd: list[str], **_kwargs: object) -> MagicMock:
            proc = MagicMock()
            proc.returncode = 1 if cmd[0] == str(vitest_bin) else 0
            proc.communicate.return_value = ("failed\n", "")
            return proc

        with (
            patch("check.subprocess.Popen", side_effect=failing_popen),
            pytest.raises(SystemExit, match="1"),
        ):
            check.check_boundary_gates(changed_paths=None)

    def test_check_boundary_gates_creates_tmp_parent_before_spawning_pytest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 1: .tmp/ parent directory must exist before pytest --basetemp runs."""
        _executable(tmp_path / ".venv" / "bin" / "pytest")
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        assert not (tmp_path / ".tmp").exists()

        saw_tmp_dir = False

        def fake_popen(_cmd: list[str], **_kwargs: object) -> MagicMock:
            nonlocal saw_tmp_dir
            saw_tmp_dir = (tmp_path / ".tmp").is_dir()
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate.return_value = ("ok\n", "")
            return proc

        with patch("check.subprocess.Popen", side_effect=fake_popen):
            check.check_boundary_gates(changed_paths=["services/api/src/silvasonic/api/app.py"])

        assert saw_tmp_dir is True

    def test_clean_tree_with_only_python_committed_does_not_require_web_node_modules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 2: clean tree with only Python committed vs merge base skips web gate."""
        pytest_bin = _executable(tmp_path / ".venv" / "bin" / "pytest")
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv(check.WEB_GATE_VAR, raising=False)

        clean_status = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        spawned: list[list[str]] = []

        def fake_popen(cmd: list[str], **_kwargs: object) -> MagicMock:
            spawned.append(cmd)
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate.return_value = ("ok\n", "")
            return proc

        with (
            patch("check.subprocess.run", return_value=clean_status),
            patch("tiers.default_push_base", return_value="1" * 40),
            patch(
                "tiers.changed_paths",
                return_value=("services/api/src/silvasonic/api/app.py",),
            ),
            patch("check.subprocess.Popen", side_effect=fake_popen),
        ):
            check.check_boundary_gates(targets=(".",))

        assert len(spawned) == 1
        assert spawned[0][0] == str(pytest_bin)

    def test_missing_web_node_modules_fails_before_spawning_pytest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 10: resolve web runner before starting pytest so pipes cannot hang or drop."""
        _executable(tmp_path / ".venv" / "bin" / "pytest")
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        monkeypatch.delenv(check.WEB_GATE_VAR, raising=False)

        with (
            patch("check._web_boundary_cmd", return_value=None),
            patch("check.subprocess.Popen") as popen,
            pytest.raises(SystemExit, match="1"),
        ):
            check.check_boundary_gates(changed_paths=None)

        popen.assert_not_called()

    def test_dirty_readme_still_includes_committed_branch_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 11: a dirty README.md must not hide committed Python changes from the gate."""
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        dirty_readme = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=" M README.md\n", stderr=""
        )
        with (
            patch("check.subprocess.run", return_value=dirty_readme),
            patch("tiers.default_push_base", return_value="1" * 40),
            patch(
                "tiers.changed_paths",
                return_value=("services/api/src/silvasonic/api/app.py",),
            ),
        ):
            resolved = check._changed_paths_for_boundary_gates((".",))

        assert resolved is not None
        assert "README.md" in resolved
        assert "services/api/src/silvasonic/api/app.py" in resolved

    def test_r3_finding8_absolute_paths_inside_and_outside_project_root(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Review r3 F8: absolute paths inside PROJECT_ROOT match; outside select nothing."""
        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)

        inside_py = str(tmp_path / "services" / "api")
        py_gates, run_web = check.select_boundary_gates([inside_py])
        assert "tests/unit/test_gate_imports.py" in py_gates
        assert run_web is False

        inside_web = str(tmp_path / "web" / "src" / "lib" / "fleet" / "StationCard.svelte")
        py_web, run_web_only = check.select_boundary_gates([inside_web])
        assert py_web == ()
        assert run_web_only is True

        outside = str(tmp_path.parent / "other_project" / "services" / "api" / "app.py")
        py_out, web_out = check.select_boundary_gates([outside])
        assert py_out == ()
        assert web_out is False

        with patch("check.subprocess.Popen") as popen:
            note = check.check_boundary_gates(targets=(outside,))
        popen.assert_not_called()
        assert note is not None
        out = capsys.readouterr().out.lower()
        assert "outside" in out

    def test_r4_finding6_quoted_non_ascii_and_spaced_git_status_path_selects_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Review r4 F6: git status -z handles spaces and non-ASCII paths without quoting."""
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        spaced_py = tmp_path / "services" / "api" / "src" / "silvasonic" / "api" / "ä file.py"
        spaced_py.parent.mkdir(parents=True)
        spaced_py.write_text("x = 1\n", encoding="utf-8")

        monkeypatch.setattr(check, "PROJECT_ROOT", tmp_path)
        with patch("tiers.default_push_base", return_value=None):
            resolved = check._changed_paths_for_boundary_gates((".",))

        assert resolved is not None
        assert "services/api/src/silvasonic/api/ä file.py" in resolved, resolved
        py_gates, run_web = check.select_boundary_gates(resolved)
        assert "tests/unit/test_gate_imports.py" in py_gates
        assert run_web is False
