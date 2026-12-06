"""Unit tests for scripts/memory_cap.py: each test stage runs in a capped scope."""

from __future__ import annotations

import ast
import signal
import subprocess
import sys
import textwrap
import time
import uuid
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

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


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


def _popen(returncode: int = 0, pid: int = 4242) -> MagicMock:
    proc = MagicMock()
    proc.pid = pid
    proc.wait.return_value = returncode
    return proc


@pytest.mark.unit
class TestRunCapped:
    """The command runs in its scope or group, and all of it ends with the stage."""

    def test_uncapped_leads_its_own_group_and_ends_it(self, tmp_path: Path) -> None:
        """Without systemd the stage's process group is ended after the stage."""
        proc = _popen(0)
        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.Popen", return_value=proc) as popen,
            patch("memory_cap.end_process_group") as end,
        ):
            run_capped(["pytest", "-m", "unit"], stage="Unit Tests", cwd=tmp_path)
        assert popen.call_args.args[0] == ["pytest", "-m", "unit"]
        assert popen.call_args.kwargs["start_new_session"] is True
        end.assert_called_once()
        assert end.call_args.args[0] == 4242

    def test_capped_prefixes_the_scope_and_stops_it(self, tmp_path: Path) -> None:
        proc = _popen(0)
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=proc) as popen,
            patch("memory_cap.subprocess.run", return_value=_done(0)) as run,
        ):
            result = run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert result.returncode == 0
        unit = unit_name("Unit Tests")
        command = popen.call_args.args[0]
        assert command == [*scope_prefix(unit), "pytest"]
        # In the scope the stage keeps the terminal's group and gets Ctrl-C itself.
        assert popen.call_args.kwargs["start_new_session"] is False
        assert run.call_args.args[0] == ["systemctl", "--user", "stop", f"{unit}.scope"]

    def test_scope_is_stopped_when_the_run_is_interrupted(self, tmp_path: Path) -> None:
        """Ctrl-C in the script must not leave workers in the scope."""
        proc = _popen()
        proc.wait.side_effect = [KeyboardInterrupt, 0]
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=proc),
            patch("memory_cap.subprocess.run", return_value=_done(0)) as run,
            pytest.raises(KeyboardInterrupt),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        run.assert_called_once()

    def test_group_gets_ctrl_c_and_is_ended_when_interrupted(self, tmp_path: Path) -> None:
        """Without a scope the terminal's Ctrl-C is passed on, then the group ends."""
        proc = _popen()
        proc.wait.side_effect = [KeyboardInterrupt, 0, 0]
        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.Popen", return_value=proc),
            patch("memory_cap.os.killpg") as killpg,
            patch("memory_cap.end_process_group") as end,
            pytest.raises(KeyboardInterrupt),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        killpg.assert_called_once_with(4242, signal.SIGINT)
        end.assert_called_once()
        assert end.call_args.args[0] == 4242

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
            patch("memory_cap.subprocess.Popen", return_value=_popen(returncode)),
            patch("memory_cap.subprocess.run", return_value=_done(0)),
        ):
            result = run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert result.returncode == returncode
        assert words in capsys.readouterr().out


def _alive(marker: str) -> str:
    return subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout


def _grandchild_alive(marker: str) -> str:
    """The grandchild itself: ``exec -a`` makes the marker its whole name.

    ``pgrep -f marker`` also finds every process that carries the marker in
    its arguments: the bash that starts the grandchild, and a driver script
    that has not run a line yet.
    """
    return subprocess.run(
        ["pgrep", "-x", "-f", f"{marker} 300"], capture_output=True, text=True
    ).stdout


def _wait_gone(marker: str, timeout_s: float = 10.0) -> str:
    deadline = time.monotonic() + timeout_s
    while _alive(marker) and time.monotonic() < deadline:
        time.sleep(0.1)
    return _alive(marker)


def _orphaning_command(marker: str) -> list[str]:
    """A child that starts a grandchild in the background and ends at once."""
    return ["bash", "-c", f"bash -c 'exec -a {marker} sleep 300' & disown; exit 0"]


@pytest.mark.unit
class TestNoOrphanWithoutSystemd:
    """The process-group path, as on the CI runner: real processes, no systemd."""

    def test_a_grandchild_does_not_outlive_the_stage(self, tmp_path: Path) -> None:
        marker = f"silvasonic-grandchild-{uuid.uuid4().hex}"
        with patch("memory_cap.cap_available", return_value=False):
            result = run_capped(_orphaning_command(marker), stage="orphan", cwd=tmp_path)
        assert result.returncode == 0
        assert _wait_gone(marker, timeout_s=1.0) == "", "grandchild outlived its stage"

    def test_sigterm_to_the_script_ends_the_grandchild(self, tmp_path: Path) -> None:
        """SIGTERM to just: the script's cleanup still ends the stage's group."""
        marker = f"silvasonic-grandchild-{uuid.uuid4().hex}"
        # The child stays, so the script is still waiting when SIGTERM comes.
        command = ["bash", "-c", f"bash -c 'exec -a {marker} sleep 300' & sleep 300"]
        driver = textwrap.dedent(
            f"""
            import sys
            from pathlib import Path
            sys.path.insert(0, {str(_SCRIPTS)!r})
            import memory_cap
            memory_cap.cap_available = lambda: False
            memory_cap.run_capped({command!r}, stage="sigterm", cwd=Path("."))
            """
        )
        proc = subprocess.Popen([sys.executable, "-c", driver], cwd=tmp_path)
        try:
            # The grandchild runs only once the script is inside run_capped,
            # with its SIGTERM handling in place. The script's own command
            # line holds the marker from its first instant: waiting for that
            # sent SIGTERM to an interpreter still starting on the CI runner.
            deadline = time.monotonic() + 10
            while not _grandchild_alive(marker) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert _grandchild_alive(marker), "grandchild never started"
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=15) == 128 + signal.SIGTERM
            assert _wait_gone(marker) == "", "grandchild outlived the script"
        finally:
            proc.kill()
            subprocess.run(["pkill", "-f", marker], check=False)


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
