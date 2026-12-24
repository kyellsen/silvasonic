"""Run a test stage so that nothing it starts outlives it, capped where possible.

A pytest run with xdist workers can grow without bound: on 2026-12-05 one
orphaned worker reached 36.5 GB, and systemd-oomd ended every session of the
user. A timeout that ends only the direct child (``uv``) does not help; pytest
and its workers live on.

Where ``systemd-run --user --scope`` works, a stage runs in a named transient
user scope:

- ``MemoryMax`` caps the whole process tree, swap off; when the kernel kills
  a process in it, systemd stops the scope (``OOMPolicy=stop``).
- ``RuntimeMaxSec`` is the fallback limit per stage; it holds even when this
  script is killed itself.
- Once the command returns, or this script is interrupted (Ctrl-C, SIGTERM
  to ``just``), the scope is stopped, which ends whatever it left behind: a
  scope lives on as long as one of its processes does. Before that, systemd
  is asked why the scope ended, so a stage over a cap says which one.

Elsewhere (the CI runner, a container) the stage runs in a process group of
its own, which is ended the same way: SIGTERM, then SIGKILL after a grace
period.

A SIGTERM or Ctrl-C that arrives while the stage is being started or cleaned
up is held until that is done, so that it never leaves the stage running.
Strictly relies on the Python Standard Library (no .venv required).
"""

import contextlib
import functools
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Mapping
from pathlib import Path

DEFAULT_MEMORY_MAX = "8G"
DEFAULT_RUNTIME_MAX_S = 3600

MEMORY_MAX_VAR = "SILVASONIC_TEST_MEMORY_MAX"
RUNTIME_MAX_VAR = "SILVASONIC_TEST_RUNTIME_MAX_S"

# How long a process group gets between SIGTERM and SIGKILL, and how long a
# stage gets after Ctrl-C to print its summary before it is ended.
GRACE_S = 5.0

# How long systemd waits for a stopped scope's processes before SIGKILL; its
# default (90 s) would hold a stage whose process ignores SIGTERM.
STOP_TIMEOUT_S = 10

# How long to wait for a scope that is being stopped to reach its result.
SETTLE_S = 5.0

# The longest one systemctl call of the cleanup may take: signals are held
# meanwhile, and a stuck user bus would otherwise block for sd-bus's 25 s.
SYSTEMCTL_TIMEOUT_S = 30

# Exit codes of a process ended by SIGKILL or SIGTERM, as a shell (128 + n)
# and as subprocess (-n) reports them.
_SIGNALLED = {137, -9, 143, -15}


def memory_max(*, default: str = DEFAULT_MEMORY_MAX) -> str:
    """The memory cap of one stage, as systemd reads it (``8G``, ``infinity``)."""
    return os.environ.get(MEMORY_MAX_VAR, "").strip() or default


def runtime_max_s() -> int:
    """The runtime cap of one stage in seconds."""
    raw = os.environ.get(RUNTIME_MAX_VAR, "").strip()
    return int(raw) if raw else DEFAULT_RUNTIME_MAX_S


def _on_ci() -> bool:
    return bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))


@functools.cache
def cap_available() -> bool:
    """Whether stages run capped: off CI, with a user manager that makes scopes."""
    if _on_ci() or not (shutil.which("systemd-run") and shutil.which("systemctl")):
        return False
    try:
        probe = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "true"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if probe.returncode != 0:
        return False
    reset_stale_scopes()
    return True


