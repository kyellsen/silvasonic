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
NETWORK_HELPER_DIR_VAR = "SILVASONIC_NETWORK_HELPER_DIR"
DEFAULT_NETWORK_HELPER_DIR = Path("/run/silvasonic-network-helper")
WORKSPACE_VAR = "SILVASONIC_WORKSPACE_PATH"
WORKSPACE_DIRS_FILE = Path(__file__).resolve().parent / "workspace_dirs.txt"


def fleet_agent_runs() -> bool:
    """Whether this station reports to a fleet server (ADR-0047).

    The Fleet-Agent runs where ``SILVASONIC_FLEET_URL`` is set, in the
    environment or in ``.env``; a station without a fleet does not run it.
    """
    return bool(os.environ.get("SILVASONIC_FLEET_URL") or load_env_value("SILVASONIC_FLEET_URL"))


def _configured_runtime_path() -> Path | None:
    """Return an explicitly configured runtime directory, or ``None`` if unset."""
    configured = os.environ.get(RUNTIME_VAR) or load_env_value(RUNTIME_VAR)
    return Path(configured).expanduser() if configured else None


def _xdg_runtime_path() -> Path:
    """Per-user tmpfs runtime directory for development hosts without ``/run/silvasonic``."""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(base) / "silvasonic"


def runtime_path() -> Path:
    """The station's runtime directory on this host.

    ``SILVASONIC_RUNTIME_PATH`` from the environment or ``.env``, otherwise
    ``/run/silvasonic`` to match the native Recorder systemd unit
    (``deploy/native/tmpfiles/silvasonic.conf``, ADR-0041, ADR-0042).
    """
    return _configured_runtime_path() or DEFAULT_RUNTIME_PATH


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
        candidates.append(_xdg_runtime_path())
    candidates.extend(
        [
            Path(tempfile.gettempdir()) / f"silvasonic-runtime-{os.getuid()}",
            PROJECT_ROOT / ".tmp" / "runtime",
        ]
    )
    return candidates


class RuntimePathConflictError(PermissionError):
    """An already-existing runtime path cannot be used (foreign owner, symlink, or bad mode)."""


def _make_runtime_dir(path: Path) -> None:
    """Make ``path`` and the Tier 1 subdirectories; refuse a path not this user's own.

    For ``/run/silvasonic`` (created as ``0755`` by
    ``deploy/native/tmpfiles/silvasonic.conf``), group/other read+traverse bits
    are preserved and only group/world write bits are stripped. Any other path
    (including shared-temp fallbacks) is closed to ``0700``. None of the
    subdirectories may be a symlink: Podman's bind mount would follow it.

    Raises:
        RuntimePathConflictError: ``path`` already exists on disk (e.g. owned by
            another user or a symlink) and cannot be prepared safely.
        OSError: an absent directory cannot be created.
    """
    is_shared_default = path == DEFAULT_RUNTIME_PATH
    existed = os.path.lexists(path)
    try:
        path.mkdir(mode=0o755 if is_shared_default else 0o700, parents=True, exist_ok=True)
        _require_own_directory(path)
        if is_shared_default:
            if stat.S_IMODE(path.lstat().st_mode) & 0o022:
                path.chmod(0o755)
        else:
            path.chmod(0o700)
        for name in RUNTIME_SUBDIRS:
            (path / name).mkdir(exist_ok=True)
            _require_own_directory(path / name)
    except OSError as exc:
        if existed:
            raise RuntimePathConflictError(str(exc)) from exc
        raise


