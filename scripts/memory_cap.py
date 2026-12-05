"""Run a test stage inside its own systemd scope, with a memory and a runtime cap.

A pytest run with xdist workers can grow without bound: on 2026-12-05 one
orphaned integration worker reached 36.5 GB, and systemd-oomd ended every
session of the user. A ``timeout`` around ``uv run pytest`` does not help,
because it ends only ``uv``; the workers live on.

Each stage therefore runs in a transient user scope:

- ``MemoryMax`` caps the whole process tree, swap off; when the kernel kills
  a process in it, systemd stops the scope (``OOMPolicy=stop``).
- ``RuntimeMaxSec`` is the fallback limit per stage; it holds even when this
  script is killed itself.
- After the command returns the scope is stopped, which ends any child it
  left behind; a scope lives on as long as one of its processes does.

The cap applies where ``systemd-run --user --scope`` works, and not on CI,
whose runner limits the job itself. Strictly relies on the Python Standard
Library (no .venv required).
"""

import functools
import os
import re
import shutil
import subprocess
from pathlib import Path

DEFAULT_MEMORY_MAX = "8G"
DEFAULT_RUNTIME_MAX_S = 3600

MEMORY_MAX_VAR = "SILVASONIC_TEST_MEMORY_MAX"
RUNTIME_MAX_VAR = "SILVASONIC_TEST_RUNTIME_MAX_S"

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


def run_capped(cmd: list[str], *, stage: str, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    """Run ``cmd`` for ``stage``, capped where possible, and stop its scope after.

    Args:
        cmd: The command, e.g. a pytest invocation.
        stage: A label such as ``Unit Tests``; it names the scope.
        cwd: The working directory.

    Returns:
        The completed process; its return code is the command's.
    """
    if not cap_available():
        return subprocess.run(cmd, cwd=cwd, check=False)

    unit = unit_name(stage)
    try:
        result = subprocess.run([*scope_prefix(unit), *cmd], cwd=cwd, check=False)
    finally:
        # Ends what the command left running; an already stopped scope is fine.
        subprocess.run(
            ["systemctl", "--user", "stop", f"{unit}.scope"],
            capture_output=True,
            check=False,
        )

    if result.returncode in _KILLED:
        print(
            f"\033[91m❌ {stage} hit the memory cap ({MEMORY_MAX_VAR}={memory_max()}): "
            "the kernel killed a process and systemd stopped the stage.\033[0m"
        )
    elif result.returncode in _TERMINATED:
        print(
            f"\033[91m❌ {stage} was stopped after its runtime cap "
            f"({RUNTIME_MAX_VAR}={runtime_max_s()} s) or by a signal.\033[0m"
        )
    return result
