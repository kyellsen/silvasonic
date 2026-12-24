#!/usr/bin/env python3
"""One-time move of a running Stage 1 Silvasonic station to Stage 2, and back.

Runs as ``root`` on a Silvasonic station with the system Python (3.11+,
standard library only).  Every filesystem path is scoped under ``--root``
(default ``/``), external tools are resolved on ``PATH``, and installer
operations delegate to the sibling ``deploy/native/install.py`` as a child
process.

Exit codes:
    0  Success (or already migrated / already rolled back).
    1  A step failed and nothing was rolled back (also unhandled exception).
    2  CLI usage error (JSON on stdout).
    3  Precondition or refusal check failed (this run changed nothing; on a
       refused ``forward`` resume, earlier steps from the interrupted run
       remain on disk and ``recording`` reports the current live state).
    5  ``forward`` failed in steps 8-12 (no Recorder ran) and rolled back to Stage 1 by itself.
    6  ``forward`` failed in steps 8-12 and automatic rollback failed too
       (``recording: false`` in JSON and one plain line on stderr).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import datetime as dt
import fcntl
import grp
import hashlib
import hmac
import importlib.util
import json
import math
import os
import posixpath
import pwd
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, NoReturn

if __name__ == "__main__":
    sys.dont_write_bytecode = True

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 3
EXIT_AUTO_ROLLED_BACK = 5
EXIT_ROLLBACK_FAILED = 6

STATE_DIR_REL = "etc/silvasonic/stage2-migration"
STATE_FILE_REL = f"{STATE_DIR_REL}/state.json"
MIGRATION_LOCK_REL = "run/silvasonic-migrate.lock"
STAGE2_DATA_ROOT = "/var/lib/silvasonic"
STAGE2_RUNTIME_PATH = "/run/silvasonic"
DEFAULT_API_HEALTH_URL = "http://127.0.0.1:8000/api/v1/health"
DEFAULT_INSTALL_TIMEOUT_S = 900.0
DEFAULT_GATEWAY_ADDRESS = ":80"
DEFAULT_GATEWAY_USER = "admin"
FREE_SPACE_MIN_EXTRA_BYTES = 1024 * 1024 * 1024  # 1 GiB
#: Allowance above declared member bytes for ZIP/wheel archive overhead when bounding downloads.
_ARCHIVE_MAX_EXTRA_BYTES = 128 * 1024 * 1024  # 128 MiB
#: Fallback upper cap for an archive download whose manifest members omit ``size_bytes``.
_ARCHIVE_DEFAULT_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

LEFTOVER_RELS: tuple[str, ...] = (
    "etc/systemd/journald.conf.d/60-silvasonic-persistent.conf",
    "etc/systemd/system/silvasonic-network-helper.service.d/10-prototype.conf",
)

#: Explicit allowlist of non-secret Stage 1 .env keys actually read by Stage 2 services.
#: - SILVASONIC_API_WRITES_ENABLED: services/api/src/silvasonic/api/settings.py:156
#: - SILVASONIC_ARCHIVE_BUDGET_BYTES: services/controller/src/silvasonic/controller/seeder.py:505
#: - SILVASONIC_ARCHIVE_BUDGET_START: services/controller/src/silvasonic/controller/seeder.py:506
#: - SILVASONIC_ARCHIVE_BUDGET_END: services/controller/src/silvasonic/controller/seeder.py:507
STATION_ENV_ALLOWLIST: tuple[str, ...] = (
    "SILVASONIC_API_WRITES_ENABLED",
    "SILVASONIC_ARCHIVE_BUDGET_BYTES",
    "SILVASONIC_ARCHIVE_BUDGET_START",
    "SILVASONIC_ARCHIVE_BUDGET_END",
)

#: Non-secret Fleet-Agent settings from services/fleet-agent/src/silvasonic/fleet_agent/settings.py.
#: ``SILVASONIC_FLEET_AGENT_PORT`` and ``SILVASONIC_HEARTBEAT_INTERVAL_S`` are deliberately omitted:
#: ``deploy/native/stage2/systemd/silvasonic-fleet-agent.service`` sets
#: ``SILVASONIC_HEALTH_HTTP_ENABLED=false`` (no listening port, services/fleet-agent/README.md:68)
#: and clears ``SILVASONIC_REDIS_URL=`` (systemd Type=notify/WatchdogSec replaces Redis heartbeats).
FLEET_ENV_NON_SECRET_KEYS: tuple[str, ...] = (
    "SILVASONIC_FLEET_URL",
    "SILVASONIC_FLEET_REPORT_INTERVAL_S",
    "SILVASONIC_FLEET_ALLOW_HTTP",
)
FLEET_TOKEN_KEY = "SILVASONIC_FLEET_TOKEN"

_EXCLUDED_ENV_PREFIXES: tuple[str, ...] = (
    "SILVASONIC_REDIS_",
    "SILVASONIC_GATEWAY_",
    "SILVASONIC_FLEET_",
    "SILVASONIC_CLOUD_REMOTE_",
)
_EXCLUDED_ENV_EXACT: frozenset[str] = frozenset({"SILVASONIC_ENCRYPTION_KEY"})
_SECRET_KEY_SUFFIXES: tuple[str, ...] = (
    "_KEY",
    "_PASS",
    "_PASSWORD",
    "_TOKEN",
    "_SECRET",
    "_HASH",
)

_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_FERNET_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}=$")
_SS_USER_PROC_RE = re.compile(r'\("([^"]+)"')
_PORT_MAPPING_RE = re.compile(r"(?:^|[,\s])(?:[^\s,]*:)?(\d+)->\d+/tcp")
_PODMAN_FORWARDER_PROCS: frozenset[str] = frozenset(
    {"rootlessport", "pasta", "slirp4netns", "conmon", "podman"}
)
_WILDCARD_HOSTS: frozenset[str] = frozenset({"", "*", "0.0.0.0", "::", "[::]"})

FORWARD_STEPS: tuple[str, ...] = (
    "preflight_check",
    "fetch_models",
    "stop_containers",
    "snapshot_database",
    "move_leftovers",
    "ensure_station_user",
    "write_credentials",
    "stop_recorders",
    "move_data_dir",
    "write_station_env",
    "install_stage2_nostart",
    "start_and_verify_recorders",
    "activate_stage2_services",
    "verify_stage2",
)

_AUTO_ROLLBACK_STEPS: frozenset[str] = frozenset(
    {
        "stop_recorders",
        "move_data_dir",
        "write_station_env",
        "install_stage2_nostart",
        "start_and_verify_recorders",
    }
)

_INSTALL_SCRIPT = Path(__file__).resolve().with_name("install.py")
_RECORDER_CHECK_SCRIPT = Path(__file__).resolve().with_name("recorder_check.py")


def _load_install_module() -> Any:
    """Import sibling ``deploy/native/install.py`` cleanly, even under ``python3 -I``."""
    existing = sys.modules.get("install")
    if existing is not None:
        mod_file = getattr(existing, "__file__", None)
        if mod_file and Path(mod_file).resolve() == _INSTALL_SCRIPT:
            return existing
    spec = importlib.util.spec_from_file_location("install", _INSTALL_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load sibling installer at {_INSTALL_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["install"] = module
    prev_dwb = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        if __name__ != "__main__":
            sys.dont_write_bytecode = prev_dwb
    return module


def _load_recorder_check_module(
    root: Path | None = None,
    release_id: str | None = None,
) -> Any:
    """Lazily import shared ``deploy/native/recorder_check.py`` under ``python3 -I``."""
    return _install._load_recorder_check_module(root=root, release_id=release_id)


_install = _load_install_module()

#: Process-local set of secret literals seen in this run so none can leak.
_RUNTIME_SECRETS: set[str] = set()
#: Active Stage 2 credential values (encryption key, gateway hash, fleet token) — always blocked.
_ACTIVE_CREDENTIAL_SECRETS: set[str] = set()
#: Known structural host values (paths, OS users, unit names, release ids) allowed on argv.
_STRUCTURAL_ARGV_VALUES: set[str] = set()

_ACTIVE_CREDENTIAL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SILVASONIC_ENCRYPTION_KEY",
        "SILVASONIC_GATEWAY_PASSWORD_HASH",
        "SILVASONIC_FLEET_TOKEN",
    }
)

#: Exhaustive allowlist of structural fields permitted in state.json (zero secrets by construction).
#: Only ``last_error`` carries free text, and callers redact it before storing.
_STATE_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "direction",
        "status",
        "started_at",
        "completed_at",
        "rolled_back_at",
        "begun_steps",
        "completed_steps",
        "rollback_begun_steps",
        "rollback_completed_steps",
        "failed_step",
        "last_error",
        "recording",
        "recording_gap_s",
        "recorders_stopped_wall_s",
        "recorders_resumed_wall_s",
        "old_data_host",
        "old_data_uid",
        "old_data_gid",
        "old_data_user",
        "old_data_group",
        "old_data_dev",
        "old_data_ino",
        "old_repo_host",
        "container_user",
        "container_uid",
        "station_user",
        "station_uid",
        "station_gid",
        "station_group",
        "created_station_user",
        "created_station_group",
        "stage1_release",
        "target_release",
        "stage1_runtime_path",
        "stage1_station_env_content",
        "stage1_station_env_mode",
        "stage1_env_backup_name",
        "carried_over_env_keys",
        "gateway_address",
        "gateway_address_arg",
        "user_version",
        "db_mode",
        "active_recorders",
        "recorder_instances",
        "existing_recorder_configs",
        "network_helper_enabled_before",
        "network_helper_active_before",
        "caddy_enabled_before",
        "caddy_active_before",
        "container_service_enabled_before",
        "container_service_active_before",
        "container_user_linger_enabled_before",
        "container_user_linger_disabled",
        "stage1_images",
        "pre_existing_target_dir",
        "pre_existing_target_network_helper",
        "pre_existing_credentials_dir",
        "pre_existing_encryption_key",
        "encryption_key_sha256",
        "snapshot_path",
        "snapshot_created_at",
        "snapshot_dev",
        "snapshot_ino",
        "models_cache_path",
        "moved_leftovers",
        "written_credential_files",
        "preexisting_credential_backups",
        "move_data_started",
        "data_dir_renamed",
        "had_target_network_helper_migrating",
        "ownership_changed",
        "recorder_dropins_dir_existed",
        "recorder_dropins_backup",
        "restored_recorder_dropins",
        "controller_status_before_mtime_ns",
        "step12_started_wall_s",
        "installer_rolled_back",
        "database_restored",
        "db_restore_pending",
        "db_restore_owner",
        "set_aside_name",
        "set_aside_wal_name",
        "set_aside_shm_name",
        "set_aside_path",
    }
)

_HELP_EPILOG = """exit codes:
  0  ok (or already migrated / already rolled back)
  1  a step failed and nothing was rolled back (also unhandled exception)
  2  CLI usage error (JSON on stdout)
  3  precondition failed; nothing changed
  5  forward failed in steps 8-12 (while no Recorder ran) and rolled back to Stage 1 automatically
  6  forward failed in steps 8-12 and automatic rollback failed too