def _require_own_directory(path: Path) -> None:
    """Raise unless ``path`` itself, not followed, is a directory of this user."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"{path} is not a directory of this user")


def prepare_runtime_dir() -> Path:
    """Create the runtime directory and its Tier 1 subdirectories; export its path.

    compose.yml mounts the path from the environment, and Podman refuses a
    mount whose source is missing. When ``SILVASONIC_RUNTIME_PATH`` is unset
    and ``/run/silvasonic`` does not exist and cannot be created (e.g. on a
    developer machine without system ``tmpfiles.d``), fall back quietly to
    ``$XDG_RUNTIME_DIR/silvasonic`` so status files remain in tmpfs without
    spamming every command. If the default path already exists on disk but
    cannot be used (for instance because another user owns it or it is a
    symlink), any explicitly configured path fails, or fallback goes past the
    per-user tmpfs, the problem and fallback destination are reported to stderr.
    Only if no candidate can be made is the configured path exported anyway, so
    that a command that mounts nothing (``down``, ``logs``) still runs.
    """
    explicit = _configured_runtime_path()
    configured = explicit or DEFAULT_RUNTIME_PATH
    quiet_xdg = _xdg_runtime_path() if explicit is None else None
    deferred_error: str | None = None

    for path in [configured, *_fallback_runtime_paths(configured)]:
        try:
            _make_runtime_dir(path)
        except OSError as exc:
            msg = f"Runtime directory {path} cannot be made: {exc}"
            if (
                quiet_xdg is not None
                and path == configured
                and not isinstance(exc, RuntimePathConflictError)
            ):
                deferred_error = msg
            else:
                if path == configured:
                    # An existing default path failed (e.g. foreign owner or symlink):
                    # report both the failure and the fallback path loudly.
                    quiet_xdg = None
                if deferred_error is not None:
                    print_error(deferred_error)
                    deferred_error = None
                print_error(msg)
            continue
        if path != configured and path != quiet_xdg:
            if deferred_error is not None:
                print_error(deferred_error)
            print_error(
                f"Status files go to {path} instead of {configured}; "
                "every service starts, the status files of ADR-0041 lie elsewhere"
            )
        os.environ[RUNTIME_VAR] = str(path)
        return path
    if deferred_error is not None:
        print_error(deferred_error)
    os.environ[RUNTIME_VAR] = str(configured)
    return configured


def prepare_network_helper_dir(runtime_dir: Path | None = None) -> Path:
    """Export ``SILVASONIC_NETWORK_HELPER_DIR`` for ``compose.yml``'s API socket mount.

    On a station, ``deploy/native/tmpfiles/silvasonic.conf`` creates
    ``/run/silvasonic-network-helper`` (``0750 root:<station-group>``) as a
    separate root-owned top-level directory. When that directory exists and is
    traversable by the current user, it is mounted as-is. On development hosts
    where ``tmpfiles.d`` has not created it, an empty user-owned directory is
    prepared beside the runtime directory so Podman never fails to start
    ``silvasonic-api`` over a missing bind source.
    """
    explicit = os.environ.get(NETWORK_HELPER_DIR_VAR) or load_env_value(NETWORK_HELPER_DIR_VAR)
    if explicit:
        chosen = Path(explicit).expanduser()
        if not chosen.exists():
            try:
                chosen.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError as exc:
                print_error(f"Network helper directory {chosen} cannot be made: {exc}")
        os.environ[NETWORK_HELPER_DIR_VAR] = str(chosen)
        return chosen

    try:
        info = DEFAULT_NETWORK_HELPER_DIR.lstat()
    except OSError:
        info = None
    if (
        info is not None
        and stat.S_ISDIR(info.st_mode)
        and os.access(DEFAULT_NETWORK_HELPER_DIR, os.R_OK | os.X_OK)
    ):
        os.environ[NETWORK_HELPER_DIR_VAR] = str(DEFAULT_NETWORK_HELPER_DIR)
        return DEFAULT_NETWORK_HELPER_DIR

    candidates: list[Path] = []
    if runtime_dir is not None and runtime_dir.parent != Path("/run"):
        candidates.append(runtime_dir.parent / "silvasonic-network-helper")
    xdg_dir = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_dir:
        candidates.append(Path(xdg_dir) / "silvasonic-network-helper")
    candidates.extend(
        [
            Path(tempfile.gettempdir()) / f"silvasonic-network-helper-{os.getuid()}",
            PROJECT_ROOT / ".tmp" / "network-helper",
        ]
    )
    for candidate in candidates:
        try:
            candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
            _require_own_directory(candidate)
            candidate.chmod(0o700)
        except OSError:
            continue
        os.environ[NETWORK_HELPER_DIR_VAR] = str(candidate)
        return candidate

    os.environ[NETWORK_HELPER_DIR_VAR] = str(DEFAULT_NETWORK_HELPER_DIR)
    return DEFAULT_NETWORK_HELPER_DIR


def load_workspace_dirs() -> list[str]:
    """Load relative workspace subdirectory paths from ``workspace_dirs.txt``."""
    if not WORKSPACE_DIRS_FILE.is_file():
        return []
    return [
        line.strip()
        for line in WORKSPACE_DIRS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def prepare_workspace_dirs() -> Path | None:
    """Create every workspace bind-mount directory listed in ``workspace_dirs.txt``.

    Upgraded checkouts running ``git pull && just restart`` without re-running
    ``just setup`` may lack newly added bind sources (such as ``config/recorder``),
    which Podman refuses to mount. Missing configuration or unwritable paths are
    not fatal here so ``down`` and ``logs`` continue to run.
    """
    raw = os.environ.get(WORKSPACE_VAR) or load_env_value(WORKSPACE_VAR)
    if not raw:
        return None
    workspace = Path(raw).expanduser()
    for rel in load_workspace_dirs():
        target = workspace / rel
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print_error(f"Workspace directory {target} cannot be made: {exc}")
    return workspace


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

    prepare_workspace_dirs()
    rt_dir = prepare_runtime_dir()
    prepare_network_helper_dir(rt_dir)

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
