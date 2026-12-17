"""Shared compose-command helper for Silvasonic developer scripts.

Podman-only (see ADR-0004, ADR-0013).
Provides a single `compose()` function that runs podman-compose
with the correct compose files and error handling.

Strictly relies on the Python Standard Library (no .venv required).
"""

from __future__ import annotations

import argparse
import copy
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    sub_env = _compose_subprocess_env(PROJECT_ROOT, compose_files)

    if quiet:
        return subprocess.run(
            cmd,
            cwd=PROJECT_ROOT,
            check=False,
            stderr=subprocess.DEVNULL,
            env=sub_env,
        ).returncode
    return run_command(cmd, cwd=PROJECT_ROOT, check=check, env=sub_env).returncode


def _passthrough_env_keys(project_root: Path, compose_files: list[str]) -> set[str]:
    """Collect every value-less pass-through ``environment:`` key across ``compose_files``."""
    keys: set[str] = set()
    for token in compose_files:
        if token == "-f":
            continue
        path = Path(token)
        if not path.is_absolute():
            path = project_root / path
        if not path.is_file():
            continue
        data = _load_compose_yaml(path)
        for svc in (data.get("services") or {}).values():
            if not isinstance(svc, dict):
                continue
            for key, value in _norm_env_map(svc.get("environment")).items():
                if value is None:
                    keys.add(key)
    return keys


def _compose_subprocess_env(project_root: Path, compose_files: list[str]) -> dict[str, str]:
    """Build the subprocess environment for ``podman-compose``.

    podman-compose before 1.5.0 (including 1.3.0 on stations) turns a value-less
    ``KEY:`` entry in ``environment:`` into a bare ``-e KEY``, which Podman
    resolves only from its process environment — not from ``.env``. Forwarding
    the ``.env`` values of declared pass-through keys into the child process
    environment makes value-less pass-through keys work on every version of
    ``podman-compose`` without leaking unrelated ``.env`` secrets or mutating
    ``os.environ``.
    """
    sub_env = dict(os.environ)
    passthrough = _passthrough_env_keys(project_root, compose_files)
    if not passthrough:
        return sub_env
    dotenv = _load_dotenv_map(project_root / ".env")
    for key in passthrough:
        if key not in sub_env and key in dotenv:
            sub_env[key] = dotenv[key]
    return sub_env


# --- Single-container recreation via plain Podman (F2) -----------------------
#
# podman-compose 1.3.0 (shipped on stations) does not honour ``--no-deps``
# together with ``--force-recreate``: recreating ``fleet-agent`` walked its
# dependency chain, recreated ``api``, restarted ``redis`` and ``controller``,
# and re-ran ``database-migrate``. To guarantee that recreating one Tier 1
# container never touches another container, ``recreate_service()`` reads the
# same ``compose.yml`` (plus ``compose.override.yml`` in dev mode), ``.env``
# and ``scripts/compose.py`` preparations, then executes plain ``podman`` for
# that single container alone.

#: Built-in Podman network modes that do not need ``podman network exists``.
_BUILTIN_NETWORK_MODES = frozenset({"none", "host", "bridge", "slirp4netns", "pasta"})

#: Pattern matching Compose variable forms: ``$$``, ``${VAR}``, ``${VAR:-def}``, ``${VAR-def}``.
_COMPOSE_VAR_RE = re.compile(
    r"\$\$|\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:-|-)(?P<default>[^}]*))?\}"
)


@dataclass(frozen=True)
class RecreatePlan:
    """Resolved plain-Podman command to recreate exactly one Tier 1 container."""

    service: str
    project_name: str
    container_name: str
    image: str
    networks: tuple[str, ...]
    run_cmd: list[str]
    run_env: dict[str, str]