_UNIT_PID = re.compile(r"^silvasonic-test-(\d+)-[a-z0-9-]+\.scope$")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reset_stale_scopes() -> None:
    """Drop the failed scopes of runs that are gone, such as a SIGKILLed ``just ci``.

    A failed scope stays loaded until it is reset, so that its result can be
    read (no ``--collect``). A run resets its own; only one killed before its
    cleanup leaves one behind, and the user manager then reports "degraded".
    """
    try:
        listed = (
            subprocess.run(
                [
                    *("systemctl", "--user", "list-units", "--all", "--state=failed"),
                    *("--no-legend", "--plain", "silvasonic-test-*"),
                ],
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT_S,
                check=False,
            ).stdout
            or ""
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    for line in listed.splitlines():
        unit = line.split()[0] if line.split() else ""
        match = _UNIT_PID.match(unit)
        if match and not _alive(int(match.group(1))):
            with contextlib.suppress(subprocess.TimeoutExpired):
                subprocess.run(
                    ["systemctl", "--user", "reset-failed", unit],
                    capture_output=True,
                    timeout=SYSTEMCTL_TIMEOUT_S,
                    check=False,
                )


def unit_name(stage: str, pid: int | None = None) -> str:
    """The scope's unit name: per process and stage, so parallel runs never collide."""
    slug = re.sub(r"[^a-z0-9]+", "-", stage.lower()).strip("-") or "stage"
    return f"silvasonic-test-{os.getpid() if pid is None else pid}-{slug}"


def scope_prefix(unit: str, *, memory_limit: str | None = None) -> list[str]:
    """The ``systemd-run`` arguments that put a command into its capped scope."""
    effective_mem = memory_limit or memory_max()
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        # No --collect: a failed scope stays loaded until its result is read,
        # then _end_scope resets it.
        f"--unit={unit}",
        "-p",
        f"MemoryMax={effective_mem}",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"RuntimeMaxSec={runtime_max_s()}",
        "-p",
        f"TimeoutStopSec={STOP_TIMEOUT_S}",
        "--",
    ]


def end_process_group(
    pgid: int, grace_s: float = GRACE_S, reap: Callable[[], object] | None = None
) -> None:
    """End every process of a group: SIGTERM, then SIGKILL after ``grace_s``.

    The group outlives its leader as long as one member lives, so this also
    reaches what a child left behind when it exited. ``reap`` collects the
    leader if it is this process's child: unreaped, it keeps the group alive.
    """
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if reap is not None:
            reap()
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


class Stopped(SystemExit):
    """This script was sent SIGTERM; its code is the one a shell reports (143).

    A class of its own, so that the pipeline ends the whole run for it but
    goes on after a stage whose command merely exited 143 itself.
    """


def _raise_for(signum: int) -> None:
    """Raise what Python raises for Ctrl-C, or Stopped for SIGTERM."""
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise Stopped(128 + signum)


class _SignalGate:
    """Holds SIGTERM, and Ctrl-C, while a stage is started or cleaned up.

    Raised during ``subprocess.Popen``, the exception leaves no process to
    clean up; raised inside ``finally``, it cuts the cleanup short. Either
    way the stage's processes live on. A held signal is raised on
    ``release``. Blocking the signals instead is no way out: the child
    would inherit the mask.
    """

    def __init__(self) -> None:
        self.holding = True
        self.held: int | None = None

    def hold(self) -> None:
        """Hold signals from now on."""
        self.holding = True

    def release(self) -> None:
        """Stop holding; raise a signal that arrived meanwhile."""
        self.holding = False
        signum, self.held = self.held, None
        if signum is not None:
            _raise_for(signum)


