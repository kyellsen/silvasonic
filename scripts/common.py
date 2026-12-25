"""Shared utilities for Silvasonic developer scripts.

Strictly relies on the Python Standard Library to ensure it can run
during initial bootstrapping (before virtual environments exist).
"""

import contextlib
import grp
import os
import pwd
import stat
import subprocess
import sys
from collections.abc import MutableMapping
from pathlib import Path


class Colors:
    """ANSI color codes for terminal output."""

    HEADER = "\033[95m"
    OKBLUE = "\033[94m"
    OKCYAN = "\033[96m"
    OKGREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"


def print_header(msg: str) -> None:
    """Print a bold header message."""
    print(f"\n{Colors.HEADER}{Colors.BOLD}🚀 {msg}{Colors.ENDC}")


def print_step(msg: str) -> None:
    """Print a step indicator message."""
    print(f"\n{Colors.OKCYAN}👉 {msg}{Colors.ENDC}")


def print_success(msg: str) -> None:
    """Print a success message."""
    print(f"{Colors.OKGREEN}✅ {msg}{Colors.ENDC}")


def print_warning(msg: str) -> None:
    """Print a warning message."""
    print(f"{Colors.WARNING}⚠️  {msg}{Colors.ENDC}")


def print_error(msg: str) -> None:
    """Print an error message to stderr."""
    print(f"{Colors.FAIL}❌ {msg}{Colors.ENDC}", file=sys.stderr)


def on_ci() -> bool:
    """Whether this runs on a CI runner, whose log others read: ``CI`` or ``GITHUB_ACTIONS``."""
    return bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))


