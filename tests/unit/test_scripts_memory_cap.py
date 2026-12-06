"""Unit tests for scripts/memory_cap.py: each test stage runs in a capped scope."""

from __future__ import annotations

import ast
import os
import signal
import subprocess
import sys
import textwrap
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import memory_cap
import pytest
from memory_cap import (
    DEFAULT_MEMORY_MAX,
    DEFAULT_RUNTIME_MAX_S,
    GRACE_S,
    MEMORY_MAX_VAR,
    RUNTIME_MAX_VAR,
    STOP_TIMEOUT_S,
    SYSTEMCTL_TIMEOUT_S,
    Stopped,
    cap_available,
    reset_stale_scopes,
    run_capped,
    scope_prefix,
    scope_result,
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
            patch("memory_cap.reset_stale_scopes") as reset,
        ):
            assert cap_available() is True
        assert run.call_args.args[0][:3] == ["systemd-run", "--user", "--scope"]
        # A run killed before its cleanup left a failed scope; it goes now.
        reset.assert_called_once()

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
        assert f"TimeoutStopSec={STOP_TIMEOUT_S}" in prefix
        assert "--unit=u" in prefix
        assert prefix[-1] == "--"

    def test_a_failed_scope_is_kept_until_its_result_is_read(self) -> None:
        """--collect would drop the scope before ``Result=oom-kill`` can be read."""
        assert "--collect" not in scope_prefix("u")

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

    def test_capped_reads_the_result_then_ends_the_scope(self, tmp_path: Path) -> None:
        proc = _popen(0)
        order: list[str] = []
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=proc) as popen,
            patch("memory_cap.scope_result", side_effect=lambda u: order.append("result") or ""),
            patch("memory_cap._end_scope", side_effect=lambda u: order.append("end")),
        ):
            result = run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert result.returncode == 0
        unit = unit_name("Unit Tests")
        assert popen.call_args.args[0] == [*scope_prefix(unit), "pytest"]
        # In the scope the stage keeps the terminal's group and gets Ctrl-C itself.
        assert popen.call_args.kwargs["start_new_session"] is False
        assert order == ["result", "end"]

    def test_scope_is_ended_after_a_grace_when_interrupted(self, tmp_path: Path) -> None:
        """Ctrl-C: pytest gets a moment for its summary, then the scope is stopped."""
        proc = _popen()
        proc.wait.side_effect = [KeyboardInterrupt, 0, 0]
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=proc),
            patch("memory_cap.scope_result", return_value=""),
            patch("memory_cap._end_scope") as end,
            pytest.raises(KeyboardInterrupt),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert proc.wait.call_args_list[1].kwargs == {"timeout": GRACE_S}
        end.assert_called_once()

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

    @pytest.mark.parametrize(
        ("returncode", "reason", "words"),
        [
            # One xdist worker killed, the rest stopped with SIGTERM: exit -15.
            (-15, "oom-kill", "memory cap"),
            (-9, "oom-kill", "memory cap"),
            (-15, "timeout", "runtime cap"),
            (-15, "success", "by a signal"),
        ],
    )
    def test_a_stopped_stage_says_why(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        returncode: int,
        reason: str,
        words: str,
    ) -> None:
        """The reason comes from systemd, not from the exit code."""
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=_popen(returncode)),
            patch("memory_cap.scope_result", return_value=reason),
            patch("memory_cap._end_scope"),
        ):
            result = run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert result.returncode == returncode
        assert words in capsys.readouterr().out

    def test_a_passing_stage_says_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=_popen(0)),
            patch("memory_cap.scope_result", return_value="success"),
            patch("memory_cap._end_scope"),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert capsys.readouterr().out == ""


def _signalling(signum: int, proc: MagicMock) -> object:
    """A stand-in for Popen that gets ``signum`` while it is still starting."""

    def _start(*_args: object, **_kwargs: object) -> MagicMock:
        signal.raise_signal(signum)
        return proc

    return _start