def _load_dotenv_map(env_file: Path) -> dict[str, str]:
    """Read key=value pairs from a ``.env`` file (stdlib-only)."""
    if not env_file.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] in ('"', "'") and val[-1] == val[0]:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _expand_compose_str(text: str, env: Mapping[str, str]) -> str:
    """Expand ``$$``, ``${VAR}``, ``${VAR:-default}`` and ``${VAR-default}`` against ``env``."""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "$$":
            return "$"
        name = match.group("name")
        op = match.group("op")
        default = match.group("default")
        if op == ":-":
            value = env.get(name)
            return value if value else (default or "")
        if op == "-":
            return env.get(name, default or "")
        return env.get(name, "")

    return _COMPOSE_VAR_RE.sub(_replace, text)


def _merge_service_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Overlay a ``compose.override.yml`` service definition onto the base service."""
    merged = dict(base)
    for key, value in override.items():
        if key == "environment":
            base_env = _norm_env_map(merged.get("environment"))
            base_env.update(_norm_env_map(value))
            merged["environment"] = base_env
        elif key in ("volumes", "ports") and isinstance(value, list):
            existing = list(merged.get(key) or [])
            for item in value:
                if item not in existing:
                    existing.append(item)
            merged[key] = existing
        else:
            merged[key] = value
    return merged


def _norm_env_map(raw: Any) -> dict[str, str | None]:
    """Normalise Compose ``environment:`` (mapping or list) to ``{key: value | None}``."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): (None if v is None else str(v)) for k, v in raw.items()}
    if isinstance(raw, list):
        out: dict[str, str | None] = {}
        for entry in raw:
            text = str(entry)
            if "=" in text:
                k, _, v = text.partition("=")
                out[k] = v
            else:
                out[text] = None
        return out
    raise ValueError(f"Unsupported environment specification: {raw!r}")


