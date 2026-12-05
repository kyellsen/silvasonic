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
  scope lives on as long as one of its processes does.

Elsewhere (the CI runner, a container) the stage runs in a process group of
its own, which is ended the same way: SIGTERM, then SIGKILL after a grace
period. Strictly relies on the Python Standard Library (no .venv required).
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
from collections.abc import Callable, Generator
from pathlib import Path

DEFAULT_MEMORY_MAX = "8G"
DEFAULT_RUNTIME_MAX_S = 3600

MEMORY_MAX_VAR = "SILVASONIC_TEST_MEMORY_MAX"
RUNTIME_MAX_VAR = "SILVASONIC_TEST_RUNTIME_MAX_S"

# How long a process group gets between SIGTERM and SIGKILL.
GRACE_S = 5.0

# Exit codes of a stage whose scope was stopped: SIGKILL (memory cap) and
# SIGTERM (runtime cap), as a shell (128 + n) and as subprocess (-n) reports them.
_KILLED = {137, -9}
_TERMINATED = {143, -15}


def memory_max() -> str:
    """The memory cap of one stage, as systemd reads it (``8G``, ``infinity``)."""
    return os.environ.get(MEMORY_MAX_VAR, "").strip() or DEFAULT_MEMORY_MAX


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
    return probe.returncode == 0


def unit_name(stage: str, pid: int | None = None) -> str:
    """The scope's unit name: per process and stage, so parallel runs never collide."""
    slug = re.sub(r"[^a-z0-9]+", "-", stage.lower()).strip("-") or "stage"
    return f"silvasonic-test-{os.getpid() if pid is None else pid}-{slug}"


def scope_prefix(unit: str) -> list[str]:
    """The ``systemd-run`` arguments that put a command into its capped scope."""
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit={unit}",
        "-p",
        f"MemoryMax={memory_max()}",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"RuntimeMaxSec={runtime_max_s()}",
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


@contextlib.contextmanager
def _sigterm_raises() -> Generator[None]:
    """Turn SIGTERM into SystemExit, so that the cleanup in ``finally`` runs.

    Python's default SIGTERM ends the process at once, without ``finally``.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _raise(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, _raise)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _stop_scope(unit: str) -> None:
    """Stop the scope; one that has already ended is fine."""
    subprocess.run(
        ["systemctl", "--user", "stop", f"{unit}.scope"],
        capture_output=True,
        check=False,
    )


def run_capped(cmd: list[str], *, stage: str, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    """Run ``cmd`` for ``stage``, capped where possible, and end all it started.

    Args:
        cmd: The command, e.g. a pytest invocation.
        stage: A label such as ``Unit Tests``; it names the scope.
        cwd: The working directory.

    Returns:
        The completed process; its return code is the command's.
    """
    capped = cap_available()
    unit = unit_name(stage)
    argv = [*scope_prefix(unit), *cmd] if capped else cmd

    with _sigterm_raises():
        # In a scope the stage stays in the terminal's process group and gets
        # Ctrl-C itself; without one it leads a group of its own.
        proc = subprocess.Popen(argv, cwd=cwd, start_new_session=not capped)
        try:
            returncode = proc.wait()
        except KeyboardInterrupt:
            if not capped:
                # The terminal's Ctrl-C reaches only the foreground group.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGINT)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=GRACE_S)
            raise
        finally:
            if capped:
                _stop_scope(unit)
            else:
                end_process_group(proc.pid, reap=proc.poll)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=GRACE_S)

    if returncode in _KILLED:
        print(
            f"\033[91m❌ {stage} hit the memory cap ({MEMORY_MAX_VAR}={memory_max()}): "
            "the kernel killed a process and systemd stopped the stage.\033[0m"
        )
    elif returncode in _TERMINATED:
        print(
            f"\033[91m❌ {stage} was stopped after its runtime cap "
            f"({RUNTIME_MAX_VAR}={runtime_max_s()} s) or by a signal.\033[0m"
        )
    return subprocess.CompletedProcess(argv, returncode)