"""


class MigrateError(RuntimeError):
    """Structured migration error carrying a documented exit code and extra JSON fields."""

    def __init__(self, code: int, message: str, extra: dict[str, Any] | None = None) -> None:
        """Initialize migration error with exit code, message, and optional extra fields."""
        super().__init__(message)
        self.code = code
        self.extra: dict[str, Any] = extra or {}


class _ArgvSecretGuardError(MigrateError):
    """Raised when the internal argv secret guard blocks a child command."""


class _MigrationInterruptedError(Exception):
    """Raised at safe checkpoints when SIGINT or SIGTERM arrives during ``forward``."""


_INTERRUPT_SIGNAL: list[str | None] = [None]
_SUPPRESS_INTERRUPT: list[bool] = [False]


def _check_interrupted() -> None:
    """Raise ``_MigrationInterruptedError`` at a safe checkpoint if a signal was recorded."""
    if _SUPPRESS_INTERRUPT[0]:
        return
    sig_name = _INTERRUPT_SIGNAL[0]
    if sig_name is not None:
        raise _MigrationInterruptedError(f"interrupted by {sig_name}")


def _poll_sleep() -> None:
    """Sleep one polling interval while checking for recorded interrupt signals."""
    _check_interrupted()
    time.sleep(_POLL_INTERVAL_S)
    _check_interrupted()


@contextlib.contextmanager
def _forward_signal_guard() -> Any:
    """Ignore SIGHUP and record SIGINT/SIGTERM without raising inside the signal handler.

    Signal handlers in ``deploy/native/*.py`` must only record the signal and return (never raise).
    Yields a callable ``suppress_for_rollback()`` that suppresses recorded signals while automatic
    rollback restores Stage 1.
    """
    _INTERRUPT_SIGNAL[0] = None
    _SUPPRESS_INTERRUPT[0] = False
    prev_handlers: dict[int, Any] = {}

    def _handle_interrupt(signum: int, _frame: Any) -> None:
        if _SUPPRESS_INTERRUPT[0]:
            return
        if _INTERRUPT_SIGNAL[0] is None:
            _INTERRUPT_SIGNAL[0] = signal.Signals(signum).name

    def _suppress_for_rollback() -> None:
        _SUPPRESS_INTERRUPT[0] = True
        _INTERRUPT_SIGNAL[0] = None

    try:
        if hasattr(signal, "SIGHUP"):
            prev_handlers[int(signal.SIGHUP)] = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        prev_handlers[int(signal.SIGINT)] = signal.signal(signal.SIGINT, _handle_interrupt)
        prev_handlers[int(signal.SIGTERM)] = signal.signal(signal.SIGTERM, _handle_interrupt)
    except ValueError:
        yield _suppress_for_rollback
        return

    try:
        yield _suppress_for_rollback
    finally:
        _INTERRUPT_SIGNAL[0] = None
        _SUPPRESS_INTERRUPT[0] = False
        for sig_num, prev_handler in prev_handlers.items():
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig_num, prev_handler)


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors flow through the JSON error boundary."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise MigrateError(EXIT_USAGE, message)


def _is_secret_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in _EXCLUDED_ENV_EXACT:
        return True
    if any(upper.endswith(suffix) for suffix in _SECRET_KEY_SUFFIXES):
        return True
    return bool(_install._SECRET_ENV_KEY_RE.search(key))


def _register_secret(value: str, *, active_credential: bool = False) -> None:
    cleaned = value.strip()
    if len(cleaned) < 4:
        return
    if cleaned.lower() in _install._NON_SECRET_LITERAL_STOPWORDS:
        return
    _RUNTIME_SECRETS.add(cleaned)
    if active_credential:
        _ACTIVE_CREDENTIAL_SECRETS.add(cleaned)


def _register_structural_argv(value: Any) -> None:
    """Register a known structural host token (path, OS username, unit name, release id)."""
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _register_structural_argv(item)
        return
    if isinstance(value, Path):
        text = str(value).strip()
    elif isinstance(value, str):
        text = value.strip()
    else:
        return
    if text:
        _STRUCTURAL_ARGV_VALUES.add(text)


def _register_structural_state(state: dict[str, Any]) -> None:
    for key in (
        "old_data_host",
        "old_repo_host",
        "container_user",
        "old_data_user",
        "station_user",
        "stage1_release",
        "target_release",
        "snapshot_path",
        "models_cache_path",
        "active_recorders",
        "recorder_instances",
    ):
        _register_structural_argv(state.get(key))


def _collect_all_secrets(root: Path | None) -> list[str]:
    found: set[str] = set(_RUNTIME_SECRETS)
    found.update(_ACTIVE_CREDENTIAL_SECRETS)
    found.update(_install._collect_env_secrets(root))
    found.update(_install._collect_credential_secrets(root))
    return sorted((s for s in found if s), key=len, reverse=True)


def _collect_active_credential_secrets(root: Path | None) -> list[str]:
    found: set[str] = set(_ACTIVE_CREDENTIAL_SECRETS)
    found.update(_install._collect_credential_secrets(root))
    return sorted((s for s in found if s), key=len, reverse=True)


def _redact_text(text: str, *, root: Path | None = None) -> str:
    """Scrub every tracked secret and secret pattern from ``text``."""
    return str(_install._redact_text_with_literals(text, _collect_all_secrets(root)))


def _redact_json(obj: Any, *, root: Path | None = None) -> Any:
    """Recursively scrub secrets from an output JSON structure (never used on ``state.json``)."""
    full_literals = _collect_all_secrets(root)
    cred_literals = _collect_active_credential_secrets(root)
    structural_keys = set(_install._STRUCTURED_INSTALLER_JSON_KEYS) | {
        "snapshot_path",
        "set_aside_path",
        "set_aside_wal_path",
        "set_aside_shm_path",
        "old_data",
        "old_data_host",
        "old_repo",
        "old_repo_host",
        "leftovers",
        "state_file",
        "active_recorders",
        "recorder_instances",
        "current_release",
        "target_release",
        "stage1_release",
        "previous_release",
        "restored_recorder_dropins",
        "station_user",
        "container_user",
        "old_data_user",
        "user",
        "name",
        "group",
    }

    def _walk(node: Any, *, structural: bool = False) -> Any:
        if isinstance(node, str):
            literals = cred_literals if structural else full_literals
            return _install._redact_text_with_literals(node, literals)
        if isinstance(node, list):
            return [_walk(item, structural=structural) for item in node]
        if isinstance(node, tuple):
            return [_walk(item, structural=structural) for item in node]
        if isinstance(node, dict):
            return {
                k: _walk(v, structural=structural or (k in structural_keys))
                for k, v in node.items()
            }
        return node

    return _walk(obj)


_TOOL_FIXED_ARGV_TOKENS: frozenset[str] = frozenset(
    {
        "systemctl",
        "is-active",
        "is-enabled",
        "list-units",
        "list-unit-files",
        "stop",
        "start",
        "restart",
        "enable",
        "disable",
        "reenable",
        "daemon-reload",
        "show",
        "show-environment",
        "--user",
        "--now",
        "--no-legend",
        "--no-pager",
        "--plain",
        "--type=service",
        "--state=activating,reloading,deactivating,failed",
        "--state=enabled",
        "loginctl",
        "show-user",
        "Linger",
        "--value",
        "disable-linger",
        "enable-linger",
        "silvasonic-recorder@*.service",
        "silvasonic.target",
        "silvasonic.service",
        "caddy.service",
        "silvasonic-network-helper.service",
        "silvasonic-controller.service",
        "silvasonic-database-migrate.service",
        "systemd-journald",
        "ss",
        "-tlnpH",
        "runuser",
        "-u",
        "--",
        "env",
        "podman",
        "ps",
        "images",
        "-a",
        "-q",
        "--format",
        "{{.Names}}",
        "{{.ID}}",
        "{{.Names}}\t{{.Ports}}",
        "{{.Names}}\t{{.Image}}",
        "{{.Repository}}:{{.Tag}}",
        "{{.Repository}}:{{.Tag}}\t{{.ID}}",
        "useradd",
        "--root",
        "--system",
        "-g",
        "--user-group",
        "--no-create-home",
        "--home-dir",
        STAGE2_DATA_ROOT,
        "--shell",
        "/usr/sbin/nologin",
        "-I",
        "-B",
        "-c",
        "install",
        "rollback",
        "start-all",
        "--no-start",
        "--no-start-target",
        "--containers-stopped",
        "--offline-models",
        "--models-cache",
        "--allow-model-download",
        "--check-timeout",
        "--install-timeout",
        "--station-user",
        "--json",
        "-p",
        "MainPID",
        "ActiveState",
        "SubState",
        "ExecStart",
    }
)
_NUMERIC_ARG_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _is_structural_arg(arg: str) -> bool:
    if arg in _TOOL_FIXED_ARGV_TOKENS:
        return True
    if arg in (
        sys.executable,
        str(_INSTALL_SCRIPT),
        _SQLITE_SNAPSHOT_HELPER,
        _SQLITE_SNAPSHOT_VERIFY_HELPER,
    ):
        return True
    if arg.startswith(
        ("XDG_RUNTIME_DIR=/run/user/", "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/")
    ):
        return True
    if arg.startswith("silvasonic-recorder@") and arg.endswith(".service"):
        return True
    if _NUMERIC_ARG_RE.fullmatch(arg):
        return True
    if arg in _STRUCTURAL_ARGV_VALUES:
        return True
    for base in _STRUCTURAL_ARGV_VALUES:
        if base.startswith("/") and arg.startswith(base.rstrip("/") + "/"):
            return True
    return False


def _assert_no_secret_in_argv(argv: list[str]) -> None:
    for arg in argv:
        for secret in _ACTIVE_CREDENTIAL_SECRETS:
            if secret and secret in arg:
                raise _ArgvSecretGuardError(
                    EXIT_ERROR,
                    "internal guard refused to pass a secret value in child command arguments",
                )
        if _is_structural_arg(arg):
            continue
        for secret in _RUNTIME_SECRETS:
            if secret and secret in arg:
                raise _ArgvSecretGuardError(
                    EXIT_ERROR,
                    "internal guard refused to pass a secret value in child command arguments",
                )


def _run_cmd(
    argv: list[str],
    *,
    timeout: float = 60.0,
    input_text: str | None = None,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an external command on ``PATH``, never passing secrets on argv."""
    _assert_no_secret_in_argv(argv)
    _check_interrupted()
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
    except FileNotFoundError as exc:
        raise MigrateError(EXIT_ERROR, f"required command not found on PATH: {argv[0]}") from exc

    with proc:
        if input_text is not None and proc.stdin is not None:
            with contextlib.suppress(BrokenPipeError, OSError):
                proc.stdin.write(input_text)
            with contextlib.suppress(OSError):
                proc.stdin.close()
            proc.stdin = None

        deadline = time.monotonic() + timeout
        stdout_text = ""
        stderr_text = ""
        while True:
            _check_interrupted()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with contextlib.suppress(OSError):
                    proc.kill()
                proc.communicate()
                raise MigrateError(EXIT_ERROR, f"command timed out after {timeout}s: {argv[0]}")
            slice_s = min(0.1, remaining)
            try:
                stdout_text, stderr_text = proc.communicate(timeout=slice_s)
                break
            except subprocess.TimeoutExpired:
                if not _SUPPRESS_INTERRUPT[0] and _INTERRUPT_SIGNAL[0] is not None:
                    with contextlib.suppress(OSError):
                        proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(OSError):
                            proc.kill()
                        proc.wait()
                    for stream in (proc.stdout, proc.stderr):
                        if stream is not None:
                            with contextlib.suppress(OSError):
                                stream.close()
                    _check_interrupted()
        return subprocess.CompletedProcess(
            args=argv,
            returncode=proc.returncode if proc.returncode is not None else 1,
            stdout=stdout_text,
            stderr=stderr_text,
        )


def _run_user_session(
    user: str,
    uid: int,
    cmd: list[str],
    *,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    """Run a user-session command (``systemctl --user``, ``podman``) strictly via ``runuser``."""
    _register_structural_argv(user)
    full = [
        "runuser",
        "-u",
        user,
        "--",
        "env",
        f"XDG_RUNTIME_DIR=/run/user/{uid}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
        *cmd,
    ]
    return _run_cmd(full, timeout=timeout)


def _is_valid_encryption_key(value: str) -> bool:
    """Return True iff ``value`` is canonical url-safe base64 of 32 bytes (Fernet key)."""
    if not _FERNET_KEY_RE.match(value):
        return False
    try:
        decoded = base64.urlsafe_b64decode(value.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as _exc:
        return False
    return len(decoded) == 32 and base64.urlsafe_b64encode(decoded).decode("ascii") == value


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse ``.env`` text according to M4 rules.

    Commented and blank lines are ignored.  For each ``KEY=VALUE`` setting,
    at most one pair of matching surrounding single or double quotes is removed
    and nothing else is altered.  Secret values are immediately registered in
    ``_RUNTIME_SECRETS`` so they are never emitted anywhere.
    """
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        raw_key, raw_val = line.split("=", 1)
        key = raw_key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if not key:
            continue
        val_stripped = raw_val.strip()
        if (
            len(val_stripped) >= 2
            and val_stripped[0] == val_stripped[-1]
            and val_stripped[0]
            in (
                "'",
                '"',
            )
        ):
            unwrapped = val_stripped[1:-1]
        else:
            unwrapped = val_stripped
        if _is_secret_env_key(key):
            is_active_cred = key.upper() in _ACTIVE_CREDENTIAL_ENV_KEYS
            _register_secret(val_stripped, active_credential=is_active_cred)
            _register_secret(unwrapped, active_credential=is_active_cred)
        parsed[key] = unwrapped
    return parsed


def _parse_passwd_entries(passwd_path: Path) -> list[tuple[str, int, int]]:
    entries: list[tuple[str, int, int]] = []
    for raw_line in passwd_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 4:
            continue
        try:
            entries.append((parts[0], int(parts[2]), int(parts[3])))
        except ValueError as _exc:
            continue
    return entries


def _parse_group_entries(group_path: Path) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    for raw_line in group_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 3:
            continue
        try:
            entries.append((parts[0], int(parts[2])))
        except ValueError as _exc:
            continue
    return entries


def _lookup_user(root: Path, username: str) -> tuple[int, int, str] | None:
    """Resolve ``username`` to ``(uid, gid, group_name)`` under ``root`` or host."""
    passwd_path = root / "etc" / "passwd"
    if root != Path("/") and passwd_path.is_file():
        for name, uid, gid in _parse_passwd_entries(passwd_path):
            if name == username:
                group_name = _lookup_gid(root, gid) or str(gid)
                return uid, gid, group_name
        return None
    try:
        pw = pwd.getpwnam(username)
    except KeyError:
        return None
    group_name = _lookup_gid(root, pw.pw_gid) or str(pw.pw_gid)
    return pw.pw_uid, pw.pw_gid, group_name


def _lookup_uid(root: Path, uid: int) -> tuple[str, int, str] | None:
    """Resolve numeric ``uid`` to ``(user_name, gid, group_name)`` under ``root`` or host."""
    passwd_path = root / "etc" / "passwd"
    if root != Path("/") and passwd_path.is_file():
        for name, entry_uid, gid in _parse_passwd_entries(passwd_path):
            if entry_uid == uid:
                group_name = _lookup_gid(root, gid) or str(gid)
                return name, gid, group_name
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return None
    group_name = _lookup_gid(root, pw.pw_gid) or str(pw.pw_gid)
    return pw.pw_name, pw.pw_gid, group_name


def _lookup_group(root: Path, groupname: str) -> int | None:
    """Resolve ``groupname`` to numeric ``gid`` under ``root`` or host."""
    group_path = root / "etc" / "group"
    if root != Path("/") and group_path.is_file():
        for name, gid in _parse_group_entries(group_path):
            if name == groupname:
                return gid
        return None
    try:
        return grp.getgrnam(groupname).gr_gid
    except KeyError:
        return None


def _lookup_gid(root: Path, gid: int) -> str | None:
    """Resolve numeric ``gid`` to group name under ``root`` or host."""
    group_path = root / "etc" / "group"
    if root != Path("/") and group_path.is_file():
        for name, entry_gid in _parse_group_entries(group_path):
            if entry_gid == gid:
                return name
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return None


def _resolve_host_path(root: Path, raw: str | Path) -> str:
    """Normalize an absolute host POSIX path, scoping rooted inputs strictly under ``root``."""
    p = Path(raw)
    if root != Path("/"):
        with contextlib.suppress(ValueError):
            rel = p.relative_to(root)
            return posixpath.normpath("/" + rel.as_posix().lstrip("/"))
        with contextlib.suppress(ValueError, OSError):
            rel = p.resolve().relative_to(root.resolve())
            return posixpath.normpath("/" + rel.as_posix().lstrip("/"))
    cleaned = str(p).strip()
    if not cleaned.startswith("/"):
        raise MigrateError(EXIT_USAGE, f"expected an absolute path, got {raw!r}")
    return posixpath.normpath(cleaned)


def _resolve_old_repo(root: Path, old_repo: Path) -> tuple[str, Path]:
    """Resolve ``--old-repo`` strictly under ``root`` like every other host path."""
    host_path = _resolve_host_path(root, old_repo)
    return host_path, _install.under_root(root, host_path)


def _state_old_repo_dir(root: Path, state: dict[str, Any]) -> Path:
    """Return the ``--root``-scoped Stage 1 repository path recorded in ``state``."""
    raw = state.get("old_repo_host") or state.get("old_repo_dir")
    if not isinstance(raw, str) or not raw:
        raise MigrateError(EXIT_ERROR, "migration state.json is missing old_repo_host")
    host_path = _resolve_host_path(root, raw)
    return _install.under_root(root, host_path)


def _path_st_dev(path: Path) -> int:
    """Return ``st_dev`` for ``path`` or its nearest existing ancestor."""
    cur = path
    while not cur.exists():
        if cur.parent == cur:
            break
        cur = cur.parent
    return os.stat(cur).st_dev


def _disk_free_bytes(path: Path) -> int:
    """Return available free bytes on the filesystem containing ``path``."""
    cur = path
    while not cur.exists():
        if cur.parent == cur:
            break
        cur = cur.parent
    return shutil.disk_usage(cur).free


def _database_total_bytes(db_path: Path) -> int:
    total = 0
    for candidate in (db_path, db_path.with_name(db_path.name + "-wal")):
        with contextlib.suppress(OSError):
            st = os.lstat(candidate)
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def _parse_gateway_address(address: str) -> tuple[str, int]:
    """Parse a Caddy site address (e.g. ``:80``, ``127.0.0.1:8080``, ``[::]:8080``)."""
    cleaned = address.strip()
    if not cleaned or any(ch in cleaned for ch in ("\n", "\r", "\t", " ", "'", '"')):
        raise ValueError(f"invalid gateway address: {address!r}")
    work = cleaned
    for scheme in ("http://", "https://"):
        if work.startswith(scheme):
            work = work[len(scheme) :]
            break
    if "/" in work:
        raise ValueError(f"gateway address must not include a path: {address!r}")
    if work.startswith("["):
        if "]:" not in work:
            raise ValueError(f"IPv6 gateway address must include ':port': {address!r}")
        host_part, port_str = work.rsplit("]:", 1)
        host = host_part[1:]
    elif ":" in work:
        host, port_str = work.rsplit(":", 1)
    else:
        raise ValueError(f"gateway address must include ':port': {address!r}")
    if not port_str.isdigit():
        raise ValueError(f"invalid gateway port in {address!r}")
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError(f"gateway port out of range in {address!r}")
    return host, port


def _parse_ss_local_addr(token: str) -> tuple[str, int] | None:
    """Parse ``ss`` Local Address:Port token into ``(host, port)``."""
    if ":" not in token:
        return None
    host_raw, port_str = token.rsplit(":", 1)
    if not port_str.isdigit():
        return None
    port = int(port_str)
    host = host_raw.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "%" in host:
        host = host.split("%", 1)[0]
    return host, port


def _hosts_conflict(host_a: str, host_b: str) -> bool:
    if host_a in _WILDCARD_HOSTS or host_b in _WILDCARD_HOSTS:
        return True
    return host_a == host_b


def _get_old_gateway_ports(container_user: str, container_uid: int) -> set[int]:
    """Query running ``silvasonic-gateway`` published host ports through ``runuser``."""
    ports: set[int] = set()
    if shutil.which("podman") is None or shutil.which("runuser") is None:
        return ports
    try:
        proc = _run_user_session(
            container_user,
            container_uid,
            ["podman", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
            timeout=15.0,
        )
    except MigrateError:
        return ports
    if proc.returncode != 0:
        return ports
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split("\t", 1)
        if not parts:
            continue
        name = parts[0].strip()
        port_spec = parts[1].strip() if len(parts) > 1 else ""
        if name == "silvasonic-gateway":
            for match in _PORT_MAPPING_RE.finditer(port_spec):
                ports.add(int(match.group(1)))
    return ports


def _check_listening_conflicts(
    gateway_address: str,
    *,
    container_user: str | None,
    container_uid: int | None,
    caddy_service_active: bool = False,
) -> tuple[list[str], bool]:
    """Return ``(conflicts, caddy_service_on_addr)`` for listeners on ``gateway_address``."""
    host, port = _parse_gateway_address(gateway_address)
    if shutil.which("ss") is None:
        return ["'ss' binary not found on PATH; cannot verify listening sockets"], False
    proc = _run_cmd(["ss", "-tlnpH"], timeout=15.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return [f"'ss -tlnpH' failed: {detail}"], False

    gateway_ports: set[int] = (
        _get_old_gateway_ports(container_user, container_uid)
        if container_user is not None and container_uid is not None
        else set()
    )
    conflicts: list[str] = []
    caddy_on_addr = False
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("State"):
            continue
        fields = line.split()
        if len(fields) < 4:
            continue
        if fields[0].upper() != "LISTEN":
            continue
        parsed = _parse_ss_local_addr(fields[3])
        if parsed is None:
            continue
        listen_host, listen_port = parsed
        if listen_port != port or not _hosts_conflict(host, listen_host):
            continue
        proc_names = _SS_USER_PROC_RE.findall(line)
        is_old_gateway = (
            listen_port in gateway_ports
            and bool(proc_names)
            and all(name in _PODMAN_FORWARDER_PROCS for name in proc_names)
        )
        is_active_caddy = (
            caddy_service_active
            and bool(proc_names)
            and all(name == "caddy" for name in proc_names)
        )
        if is_active_caddy:
            caddy_on_addr = True
            continue
        if not is_old_gateway:
            proc_desc = ",".join(proc_names) if proc_names else "unknown process"
            conflicts.append(f"{fields[3]} ({proc_desc})")
    return conflicts, caddy_on_addr


def _required_model_space_bytes(
    old_data_dir: Path,
    effective_cache: Path,
    *,
    pending_install_bytes: int,
    pending_download_bytes: int,
) -> tuple[int, int]:
    """Return ``(data_fs_bytes, cache_fs_bytes)`` needed for pending model downloads and installs.

    Shared by ``check`` (precondition 5) and ``forward`` (post-fetch re-check) so both reserve
    the exact same free space for manifest models.
    """
    same_cache_fs = True
    if pending_download_bytes > 0:
        with contextlib.suppress(OSError):
            same_cache_fs = _path_st_dev(effective_cache) == _path_st_dev(old_data_dir)
    if same_cache_fs:
        return pending_install_bytes + pending_download_bytes, 0
    return pending_install_bytes, pending_download_bytes


def _verify_cached_model_readonly(models_cache: Path | None, asset: Any) -> bool:
    """Return True iff ``asset`` is present and hash-verified in ``models_cache`` (read-only).

    Dispatches strictly on ``asset.archive_url is None`` to match ``install.py`` offline cache
    resolution: archive-backed assets require the verified archive in ``models_cache`` and are
    never satisfied by a loose extracted member file.
    """
    if models_cache is None or not models_cache.is_dir():
        return False

    if asset.archive_url is None:
        direct = _install._find_cached_direct(models_cache, asset)
        if direct is None:
            return False
        try:
            size, digest = _install._file_size_and_sha256(direct, max_bytes=asset.size_bytes)
        except (OSError, _install.InstallerError) as _exc:
            return False
        return digest == asset.sha256 and (asset.size_bytes is None or size == asset.size_bytes)

    if not asset.archive_member:
        return False
    try:
        archive_name = _install._archive_filename(asset.archive_url)
    except _install.InstallerError as _exc:
        return False
    cached_archive = _install._find_cached_archive(models_cache, archive_name)
    if cached_archive is None:
        return False
    try:
        if asset.archive_sha256 is not None:
            _, arch_sha = _install._file_size_and_sha256(cached_archive)
            if arch_sha != asset.archive_sha256:
                return False
        with zipfile.ZipFile(cached_archive, "r") as zf:
            info = _install._verify_archive_member_info(
                zf,
                asset.archive_member,
                cached_archive.name,
                expected_size_bytes=asset.size_bytes,
            )
            hasher = hashlib.sha256()
            total = 0
            with zf.open(info, "r") as fh:
                while True:
                    chunk = fh.read(_install._MODEL_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if asset.size_bytes is not None and total > asset.size_bytes:
                        return False
                    hasher.update(chunk)
            return hasher.hexdigest() == asset.sha256 and (
                asset.size_bytes is None or total == asset.size_bytes
            )
    except (OSError, zipfile.BadZipFile, _install.InstallerError) as _exc:
        return False


def _load_state(root: Path) -> dict[str, Any] | None:
    """Read ``<root>/etc/silvasonic/stage2-migration/state.json`` if present."""
    state_path = root / STATE_FILE_REL
    if not state_path.is_file() or state_path.is_symlink():
        return None
    try:
        doc = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError(
            EXIT_ERROR,
            f"unreadable migration state file {state_path}: {exc}",
            extra={"failed_step": "load_state"},
        ) from exc
    if not isinstance(doc, dict):
        raise MigrateError(
            EXIT_ERROR,
            f"migration state file {state_path} is not a JSON object",
            extra={"failed_step": "load_state"},
        )
    _register_structural_state(doc)
    return doc


def _is_already_migrated(root: Path) -> tuple[bool, dict[str, Any] | None, str | None]:
    state = _load_state(root)
    try:
        current = _install._read_symlink_release(root, _install._CURRENT_REL)
    except _install.InstallerError:
        return False, state, None
    if (
        state is not None
        and state.get("status") == "completed"
        and current is not None
        and _install.is_stage2_release_dir(root / _install._RELEASES_REL / current)
    ):
        return True, state, current
    return False, state, current


def _list_non_active_recorder_units() -> list[tuple[str, str]]:
    """Return ``(unit, state)`` for Recorder units in activating/reloading/deactivating/failed."""
    proc = _run_cmd(
        [
            "systemctl",
            "list-units",
            "--type=service",
            "--state=activating,reloading,deactivating,failed",
            "--no-legend",
            "--no-pager",
            "--plain",
            _install._RECORDER_UNIT_GLOB,
        ],
        timeout=15.0,
    )
    if proc.returncode != 0:
        return []
    found: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].startswith("silvasonic-recorder@"):
            found.append((parts[0], parts[2]))
    return found


def _read_proc_uid(root: Path, pid: int) -> int | None:
    """Read effective UID from ``<root>/proc/<pid>/status``, or None if unavailable."""
    if pid <= 0:
        return None
    status_file = root / "proc" / str(pid) / "status"
    try:
        text = status_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as _exc:
        return None
    for line in text.splitlines():
        if line.startswith("Uid:"):
            parts = line.split()
            if len(parts) >= 3:
                try:
                    return int(parts[2])
                except ValueError:
                    return None
    return None


def _is_unit_active(unit: str) -> bool:
    proc = _run_cmd(["systemctl", "is-active", unit], timeout=15.0)
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def _is_unit_enabled(unit: str) -> bool:
    proc = _run_cmd(["systemctl", "is-enabled", unit], timeout=15.0)
    return proc.returncode == 0 and proc.stdout.strip() in ("enabled", "enabled-runtime")


def _query_user_linger_enabled(root: Path, container_user: str) -> bool:
    """Return True iff systemd user lingering is currently enabled for ``container_user``."""
    if shutil.which("loginctl") is not None:
        try:
            _register_structural_argv([container_user])
            proc = _run_cmd(
                ["loginctl", "show-user", container_user, "-p", "Linger", "--value"],
                timeout=15.0,
            )
            if proc.returncode == 0:
                return proc.stdout.strip().lower() == "yes"
        except _ArgvSecretGuardError:
            raise
        except MigrateError:
            pass
    linger_file = root / "var" / "lib" / "systemd" / "linger" / container_user
    return linger_file.is_file() and not linger_file.is_symlink()


def _list_other_enabled_user_units(container_user: str, container_uid: int) -> list[str] | None:
    """Return sorted enabled user units other than ``silvasonic.service``, or None on error."""
    if shutil.which("runuser") is None:
        return None
    try:
        proc = _run_user_session(
            container_user,
            container_uid,
            [
                "systemctl",
                "--user",
                "list-unit-files",
                "--state=enabled",
                "--no-legend",
                "--no-pager",
                "--plain",
            ],
            timeout=15.0,
        )
    except _ArgvSecretGuardError:
        raise
    except MigrateError:
        return None
    if proc.returncode != 0:
        return None
    others: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split()
        if not parts:
            continue
        unit_name = parts[0].strip()
        if unit_name and unit_name != "silvasonic.service":
            others.add(unit_name)
    return sorted(others)


def _wait_for_user_manager(
    container_user: str,
    container_uid: int,
    *,
    timeout_s: float = 30.0,
) -> tuple[bool, str]:
    """Wait until ``user@<uid>.service`` responds on its bus after ``loginctl enable-linger``."""
    deadline = time.monotonic() + max(1.0, timeout_s)
    last_err = "user manager not ready"
    while True:
        remaining = max(1.0, deadline - time.monotonic())
        try:
            proc = _run_user_session(
                container_user,
                container_uid,
                ["systemctl", "--user", "show-environment"],
                timeout=min(10.0, remaining),
            )
            if proc.returncode == 0:
                return True, "ok"
            last_err = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        except _ArgvSecretGuardError:
            raise
        except MigrateError as exc:
            last_err = str(exc)
        if time.monotonic() >= deadline:
            return False, last_err
        _poll_sleep()


def _disable_user_linger_if_unused(
    state: dict[str, Any],
    warnings: list[str],
) -> None:
    """Disable lingering for the old container user after Stage 2 verification if unused."""
    if not state.get("container_user_linger_enabled_before"):
        return
    c_user = state.get("container_user")
    c_uid = state.get("container_uid")
    if not isinstance(c_user, str) or not c_user or c_uid is None:
        return
    other_units = _list_other_enabled_user_units(c_user, int(c_uid))
    if other_units is None:
        warnings.append(
            f"leaving user lingering enabled for {c_user}: could not list enabled user units"
        )
        return
    if other_units:
        shown = ", ".join(other_units[:5])
        if len(other_units) > 5:
            shown += f", ... (+{len(other_units) - 5} more)"
        warnings.append(
            f"leaving user lingering enabled for {c_user}: other enabled user unit(s) "
            f"present ({shown})"
        )
        return
    if shutil.which("loginctl") is None:
        warnings.append(
            f"leaving user lingering enabled for {c_user}: 'loginctl' not found on PATH"
        )
        return
    _register_structural_argv([c_user])
    proc = _run_cmd(["loginctl", "disable-linger", c_user], timeout=30.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        warnings.append(f"failed to disable user lingering for {c_user}: {detail}")
        return
    state["container_user_linger_disabled"] = True


def _query_user_container_service(container_user: str, container_uid: int) -> dict[str, Any]:
    enabled = False
    active = False
    if shutil.which("runuser") is not None:
        try:
            en_proc = _run_user_session(
                container_user,
                container_uid,
                ["systemctl", "--user", "is-enabled", "silvasonic.service"],
                timeout=15.0,
            )
            enabled = en_proc.returncode == 0 and en_proc.stdout.strip() in (
                "enabled",
                "enabled-runtime",
            )
            ac_proc = _run_user_session(
                container_user,
                container_uid,
                ["systemctl", "--user", "is-active", "silvasonic.service"],
                timeout=15.0,
            )
            active = ac_proc.returncode == 0 and ac_proc.stdout.strip() == "active"
        except _ArgvSecretGuardError:
            raise
        except MigrateError:
            pass
    return {
        "unit": "silvasonic.service",
        "user": container_user,
        "enabled": enabled,
        "active": active,
    }


def _strip_yaml_comment(raw: str) -> str:
    """Strip an unquoted trailing ``# ...`` comment from a single YAML line."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx].rstrip()
    return raw.rstrip()


def _parse_yaml_scalar(raw: str) -> str:
    """Return a cleaned YAML scalar string without surrounding quotes."""
    val = _strip_yaml_comment(raw).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    return val


def _derive_compose_stage1_images(
    old_repo_dir: Path | None, parsed_env: dict[str, str]
) -> list[str]:
    """Derive required Stage 1 Podman image refs from ``<old_repo>/compose.yml`` (stdlib only)."""
    if old_repo_dir is None:
        return []
    compose_path = old_repo_dir / "compose.yml"
    if compose_path.is_symlink() or not compose_path.is_file():
        return []
    try:
        text = compose_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as _exc:
        return []

    project = old_repo_dir.name or "silvasonic"
    services: dict[str, dict[str, Any]] = {}
    in_services = False
    svc_indent: int | None = None
    cur_svc: str | None = None
    in_profiles_list = False
    profiles_indent: int | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            in_profiles_list = False
            profiles_indent = None
            cur_svc = None
            clean0 = _strip_yaml_comment(raw_line).strip()
            if clean0 == "services:":
                in_services = True
                svc_indent = None
            elif clean0.startswith("name:"):
                in_services = False
                parsed_name = _parse_yaml_scalar(clean0.split(":", 1)[1])
                if parsed_name:
                    project = parsed_name
            else:
                in_services = False
            continue

        if not in_services:
            continue

        if svc_indent is None:
            svc_indent = indent

        if indent == svc_indent:
            in_profiles_list = False
            profiles_indent = None
            key_part = _strip_yaml_comment(raw_line).strip()
            if key_part.endswith(":"):
                cur_svc = key_part[:-1].strip().strip("'\"")
                if cur_svc:
                    services[cur_svc] = {"image": None, "has_build": False, "profiles": []}
            else:
                cur_svc = None
            continue

        if cur_svc is None:
            continue

        if in_profiles_list and profiles_indent is not None and indent > profiles_indent:
            item = _strip_yaml_comment(raw_line).strip()
            if item.startswith("-"):
                prof = _parse_yaml_scalar(item[1:])
                if prof:
                    services[cur_svc]["profiles"].append(prof)
                continue
            in_profiles_list = False
            profiles_indent = None
        elif in_profiles_list and profiles_indent is not None and indent <= profiles_indent:
            in_profiles_list = False
            profiles_indent = None

        # Only inspect direct service attributes (one indent level below the service key).
        if indent != svc_indent + 2:
            continue
        line_clean = _strip_yaml_comment(raw_line).strip()
        if ":" not in line_clean:
            continue
        key, rest = line_clean.split(":", 1)
        key = key.strip()
        val = rest.strip()
        if key == "image":
            parsed_img = _parse_yaml_scalar(val)
            if parsed_img:
                services[cur_svc]["image"] = parsed_img
        elif key == "build":
            services[cur_svc]["has_build"] = True
        elif key == "profiles":
            if val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                if inner:
                    for part in inner.split(","):
                        prof = _parse_yaml_scalar(part)
                        if prof:
                            services[cur_svc]["profiles"].append(prof)
            elif not val:
                in_profiles_list = True
                profiles_indent = indent

    active_profiles: set[str] = set()
    if parsed_env.get("SILVASONIC_FLEET_URL", "").strip():
        active_profiles.add("fleet")

    images: set[str] = set()
    for svc_name, meta in services.items():
        profs: list[str] = meta["profiles"]
        if profs and not (set(profs) & active_profiles):
            continue
        if meta["image"]:
            images.add(str(meta["image"]))
        elif meta["has_build"]:
            images.add(f"localhost/{project}_{svc_name}:latest")
    return sorted(images)


def _query_local_stage1_store_images(container_user: str, container_uid: int) -> list[str]:
    """Fallback: inspect ``podman images`` for Stage 1 ``silvasonic`` / ``redis`` images."""
    if shutil.which("podman") is None or shutil.which("runuser") is None:
        return []
    try:
        proc = _run_user_session(
            container_user,
            container_uid,
            ["podman", "images", "--format", "{{.Repository}}:{{.Tag}}"],
            timeout=15.0,
        )
    except _ArgvSecretGuardError:
        raise
    except MigrateError:
        return []
    if proc.returncode != 0:
        return []
    images: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        ref = raw_line.strip()
        if not ref or ref == "<none>:<none>":
            continue
        repo = ref.rsplit(":", 1)[0].lower()
        base = repo.rsplit("/", 1)[-1]
        if "silvasonic" in repo or base == "redis":
            images.add(ref)
    return sorted(images)


def _discover_stage1_images(
    container_user: str,
    container_uid: int,
    old_repo_dir: Path | None,
    parsed_env: dict[str, str],
) -> list[str]:
    """Discover required Stage 1 Podman images from containers, ``compose.yml``, or image store."""
    images: set[str] = set(_query_stage1_images(container_user, container_uid))
    images.update(_derive_compose_stage1_images(old_repo_dir, parsed_env))
    if not images:
        images.update(_query_local_stage1_store_images(container_user, container_uid))
    return sorted(images)


def _query_stage1_images(container_user: str, container_uid: int) -> list[str]:
    """Return sorted unique Podman image refs used by ``silvasonic-*`` containers."""
    if shutil.which("podman") is None or shutil.which("runuser") is None:
        return []
    try:
        proc = _run_user_session(
            container_user,
            container_uid,
            ["podman", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}"],
            timeout=15.0,
        )
    except _ArgvSecretGuardError:
        raise
    except MigrateError:
        return []
    if proc.returncode != 0:
        return []
    images: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split("\t", 1)
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        image = parts[1].strip()
        if name.startswith("silvasonic-") and image:
            images.add(image)
    return sorted(images)


def _normalize_image_variants(ref: str) -> set[str]:
    """Generate equivalent short/qualified Podman image reference spellings for ``ref``."""
    cleaned = ref.strip()
    if not cleaned:
        return set()
    variants: set[str] = {cleaned}
    last_part = cleaned.rsplit("/", 1)[-1]
    has_tag_or_digest = ":" in last_part or "@" in cleaned
    if not has_tag_or_digest:
        variants.add(f"{cleaned}:latest")
    elif cleaned.endswith(":latest") and "@" not in cleaned:
        variants.add(cleaned.removesuffix(":latest"))

    expanded: set[str] = set(variants)
    for item in list(variants):
        if "/" not in item:
            expanded.add(f"localhost/{item}")
            expanded.add(f"docker.io/library/{item}")
        elif item.startswith("localhost/"):
            expanded.add(item.removeprefix("localhost/"))
        elif item.startswith("docker.io/library/"):
            expanded.add(item.removeprefix("docker.io/library/"))
    return expanded


def _image_matches_available(
    required: str, available_refs: set[str], available_ids: set[str]
) -> bool:
    """Return True iff ``required`` matches an image present in the container user's store."""
    req_variants = _normalize_image_variants(required)
    if req_variants & available_refs:
        return True
    cleaned = required.strip().lower()
    if len(cleaned) >= 12 and all(ch in "0123456789abcdef" for ch in cleaned):
        for img_id in available_ids:
            if img_id.startswith(cleaned) or cleaned.startswith(img_id):
                return True
    return False


def _find_leftovers(root: Path) -> list[str]:
    found: list[str] = []
    for rel in LEFTOVER_RELS:
        p = root / rel
        if p.exists() or p.is_symlink():
            found.append("/" + rel)
    return found


@dataclasses.dataclass
class _CheckContext:
    """Evaluated read-only state produced by M2 ``check``."""

    failed_preconditions: list[dict[str, str]]
    warnings: list[str]
    current_release: str | None = None
    target_release: str | None = None
    station_env: Any | None = None
    old_data_host: str | None = None
    old_data_dir: Path | None = None
    old_data_owner: Any | None = None
    old_data_dev: int | None = None
    old_data_ino: int | None = None
    old_repo_host: str | None = None
    old_repo_dir: Path | None = None
    container_user: str | None = None
    container_uid: int | None = None
    user_version: int | None = None
    db_mode: int | None = None
    active_recorder_units: list[str] = dataclasses.field(default_factory=list)
    recorder_instances: list[str] = dataclasses.field(default_factory=list)
    missing_models: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    missing_models_total_bytes: int = 0
    missing_models_unknown_size_count: int = 0
    total_models: int = 0
    station_user_info: dict[str, Any] = dataclasses.field(default_factory=dict)
    container_service: dict[str, Any] = dataclasses.field(default_factory=dict)
    stage1_images: list[str] = dataclasses.field(default_factory=list)
    leftovers: list[str] = dataclasses.field(default_factory=list)
    rclone_available: bool = False
    gateway_address: str = DEFAULT_GATEWAY_ADDRESS
    parsed_env: dict[str, str] = dataclasses.field(default_factory=dict)
    pre_existing_target_dir: bool = False
    pre_existing_target_network_helper: bool = False
    pre_existing_credentials_dir: bool = False
    pre_existing_encryption_key: bool = False
    encryption_key_sha256: str | None = None
    network_helper_enabled: bool = False
    network_helper_active: bool = False
    caddy_enabled: bool = False
    caddy_active: bool = False


def _build_forward_plan(
    ctx: _CheckContext,
    tarball: Path,
    gateway_address: str,
    *,
    models_cache: Path | None = None,
) -> list[str]:
    cache_label = (
        str(models_cache) if models_cache is not None else f"/{STATE_DIR_REL}/models-cache"
    )
    if ctx.missing_models:
        fetch_line = (
            f"2. Fetch and hash-verify {len(ctx.missing_models)} missing model asset(s) "
            f"({ctx.missing_models_total_bytes} bytes) into {cache_label} before stopping Stage 1"
        )
    else:
        fetch_line = (
            f"2. Verify {ctx.total_models} manifest model asset(s) locally "
            "(cache complete; no download needed)"
        )
    step14_line = (
        "14. Verify silvasonic.target, caddy.service, API /health, Controller first reconcile, "
        "Recorder configs, and clear pending marker"
    )
    if (
        ctx.container_service.get("linger_enabled")
        and ctx.container_service.get("other_enabled_user_units") == []
    ):
        c_user = ctx.container_user or "<container-user>"
        step14_line += f"; then disable user lingering for {c_user} (loginctl disable-linger)"
    plan = [
        "1. Verify all preconditions and record Stage 1 state in state.json",
        fetch_line,
        f"3. Disable/stop user silvasonic.service and any silvasonic-* containers as "
        f"{ctx.container_user or '<container-user>'}",
        f"4. Snapshot {ctx.old_data_host or '<old-data>'}/database/silvasonic.db with VACUUM INTO",
        f"5. Move Stage 1 leftovers into /{STATE_DIR_REL}/leftovers/ ({len(ctx.leftovers)} found)",
        (
            f"6. Create system user and group '{ctx.station_user_info.get('name', 'silvasonic')}'"
            if ctx.station_user_info.get("will_create")
            else f"6. Keep existing user '{ctx.station_user_info.get('name', 'silvasonic')}'"
        ),
        f"7. Write Stage 2 credentials (/etc/silvasonic/credentials/encryption-key, "
        f"/etc/silvasonic/gateway.env for {gateway_address}, and optional fleet files)",
        f"8. Stop {len(ctx.active_recorder_units)} active Recorder unit(s) and record wall time",
        f"9. Rename {ctx.old_data_host or '<old-data>'} -> {STAGE2_DATA_ROOT} and set ownership",
        f"10. Write {STAGE2_DATA_ROOT} station.env via install.py init-env and allowlist",
        f"11. Run install.py install {tarball} --no-start-target --containers-stopped "
        f"--offline-models against {cache_label}",
        "12. Start Recorder unit(s), verify new release recording, and compute recording_gap_s",
        f"13. Run install.py install {tarball} --containers-stopped --offline-models "
        "to enable/start Stage 2",
        step14_line,
    ]
    return plan


def _build_resume_plan(
    state: dict[str, Any],
    tarball: Path,
    gateway_address: str | None,
    *,
    models_cache: Path | None = None,
) -> list[str]:
    """Return remaining ``forward`` plan items not yet recorded in ``state['completed_steps']``."""
    done = set(state.get("completed_steps", []))
    gw_addr = gateway_address or str(state.get("gateway_address") or DEFAULT_GATEWAY_ADDRESS)
    cache_label = (
        str(models_cache)
        if models_cache is not None
        else str(state.get("models_cache_path") or f"/{STATE_DIR_REL}/models-cache")
    )
    ordered_steps: list[tuple[str, str]] = [
        (
            "fetch_models",
            f"2. Fetch and hash-verify any missing manifest model asset(s) into {cache_label} "
            "before stopping Stage 1",
        ),
        (
            "stop_containers",
            f"3. Disable/stop user silvasonic.service and any silvasonic-* containers as "
            f"{state.get('container_user') or '<container-user>'}",
        ),
        (
            "snapshot_database",
            f"4. Snapshot {state.get('old_data_host') or '<old-data>'}/database/silvasonic.db "
            "with VACUUM INTO",
        ),
        ("move_leftovers", f"5. Move Stage 1 leftovers into /{STATE_DIR_REL}/leftovers/"),
        (
            "ensure_station_user",
            f"6. Ensure system user '{state.get('station_user') or 'silvasonic'}'",
        ),
        (
            "write_credentials",
            f"7. Write Stage 2 credentials (/etc/silvasonic/credentials/encryption-key, "
            f"/etc/silvasonic/gateway.env for {gw_addr}, and optional fleet files)",
        ),
        (
            "stop_recorders",
            f"8. Stop {len(state.get('active_recorders', []))} active Recorder unit(s) "
            "and record wall time",
        ),
        (
            "move_data_dir",
            f"9. Rename {state.get('old_data_host') or '<old-data>'} -> {STAGE2_DATA_ROOT} "
            "and set ownership",
        ),
        (
            "write_station_env",
            f"10. Write {STAGE2_DATA_ROOT} station.env via install.py init-env and allowlist",
        ),
        (
            "install_stage2_nostart",
            f"11. Run install.py install {tarball} --no-start-target --containers-stopped "
            f"--offline-models against {cache_label}",
        ),
        (
            "start_and_verify_recorders",
            "12. Start Recorder unit(s), verify new release recording, and compute recording_gap_s",
        ),
        (
            "activate_stage2_services",
            f"13. Run install.py install {tarball} --containers-stopped --offline-models "
            "to activate Stage 2",
        ),
        (
            "verify_stage2",
            "14. Verify silvasonic.target, caddy.service, API /health, Controller first reconcile, "
            "Recorder configs, and clear pending marker"
            + (
                f"; then disable user lingering for "
                f"{state.get('container_user') or '<container-user>'} (loginctl disable-linger) "
                "if no other user unit is enabled"
                if state.get("container_user_linger_enabled_before")
                and not state.get("container_user_linger_disabled")
                else ""
            ),
        ),
    ]
    return [desc for name, desc in ordered_steps if name not in done]


def _verified_recording_from_check(ctx: _CheckContext) -> bool:
    """Return True iff precondition 9 verified at least one active Recorder as recording."""
    if any(p["name"] == "recorders_recording" for p in ctx.failed_preconditions):
        return False
    return len(ctx.active_recorder_units) > 0


def _measure_recording_now(root: Path | None, state: dict[str, Any] | None = None) -> bool:
    """Measure live whether recorded (or active) Recorders currently report fresh ``recording``."""
    if root is None:
        return False
    recorded_units: list[str] | None = None
    effective_state = state
    if effective_state is None:
        state_path = root / STATE_FILE_REL
        if state_path.is_file() and not state_path.is_symlink():
            with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError):
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    effective_state = loaded
    if effective_state is not None and isinstance(effective_state.get("active_recorders"), list):
        recorded_units = [
            str(u) for u in effective_state["active_recorders"] if isinstance(u, str) and u
        ]

    try:
        active_units = list(_install._list_active_recorder_units())
    except (_install.InstallerError, MigrateError, OSError) as _exc:
        return False
    active_set = set(active_units)

    if recorded_units is not None:
        if not recorded_units:
            return False
        if not set(recorded_units).issubset(active_set):
            return False
        units_to_check = recorded_units
    else:
        if not active_units:
            return False
        if _list_non_active_recorder_units():
            return False
        units_to_check = active_units

    candidate_runtimes: list[str] = []
    with contextlib.suppress(_install.InstallerError, OSError):
        st_env = _install.read_station_env(root)
        candidate_runtimes.append(st_env.runtime_path)
    if effective_state is not None:
        s1_rt = effective_state.get("stage1_runtime_path")
        if isinstance(s1_rt, str) and s1_rt and s1_rt not in candidate_runtimes:
            candidate_runtimes.append(s1_rt)
    if STAGE2_RUNTIME_PATH not in candidate_runtimes:
        candidate_runtimes.append(STAGE2_RUNTIME_PATH)

    now = time.time()
    for unit in units_to_check:
        inst_id = _install._instance_from_unit(unit)
        unit_ok = False
        for runtime_path in candidate_runtimes:
            status_path = _install.under_root(root, runtime_path) / inst_id / "status.json"
            doc, _st, _err = _install.read_and_validate_status(
                status_path, expected_instance_id=inst_id
            )
            if doc is None:
                continue
            rec = doc.get("recorder")
            rec_state = rec.get("state") if isinstance(rec, dict) else None
            if rec_state != "recording":
                continue
            interval_raw = doc.get("interval_s")
            interval_s = float(interval_raw) if isinstance(interval_raw, (int, float)) else 10.0
            max_age_s = max(3.0 * interval_s, 60.0)
            if now - float(doc["timestamp"]) <= max_age_s:
                unit_ok = True
                break
        if not unit_ok:
            return False
    return True


def _check_legacy_resume_models(
    root: Path,
    state: dict[str, Any],
    *,
    tarball: Path,
    models_cache: Path | None,
) -> bool:
    """Guard legacy 13-step resumes past ``stop_recorders`` from downloading while stopped.

    Returns True iff this is a legacy resume past ``stop_recorders`` whose manifest models
    are already verified locally (so ``fetch_models`` can be skipped offline).  Raises
    ``MigrateError(EXIT_PRECONDITION)`` if any manifest model is missing locally.
    """
    done = set(state.get("completed_steps", []))
    begun = set(state.get("begun_steps", []))
    if "fetch_models" in done or not (_RECORDER_TOUCHING_STEPS & (done | begun)):
        return False

    try:
        manifest, _files, _release_id = _install._read_and_verify_tarball(tarball)
        raw_models = manifest.get("models")
        assets = _install._validate_manifest_models(raw_models if raw_models is not None else [])
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot resume legacy migration: failed to read manifest models from {tarball}: {exc}",
            extra={
                "failed_step": "legacy_resume_models_missing",
                "recommended_command": "rollback",
                "recording": _measure_recording_now(root, state),
            },
        ) from exc

    if not assets:
        return True

    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    old_data_host = state.get("old_data_host")
    old_data_dir = (
        _install.under_root(root, old_data_host)
        if isinstance(old_data_host, str) and old_data_host
        else None
    )
    data_dirs = [
        d for d in (target_dir, old_data_dir) if d is not None and d.is_dir() and not d.is_symlink()
    ]
    effective_cache = _resolve_effective_models_cache(root, models_cache, state)

    missing_ids: list[str] = []
    for asset in assets:
        found = False
        for data_dir in data_dirs:
            try:
                if _install._check_existing_model(data_dir, asset):
                    found = True
                    break
            except _install.InstallerError as _exc:
                pass
        if found:
            continue
        if _verify_cached_model_readonly(effective_cache, asset):
            continue
        missing_ids.append(asset.id)

    if missing_ids:
        shown = ", ".join(missing_ids[:10])
        if len(missing_ids) > 10:
            shown += f", ... (+{len(missing_ids) - 10} more)"
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot resume migration while Recorders are stopped: {len(missing_ids)} manifest "
            f"model(s) missing locally ({shown}); refusing to download while Recorders are "
            "stopped — provide a complete --models-cache or run 'rollback' first to restore "
            "recording",
            extra={
                "failed_step": "legacy_resume_models_missing",
                "recommended_command": "rollback",
                "recording": _measure_recording_now(root, state),
            },
        )
    return True


def _validate_resume_tarball(root: Path, tarball: Path, state: dict[str, Any]) -> None:
    """Refuse resuming ``forward`` unless ``tarball`` matches ``state['target_release']``."""
    _ = root
    expected = str(state.get("target_release") or "")
    if not expected:
        raise MigrateError(
            EXIT_PRECONDITION,
            "migration state.json is missing target_release; cannot safely resume",
            extra={"failed_step": "resume_tarball_check"},
        )
    try:
        if os.geteuid() == 0:
            _install._verify_root_only_writable(tarball, label="tarball")
        manifest, _files, actual = _install._read_and_verify_tarball(tarball)
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot resume with invalid tarball {tarball}: {exc}",
            extra={"failed_step": "resume_tarball_check"},
        ) from exc
    if not _install.is_stage2_manifest(manifest):
        raise MigrateError(
            EXIT_PRECONDITION,
            f"tarball {tarball} ({actual}) is not a Stage 2 release; "
            f"resumed forward requires {expected}",
            extra={"failed_step": "resume_tarball_check"},
        )
    if actual != expected:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"tarball release {actual} does not match in-progress migration target "
            f"{expected}; pass the original tarball or run 'rollback' first",
            extra={"failed_step": "resume_tarball_check"},
        )


def _validate_resume_options(root: Path, args: argparse.Namespace, state: dict[str, Any]) -> None:
    """Refuse resuming ``forward`` if ``--station-user`` or post-Step-7 gateway address changed."""
    recorded_user = state.get("station_user")
    if isinstance(recorded_user, str) and recorded_user and args.station_user != recorded_user:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"--station-user {args.station_user!r} does not match in-progress migration "
            f"station_user {recorded_user!r}; pass the original value or run 'rollback' first",
            extra={
                "failed_step": "resume_options_check",
                "recording": _measure_recording_now(root, state),
            },
        )
    if args.gateway_address is not None:
        completed = set(state.get("completed_steps", []))
        recorded_gw_arg = state.get("gateway_address_arg")
        recorded_gw = state.get("gateway_address")
        expected_gw = (
            recorded_gw_arg.strip()
            if isinstance(recorded_gw_arg, str) and recorded_gw_arg.strip()
            else (recorded_gw.strip() if isinstance(recorded_gw, str) else "")
        )
        if "write_credentials" in completed and args.gateway_address.strip() != expected_gw:
            raise MigrateError(
                EXIT_PRECONDITION,
                f"--gateway-address {args.gateway_address!r} cannot be changed after "
                f"write_credentials completed (recorded {expected_gw!r}); pass the original "
                "value or run 'rollback' first",
                extra={
                    "failed_step": "resume_options_check",
                    "recording": _measure_recording_now(root, state),
                },
            )


def _evaluate_check(
    *,
    root: Path,
    station_user: str,
    old_repo: Path,
    old_data_arg: Path | None,
    container_user_arg: str | None,
    tarball: Path,
    models_cache: Path | None,
    allow_model_download: bool,
    gateway_address_arg: str | None,
) -> _CheckContext:
    """Run all M2 checks strictly read-only, collecting every failed precondition."""
    failed: list[dict[str, str]] = []
    warnings: list[str] = []
    ctx = _CheckContext(failed_preconditions=failed, warnings=warnings)

    def _fail(name: str, message: str) -> None:
        failed.append({"name": name, "message": message})

    # 1. current points to a Stage 1 release and station.env names --old-data.
    current: str | None = None
    try:
        current = _install._read_symlink_release(root, _install._CURRENT_REL)
    except _install.InstallerError as exc:
        _fail("current_stage1_and_station_env", str(exc))
    ctx.current_release = current
    if current is None:
        if not any(p["name"] == "current_stage1_and_station_env" for p in failed):
            _fail(
                "current_stage1_and_station_env",
                "no current release symlink under /opt/silvasonic",
            )
    else:
        cur_dir = root / _install._RELEASES_REL / current
        if not cur_dir.is_dir():
            _fail(
                "current_stage1_and_station_env",
                f"current release directory does not exist: {cur_dir}",
            )
        elif _install.is_stage2_release_dir(cur_dir):
            _fail(
                "current_stage1_and_station_env",
                f"current release {current} is already Stage 2 "
                "(and migration is not marked completed)",
            )

    station_env = None
    try:
        station_env = _install.read_station_env(root)
        ctx.station_env = station_env
    except _install.InstallerError as exc:
        _fail("current_stage1_and_station_env", str(exc))

    if old_data_arg is not None:
        try:
            old_data_host = _resolve_host_path(root, old_data_arg)
        except MigrateError as exc:
            old_data_host = None
            _fail("current_stage1_and_station_env", str(exc))
    elif station_env is not None:
        old_data_host = station_env.data_root
    else:
        old_data_host = None

    ctx.old_data_host = old_data_host
    if (
        station_env is not None
        and old_data_host is not None
        and station_env.data_root != old_data_host
    ):
        _fail(
            "current_stage1_and_station_env",
            f"station.env SILVASONIC_DATA_ROOT={station_env.data_root} does not match "
            f"--old-data {old_data_host}",
        )

    if old_data_host is not None:
        try:
            old_data_dir = _install.under_root(root, old_data_host)
        except _install.InstallerError as exc:
            _fail("current_stage1_and_station_env", str(exc))
            old_data_dir = None
        ctx.old_data_dir = old_data_dir
        if old_data_dir is None:
            pass
        elif old_data_dir.is_symlink() or not old_data_dir.is_dir():
            _fail(
                "current_stage1_and_station_env",
                f"--old-data directory does not exist or is not a real directory: {old_data_dir}",
            )
        else:
            try:
                old_st = os.lstat(old_data_dir)
                ctx.old_data_dev = old_st.st_dev
                ctx.old_data_ino = old_st.st_ino
                owner = _install.resolve_data_root_owner(root, old_data_host)
                ctx.old_data_owner = owner
            except (_install.InstallerError, OSError) as exc:
                _fail("current_stage1_and_station_env", str(exc))

    # Resolve container user/uid (defaults to owner of --old-data).
    if container_user_arg is not None:
        resolved_cu = _lookup_user(root, container_user_arg)
        if resolved_cu is not None:
            ctx.container_user = container_user_arg
            ctx.container_uid = resolved_cu[0]
        else:
            _fail(
                "current_stage1_and_station_env",
                f"container user {container_user_arg!r} not found",
            )
    elif ctx.old_data_owner is not None:
        ctx.container_user = ctx.old_data_owner.user
        ctx.container_uid = ctx.old_data_owner.uid

    # 2. Tarball manifest valid, Stage 2 (installer rule), and not current release.
    manifest: dict[str, Any] | None = None
    files: dict[str, bytes] = {}
    try:
        if os.geteuid() == 0:
            _install._verify_root_only_writable(tarball, label="tarball")
        manifest, files, target_release = _install._read_and_verify_tarball(tarball)
        ctx.target_release = target_release
        if not _install.is_stage2_manifest(manifest):
            _fail(
                "tarball_stage2",
                f"tarball release {target_release} is not a Stage 2 release "
                "(no python_env artifact)",
            )
        elif current is not None and target_release == current:
            _fail(
                "tarball_stage2",
                f"tarball release {target_release} is already the current release",
            )
        else:
            _install._check_installed_release_conflict(
                root, target_release, manifest, files["manifest.json"]
            )
    except _install.InstallerError as exc:
        _fail("tarball_stage2", str(exc))

    # 3. Caddy binary named by host+release drop-ins present & >= MIN_CADDY_VERSION (2.6.2);
    #    nothing but old Gateway listens on target address.
    gw_addr = gateway_address_arg if gateway_address_arg is not None else DEFAULT_GATEWAY_ADDRESS
    ctx.gateway_address = gw_addr
    caddy_ok = True
    try:
        caddy_exec_path = _install._resolve_caddy_binary_path_from_mapping(files, root=root)
        _install._check_caddy_version(root, caddy_exec_path)
    except _install.InstallerError as exc:
        caddy_ok = False
        _fail("caddy_and_address", str(exc))

    try:
        _parse_gateway_address(gw_addr)
    except ValueError as exc:
        caddy_ok = False
        _fail("caddy_and_address", str(exc))
    else:
        caddy_active_now = False
        try:
            caddy_active_now = _is_unit_active("caddy.service")
        except _ArgvSecretGuardError:
            raise
        except MigrateError:
            caddy_active_now = False
        conflicts, caddy_on_addr = _check_listening_conflicts(
            gw_addr,
            container_user=ctx.container_user,
            container_uid=ctx.container_uid,
            caddy_service_active=caddy_active_now,
        )
        if caddy_on_addr:
            warnings.append(
                f"caddy.service is already active on {gw_addr}; forward will replace "
                "its Caddyfile and restart it"
            )
        if conflicts:
            _fail(
                "caddy_and_address",
                f"address {gw_addr} is already in use by non-Gateway listener(s): "
                + ", ".join(conflicts),
            )
    _ = caddy_ok

    # 4. --old-data and <root>/var/lib on one filesystem; <root>/var/lib/silvasonic absent,
    #    empty, or holds only network-helper/.
    var_lib = root / "var" / "lib"
    target_data = root / STAGE2_DATA_ROOT.lstrip("/")
    if ctx.old_data_dir is not None and ctx.old_data_dir.is_dir():
        if ctx.old_data_host == STAGE2_DATA_ROOT:
            _fail(
                "data_filesystem_and_target",
                f"--old-data is already {STAGE2_DATA_ROOT}; expected a Stage 1 home workspace",
            )
        else:
            try:
                old_dev = _path_st_dev(ctx.old_data_dir)
                target_dev = _path_st_dev(var_lib)
                if old_dev != target_dev:
                    _fail(
                        "data_filesystem_and_target",
                        f"--old-data ({ctx.old_data_dir}, dev={old_dev}) and "
                        f"{var_lib} (dev={target_dev}) are on different filesystems; "
                        "cannot rename atomically",
                    )
            except OSError as exc:
                _fail("data_filesystem_and_target", f"cannot stat data filesystem: {exc}")

    if target_data.is_symlink():
        _fail("data_filesystem_and_target", f"refusing symlink target {target_data}")
    elif target_data.exists():
        ctx.pre_existing_target_dir = True
        if not target_data.is_dir():
            _fail("data_filesystem_and_target", f"target path is not a directory: {target_data}")
        else:
            entries = sorted(p.name for p in target_data.iterdir())
            if entries and entries != ["network-helper"]:
                _fail(
                    "data_filesystem_and_target",
                    f"{target_data} is not empty and holds unexpected entries: "
                    + ", ".join(entries),
                )
            elif entries == ["network-helper"]:
                nh = target_data / "network-helper"
                if nh.is_symlink() or not nh.is_dir():
                    _fail(
                        "data_filesystem_and_target",
                        f"{nh} is not a real directory",
                    )
                elif (
                    ctx.old_data_dir is not None and (ctx.old_data_dir / "network-helper").exists()
                ):
                    _fail(
                        "data_filesystem_and_target",
                        f"both {ctx.old_data_dir / 'network-helper'} and {nh} exist",
                    )
                else:
                    ctx.pre_existing_target_network_helper = True

    db_path: Path | None = (
        ctx.old_data_dir / "database" / "silvasonic.db"
        if ctx.old_data_dir is not None and ctx.old_data_dir.is_dir()
        else None
    )

    # 6. <old-repo>/.env readable, valid gateway hash & encryption key, no key conflict.
    parsed_env: dict[str, str] = {}
    env_ok = False
    old_repo_dir: Path | None = None
    try:
        ctx.old_repo_host, old_repo_dir = _resolve_old_repo(root, old_repo)
        ctx.old_repo_dir = old_repo_dir
    except MigrateError as exc:
        _fail("old_env_and_encryption_key", str(exc))
    if old_repo_dir is not None:
        env_file = old_repo_dir / ".env"
        if env_file.is_symlink() or not env_file.is_file():
            _fail("old_env_and_encryption_key", f"Stage 1 .env file not found: {env_file}")
        else:
            try:
                parsed_env = parse_dotenv(env_file.read_text(encoding="utf-8"))
                ctx.parsed_env = parsed_env
                env_ok = True
            except (OSError, UnicodeDecodeError) as exc:
                _fail("old_env_and_encryption_key", f"cannot read {env_file}: {exc}")

    cred_dir = root / _install._CREDENTIALS_DIR_REL
    if cred_dir.exists() or cred_dir.is_symlink():
        ctx.pre_existing_credentials_dir = True
    enc_key_path = root / _install._ENCRYPTION_KEY_REL
    if enc_key_path.exists() or enc_key_path.is_symlink():
        ctx.pre_existing_encryption_key = True

    if env_ok:
        gw_hash = parsed_env.get("SILVASONIC_GATEWAY_PASSWORD_HASH", "")
        enc_key = parsed_env.get("SILVASONIC_ENCRYPTION_KEY", "")
        env_issues: list[str] = []
        if cred_dir.is_symlink():
            env_issues.append(f"refusing symlink credentials dir: {cred_dir}")
        elif cred_dir.exists() and not cred_dir.is_dir():
            env_issues.append(f"credentials dir path is not a directory: {cred_dir}")
        if not gw_hash or "\n" in gw_hash or "\r" in gw_hash:
            env_issues.append("SILVASONIC_GATEWAY_PASSWORD_HASH is missing or empty in .env")
        if not _is_valid_encryption_key(enc_key):
            env_issues.append(
                "SILVASONIC_ENCRYPTION_KEY is missing or not a valid url-safe base64 32-byte key"
            )
        else:
            ctx.encryption_key_sha256 = hashlib.sha256(enc_key.strip().encode("ascii")).hexdigest()
            if enc_key_path.is_symlink():
                env_issues.append(f"refusing symlink at {enc_key_path}")
            elif enc_key_path.exists():
                if not enc_key_path.is_file():
                    env_issues.append(f"{enc_key_path} exists and is not a regular file")
                else:
                    try:
                        existing_key = enc_key_path.read_text(encoding="utf-8").strip()
                        _register_secret(existing_key, active_credential=True)
                        if not hmac.compare_digest(existing_key, enc_key):
                            env_issues.append(
                                f"existing {enc_key_path} has different content from .env "
                                "SILVASONIC_ENCRYPTION_KEY"
                            )
                    except (OSError, UnicodeDecodeError) as exc:
                        env_issues.append(f"cannot read existing {enc_key_path}: {exc}")

        fleet_url = parsed_env.get("SILVASONIC_FLEET_URL", "").strip()
        fleet_token = parsed_env.get(FLEET_TOKEN_KEY, "").strip()
        if fleet_url and not fleet_token:
            env_issues.append("SILVASONIC_FLEET_URL is set in .env without SILVASONIC_FLEET_TOKEN")
        elif fleet_token and not fleet_url:
            warnings.append(
                "SILVASONIC_FLEET_TOKEN is set in .env without SILVASONIC_FLEET_URL; "
                "fleet reporting will not be enabled"
            )

        if env_issues:
            _fail("old_env_and_encryption_key", "; ".join(env_issues))

    # 7. Inspect manifest models in <old-data>/models and --models-cache; warn on any missing
    #    assets (with count and total size) since forward fetches & verifies them before stopping
    #    Recorders (s2-16 R1).
    _ = allow_model_download
    pending_install_bytes = 0
    if models_cache is not None and (
        models_cache.is_symlink() or (models_cache.exists() and not models_cache.is_dir())
    ):
        _fail(
            "models_available",
            f"refusing invalid --models-cache path (symlink or non-directory): {models_cache}",
        )
    elif manifest is not None and ctx.old_data_dir is not None and ctx.old_data_dir.is_dir():
        raw_models = manifest.get("models")
        if raw_models:
            try:
                assets = _install._validate_manifest_models(raw_models)
                ctx.total_models = len(assets)
                missing: list[dict[str, Any]] = []
                total_missing_bytes = 0
                unknown_size_count = 0
                for asset in assets:
                    present_in_data = False
                    try:
                        present_in_data = bool(
                            _install._check_existing_model(ctx.old_data_dir, asset)
                        )
                    except _install.InstallerError as _exc:
                        present_in_data = False
                    if present_in_data:
                        continue
                    if asset.size_bytes is not None:
                        pending_install_bytes += asset.size_bytes
                    if _verify_cached_model_readonly(models_cache, asset):
                        continue
                    missing.append(
                        {
                            "id": asset.id,
                            "path": asset.path,
                            "size_bytes": asset.size_bytes,
                        }
                    )
                    if asset.size_bytes is not None:
                        total_missing_bytes += asset.size_bytes
                    else:
                        unknown_size_count += 1
                ctx.missing_models = missing
                ctx.missing_models_total_bytes = total_missing_bytes
                ctx.missing_models_unknown_size_count = unknown_size_count
                if missing:
                    size_mib = total_missing_bytes / (1024 * 1024)
                    unknown_note = (
                        f" (+ {unknown_size_count} without declared size)"
                        if unknown_size_count
                        else ""
                    )
                    id_list = ", ".join(str(m["id"]) for m in missing[:10])
                    if len(missing) > 10:
                        id_list += f", ... (+{len(missing) - 10} more)"
                    cache_label = (
                        str(models_cache)
                        if models_cache is not None
                        else f"/{STATE_DIR_REL}/models-cache"
                    )
                    warnings.append(
                        f"{len(missing)} manifest model(s) missing from local cache "
                        f"({total_missing_bytes} bytes / {size_mib:.1f} MiB{unknown_note}): "
                        f"{id_list}; forward will fetch and hash-verify them into {cache_label} "
                        "before stopping Recorders"
                    )
            except _install.InstallerError as exc:
                _fail("models_available", str(exc))

    # 5. Free space >= 2 * db_size + 1 GiB + space for pending model downloads & installs.
    if ctx.old_data_dir is not None and ctx.old_data_dir.is_dir():
        db_bytes = _database_total_bytes(db_path) if db_path is not None else 0
        effective_cache = _resolve_effective_models_cache(root, models_cache)
        model_bytes_on_data_fs, model_bytes_on_cache_fs = _required_model_space_bytes(
            ctx.old_data_dir,
            effective_cache,
            pending_install_bytes=pending_install_bytes,
            pending_download_bytes=ctx.missing_models_total_bytes,
        )
        required_bytes = 2 * db_bytes + FREE_SPACE_MIN_EXTRA_BYTES + model_bytes_on_data_fs
        try:
            free_bytes = _disk_free_bytes(ctx.old_data_dir)
            if free_bytes < required_bytes:
                model_note = (
                    f" + {model_bytes_on_data_fs} model bytes" if model_bytes_on_data_fs else ""
                )
                _fail(
                    "free_space",
                    f"insufficient free space on {ctx.old_data_dir}: "
                    f"{free_bytes} bytes free, need at least {required_bytes} "
                    f"(2 * {db_bytes} DB bytes + 1 GiB{model_note})",
                )
            elif model_bytes_on_cache_fs > 0:
                cache_free = _disk_free_bytes(effective_cache)
                if cache_free < model_bytes_on_cache_fs:
                    _fail(
                        "free_space",
                        f"insufficient free space on model cache {effective_cache}: "
                        f"{cache_free} bytes free, need at least {model_bytes_on_cache_fs} "
                        "for missing models",
                    )
        except OSError as exc:
            _fail("free_space", f"cannot determine free space on {ctx.old_data_dir}: {exc}")

    # 8. Database readable as owner via runuser; report user_version (zero bytes modified).
    if db_path is not None and ctx.old_data_owner is not None:
        if db_path.is_symlink() or not db_path.is_file():
            _fail("database_readable", f"database file not found or not a regular file: {db_path}")
        else:
            try:
                db_st = os.lstat(db_path)
                ctx.db_mode = db_st.st_mode & 0o777
                db_owner = _install._resolve_db_owner(db_path, ctx.old_data_owner)
                ctx.user_version = int(_install._read_sqlite_user_version(db_path, db_owner))
            except _install.InstallerError as exc:
                _fail("database_readable", str(exc))

    # 9. Every active silvasonic-recorder@*.service reports 'recording'; none activating/failed.
    try:
        active_units = list(_install._list_active_recorder_units())
        non_active_units = _list_non_active_recorder_units()
        _register_structural_argv(active_units)
        ctx.active_recorder_units = active_units
        ctx.recorder_instances = [_install._instance_from_unit(u) for u in active_units]
        runtime_path = station_env.runtime_path if station_env is not None else STAGE2_RUNTIME_PATH
        now = time.time()
        bad_recorders: list[str] = []
        for unit, u_state in non_active_units:
            inst_id = _install._instance_from_unit(unit)
            bad_recorders.append(f"{inst_id}: systemd state={u_state!r} (expected 'active')")
        for unit in active_units:
            inst_id = _install._instance_from_unit(unit)
            status_path = _install.under_root(root, runtime_path) / inst_id / "status.json"
            doc, _st, err = _install.read_and_validate_status(
                status_path, expected_instance_id=inst_id
            )
            if doc is None:
                bad_recorders.append(f"{inst_id}: {err or 'unreadable status'}")
                continue
            rec = doc.get("recorder")
            rec_state = rec.get("state") if isinstance(rec, dict) else None
            if rec_state != "recording":
                bad_recorders.append(f"{inst_id}: state={rec_state!r} (expected 'recording')")
                continue
            interval_raw = doc.get("interval_s")
            interval_s = float(interval_raw) if isinstance(interval_raw, (int, float)) else 10.0
            max_age_s = max(3.0 * interval_s, 60.0)
            age_s = now - float(doc["timestamp"])
            if age_s > max_age_s:
                bad_recorders.append(f"{inst_id}: status stale ({age_s:.0f}s > {max_age_s:.0f}s)")
        if not active_units and not non_active_units:
            warnings.append(
                "no active silvasonic-recorder@*.service units found; recording is false"
            )
        if bad_recorders:
            _fail(
                "recorders_recording",
                "Recorder(s) not reporting fresh 'recording': " + "; ".join(bad_recorders),
            )
    except _install.InstallerError as exc:
        _fail("recorders_recording", str(exc))

    # 10. Station user exists or will be created; group 'audio' exists.
    if not _USERNAME_RE.match(station_user) or station_user == "root":
        _fail("station_user_and_audio_group", f"invalid --station-user: {station_user!r}")
        ctx.station_user_info = {"name": station_user, "exists": False, "will_create": False}
    else:
        existing_su = _lookup_user(root, station_user)
        if existing_su is not None:
            if existing_su[0] == 0:
                _fail(
                    "station_user_and_audio_group",
                    f"station user {station_user!r} has uid 0; refusing root",
                )
            ctx.station_user_info = {
                "name": station_user,
                "exists": True,
                "will_create": False,
                "uid": existing_su[0],
                "gid": existing_su[1],
                "group": existing_su[2],
            }
        else:
            if shutil.which("useradd") is None:
                _fail(
                    "station_user_and_audio_group",
                    f"station user {station_user!r} does not exist and 'useradd' is not on PATH",
                )
            ctx.station_user_info = {
                "name": station_user,
                "exists": False,
                "will_create": True,
            }

    if _lookup_group(root, "audio") is None:
        _fail("station_user_and_audio_group", "required system group 'audio' does not exist")

    # Installer host-file state preflight check (wp/s11c C5): catch before Step 11.
    try:
        _install._read_managed_host_state_raw(root)
    except _install.InstallerError as exc:
        _fail("managed_host_state", str(exc))

    # 11. Reported, not failed: container user service, leftovers, rclone on PATH,
    #     plus systemd state of network-helper and caddy.
    if ctx.container_user is not None and ctx.container_uid is not None:
        ctx.container_service = _query_user_container_service(ctx.container_user, ctx.container_uid)
        linger_on = _query_user_linger_enabled(root, ctx.container_user)
        ctx.container_service["linger_enabled"] = linger_on
        ctx.container_service["other_enabled_user_units"] = (
            _list_other_enabled_user_units(ctx.container_user, ctx.container_uid)
            if linger_on
            else []
        )
        ctx.stage1_images = _discover_stage1_images(
            ctx.container_user,
            ctx.container_uid,
            ctx.old_repo_dir,
            ctx.parsed_env,
        )
        if not ctx.stage1_images and (
            ctx.container_service.get("enabled") or ctx.container_service.get("active")
        ):
            warnings.append(
                "no Stage 1 Podman images discovered from running containers, compose.yml, "
                "or local image store; rollback will refuse if Podman's image store is empty"
            )
    else:
        ctx.container_service = {
            "unit": "silvasonic.service",
            "user": None,
            "enabled": False,
            "active": False,
            "linger_enabled": False,
        }
        ctx.stage1_images = []

    ctx.leftovers = _find_leftovers(root)
    for existing_cred_rel in (
        "etc/silvasonic/gateway.env",
        "etc/silvasonic/fleet.env",
        f"{_install._CREDENTIALS_DIR_REL}/fleet-token",
    ):
        existing_cred_path = root / existing_cred_rel
        if existing_cred_path.exists() or existing_cred_path.is_symlink():
            warnings.append(
                f"pre-existing /{existing_cred_rel} will be moved into "
                f"/{STATE_DIR_REL}/preexisting-credentials/ before writing the Stage 2 file"
            )
    legacy_rec_dir = root / "etc" / "silvasonic" / "recorder"
    if legacy_rec_dir.exists() or legacy_rec_dir.is_symlink():
        if legacy_rec_dir.is_dir() and not legacy_rec_dir.is_symlink():
            legacy_names = sorted(p.name for p in legacy_rec_dir.iterdir())
            if legacy_names:
                warnings.append(
                    "leaving pre-existing /etc/silvasonic/recorder/ untouched ("
                    + ", ".join(legacy_names)
                    + ")"
                )
            else:
                warnings.append("leaving pre-existing /etc/silvasonic/recorder/ untouched (empty)")
        else:
            warnings.append("leaving pre-existing /etc/silvasonic/recorder untouched")
    ctx.rclone_available = shutil.which("rclone") is not None
    if not ctx.rclone_available:
        warnings.append(
            "rclone binary not found on PATH; silvasonic-processor.service calls 'rclone' "
            "directly for Cloud-Sync uploads (install rclone if Cloud-Sync is used)"
        )

    try:
        ctx.network_helper_enabled = _is_unit_enabled("silvasonic-network-helper.service")
        ctx.network_helper_active = _is_unit_active("silvasonic-network-helper.service")
        ctx.caddy_enabled = _is_unit_enabled("caddy.service")
        ctx.caddy_active = _is_unit_active("caddy.service")
    except _ArgvSecretGuardError:
        raise
    except MigrateError:
        pass

    return ctx


def cmd_check(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Run read-only Stage 1 -> Stage 2 precondition checks (M2)."""
    root: Path = args.root
    if args.old_repo is None:
        raise MigrateError(EXIT_USAGE, "--old-repo is required for 'check'")

    already, state, current = _is_already_migrated(root)
    if already:
        return EXIT_OK, {
            "ok": True,
            "command": "check",
            "dry_run": bool(args.dry_run),
            "already_migrated": True,
            "current_release": current,
            "completed_steps": list(state.get("completed_steps", [])) if state else [],
            "warnings": [],
            "failed_preconditions": [],
            "plan": [],
        }

    ctx = _evaluate_check(
        root=root,
        station_user=args.station_user,
        old_repo=args.old_repo,
        old_data_arg=args.old_data,
        container_user_arg=args.container_user,
        tarball=args.tarball,
        models_cache=args.models_cache,
        allow_model_download=bool(args.allow_model_download),
        gateway_address_arg=args.gateway_address,
    )

    ok = len(ctx.failed_preconditions) == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "command": "check",
        "dry_run": bool(args.dry_run),
        "already_migrated": False,
        "completed_steps": [],
        "warnings": list(ctx.warnings),
        "failed_preconditions": ctx.failed_preconditions,
        "current_release": ctx.current_release,
        "target_release": ctx.target_release,
        "user_version": ctx.user_version,
        "active_recorders": ctx.active_recorder_units,
        "recorder_instances": ctx.recorder_instances,
        "missing_models": ctx.missing_models,
        "missing_models_total_bytes": ctx.missing_models_total_bytes,
        "station_user": ctx.station_user_info,
        "container_service": ctx.container_service,
        "stage1_images": ctx.stage1_images,
        "leftovers": ctx.leftovers,
        "rclone_available": ctx.rclone_available,
        "gateway_address": ctx.gateway_address,
        "plan": (
            _build_forward_plan(
                ctx,
                args.tarball,
                ctx.gateway_address,
                models_cache=args.models_cache,
            )
            if ok
            else []
        ),
    }
    if not ok:
        payload["exit_code"] = EXIT_PRECONDITION
        payload["error_type"] = "PreconditionError"
        payload["error"] = f"{len(ctx.failed_preconditions)} precondition(s) failed: " + ", ".join(
            p["name"] for p in ctx.failed_preconditions
        )
        return EXIT_PRECONDITION, payload
    return EXIT_OK, payload


_POLL_INTERVAL_S = 0.1
_API_HEALTH_URL_ENV = "SILVASONIC_MIGRATE_API_HEALTH_URL"
_NETWORK_HELPER_MIGRATING_REL = "var/lib/.silvasonic-network-helper.migrating"

_SQLITE_SNAPSHOT_HELPER = """
import contextlib, json, os, sqlite3, stat, sys, urllib.parse

def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def _main():
    req = json.loads(sys.stdin.read())
    db_path = req["db_path"]
    snap_path = req["snapshot_path"]
    st = os.lstat(db_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"database path is not a regular file: {db_path}")
    wal_path = db_path + "-wal"
    has_nonempty_wal = False
    try:
        wst = os.lstat(wal_path)
        has_nonempty_wal = stat.S_ISREG(wst.st_mode) and wst.st_size > 0
    except OSError:
        has_nonempty_wal = False
    query = "mode=ro" if has_nonempty_wal else "mode=ro&immutable=1"
    uri = "file:" + urllib.parse.quote(db_path, safe="/") + "?" + query
    partial = snap_path + ".partial"
    with contextlib.suppress(OSError):
        os.unlink(partial)
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30.0)
        try:
            conn.execute("VACUUM INTO ?", (partial,))
        finally:
            conn.close()
        _sync(partial)
        os.replace(partial, snap_path)
        _sync(os.path.dirname(snap_path) or ".")
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(partial)
        raise
    print(json.dumps({"snapshot_path": snap_path, "size_bytes": os.stat(snap_path).st_size}))

try:
    _main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""

_SQLITE_SNAPSHOT_VERIFY_HELPER = """
import json, os, sqlite3, stat, sys, urllib.parse

def _main():
    req = json.loads(sys.stdin.read())
    snap_path = req["snapshot_path"]
    st = os.lstat(snap_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        raise RuntimeError(f"snapshot path is not a non-empty regular file: {snap_path}")
    uri = "file:" + urllib.parse.quote(snap_path, safe="/") + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity = [str(r[0]) for r in rows]
        uv_row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(uv_row[0]) if uv_row is not None else -1
    finally:
        conn.close()
    print(json.dumps({"integrity_check": integrity, "user_version": user_version}))

try:
    _main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""


def _fsync_dir(directory: Path) -> None:
    """Flush directory metadata to disk after an atomic rename."""
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _utc_stamp() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def _utc_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def _ensure_state_dir(root: Path) -> Path:
    """Create or tighten ``<root>/etc/silvasonic/stage2-migration`` (0700 root:root)."""
    state_dir = root / STATE_DIR_REL
    _install._ensure_dir_mode(state_dir.parent, mode=0o755, root=root)
    try:
        st: os.stat_result | None = os.lstat(state_dir)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MigrateError(EXIT_ERROR, f"refusing non-directory state dir: {state_dir}")
    else:
        os.mkdir(state_dir, 0o700)
    os.chmod(state_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(state_dir, 0, 0)
    return state_dir


def _atomic_write_strict(
    dest: Path,
    content: bytes,
    *,
    mode: int,
    uid: int,
    gid: int,
    root: Path | None = None,
) -> None:
    """Atomically write ``content`` to ``dest`` with exact permissions and ownership."""
    if dest.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink target: {dest}")
    _install._ensure_dir_mode(dest.parent, mode=0o755, root=root)
    clean_mode = mode & 0o777
    initial_mode = clean_mode & 0o600
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        initial_mode,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
            if os.geteuid() == 0:
                os.fchown(fh.fileno(), uid, gid)
            os.fchmod(fh.fileno(), clean_mode)
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _save_state(root: Path, state: dict[str, Any]) -> Path:
    """Persist structural ``state.json`` atomically (0600 root:root) without redaction.

    ``state.json`` holds a fixed set of structural fields and never stores secrets by
    construction; ``last_error`` is redacted by callers before it is placed in ``state``.
    """
    unknown = sorted(set(state.keys()) - _STATE_ALLOWED_KEYS)
    if unknown:
        raise MigrateError(
            EXIT_ERROR,
            f"refusing to persist unexpected non-structural state key(s): {', '.join(unknown)}",
        )
    state_dir = _ensure_state_dir(root)
    state_path = state_dir / "state.json"
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_strict(state_path, payload, mode=0o600, uid=0, gid=0, root=root)
    return state_path


def _resolve_api_health_url() -> str:
    raw = os.environ.get(_API_HEALTH_URL_ENV, "").strip()
    if not raw:
        return DEFAULT_API_HEALTH_URL
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise MigrateError(
            EXIT_USAGE,
            f"{_API_HEALTH_URL_ENV} must target loopback http://127.0.0.1, got {raw!r}",
        )
    return raw


def _run_installer(
    root: Path,
    sub_argv: list[str],
    *,
    timeout: float = DEFAULT_INSTALL_TIMEOUT_S,
) -> tuple[int, dict[str, Any] | None, str]:
    """Run ``deploy/native/install.py`` as a child process and return redacted outcome."""
    _register_structural_argv([sys.executable, str(_INSTALL_SCRIPT), str(root)])
    argv = [sys.executable, "-I", str(_INSTALL_SCRIPT), "--root", str(root), *sub_argv]
    proc = _run_cmd(argv, timeout=timeout, env_extra={"PYTHONDONTWRITEBYTECODE": "1"})
    safe_stdout = _redact_text(proc.stdout.strip(), root=root)
    safe_stderr = _redact_text(proc.stderr.strip(), root=root)
    parsed: dict[str, Any] | None = None
    if safe_stdout:
        with contextlib.suppress(json.JSONDecodeError):
            doc = json.loads(safe_stdout)
            if isinstance(doc, dict):
                parsed = _redact_json(doc, root=root)
    detail = ""
    if parsed is not None and isinstance(parsed.get("error"), str):
        detail = parsed["error"]
    elif safe_stderr:
        detail = safe_stderr
    elif safe_stdout:
        detail = safe_stdout[:400]
    else:
        detail = f"exit code {proc.returncode}"
    return proc.returncode, parsed, detail


def _is_allowlisted_station_env_key(key: str) -> bool:
    if key not in STATION_ENV_ALLOWLIST:
        return False
    if key in _EXCLUDED_ENV_EXACT:
        return False
    if any(key.startswith(prefix) for prefix in _EXCLUDED_ENV_PREFIXES):
        return False
    return not _is_secret_env_key(key)


def _ensure_credentials_dir(root: Path) -> Path:
    cred_dir = root / _install._CREDENTIALS_DIR_REL
    _install._ensure_dir_mode(cred_dir.parent, mode=0o755, root=root)
    if cred_dir.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink credentials dir: {cred_dir}")
    if not cred_dir.exists():
        os.mkdir(cred_dir, 0o700)
    elif not cred_dir.is_dir():
        raise MigrateError(EXIT_ERROR, f"credentials path is not a directory: {cred_dir}")
    os.chmod(cred_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(cred_dir, 0, 0)
    return cred_dir


def _verify_dir_identity(
    path: Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
    label: str,
) -> os.stat_result:
    """Verify ``path`` is a real directory (not a symlink) matching recorded ``(dev, ino)``."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise MigrateError(EXIT_ERROR, f"cannot lstat {label} {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise MigrateError(EXIT_ERROR, f"refusing symlink or non-directory {label}: {path}")
    if expected_dev is not None and st.st_dev != int(expected_dev):
        raise MigrateError(
            EXIT_ERROR,
            f"{label} device changed since preflight "
            f"(expected dev={expected_dev}, got dev={st.st_dev}): {path}",
        )
    if expected_ino is not None and st.st_ino != int(expected_ino):
        raise MigrateError(
            EXIT_ERROR,
            f"{label} inode changed since preflight "
            f"(expected ino={expected_ino}, got ino={st.st_ino}): {path}",
        )
    return st


def _chown_tree_nofollow(
    tree_root: Path,
    uid: int,
    gid: int,
    *,
    skip_top_dirs: frozenset[str] = frozenset(),
) -> None:
    """Recursively change ownership via fd-relative ``O_NOFOLLOW`` calls (never leaves tree)."""
    top_st = _verify_dir_identity(
        tree_root, expected_dev=None, expected_ino=None, label="chown root"
    )
    if os.geteuid() != 0:
        return
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    root_dev = top_st.st_dev

    def _walk_fd(dir_fd: int, *, is_top: bool) -> None:
        os.fchown(dir_fd, uid, gid)
        for name in os.listdir(dir_fd):
            if is_top and name in skip_top_dirs:
                continue
            est = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISDIR(est.st_mode):
                if est.st_dev != root_dev:
                    continue
                child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                try:
                    cst = os.fstat(child_fd)
                    if cst.st_dev != root_dev:
                        continue
                    _walk_fd(child_fd, is_top=False)
                finally:
                    os.close(child_fd)
            else:
                os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)

    try:
        top_fd = os.open(tree_root, dir_flags)
    except OSError as exc:
        raise MigrateError(EXIT_ERROR, f"cannot open chown root {tree_root}: {exc}") from exc
    try:
        fst = os.fstat(top_fd)
        if fst.st_dev != top_st.st_dev or fst.st_ino != top_st.st_ino:
            raise MigrateError(EXIT_ERROR, f"chown root changed while opening: {tree_root}")
        _walk_fd(top_fd, is_top=True)
    finally:
        os.close(top_fd)


def _tighten_network_helper_dir(nh_dir: Path) -> None:
    """Keep ``network-helper/`` at ``0700 root:root`` via fd-relative ``O_NOFOLLOW`` calls."""
    try:
        st = os.lstat(nh_dir)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(nh_dir, dir_flags)
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    if os.geteuid() == 0:
        _chown_tree_nofollow(nh_dir, 0, 0)


def _backup_recorder_dropins(root: Path, state: dict[str, Any]) -> None:
    """Copy every file in ``silvasonic-recorder@.service.d/`` before Step 11."""
    if "recorder_dropins_backup" in state:
        return
    state_dir = _ensure_state_dir(root)
    backup_dir = state_dir / "recorder-dropins-backup"
    if not backup_dir.exists():
        os.mkdir(backup_dir, 0o700)
    os.chmod(backup_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(backup_dir, 0, 0)

    dropin_dir = root / _install._DROPIN_DIR_REL
    entries: list[dict[str, Any]] = []
    existed = dropin_dir.is_dir() and not dropin_dir.is_symlink()
    if existed:
        for src in sorted(dropin_dir.iterdir()):
            st = os.lstat(src)
            if stat.S_ISLNK(st.st_mode):
                entries.append(
                    {
                        "name": src.name,
                        "is_symlink": True,
                        "link_target": os.readlink(src),
                        "mode": st.st_mode & 0o777,
                        "uid": st.st_uid,
                        "gid": st.st_gid,
                    }
                )
            elif stat.S_ISREG(st.st_mode):
                raw = src.read_bytes()
                dst = backup_dir / src.name
                _atomic_write_strict(
                    dst,
                    raw,
                    mode=st.st_mode & 0o777,
                    uid=0,
                    gid=0,
                    root=root,
                )
                entries.append(
                    {
                        "name": src.name,
                        "backup": src.name,
                        "is_symlink": False,
                        "mode": st.st_mode & 0o777,
                        "uid": st.st_uid,
                        "gid": st.st_gid,
                    }
                )
    state["recorder_dropins_dir_existed"] = existed
    state["recorder_dropins_backup"] = entries
    _save_state(root, state)


def _parse_iso_utc_epoch(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp with timezone into Unix epoch seconds, or None."""
    result: float | None = _load_recorder_check_module().parse_iso_utc_epoch(raw)
    return result


def _extract_recorder_recording_wall_s(doc: dict[str, Any], *, stopped_wall_s: float) -> float:
    """Return the Recorder's own wall-clock timestamp for its first new segment/recording."""
    return float(
        _load_recorder_check_module().extract_recorder_recording_wall_s(
            doc, stopped_wall_s=stopped_wall_s
        )
    )


def _verify_recorder_recording(
    root: Path,
    runtime_path: str,
    unit: str,
    expected_release: str,
    *,
    before_mtime_ns: int,
    started_wall_s: float,
    timeout_s: float,
    stopped_wall_s: float = 0.0,
    expected_uid: int | None = None,
    before_state: Any | None = None,
) -> tuple[bool, str, float | None]:
    """Wait until ``unit`` is active on ``expected_release`` and satisfies the shared check."""
    rc_mod = _load_recorder_check_module(root=root, release_id=expected_release)
    instance_id = _install._instance_from_unit(unit)
    status_path = _install.under_root(root, runtime_path) / instance_id / "status.json"
    config_path = (
        _install.under_root(root, STAGE2_DATA_ROOT) / "config" / "recorder" / f"{instance_id}.json"
    )
    effective_timeout_s = rc_mod.effective_recorder_check_timeout_s(timeout_s, config_path)
    ok, reason, rec_ts, _obs_state = rc_mod.verify_recorder_after_switch(
        unit=unit,
        instance_id=instance_id,
        status_path=status_path,
        expected_release=expected_release,
        before_mtime_ns=before_mtime_ns,
        switch_wall_s=started_wall_s,
        timeout_s=effective_timeout_s,
        is_unit_active=_is_unit_active,
        unit_main_pid=_install._unit_main_pid,
        read_proc_exe=lambda pid: _install._read_proc_exe(root, pid),
        exe_in_release=lambda exe, rel: _install._exe_in_release(root, exe, rel),
        read_and_validate_status=lambda p, inst: _install.read_and_validate_status(
            p, expected_instance_id=inst
        ),
        before_state=before_state,
        stopped_wall_s=stopped_wall_s,
        read_proc_uid=lambda pid: _read_proc_uid(root, pid),
        expected_uid=expected_uid,
        stale_reason="status_not_updated_after_start",
        poll_sleep=_poll_sleep,
    )
    return bool(ok), str(reason), rec_ts


def _check_recorder_still_recording(
    root: Path,
    runtime_path: str,
    unit: str,
    expected_release: str,
    *,
    expected_uid: int | None = None,
) -> tuple[bool, str]:
    """Single-shot check that ``unit`` is still active and reporting ``recording``."""
    rc_mod = _load_recorder_check_module(root=root, release_id=expected_release)
    instance_id = _install._instance_from_unit(unit)
    status_path = _install.under_root(root, runtime_path) / instance_id / "status.json"
    ok, reason = rc_mod.check_recorder_running(
        unit=unit,
        instance_id=instance_id,
        status_path=status_path,
        expected_release=expected_release,
        is_unit_active=_is_unit_active,
        unit_main_pid=_install._unit_main_pid,
        read_proc_exe=lambda pid: _install._read_proc_exe(root, pid),
        exe_in_release=lambda exe, rel: _install._exe_in_release(root, exe, rel),
        read_and_validate_status=lambda p, inst: _install.read_and_validate_status(
            p, expected_instance_id=inst
        ),
        read_proc_uid=lambda pid: _read_proc_uid(root, pid),
        expected_uid=expected_uid,
    )
    return bool(ok), str(reason)


def _poll_api_health(url: str, *, timeout_s: float) -> tuple[bool, str]:
    """Poll ``GET <url>`` with proxies disabled until HTTP 200 or timeout."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_s
    last_err = "no response"
    while True:
        try:
            with opener.open(url, timeout=min(5.0, max(0.5, deadline - time.monotonic()))) as resp:
                if resp.status == 200:
                    return True, "ok"
                last_err = f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_err = str(exc)
        if time.monotonic() >= deadline:
            return False, last_err
        _poll_sleep()


def _poll_controller_first_reconcile(
    root: Path,
    runtime_path: str,
    target_release: str,
    *,
    before_mtime_ns: int,
    started_wall_s: float,
    timeout_s: float,
) -> tuple[bool, str]:
    """Wait for native Controller's first full ``_reconcile_once()`` cycle.

    In ``services/controller/src/silvasonic/controller/native_service.py``,
    ``_setup()`` writes an initial ``controller/status.json`` before the loop
    starts where ``health.components.worker_markers.details`` and
    ``status_files.details`` are the placeholder ``"ok"``
    (``native_reconciler.py:849-850``).  Every completed ``_reconcile_once()``
    overwrites ``worker_markers`` to ``"enabled: ..."`` / ``"no workers
    enabled"`` and ``status_files`` to ``"<N> fresh"`` / ``"no status files"``
    (never ``"ok"``), and ``_record_loop_progress()`` writes the updated
    ``controller/status.json``.
    """
    status_path = _install.under_root(root, runtime_path) / "controller" / "status.json"
    deadline = time.monotonic() + timeout_s
    last_reason = "controller_status_missing"
    while True:
        if not _is_unit_active("silvasonic-controller.service"):
            last_reason = "silvasonic-controller.service not active"
        else:
            doc, st, err = _install.read_and_validate_status(
                status_path, expected_instance_id="controller"
            )
            if doc is None or st is None:
                last_reason = err or "controller status invalid"
            else:
                ts_val = float(doc["timestamp"])
                fresh = (
                    st.st_mtime_ns > before_mtime_ns
                    if before_mtime_ns > 0
                    else ts_val >= started_wall_s - 2.0 or st.st_mtime >= started_wall_s - 2.0
                )
                health = doc.get("health")
                comps = health.get("components") if isinstance(health, dict) else None
                if not fresh:
                    last_reason = "controller status not yet updated after Stage 2 start"
                elif doc.get("version") != target_release:
                    last_reason = f"controller version {doc.get('version')!r} != {target_release!r}"
                elif not isinstance(health, dict) or health.get("live") is not True:
                    last_reason = "controller health.live is not true"
                elif health.get("status") != "ok":
                    last_reason = f"controller health.status={health.get('status')!r}"
                elif not isinstance(comps, dict):
                    last_reason = "controller health.components missing"
                else:
                    rec_comp = comps.get("reconciler")
                    wm_comp = comps.get("worker_markers")
                    sf_comp = comps.get("status_files")
                    rec_ok = isinstance(rec_comp, dict) and rec_comp.get("healthy") is True
                    wm_details = wm_comp.get("details") if isinstance(wm_comp, dict) else None
                    sf_details = sf_comp.get("details") if isinstance(sf_comp, dict) else None
                    wm_reconciled = isinstance(wm_details, str) and wm_details.strip() not in (
                        "",
                        "ok",
                    )
                    sf_reconciled = isinstance(sf_details, str) and sf_details.strip() not in (
                        "",
                        "ok",
                    )
                    if not rec_ok:
                        last_reason = "controller reconciler component not healthy"
                    elif not (wm_reconciled and sf_reconciled):
                        last_reason = (
                            "controller has not yet published a post-reconcile status "
                            f"(worker_markers={wm_details!r}, status_files={sf_details!r})"
                        )
                    else:
                        return True, "ok"
        if time.monotonic() >= deadline:
            return False, last_reason
        _poll_sleep()


def _step_stop_containers(state: dict[str, Any]) -> None:
    """M5 Step 3: disable/stop user container service and stop silvasonic-* containers."""
    c_user = str(state["container_user"])
    c_uid = int(state["container_uid"])
    dis = _run_user_session(
        c_user,
        c_uid,
        ["systemctl", "--user", "disable", "--now", "silvasonic.service"],
        timeout=120.0,
    )
    if dis.returncode != 0 and (
        state.get("container_service_enabled_before")
        or state.get("container_service_active_before")
    ):
        detail = dis.stderr.strip() or dis.stdout.strip() or f"exit {dis.returncode}"
        raise MigrateError(EXIT_ERROR, f"failed to disable/stop user silvasonic.service: {detail}")

    ps1 = _run_user_session(c_user, c_uid, ["podman", "ps", "--format", "{{.Names}}"], timeout=30.0)
    if ps1.returncode != 0:
        detail = ps1.stderr.strip() or ps1.stdout.strip() or f"exit {ps1.returncode}"
        raise MigrateError(EXIT_ERROR, f"podman ps failed as {c_user}: {detail}")
    running = [
        line.strip() for line in ps1.stdout.splitlines() if line.strip().startswith("silvasonic-")
    ]
    if running:
        stop_proc = _run_user_session(c_user, c_uid, ["podman", "stop", *running], timeout=120.0)
        if stop_proc.returncode != 0:
            detail = (
                stop_proc.stderr.strip()
                or stop_proc.stdout.strip()
                or f"exit {stop_proc.returncode}"
            )
            raise MigrateError(EXIT_ERROR, f"podman stop failed: {detail}")

    ps2 = _run_user_session(c_user, c_uid, ["podman", "ps", "--format", "{{.Names}}"], timeout=30.0)
    if ps2.returncode != 0:
        detail = ps2.stderr.strip() or ps2.stdout.strip() or f"exit {ps2.returncode}"
        raise MigrateError(EXIT_ERROR, f"podman verification ps failed as {c_user}: {detail}")
    still_running = [
        line.strip() for line in ps2.stdout.splitlines() if line.strip().startswith("silvasonic-")
    ]
    if still_running:
        raise MigrateError(
            EXIT_ERROR,
            "silvasonic-* container(s) still running after podman stop: "
            + ", ".join(still_running),
        )


def _verify_snapshot_via_runuser(
    snap_path: Path, db_owner: Any, *, expected_uv: int | None
) -> None:
    """Verify snapshot passes ``PRAGMA integrity_check`` and matches recorded ``user_version``."""
    payload = json.dumps({"snapshot_path": str(snap_path)})
    _register_structural_argv([db_owner.user, sys.executable])
    proc = _run_cmd(
        [
            "runuser",
            "-u",
            db_owner.user,
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            _SQLITE_SNAPSHOT_VERIFY_HELPER,
        ],
        timeout=120.0,
        input_text=payload,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise MigrateError(EXIT_ERROR, f"snapshot verification failed: {detail}")
    try:
        info = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise MigrateError(
            EXIT_ERROR, f"snapshot verification returned invalid JSON: {exc}"
        ) from exc
    integrity = info.get("integrity_check")
    if integrity != ["ok"]:
        raise MigrateError(EXIT_ERROR, f"snapshot failed SQLite integrity_check: {integrity!r}")
    actual_uv = info.get("user_version")
    if expected_uv is not None and actual_uv != int(expected_uv):
        raise MigrateError(
            EXIT_ERROR,
            f"snapshot user_version {actual_uv!r} does not match source user_version "
            f"{int(expected_uv)}",
        )


def _step_snapshot_database(root: Path, state: dict[str, Any]) -> None:
    """M5 Step 4: VACUUM INTO snapshot as database owner beside (not inside) old data dir."""
    old_data_dir = _install.under_root(root, state["old_data_host"])
    _verify_dir_identity(
        old_data_dir,
        expected_dev=state.get("old_data_dev"),
        expected_ino=state.get("old_data_ino"),
        label="old data directory",
    )
    db_path = old_data_dir / "database" / "silvasonic.db"
    fallback_owner = _install.OwnerInfo(
        uid=int(state["old_data_uid"]),
        gid=int(state["old_data_gid"]),
        user=str(state["old_data_user"]),
        group=str(state["old_data_group"]),
    )
    try:
        db_owner = _install._resolve_db_owner(db_path, fallback_owner)
    except _install.InstallerError as exc:
        raise MigrateError(EXIT_ERROR, str(exc)) from exc

    expected_uv = int(state["user_version"]) if state.get("user_version") is not None else None
    existing_snap = state.get("snapshot_path")
    if isinstance(existing_snap, str) and existing_snap:
        existing_path = Path(existing_snap)
        if existing_path.is_file() and not existing_path.is_symlink():
            try:
                _verify_snapshot_via_runuser(existing_path, db_owner, expected_uv=expected_uv)
                snap_st = os.lstat(existing_path)
                state["snapshot_dev"] = snap_st.st_dev
                state["snapshot_ino"] = snap_st.st_ino
                return
            except (MigrateError, OSError) as _exc:
                pass

    stamp = _utc_stamp()
    base_name = f"silvasonic-stage1-snapshot-{stamp}.db"
    snap_path = old_data_dir.parent / base_name
    counter = 1
    while snap_path.exists():
        snap_path = old_data_dir.parent / f"silvasonic-stage1-snapshot-{stamp}-{counter}.db"
        counter += 1

    payload = json.dumps({"db_path": str(db_path), "snapshot_path": str(snap_path)})
    _register_structural_argv([db_owner.user, sys.executable])
    proc = _run_cmd(
        [
            "runuser",
            "-u",
            db_owner.user,
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            _SQLITE_SNAPSHOT_HELPER,
        ],
        timeout=600.0,
        input_text=payload,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise MigrateError(EXIT_ERROR, f"SQLite VACUUM INTO snapshot failed: {detail}")
    if not snap_path.is_file() or snap_path.is_symlink():
        raise MigrateError(EXIT_ERROR, f"snapshot file missing or not regular at {snap_path}")
    snap_st = os.lstat(snap_path)
    if stat.S_ISLNK(snap_st.st_mode) or not stat.S_ISREG(snap_st.st_mode) or snap_st.st_size == 0:
        raise MigrateError(EXIT_ERROR, f"snapshot file missing or empty at {snap_path}")
    _verify_snapshot_via_runuser(snap_path, db_owner, expected_uv=expected_uv)
    state["snapshot_path"] = str(snap_path)
    state["snapshot_dev"] = snap_st.st_dev
    state["snapshot_ino"] = snap_st.st_ino
    state["snapshot_created_at"] = _utc_iso()


def _resolve_effective_models_cache(
    root: Path,
    args_models_cache: Path | None,
    state: dict[str, Any] | None = None,
) -> Path:
    """Return the effective local model cache directory for pre-stop fetch and offline install."""
    if args_models_cache is not None:
        return args_models_cache
    if state is not None:
        recorded = state.get("models_cache_path")
        if isinstance(recorded, str) and recorded:
            return Path(recorded)
    return root / STATE_DIR_REL / "models-cache"


def _ensure_cache_dir_nofollow(cache_dir: Path, rel_parts: list[str]) -> Path:
    """Create ``cache_dir`` and optional relative subdirectories without following symlinks."""
    if cache_dir.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink model cache directory: {cache_dir}")
    if cache_dir.exists():
        if not cache_dir.is_dir():
            raise MigrateError(EXIT_ERROR, f"model cache path is not a directory: {cache_dir}")
    else:
        for parent in reversed(list(cache_dir.parents)):
            if parent.is_symlink():
                raise MigrateError(
                    EXIT_ERROR,
                    f"refusing symlink ancestor {parent} for model cache {cache_dir}",
                )
        cache_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(cache_dir, 0o700)

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        cur_fd = os.open(cache_dir, flags)
    except OSError as exc:
        raise MigrateError(
            EXIT_ERROR, f"cannot safely open model cache directory {cache_dir}: {exc}"
        ) from exc

    cur_path = cache_dir
    try:
        for part in rel_parts:
            if not part or part in (".", "..") or "/" in part or "\x00" in part:
                raise MigrateError(EXIT_ERROR, f"invalid model cache subdir component: {part!r}")
            try:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise MigrateError(
                    EXIT_ERROR, f"cannot create model cache subdir {cur_path / part}: {exc}"
                ) from exc
            try:
                next_fd = os.open(part, flags, dir_fd=cur_fd)
            except OSError as exc:
                raise MigrateError(
                    EXIT_ERROR,
                    f"refusing symlink or non-directory {cur_path / part} in model cache: {exc}",
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            cur_path = cur_path / part
    finally:
        with contextlib.suppress(OSError):
            os.close(cur_fd)
    return cur_path


def _verify_cached_file_integrity(
    path: Path,
    *,
    expected_sha256: str | None,
    expected_size: int | None,
    archive_members: list[Any] | None = None,
) -> tuple[bool, str]:
    """Verify a regular non-symlink file's size, SHA-256, and (optionally) ZIP members."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        return False, f"cannot open {path}: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, f"{path} is not a regular file"
        if expected_size is not None and st.st_size != expected_size:
            return False, f"size mismatch: expected {expected_size} bytes, got {st.st_size} bytes"
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            if expected_sha256 is not None or expected_size is not None:
                digest = hashlib.sha256()
                total = 0
                while True:
                    chunk = fh.read(_install._MODEL_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    digest.update(chunk)
                if expected_size is not None and total != expected_size:
                    return (
                        False,
                        f"size mismatch: expected {expected_size} bytes, got {total} bytes",
                    )
                if expected_sha256 is not None and digest.hexdigest() != expected_sha256:
                    return (
                        False,
                        f"SHA-256 mismatch: expected {expected_sha256}, got {digest.hexdigest()}",
                    )
            if archive_members:
                fh.seek(0)
                try:
                    with zipfile.ZipFile(fh, "r") as zf:
                        for asset in archive_members:
                            info = _install._verify_archive_member_info(
                                zf,
                                asset.archive_member,
                                path.name,
                                expected_size_bytes=asset.size_bytes,
                            )
                            m_hash = hashlib.sha256()
                            m_total = 0
                            with zf.open(info, "r") as m_fh:
                                while True:
                                    chunk = m_fh.read(_install._MODEL_CHUNK_BYTES)
                                    if not chunk:
                                        break
                                    m_total += len(chunk)
                                    if asset.size_bytes is not None and m_total > asset.size_bytes:
                                        return (
                                            False,
                                            f"archive member {asset.archive_member!r} exceeded "
                                            f"size_bytes {asset.size_bytes}",
                                        )
                                    m_hash.update(chunk)
                            if asset.size_bytes is not None and m_total != asset.size_bytes:
                                return (
                                    False,
                                    f"archive member {asset.archive_member!r} size mismatch: "
                                    f"expected {asset.size_bytes}, got {m_total}",
                                )
                            if m_hash.hexdigest() != asset.sha256:
                                return (
                                    False,
                                    f"archive member {asset.archive_member!r} SHA-256 mismatch: "
                                    f"expected {asset.sha256}, got {m_hash.hexdigest()}",
                                )
                except (zipfile.BadZipFile, _install.InstallerError, OSError) as exc:
                    return False, f"invalid archive {path.name}: {exc}"
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    return True, ""


def _commit_verified_part(part_path: Path, dest_path: Path) -> None:
    """Atomically promote a verified ``.part`` file to ``dest_path`` and fsync its parent dir."""
    if dest_path.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink model cache target: {dest_path}")
    with contextlib.suppress(OSError):
        os.chmod(part_path, 0o644)
    os.replace(part_path, dest_path)
    _fsync_dir(dest_path.parent)


def _download_https_resumable(
    url: str,
    dest_path: Path,
    *,
    expected_sha256: str | None,
    expected_size: int | None,
    max_bytes: int | None = None,
    archive_members: list[Any] | None = None,
    timeout_s: float = _install._MODEL_DOWNLOAD_TIMEOUT_S,
) -> None:
    """Download ``url`` into ``dest_path`` resumable via HTTP Range and hash-verified."""
    try:
        _install._validate_model_https_url(url, label="model download URL")
    except _install.InstallerError as exc:
        raise MigrateError(EXIT_ERROR, str(exc)) from exc

    if dest_path.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink model cache target: {dest_path}")
    part_path = dest_path.parent / f".{dest_path.name}.part"
    if part_path.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink partial download file: {part_path}")

    size_cap: int | None = expected_size if expected_size is not None else max_bytes
    size_label = "manifest size_bytes" if expected_size is not None else "maximum allowed size"

    existing_bytes = 0
    if part_path.exists():
        st = os.lstat(part_path)
        if not stat.S_ISREG(st.st_mode):
            raise MigrateError(
                EXIT_ERROR, f"partial download path is not a regular file: {part_path}"
            )
        if size_cap is not None and st.st_size > size_cap:
            part_path.unlink()
        elif expected_size is not None and st.st_size == expected_size:
            ok_prev, _ = _verify_cached_file_integrity(
                part_path,
                expected_sha256=expected_sha256,
                expected_size=expected_size,
                archive_members=archive_members,
            )
            if ok_prev:
                _commit_verified_part(part_path, dest_path)
                return
            part_path.unlink()
        else:
            existing_bytes = st.st_size

    for attempt in range(2):
        _check_interrupted()
        headers: dict[str, str] = {"User-Agent": "silvasonic-migrator/2.0"}
        if existing_bytes > 0:
            headers["Range"] = f"bytes={existing_bytes}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            response_cm = urllib.request.urlopen(req, timeout=timeout_s)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and existing_bytes > 0 and attempt == 0:
                ok_416, _ = _verify_cached_file_integrity(
                    part_path,
                    expected_sha256=expected_sha256,
                    expected_size=expected_size,
                    archive_members=archive_members,
                )
                if ok_416:
                    _commit_verified_part(part_path, dest_path)
                    return
                with contextlib.suppress(OSError):
                    part_path.unlink()
                existing_bytes = 0
                continue
            raise MigrateError(EXIT_ERROR, f"model download failed for {url}: {exc}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MigrateError(EXIT_ERROR, f"model download failed for {url}: {exc}") from exc

        oversized = False
        try:
            with response_cm as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                resp_headers = getattr(response, "headers", None)
                resuming_range = existing_bytes > 0 and status == 206
                if resuming_range and resp_headers is not None:
                    content_range = resp_headers.get("Content-Range")
                    if content_range is not None and not str(content_range).strip().startswith(
                        f"bytes {existing_bytes}-"
                    ):
                        resuming_range = False
                if size_cap is not None and resp_headers is not None:
                    cl_raw = resp_headers.get("Content-Length")
                    if cl_raw is not None:
                        with contextlib.suppress(ValueError):
                            declared = int(str(cl_raw).strip())
                            projected = (existing_bytes + declared) if resuming_range else declared
                            if projected > size_cap:
                                oversized = True
                                raise MigrateError(
                                    EXIT_ERROR,
                                    f"declared download size {projected} exceeds {size_label} "
                                    f"{size_cap} for {url}",
                                )

                if resuming_range:
                    fd = os.open(part_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
                    open_mode = "r+b"
                    total = existing_bytes
                else:
                    fd = os.open(
                        part_path,
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                    )
                    open_mode = "wb"
                    total = 0

                with os.fdopen(fd, open_mode) as out_fh:
                    if resuming_range:
                        out_fh.seek(existing_bytes)
                    try:
                        while True:
                            _check_interrupted()
                            read_len = _install._MODEL_CHUNK_BYTES
                            if size_cap is not None:
                                remaining = (size_cap + 1) - total
                                if remaining <= 0:
                                    oversized = True
                                    raise MigrateError(
                                        EXIT_ERROR,
                                        f"download for {url} exceeded {size_label} {size_cap}",
                                    )
                                read_len = min(read_len, remaining)
                            chunk = response.read(read_len)
                            if not chunk:
                                break
                            total += len(chunk)
                            if size_cap is not None and total > size_cap:
                                oversized = True
                                raise MigrateError(
                                    EXIT_ERROR,
                                    f"download for {url} exceeded {size_label} {size_cap}",
                                )
                            out_fh.write(chunk)
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                    except BaseException:
                        with contextlib.suppress(OSError):
                            out_fh.flush()
                        raise
        except _MigrationInterruptedError:
            raise
        except MigrateError:
            if oversized:
                with contextlib.suppress(OSError):
                    part_path.unlink()
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MigrateError(EXIT_ERROR, f"model download failed for {url}: {exc}") from exc
        break

    ok_final, reason = _verify_cached_file_integrity(
        part_path,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
        archive_members=archive_members,
    )
    if not ok_final:
        with contextlib.suppress(OSError):
            part_path.unlink()
        raise MigrateError(
            EXIT_ERROR,
            f"downloaded model verification failed for {url}: {reason}",
        )
    _commit_verified_part(part_path, dest_path)


def _reverify_post_fetch_preflight(
    root: Path,
    state: dict[str, Any],
    *,
    pending_install_bytes: int = 0,
) -> None:
    """Re-verify time-sensitive preflight facts after ``fetch_models``, before stopping Stage 1."""
    try:
        live_active = list(_install._list_active_recorder_units())
        non_active = _list_non_active_recorder_units()
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_ERROR, f"failed to re-check active Recorders after fetch_models: {exc}"
        ) from exc

    recorded: list[str] = list(state.get("active_recorders", []))
    if non_active or set(live_active) != set(recorded):
        raise MigrateError(
            EXIT_ERROR,
            "active Recorder unit set changed after preflight "
            f"(preflight={recorded}, active={live_active}, non_active={non_active}); "
            "Stage 1 was not stopped — run 'rollback' (no-op) then retry 'forward' "
            "to re-run preflight with the current Recorders",
        )

    runtime_path = str(state.get("stage1_runtime_path") or STAGE2_RUNTIME_PATH)
    now = time.time()
    bad_recorders: list[str] = []
    for unit in recorded:
        inst_id = _install._instance_from_unit(unit)
        status_path = _install.under_root(root, runtime_path) / inst_id / "status.json"
        doc, _st, err = _install.read_and_validate_status(status_path, expected_instance_id=inst_id)
        if doc is None:
            bad_recorders.append(f"{inst_id}: {err or 'unreadable status'}")
            continue
        rec = doc.get("recorder")
        rec_state = rec.get("state") if isinstance(rec, dict) else None
        if rec_state != "recording":
            bad_recorders.append(f"{inst_id}: state={rec_state!r} (expected 'recording')")
            continue
        interval_raw = doc.get("interval_s")
        interval_s = float(interval_raw) if isinstance(interval_raw, (int, float)) else 10.0
        max_age_s = max(3.0 * interval_s, 60.0)
        age_s = now - float(doc["timestamp"])
        if age_s > max_age_s:
            bad_recorders.append(f"{inst_id}: status stale ({age_s:.0f}s > {max_age_s:.0f}s)")
    if bad_recorders:
        raise MigrateError(
            EXIT_ERROR,
            "Recorder(s) no longer reporting fresh 'recording' after fetch_models: "
            + "; ".join(bad_recorders),
        )

    old_data_dir = _install.under_root(root, state["old_data_host"])
    if old_data_dir.is_dir() and not old_data_dir.is_symlink():
        db_bytes = _database_total_bytes(old_data_dir / "database" / "silvasonic.db")
        effective_cache = _resolve_effective_models_cache(root, None, state)
        data_model_bytes, _ = _required_model_space_bytes(
            old_data_dir,
            effective_cache,
            pending_install_bytes=pending_install_bytes,
            pending_download_bytes=0,
        )
        required_bytes = 2 * db_bytes + FREE_SPACE_MIN_EXTRA_BYTES + data_model_bytes
        try:
            free_bytes = _disk_free_bytes(old_data_dir)
        except OSError as exc:
            raise MigrateError(
                EXIT_ERROR, f"cannot re-check free space on {old_data_dir}: {exc}"
            ) from exc
        if free_bytes < required_bytes:
            raise MigrateError(
                EXIT_ERROR,
                f"insufficient free space on {old_data_dir} after fetch_models: "
                f"{free_bytes} bytes free, need at least {required_bytes}",
            )


def _step_fetch_models(
    root: Path,
    state: dict[str, Any],
    *,
    tarball: Path,
    models_cache: Path,
    timeout_s: float = _install._MODEL_DOWNLOAD_TIMEOUT_S,
) -> None:
    """R1 Step 2: fetch and hash-verify every missing manifest model before stopping Stage 1."""
    try:
        manifest, _files, _release_id = _install._read_and_verify_tarball(tarball)
        raw_models = manifest.get("models")
        assets = _install._validate_manifest_models(raw_models if raw_models is not None else [])
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_ERROR, f"failed to read manifest models from {tarball}: {exc}"
        ) from exc

    old_data_dir = _install.under_root(root, state["old_data_host"])
    missing_direct: list[Any] = []
    missing_archives: dict[str, list[Any]] = {}
    pending_install_bytes = 0
    for asset in assets:
        present_in_data = False
        try:
            present_in_data = bool(_install._check_existing_model(old_data_dir, asset))
        except _install.InstallerError:
            present_in_data = False
        if present_in_data:
            continue
        if asset.size_bytes is not None:
            pending_install_bytes += asset.size_bytes
        if _verify_cached_model_readonly(models_cache, asset):
            continue
        if asset.archive_url is None:
            missing_direct.append(asset)
        else:
            missing_archives.setdefault(asset.archive_url, []).append(asset)

    if missing_direct or missing_archives:
        _ensure_cache_dir_nofollow(models_cache, [])

        for asset in missing_direct:
            _check_interrupted()
            parts = asset.path.split("/")
            parent_dir = _ensure_cache_dir_nofollow(models_cache, parts[:-1])
            dest_path = parent_dir / parts[-1]
            _download_https_resumable(
                asset.source_url,
                dest_path,
                expected_sha256=asset.sha256,
                expected_size=asset.size_bytes,
                timeout_s=timeout_s,
            )

        for archive_url, group_assets in missing_archives.items():
            _check_interrupted()
            archive_shas = {a.archive_sha256 for a in group_assets if a.archive_sha256 is not None}
            if len(archive_shas) > 1:
                raise MigrateError(
                    EXIT_ERROR,
                    f"conflicting archive_sha256 values in manifest for {archive_url}",
                )
            archive_sha256 = next(iter(archive_shas), None)
            try:
                archive_name = _install._archive_filename(archive_url)
            except _install.InstallerError as exc:
                raise MigrateError(EXIT_ERROR, str(exc)) from exc
            dest_path = models_cache / archive_name
            member_sizes = [a.size_bytes for a in group_assets]
            if all(s is not None for s in member_sizes):
                base_cap = sum(int(s) for s in member_sizes if s is not None) + (
                    _ARCHIVE_MAX_EXTRA_BYTES
                )
            else:
                base_cap = _ARCHIVE_DEFAULT_MAX_BYTES
            try:
                disk_cap = max(0, _disk_free_bytes(models_cache) - FREE_SPACE_MIN_EXTRA_BYTES)
            except OSError:
                disk_cap = base_cap
            archive_max_bytes = min(base_cap, disk_cap)
            if archive_max_bytes <= 0:
                raise MigrateError(
                    EXIT_ERROR,
                    f"insufficient free space on {models_cache} to download archive {archive_name} "
                    "while preserving 1 GiB reserve",
                )
            _download_https_resumable(
                archive_url,
                dest_path,
                expected_sha256=archive_sha256,
                expected_size=None,
                max_bytes=archive_max_bytes,
                archive_members=group_assets,
                timeout_s=timeout_s,
            )

    _reverify_post_fetch_preflight(
        root,
        state,
        pending_install_bytes=pending_install_bytes,
    )


def _step_move_leftovers(root: Path, state: dict[str, Any]) -> None:
    """M5 Step 5: move Stage 1 journald/network-helper leftovers into the state directory."""
    state_dir = _ensure_state_dir(root)
    leftovers_dir = state_dir / "leftovers"
    if not leftovers_dir.exists():
        os.mkdir(leftovers_dir, 0o700)
    os.chmod(leftovers_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(leftovers_dir, 0, 0)

    moved: list[dict[str, Any]] = list(state.get("moved_leftovers", []))
    by_rel: dict[str, dict[str, Any]] = {str(entry["rel"]): entry for entry in moved}
    for rel in LEFTOVER_RELS:
        src = root / rel
        if rel in by_rel:
            dst_prev = leftovers_dir / str(by_rel[rel]["backup"])
            if (src.exists() or src.is_symlink()) and not (
                dst_prev.exists() or dst_prev.is_symlink()
            ):
                os.replace(src, dst_prev)
                parent = src.parent
                if parent.name.endswith(".d") and parent.is_dir() and not parent.is_symlink():
                    with contextlib.suppress(OSError):
                        if not any(parent.iterdir()):
                            parent.rmdir()
            continue
        if not src.exists() and not src.is_symlink():
            continue
        st = os.lstat(src)
        is_link = stat.S_ISLNK(st.st_mode)
        link_target = os.readlink(src) if is_link else None
        dst = _unique_aside_path(leftovers_dir, rel.replace("/", "__"))
        backup_name = dst.name
        # Persist the leftover record BEFORE os.replace so a kill right after moving the file
        # never strands the leftover in the state directory on resume/rollback.
        entry = {
            "rel": rel,
            "backup": backup_name,
            "mode": st.st_mode & 0o777,
            "uid": st.st_uid,
            "gid": st.st_gid,
            "is_symlink": is_link,
            "link_target": link_target,
        }
        moved.append(entry)
        by_rel[rel] = entry
        state["moved_leftovers"] = list(moved)
        _save_state(root, state)
        os.replace(src, dst)
        parent = src.parent
        if parent.name.endswith(".d") and parent.is_dir() and not parent.is_symlink():
            with contextlib.suppress(OSError):
                if not any(parent.iterdir()):
                    parent.rmdir()
    state["moved_leftovers"] = moved


def _step_ensure_station_user(root: Path, state: dict[str, Any]) -> None:
    """M5 Step 6: create system user/group if absent, or keep existing station user."""
    station_user = str(state["station_user"])
    existing = _lookup_user(root, station_user)
    if existing is not None:
        state["created_station_user"] = False
        state["created_station_group"] = False
        state["station_uid"] = existing[0]
        state["station_gid"] = existing[1]
        state["station_group"] = existing[2]
        return

    group_existed = _lookup_group(root, station_user) is not None
    cmd = [
        "useradd",
        *(["--root", str(root)] if root != Path("/") else []),
        "--system",
        *(["-g", station_user] if group_existed else ["--user-group"]),
        "--no-create-home",
        "--home-dir",
        STAGE2_DATA_ROOT,
        "--shell",
        "/usr/sbin/nologin",
        station_user,
    ]
    proc = _run_cmd(cmd, timeout=30.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise MigrateError(EXIT_ERROR, f"useradd failed for {station_user!r}: {detail}")

    created = _lookup_user(root, station_user)
    if created is None:
        raise MigrateError(
            EXIT_ERROR, f"useradd succeeded but user {station_user!r} still cannot be resolved"
        )
    state["created_station_user"] = True
    state["created_station_group"] = not group_existed
    state["station_uid"] = created[0]
    state["station_gid"] = created[1]
    state["station_group"] = created[2]


def _step_write_credentials(
    root: Path,
    state: dict[str, Any],
    *,
    gateway_address_arg: str | None,
) -> None:
    """M5 Step 7: write encryption-key, gateway.env, and optional fleet files."""
    old_repo_dir = _state_old_repo_dir(root, state)
    env_file = old_repo_dir / ".env"
    if env_file.is_symlink() or not env_file.is_file():
        raise MigrateError(EXIT_ERROR, f"cannot read Stage 1 .env: {env_file}")
    parsed = parse_dotenv(env_file.read_text(encoding="utf-8"))

    enc_key = parsed.get("SILVASONIC_ENCRYPTION_KEY", "")
    gw_hash = parsed.get("SILVASONIC_GATEWAY_PASSWORD_HASH", "")
    gw_user = parsed.get("SILVASONIC_GATEWAY_USER", "").strip() or DEFAULT_GATEWAY_USER
    if not _is_valid_encryption_key(enc_key):
        raise MigrateError(EXIT_ERROR, "SILVASONIC_ENCRYPTION_KEY in .env is invalid")
    if not gw_hash or "\n" in gw_hash or "\r" in gw_hash:
        raise MigrateError(EXIT_ERROR, "SILVASONIC_GATEWAY_PASSWORD_HASH in .env is invalid")
    if "\n" in gw_user or "\r" in gw_user:
        raise MigrateError(EXIT_ERROR, "SILVASONIC_GATEWAY_USER contains newline")

    written: list[str] = list(state.get("written_credential_files", []))
    preexisting_backups: list[dict[str, Any]] = list(
        state.get("preexisting_credential_backups", [])
    )
    backed_up_rels = {str(entry["rel"]) for entry in preexisting_backups}

    def _track(rel: str) -> None:
        if rel not in written:
            written.append(rel)
            state["written_credential_files"] = list(written)
            _save_state(root, state)

    def _preserve_existing_file(rel: str) -> None:
        if rel in backed_up_rels or rel in written:
            return
        src = root / rel
        if not src.exists() and not src.is_symlink():
            return
        state_dir = _ensure_state_dir(root)
        backup_dir = state_dir / "preexisting-credentials"
        if not backup_dir.exists():
            os.mkdir(backup_dir, 0o700)
        os.chmod(backup_dir, 0o700)
        if os.geteuid() == 0:
            os.chown(backup_dir, 0, 0)
        st = os.lstat(src)
        is_sym = stat.S_ISLNK(st.st_mode)
        dst = _unique_aside_path(backup_dir, rel.replace("/", "__"))
        backup_name = dst.name
        preexisting_backups.append(
            {
                "rel": rel,
                "backup": backup_name,
                "is_symlink": is_sym,
                "mode": stat.S_IMODE(st.st_mode),
                "uid": st.st_uid,
                "gid": st.st_gid,
            }
        )
        backed_up_rels.add(rel)
        state["preexisting_credential_backups"] = list(preexisting_backups)
        _save_state(root, state)
        os.replace(src, dst)
        if not is_sym:
            os.chmod(dst, 0o600)
            if os.geteuid() == 0:
                os.chown(dst, 0, 0)

    _ensure_credentials_dir(root)
    enc_path = root / _install._ENCRYPTION_KEY_REL
    if enc_path.exists():
        existing_key = enc_path.read_text(encoding="utf-8").strip()
        _register_secret(existing_key, active_credential=True)
        if not hmac.compare_digest(existing_key, enc_key):
            raise MigrateError(
                EXIT_ERROR,
                f"existing {enc_path} disagrees with .env SILVASONIC_ENCRYPTION_KEY",
            )
    else:
        _track(_install._ENCRYPTION_KEY_REL)
        _atomic_write_strict(enc_path, enc_key.encode("ascii"), mode=0o600, uid=0, gid=0, root=root)

    gw_lines = [
        f"SILVASONIC_GATEWAY_USER={gw_user}",
        f"SILVASONIC_GATEWAY_PASSWORD_HASH={gw_hash}",
    ]
    if gateway_address_arg is not None:
        _parse_gateway_address(gateway_address_arg)
        gw_lines.append(f"SILVASONIC_GATEWAY_ADDRESS={gateway_address_arg.strip()}")
    gw_rel = "etc/silvasonic/gateway.env"
    _preserve_existing_file(gw_rel)
    _track(gw_rel)
    _atomic_write_strict(
        root / gw_rel,
        ("\n".join(gw_lines) + "\n").encode("utf-8"),
        mode=0o600,
        uid=0,
        gid=0,
        root=root,
    )

    fleet_url = parsed.get("SILVASONIC_FLEET_URL", "").strip()
    fleet_token = parsed.get(FLEET_TOKEN_KEY, "").strip()
    if fleet_url:
        if not fleet_token or "\n" in fleet_token or "\r" in fleet_token:
            raise MigrateError(
                EXIT_ERROR, "SILVASONIC_FLEET_URL is set without a valid SILVASONIC_FLEET_TOKEN"
            )
        fleet_lines: list[str] = []
        for fkey in FLEET_ENV_NON_SECRET_KEYS:
            fval = parsed.get(fkey, "").strip()
            if fval:
                if "\n" in fval or "\r" in fval:
                    raise MigrateError(EXIT_ERROR, f"{fkey} contains newline")
                fleet_lines.append(f"{fkey}={fval}")
        station_gid = int(state["station_gid"])
        fleet_env_rel = "etc/silvasonic/fleet.env"
        _preserve_existing_file(fleet_env_rel)
        _track(fleet_env_rel)
        _atomic_write_strict(
            root / fleet_env_rel,
            ("\n".join(fleet_lines) + "\n").encode("utf-8"),
            mode=0o640,
            uid=0,
            gid=station_gid,
            root=root,
        )

        fleet_tok_rel = f"{_install._CREDENTIALS_DIR_REL}/fleet-token"
        _preserve_existing_file(fleet_tok_rel)
        _track(fleet_tok_rel)
        _atomic_write_strict(
            root / fleet_tok_rel,
            fleet_token.encode("utf-8"),
            mode=0o600,
            uid=0,
            gid=0,
            root=root,
        )

    state["written_credential_files"] = written
    state["preexisting_credential_backups"] = preexisting_backups


def _key_sha256(raw: str) -> str:
    """Return hex SHA-256 of a stripped encryption key string (never returns the key)."""
    return hashlib.sha256(raw.strip().encode("ascii")).hexdigest()


def _read_env_encryption_key(root: Path, state: dict[str, Any]) -> str | None:
    """Read and register unwrapped ``SILVASONIC_ENCRYPTION_KEY`` from Stage 1 ``.env``."""
    try:
        env_file = _state_old_repo_dir(root, state) / ".env"
        if env_file.is_symlink() or not env_file.is_file():
            return None
        parsed = parse_dotenv(env_file.read_text(encoding="utf-8"))
    except (MigrateError, OSError, UnicodeDecodeError) as _exc:
        return None
    val = parsed.get("SILVASONIC_ENCRYPTION_KEY", "").strip()
    if val:
        _register_secret(val, active_credential=True)
    return val or None


def _verify_stage2_key_before_installer(
    root: Path,
    state: dict[str, Any],
    *,
    require_stage2_env: bool = False,
) -> None:
    """Ensure the station's recorded encryption key is present before invoking ``install.py``."""
    expected_hash = state.get("encryption_key_sha256")
    if isinstance(expected_hash, str) and expected_hash:
        key_path = root / _install._ENCRYPTION_KEY_REL
        if key_path.is_symlink() or not key_path.is_file():
            raise MigrateError(
                EXIT_ERROR,
                f"refusing to invoke install.py: encryption key missing at {key_path}",
            )
        try:
            raw = key_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise MigrateError(
                EXIT_ERROR, f"refusing to invoke install.py: cannot read {key_path}: {exc}"
            ) from exc
        _register_secret(raw, active_credential=True)
        if not hmac.compare_digest(_key_sha256(raw), expected_hash):
            raise MigrateError(
                EXIT_ERROR,
                f"refusing to invoke install.py: {key_path} does not match recorded station key",
            )
    if require_stage2_env:
        try:
            st_env = _install.read_station_env(root)
        except (_install.InstallerError, OSError) as exc:
            raise MigrateError(
                EXIT_ERROR,
                f"refusing to invoke install.py: cannot read Stage 2 station.env: {exc}",
            ) from exc
        if st_env.data_root != STAGE2_DATA_ROOT:
            raise MigrateError(
                EXIT_ERROR,
                f"refusing to invoke install.py: station.env data_root is {st_env.data_root!r}, "
                f"expected {STAGE2_DATA_ROOT!r}",
            )


def _restore_and_verify_stage1_encryption_key(
    root: Path, state: dict[str, Any], *, verify_env_key: bool = True
) -> None:
    """Ensure Stage 1's original encryption key is intact and never left moved aside."""
    expected_hash = state.get("encryption_key_sha256")
    if not isinstance(expected_hash, str) or not expected_hash:
        return
    enc_path = root / _install._ENCRYPTION_KEY_REL
    state_dir = _ensure_state_dir(root)
    pre_existed = bool(state.get("pre_existing_encryption_key", False))

    if pre_existed:
        key_ok = False
        if enc_path.is_file() and not enc_path.is_symlink():
            with contextlib.suppress(OSError, UnicodeDecodeError):
                cur = enc_path.read_text(encoding="utf-8").strip()
                _register_secret(cur, active_credential=True)
                key_ok = hmac.compare_digest(_key_sha256(cur), expected_hash)
        if not key_ok:
            if enc_path.exists() or enc_path.is_symlink():
                _move_live_file_aside(enc_path, state_dir, "encryption-key__foreign")
            _ensure_credentials_dir(root)
            restored_from_aside = False
            for folder_name in ("preexisting-credentials", "rollback-aside"):
                folder = state_dir / folder_name
                if not folder.is_dir():
                    continue
                for cand in sorted(folder.iterdir()):
                    if not cand.is_file() or cand.is_symlink():
                        continue
                    if "encryption-key" not in cand.name:
                        continue
                    try:
                        cand_raw = cand.read_text(encoding="utf-8").strip()
                    except (OSError, UnicodeDecodeError) as _exc:
                        continue
                    _register_secret(cand_raw, active_credential=True)
                    if hmac.compare_digest(_key_sha256(cand_raw), expected_hash):
                        os.replace(cand, enc_path)
                        os.chmod(enc_path, 0o600)
                        if os.geteuid() == 0:
                            os.chown(enc_path, 0, 0)
                        restored_from_aside = True
                        break
                if restored_from_aside:
                    break
            if not restored_from_aside:
                env_key = _read_env_encryption_key(root, state)
                if env_key is None or not hmac.compare_digest(_key_sha256(env_key), expected_hash):
                    raise MigrateError(
                        EXIT_ERROR,
                        "rollback cannot restore pre-existing encryption-key: "
                        "no matching original key found in state backups or Stage 1 .env",
                    )
                _atomic_write_strict(
                    enc_path,
                    env_key.encode("ascii"),
                    mode=0o600,
                    uid=0,
                    gid=0,
                    root=root,
                )
        # Re-read and verify hash on disk.
        if enc_path.is_symlink() or not enc_path.is_file():
            raise MigrateError(EXIT_ERROR, f"rollback failed: {enc_path} is missing after restore")
        final_raw = enc_path.read_text(encoding="utf-8").strip()
        _register_secret(final_raw, active_credential=True)
        if not hmac.compare_digest(_key_sha256(final_raw), expected_hash):
            raise MigrateError(
                EXIT_ERROR, f"rollback failed: {enc_path} hash mismatch after restore"
            )
    else:
        # Station had no /etc/silvasonic/credentials/encryption-key before forward: never leave
        # a generated/foreign key behind at that path, and verify Stage 1 .env holds original key.
        if enc_path.exists() or enc_path.is_symlink():
            _move_live_file_aside(
                enc_path, state_dir, "etc__silvasonic__credentials__encryption-key"
            )
            cred_dir = root / _install._CREDENTIALS_DIR_REL
            if (
                not state.get("pre_existing_credentials_dir")
                and cred_dir.is_dir()
                and not cred_dir.is_symlink()
            ):
                with contextlib.suppress(OSError):
                    if not any(cred_dir.iterdir()):
                        cred_dir.rmdir()
        if verify_env_key:
            env_key = _read_env_encryption_key(root, state)
            if env_key is None or not hmac.compare_digest(_key_sha256(env_key), expected_hash):
                raise MigrateError(
                    EXIT_ERROR,
                    "rollback failed: Stage 1 .env encryption key is missing or hash mismatch",
                )


def _verify_recorders_before_stop(state: dict[str, Any]) -> None:
    """Guard run BEFORE ``stop_recorders`` begins (outside auto-rollback): refuse on new units."""
    units: list[str] = list(state.get("active_recorders", []))
    try:
        live_active = list(_install._list_active_recorder_units())
        non_active = _list_non_active_recorder_units()
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_ERROR, f"failed to enumerate active Recorders before stop_recorders: {exc}"
        ) from exc
    extra_active = sorted(set(live_active) - set(units))
    if extra_active or non_active:
        raise MigrateError(
            EXIT_ERROR,
            "unexpected Recorder unit(s) present before stop_recorders "
            f"(extra_active={extra_active}, non_active={non_active}); "
            "refusing to stop Recorders or move data directory while an unrecorded Recorder exists",
        )


def _verify_models_cached_before_stop(
    root: Path,
    state: dict[str, Any],
    *,
    tarball: Path,
    models_cache: Path,
) -> None:
    """Read-only guard before ``stop_recorders``: verify every manifest model is still local."""
    try:
        manifest, _files, _release_id = _install._read_and_verify_tarball(tarball)
        raw_models = manifest.get("models")
        assets = _install._validate_manifest_models(raw_models if raw_models is not None else [])
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_ERROR, f"failed to re-verify manifest models before stop_recorders: {exc}"
        ) from exc

    if not assets:
        return

    old_data_dir = _install.under_root(root, state["old_data_host"])
    missing_ids: list[str] = []
    for asset in assets:
        present_in_data = False
        try:
            present_in_data = bool(_install._check_existing_model(old_data_dir, asset))
        except _install.InstallerError as _exc:
            present_in_data = False
        if present_in_data:
            continue
        if _verify_cached_model_readonly(models_cache, asset):
            continue
        missing_ids.append(asset.id)
    if missing_ids:
        shown = ", ".join(missing_ids[:10])
        if len(missing_ids) > 10:
            shown += f", ... (+{len(missing_ids) - 10} more)"
        raise MigrateError(
            EXIT_ERROR,
            f"model cache is missing {len(missing_ids)} manifest asset(s) before stop_recorders "
            f"({shown}); refusing to stop Recorders without a complete local model cache",
        )


def _step_stop_recorders(state: dict[str, Any], *, timeout_s: float) -> None:
    """M5 Step 8: stop every recorded Recorder instance and verify zero Recorders remain active."""
    units: list[str] = list(state.get("active_recorders", []))
    for unit in units:
        if not _is_unit_active(unit):
            continue
        proc = _run_cmd(["systemctl", "stop", unit], timeout=60.0)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise MigrateError(EXIT_ERROR, f"failed to stop {unit}: {detail}")

    deadline = time.monotonic() + timeout_s
    for unit in units:
        while _is_unit_active(unit):
            if time.monotonic() >= deadline:
                raise MigrateError(EXIT_ERROR, f"timed out waiting for {unit} to become inactive")
            _poll_sleep()

    try:
        remaining_active = list(_install._list_active_recorder_units())
    except _install.InstallerError as exc:
        raise MigrateError(EXIT_ERROR, f"failed to verify all Recorders stopped: {exc}") from exc
    if remaining_active:
        raise MigrateError(
            EXIT_ERROR,
            "Recorder unit(s) still active after stop_recorders: " + ", ".join(remaining_active),
        )

    state.setdefault("recorders_stopped_wall_s", time.time())
    state["recording"] = False


def _step_move_data_dir(root: Path, state: dict[str, Any]) -> None:
    """M5 Step 9: rename old data dir to /var/lib/silvasonic and hand ownership safely."""
    old_data_dir = _install.under_root(root, state["old_data_host"])
    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    migrating_nh = root / _NETWORK_HELPER_MIGRATING_REL
    try:
        _install._ensure_dir_mode(target_dir.parent, mode=0o755, root=root)

        had_target_nh = bool(state.get("had_target_network_helper_migrating", False))
        old_present = old_data_dir.exists() or old_data_dir.is_symlink()
        if old_present:
            # Verify real directory + recorded (dev, ino) immediately before any move (M1).
            _verify_dir_identity(
                old_data_dir,
                expected_dev=state.get("old_data_dev"),
                expected_ino=state.get("old_data_ino"),
                label="old data directory",
            )
            if not state.get("move_data_started"):
                state["move_data_started"] = True
                _save_state(root, state)

            if target_dir.exists() and not target_dir.is_symlink():
                nh_src = target_dir / "network-helper"
                if nh_src.exists() and not nh_src.is_symlink():
                    if migrating_nh.exists():
                        raise MigrateError(
                            EXIT_ERROR, f"temporary migration path already exists: {migrating_nh}"
                        )
                    os.rename(nh_src, migrating_nh)
                    had_target_nh = True
                    state["had_target_network_helper_migrating"] = True
                    _save_state(root, state)

            _verify_dir_identity(
                old_data_dir,
                expected_dev=state.get("old_data_dev"),
                expected_ino=state.get("old_data_ino"),
                label="old data directory",
            )
            os.rename(old_data_dir, target_dir)
            state["data_dir_renamed"] = True
            _save_state(root, state)
        elif (
            target_dir.is_dir()
            and not target_dir.is_symlink()
            and (state.get("move_data_started") or state.get("data_dir_renamed"))
        ):
            # Resuming after a crash between os.rename and Step 9 completion.
            _verify_dir_identity(
                target_dir,
                expected_dev=state.get("old_data_dev"),
                expected_ino=state.get("old_data_ino"),
                label="Stage 2 data directory",
            )
            if not state.get("data_dir_renamed"):
                state["data_dir_renamed"] = True
                _save_state(root, state)
        else:
            raise MigrateError(
                EXIT_ERROR, f"old data directory missing before move: {old_data_dir}"
            )

        if (had_target_nh or migrating_nh.exists()) and migrating_nh.exists():
            nh_dest = target_dir / "network-helper"
            if not nh_dest.exists():
                os.rename(migrating_nh, nh_dest)
            state["had_target_network_helper_migrating"] = False
            _save_state(root, state)

        old_uid = int(state["old_data_uid"])
        old_gid = int(state["old_data_gid"])
        station_uid = int(state["station_uid"])
        station_gid = int(state["station_gid"])

        if (old_uid, old_gid) == (station_uid, station_gid):
            state["ownership_changed"] = False
        else:
            # Verify target_dir identity immediately before recursive chown (M1).
            _verify_dir_identity(
                target_dir,
                expected_dev=state.get("old_data_dev"),
                expected_ino=state.get("old_data_ino"),
                label="Stage 2 data directory",
            )
            # Persist before chown so a crash mid-chown still tells rollback to chown back.
            state["ownership_changed"] = True
            _save_state(root, state)
            _chown_tree_nofollow(
                target_dir,
                station_uid,
                station_gid,
                skip_top_dirs=frozenset({"network-helper"}),
            )

        _tighten_network_helper_dir(target_dir / "network-helper")
    except OSError as exc:
        raise MigrateError(EXIT_ERROR, f"failed to move data directory: {exc}") from exc


def _unique_aside_path(directory: Path, base_name: str) -> Path:
    """Return a non-colliding path inside ``directory`` without overwriting prior backups."""
    candidate = directory / base_name
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    stamp = _utc_stamp()
    stem = f"{base_name}.{stamp}"
    candidate = directory / stem
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = directory / f"{stem}-{counter}"
        counter += 1
    return candidate


def _ensure_rollback_aside_dir(state_dir: Path) -> Path:
    aside_dir = state_dir / "rollback-aside"
    if not aside_dir.exists():
        os.mkdir(aside_dir, 0o700)
    os.chmod(aside_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(aside_dir, 0, 0)
    return aside_dir


def _move_live_file_aside(path: Path, state_dir: Path, label: str) -> None:
    """Move an existing live file/symlink into ``rollback-aside/`` instead of deleting."""
    if not path.exists() and not path.is_symlink():
        return
    aside_dir = _ensure_rollback_aside_dir(state_dir)
    dst = _unique_aside_path(aside_dir, label)
    os.replace(path, dst)
    if not dst.is_symlink():
        os.chmod(dst, 0o600)
        if os.geteuid() == 0:
            os.chown(dst, 0, 0)


def _step_write_station_env(root: Path, state: dict[str, Any]) -> None:
    """M5 Step 10: write Stage 2 station.env via install.py init-env + explicit allowlist."""
    state_dir = _ensure_state_dir(root)
    env_path = root / _install._STATION_ENV_REL
    if env_path.exists() and not env_path.is_symlink():
        if not state.get("stage1_env_backup_name"):
            stage1_backup = _unique_aside_path(state_dir, "stage1-station.env")
            state["stage1_env_backup_name"] = stage1_backup.name
            _save_state(root, state)
            os.replace(env_path, stage1_backup)
        else:
            prev_attempt = _unique_aside_path(state_dir, "station.env.previous-attempt")
            os.replace(env_path, prev_attempt)

    _verify_stage2_key_before_installer(root, state, require_stage2_env=False)
    rc, _parsed, detail = _run_installer(
        root,
        [
            "init-env",
            "--data-root",
            STAGE2_DATA_ROOT,
            "--runtime-path",
            STAGE2_RUNTIME_PATH,
        ],
    )
    if rc != 0:
        raise MigrateError(EXIT_ERROR, f"install.py init-env failed (exit {rc}): {detail}")

    old_repo_dir = _state_old_repo_dir(root, state)
    old_env = parse_dotenv((old_repo_dir / ".env").read_text(encoding="utf-8"))

    carried_keys: list[str] = []
    extra_lines: list[str] = []
    for key in STATION_ENV_ALLOWLIST:
        if not _is_allowlisted_station_env_key(key):
            continue
        val = old_env.get(key, "").strip()
        if not val:
            continue
        if "\n" in val or "\r" in val:
            raise MigrateError(EXIT_ERROR, f"allowlisted key {key} contains newline")
        extra_lines.append(f"{key}={val}")
        carried_keys.append(key)

    base_text = env_path.read_text(encoding="utf-8").rstrip("\n")
    final_lines = [base_text, *extra_lines]
    station_gid = int(state["station_gid"])
    _atomic_write_strict(
        env_path,
        ("\n".join(final_lines) + "\n").encode("utf-8"),
        mode=0o640,
        uid=0,
        gid=station_gid,
        root=root,
    )
    state["carried_over_env_keys"] = carried_keys


def _step_install_stage2_nostart(
    root: Path,
    state: dict[str, Any],
    *,
    tarball: Path,
    models_cache: Path | None,
    check_timeout: float,
    install_timeout: float = DEFAULT_INSTALL_TIMEOUT_S,
) -> None:
    """M5 Step 11: back up Stage 1 Recorder drop-ins and invoke install.py offline."""
    _verify_stage2_key_before_installer(root, state, require_stage2_env=True)
    _backup_recorder_dropins(root, state)
    argv = [
        "install",
        str(tarball),
        "--no-start-target",
        "--containers-stopped",
        "--offline-models",
        "--check-timeout",
        str(check_timeout),
    ]
    if models_cache is not None and models_cache.is_dir():
        argv.extend(["--models-cache", str(models_cache)])
    _register_structural_argv([tarball, models_cache])
    _verify_stage2_key_before_installer(root, state, require_stage2_env=False)
    if not (root / _STATION_ID_REL).exists():
        written_id: list[str] = list(state.get("written_credential_files", []))
        if _STATION_ID_REL not in written_id:
            written_id.append(_STATION_ID_REL)
            state["written_credential_files"] = written_id
            _save_state(root, state)
    rc, _parsed, detail = _run_installer(root, argv, timeout=install_timeout)
    if rc != 0:
        raise MigrateError(
            EXIT_ERROR,
            f"install.py install --no-start-target failed (exit {rc}): {detail}",
        )


def _step_start_and_verify_recorders(
    root: Path, state: dict[str, Any], *, timeout_s: float
) -> None:
    """M5 Step 12: start every recorded Recorder and verify recording on the Stage 2 release."""
    units: list[str] = list(state.get("active_recorders", []))
    target_release = str(state["target_release"])
    stopped_wall = float(state.get("recorders_stopped_wall_s", time.time()))

    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    expected_stage2_uid = (
        int(state["station_uid"])
        if os.geteuid() == 0
        else (os.lstat(target_dir).st_uid if target_dir.exists() else int(state["station_uid"]))
    )

    verified_times: list[float] = []
    launch_meta: list[tuple[str, int, float]] = []
    for unit in units:
        inst_id = _install._instance_from_unit(unit)
        status_path = _install.under_root(root, STAGE2_RUNTIME_PATH) / inst_id / "status.json"
        already_ok, _already_reason = _check_recorder_still_recording(
            root,
            STAGE2_RUNTIME_PATH,
            unit,
            target_release,
            expected_uid=expected_stage2_uid,
        )
        if already_ok:
            doc, _st, _err = _install.read_and_validate_status(
                status_path, expected_instance_id=inst_id
            )
            if doc is not None:
                verified_times.append(
                    _extract_recorder_recording_wall_s(doc, stopped_wall_s=stopped_wall)
                )
                continue
        _, before_st, _ = _install._read_status_file_safe(status_path)
        before_mtime_ns = before_st.st_mtime_ns if before_st is not None else 0
        started_wall_s = time.time()

        verb = "restart" if _is_unit_active(unit) else "start"
        proc = _run_cmd(["systemctl", verb, unit], timeout=60.0)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise MigrateError(EXIT_ERROR, f"failed to {verb} {unit}: {detail}")
        launch_meta.append((unit, before_mtime_ns, started_wall_s))

    for unit, before_mtime_ns, started_wall_s in launch_meta:
        ok, reason, rec_wall_s = _verify_recorder_recording(
            root,
            STAGE2_RUNTIME_PATH,
            unit,
            target_release,
            before_mtime_ns=before_mtime_ns,
            started_wall_s=started_wall_s,
            timeout_s=timeout_s,
            stopped_wall_s=stopped_wall,
            expected_uid=expected_stage2_uid,
        )
        if not ok or rec_wall_s is None:
            raise MigrateError(EXIT_ERROR, f"Recorder {unit} failed Stage 2 verification: {reason}")
        verified_times.append(rec_wall_s)

    if verified_times:
        resumed_wall = min(verified_times)
        gap_s = max(0.0, round(resumed_wall - stopped_wall, 3))
        state["recorders_resumed_wall_s"] = resumed_wall
        state["recording_gap_s"] = gap_s
        state["recording"] = True
    else:
        state.pop("recorders_resumed_wall_s", None)
        state.pop("recording_gap_s", None)
        state["recording"] = False


def _step_activate_stage2_services(
    root: Path,
    state: dict[str, Any],
    *,
    tarball: Path,
    models_cache: Path | None,
    check_timeout: float,
    install_timeout: float = DEFAULT_INSTALL_TIMEOUT_S,
) -> None:
    """M5 Step 13: second install.py install to activate target/Caddy, plus network helper."""
    _verify_stage2_key_before_installer(root, state, require_stage2_env=True)
    if "step12_started_wall_s" not in state:
        ctrl_status = _install.under_root(root, STAGE2_RUNTIME_PATH) / "controller" / "status.json"
        _, before_ctrl_st, _ = _install._read_status_file_safe(ctrl_status)
        state["controller_status_before_mtime_ns"] = (
            before_ctrl_st.st_mtime_ns if before_ctrl_st is not None else 0
        )
        state["step12_started_wall_s"] = time.time()
        _save_state(root, state)

    argv = [
        "install",
        str(tarball),
        "--containers-stopped",
        "--offline-models",
        "--check-timeout",
        str(check_timeout),
    ]
    if models_cache is not None and models_cache.is_dir():
        argv.extend(["--models-cache", str(models_cache)])
    _register_structural_argv([tarball, models_cache])
    _verify_stage2_key_before_installer(root, state, require_stage2_env=False)
    if not (root / _STATION_ID_REL).exists():
        written_id2: list[str] = list(state.get("written_credential_files", []))
        if _STATION_ID_REL not in written_id2:
            written_id2.append(_STATION_ID_REL)
            state["written_credential_files"] = written_id2
            _save_state(root, state)
    rc, _parsed, detail = _run_installer(root, argv, timeout=install_timeout)
    if rc != 0:
        raise MigrateError(EXIT_ERROR, f"second install.py install failed (exit {rc}): {detail}")

    if not state.get("caddy_enabled_before"):
        en_caddy = _run_cmd(["systemctl", "enable", "caddy.service"], timeout=30.0)
        if en_caddy.returncode != 0:
            detail = (
                en_caddy.stderr.strip() or en_caddy.stdout.strip() or f"exit {en_caddy.returncode}"
            )
            raise MigrateError(EXIT_ERROR, f"failed to enable caddy.service: {detail}")

    if state.get("network_helper_enabled_before"):
        if _stage2_release_uses_network_helper_marker(root):
            marker_path = root / _NETWORK_HELPER_MARKER_REL
            written: list[str] = list(state.get("written_credential_files", []))
            if _NETWORK_HELPER_MARKER_REL not in written and not marker_path.exists():
                written.append(_NETWORK_HELPER_MARKER_REL)
                state["written_credential_files"] = written
                _save_state(root, state)
            _atomic_write_strict(
                marker_path,
                b"# Enabled by silvasonic migrate_station.py (ADR-0056 P4)\n",
                mode=0o644,
                uid=0,
                gid=0,
                root=root,
            )
        else:
            re_nh = _run_cmd(
                ["systemctl", "reenable", "silvasonic-network-helper.service"], timeout=30.0
            )
            if re_nh.returncode != 0:
                detail = re_nh.stderr.strip() or re_nh.stdout.strip() or f"exit {re_nh.returncode}"
                raise MigrateError(
                    EXIT_ERROR, f"failed to reenable silvasonic-network-helper.service: {detail}"
                )
        rs_nh = _run_cmd(
            ["systemctl", "restart", "silvasonic-network-helper.service"], timeout=30.0
        )
        if rs_nh.returncode != 0:
            detail = rs_nh.stderr.strip() or rs_nh.stdout.strip() or f"exit {rs_nh.returncode}"
            raise MigrateError(
                EXIT_ERROR, f"failed to restart silvasonic-network-helper.service: {detail}"
            )


_NETWORK_HELPER_MARKER_REL = "etc/silvasonic/network-helper.enabled"
_STATION_ID_REL = "etc/silvasonic/station-id"


def _stage2_release_uses_network_helper_marker(root: Path) -> bool:
    """Return True if the active Stage 2 release gates network-helper on its marker (P4)."""
    target_path = root / "etc" / "systemd" / "system" / "silvasonic.target"
    if not target_path.is_file():
        return False
    try:
        text = target_path.read_text(encoding="utf-8")
    except OSError:
        return False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if (
            line.startswith("Wants=")
            and "silvasonic-network-helper.service" in line.split("=", 1)[1].split()
        ):
            return True
    return False


def _step_verify_stage2(root: Path, state: dict[str, Any], *, timeout_s: float) -> None:
    """M5 Step 14: verify Stage 2 target, Caddy, API health, Controller reconcile, Recorders."""
    if not _is_unit_active("silvasonic.target"):
        raise MigrateError(EXIT_ERROR, "silvasonic.target is not active")
    if not _is_unit_active("caddy.service"):
        raise MigrateError(EXIT_ERROR, "caddy.service is not active")
    if state.get("network_helper_enabled_before"):
        if _stage2_release_uses_network_helper_marker(root):
            marker_path = root / _NETWORK_HELPER_MARKER_REL
            if not (marker_path.is_file() and not marker_path.is_symlink()):
                raise MigrateError(
                    EXIT_ERROR, f"network-helper opt-in marker missing: {marker_path}"
                )
        elif not _is_unit_enabled("silvasonic-network-helper.service"):
            raise MigrateError(EXIT_ERROR, "silvasonic-network-helper.service is not enabled")
        if not _is_unit_active("silvasonic-network-helper.service"):
            raise MigrateError(EXIT_ERROR, "silvasonic-network-helper.service is not active")

    try:
        pending = _install._is_stage2_start_pending(root)
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_ERROR, f"failed to inspect installer managed host state: {exc}"
        ) from exc
    if pending:
        raise MigrateError(EXIT_ERROR, "installer stage2_start_pending marker is still set")

    api_url = _resolve_api_health_url()
    api_ok, api_err = _poll_api_health(api_url, timeout_s=timeout_s)
    if not api_ok:
        raise MigrateError(EXIT_ERROR, f"Station API health check failed ({api_url}): {api_err}")

    target_release = str(state["target_release"])
    ctrl_ok, ctrl_err = _poll_controller_first_reconcile(
        root,
        STAGE2_RUNTIME_PATH,
        target_release,
        before_mtime_ns=int(state.get("controller_status_before_mtime_ns", 0)),
        started_wall_s=float(state.get("step12_started_wall_s", time.time())),
        timeout_s=timeout_s,
    )
    if not ctrl_ok:
        raise MigrateError(
            EXIT_ERROR, f"Controller first reconcile verification failed: {ctrl_err}"
        )

    # Re-check active Recorders before checking surviving configs so state["recording"]
    # accurately reflects any Recorder that already dropped out of recording (e.g. no_config).
    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    expected_stage2_uid = (
        int(state["station_uid"])
        if os.geteuid() == 0
        else (os.lstat(target_dir).st_uid if target_dir.exists() else int(state["station_uid"]))
    )
    active_recorders: list[str] = list(state.get("active_recorders", []))
    recorder_failures: list[str] = []
    for unit in active_recorders:
        rec_ok, rec_err = _check_recorder_still_recording(
            root, STAGE2_RUNTIME_PATH, unit, target_release, expected_uid=expected_stage2_uid
        )
        if not rec_ok:
            recorder_failures.append(f"{unit}: {rec_err}")
    state["recording"] = bool(active_recorders) and len(recorder_failures) == 0

    # Confirm every pre-existing config/recorder/<id>.json survived Controller's first reconcile.
    cfg_dir = root / STAGE2_DATA_ROOT.lstrip("/") / "config" / "recorder"
    missing_cfgs = [
        name
        for name in state.get("existing_recorder_configs", [])
        if not (cfg_dir / name).is_file()
    ]
    if missing_cfgs:
        raise MigrateError(
            EXIT_ERROR,
            "Recorder config file(s) missing after Controller first reconcile: "
            + ", ".join(missing_cfgs),
        )
    if recorder_failures:
        raise MigrateError(
            EXIT_ERROR,
            "Recorder(s) no longer recording: " + "; ".join(recorder_failures),
        )


def _build_initial_state(
    root: Path,
    ctx: _CheckContext,
    *,
    station_user: str,
    gateway_address_arg: str | None = None,
    models_cache_path: Path | None = None,
) -> dict[str, Any]:
    assert ctx.old_data_host is not None
    assert ctx.old_data_dir is not None
    assert ctx.old_data_owner is not None
    assert ctx.old_repo_host is not None
    assert ctx.old_repo_dir is not None
    assert ctx.station_env is not None

    cfg_dir = ctx.old_data_dir / "config" / "recorder"
    existing_cfgs = (
        sorted(p.name for p in cfg_dir.glob("*.json") if p.is_file() and not p.is_symlink())
        if cfg_dir.is_dir()
        else []
    )
    st_env_path = root / _install._STATION_ENV_REL
    st_env_stat = os.lstat(st_env_path)
    state = {
        "schema_version": 1,
        "direction": "forward",
        "status": "in_progress",
        "started_at": _utc_iso(),
        "begun_steps": ["preflight_check"],
        "completed_steps": ["preflight_check"],
        "rollback_begun_steps": [],
        "rollback_completed_steps": [],
        "failed_step": None,
        "last_error": None,
        "recording": len(ctx.active_recorder_units) > 0,
        "old_data_host": ctx.old_data_host,
        "old_data_uid": ctx.old_data_owner.uid,
        "old_data_gid": ctx.old_data_owner.gid,
        "old_data_user": ctx.old_data_owner.user,
        "old_data_group": ctx.old_data_owner.group,
        "old_data_dev": ctx.old_data_dev,
        "old_data_ino": ctx.old_data_ino,
        "old_repo_host": ctx.old_repo_host,
        "container_user": ctx.container_user,
        "container_uid": ctx.container_uid,
        "station_user": station_user,
        "stage1_release": ctx.current_release,
        "target_release": ctx.target_release,
        "stage1_runtime_path": ctx.station_env.runtime_path,
        "stage1_station_env_content": st_env_path.read_text(encoding="utf-8"),
        "stage1_station_env_mode": st_env_stat.st_mode & 0o777,
        "stage1_env_backup_name": None,
        "gateway_address": ctx.gateway_address,
        "gateway_address_arg": gateway_address_arg,
        "user_version": ctx.user_version,
        "db_mode": ctx.db_mode if ctx.db_mode is not None else 0o644,
        "active_recorders": list(ctx.active_recorder_units),
        "recorder_instances": list(ctx.recorder_instances),
        "existing_recorder_configs": existing_cfgs,
        "network_helper_enabled_before": ctx.network_helper_enabled,
        "network_helper_active_before": ctx.network_helper_active,
        "caddy_enabled_before": ctx.caddy_enabled,
        "caddy_active_before": ctx.caddy_active,
        "container_service_enabled_before": bool(ctx.container_service.get("enabled")),
        "container_service_active_before": bool(ctx.container_service.get("active")),
        "container_user_linger_enabled_before": bool(ctx.container_service.get("linger_enabled")),
        "container_user_linger_disabled": False,
        "stage1_images": list(ctx.stage1_images),
        "pre_existing_target_dir": ctx.pre_existing_target_dir,
        "pre_existing_target_network_helper": ctx.pre_existing_target_network_helper,
        "pre_existing_credentials_dir": ctx.pre_existing_credentials_dir,
        "pre_existing_encryption_key": ctx.pre_existing_encryption_key,
        "encryption_key_sha256": ctx.encryption_key_sha256,
        "models_cache_path": (
            str(models_cache_path)
            if models_cache_path is not None
            else str(root / STATE_DIR_REL / "models-cache")
        ),
    }
    _register_structural_state(state)
    return state


def _forward_result_payload(
    *,
    ok: bool,
    dry_run: bool,
    state: dict[str, Any],
    warnings: list[str],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": ok,
        "command": "forward",
        "dry_run": dry_run,
        "completed_steps": list(state.get("completed_steps", [])),
        "failed_step": state.get("failed_step"),
        "recording": bool(state.get("recording", False)),
        "warnings": list(warnings),
    }
    if "recording_gap_s" in state and state["recording_gap_s"] is not None:
        payload["recording_gap_s"] = state["recording_gap_s"]
    if extra:
        payload.update(extra)
    return payload


@contextlib.contextmanager
def _acquire_migration_lock(root: Path) -> Any:
    """Hold a non-blocking exclusive flock on ``<root>/run/silvasonic-migrate.lock``."""
    lock_path = root / MIGRATION_LOCK_REL
    try:
        _install._ensure_dir_mode(lock_path.parent, mode=0o755, root=root)
    except _install.InstallerError as exc:
        raise MigrateError(
            exc.code,
            f"cannot prepare migration lock directory: {exc}",
            extra={"failed_step": "migration_lock"},
        ) from exc
    if lock_path.is_symlink():
        raise MigrateError(
            EXIT_ERROR,
            f"refusing symlink migration lock: {lock_path}",
            extra={"failed_step": "migration_lock"},
        )
    fd = os.open(
        lock_path,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MigrateError(
                EXIT_PRECONDITION,
                f"another migrate_station.py forward/rollback process is already running "
                f"(lock held: {lock_path})",
                extra={"failed_step": "migration_lock"},
            ) from exc
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def cmd_forward(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Execute Stage 1 -> Stage 2 migration (M3, M5)."""
    root: Path = args.root
    dry_run: bool = bool(args.dry_run)
    if args.old_repo is None:
        raise MigrateError(EXIT_USAGE, "--old-repo is required for 'forward'")

    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_migration_lock(root)
    )
    with lock_cm:
        return _cmd_forward_locked(args)


def _rollback_is_incomplete(state: dict[str, Any]) -> bool:
    """Return True whenever a rollback was begun and has not completed cleanly."""
    status = state.get("status")
    if status == "rolled_back":
        return False
    return (
        state.get("direction") == "rollback"
        or status in ("rolling_back", "rollback_failed")
        or bool(state.get("rollback_begun_steps"))
        or bool(state.get("rollback_completed_steps"))
    )


def _cmd_forward_locked(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root: Path = args.root
    dry_run: bool = bool(args.dry_run)
    warnings: list[str] = getattr(args, "_warnings", [])
    completed_ref: list[str] = getattr(args, "_completed_steps", [])

    already, existing_state, current = _is_already_migrated(root)
    if already and existing_state is not None:
        completed_ref[:] = list(existing_state.get("completed_steps", []))
        return EXIT_OK, _forward_result_payload(
            ok=True,
            dry_run=dry_run,
            state=existing_state,
            warnings=warnings,
            extra={
                "already_migrated": True,
                "current_release": current,
                "recording": _measure_recording_now(root, existing_state),
            },
        )

    state = _load_state(root)
    if state is not None and _rollback_is_incomplete(state):
        completed_ref[:] = list(state.get("completed_steps", []))
        raise MigrateError(
            EXIT_PRECONDITION,
            f"rollback is in progress or incomplete (status={state.get('status')}); "
            "run 'rollback' first to finish recovering Stage 1 before retrying 'forward'",
            extra={
                "failed_step": "rollback_incomplete_guard",
                "recommended_command": "rollback",
                "recording": _measure_recording_now(root, state),
                "rollback_completed_steps": list(state.get("rollback_completed_steps", [])),
            },
        )
    resuming = (
        state is not None
        and state.get("direction", "forward") == "forward"
        and state.get("status") in ("in_progress", "failed")
        and "preflight_check" in state.get("completed_steps", [])
    )

    legacy_skip_fetch = False
    if resuming:
        assert state is not None
        completed_ref[:] = list(state.get("completed_steps", []))
        _validate_resume_tarball(root, args.tarball, state)
        _validate_resume_options(root, args, state)
        legacy_skip_fetch = _check_legacy_resume_models(
            root,
            state,
            tarball=args.tarball,
            models_cache=args.models_cache,
        )
        if dry_run:
            plan = _build_resume_plan(
                state,
                args.tarball,
                args.gateway_address,
                models_cache=args.models_cache,
            )
            if legacy_skip_fetch:
                plan = [item for item in plan if not item.startswith("2. Fetch")]
            return EXIT_OK, {
                "ok": True,
                "command": "forward",
                "dry_run": True,
                "resuming": True,
                "completed_steps": list(state.get("completed_steps", [])),
                "failed_step": state.get("failed_step"),
                "recording": _measure_recording_now(root, state),
                "warnings": list(warnings),
                "plan": plan,
            }

    if dry_run:
        ctx = _evaluate_check(
            root=root,
            station_user=args.station_user,
            old_repo=args.old_repo,
            old_data_arg=args.old_data,
            container_user_arg=args.container_user,
            tarball=args.tarball,
            models_cache=args.models_cache,
            allow_model_download=bool(args.allow_model_download),
            gateway_address_arg=args.gateway_address,
        )
        warnings.extend(ctx.warnings)
        if ctx.failed_preconditions:
            return EXIT_PRECONDITION, {
                "ok": False,
                "command": "forward",
                "dry_run": True,
                "completed_steps": [],
                "failed_step": "preflight_check",
                "recording": _verified_recording_from_check(ctx),
                "warnings": list(warnings),
                "failed_preconditions": ctx.failed_preconditions,
                "exit_code": EXIT_PRECONDITION,
                "error_type": "PreconditionError",
                "error": (
                    f"{len(ctx.failed_preconditions)} precondition(s) failed: "
                    + ", ".join(p["name"] for p in ctx.failed_preconditions)
                ),
            }
        return EXIT_OK, {
            "ok": True,
            "command": "forward",
            "dry_run": True,
            "completed_steps": [],
            "failed_step": None,
            "recording": _verified_recording_from_check(ctx),
            "warnings": list(warnings),
            "plan": _build_forward_plan(
                ctx,
                args.tarball,
                ctx.gateway_address,
                models_cache=args.models_cache,
            ),
        }

    if not resuming:
        ctx = _evaluate_check(
            root=root,
            station_user=args.station_user,
            old_repo=args.old_repo,
            old_data_arg=args.old_data,
            container_user_arg=args.container_user,
            tarball=args.tarball,
            models_cache=args.models_cache,
            allow_model_download=bool(args.allow_model_download),
            gateway_address_arg=args.gateway_address,
        )
        warnings.extend(ctx.warnings)
        if ctx.failed_preconditions:
            return EXIT_PRECONDITION, {
                "ok": False,
                "command": "forward",
                "dry_run": False,
                "completed_steps": [],
                "failed_step": "preflight_check",
                "recording": _verified_recording_from_check(ctx),
                "warnings": list(warnings),
                "failed_preconditions": ctx.failed_preconditions,
                "exit_code": EXIT_PRECONDITION,
                "error_type": "PreconditionError",
                "error": (
                    f"{len(ctx.failed_preconditions)} precondition(s) failed: "
                    + ", ".join(p["name"] for p in ctx.failed_preconditions)
                ),
            }
        state = _build_initial_state(
            root,
            ctx,
            station_user=args.station_user,
            gateway_address_arg=args.gateway_address,
            models_cache_path=_resolve_effective_models_cache(root, args.models_cache),
        )
        _save_state(root, state)
    else:
        assert state is not None
        # Register secrets from .env on resume so nothing can leak.
        with contextlib.suppress(MigrateError, OSError, UnicodeDecodeError):
            env_path_resume = _state_old_repo_dir(root, state) / ".env"
            if env_path_resume.is_file() and not env_path_resume.is_symlink():
                parse_dotenv(env_path_resume.read_text(encoding="utf-8"))
        state["status"] = "in_progress"
        state["failed_step"] = None
        _save_state(root, state)

    assert state is not None
    completed: list[str] = list(state.get("completed_steps", []))
    completed_ref[:] = completed

    effective_gw_arg: str | None = (
        args.gateway_address
        if args.gateway_address is not None
        else (
            str(state["gateway_address_arg"])
            if isinstance(state.get("gateway_address_arg"), str)
            else None
        )
    )

    effective_models_cache = _resolve_effective_models_cache(root, args.models_cache, state)
    state["models_cache_path"] = str(effective_models_cache)
    _register_structural_argv([effective_models_cache])

    step_runners: list[tuple[int, str, Any]] = [
        (
            2,
            "fetch_models",
            lambda: _step_fetch_models(
                root,
                state,
                tarball=args.tarball,
                models_cache=effective_models_cache,
            ),
        ),
        (3, "stop_containers", lambda: _step_stop_containers(state)),
        (4, "snapshot_database", lambda: _step_snapshot_database(root, state)),
        (5, "move_leftovers", lambda: _step_move_leftovers(root, state)),
        (6, "ensure_station_user", lambda: _step_ensure_station_user(root, state)),
        (
            7,
            "write_credentials",
            lambda: _step_write_credentials(root, state, gateway_address_arg=effective_gw_arg),
        ),
        (
            8,
            "stop_recorders",
            lambda: _step_stop_recorders(state, timeout_s=args.check_timeout),
        ),
        (9, "move_data_dir", lambda: _step_move_data_dir(root, state)),
        (10, "write_station_env", lambda: _step_write_station_env(root, state)),
        (
            11,
            "install_stage2_nostart",
            lambda: _step_install_stage2_nostart(
                root,
                state,
                tarball=args.tarball,
                models_cache=effective_models_cache,
                check_timeout=args.check_timeout,
                install_timeout=args.install_timeout,
            ),
        ),
        (
            12,
            "start_and_verify_recorders",
            lambda: _step_start_and_verify_recorders(root, state, timeout_s=args.check_timeout),
        ),
        (
            13,
            "activate_stage2_services",
            lambda: _step_activate_stage2_services(
                root,
                state,
                tarball=args.tarball,
                models_cache=effective_models_cache,
                check_timeout=args.check_timeout,
                install_timeout=args.install_timeout,
            ),
        ),
        (
            14,
            "verify_stage2",
            lambda: _step_verify_stage2(root, state, timeout_s=args.check_timeout),
        ),
    ]

    begun: list[str] = list(state.get("begun_steps", []))
    with _forward_signal_guard() as suppress_for_rollback:
        for _step_num, step_name, runner in step_runners:
            if step_name in completed:
                continue
            if step_name == "fetch_models" and legacy_skip_fetch:
                continue
            if step_name == "stop_recorders":
                try:
                    _verify_recorders_before_stop(state)
                    _verify_models_cached_before_stop(
                        root,
                        state,
                        tarball=args.tarball,
                        models_cache=effective_models_cache,
                    )
                except MigrateError as guard_exc:
                    safe_err = _redact_text(str(guard_exc), root=root) or type(guard_exc).__name__
                    state["completed_steps"] = list(completed)
                    state["begun_steps"] = list(begun)
                    state["failed_step"] = "pre_stop_recorder_guard"
                    state["last_error"] = safe_err
                    state["status"] = "failed"
                    state["recording"] = _measure_recording_now(root, state)
                    with contextlib.suppress(OSError, MigrateError):
                        _save_state(root, state)
                    return EXIT_ERROR, _forward_result_payload(
                        ok=False,
                        dry_run=False,
                        state=state,
                        warnings=warnings,
                        extra={
                            "exit_code": EXIT_ERROR,
                            "error_type": type(guard_exc).__name__,
                            "error": safe_err,
                        },
                    )
            try:
                _check_interrupted()
                if step_name not in begun:
                    begun.append(step_name)
                state["begun_steps"] = list(begun)
                if step_name == "stop_recorders":
                    state["recording"] = False
                    state.setdefault("recorders_stopped_wall_s", time.time())
                _save_state(root, state)
                _check_interrupted()
                runner()
                _check_interrupted()
                next_completed = [*completed, step_name]
                state["completed_steps"] = list(next_completed)
                if step_name == "verify_stage2":
                    _disable_user_linger_if_unused(state, warnings)
                    state["status"] = "completed"
                    state["completed_at"] = _utc_iso()
                    state["failed_step"] = None
                    state["last_error"] = None
                _save_state(root, state)
                if step_name == "verify_stage2":
                    default_cache = root / STATE_DIR_REL / "models-cache"
                    if (
                        effective_models_cache == default_cache
                        and default_cache.is_dir()
                        and not default_cache.is_symlink()
                    ):
                        try:
                            shutil.rmtree(default_cache)
                        except OSError as rm_exc:
                            warnings.append(
                                f"failed to remove default internal model cache "
                                f"{default_cache}: {rm_exc}"
                            )
                completed[:] = next_completed
                completed_ref[:] = completed
            except (Exception, KeyboardInterrupt) as exc:
                if not isinstance(exc, MigrateError):
                    safe_tb = _redact_text(traceback.format_exc(), root=root)
                    with contextlib.suppress(OSError):
                        sys.stderr.write(safe_tb)
                safe_err = _redact_text(str(exc), root=root) or type(exc).__name__
                forward_completed_before_rb = list(completed)
                state["completed_steps"] = list(completed)
                state["begun_steps"] = list(begun)
                state["failed_step"] = step_name
                state["last_error"] = safe_err
                state["status"] = "failed"
                if step_name in _AUTO_ROLLBACK_STEPS:
                    state["recording"] = False
                with contextlib.suppress(OSError, MigrateError):
                    _save_state(root, state)

                if step_name in _AUTO_ROLLBACK_STEPS and not args.no_auto_rollback:
                    suppress_for_rollback()
                    try:
                        rb_info = _execute_rollback(
                            root,
                            state,
                            check_timeout=args.check_timeout,
                            install_timeout=args.install_timeout,
                            warnings=warnings,
                        )
                    except (Exception, KeyboardInterrupt) as rb_exc:
                        if not isinstance(rb_exc, MigrateError):
                            safe_rb_tb = _redact_text(traceback.format_exc(), root=root)
                            with contextlib.suppress(OSError):
                                sys.stderr.write(safe_rb_tb)
                        safe_rb_err = _redact_text(str(rb_exc), root=root) or type(rb_exc).__name__
                        rec_now = _measure_recording_now(root, state)
                        state["direction"] = "rollback"
                        state["status"] = "rollback_failed"
                        state["last_error"] = safe_rb_err
                        state["recording"] = rec_now
                        with contextlib.suppress(OSError, MigrateError):
                            _save_state(root, state)
                        with contextlib.suppress(OSError):
                            if rec_now:
                                sys.stderr.write(
                                    "WARNING: automatic rollback to Stage 1 failed while "
                                    f"Recorders are recording: {safe_rb_err}\n"
                                )
                            else:
                                sys.stderr.write(
                                    "CRITICAL: station is NOT recording; automatic rollback to "
                                    f"Stage 1 failed: {safe_rb_err}\n"
                                )
                        return EXIT_ROLLBACK_FAILED, _forward_result_payload(
                            ok=False,
                            dry_run=False,
                            state=state,
                            warnings=warnings,
                            extra={
                                "completed_steps": forward_completed_before_rb,
                                "failed_step": step_name,
                                "exit_code": EXIT_ROLLBACK_FAILED,
                                "error_type": type(exc).__name__,
                                "error": safe_err,
                                "rolled_back": False,
                                "rollback_error": safe_rb_err,
                            },
                        )
                    return EXIT_AUTO_ROLLED_BACK, _forward_result_payload(
                        ok=False,
                        dry_run=False,
                        state=state,
                        warnings=warnings,
                        extra={
                            "completed_steps": forward_completed_before_rb,
                            "failed_step": step_name,
                            "exit_code": EXIT_AUTO_ROLLED_BACK,
                            "error_type": type(exc).__name__,
                            "error": safe_err,
                            "rolled_back": True,
                            "rollback": rb_info,
                        },
                    )

                return EXIT_ERROR, _forward_result_payload(
                    ok=False,
                    dry_run=False,
                    state=state,
                    warnings=warnings,
                    extra={
                        "exit_code": EXIT_ERROR,
                        "error_type": type(exc).__name__,
                        "error": safe_err,
                    },
                )

    return EXIT_OK, _forward_result_payload(
        ok=True,
        dry_run=False,
        state=state,
        warnings=warnings,
        extra={
            "stage1_release": state.get("stage1_release"),
            "target_release": state.get("target_release"),
            "snapshot_path": state.get("snapshot_path"),
        },
    )


_NETWORK_HELPER_RESTORING_REL = "var/lib/.silvasonic-network-helper.restoring"


def _copy_file_atomic(
    src: Path,
    dest: Path,
    *,
    mode: int,
    uid: int,
    gid: int,
    root: Path | None = None,
    expected_src_dev: int | None = None,
    expected_src_ino: int | None = None,
) -> None:
    """Copy raw bytes from ``src`` to ``dest`` atomically via ``O_NOFOLLOW`` open."""
    if dest.is_symlink():
        raise MigrateError(EXIT_ERROR, f"refusing symlink destination: {dest}")
    try:
        in_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise MigrateError(
            EXIT_ERROR, f"snapshot file is missing, symlinked, or unreadable: {src} ({exc})"
        ) from exc
    try:
        src_st = os.fstat(in_fd)
        if not stat.S_ISREG(src_st.st_mode):
            raise MigrateError(EXIT_ERROR, f"snapshot file is not a regular file: {src}")
        if expected_src_dev is not None and src_st.st_dev != int(expected_src_dev):
            raise MigrateError(
                EXIT_ERROR,
                f"snapshot file device changed since Step 4 "
                f"(expected dev={expected_src_dev}, got dev={src_st.st_dev}): {src}",
            )
        if expected_src_ino is not None and src_st.st_ino != int(expected_src_ino):
            raise MigrateError(
                EXIT_ERROR,
                f"snapshot file inode changed since Step 4 "
                f"(expected ino={expected_src_ino}, got ino={src_st.st_ino}): {src}",
            )
    except BaseException:
        os.close(in_fd)
        raise

    _install._ensure_dir_mode(dest.parent, mode=0o755, root=root)
    clean_mode = mode & 0o777
    initial_mode = clean_mode & 0o600
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        initial_mode,
    )
    try:
        with os.fdopen(fd, "wb") as out_fh, os.fdopen(in_fd, "rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
            out_fh.flush()
            os.fsync(out_fh.fileno())
            if os.geteuid() == 0:
                os.fchown(out_fh.fileno(), uid, gid)
            os.fchmod(out_fh.fileno(), clean_mode)
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _check_rollback_way_back_open(
    root: Path, state: dict[str, Any]
) -> tuple[str | None, str | None]:
    """Verify rollback is allowed; refuse with exit 3 if a later Stage 2 release closed it."""
    stage1_release = state.get("stage1_release")
    current = _install._read_symlink_release(root, _install._CURRENT_REL)
    previous = _install._read_symlink_release(root, _install._PREVIOUS_REL)
    if current != stage1_release and previous != stage1_release:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: installer previous release {previous!r} is not recorded "
            f"Stage 1 release {stage1_release!r} (a later Stage 2 release was installed; "
            "the way back is closed)",
            extra={
                "failed_step": "rollback_way_back_open",
                "current_release": current,
                "previous_release": previous,
            },
        )
    return current, previous


_RECORDER_TOUCHING_STEPS = frozenset(
    {
        "stop_recorders",
        "move_data_dir",
        "write_station_env",
        "install_stage2_nostart",
        "start_and_verify_recorders",
        "activate_stage2_services",
        "verify_stage2",
    }
)


def _forward_touched_steps(state: dict[str, Any]) -> set[str]:
    """Return all forward steps completed, begun, or failed."""
    done = set(state.get("completed_steps", []))
    begun = set(state.get("begun_steps", []))
    failed = state.get("failed_step")
    return done | begun | ({failed} if isinstance(failed, str) and failed else set())


def _rollback_recorders_touched(
    touched: set[str],
    state: dict[str, Any],
    *,
    current_release: str | None,
    stage1_release: str,
) -> bool:
    """Return True if forward touched Step 8+, altered release/data, or a Recorder stopped."""
    if touched & _RECORDER_TOUCHING_STEPS:
        return True
    if state.get("move_data_started") or state.get("data_dir_renamed"):
        return True
    if current_release != stage1_release:
        return True
    # Probe live state: if any recorded Recorder is inactive right now, rollback must start it.
    recorder_units: list[str] = list(state.get("active_recorders", []))
    return any(not _is_unit_active(unit) for unit in recorder_units)


def _target_dir_has_data(target_dir: Path) -> bool:
    """Return True if ``target_dir`` holds any entry other than ``network-helper``."""
    if not target_dir.is_dir() or target_dir.is_symlink():
        return False
    try:
        return any(p.name != "network-helper" for p in target_dir.iterdir())
    except OSError:
        return False


def _check_rollback_data_path_clear(root: Path, state: dict[str, Any]) -> None:
    """Refuse rollback with exit 3 if Stage 2 data is still at target_dir and old_data exists."""
    touched = _forward_touched_steps(state)
    old_data_host = state.get("old_data_host")
    if not isinstance(old_data_host, str) or not old_data_host:
        return
    old_data_dir = _install.under_root(root, old_data_host)
    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    if old_data_dir == target_dir:
        return
    # Decide by what is actually on disk now: if Stage 2 data is no longer under
    # /var/lib/silvasonic (e.g. an earlier rollback already moved it back and restored
    # /var/lib/silvasonic/network-helper/), there is no path clash.
    target_has_data = _target_dir_has_data(target_dir)
    if not target_has_data:
        return
    data_was_moved = (
        "move_data_dir" in touched
        or bool(state.get("move_data_started"))
        or bool(state.get("data_dir_renamed"))
    )
    if data_was_moved and (old_data_dir.exists() or old_data_dir.is_symlink()):
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back automatically: both {old_data_host} and {STAGE2_DATA_ROOT} "
            "exist on disk while Stage 2 data is still present; inspect both directories and "
            "reconcile them manually before retrying rollback (do not delete recordings or "
            "databases)",
            extra={
                "failed_step": "rollback_data_path_clear",
                "old_data_host": old_data_host,
                "stage2_data_root": STAGE2_DATA_ROOT,
            },
        )


def _check_rollback_snapshot_ready(root: Path, state: dict[str, Any]) -> None:
    """Verify the pre-migration SQLite snapshot before stopping Recorders if schema rose (M1)."""
    rb_done = set(state.get("rollback_completed_steps", []))
    if "restore_database_if_needed" in rb_done:
        return
    if state.get("user_version") is None:
        return
    old_data_host = state.get("old_data_host")
    if not isinstance(old_data_host, str) or not old_data_host:
        return
    old_data_dir = _install.under_root(root, old_data_host)
    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")

    db_dir: Path | None = None
    if _target_dir_has_data(target_dir) and (target_dir / "database").is_dir():
        db_dir = target_dir / "database"
    elif (old_data_dir / "database").is_dir():
        db_dir = old_data_dir / "database"
    if db_dir is None:
        return

    recorded_uv = int(state["user_version"])
    live_db = db_dir / "silvasonic.db"
    set_aside_name = state.get("set_aside_name")
    db_restore_pending = bool(state.get("db_restore_pending", False))
    fallback_owner = _install.OwnerInfo(
        uid=int(state["old_data_uid"]),
        gid=int(state["old_data_gid"]),
        user=str(state["old_data_user"]),
        group=str(state["old_data_group"]),
    )

    need_snapshot = False
    cur_uv: int | None = None
    if not live_db.is_file() and (
        db_restore_pending
        or (isinstance(set_aside_name, str) and (db_dir / set_aside_name).is_file())
    ):
        need_snapshot = True
    elif live_db.is_file() and not live_db.is_symlink():
        try:
            db_owner = _install._resolve_db_owner(live_db, fallback_owner)
            cur_uv = int(_install._read_sqlite_user_version(live_db, db_owner))
        except _install.InstallerError as exc:
            raise MigrateError(
                EXIT_PRECONDITION,
                f"rollback cannot inspect live database before stopping Recorders: {exc}",
                extra={
                    "failed_step": "rollback_snapshot_preflight",
                    "recording": _measure_recording_now(root, state),
                },
            ) from exc
        if cur_uv > recorded_uv:
            need_snapshot = True

    if not need_snapshot:
        return

    snap_raw = state.get("snapshot_path")
    if not isinstance(snap_raw, str) or not snap_raw:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: database user_version rose ({recorded_uv} -> {cur_uv}) "
            "but no snapshot path is recorded in state.json",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )
    snap_path = Path(snap_raw)
    try:
        snap_st = os.lstat(snap_path)
    except OSError as exc:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: required Stage 1 database snapshot is missing or unreadable "
            f"at {snap_path} ({exc}); restore the snapshot before running rollback",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        ) from exc
    if stat.S_ISLNK(snap_st.st_mode) or not stat.S_ISREG(snap_st.st_mode):
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: database snapshot path {snap_path} is not a regular file",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )
    exp_dev = state.get("snapshot_dev")
    exp_ino = state.get("snapshot_ino")
    if isinstance(exp_dev, int) and snap_st.st_dev != exp_dev:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: database snapshot {snap_path} device changed since Step 4",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )
    if isinstance(exp_ino, int) and snap_st.st_ino != exp_ino:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: database snapshot {snap_path} inode changed since Step 4",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )
    try:
        snap_owner = _install._resolve_db_owner(snap_path, fallback_owner)
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: cannot resolve snapshot owner for {snap_path}: {exc}",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        ) from exc
    try:
        _verify_snapshot_via_runuser(snap_path, snap_owner, expected_uv=recorded_uv)
    except MigrateError as exc:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: database snapshot {snap_path} failed preflight check: {exc}",
            extra={
                "failed_step": "rollback_snapshot_preflight",
                "recording": _measure_recording_now(root, state),
            },
        ) from exc


def _check_rollback_managed_host_state(root: Path, state: dict[str, Any]) -> None:
    """Verify ``managed-host-files.json`` is valid before stopping Recorders on rollback."""
    try:
        _install._read_managed_host_state_raw(root)
    except _install.InstallerError as exc:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: {exc}",
            extra={
                "failed_step": "rollback_managed_host_state",
                "recording": _measure_recording_now(root, state),
            },
        ) from exc


def _check_rollback_encryption_key_ready(root: Path, state: dict[str, Any]) -> None:
    """Verify Stage 1's encryption key is available before stopping Recorders (M1).

    Only refuses before rollback has begun (``direction != "rollback"`` and no rollback
    steps started/completed). Once a rollback has already stopped Recorders, RB step 5
    restarts them before RB step 6 verifies ``old_repo/.env`` for Stage 1 containers.
    """
    if _rollback_is_incomplete(state):
        return
    expected_hash = state.get("encryption_key_sha256")
    if not isinstance(expected_hash, str) or not expected_hash:
        return
    pre_existed = bool(state.get("pre_existing_encryption_key", False))
    if pre_existed:
        enc_path = root / _install._ENCRYPTION_KEY_REL
        state_dir = root / STATE_DIR_REL
        candidates: list[Path] = []
        if enc_path.is_file() and not enc_path.is_symlink():
            candidates.append(enc_path)
        for folder_name in ("preexisting-credentials", "rollback-aside"):
            folder = state_dir / folder_name
            if folder.is_dir():
                for cand in sorted(folder.iterdir()):
                    if cand.is_file() and not cand.is_symlink() and "encryption-key" in cand.name:
                        candidates.append(cand)
        for cand in candidates:
            with contextlib.suppress(OSError, UnicodeDecodeError):
                raw = cand.read_text(encoding="utf-8").strip()
                _register_secret(raw, active_credential=True)
                if hmac.compare_digest(_key_sha256(raw), expected_hash):
                    return
        env_key = _read_env_encryption_key(root, state)
        if env_key is not None and hmac.compare_digest(_key_sha256(env_key), expected_hash):
            return
        raise MigrateError(
            EXIT_PRECONDITION,
            "cannot roll back: Stage 1 pre-existing encryption key is missing or mismatched "
            "across credentials, migration backups, and Stage 1 .env",
            extra={
                "failed_step": "rollback_encryption_key_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )

    env_key = _read_env_encryption_key(root, state)
    if env_key is None or not hmac.compare_digest(_key_sha256(env_key), expected_hash):
        old_env_path = _state_old_repo_dir(root, state) / ".env"
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: Stage 1 .env encryption key at {old_env_path} is missing or "
            "does not match the recorded key hash; restore Stage 1 .env before running rollback",
            extra={
                "failed_step": "rollback_encryption_key_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )


def _check_rollback_stage1_stack_ready(
    root: Path,
    state: dict[str, Any],
    *,
    dry_run: bool = False,
    warnings: list[str] | None = None,
    check_timeout: float = 30.0,
) -> None:
    """Verify the Stage 1 checkout, ``.env``, and required Podman images before stopping Stage 2.

    Disabling ``silvasonic.service`` in Step 3 runs ``ExecStop=/usr/bin/just stop``, which removes
    the stopped containers while leaving the images, checkout, and ``.env`` in place.  Starting the
    unit again on rollback recreates the containers from those images, so rollback must refuse
    before stopping anything when the checkout, ``.env``, or any recorded image is missing.

    If ``forward`` switched off user lingering for the container user, ``/run/user/<uid>`` may not
    exist and rootless Podman cannot open its libpod database without a running user manager.  On a
    live rollback, lingering is re-enabled before inspecting Podman (and reverted if preflight
    refuses so a refused rollback leaves host state unchanged); ``--dry-run`` never mutates linger.
    """
    if _rollback_is_incomplete(state):
        return
    old_repo_dir = _state_old_repo_dir(root, state)
    if old_repo_dir.is_symlink() or not old_repo_dir.is_dir():
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: Stage 1 repository checkout is missing at {old_repo_dir}; "
            "restore the Stage 1 checkout before running rollback",
            extra={
                "failed_step": "rollback_stage1_stack_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )
    old_env = old_repo_dir / ".env"
    if old_env.is_symlink() or not old_env.is_file():
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: Stage 1 .env is missing at {old_env}; "
            "restore Stage 1 .env before running rollback",
            extra={
                "failed_step": "rollback_stage1_stack_preflight",
                "recording": _measure_recording_now(root, state),
            },
        )

    touched = _forward_touched_steps(state)
    need_stack = (
        bool(state.get("container_service_enabled_before"))
        or bool(state.get("container_service_active_before"))
        or "stop_containers" in touched
    )
    if not need_stack:
        return

    raw_images = state.get("stage1_images")
    required_images = (
        [str(item) for item in raw_images if isinstance(item, str) and item.strip()]
        if isinstance(raw_images, list)
        else []
    )
    if not required_images:
        env_for_compose: dict[str, str] = {}
        with contextlib.suppress(OSError, UnicodeDecodeError):
            env_for_compose = parse_dotenv(old_env.read_text(encoding="utf-8"))
        required_images = _derive_compose_stage1_images(old_repo_dir, env_for_compose)

    c_user = str(state["container_user"])
    c_uid = int(state["container_uid"])
    if shutil.which("podman") is None or shutil.which("runuser") is None:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"cannot roll back: 'podman' or 'runuser' is missing; cannot verify Stage 1 images "
            f"for {c_user}",
            extra={
                "failed_step": "rollback_stage1_images_preflight",
                "missing_images": required_images,
                "recording": _measure_recording_now(root, state),
            },
        )

    linger_disabled = bool(state.get("container_user_linger_disabled"))
    linger_off_for_check = linger_disabled or (
        bool(state.get("container_user_linger_enabled_before"))
        and not _query_user_linger_enabled(root, c_user)
    )
    temporarily_reenabled_linger = False
    if not dry_run and linger_off_for_check:
        if shutil.which("loginctl") is None:
            raise MigrateError(
                EXIT_PRECONDITION,
                f"cannot roll back: 'loginctl' is missing; cannot re-enable user lingering for "
                f"{c_user} before inspecting Stage 1 Podman images",
                extra={
                    "failed_step": "rollback_stage1_images_preflight",
                    "recording": _measure_recording_now(root, state),
                },
            )
        _register_structural_argv([c_user])
        en_proc = _run_cmd(["loginctl", "enable-linger", c_user], timeout=30.0)
        if en_proc.returncode != 0:
            detail = (
                en_proc.stderr.strip() or en_proc.stdout.strip() or f"exit {en_proc.returncode}"
            )
            raise MigrateError(
                EXIT_PRECONDITION,
                f"cannot roll back: failed to re-enable user lingering for {c_user} before "
                f"inspecting Stage 1 Podman images: {detail}",
                extra={
                    "failed_step": "rollback_stage1_images_preflight",
                    "recording": _measure_recording_now(root, state),
                },
            )
        temporarily_reenabled_linger = True

    try:
        if temporarily_reenabled_linger:
            bus_ok, bus_err = _wait_for_user_manager(c_user, c_uid, timeout_s=check_timeout)
            if not bus_ok:
                raise MigrateError(
                    EXIT_PRECONDITION,
                    f"cannot roll back: user manager for {c_user} did not become ready after "
                    f"loginctl enable-linger: {bus_err}",
                    extra={
                        "failed_step": "rollback_stage1_images_preflight",
                        "recording": _measure_recording_now(root, state),
                    },
                )
        proc = _run_user_session(
            c_user,
            c_uid,
            ["podman", "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.ID}}"],
            timeout=30.0,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            if dry_run and linger_off_for_check:
                if warnings is not None:
                    warnings.append(
                        f"cannot inspect Stage 1 Podman images for {c_user} in --dry-run while "
                        f"user lingering is disabled ({detail}); live rollback will re-enable "
                        "lingering before verifying images"
                    )
                return
            raise MigrateError(
                EXIT_PRECONDITION,
                f"cannot roll back: failed to inspect Stage 1 Podman images as {c_user}: {detail}",
                extra={
                    "failed_step": "rollback_stage1_images_preflight",
                    "recording": _measure_recording_now(root, state),
                },
            )

        available_refs: set[str] = set()
        available_ids: set[str] = set()
        for raw_line in proc.stdout.splitlines():
            parts = raw_line.split("\t", 1)
            ref = parts[0].strip()
            if ref and ref != "<none>:<none>":
                available_refs.update(_normalize_image_variants(ref))
            if len(parts) > 1:
                img_id = parts[1].strip().lower()
                if img_id:
                    available_ids.add(img_id)

        if required_images:
            missing_images = [
                img
                for img in required_images
                if not _image_matches_available(img, available_refs, available_ids)
            ]
            if missing_images:
                raise MigrateError(
                    EXIT_PRECONDITION,
                    f"cannot roll back: required Stage 1 Podman image(s) missing from {c_user}'s "
                    f"local store: {', '.join(missing_images)}; restore the missing image(s) "
                    "before running rollback",
                    extra={
                        "failed_step": "rollback_stage1_images_preflight",
                        "missing_images": missing_images,
                        "recording": _measure_recording_now(root, state),
                    },
                )
        elif not available_refs and not available_ids:
            raise MigrateError(
                EXIT_PRECONDITION,
                f"cannot roll back: {c_user}'s local Podman image store is empty; restore the "
                "Stage 1 images before running rollback",
                extra={
                    "failed_step": "rollback_stage1_images_preflight",
                    "missing_images": [],
                    "recording": _measure_recording_now(root, state),
                },
            )
    except BaseException:
        if temporarily_reenabled_linger:
            with contextlib.suppress(MigrateError, OSError):
                _run_cmd(["loginctl", "disable-linger", c_user], timeout=30.0)
        raise


def _build_rollback_plan(root: Path, state: dict[str, Any]) -> list[str]:
    rb_done = set(state.get("rollback_completed_steps", []))
    touched = _forward_touched_steps(state)
    current = _install._read_symlink_release(root, _install._CURRENT_REL)
    stage1_release = str(state.get("stage1_release") or "")
    recorders_touched = _rollback_recorders_touched(
        touched, state, current_release=current, stage1_release=stage1_release
    )
    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    plan: list[str] = []
    if state.get("container_user_linger_disabled"):
        c_user = state.get("container_user") or "<container-user>"
        plan.append(
            f"0. Re-enable user lingering for {c_user} (loginctl enable-linger) and wait for "
            "user manager before verifying Stage 1 Podman images"
        )
    if "stop_stage2_services" not in rb_done:
        if recorders_touched:
            plan.append(
                "1. Stop silvasonic.target, Stage 2 network helper, Caddy (if inactive before), "
                "and Recorder units"
            )
        else:
            plan.append("1. Leave healthy Stage 1 Recorder units running untouched")
    if "restore_database_if_needed" not in rb_done and (
        "snapshot_database" in touched or "install_stage2_nostart" in touched
    ):
        plan.append(
            "2. Inspect database user_version via runuser; if raised, set aside Stage 2 "
            "DB+WAL+SHM and restore snapshot copy"
        )
    if (
        "restore_data_dir" not in rb_done
        and (
            "move_data_dir" in touched
            or bool(state.get("move_data_started"))
            or bool(state.get("data_dir_renamed"))
        )
        and _target_dir_has_data(target_dir)
    ):
        plan.append(
            f"3. Restore ownership and rename {STAGE2_DATA_ROOT} back to {state['old_data_host']}"
        )
    if "restore_env_and_leftovers" not in rb_done and (
        touched & {"write_station_env", "write_credentials", "move_leftovers"}
        or bool(state.get("moved_leftovers"))
    ):
        plan.append(
            "4. Restore Stage 1 station.env, move Step 7 credential files into state dir, "
            "and put Step 5 leftovers back"
        )
    if "installer_rollback_and_recorders" not in rb_done:
        if recorders_touched:
            plan.append(
                f"5. Run install.py rollback to {stage1_release} (if needed), restore any "
                "missing Recorder drop-ins, and start/verify Stage 1 Recorders"
            )
        else:
            plan.append("5. Verify Stage 1 Recorders remain recording untouched")
    if "restore_container_service" not in rb_done and "stop_containers" in touched:
        plan.append(
            f"6. Re-enable and start user silvasonic.service as {state.get('container_user')} "
            "(recreates Stage 1 containers from local images)"
        )
    if "mark_rolled_back" not in rb_done:
        plan.append(f"7. Mark /{STATE_FILE_REL} rolled_back and keep it")
    return plan


def _restore_missing_recorder_dropins(root: Path, state: dict[str, Any]) -> list[str]:
    """Restore any pre-Step-11 Recorder drop-in not brought back by ``install.py rollback``."""
    backup_entries: list[dict[str, Any]] = list(state.get("recorder_dropins_backup", []))
    if not backup_entries:
        return []
    state_dir = root / STATE_DIR_REL
    backup_dir = state_dir / "recorder-dropins-backup"
    dropin_dir = root / _install._DROPIN_DIR_REL
    restored: list[str] = []

    for entry in backup_entries:
        name = str(entry["name"])
        dest = dropin_dir / name
        if entry.get("is_symlink"):
            target = str(entry["link_target"])
            if dest.is_symlink() and os.readlink(dest) == target:
                continue
            _install._ensure_dir_mode(dropin_dir, mode=0o755, root=root)
            if dest.exists() or dest.is_symlink():
                _move_live_file_aside(dest, state_dir, f"dropin__{name}__replaced")
            os.symlink(target, dest)
            restored.append(name)
            continue

        backup_file = backup_dir / str(entry["backup"])
        if not backup_file.is_file():
            continue
        expected_bytes = backup_file.read_bytes()
        expected_mode = int(entry.get("mode", 0o644)) & 0o777
        already_matches = False
        if dest.is_file() and not dest.is_symlink():
            with contextlib.suppress(OSError):
                if (
                    dest.read_bytes() == expected_bytes
                    and (dest.stat().st_mode & 0o777) == expected_mode
                ):
                    already_matches = True
        if already_matches:
            continue
        if dest.exists() or dest.is_symlink():
            _move_live_file_aside(dest, state_dir, f"dropin__{name}__replaced")
        _atomic_write_strict(
            dest,
            expected_bytes,
            mode=expected_mode,
            uid=int(entry.get("uid", 0)),
            gid=int(entry.get("gid", 0)),
            root=root,
        )
        restored.append(name)

    if restored:
        _run_cmd(["systemctl", "daemon-reload"], timeout=30.0)
    return restored


def _execute_rollback(
    root: Path,
    state: dict[str, Any],
    *,
    check_timeout: float,
    warnings: list[str],
    install_timeout: float = DEFAULT_INSTALL_TIMEOUT_S,
    rb_completed_out: list[str] | None = None,
    active_step_out: list[str | None] | None = None,
) -> dict[str, Any]:
    """Execute M6 rollback steps in reverse for every completed/begun forward step."""
    _ = warnings
    touched = _forward_touched_steps(state)
    rb_begun: list[str] = list(state.get("rollback_begun_steps", []))
    rb_done: list[str] = list(state.get("rollback_completed_steps", []))
    rb_steps: list[str] = rb_completed_out if rb_completed_out is not None else []
    rb_steps[:] = rb_done

    def _set_active_step(step_name: str | None) -> None:
        if active_step_out is not None:
            active_step_out[0] = step_name

    def _begin_rb_step(step_name: str) -> None:
        _set_active_step(step_name)
        _check_interrupted()
        if step_name not in rb_begun:
            rb_begun.append(step_name)
        state["rollback_begun_steps"] = list(rb_begun)
        _save_state(root, state)
        _check_interrupted()

    def _record_rb_step(step_name: str, *, strict_save: bool = False) -> None:
        if step_name not in rb_done:
            rb_done.append(step_name)
        state["rollback_completed_steps"] = list(rb_done)
        rb_steps[:] = rb_done
        if strict_save:
            _save_state(root, state)
        else:
            with contextlib.suppress(OSError, MigrateError):
                _save_state(root, state)

    current_before_rb, previous_before_rb = _check_rollback_way_back_open(root, state)
    _check_rollback_data_path_clear(root, state)
    stage1_release = str(state["stage1_release"])
    old_data_dir = _install.under_root(root, state["old_data_host"])
    target_dir = root / STAGE2_DATA_ROOT.lstrip("/")
    state_dir = _ensure_state_dir(root)
    recorders_touched = _rollback_recorders_touched(
        touched, state, current_release=current_before_rb, stage1_release=stage1_release
    )
    recorder_units: list[str] = list(state.get("active_recorders", []))

    # Record rollback direction BEFORE the very first rollback action so forward refuses
    # whenever a way back has begun and not completed.
    state["direction"] = "rollback"
    state["status"] = "rolling_back"
    state["last_error"] = None
    _save_state(root, state)

    # M6 Step 1: Stop silvasonic.target, Stage 2 network helper, Caddy (if not active before),
    # and Recorders (only when forward reached Step 8+ or altered release/data).
    if "stop_stage2_services" not in rb_done:
        _begin_rb_step("stop_stage2_services")

        def _stop_unit_checked(unit: str, *, timeout: float = 60.0) -> None:
            proc = _run_cmd(["systemctl", "stop", unit], timeout=timeout)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                raise MigrateError(EXIT_ERROR, f"rollback failed to stop {unit}: {detail}")
            if _is_unit_active(unit):
                raise MigrateError(EXIT_ERROR, f"rollback stopped {unit} but unit is still active")

        def _disable_unit_checked(unit: str, *, timeout: float = 30.0) -> None:
            proc = _run_cmd(["systemctl", "disable", unit], timeout=timeout)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                raise MigrateError(EXIT_ERROR, f"rollback failed to disable {unit}: {detail}")

        if "activate_stage2_services" in touched or _is_unit_active("silvasonic.target"):
            _stop_unit_checked("silvasonic.target", timeout=60.0)
            _disable_unit_checked("silvasonic.target", timeout=30.0)
        if (
            "install_stage2_nostart" in touched or "activate_stage2_services" in touched
        ) and _is_unit_active("silvasonic-network-helper.service"):
            _stop_unit_checked("silvasonic-network-helper.service", timeout=30.0)
        if not state.get("caddy_active_before", False) and (
            "activate_stage2_services" in touched or _is_unit_active("caddy.service")
        ):
            _stop_unit_checked("caddy.service", timeout=30.0)
        if not state.get("caddy_enabled_before", False) and (
            "activate_stage2_services" in touched or _is_unit_enabled("caddy.service")
        ):
            _disable_unit_checked("caddy.service", timeout=30.0)

        if recorders_touched:
            for unit in recorder_units:
                if _is_unit_active(unit):
                    proc = _run_cmd(["systemctl", "stop", unit], timeout=60.0)
                    if proc.returncode != 0:
                        detail = (
                            proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                        )
                        raise MigrateError(EXIT_ERROR, f"rollback failed to stop {unit}: {detail}")
            stop_deadline = time.monotonic() + check_timeout
            for unit in recorder_units:
                while _is_unit_active(unit):
                    if time.monotonic() >= stop_deadline:
                        raise MigrateError(
                            EXIT_ERROR, f"rollback timed out waiting for {unit} to stop"
                        )
                    _poll_sleep()
        _record_rb_step("stop_stage2_services")

    # M6 Step 2: Database restore if user_version increased; keep snapshot; set Stage 2 DB aside.
    database_restored = bool(state.get("database_restored", False))
    set_aside_name: str | None = (
        str(state["set_aside_name"]) if isinstance(state.get("set_aside_name"), str) else None
    )
    set_aside_wal_name: str | None = (
        str(state["set_aside_wal_name"])
        if isinstance(state.get("set_aside_wal_name"), str)
        else None
    )
    set_aside_shm_name: str | None = (
        str(state["set_aside_shm_name"])
        if isinstance(state.get("set_aside_shm_name"), str)
        else None
    )
    if "restore_database_if_needed" not in rb_done:
        _begin_rb_step("restore_database_if_needed")
        db_dir: Path | None = None
        if _target_dir_has_data(target_dir) and (target_dir / "database").is_dir():
            db_dir = target_dir / "database"
        elif (old_data_dir / "database").is_dir():
            db_dir = old_data_dir / "database"
        live_db: Path | None = (
            db_dir / "silvasonic.db"
            if db_dir is not None and (db_dir / "silvasonic.db").is_file()
            else None
        )

        fallback_owner = _install.OwnerInfo(
            uid=int(state["old_data_uid"]),
            gid=int(state["old_data_gid"]),
            user=str(state["old_data_user"]),
            group=str(state["old_data_group"]),
        )

        if state.get("user_version") is not None and db_dir is not None:
            recorded_uv = int(state["user_version"])
            db_restore_pending = bool(state.get("db_restore_pending", False))
            need_snapshot_copy = False
            db_owner = fallback_owner

            if live_db is None and (
                db_restore_pending
                or (set_aside_name is not None and (db_dir / set_aside_name).is_file())
            ):
                # Recover from power loss between moving Stage 2 DB aside and copying snapshot.
                saved_owner = state.get("db_restore_owner")
                if isinstance(saved_owner, dict):
                    db_owner = _install.OwnerInfo(
                        uid=int(saved_owner.get("uid", fallback_owner.uid)),
                        gid=int(saved_owner.get("gid", fallback_owner.gid)),
                        user=str(saved_owner.get("user", fallback_owner.user)),
                        group=str(saved_owner.get("group", fallback_owner.group)),
                    )
                live_db = db_dir / "silvasonic.db"
                if set_aside_name is not None:
                    aside_db = db_dir / set_aside_name
                    for suffix in ("-wal", "-shm"):
                        sidecar = live_db.with_name(live_db.name + suffix)
                        if sidecar.exists() or sidecar.is_symlink():
                            aside_side = aside_db.with_name(aside_db.name + suffix)
                            os.replace(sidecar, aside_side)
                            if suffix == "-wal":
                                set_aside_wal_name = aside_side.name
                            else:
                                set_aside_shm_name = aside_side.name
                need_snapshot_copy = True
            elif live_db is not None:
                try:
                    db_owner = _install._resolve_db_owner(live_db, fallback_owner)
                    cur_uv = int(_install._read_sqlite_user_version(live_db, db_owner))
                except _install.InstallerError as exc:
                    raise MigrateError(
                        EXIT_ERROR, f"rollback cannot inspect database: {exc}"
                    ) from exc

                if cur_uv > recorded_uv:
                    snap_raw_pre = state.get("snapshot_path")
                    if not isinstance(snap_raw_pre, str) or not snap_raw_pre:
                        raise MigrateError(
                            EXIT_ERROR,
                            f"database user_version rose ({recorded_uv} -> {cur_uv}) but no "
                            "snapshot path is recorded in state.json",
                        )
                    snap_check = Path(snap_raw_pre)
                    if not snap_check.is_file() or snap_check.is_symlink():
                        raise MigrateError(EXIT_ERROR, f"database snapshot missing: {snap_check}")

                    if set_aside_name is not None and not (db_dir / set_aside_name).exists():
                        aside_db = db_dir / set_aside_name
                    else:
                        stamp = _utc_stamp()
                        base_aside = f"{live_db.name}.stage2-set-aside-{stamp}"
                        aside_db = live_db.parent / base_aside
                        counter = 1
                        while aside_db.exists():
                            aside_db = live_db.parent / f"{base_aside}-{counter}"
                            counter += 1
                    set_aside_name = aside_db.name
                    wal_src = live_db.with_name(live_db.name + "-wal")
                    shm_src = live_db.with_name(live_db.name + "-shm")
                    if wal_src.exists() or wal_src.is_symlink():
                        set_aside_wal_name = aside_db.name + "-wal"
                    if shm_src.exists() or shm_src.is_symlink():
                        set_aside_shm_name = aside_db.name + "-shm"

                    # Persist intended set-aside names and pending flag BEFORE os.replace so a
                    # power loss between moving Stage 2 DB aside and copying snapshot is resumable.
                    state["set_aside_name"] = set_aside_name
                    state["set_aside_wal_name"] = set_aside_wal_name
                    state["set_aside_shm_name"] = set_aside_shm_name
                    state["db_restore_pending"] = True
                    state["db_restore_owner"] = {
                        "uid": db_owner.uid,
                        "gid": db_owner.gid,
                        "user": db_owner.user,
                        "group": db_owner.group,
                    }
                    with contextlib.suppress(OSError, MigrateError):
                        _save_state(root, state)

                    os.replace(live_db, aside_db)
                    for suffix in ("-wal", "-shm"):
                        sidecar = live_db.with_name(live_db.name + suffix)
                        if sidecar.exists() or sidecar.is_symlink():
                            aside_side = aside_db.with_name(aside_db.name + suffix)
                            os.replace(sidecar, aside_side)
                    need_snapshot_copy = True
                elif (
                    db_restore_pending
                    and set_aside_name is not None
                    and (db_dir / set_aside_name).is_file()
                ):
                    # Crash happened right after snapshot copy finished and verified.
                    database_restored = True
                    state["db_restore_pending"] = False

            if need_snapshot_copy and live_db is not None:
                snap_raw = state.get("snapshot_path")
                if not isinstance(snap_raw, str) or not snap_raw:
                    raise MigrateError(
                        EXIT_ERROR,
                        "database restore pending but no snapshot path is recorded in state.json",
                    )
                snap_path = Path(snap_raw)
                # Verify top data tree identity and real database directory before copy (M1).
                _verify_dir_identity(
                    db_dir.parent,
                    expected_dev=state.get("old_data_dev"),
                    expected_ino=state.get("old_data_ino"),
                    label="data directory",
                )
                _verify_dir_identity(
                    db_dir, expected_dev=None, expected_ino=None, label="database directory"
                )
                _copy_file_atomic(
                    snap_path,
                    live_db,
                    mode=int(state.get("db_mode", 0o644)),
                    uid=db_owner.uid,
                    gid=db_owner.gid,
                    root=root,
                    expected_src_dev=state.get("snapshot_dev"),
                    expected_src_ino=state.get("snapshot_ino"),
                )
                try:
                    restored_uv = int(_install._read_sqlite_user_version(live_db, db_owner))
                except _install.InstallerError as exc:
                    raise MigrateError(
                        EXIT_ERROR, f"restored database failed verification: {exc}"
                    ) from exc
                if restored_uv != recorded_uv:
                    raise MigrateError(
                        EXIT_ERROR,
                        f"restored database user_version {restored_uv} != expected {recorded_uv}",
                    )
                database_restored = True
                state["db_restore_pending"] = False
        state["database_restored"] = database_restored
        state["set_aside_name"] = set_aside_name
        state["set_aside_wal_name"] = set_aside_wal_name
        state["set_aside_shm_name"] = set_aside_shm_name
        _record_rb_step("restore_database_if_needed")

    # M6 Step 3: Decide from what is on disk now; hand data tree back to recorded uid/gid and
    # rename back to old path when Stage 2 data still resides at /var/lib/silvasonic.
    if "restore_data_dir" not in rb_done:
        _begin_rb_step("restore_data_dir")
        migrating_nh = root / _NETWORK_HELPER_MIGRATING_REL
        restoring_nh = root / _NETWORK_HELPER_RESTORING_REL
        target_has_data = _target_dir_has_data(target_dir)
        old_exists = old_data_dir.exists() or old_data_dir.is_symlink()
        if target_has_data and not old_exists:
            nh_in_target = target_dir / "network-helper"
            had_pre_nh = (
                bool(state.get("pre_existing_target_network_helper")) and nh_in_target.is_dir()
            )
            if had_pre_nh:
                os.rename(nh_in_target, restoring_nh)

            if state.get("ownership_changed"):
                _verify_dir_identity(
                    target_dir,
                    expected_dev=state.get("old_data_dev"),
                    expected_ino=state.get("old_data_ino"),
                    label="Stage 2 data directory",
                )
                _chown_tree_nofollow(
                    target_dir,
                    int(state["old_data_uid"]),
                    int(state["old_data_gid"]),
                    skip_top_dirs=frozenset({"network-helper"}),
                )

            _verify_dir_identity(
                target_dir,
                expected_dev=state.get("old_data_dev"),
                expected_ino=state.get("old_data_ino"),
                label="Stage 2 data directory",
            )
            os.rename(target_dir, old_data_dir)
            state["data_dir_renamed"] = False
            state["move_data_started"] = False
            state["ownership_changed"] = False

            if had_pre_nh and restoring_nh.is_dir():
                _install._ensure_dir_mode(target_dir, mode=0o755, root=root)
                os.rename(restoring_nh, target_dir / "network-helper")
                _tighten_network_helper_dir(target_dir / "network-helper")
            elif migrating_nh.is_dir():
                _install._ensure_dir_mode(target_dir, mode=0o755, root=root)
                os.rename(migrating_nh, target_dir / "network-helper")
                _tighten_network_helper_dir(target_dir / "network-helper")
            elif state.get("pre_existing_target_dir"):
                _install._ensure_dir_mode(target_dir, mode=0o755, root=root)
        elif target_has_data and old_exists:
            _check_rollback_data_path_clear(root, state)
        else:
            if restoring_nh.is_dir() and not (target_dir / "network-helper").exists():
                _install._ensure_dir_mode(target_dir, mode=0o755, root=root)
                os.rename(restoring_nh, target_dir / "network-helper")
                _tighten_network_helper_dir(target_dir / "network-helper")
            elif migrating_nh.is_dir() and not (target_dir / "network-helper").exists():
                _install._ensure_dir_mode(target_dir, mode=0o755, root=root)
                os.rename(migrating_nh, target_dir / "network-helper")
                _tighten_network_helper_dir(target_dir / "network-helper")
            state["data_dir_renamed"] = False
            state["move_data_started"] = False
            state["ownership_changed"] = False
        _record_rb_step("restore_data_dir")

    final_db_dir = old_data_dir / "database" if old_data_dir.is_dir() else target_dir / "database"
    set_aside_path = str(final_db_dir / set_aside_name) if set_aside_name else None
    set_aside_wal_path = str(final_db_dir / set_aside_wal_name) if set_aside_wal_name else None
    set_aside_shm_path = str(final_db_dir / set_aside_shm_name) if set_aside_shm_name else None

    # M6 Step 4: Restore Stage 1 station.env, move Step 7 files into state dir, put leftovers back.
    if "restore_env_and_leftovers" not in rb_done:
        _begin_rb_step("restore_env_and_leftovers")
        backup_name_raw = state.get("stage1_env_backup_name")
        stage1_env_backup = (
            state_dir / backup_name_raw
            if isinstance(backup_name_raw, str) and backup_name_raw
            else None
        )
        live_station_env = root / _install._STATION_ENV_REL
        expected_s1_env = str(state.get("stage1_station_env_content", ""))
        live_env_differs = False
        if expected_s1_env:
            try:
                live_env_differs = (
                    not live_station_env.is_file()
                    or live_station_env.read_text(encoding="utf-8") != expected_s1_env
                )
            except (OSError, UnicodeDecodeError) as _exc:
                live_env_differs = True
        if (
            "write_station_env" in touched
            or (stage1_env_backup is not None and stage1_env_backup.is_file())
            or live_env_differs
        ):
            env_content = (
                stage1_env_backup.read_bytes()
                if stage1_env_backup is not None and stage1_env_backup.is_file()
                else expected_s1_env.encode("utf-8")
            )
            _atomic_write_strict(
                live_station_env,
                env_content,
                mode=int(state.get("stage1_station_env_mode", 0o640)),
                uid=0,
                gid=int(state["old_data_gid"]),
                root=root,
            )

        if (
            "write_credentials" in touched
            or bool(state.get("written_credential_files"))
            or bool(state.get("preexisting_credential_backups"))
        ):
            aside_dir = _ensure_rollback_aside_dir(state_dir)
            for rel in state.get("written_credential_files", []):
                if rel == _install._ENCRYPTION_KEY_REL and state.get("pre_existing_encryption_key"):
                    continue
                src = root / rel
                if src.exists() or src.is_symlink():
                    dst = _unique_aside_path(aside_dir, rel.replace("/", "__"))
                    os.replace(src, dst)
                    if not dst.is_symlink():
                        os.chmod(dst, 0o600)
                        if os.geteuid() == 0:
                            os.chown(dst, 0, 0)

            pre_cred_dir = state_dir / "preexisting-credentials"
            for entry in state.get("preexisting_credential_backups", []):
                rel = str(entry["rel"])
                src = pre_cred_dir / str(entry["backup"])
                dest = root / rel
                if not src.exists() and not src.is_symlink():
                    continue
                if rel.startswith(f"{_install._CREDENTIALS_DIR_REL}/"):
                    _ensure_credentials_dir(root)
                else:
                    _install._ensure_dir_mode(dest.parent, mode=0o755, root=root)
                _move_live_file_aside(dest, state_dir, rel.replace("/", "__") + "__replaced")
                os.replace(src, dest)
                if not entry.get("is_symlink"):
                    os.chmod(dest, int(entry.get("mode", 0o600)) & 0o777)
                    if os.geteuid() == 0:
                        os.chown(dest, int(entry.get("uid", 0)), int(entry.get("gid", 0)))

            if not state.get("pre_existing_credentials_dir"):
                cred_dir = root / _install._CREDENTIALS_DIR_REL
                if cred_dir.is_dir() and not cred_dir.is_symlink():
                    with contextlib.suppress(OSError):
                        if not any(cred_dir.iterdir()):
                            cred_dir.rmdir()

        _restore_and_verify_stage1_encryption_key(root, state, verify_env_key=False)

        if "move_leftovers" in touched or bool(state.get("moved_leftovers")):
            leftovers_dir = state_dir / "leftovers"
            for entry in state.get("moved_leftovers", []):
                rel = str(entry["rel"])
                src = leftovers_dir / str(entry["backup"])
                dest = root / rel
                if not src.exists() and not src.is_symlink():
                    continue
                _install._ensure_dir_mode(dest.parent, mode=0o755, root=root)
                _move_live_file_aside(dest, state_dir, rel.replace("/", "__") + "__replaced")
                os.replace(src, dest)
                if not entry.get("is_symlink"):
                    os.chmod(dest, int(entry.get("mode", 0o644)) & 0o777)
                    if os.geteuid() == 0:
                        os.chown(dest, int(entry.get("uid", 0)), int(entry.get("gid", 0)))
        _record_rb_step("restore_env_and_leftovers")

    # M6 Step 5: install.py rollback, restore missing Recorder drop-ins, restart/verify Recorders.
    restored_dropins: list[str] = list(state.get("restored_recorder_dropins", []))
    stage1_runtime = str(state.get("stage1_runtime_path", STAGE2_RUNTIME_PATH))
    expected_stage1_uid = int(state["old_data_uid"])
    if "installer_rollback_and_recorders" not in rb_done:
        _begin_rb_step("installer_rollback_and_recorders")
        if current_before_rb != stage1_release or (
            "install_stage2_nostart" in touched
            and previous_before_rb == stage1_release
            and not state.get("installer_rolled_back")
        ):
            rc, _parsed, detail = _run_installer(
                root,
                ["rollback", "--check-timeout", str(check_timeout)],
                timeout=install_timeout,
            )
            if rc != 0:
                raise MigrateError(EXIT_ERROR, f"install.py rollback failed (exit {rc}): {detail}")
            state["installer_rolled_back"] = True
            with contextlib.suppress(OSError, MigrateError):
                _save_state(root, state)

        newly_restored = _restore_missing_recorder_dropins(root, state)
        for name in newly_restored:
            if name not in restored_dropins:
                restored_dropins.append(name)
        state["restored_recorder_dropins"] = list(restored_dropins)

        if state.get("caddy_active_before") and (
            "activate_stage2_services" in touched
            or "install_stage2_nostart" in touched
            or not _is_unit_active("caddy.service")
        ):
            rs_caddy = _run_cmd(["systemctl", "restart", "caddy.service"], timeout=30.0)
            if rs_caddy.returncode != 0:
                detail = (
                    rs_caddy.stderr.strip()
                    or rs_caddy.stdout.strip()
                    or f"exit {rs_caddy.returncode}"
                )
                raise MigrateError(
                    EXIT_ERROR,
                    f"failed to restart pre-existing caddy.service after rollback: {detail}",
                )

        if state.get("network_helper_enabled_before") and (
            "activate_stage2_services" in touched
            or "install_stage2_nostart" in touched
            or not _is_unit_enabled("silvasonic-network-helper.service")
        ):
            re_nh = _run_cmd(
                ["systemctl", "reenable", "silvasonic-network-helper.service"], timeout=30.0
            )
            if re_nh.returncode != 0:
                detail = re_nh.stderr.strip() or re_nh.stdout.strip() or f"exit {re_nh.returncode}"
                raise MigrateError(
                    EXIT_ERROR, f"failed to reenable Stage 1 network helper: {detail}"
                )
        if state.get("network_helper_active_before") and (
            "activate_stage2_services" in touched
            or "install_stage2_nostart" in touched
            or not _is_unit_active("silvasonic-network-helper.service")
        ):
            st_nh = _run_cmd(
                ["systemctl", "start", "silvasonic-network-helper.service"], timeout=30.0
            )
            if st_nh.returncode != 0:
                detail = st_nh.stderr.strip() or st_nh.stdout.strip() or f"exit {st_nh.returncode}"
                raise MigrateError(EXIT_ERROR, f"failed to start Stage 1 network helper: {detail}")

        if recorders_touched or bool(restored_dropins):
            for unit in recorder_units:
                if not newly_restored:
                    already_ok, _already_reason = _check_recorder_still_recording(
                        root,
                        stage1_runtime,
                        unit,
                        stage1_release,
                        expected_uid=expected_stage1_uid,
                    )
                    if already_ok:
                        continue
                inst_id = _install._instance_from_unit(unit)
                status_path = _install.under_root(root, stage1_runtime) / inst_id / "status.json"
                _, before_st, _ = _install._read_status_file_safe(status_path)
                before_mtime_ns = before_st.st_mtime_ns if before_st is not None else 0
                started_wall_s = time.time()

                verb = "restart" if _is_unit_active(unit) else "start"
                proc = _run_cmd(["systemctl", verb, unit], timeout=60.0)
                if proc.returncode != 0:
                    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                    raise MigrateError(
                        EXIT_ERROR, f"failed to {verb} Stage 1 Recorder {unit}: {detail}"
                    )
                ok, reason, _rec_ts = _verify_recorder_recording(
                    root,
                    stage1_runtime,
                    unit,
                    stage1_release,
                    before_mtime_ns=before_mtime_ns,
                    started_wall_s=started_wall_s,
                    timeout_s=check_timeout,
                    expected_uid=expected_stage1_uid,
                )
                if not ok:
                    raise MigrateError(
                        EXIT_ERROR,
                        f"Stage 1 Recorder {unit} failed verification after rollback: {reason}",
                    )
            recording_verified = bool(recorder_units)
        else:
            bad_units: list[str] = []
            for unit in recorder_units:
                still_ok, reason = _check_recorder_still_recording(
                    root,
                    stage1_runtime,
                    unit,
                    stage1_release,
                    expected_uid=expected_stage1_uid,
                )
                if not still_ok:
                    bad_units.append(f"{unit}: {reason}")
            if bad_units:
                state["recording"] = False
                raise MigrateError(
                    EXIT_ERROR,
                    "Stage 1 Recorder(s) not recording during rollback: " + "; ".join(bad_units),
                )
            recording_verified = bool(recorder_units)
        state["recording"] = recording_verified
        _record_rb_step("installer_rollback_and_recorders")
    else:
        recording_verified = bool(state.get("recording", False))

    # M6 Step 6: Re-enable and start user container service as container user (probe + verify).
    c_user = str(state["container_user"])
    c_uid = int(state["container_uid"])
    en_before = bool(state.get("container_service_enabled_before"))
    ac_before = bool(state.get("container_service_active_before"))
    if "restore_container_service" not in rb_done:
        _begin_rb_step("restore_container_service")
        _restore_and_verify_stage1_encryption_key(root, state, verify_env_key=True)
        if state.get("container_user_linger_disabled"):
            if not _query_user_linger_enabled(root, c_user):
                if shutil.which("loginctl") is None:
                    raise MigrateError(
                        EXIT_ERROR,
                        f"failed to re-enable user lingering for {c_user}: 'loginctl' not found",
                    )
                _register_structural_argv([c_user])
                l_proc = _run_cmd(["loginctl", "enable-linger", c_user], timeout=30.0)
                if l_proc.returncode != 0:
                    detail = (
                        l_proc.stderr.strip()
                        or l_proc.stdout.strip()
                        or f"exit {l_proc.returncode}"
                    )
                    raise MigrateError(
                        EXIT_ERROR, f"failed to re-enable user lingering for {c_user}: {detail}"
                    )
            bus_ok, bus_err = _wait_for_user_manager(c_user, c_uid, timeout_s=check_timeout)
            if not bus_ok:
                raise MigrateError(
                    EXIT_ERROR,
                    f"user manager for {c_user} did not become ready after enable-linger: "
                    f"{bus_err}",
                )
            state["container_user_linger_disabled"] = False
        cur_svc = _query_user_container_service(c_user, c_uid)
        need_en = en_before and not cur_svc["enabled"]
        need_ac = ac_before and not cur_svc["active"]
        if "stop_containers" in touched or need_en or need_ac:
            if en_before and ac_before:
                user_cmd = ["systemctl", "--user", "enable", "--now", "silvasonic.service"]
            elif en_before:
                user_cmd = ["systemctl", "--user", "enable", "silvasonic.service"]
            elif ac_before:
                user_cmd = ["systemctl", "--user", "start", "silvasonic.service"]
            else:
                user_cmd = []
            if user_cmd and (need_en or need_ac or "stop_containers" in touched):
                u_proc = _run_user_session(c_user, c_uid, user_cmd, timeout=120.0)
                if u_proc.returncode != 0:
                    detail = (
                        u_proc.stderr.strip()
                        or u_proc.stdout.strip()
                        or f"exit {u_proc.returncode}"
                    )
                    raise MigrateError(
                        EXIT_ERROR, f"failed to restore user silvasonic.service: {detail}"
                    )
        post_svc = _query_user_container_service(c_user, c_uid)
        if en_before and not post_svc["enabled"]:
            raise MigrateError(EXIT_ERROR, "user silvasonic.service is not enabled after rollback")
        if ac_before and not post_svc["active"]:
            raise MigrateError(EXIT_ERROR, "user silvasonic.service is not active after rollback")
        _record_rb_step("restore_container_service")

    # M6 Step 7: Final verification of live DB user_version, original key, and every unit that
    # ran before forward; only then clear forward steps and mark state.json rolled_back.
    _begin_rb_step("mark_rolled_back")

    # 7a. Verify live Stage 1 database user_version equals recorded user_version (never assume).
    if state.get("user_version") is not None:
        recorded_uv = int(state["user_version"])
        live_stage1_db = old_data_dir / "database" / "silvasonic.db"
        if live_stage1_db.is_symlink() or not live_stage1_db.is_file():
            state["database_restored"] = False
            raise MigrateError(
                EXIT_ERROR,
                f"rollback verification failed: Stage 1 database missing at {live_stage1_db}",
            )
        fallback_owner = _install.OwnerInfo(
            uid=int(state["old_data_uid"]),
            gid=int(state["old_data_gid"]),
            user=str(state["old_data_user"]),
            group=str(state["old_data_group"]),
        )
        try:
            db_owner = _install._resolve_db_owner(live_stage1_db, fallback_owner)
            actual_uv = int(_install._read_sqlite_user_version(live_stage1_db, db_owner))
        except _install.InstallerError as exc:
            state["database_restored"] = False
            raise MigrateError(
                EXIT_ERROR, f"rollback verification cannot read live database: {exc}"
            ) from exc
        if actual_uv != recorded_uv:
            state["database_restored"] = False
            raise MigrateError(
                EXIT_ERROR,
                f"rollback verification failed: live database user_version is {actual_uv}, "
                f"expected recorded Stage 1 version {recorded_uv}",
            )

    # 7b. Verify Stage 1 original encryption key is intact and never left moved aside.
    _restore_and_verify_stage1_encryption_key(root, state)

    # 7c. Verify every unit that ran before forward runs again (do not assume).
    bad_recorders_final: list[str] = []
    for unit in recorder_units:
        still_ok, reason = _check_recorder_still_recording(
            root,
            stage1_runtime,
            unit,
            stage1_release,
            expected_uid=expected_stage1_uid,
        )
        if not still_ok:
            bad_recorders_final.append(f"{unit}: {reason}")
    if bad_recorders_final:
        state["recording"] = False
        raise MigrateError(
            EXIT_ERROR,
            "rollback verification failed: Stage 1 Recorder(s) not recording: "
            + "; ".join(bad_recorders_final),
        )
    recording_verified = bool(recorder_units)

    final_svc = _query_user_container_service(c_user, c_uid)
    if en_before and not final_svc["enabled"]:
        raise MigrateError(
            EXIT_ERROR, "rollback verification failed: user silvasonic.service is not enabled"
        )
    if ac_before and not final_svc["active"]:
        raise MigrateError(
            EXIT_ERROR, "rollback verification failed: user silvasonic.service is not active"
        )
    if state.get("network_helper_enabled_before") and not _is_unit_enabled(
        "silvasonic-network-helper.service"
    ):
        raise MigrateError(
            EXIT_ERROR,
            "rollback verification failed: silvasonic-network-helper.service is not enabled",
        )
    if state.get("network_helper_active_before") and not _is_unit_active(
        "silvasonic-network-helper.service"
    ):
        raise MigrateError(
            EXIT_ERROR,
            "rollback verification failed: silvasonic-network-helper.service is not active",
        )
    if state.get("caddy_active_before") and not _is_unit_active("caddy.service"):
        raise MigrateError(
            EXIT_ERROR, "rollback verification failed: pre-existing caddy.service is not active"
        )
    if state.get("caddy_enabled_before") and not _is_unit_enabled("caddy.service"):
        raise MigrateError(
            EXIT_ERROR, "rollback verification failed: pre-existing caddy.service is not enabled"
        )

    # Clear forward steps on completed rollback so the next forward starts cleanly at Step 1.
    state["completed_steps"] = []
    state["begun_steps"] = []
    state["failed_step"] = None
    state["last_error"] = None
    state["direction"] = "rollback"
    state["status"] = "rolled_back"
    state["rolled_back_at"] = _utc_iso()
    state["recording"] = recording_verified
    state["database_restored"] = database_restored
    state["set_aside_path"] = set_aside_path
    state["restored_recorder_dropins"] = restored_dropins
    _record_rb_step("mark_rolled_back", strict_save=True)
    _set_active_step(None)

    summary: dict[str, Any] = {
        "database_restored": database_restored,
        "set_aside_path": set_aside_path,
        "restored_recorder_dropins": restored_dropins,
        "stage1_release": stage1_release,
    }
    if set_aside_wal_path is not None:
        summary["set_aside_wal_path"] = set_aside_wal_path
    if set_aside_shm_path is not None:
        summary["set_aside_shm_path"] = set_aside_shm_path
    return summary


def cmd_rollback(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Roll a Stage 2 station back to Stage 1 from state.json (M6)."""
    root: Path = args.root
    dry_run: bool = bool(args.dry_run)
    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_migration_lock(root)
    )
    with lock_cm:
        return _cmd_rollback_locked(args)


def _cmd_rollback_locked(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root: Path = args.root
    dry_run: bool = bool(args.dry_run)
    warnings: list[str] = getattr(args, "_warnings", [])
    completed_ref: list[str] = getattr(args, "_completed_steps", [])
    failed_step_ref: list[str | None] | None = getattr(args, "_failed_step_ref", None)

    state = _load_state(root)
    if state is None:
        raise MigrateError(
            EXIT_PRECONDITION,
            f"migration state file not found at {root / STATE_FILE_REL}; nothing to roll back",
            extra={"failed_step": "rollback_state_missing"},
        )

    # Register secrets from .env immediately so rollback output can never leak them.
    with contextlib.suppress(MigrateError, OSError, UnicodeDecodeError):
        env_file = _state_old_repo_dir(root, state) / ".env"
        if env_file.is_file() and not env_file.is_symlink():
            parse_dotenv(env_file.read_text(encoding="utf-8"))

    if state.get("status") == "rolled_back":
        return EXIT_OK, {
            "ok": True,
            "command": "rollback",
            "dry_run": dry_run,
            "already_rolled_back": True,
            "completed_steps": [],
            "failed_step": None,
            "recording": _measure_recording_now(root, state),
            "database_restored": False,
            "set_aside_path": None,
            "restored_recorder_dropins": [],
            "warnings": list(warnings),
        }

    _check_rollback_way_back_open(root, state)
    _check_rollback_data_path_clear(root, state)
    _check_rollback_managed_host_state(root, state)
    _check_rollback_snapshot_ready(root, state)
    _check_rollback_encryption_key_ready(root, state)
    _check_rollback_stage1_stack_ready(
        root,
        state,
        dry_run=dry_run,
        warnings=warnings,
        check_timeout=args.check_timeout,
    )

    if dry_run:
        return EXIT_OK, {
            "ok": True,
            "command": "rollback",
            "dry_run": True,
            "already_rolled_back": False,
            "completed_steps": list(state.get("rollback_completed_steps", [])),
            "failed_step": None,
            "recording": _measure_recording_now(root, state),
            "database_restored": False,
            "set_aside_path": None,
            "restored_recorder_dropins": [],
            "warnings": list(warnings),
            "plan": _build_rollback_plan(root, state),
        }

    with _forward_signal_guard():
        try:
            rb_info = _execute_rollback(
                root,
                state,
                check_timeout=args.check_timeout,
                install_timeout=args.install_timeout,
                warnings=warnings,
                rb_completed_out=completed_ref,
                active_step_out=failed_step_ref,
            )
        except (Exception, KeyboardInterrupt) as exc:
            if not isinstance(exc, MigrateError):
                safe_tb = _redact_text(traceback.format_exc(), root=root)
                with contextlib.suppress(OSError):
                    sys.stderr.write(safe_tb)
            safe_err = _redact_text(str(exc), root=root) or type(exc).__name__
            active_step = (
                failed_step_ref[0]
                if failed_step_ref is not None and failed_step_ref[0] is not None
                else "rollback"
            )
            exit_code = exc.code if isinstance(exc, MigrateError) else EXIT_ERROR
            extra_fields = dict(exc.extra) if isinstance(exc, MigrateError) else {}
            if exit_code != EXIT_PRECONDITION or state.get("direction") == "rollback":
                state["direction"] = "rollback"
                state["status"] = "rollback_failed"
                state["failed_step"] = active_step
                state["last_error"] = safe_err
                rec_now = _measure_recording_now(root, state)
                state["recording"] = rec_now
                with contextlib.suppress(OSError, MigrateError):
                    _save_state(root, state)
            else:
                rec_now = _measure_recording_now(root, state)
            payload: dict[str, Any] = {
                "ok": False,
                "command": "rollback",
                "dry_run": False,
                "already_rolled_back": False,
                "completed_steps": list(completed_ref),
                "failed_step": extra_fields.get("failed_step") or active_step,
                "recording": rec_now,
                "database_restored": False,
                "set_aside_path": None,
                "restored_recorder_dropins": list(state.get("restored_recorder_dropins", [])),
                "warnings": list(warnings),
                "exit_code": exit_code,
                "error_type": type(exc).__name__,
                "error": safe_err,
            }
            for k, v in extra_fields.items():
                if k not in payload:
                    payload[k] = v
            return exit_code, payload
    return EXIT_OK, {
        "ok": True,
        "command": "rollback",
        "dry_run": False,
        "already_rolled_back": False,
        "completed_steps": list(completed_ref),
        "failed_step": None,
        "recording": bool(state.get("recording", False)),
        "warnings": list(warnings),
        **rb_info,
    }


def _add_common_arguments(parser: argparse.ArgumentParser, *, is_subparser: bool) -> None:
    def _d(val: Any) -> Any:
        return argparse.SUPPRESS if is_subparser else val

    parser.add_argument(
        "--root",
        type=Path,
        default=_d(Path("/")),
        help="Root filesystem prefix for all operations (default: /).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=_d(False),
        help="Plan without modifying any file or service.",
    )
    parser.add_argument(
        "--station-user",
        default=_d("silvasonic"),
        help="Target Stage 2 system user name (default: silvasonic).",
    )
    parser.add_argument(
        "--old-repo",
        type=Path,
        default=_d(None),
        help="Path to the Stage 1 repository checkout containing .env.",
    )
    parser.add_argument(
        "--old-data",
        type=Path,
        default=_d(None),
        help="Stage 1 data directory (default: SILVASONIC_DATA_ROOT of station.env).",
    )
    parser.add_argument(
        "--container-user",
        default=_d(None),
        help="Login user running the Stage 1 container stack (default: owner of --old-data).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for ``deploy/native/migrate_station.py`` (M1)."""
    parser = _JsonArgumentParser(
        prog="migrate_station.py",
        description="Move a running Stage 1 Silvasonic station to Stage 2, or roll it back.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_arguments(parser, is_subparser=False)

    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Verify all preconditions read-only and print the plan.")
    _add_common_arguments(p_check, is_subparser=True)
    p_check.add_argument("--tarball", type=Path, required=True, help="Stage 2 release tarball.")
    p_check.add_argument(
        "--models-cache", type=Path, default=None, help="Local cache dir for Stage 2 ML models."
    )
    p_check.add_argument(
        "--allow-model-download",
        action="store_true",
        help=(
            "Accepted for compatibility (forward always fetches missing models before "
            "stopping Recorders)."
        ),
    )
    p_check.add_argument(
        "--gateway-address",
        default=None,
        help="Optional Caddy listen address written to gateway.env (default: Caddy :80).",
    )
    p_check.add_argument(
        "--check-timeout",
        type=float,
        default=_install.DEFAULT_CHECK_TIMEOUT_S,
        help=f"Seconds to wait for service checks (default: {_install.DEFAULT_CHECK_TIMEOUT_S}).",
    )
    p_check.set_defaults(func=cmd_check)

    p_fwd = sub.add_parser("forward", help="Run the Stage 1 -> Stage 2 migration.")
    _add_common_arguments(p_fwd, is_subparser=True)
    p_fwd.add_argument("--tarball", type=Path, required=True, help="Stage 2 release tarball.")
    p_fwd.add_argument(
        "--models-cache", type=Path, default=None, help="Local cache dir for Stage 2 ML models."
    )
    p_fwd.add_argument(
        "--allow-model-download",
        action="store_true",
        help=(
            "Accepted for compatibility (forward always fetches missing models before "
            "stopping Recorders)."
        ),
    )
    p_fwd.add_argument(
        "--gateway-address",
        default=None,
        help="Optional Caddy listen address written to gateway.env (default: Caddy :80).",
    )
    p_fwd.add_argument(
        "--check-timeout",
        type=float,
        default=_install.DEFAULT_CHECK_TIMEOUT_S,
        help=f"Seconds to wait for service checks (default: {_install.DEFAULT_CHECK_TIMEOUT_S}).",
    )
    p_fwd.add_argument(
        "--install-timeout",
        type=float,
        default=DEFAULT_INSTALL_TIMEOUT_S,
        help=(
            "Seconds to wait for each install.py child process "
            f"(default: {DEFAULT_INSTALL_TIMEOUT_S:g})."
        ),
    )
    p_fwd.add_argument(
        "--no-auto-rollback",
        action="store_true",
        help=(
            "Do not roll back automatically if steps 8-12 (no Recorder running) fail "
            "(exit 1 instead of 5/6)."
        ),
    )
    p_fwd.set_defaults(func=cmd_forward)

    p_rb = sub.add_parser("rollback", help="Roll back a migrated station using state.json.")
    _add_common_arguments(p_rb, is_subparser=True)
    p_rb.add_argument(
        "--check-timeout",
        type=float,
        default=_install.DEFAULT_CHECK_TIMEOUT_S,
        help=f"Seconds to wait for Recorder checks (default: {_install.DEFAULT_CHECK_TIMEOUT_S}).",
    )
    p_rb.add_argument(
        "--install-timeout",
        type=float,
        default=DEFAULT_INSTALL_TIMEOUT_S,
        help=(
            "Seconds to wait for install.py rollback child process "
            f"(default: {DEFAULT_INSTALL_TIMEOUT_S:g})."
        ),
    )
    p_rb.set_defaults(func=cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint wrapped in one outermost JSON + secret-redaction boundary (M0)."""
    _RUNTIME_SECRETS.clear()
    _ACTIVE_CREDENTIAL_SECRETS.clear()
    _STRUCTURAL_ARGV_VALUES.clear()
    _register_structural_argv([sys.executable, str(_INSTALL_SCRIPT)])
    completed_steps: list[str] = []
    warnings: list[str] = []
    failed_step_ref: list[str | None] = [None]
    args: argparse.Namespace | None = None
    root: Path | None = None
    try:
        try:
            parser = build_parser()
            args = parser.parse_args(argv)
            raw_root = getattr(args, "root", None)
            root = raw_root if isinstance(raw_root, Path) else None
            _register_structural_argv(
                [
                    raw_root,
                    getattr(args, "old_repo", None),
                    getattr(args, "old_data", None),
                    getattr(args, "tarball", None),
                    getattr(args, "models_cache", None),
                    getattr(args, "station_user", None),
                    getattr(args, "container_user", None),
                ]
            )
            if hasattr(args, "check_timeout") and (
                not isinstance(args.check_timeout, (int, float))
                or not math.isfinite(args.check_timeout)
                or args.check_timeout <= 0
            ):
                raise MigrateError(EXIT_USAGE, "--check-timeout must be a positive number")
            if hasattr(args, "install_timeout") and (
                not isinstance(args.install_timeout, (int, float))
                or not math.isfinite(args.install_timeout)
                or args.install_timeout <= 0
            ):
                raise MigrateError(EXIT_USAGE, "--install-timeout must be a positive number")
            args._completed_steps = completed_steps
            args._warnings = warnings
            args._failed_step_ref = failed_step_ref
            code, result = args.func(args)
            rendered = json.dumps(_redact_json(result, root=root), indent=2)
            print(rendered)
            return code
        except MigrateError as exc:
            cmd_raw = getattr(args, "command", None)
            dry_raw = bool(getattr(args, "dry_run", False))
            payload: dict[str, Any] = {
                "ok": False,
                "command": cmd_raw if isinstance(cmd_raw, str) else None,
                "dry_run": dry_raw,
                "completed_steps": list(completed_steps),
                "warnings": list(warnings),
                "exit_code": exc.code,
                "error_type": type(exc).__name__,
                "error": str(exc),
                **exc.extra,
            }
            if cmd_raw in ("forward", "rollback"):
                if "recording" not in payload:
                    payload["recording"] = _measure_recording_now(root)
                if "failed_step" not in payload:
                    payload["failed_step"] = failed_step_ref[0] or (
                        "cli_usage" if exc.code == EXIT_USAGE else "error"
                    )
            rendered_err = json.dumps(_redact_json(payload, root=root), indent=2)
            print(rendered_err)
            return exc.code
        except _install.InstallerError as exc:
            cmd_raw = getattr(args, "command", None)
            dry_raw = bool(getattr(args, "dry_run", False))
            payload_inst: dict[str, Any] = {
                "ok": False,
                "command": cmd_raw if isinstance(cmd_raw, str) else None,
                "dry_run": dry_raw,
                "completed_steps": list(completed_steps),
                "warnings": list(warnings),
                "exit_code": exc.code,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "failed_step": failed_step_ref[0] or "installer_error",
                **exc.extra,
            }
            if cmd_raw in ("forward", "rollback") and "recording" not in payload_inst:
                payload_inst["recording"] = _measure_recording_now(root)
            rendered_inst = json.dumps(_redact_json(payload_inst, root=root), indent=2)
            print(rendered_inst)
            return exc.code
    except (Exception, KeyboardInterrupt) as exc:
        safe_msg = _redact_text(str(exc), root=root) or type(exc).__name__
        safe_tb = _redact_text(traceback.format_exc(), root=root)
        with contextlib.suppress(OSError):
            sys.stderr.write(safe_tb)
        cmd_raw = getattr(args, "command", None)
        dry_raw = bool(getattr(args, "dry_run", False))
        err_payload: dict[str, Any] = {
            "ok": False,
            "command": cmd_raw if isinstance(cmd_raw, str) else None,
            "dry_run": dry_raw,
            "completed_steps": [_redact_text(str(s), root=root) for s in completed_steps],
            "warnings": [_redact_text(str(w), root=root) for w in warnings],
            "exit_code": EXIT_ERROR,
            "error_type": type(exc).__name__,
            "error": safe_msg,
        }
        if cmd_raw in ("forward", "rollback"):
            err_payload["recording"] = _measure_recording_now(root)
            err_payload["failed_step"] = failed_step_ref[0] or "unhandled_error"
        try:
            rendered_unhandled = json.dumps(_redact_json(err_payload, root=root), indent=2)
        except Exception as _ser_exc:
            rendered_unhandled = json.dumps(err_payload, indent=2, default=str)
        with contextlib.suppress(OSError):
            print(rendered_unhandled)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