def _load_compose_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML compose file with ``yaml.safe_load``."""
    try:
        import yaml  # PyYAML ships with podman-compose on stations and in .venv
    except ImportError as exc:  # pragma: no cover - PyYAML always present alongside podman-compose
        raise RuntimeError(
            "PyYAML is required to read compose.yml (install python3-yaml)."
        ) from exc
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} did not parse as a YAML mapping")
    return loaded


def _resolve_volume_spec(
    raw_spec: str,
    *,
    project_root: Path,
    project_name: str,
    named_volumes: Mapping[str, Any],
    env: Mapping[str, str],
) -> str:
    """Resolve one Compose short-syntax volume string into a ``podman -v`` argument."""
    expanded = _expand_compose_str(raw_spec, env)
    source, sep, rest = expanded.partition(":")
    if not sep:
        return expanded
    if source.startswith((".", "/", "~")):
        host_path = Path(source).expanduser()
        if not host_path.is_absolute():
            host_path = (project_root / host_path).resolve()
        return f"{host_path}:{rest}"
    if source in named_volumes:
        vol_cfg = named_volumes[source] or {}
        if isinstance(vol_cfg, dict) and vol_cfg.get("name"):
            vol_name = _expand_compose_str(str(vol_cfg["name"]), env)
        elif isinstance(vol_cfg, dict) and vol_cfg.get("external"):
            vol_name = source
        else:
            vol_name = f"{project_name}_{source}"
        return f"{vol_name}:{rest}"
    return expanded


def _healthcheck_args(healthcheck: Mapping[str, Any]) -> list[str]:
    """Translate a Compose ``healthcheck:`` mapping into ``podman run`` flags."""
    args: list[str] = []
    if healthcheck.get("disable"):
        return ["--no-healthcheck"]
    test = healthcheck.get("test")
    if isinstance(test, str):
        args.extend(["--health-cmd", json.dumps(["CMD-SHELL", test])])
    elif isinstance(test, list) and test:
        kind = str(test[0])
        rest = [str(part) for part in test[1:]]
        if kind == "NONE":
            return ["--no-healthcheck"]
        if kind == "CMD":
            args.extend(["--health-cmd", json.dumps(rest)])
        elif kind == "CMD-SHELL":
            if len(rest) != 1:
                raise ValueError("healthcheck CMD-SHELL expects a single command string")
            args.extend(["--health-cmd", rest[0]])
        else:
            raise ValueError(f"Unsupported healthcheck test type: {kind!r}")
    for key, flag in (
        ("interval", "--health-interval"),
        ("timeout", "--health-timeout"),
        ("start_period", "--health-start-period"),
        ("start_interval", "--health-startup-interval"),
    ):
        if key in healthcheck:
            args.extend([flag, str(healthcheck[key])])
    if "retries" in healthcheck:
        args.extend(["--health-retries", str(healthcheck["retries"])])
    return args


def _active_profiles(env: Mapping[str, str]) -> set[str]:
    """Return the Compose profiles enabled by ``env`` (matching :func:`compose`)."""
    active: set[str] = set()
    db_viewer_raw = env.get("SILVASONIC_DB_VIEWER_RUN") or "true"
    if db_viewer_raw.lower() in ("true", "1", "yes"):
        active.add("db-viewer")
    if env.get("SILVASONIC_FLEET_URL"):
        active.add("fleet")
    return active


def _prepare_dirs_for_root(root: Path, env: dict[str, str]) -> None:
    """Prepare workspace, runtime and network-helper directories using ``env``."""
    ws_raw = env.get(WORKSPACE_VAR)
    if ws_raw:
        workspace = Path(ws_raw).expanduser()
        for rel in load_workspace_dirs():
            target = workspace / rel
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                print_error(f"Workspace directory {target} cannot be made: {exc}")

    # Temporarily bind runtime/network-helper preparation to the resolved env.
    prev_rt = os.environ.get(RUNTIME_VAR)
    prev_nh = os.environ.get(NETWORK_HELPER_DIR_VAR)
    try:
        if RUNTIME_VAR in env:
            os.environ[RUNTIME_VAR] = env[RUNTIME_VAR]
        else:
            os.environ.pop(RUNTIME_VAR, None)
        if NETWORK_HELPER_DIR_VAR in env:
            os.environ[NETWORK_HELPER_DIR_VAR] = env[NETWORK_HELPER_DIR_VAR]
        else:
            os.environ.pop(NETWORK_HELPER_DIR_VAR, None)

        rt_dir = prepare_runtime_dir()
        nh_dir = prepare_network_helper_dir(rt_dir)
        env[RUNTIME_VAR] = str(rt_dir)
        env[NETWORK_HELPER_DIR_VAR] = str(nh_dir)
    finally:
        if prev_rt is None:
            os.environ.pop(RUNTIME_VAR, None)
        else:
            os.environ[RUNTIME_VAR] = prev_rt
        if prev_nh is None:
            os.environ.pop(NETWORK_HELPER_DIR_VAR, None)
        else:
            os.environ[NETWORK_HELPER_DIR_VAR] = prev_nh


_CONFIG_HASH_RE = re.compile(r"^[0-9a-f]{64}$")

_CONFIG_HASH_HELPER = """\
import copy, sys
import podman_compose
pc_proto = getattr(podman_compose, "podman_compose", None)
if pc_proto is None or not hasattr(pc_proto, "config_hash"):
    sys.exit(2)
pc = copy.copy(pc_proto)
pc.commands = dict(pc_proto.commands)
pc.containers = []
pc.vols = {}
pc.networks = {}
pc.services = {}
pc.all_services = set()
pc.dotenv_dict = {}
service = sys.argv[1]
pc._parse_args(sys.argv[2:])
pc._parse_compose_file()
svc = pc.services.get(service)
if svc is None:
    sys.exit(3)