def run_command(
    command: list[str],
    cwd: Path | str | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess command safely.

    Strictly accepts lists (no shell=True) for security and predictability.
    """
    cmd_str = " ".join(command)
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            check=check,
            env=env,
            text=True,
            capture_output=capture_output,
        )
        return result
    except subprocess.CalledProcessError as e:
        print_error(f"Command failed with exit code {e.returncode}: {cmd_str}")
        if e.stderr:
            print_error(e.stderr.strip())
        if check:
            sys.exit(e.returncode)
        raise e
    except FileNotFoundError:
        print_error(f"Command not found in PATH: {command[0]}")
        if check:
            sys.exit(1)
        raise


def ensure_dir(path: Path | str, mode: int = 0o755) -> Path:
    """Create directory securely using modern pathlib.

    Enforces permissions idempotently even if the folder already exists.
    """
    p = Path(path).resolve()
    if not p.exists():
        print_step(f"Creating directory: {p}")
        p.mkdir(parents=True, exist_ok=True)

    # Always enforce permissions (crucial for rootless container engines)
    p.chmod(mode)
    return p


def group_exists(group_name: str) -> bool:
    """Check if a system group exists on this Linux distribution.

    Uses ``grp.getgrnam()`` to query ``/etc/group``.
    Returns False for groups that are distro-specific
    (e.g. ``gpio`` exists on Raspberry Pi OS but not on Fedora).
    """
    try:
        grp.getgrnam(group_name)
        return True
    except KeyError:
        return False


def check_group_membership(group_name: str, user: str | None = None) -> tuple[bool, bool, bool]:
    """Advanced Linux group check.

    Returns a tuple: (exists_on_system, is_in_database, is_active_in_shell).

    * ``exists_on_system``: Does the group exist in ``/etc/group``?
    * ``is_in_database``: Is the user listed as a member in ``/etc/group``?
    * ``is_active_in_shell``: Is the group active in the current shell session?

    This three-state check is vital because:
    * Not all groups exist on every distro (e.g. ``gpio`` is RPi-only).
    * Users may need to reboot/re-login to activate a newly-added group.
    """
    if not group_exists(group_name):
        return False, False, False

    if user is None:
        user = os.environ.get("USER", pwd.getpwuid(os.getuid()).pw_name)

    # 1. Check active session groups (what the current script is actually allowed to do)
    active_gids = os.getgroups()
    active_groups = [grp.getgrgid(gid).gr_name for gid in active_gids]
    is_active = group_name in active_groups

    # 2. Check database groups (/etc/group)
    try:
        db_groups = [g.gr_name for g in grp.getgrall() if user in g.gr_mem]
        # Always add the user's primary group too
        primary_gid = pwd.getpwnam(user).pw_gid
        db_groups.append(grp.getgrgid(primary_gid).gr_name)
        is_in_db = group_name in db_groups
    except KeyError:
        is_in_db = False

    return True, is_in_db, is_active


# -- .env helpers ----------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = _PROJECT_ROOT / ".env"


def load_env_value(key: str) -> str | None:
    """Read a single key from .env (stdlib-only, no dotenv dependency).

    Returns None when the key is absent or the file does not exist.
    """
    if not _ENV_FILE.exists():
        return None
    for line in _ENV_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip() == key:
            v = v.strip()
            # Strip surrounding quotes if present (e.g. KEY="value")
            if len(v) >= 2 and v[0] in ('"', "'") and v[-1] == v[0]:
                v = v[1:-1]
            return v
    return None


def get_workspace_path() -> Path:
    """Resolve SILVASONIC_WORKSPACE_PATH from environment or .env file.

    Priority: shell environment > .env file.
    Aborts with a clear error if the variable is not set anywhere.
    """
    workspace = os.environ.get("SILVASONIC_WORKSPACE_PATH") or load_env_value(
        "SILVASONIC_WORKSPACE_PATH"
    )

    if not workspace:
        print_error(
            "SILVASONIC_WORKSPACE_PATH is not set!\n"
            "   Please define it in .env (or export it in your shell).\n"
            "   Example:  SILVASONIC_WORKSPACE_PATH=/mnt/data/dev_workspaces/silvasonic/"
        )
        sys.exit(1)

    path = Path(workspace)
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    return path.resolve()


def configure_podman_env(
    env: MutableMapping[str, str] | None = None,
    *,
    uid: int | None = None,
    runtime_dir: Path | None = None,
) -> None:
    """Ensure ``DOCKER_HOST`` points at the rootless Podman socket when unset.

    Linked worktrees do not carry the gitignored ``.env`` file, so testcontainers
    otherwise falls back to ``/var/run/docker.sock`` and fails with ``PermissionError``
    on rootless Podman hosts.

    Priority:
      1. Existing ``DOCKER_HOST`` in ``env`` (unchanged; covers CI and Docker hosts).
      2. ``DOCKER_HOST`` (and optional ``TESTCONTAINERS_RYUK_DISABLED``) from ``.env``.
      3. Rootless Podman socket ``<runtime_dir>/podman/podman.sock`` if present,
         defaulting ``TESTCONTAINERS_RYUK_DISABLED=true`` when unset.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    if target.get("DOCKER_HOST"):
        return

    dotenv_host = load_env_value("DOCKER_HOST")
    if dotenv_host:
        target["DOCKER_HOST"] = dotenv_host
        if not target.get("TESTCONTAINERS_RYUK_DISABLED"):
            dotenv_ryuk = load_env_value("TESTCONTAINERS_RYUK_DISABLED")
            if dotenv_ryuk:
                target["TESTCONTAINERS_RYUK_DISABLED"] = dotenv_ryuk
        return

    if runtime_dir is not None:
        base = runtime_dir
    elif target.get("XDG_RUNTIME_DIR"):
        base = Path(target["XDG_RUNTIME_DIR"])
    else:
        effective_uid = os.getuid() if uid is None else uid
        base = Path(f"/run/user/{effective_uid}")

    sock = base / "podman" / "podman.sock"
    if sock.exists():
        target["DOCKER_HOST"] = f"unix://{sock}"
        if not target.get("TESTCONTAINERS_RYUK_DISABLED"):
            target["TESTCONTAINERS_RYUK_DISABLED"] = "true"


#: Default on-disk parent directory for pytest temporary files when ``/tmp`` is a ``tmpfs``.
TEST_TMPDIR_BASE = Path("/var/tmp")


def _unescape_mount_path(raw: str) -> str:
    """Decode the standard octal escape sequences used in ``/proc/mounts`` paths."""
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _is_tmpfs(path: Path, *, mounts_file: Path = Path("/proc/mounts")) -> bool:
    """Return whether ``path`` sits on a ``tmpfs`` mount according to ``mounts_file``."""
    try:
        content = mounts_file.read_text(encoding="utf-8")
    except OSError:
        return False

    target = os.path.normpath(str(path))
    best_len = -1
    best_fstype = ""

    for line in content.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = os.path.normpath(_unescape_mount_path(parts[1]))
        fstype = parts[2]
        if (
            mountpoint == "/"
            or target == mountpoint
            or target.startswith(mountpoint.rstrip("/") + "/")
        ) and len(mountpoint) >= best_len:
            best_len = len(mountpoint)
            best_fstype = fstype

    return best_fstype == "tmpfs"


def configure_test_tmpdir(
    env: MutableMapping[str, str] | None = None,
    *,
    uid: int | None = None,
    base_dir: Path | None = None,
    tmp_dir: Path = Path("/tmp"),
    mounts_file: Path = Path("/proc/mounts"),
) -> Path | None:
    """Direct test runs to an on-disk per-user ``TMPDIR`` when ``/tmp`` is a ``tmpfs``.

    An explicit ``TMPDIR`` in ``env`` always wins. When ``TMPDIR`` is unset and
    ``tmp_dir`` is mounted on ``tmpfs``, creates ``<base_dir>/silvasonic-tests-<uid>``
    with mode ``0700`` (refusing symlinks, non-directories, or paths owned by
    another user) and sets ``env["TMPDIR"]`` to it.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    if target.get("TMPDIR"):
        return None

    if not _is_tmpfs(tmp_dir, mounts_file=mounts_file):
        return None

    disk_base = TEST_TMPDIR_BASE if base_dir is None else base_dir
    if not disk_base.is_dir():
        return None

    effective_uid = os.getuid() if uid is None else uid
    candidate = disk_base / f"silvasonic-tests-{effective_uid}"
    with contextlib.suppress(FileExistsError):
        os.mkdir(candidate, 0o700)

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(candidate, flags)
    except OSError as exc:
        raise PermissionError(
            f"Refusing test temp directory {candidate}: not a real accessible directory ({exc})"
        ) from exc

    try:
        st = os.fstat(fd)
        if st.st_uid != effective_uid:
            raise PermissionError(
                f"Refusing test temp directory {candidate}: owned by uid {st.st_uid}, "
                f"expected uid {effective_uid}"
            )
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)

    target["TMPDIR"] = str(candidate)
    return candidate


def _git_rev_parse(*args: str) -> list[str] | None:
    """Return the lines ``git rev-parse <args>`` prints for this checkout.

    ``None`` when Git is missing or the project root is not in a repository.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", *args],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.splitlines()


def _git_config_get(key: str) -> str | None:
    """Return the trimmed value of ``git config --get <key>``, or ``None`` if unset."""
    try:
        result = subprocess.run(
            ["git", "config", "--get", key],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    return result.stdout.strip() or None


def git_hooks_dir() -> Path | None:
    """Return the directory Git runs this checkout's hooks from.

    Checks ``core.hooksPath`` first (used for versioned ``scripts/git-hooks``),
    then falls back to ``git rev-parse --git-path hooks`` so linked worktrees
    resolve to the main checkout's hooks directory.
    """
    hooks_path = _git_config_get("core.hooksPath")
    if hooks_path:
        path = Path(hooks_path)
        return path if path.is_absolute() else _PROJECT_ROOT / path

    lines = _git_rev_parse("--git-path", "hooks")
    if not lines:
        return None
    return _PROJECT_ROOT / lines[0]


def is_linked_worktree() -> bool:
    """Return whether this checkout is a linked worktree of another checkout.

    A linked worktree has a Git directory of its own but shares the hooks,
    so installing hooks from it rewrites them for every checkout.
    """
    lines = _git_rev_parse("--git-dir", "--git-common-dir")
    if not lines or len(lines) != 2:
        return False
    git_dir, common_dir = ((_PROJECT_ROOT / line).resolve() for line in lines)
    return git_dir != common_dir


def ensure_initialized() -> None:
    """Auto-run init.py if the project is not fully initialized.

    Checks for two markers:
      1. .venv/ directory exists (dependency sync done)
      2. the pre-commit hook exists where Git looks for it (git hooks installed)

    A linked worktree never counts as missing its hooks: they belong to the
    main checkout, and setup does not install them from a worktree.

    If either is missing, init.py is executed transparently.
    Safe to call repeatedly — skips instantly when everything is in place.
    """
    venv_ok = (_PROJECT_ROOT / ".venv").is_dir()
    hooks_dir = git_hooks_dir()
    hooks_ok = (
        hooks_dir is not None and (hooks_dir / "pre-commit").is_file()
    ) or is_linked_worktree()

    if venv_ok and hooks_ok:
        return

    missing: list[str] = []
    if not venv_ok:
        missing.append(".venv")
    if not hooks_ok:
        missing.append("git hooks")

    print_warning(
        f"Project not fully initialized (missing: {', '.join(missing)}). "
        f"Running init automatically ..."
    )

    setup_script = Path(__file__).resolve().parent / "setup.py"
    result = subprocess.run([sys.executable, str(setup_script)], cwd=_PROJECT_ROOT)
    if result.returncode != 0:
        print_error("Auto-setup failed! Please run 'just setup' manually.")
        sys.exit(result.returncode)

    print_success("Auto-setup completed successfully.\n")


def fmt_duration(seconds: float) -> str:
    """Format seconds into a human-readable string (e.g. '1.2s' or '2m 3.4s')."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    secs = seconds % 60
    return f"{minutes}m {secs:.1f}s"


def discover_cov_args() -> list[str]:
    """Dynamically discover all measurable packages for pytest --cov flags.

    Scans services/*/src/, central/*/src/ and packages/*/src/ for Python packages.
    Handles namespace packages (e.g. src/silvasonic/controller/) where
    the intermediate `silvasonic/` directory has no __init__.py.

    Returns a flat list like:
        ["--cov", "path/to/pkg1", "--cov", "path/to/pkg2", ...]
    """
    cov_args: list[str] = []

    for parent_dir in ("services", "central", "packages"):
        parent = _PROJECT_ROOT / parent_dir
        if not parent.is_dir():
            continue
        for member in sorted(parent.iterdir()):
            src = member / "src"
            if not src.is_dir():
                continue
            # BFS: find the shallowest directories that contain __init__.py
            _find_shallowest_packages(src, cov_args)

    return cov_args


def _find_shallowest_packages(directory: Path, result: list[str]) -> None:
    """Recursively find the shallowest packages (dirs with __init__.py).

    Once a package is found, its subtree is not further scanned
    (pytest-cov already measures sub-packages automatically).
    """
    for child in sorted(directory.iterdir()):
        if not child.is_dir():
            continue
        if (child / "__init__.py").exists():
            # This is a package — add it, don't recurse deeper
            result.extend(["--cov", str(child)])
        else:
            # Namespace package dir (no __init__.py) — recurse to find real packages
            _find_shallowest_packages(child, result)


def print_banner() -> None:
    """Print the Silvasonic ASCII banner from scripts/banner.txt."""
    banner_file = Path(__file__).resolve().parent / "banner.txt"
    if banner_file.exists():
        text = banner_file.read_text().rstrip("\n")
        print(f"\n{Colors.OKCYAN}{Colors.BOLD}{text}{Colors.ENDC}\n")
