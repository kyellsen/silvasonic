"""Unit tests for scripts/check.py — the type-ignore scan, the tier check, empty stages.

ty skips a mypy-coded ``# type: ignore[...]`` without a word and reads a bare
one as silencing its whole line, so the gate refuses both in the folders
``[tool.ty.src]`` includes.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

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


@pytest.mark.unit
class TestTheStageRunsTheProjectsInterpreter:
    """``just`` starts check.py and ci.py with the system's python3; the scan must not run there."""

    def test_runs_the_scan_with_uv_from_the_project_root(self) -> None:
        """The project's interpreter (.python-version), as for ruff and ty."""
        done = subprocess.CompletedProcess(args=[], returncode=0)
        with patch("check.subprocess.run", return_value=done) as run:
            check.check_test_tiers()
        run.assert_called_once_with(
            ["uv", "run", "python", "scripts/tier_scan.py"], cwd=check.PROJECT_ROOT
        )
        assert (check.PROJECT_ROOT / check.TIER_SCAN).is_file()

    def test_a_finding_fails_the_stage(self) -> None:
        """The scan's exit code is the stage's."""
        done = subprocess.CompletedProcess(args=[], returncode=1)
        with (
            patch("check.subprocess.run", return_value=done),
            pytest.raises(SystemExit, match="1"),
        ):
            check.check_test_tiers()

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

    def test_included_in_static_stages(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``--static`` includes Workflow Audit and runs zizmor offline."""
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

        done = subprocess.CompletedProcess(args=[], returncode=0)
        with patch("check.subprocess.run", return_value=done) as run:
            stages["Workflow Audit"]()
        run.assert_called_once_with(
            ["uv", "run", "zizmor", "--offline", "--quiet", ".github/"],
            cwd=check.PROJECT_ROOT,
        )