print(pc.config_hash(svc))
"""


#: Compose service keys handled (or build/profile/dep metadata) by single-container recreate.
#: Any other key raises ValueError rather than being dropped silently (review L1).
_SUPPORTED_RECREATE_KEYS = frozenset(
    {
        "build",
        "command",
        "container_name",
        "cpus",
        "depends_on",
        "env_file",
        "environment",
        "healthcheck",
        "image",
        "mem_limit",
        "network_mode",
        "networks",
        "oom_score_adj",
        "ports",
        "privileged",
        "profiles",
        "restart",
        "volumes",
    }
)


def _dependents_of(
    service: str,
    services: Mapping[str, Any],
    override_services: Mapping[str, Any],
    active_profiles: set[str],
) -> list[str]:
    """Return sorted names of active services that declare ``depends_on`` on ``service``.

    Services whose ``profiles`` are not active under ``active_profiles`` are not
    created on the station and therefore hold no Podman ``--requires`` link to
    ``service`` (e.g. ``api`` is a leaf when ``fleet-agent`` is not enrolled).
    """
    dependents: list[str] = []
    for other_name, raw_cfg in services.items():
        if other_name == service or not isinstance(raw_cfg, Mapping):
            continue
        merged = dict(raw_cfg)
        if other_name in override_services and isinstance(override_services[other_name], Mapping):
            merged = _merge_service_dicts(merged, override_services[other_name])
        other_profiles = [str(p) for p in (merged.get("profiles") or [])]
        if other_profiles and not (set(other_profiles) & active_profiles):
            continue
        deps = merged.get("depends_on")
        if isinstance(deps, Mapping):
            dep_names = [str(k) for k in deps]
        elif isinstance(deps, list):
            dep_names = [str(d) for d in deps]
        else:
            dep_names = []
        if service in dep_names:
            dependents.append(other_name)
    return sorted(dependents)


def _podman_compose_python() -> list[str] | None:
    """Return the Python command from ``podman-compose``'s shebang, or ``None``."""
    pc_bin = shutil.which("podman-compose")
    if not pc_bin:
        return None
    try:
        with Path(pc_bin).open("rb") as fh:
            first_line = fh.readline(256)
    except OSError:
        return None
    if not first_line.startswith(b"#!"):
        return None
    shebang = first_line[2:].decode("utf-8", errors="ignore").strip()
    parts = shlex.split(shebang)
    if not parts or "python" not in Path(parts[0]).name.lower():
        return None
    return parts