@pytest.fixture
def _python_ctrl_c() -> Iterator[None]:
    """Python's own Ctrl-C handler, whatever the test runner installed."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


@pytest.mark.unit
class TestSignalsDuringStartAndCleanup:
    """A signal while the stage starts or is cleaned up still ends all of it.

    Raised during Popen, the exception left no process to clean up, and the
    stage's group lived on (seen once on 2026-12-06: rc 143, grandchild alive).
    """

    def test_sigterm_while_starting_ends_the_group(self, tmp_path: Path) -> None:
        proc = _popen(0)
        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.Popen", side_effect=_signalling(signal.SIGTERM, proc)),
            patch("memory_cap.end_process_group") as end,
            pytest.raises(Stopped) as exit_info,
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert exit_info.value.code == 128 + signal.SIGTERM
        end.assert_called_once()
        assert end.call_args.args[0] == 4242
        # The stage itself was never waited for as if it had run.
        assert proc.wait.call_args_list[0].kwargs == {"timeout": GRACE_S}

    def test_sigterm_while_starting_ends_the_scope(self, tmp_path: Path) -> None:
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch(
                "memory_cap.subprocess.Popen", side_effect=_signalling(signal.SIGTERM, _popen(0))
            ),
            patch("memory_cap.scope_result", return_value=""),
            patch("memory_cap._end_scope") as end,
            pytest.raises(SystemExit),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        end.assert_called_once_with(unit_name("Unit Tests"))

    @pytest.mark.usefixtures("_python_ctrl_c")
    def test_ctrl_c_while_starting_reaches_the_group(self, tmp_path: Path) -> None:
        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.Popen", side_effect=_signalling(signal.SIGINT, _popen())),
            patch("memory_cap.os.killpg") as killpg,
            patch("memory_cap.end_process_group") as end,
            pytest.raises(KeyboardInterrupt),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        killpg.assert_called_once_with(4242, signal.SIGINT)
        end.assert_called_once()

    def test_sigterm_during_the_cleanup_lets_it_finish(self, tmp_path: Path) -> None:
        """The cleanup runs to its end; the signal ends the script afterwards."""
        proc = _popen(0)
        with (
            patch("memory_cap.cap_available", return_value=True),
            patch("memory_cap.subprocess.Popen", return_value=proc),
            patch(
                "memory_cap.scope_result",
                side_effect=lambda _unit: signal.raise_signal(signal.SIGTERM) or "",
            ),
            patch("memory_cap._end_scope") as end,
            pytest.raises(Stopped) as exit_info,
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert exit_info.value.code == 128 + signal.SIGTERM
        end.assert_called_once()

    def test_the_previous_handlers_come_back(self, tmp_path: Path) -> None:
        before = signal.getsignal(signal.SIGTERM)
        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.Popen", return_value=_popen(0)),
            patch("memory_cap.end_process_group"),
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.unit
class TestSecondSignalAndFailedStart:
    """The first signal raises; every later one waits, and none is ever lost."""

    def test_a_second_signal_waits_for_the_cleanup(self) -> None:
        with memory_cap._signals_held() as gate:
            gate.release()
            with pytest.raises(SystemExit):
                signal.raise_signal(signal.SIGTERM)
            # Unwinding into the cleanup: a second SIGTERM is held, not raised.
            signal.raise_signal(signal.SIGTERM)
            assert gate.held == signal.SIGTERM
            gate.held = None

    def test_a_held_signal_survives_a_failing_start(self, tmp_path: Path) -> None:
        """Popen fails while a SIGTERM is held: the script ends by the signal."""

        def _start(*_args: object, **_kwargs: object) -> MagicMock:
            signal.raise_signal(signal.SIGTERM)
            raise OSError("systemd-run vanished")

        with (
            patch("memory_cap.cap_available", return_value=False),
            patch("memory_cap.subprocess.Popen", side_effect=_start),
            pytest.raises(SystemExit) as exit_info,
        ):
            run_capped(["pytest"], stage="Unit Tests", cwd=tmp_path)
        assert exit_info.value.code == 128 + signal.SIGTERM
        assert isinstance(exit_info.value.__context__, OSError)


@pytest.mark.unit
class TestCleanupIsBounded:
    """Signals are held during the cleanup, so each systemctl call has a limit."""

    def test_reading_the_result_gives_up_after_its_timeout(self) -> None:
        with patch(
            "memory_cap.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="systemctl", timeout=SYSTEMCTL_TIMEOUT_S),
        ) as run:
            assert scope_result("silvasonic-test-1-unit") == ""
        assert run.call_args.kwargs["timeout"] == SYSTEMCTL_TIMEOUT_S

    def test_ending_the_scope_gives_up_after_its_timeout(self) -> None:
        with patch(
            "memory_cap.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="systemctl", timeout=SYSTEMCTL_TIMEOUT_S),
        ) as run:
            memory_cap._end_scope("silvasonic-test-1-unit")
        assert run.call_count == 2
        assert all(c.kwargs["timeout"] == SYSTEMCTL_TIMEOUT_S for c in run.call_args_list)


@pytest.mark.unit
class TestStaleScopes:
    def test_only_the_failed_scopes_of_dead_runs_are_reset(self) -> None:
        dead = 2**22 + 12345  # beyond pid_max, so never alive
        listed = (
            f"silvasonic-test-{dead}-system-tests.scope loaded failed failed x\n"
            f"silvasonic-test-{os.getpid()}-unit-tests.scope loaded failed failed x\n"
        )
        with patch(
            "memory_cap.subprocess.run",
            side_effect=[subprocess.CompletedProcess([], 0, stdout=listed), _done(0)],
        ) as run:
            reset_stale_scopes()
        reset = [c.args[0] for c in run.call_args_list[1:]]
        assert reset == [
            ["systemctl", "--user", "reset-failed", f"silvasonic-test-{dead}-system-tests.scope"]
        ]


def _shown(state: str, result: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=0, stdout=f"ActiveState={state}\nResult={result}\n"
    )


@pytest.mark.unit
class TestScopeResult:
    """systemd's word on why a scope ended."""

    def test_waits_while_the_scope_is_being_stopped(self) -> None:
        shown = [_shown("deactivating", "success"), _shown("failed", "oom-kill")]
        with (
            patch("memory_cap.subprocess.run", side_effect=shown),
            patch("memory_cap.time.sleep"),
        ):
            assert scope_result("u") == "oom-kill"

    def test_an_unknown_scope_reads_success(self) -> None:
        """A scope that ended cleanly is gone; systemctl show reports the defaults."""
        with patch("memory_cap.subprocess.run", return_value=_shown("inactive", "success")):
            assert scope_result("u") == "success"

    def test_gives_up_after_the_settle_time(self) -> None:
        with patch("memory_cap.subprocess.run", return_value=_shown("deactivating", "success")):
            assert scope_result("u", settle_s=0.0) == "success"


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
