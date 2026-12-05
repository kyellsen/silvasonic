"""Unit tests for scripts/memory_cap.py: each test stage runs in a capped scope."""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from memory_cap import (
    DEFAULT_MEMORY_MAX,
    DEFAULT_RUNTIME_MAX_S,
    MEMORY_MAX_VAR,
    RUNTIME_MAX_VAR,
    cap_available,
    run_capped,
    scope_prefix,
    unit_name,
)


@pytest.fixture(autouse=True)
def _fresh_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test probes anew, outside CI, with the default caps."""
    for var in ("CI", "GITHUB_ACTIONS", MEMORY_MAX_VAR, RUNTIME_MAX_VAR):
        monkeypatch.delenv(var, raising=False)
    cap_available.cache_clear()
    yield
    cap_available.cache_clear()


def _done(returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


@pytest.mark.unit
class TestCapAvailable:
    """The cap applies where a user manager makes scopes, and never on CI."""

    def test_available_when_the_probe_scope_runs(self) -> None:
        with (
            patch("memory_cap.shutil.which", return_value="/usr/bin/x"),
            patch("memory_cap.subprocess.run", return_value=_done(0)) as run,
        ):
            assert cap_available() is True
        assert run.call_args.args[0][:3] == ["systemd-run", "--user", "--scope"]

    @pytest.mark.parametrize("var", ["CI", "GITHUB_ACTIONS"])
    def test_never_on_ci(self, monkeypatch: pytest.MonkeyPatch, var: str) -> None:
        """The runner limits the job itself."""
        monkeypatch.setenv(var, "true")
        with patch("memory_cap.subprocess.run") as run:
            assert cap_available() is False
        run.assert_not_called()

    def test_not_without_systemd_run(self) -> None:
        with patch("memory_cap.shutil.which", return_value=None):
            assert cap_available() is False

    def test_not_without_a_user_bus(self) -> None:
        """No user manager: the probe fails and stages run uncapped."""
        with (
            patch("memory_cap.shutil.which", return_value="/usr/bin/x"),
            patch("memory_cap.subprocess.run", return_value=_done(1)),
        ):
            assert cap_available() is False

    def test_not_when_the_probe_hangs(self) -> None:
        with (
            patch("memory_cap.shutil.which", return_value="/usr/bin/x"),
            patch(
                "memory_cap.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="systemd-run", timeout=10),
            ),
        ):
            assert cap_available() is False


@pytest.mark.unit
class TestScope:
    """The scope's name and limits."""

    def test_default_limits(self) -> None:
        prefix = scope_prefix("u")
        assert f"MemoryMax={DEFAULT_MEMORY_MAX}" in prefix
        assert "MemorySwapMax=0" in prefix
        assert f"RuntimeMaxSec={DEFAULT_RUNTIME_MAX_S}" in prefix
        assert "--unit=u" in prefix
        assert prefix[-1] == "--"

    def test_limits_come_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(MEMORY_MAX_VAR, "12G")
        monkeypatch.setenv(RUNTIME_MAX_VAR, "600")
        prefix = scope_prefix("u")
        assert "MemoryMax=12G" in prefix
        assert "RuntimeMaxSec=600" in prefix

    def test_unit_name_is_per_process_and_stage(self) -> None:
        assert unit_name("Integration Tests", pid=42) == "silvasonic-test-42-integration-tests"
        assert unit_name("unit", pid=42) != unit_name("system", pid=42)


@pytest.mark.unit
class TestRunCapped:
    """The command runs in its scope, and the scope is stopped afterwards."""

    def test_uncapped_runs_the_command_unchanged(self, tmp_path: Path) -> None:
        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.run", return_value=_done(0)) as run,
        ):
            run_capped(["pytest", "-m", "unit"], stage="Unit Tests", cwd=tmp_path)
        assert run.call_args.args[0] == ["pytest", "-m", "unit"]

    def test_capped_prefixes_the_scope_and_stops_it(self, tmp_path: Path) -> None:
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.run", return_value=_done(0)) as run,
        ):
            result = run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert result.returncode == 0
        command, stop = (c.args[0] for c in run.call_args_list)
        unit = unit_name("Unit Tests")
        assert command[: command.index("--")] == scope_prefix(unit)[:-1]
        assert command[-1] == "pytest"
        assert stop == ["systemctl", "--user", "stop", f"{unit}.scope"]

    def test_scope_is_stopped_when_the_run_is_interrupted(self, tmp_path: Path) -> None:
        """Ctrl-C in the script must not leave workers in the scope."""
        stop = MagicMock(return_value=_done(0))

        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            if cmd[0] == "systemctl":
                return stop(cmd)
            raise KeyboardInterrupt

        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.run", side_effect=run),
            pytest.raises(KeyboardInterrupt),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        stop.assert_called_once()

    @pytest.mark.parametrize(("returncode", "words"), [(-9, "memory cap"), (-15, "runtime cap")])
    def test_a_stopped_stage_says_why(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        returncode: int,
        words: str,
    ) -> None:
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.run", return_value=_done(returncode)),
        ):
            result = run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert result.returncode == returncode
        assert words in capsys.readouterr().out


_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

#: The functions that start a pytest stage, per script.
_PYTEST_RUNNERS = {
    "test.py": {"_pytest"},
    "check.py": {"_run_pytest_stage"},  # the Git hooks: just check, just v
    "ci.py": {"_run_pytest_stage", "_stage_e2e_tests"},
}


def _calls(function: ast.FunctionDef) -> set[str]:
    """Dotted names of what the function calls, e.g. ``subprocess.run``."""
    return {ast.unparse(node.func) for node in ast.walk(function) if isinstance(node, ast.Call)}


@pytest.mark.unit
@pytest.mark.parametrize("script", sorted(_PYTEST_RUNNERS))
def test_every_pytest_stage_goes_through_the_cap(script: str) -> None:
    """test.py, check.py and ci.py start pytest only through run_capped."""
    path = _SCRIPTS / script
    functions = {
        node.name: node
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef)
    }
    for name in _PYTEST_RUNNERS[script]:
        calls = _calls(functions[name])
        assert "run_capped" in calls, f"{script}:{name} does not cap its stage"
        assert "subprocess.run" not in calls, f"{script}:{name} still runs pytest uncapped"