def _podman_compose_config_hash(
    service: str,
    *,
    project_root: Path,
    compose_files: list[str],
    profiles: list[str],
    env: Mapping[str, str],
) -> str | None:
    """Compute ``podman-compose``'s ``io.podman.compose.config-hash`` for ``service``.

    Matches the exact SHA-256 digest that ``podman-compose up`` (>= 1.5) puts on
    each container so a subsequent ``just start`` does not recreate the container
    a second time. Never invokes ``podman``. Returns ``None`` when
    ``podman-compose`` is not installed or predates ``config_hash`` (e.g. 1.3.0,
    which does not read the label anyway).
    """
    cli_args: list[str] = ["--dry-run", *compose_files]
    for profile in profiles:
        cli_args.extend(["--profile", profile])
    cli_args.extend(["up", "-d"])

    # Fast in-process path when running under the system Python that hosts podman-compose.
    pc_mod: Any = None
    try:
        pc_mod = importlib.import_module("podman_compose")
    except ImportError:
        pc_mod = None

    if pc_mod is not None:
        pc_proto = getattr(pc_mod, "podman_compose", None)
        if pc_proto is None or not hasattr(pc_proto, "config_hash"):
            return None
        old_cwd = os.getcwd()
        old_env = dict(os.environ)
        try:
            os.chdir(project_root)
            os.environ.clear()
            os.environ.update(env)
            pc = copy.copy(pc_proto)
            pc.commands = dict(pc_proto.commands)
            pc.containers = []
            pc.vols = {}
            pc.networks = {}
            pc.services = {}
            pc.all_services = set()
            pc.dotenv_dict = {}
            pc._parse_args(cli_args)
            pc._parse_compose_file()
            svc = pc.services.get(service)
            if svc is None:
                return None
            digest = str(pc.config_hash(svc)).strip()
            return digest if _CONFIG_HASH_RE.fullmatch(digest) else None
        except Exception:
            return None
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)

    # Fallback when running inside a virtualenv (e.g. pytest): invoke podman-compose's Python.
    py_cmd = _podman_compose_python()
    if py_cmd is None:
        return None
    try:
        result = subprocess.run(
            [*py_cmd, "-c", _CONFIG_HASH_HELPER, service, *cli_args],
            cwd=project_root,
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    digest = result.stdout.strip()
    return digest if _CONFIG_HASH_RE.fullmatch(digest) else None


def build_recreate_plan(service: str, *, project_root: Path | None = None) -> RecreatePlan:
    """Build the plain-``podman`` command to recreate one leaf Tier 1 service from ``compose.yml``.

    Raises:
        ValueError: When ``service`` is unknown, a Tier 2 ``managed`` worker,
            a one-shot (``restart: "no"``), belongs to an inactive profile, or
            other services declare ``depends_on`` on it.
    """
    root = (project_root or PROJECT_ROOT).resolve()
    dotenv = _load_dotenv_map(root / ".env")
    merged_env: dict[str, str] = {**dotenv, **os.environ}
    _prepare_dirs_for_root(root, merged_env)

    compose_data = _load_compose_yaml(root / "compose.yml")
    dev_mode = (merged_env.get("SILVASONIC_DEVELOPMENT_MODE") or "").lower() == "true"
    override_path = root / OVERRIDE_FILE
    if dev_mode and override_path.is_file():
        override_data = _load_compose_yaml(override_path)
    else:
        override_data = {}

    project_name = str(compose_data.get("name") or root.name)
    services = compose_data.get("services") or {}
    if service not in services:
        known = ", ".join(sorted(services))
        raise ValueError(f"Unknown service {service!r} (defined in compose.yml: {known})")

    svc: dict[str, Any] = dict(services[service])
    override_services = override_data.get("services") or {}
    if service in override_services:
        svc = _merge_service_dicts(svc, override_services[service])

    profiles = [str(p) for p in (svc.get("profiles") or [])]
    if "managed" in profiles:
        raise ValueError(
            f"Service {service!r} is a Controller-managed Tier 2 worker (profile 'managed') "
            "and cannot be recreated directly."
        )
    restart_raw = svc.get("restart")
    if restart_raw is False or str(restart_raw).lower() == "no":
        raise ValueError(
            f"Service {service!r} is a one-shot container (restart: no); "
            "run its own command instead."
        )
    active = _active_profiles(merged_env)
    if profiles and not (set(profiles) & active):
        raise ValueError(
            f"Service {service!r} requires profile {profiles!r}, which is inactive "
            f"(active profiles: {sorted(active)})."
        )
    dependents = _dependents_of(service, services, override_services, active)
    if dependents:
        names = ", ".join(dependents)
        raise ValueError(
            f"Service {service!r} is depended on by: {names}. "
            "Single-container recreate only supports leaf services (podman rm refuses "
            "containers required by dependents); use 'just stop && just start' or "
            "the deployment play instead."
        )
    unsupported = sorted(set(svc) - _SUPPORTED_RECREATE_KEYS)
    if unsupported:
        keys = ", ".join(unsupported)
        raise ValueError(
            f"Unsupported compose key(s) for single-container recreate of {service!r}: {keys}. "
            "Translate them in scripts/compose.py or use 'just stop && just start'."
        )

    container_name = str(svc.get("container_name") or f"{project_name}_{service}_1")
    image = str(svc["image"]) if svc.get("image") else f"localhost/{project_name}_{service}:latest"
    image = _expand_compose_str(image, merged_env)

    cmd: list[str] = [
        "podman",
        "run",
        "-d",
        "--name",
        container_name,
        f"--oom-score-adj={TIER1_OOM_SCORE_ADJ}",
    ]
    if restart_raw:
        cmd.extend(["--restart", str(restart_raw)])
    if svc.get("mem_limit"):
        cmd.extend(["--memory", str(svc["mem_limit"])])
    if svc.get("cpus") is not None:
        cmd.extend(["--cpus", str(svc["cpus"])])
    if svc.get("privileged"):
        cmd.append("--privileged")

    # Compose project/service labels keep ``podman-compose ps/down/logs`` aware of the container.
    # Attach ``io.podman.compose.config-hash`` when podman-compose >= 1.5 is available so a
    # subsequent ``just start`` / ``podman-compose up -d`` keeps this container untouched.
    labels = [
        f"io.podman.compose.project={project_name}",
        f"com.docker.compose.project={project_name}",
        f"io.podman.compose.service={service}",
        f"com.docker.compose.service={service}",
        "com.docker.compose.container-number=1",
    ]
    compose_files = ["-f", "compose.yml"]
    if dev_mode and override_path.is_file():
        compose_files.extend(["-f", OVERRIDE_FILE])
    hash_env = dict(os.environ)
    hash_env[RUNTIME_VAR] = merged_env[RUNTIME_VAR]
    hash_env[NETWORK_HELPER_DIR_VAR] = merged_env[NETWORK_HELPER_DIR_VAR]
    if WORKSPACE_VAR in merged_env:
        hash_env[WORKSPACE_VAR] = merged_env[WORKSPACE_VAR]
    for key in _passthrough_env_keys(root, compose_files):
        if key in merged_env:
            hash_env[key] = merged_env[key]
    config_hash = _podman_compose_config_hash(
        service,
        project_root=root,
        compose_files=compose_files,
        profiles=sorted(active),
        env=hash_env,
    )
    if config_hash:
        labels.append(f"io.podman.compose.config-hash={config_hash}")
    for label in labels:
        cmd.extend(["--label", label])

    # Note: the recreated container joins the project network directly (not ``pod_<project>``)
    # because Podman forbids ``--network`` and ``-p`` on containers inside a pod.
    top_networks = compose_data.get("networks") or {}
    resolved_networks: list[str] = []
    network_mode = svc.get("network_mode")
    if network_mode:
        mode = _expand_compose_str(str(network_mode), merged_env)
        cmd.extend(["--network", mode])
        if mode not in _BUILTIN_NETWORK_MODES and not mode.startswith(("container:", "service:")):
            resolved_networks.append(mode)
    else:
        raw_nets = svc.get("networks") or []
        net_names = list(raw_nets.keys()) if isinstance(raw_nets, dict) else list(raw_nets)
        for net_key in net_names:
            net_cfg = top_networks.get(net_key) or {}
            if isinstance(net_cfg, dict) and net_cfg.get("name"):
                net_name = _expand_compose_str(str(net_cfg["name"]), merged_env)
            elif isinstance(net_cfg, dict) and net_cfg.get("external"):
                net_name = str(net_key)
            else:
                net_name = f"{project_name}_{net_key}"
            resolved_networks.append(net_name)
            cmd.extend(["--network", net_name, "--network-alias", service])

    # env_file: parse with dotenv semantics (stripping quotes, matching podman-compose)
    # and forward via subprocess env (-e KEY) so secrets stay off argv and quoted values
    # match podman-compose instead of podman --env-file's literal-quote handling.
    raw_env_files = svc.get("env_file") or []
    if isinstance(raw_env_files, (str, dict)):
        raw_env_files = [raw_env_files]
    env_file_vars: dict[str, str] = {}
    for entry in raw_env_files:
        path_str = entry["path"] if isinstance(entry, dict) else str(entry)
        required = entry.get("required", True) if isinstance(entry, dict) else True
        env_path = Path(_expand_compose_str(path_str, merged_env)).expanduser()
        if not env_path.is_absolute():
            env_path = (root / env_path).resolve()
        if env_path.is_file():
            env_file_vars.update(_load_dotenv_map(env_path))
        elif required:
            raise ValueError(f"Required env_file not found for {service!r}: {env_path}")

    # environment: overrides env_file; pass-through keys (value None) forward via
    # subprocess env (-e KEY) ONLY when set, keeping secrets off argv and letting the
    # service's own settings supply defaults for unset keys.
    explicit_env = _norm_env_map(svc.get("environment"))
    run_env = dict(os.environ)
    for key, val in env_file_vars.items():
        if key not in explicit_env:
            run_env[key] = val
            cmd.extend(["-e", key])
    for key, val in explicit_env.items():
        if val is None:
            if key in merged_env:
                run_env[key] = merged_env[key]
                cmd.extend(["-e", key])
            elif key in env_file_vars:
                run_env[key] = env_file_vars[key]
                cmd.extend(["-e", key])
        else:
            expanded = _expand_compose_str(val, merged_env)
            cmd.extend(["-e", f"{key}={expanded}"])

    for port in svc.get("ports") or []:
        cmd.extend(["-p", _expand_compose_str(str(port), merged_env)])

    top_volumes = compose_data.get("volumes") or {}
    for vol in svc.get("volumes") or []:
        resolved_vol = _resolve_volume_spec(
            str(vol),
            project_root=root,
            project_name=project_name,
            named_volumes=top_volumes,
            env=merged_env,
        )
        cmd.extend(["-v", resolved_vol])

    healthcheck = svc.get("healthcheck")
    if isinstance(healthcheck, dict) and healthcheck:
        cmd.extend(_healthcheck_args(healthcheck))

    cmd.append(image)

    command = svc.get("command")
    if isinstance(command, str):
        cmd.extend(shlex.split(_expand_compose_str(command, merged_env)))
    elif isinstance(command, list):
        cmd.extend(_expand_compose_str(str(part), merged_env) for part in command)

    return RecreatePlan(
        service=service,
        project_name=project_name,
        container_name=container_name,
        image=image,
        networks=tuple(resolved_networks),
        run_cmd=cmd,
        run_env=run_env,
    )


def recreate_service(service: str, *, project_root: Path | None = None, check: bool = True) -> int:
    """Recreate exactly one Tier 1 container using plain ``podman``.

    Checks that the image exists before removing the existing container,
    ensures the target network exists, removes only ``container_name``, and
    starts the replacement container with the limits, ``oom_score_adj``,
    volumes, healthcheck and environment defined in ``compose.yml``.
    """
    if not shutil.which("podman"):
        print_error("'podman' not found in PATH.")
        if check:
            sys.exit(1)
        return 1

    root = (project_root or PROJECT_ROOT).resolve()
    try:
        plan = build_recreate_plan(service, project_root=root)
    except ValueError as exc:
        print_error(str(exc))
        if check:
            sys.exit(1)
        return 1

    exists = subprocess.run(
        ["podman", "image", "exists", plan.image],
        cwd=root,
        check=False,
    )
    if exists.returncode != 0:
        print_error(
            f"Image {plan.image!r} is not present locally; refusing to remove "
            f"{plan.container_name!r} without a replacement image."
        )
        if check:
            sys.exit(exists.returncode)
        return exists.returncode

    for net in plan.networks:
        net_check = subprocess.run(
            ["podman", "network", "exists", net],
            cwd=root,
            check=False,
        )
        if net_check.returncode != 0:
            net_create = subprocess.run(
                [
                    "podman",
                    "network",
                    "create",
                    "--label",
                    f"io.podman.compose.project={plan.project_name}",
                    "--label",
                    f"com.docker.compose.project={plan.project_name}",
                    net,
                ],
                cwd=root,
                check=False,
            )
            if net_create.returncode != 0:
                print_error(f"Failed to create Podman network {net!r}.")
                if check:
                    sys.exit(net_create.returncode)
                return net_create.returncode

    rm_res = subprocess.run(
        ["podman", "rm", "-f", "--ignore", plan.container_name],
        cwd=root,
        check=False,
    )
    if rm_res.returncode != 0:
        print_error(f"Failed to remove existing container {plan.container_name!r}.")
        if check:
            sys.exit(rm_res.returncode)
        return rm_res.returncode

    run_res = subprocess.run(
        plan.run_cmd,
        cwd=root,
        env=plan.run_env,
        check=False,
    )
    if run_res.returncode != 0:
        print_error(
            f"Failed to start replacement container {plan.container_name!r} "
            f"(exit code {run_res.returncode})."
        )
        if check:
            sys.exit(run_res.returncode)
    return run_res.returncode


def main(argv: list[str] | None = None) -> int:
    """Command-line interface for single-service operations (``recreate <service>``)."""
    parser = argparse.ArgumentParser(
        prog="python3 scripts/compose.py",
        description="Silvasonic Tier 1 container operations.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser(
        "recreate",
        help="Recreate exactly one Tier 1 container via plain podman without touching others.",
    )
    rec.add_argument(
        "service",
        help="Leaf Tier 1 compose service name (e.g. fleet-agent, gateway, processor)",
    )
    args = parser.parse_args(argv)
    if args.command == "recreate":
        return recreate_service(args.service, check=False)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