@contextlib.contextmanager
def _signals_held() -> Generator[_SignalGate]:
    """Install the gate's handler: SIGTERM and Ctrl-C raise, or wait while held.

    Python's default SIGTERM ends the process at once, without ``finally``.
    Ctrl-C is handled only where Python's own handler is installed.
    """
    gate = _SignalGate()
    if threading.current_thread() is not threading.main_thread():
        gate.holding = False
        yield gate
        return

    def _handle(signum: int, _frame: object) -> None:
        if gate.holding:
            gate.held = gate.held or signum
            return
        # Every later signal waits: the one raised now unwinds into the cleanup.
        gate.holding = True
        _raise_for(signum)

    signums = [signal.SIGTERM]
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signums.append(signal.SIGINT)
    previous = {signum: signal.signal(signum, _handle) for signum in signums}
    try:
        yield gate
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def scope_result(unit: str, settle_s: float = SETTLE_S) -> str:
    """Why the scope ended, as systemd says: ``oom-kill``, ``timeout``, ``success`` ...

    The exit code cannot tell: when the kernel kills one xdist worker,
    systemd stops the rest of the scope with SIGTERM (``OOMPolicy=stop``),
    so the stage ends as if a signal had stopped it. A scope still being
    stopped is waited for up to ``settle_s``; an unknown one reads ``success``.
    """
    deadline = time.monotonic() + settle_s
    while True:
        try:
            shown = subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    f"{unit}.scope",
                    "-p",
                    "ActiveState",
                    "-p",
                    "Result",
                ],
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT_S,
                check=False,
            ).stdout
        except subprocess.TimeoutExpired:
            return ""
        props = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
        if props.get("ActiveState") != "deactivating" or time.monotonic() >= deadline:
            return props.get("Result", "")
        time.sleep(0.1)


def _end_scope(unit: str) -> None:
    """Stop the scope, which ends what it left running, and drop a failed one."""
    for verb in ("stop", "reset-failed"):
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(
                ["systemctl", "--user", verb, f"{unit}.scope"],
                capture_output=True,
                timeout=SYSTEMCTL_TIMEOUT_S,
                check=False,
            )


def _report(
    stage: str,
    returncode: int,
    reason: str,
    *,
    memory_limit: str | None = None,
) -> None:
    """Say why a stage was ended, if a cap or a signal ended it."""
    effective_mem = memory_limit or memory_max()
    if reason == "oom-kill":
        print(
            f"\033[91m❌ {stage} hit the memory cap ({MEMORY_MAX_VAR}={effective_mem}): "
            "the kernel killed a process and systemd stopped the stage.\033[0m"
        )
    elif reason == "timeout":
        print(
            f"\033[91m❌ {stage} hit the runtime cap "
            f"({RUNTIME_MAX_VAR}={runtime_max_s()} s) and was stopped.\033[0m"
        )
    elif returncode in _SIGNALLED:
        print(f"\033[91m❌ {stage} was ended by a signal (exit {returncode}).\033[0m")


def run_capped(
    cmd: list[str],
    *,
    stage: str,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    memory_limit: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``cmd`` for ``stage``, capped where possible, and end all it started.

    Args:
        cmd: The command, e.g. a pytest invocation.
        stage: A label such as ``Unit Tests``; it names the scope.
        cwd: The working directory.
        env: Optional environment mapping for the child process.
        memory_limit: Optional systemd ``MemoryMax`` override for this stage.

    Returns:
        The completed process; its return code is the command's.
    """
    capped = cap_available()
    unit = unit_name(stage)
    argv = [*scope_prefix(unit, memory_limit=memory_limit), *cmd] if capped else cmd

    reason = ""
    with _signals_held() as gate:
        # In a scope the stage stays in the terminal's process group and gets
        # Ctrl-C itself; without one it leads a group of its own.
        try:
            if env is None:
                proc = subprocess.Popen(argv, cwd=cwd, start_new_session=not capped)
            else:
                proc = subprocess.Popen(argv, cwd=cwd, env=dict(env), start_new_session=not capped)
        except BaseException:
            # Nothing started; a signal held meanwhile ends the script, not the error.
            gate.release()
            raise
        try:
            gate.release()
            returncode = proc.wait()
        except KeyboardInterrupt:
            if not capped:
                # The terminal's Ctrl-C reaches only the foreground group.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGINT)
            # A moment for pytest's summary before what is left is ended.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=GRACE_S)
            raise
        finally:
            gate.hold()
            if capped:
                reason = scope_result(unit)
                _end_scope(unit)
            else:
                end_process_group(proc.pid, reap=proc.poll)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=GRACE_S)
        # A signal held during the cleanup ends the script now.
        gate.release()

    _report(stage, returncode, reason, memory_limit=memory_limit)
    return subprocess.CompletedProcess(argv, returncode)
