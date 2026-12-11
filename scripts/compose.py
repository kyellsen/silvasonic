"""Shared compose-command helper for Silvasonic developer scripts.

Podman-only (see ADR-0004, ADR-0013).
Provides a single `compose()` function that runs podman-compose
with the correct compose files and error handling.

Strictly relies on the Python Standard Library (no .venv required).
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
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
DEFAULT_RUNTIME_PATH = Path("/run/silvasonic")
RUNTIME_SUBDIRS = ("processor", "api", "fleet-agent")


def fleet_agent_runs() -> bool:
    """Whether this station reports to a fleet server (ADR-0047).

    The Fleet-Agent runs where ``SILVASONIC_FLEET_URL`` is set, in the
    environment or in ``.env``; a station without a fleet does not run it.
    """
    return bool(os.environ.get("SILVASONIC_FLEET_URL") or load_env_value("SILVASONIC_FLEET_URL"))


def runtime_path() -> Path:
    """The station's runtime directory on this host.

    ``SILVASONIC_RUNTIME_PATH`` from the environment or ``.env``, otherwise
    ``/run/silvasonic`` to match the native Recorder systemd unit
    (``deploy/native/tmpfiles/silvasonic.conf``, ADR-0041, ADR-0042).
    """
    configured = os.environ.get(RUNTIME_VAR) or load_env_value(RUNTIME_VAR)
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_RUNTIME_PATH


def _fallback_runtime_paths(configured: Path | None = None) -> list[Path]:
    """Where the runtime directory goes when the configured one cannot be made.

    When using the station default (``/run/silvasonic``) on a host where
    ``tmpfiles.d`` has not created it (e.g. a developer laptop), try
    ``$XDG_RUNTIME_DIR/silvasonic`` first so status files stay in tmpfs.
    Then try the temporary directory under a name of this user, and finally
    the checkout's own ``.tmp/``.
    """
    candidates: list[Path] = []
    if configured == DEFAULT_RUNTIME_PATH:
        base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        candidates.append(Path(base) / "silvasonic")
    candidates.extend(
        [
            Path(tempfile.gettempdir()) / f"silvasonic-runtime-{os.getuid()}",
            PROJECT_ROOT / ".tmp" / "runtime",
        ]
    )
    return candidates


def _make_runtime_dir(path: Path) -> None:
    """Make ``path`` and the Tier 1 subdirectories; refuse a path not this user's own.

    A directory that exists already, as one in the shared temporary
    directory may, is closed to other users, and none of its subdirectories
    may be a link: Podman's bind mount would follow it.

    Raises:
        OSError: a directory cannot be made, or is a link or another user's.
    """
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require_own_directory(path)
    path.chmod(0o700)
    for name in RUNTIME_SUBDIRS:
        (path / name).mkdir(exist_ok=True)
        _require_own_directory(path / name)


def _require_own_directory(path: Path) -> None:
    """Raise unless ``path`` itself, not followed, is a directory of this user."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"{path} is not a directory of this user")


def prepare_runtime_dir() -> Path:
    """Create the runtime directory and its Tier 1 subdirectories; export its path.

    compose.yml mounts the path from the environment, and Podman refuses a
    mount whose source is missing. So a runtime directory that cannot be
    made must not keep the stack from starting: the status files go to a
    fallback directory instead (``_fallback_runtime_paths``), and that is
    reported. Only if no candidate can be made is the configured path
    exported anyway, so that a command that mounts nothing (``down``,
    ``logs``) runs; a start then fails on the Tier 1 mounts as without the
    fallback.
    """
    configured = runtime_path()
    for path in [configured, *_fallback_runtime_paths(configured)]:
        try:
            _make_runtime_dir(path)
        except OSError as exc:
            print_error(f"Runtime directory {path} cannot be made: {exc}")
            continue
        if path != configured:
            print_error(
                f"Status files go to {path} instead of {configured}; "
                "every service starts, the status files of ADR-0041 lie elsewhere"
            )
        os.environ[RUNTIME_VAR] = str(path)
        return path
    os.environ[RUNTIME_VAR] = str(configured)
    return configured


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
