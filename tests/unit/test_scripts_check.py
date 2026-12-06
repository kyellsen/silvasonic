"""Unit tests for scripts/check.py — the type-ignore scan, the tier check, empty stages.

ty skips a mypy-coded ``# type: ignore[...]`` without a word and reads a bare
one as silencing its whole line, so the gate refuses both in the folders
``[tool.ty.src]`` includes.
"""

from __future__ import annotations

from pathlib import Path

import check
import pytest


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
        found = {name: tiers for _, name, tiers in check.test_tiers_of(source)}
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
        assert check.test_tiers_of(source) == [(4, "test_it", set())]


@pytest.mark.unit
class TestCheckTestTiers:
    """The Test Tiers stage."""

    def test_passes_one_tier_in_its_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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
        monkeypatch.setattr(check, "PROJECT_ROOT", _tiered(tmp_path, files))
        check.check_test_tiers()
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
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        relative: str,
        source: str,
        message: str,
    ) -> None:
        """Two tiers, none, the wrong directory, no tier directory at all."""
        monkeypatch.setattr(check, "PROJECT_ROOT", _tiered(tmp_path, {relative: source}))
        with pytest.raises(SystemExit, match="1"):
            check.check_test_tiers()
        assert message in capsys.readouterr().out

    def test_fails_when_there_is_no_test_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Testpaths without a test would pass vacuously."""
        monkeypatch.setattr(check, "PROJECT_ROOT", _tiered(tmp_path, {}))
        with pytest.raises(SystemExit, match="1"):
            check.check_test_tiers()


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
