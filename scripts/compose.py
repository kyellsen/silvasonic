"""Shared compose-command helper for Silvasonic developer scripts.

Podman-only (see ADR-0004, ADR-0013).
Provides a single `compose()` function that runs podman-compose
with the correct compose files and error handling.

Strictly relies on the Python Standard Library (no .venv required).
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from common import load_env_value, print_error, run_command

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# OOM priority of every container compose starts, i.e. Tier 1 (ADR-0020):
# above the Recorder, below the analysis workers (500). Rootless Podman clamps
# the Recorder's -999 to the user session's own value (0 or 200), so the
# Recorder dies last only if everything else sits above that. podman-compose
# ignores the compose key ``oom_score_adj``, so the value goes in as a podman
# argument; ``podman-compose`` applies its run arguments to ``create`` too.
TIER1_OOM_SCORE_ADJ = 300

# Development Mode's hot-reloading mounts, layered over compose.yml.
OVERRIDE_FILE = "compose.override.yml"

# The runtime directory of ADR-0041 §5, in memory: each service's status file
# in a subdirectory of its own. These are the Tier 1 services compose.yml
# mounts a subdirectory into; Podman refuses a mount whose source is missing,
# and a tmpfs is empty after every boot. The Controller mounts the whole
# directory and makes its own and the Tier 2 subdirectories itself.
RUNTIME_VAR = "SILVASONIC_RUNTIME_PATH"
RUNTIME_SUBDIRS = ("processor", "web-mock", "api", "fleet-agent")


def fleet_agent_runs() -> bool:
    """Whether this station reports to a fleet server (ADR-0047).

    The Fleet-Agent runs where ``SILVASONIC_FLEET_URL`` is set, in the
    environment or in ``.env``; a station without a fleet does not run it.
    """
    return bool(os.environ.get("SILVASONIC_FLEET_URL") or load_env_value("SILVASONIC_FLEET_URL"))


def runtime_path() -> Path:
    """The station's runtime directory on this host.

    ``SILVASONIC_RUNTIME_PATH`` from the environment or ``.env``, otherwise
    ``silvasonic`` in the user's runtime directory, which rootless Podman
    needs anyway (``$XDG_RUNTIME_DIR``, ``/run/user/<uid>`` without it).
    """
    configured = os.environ.get(RUNTIME_VAR) or load_env_value(RUNTIME_VAR)
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(base) / "silvasonic"


def prepare_runtime_dir() -> Path:
    """Create the runtime directory and its Tier 1 subdirectories; export its path.

    compose.yml reads the path from the environment. A directory that cannot
    be made is reported here and left to Podman to refuse, so that a command
    that mounts nothing (``down``, ``logs``) still runs.
    """
    path = runtime_path()
    try:
        for name in RUNTIME_SUBDIRS:
            (path / name).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print_error(f"Runtime directory {path} cannot be made: {exc}")
    os.environ[RUNTIME_VAR] = str(path)
    return path


def compose(*args: str, check: bool = True, quiet: bool = False) -> int:
    """Run a podman-compose command.

    Args:
        *args: Arguments to pass to podman-compose.
        check: If True, exit on failure.
        quiet: If True, suppress stderr (useful for cleanup where
               'no container found' errors are expected and harmless).

    Returns:
        The exit code of podman-compose; for ``run``, the container's.
    """
    binary = "podman-compose"
    if not shutil.which(binary):
        print_error(
            f"'{binary}' not found in PATH.\n"
            f"   Install it: https://github.com/containers/podman-compose"
        )
        sys.exit(1)

    # Determine compose files based on Development Mode
    env_dev_mode = os.environ.get("SILVASONIC_DEVELOPMENT_MODE")
    env_file_dev_mode = load_env_value("SILVASONIC_DEVELOPMENT_MODE")
    dev_mode = (env_dev_mode or env_file_dev_mode or "").lower() == "true"

    compose_files = ["-f", "compose.yml"]
    # compose.override.yml is per checkout and git-ignored: a fresh clone or
    # worktree has none, and naming a missing file makes podman-compose fail.
    if dev_mode and (PROJECT_ROOT / OVERRIDE_FILE).is_file():
        print(
            "\033[93m⚠️  Development Mode Enabled: "
            f"Hot-reloading active ({OVERRIDE_FILE} loaded).\033[0m"
        )
        compose_files.extend(["-f", OVERRIDE_FILE])
    elif dev_mode:
        print(
            "\033[93m⚠️  Development Mode Enabled, but this checkout has no "
            f"{OVERRIDE_FILE}: running compose.yml alone, without hot-reloading.\033[0m"
        )

    # Determine DB-Viewer enabled status
    env_db_viewer = os.environ.get("SILVASONIC_DB_VIEWER_RUN")
    env_file_db_viewer = load_env_value("SILVASONIC_DB_VIEWER_RUN")
    # Default to True unless explicitly set to false
    db_viewer_run = (env_db_viewer or env_file_db_viewer or "true").lower() in ("true", "1", "yes")

    prepare_runtime_dir()

    profiles = []
    if db_viewer_run:
        profiles.extend(["--profile", "db-viewer"])
    if fleet_agent_runs():
        profiles.extend(["--profile", "fleet"])

    oom_args = [f"--podman-run-args=--oom-score-adj={TIER1_OOM_SCORE_ADJ}"]
    cmd = [binary, *oom_args, *compose_files, *profiles, *args]

    if quiet:
        return subprocess.run(
            cmd,
            cwd=PROJECT_ROOT,
            check=False,
            stderr=subprocess.DEVNULL,
        ).returncode
    return run_command(cmd, cwd=PROJECT_ROOT, check=check).returncode
