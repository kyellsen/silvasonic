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
    3  Precondition failed; nothing changed.
    5  ``forward`` failed in steps 7-11 and rolled back to Stage 1 by itself.
    6  ``forward`` failed in steps 7-11 and automatic rollback failed too
       (``recording: false`` in JSON and one plain line on stderr).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import grp
import hashlib
import hmac
import importlib.util
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path
from typing import Any, NoReturn

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 3
EXIT_AUTO_ROLLED_BACK = 5
EXIT_ROLLBACK_FAILED = 6

STATE_DIR_REL = "etc/silvasonic/stage2-migration"
STATE_FILE_REL = f"{STATE_DIR_REL}/state.json"
STAGE2_DATA_ROOT = "/var/lib/silvasonic"
STAGE2_RUNTIME_PATH = "/run/silvasonic"
DEFAULT_API_HEALTH_URL = "http://127.0.0.1:8000/api/v1/health"
DEFAULT_GATEWAY_ADDRESS = ":80"
DEFAULT_GATEWAY_USER = "admin"
FREE_SPACE_MIN_EXTRA_BYTES = 1024 * 1024 * 1024  # 1 GiB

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

_INSTALL_SCRIPT = Path(__file__).resolve().with_name("install.py")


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
    spec.loader.exec_module(module)
    return module


_install = _load_install_module()

#: Process-local set of secret literals seen in this run so none can leak.
_RUNTIME_SECRETS: set[str] = set()

_HELP_EPILOG = """exit codes:
  0  ok (or already migrated / already rolled back)
  1  a step failed and nothing was rolled back (also unhandled exception)
  2  CLI usage error (JSON on stdout)
  3  precondition failed; nothing changed
  5  forward failed in steps 7-11 and rolled back to Stage 1 automatically
  6  forward failed in steps 7-11 and automatic rollback failed too
"""


class MigrateError(RuntimeError):
    """Structured migration error carrying a documented exit code and extra JSON fields."""

    def __init__(self, code: int, message: str, extra: dict[str, Any] | None = None) -> None:
        """Initialize migration error with exit code, message, and optional extra fields."""
        super().__init__(message)
        self.code = code
        self.extra: dict[str, Any] = extra or {}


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


def _register_secret(value: str) -> None:
    cleaned = value.strip()
    if len(cleaned) < 4:
        return
    if cleaned.lower() in _install._NON_SECRET_LITERAL_STOPWORDS:
        return
    _RUNTIME_SECRETS.add(cleaned)


def _collect_all_secrets(root: Path | None) -> list[str]:
    found: set[str] = set(_RUNTIME_SECRETS)
    found.update(_install._collect_env_secrets(root))
    found.update(_install._collect_credential_secrets(root))
    return sorted((s for s in found if s), key=len, reverse=True)


def _collect_cred_and_runtime_secrets(root: Path | None) -> list[str]:
    found: set[str] = set(_RUNTIME_SECRETS)
    found.update(_install._collect_credential_secrets(root))
    return sorted((s for s in found if s), key=len, reverse=True)


def _redact_text(text: str, *, root: Path | None = None) -> str:
    """Scrub every tracked secret and secret pattern from ``text``."""
    return str(_install._redact_text_with_literals(text, _collect_all_secrets(root)))


def _redact_json(obj: Any, *, root: Path | None = None) -> Any:
    """Recursively scrub secrets from a JSON-serializable structure."""
    full_literals = _collect_all_secrets(root)
    cred_literals = _collect_cred_and_runtime_secrets(root)
    path_keys = set(_install._STRUCTURED_INSTALLER_JSON_KEYS) | {
        "snapshot_path",
        "old_data",
        "old_repo",
        "leftovers",
        "state_file",
    }

    def _walk(node: Any, *, path_field: bool = False) -> Any:
        if isinstance(node, str):
            literals = cred_literals if path_field else full_literals
            return _install._redact_text_with_literals(node, literals)
        if isinstance(node, list):
            return [_walk(item, path_field=path_field) for item in node]
        if isinstance(node, tuple):
            return [_walk(item, path_field=path_field) for item in node]
        if isinstance(node, dict):
            return {k: _walk(v, path_field=path_field or (k in path_keys)) for k, v in node.items()}
        return node

    return _walk(obj)


def _assert_no_secret_in_argv(argv: list[str]) -> None:
    for arg in argv:
        for secret in _RUNTIME_SECRETS:
            if secret and secret in arg:
                raise MigrateError(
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
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        return subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MigrateError(EXIT_ERROR, f"required command not found on PATH: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MigrateError(EXIT_ERROR, f"command timed out after {timeout}s: {argv[0]}") from exc


def _run_user_session(
    user: str,
    uid: int,
    cmd: list[str],
    *,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    """Run a user-session command (``systemctl --user``, ``podman``) strictly via ``runuser``."""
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
            _register_secret(val_stripped)
            _register_secret(unwrapped)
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
    """Normalize a host path, stripping ``root`` prefix if caller passed a rooted path."""
    p = Path(raw)
    if root != Path("/"):
        with contextlib.suppress(ValueError):
            rel = p.relative_to(root)
            return "/" + rel.as_posix().lstrip("/")
        with contextlib.suppress(ValueError, OSError):
            rel = p.resolve().relative_to(root.resolve())
            return "/" + rel.as_posix().lstrip("/")
    cleaned = str(p).strip()
    if not cleaned.startswith("/"):
        raise MigrateError(EXIT_USAGE, f"expected an absolute path, got {raw!r}")
    return "/" + "/".join(part for part in cleaned.split("/") if part)


def _resolve_old_repo_dir(root: Path, old_repo: Path) -> Path:
    """Resolve ``--old-repo`` against ``root`` (accepting either host or rooted path)."""
    if root == Path("/"):
        return old_repo
    with contextlib.suppress(ValueError):
        old_repo.relative_to(root)
        return old_repo
    candidate = _install.under_root(root, old_repo)
    if candidate.exists():
        return candidate
    if old_repo.exists():
        return old_repo
    return candidate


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
) -> list[str]:
    """Return human-readable conflict descriptions for listeners on ``gateway_address``."""
    host, port = _parse_gateway_address(gateway_address)
    if shutil.which("ss") is None:
        return ["'ss' binary not found on PATH; cannot verify listening sockets"]
    proc = _run_cmd(["ss", "-tlnpH"], timeout=15.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return [f"'ss -tlnpH' failed: {detail}"]

    gateway_ports: set[int] = (
        _get_old_gateway_ports(container_user, container_uid)
        if container_user is not None and container_uid is not None
        else set()
    )
    conflicts: list[str] = []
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
        if not is_old_gateway:
            proc_desc = ",".join(proc_names) if proc_names else "unknown process"
            conflicts.append(f"{fields[3]} ({proc_desc})")
    return conflicts


def _verify_cached_model_readonly(models_cache: Path | None, asset: Any) -> bool:
    """Return True iff ``asset`` is present and hash-verified in ``models_cache`` (read-only)."""
    if models_cache is None or not models_cache.is_dir():
        return False

    direct = _install._find_cached_direct(models_cache, asset)
    if direct is not None:
        try:
            size, digest = _install._file_size_and_sha256(direct, max_bytes=asset.size_bytes)
        except (OSError, _install.InstallerError) as _exc:
            size, digest = -1, ""
        if digest == asset.sha256 and (asset.size_bytes is None or size == asset.size_bytes):
            return True

    if asset.archive_url and asset.archive_member:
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
            EXIT_ERROR, f"unreadable migration state file {state_path}: {exc}"
        ) from exc
    if not isinstance(doc, dict):
        raise MigrateError(EXIT_ERROR, f"migration state file {state_path} is not a JSON object")
    return doc


def _is_already_migrated(root: Path) -> tuple[bool, dict[str, Any] | None, str | None]:
    state = _load_state(root)
    current = _install._read_symlink_release(root, _install._CURRENT_REL)
    if (
        state is not None
        and state.get("status") == "completed"
        and current is not None
        and _install.is_stage2_release_dir(root / _install._RELEASES_REL / current)
    ):
        return True, state, current
    return False, state, current


def _is_unit_active(unit: str) -> bool:
    proc = _run_cmd(["systemctl", "is-active", unit], timeout=15.0)
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def _is_unit_enabled(unit: str) -> bool:
    proc = _run_cmd(["systemctl", "is-enabled", unit], timeout=15.0)
    return proc.returncode == 0 and proc.stdout.strip() in ("enabled", "enabled-runtime")


def _query_user_container_service(container_user: str, container_uid: int) -> dict[str, Any]:
    enabled = False
    active = False
    if shutil.which("runuser") is not None:
        with contextlib.suppress(MigrateError):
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
    return {
        "unit": "silvasonic.service",
        "user": container_user,
        "enabled": enabled,
        "active": active,
    }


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
    old_repo_dir: Path | None = None
    container_user: str | None = None
    container_uid: int | None = None
    user_version: int | None = None
    db_mode: int | None = None
    active_recorder_units: list[str] = dataclasses.field(default_factory=list)
    recorder_instances: list[str] = dataclasses.field(default_factory=list)
    missing_models: list[dict[str, str]] = dataclasses.field(default_factory=list)
    station_user_info: dict[str, Any] = dataclasses.field(default_factory=dict)
    container_service: dict[str, Any] = dataclasses.field(default_factory=dict)
    leftovers: list[str] = dataclasses.field(default_factory=list)
    rclone_available: bool = False
    gateway_address: str = DEFAULT_GATEWAY_ADDRESS
    parsed_env: dict[str, str] = dataclasses.field(default_factory=dict)
    pre_existing_target_dir: bool = False
    pre_existing_target_network_helper: bool = False
    pre_existing_credentials_dir: bool = False
    pre_existing_encryption_key: bool = False
    network_helper_enabled: bool = False
    network_helper_active: bool = False
    caddy_enabled: bool = False
    caddy_active: bool = False


def _build_forward_plan(ctx: _CheckContext, tarball: Path, gateway_address: str) -> list[str]:
    plan = [
        "1. Verify all preconditions and record Stage 1 state in state.json",
        f"2. Disable/stop user silvasonic.service and any silvasonic-* containers as "
        f"{ctx.container_user or '<container-user>'}",
        f"3. Snapshot {ctx.old_data_host or '<old-data>'}/database/silvasonic.db with VACUUM INTO",
        f"4. Move Stage 1 leftovers into /{STATE_DIR_REL}/leftovers/ ({len(ctx.leftovers)} found)",
        (
            f"5. Create system user and group '{ctx.station_user_info.get('name', 'silvasonic')}'"
            if ctx.station_user_info.get("will_create")
            else f"5. Keep existing user '{ctx.station_user_info.get('name', 'silvasonic')}'"
        ),
        f"6. Write Stage 2 credentials (/etc/silvasonic/credentials/encryption-key, "
        f"/etc/silvasonic/gateway.env for {gateway_address}, and optional fleet files)",
        f"7. Stop {len(ctx.active_recorder_units)} active Recorder unit(s) and record wall time",
        f"8. Rename {ctx.old_data_host or '<old-data>'} -> {STAGE2_DATA_ROOT} and set ownership",
        f"9. Write {STAGE2_DATA_ROOT} station.env via install.py init-env and allowlist",
        f"10. Run install.py install {tarball} --no-start-target --containers-stopped",
        "11. Start Recorder unit(s), verify new release recording, and compute recording_gap_s",
        f"12. Run install.py install {tarball} --containers-stopped to enable/start Stage 2",
        "13. Verify silvasonic.target, caddy.service, API /health, Controller first reconcile, "
        "Recorder configs, and clear pending marker",
    ]
    return plan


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
    current = _install._read_symlink_release(root, _install._CURRENT_REL)
    ctx.current_release = current
    if current is None:
        _fail("current_stage1_and_station_env", "no current release symlink under /opt/silvasonic")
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
        old_data_dir = _install.under_root(root, old_data_host)
        ctx.old_data_dir = old_data_dir
        if old_data_dir.is_symlink() or not old_data_dir.is_dir():
            _fail(
                "current_stage1_and_station_env",
                f"--old-data directory does not exist or is not a real directory: {old_data_dir}",
            )
        else:
            try:
                owner = _install.resolve_data_root_owner(root, old_data_host)
                ctx.old_data_owner = owner
            except _install.InstallerError as exc:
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

    # 3. Caddy present & >= MIN_CADDY_VERSION; nothing but old Gateway listens on target address.
    gw_addr = gateway_address_arg if gateway_address_arg is not None else DEFAULT_GATEWAY_ADDRESS
    ctx.gateway_address = gw_addr
    caddy_ok = True
    try:
        _install._check_caddy_version()
    except _install.InstallerError as exc:
        caddy_ok = False
        _fail("caddy_and_address", str(exc))

    try:
        _parse_gateway_address(gw_addr)
    except ValueError as exc:
        caddy_ok = False
        _fail("caddy_and_address", str(exc))
    else:
        conflicts = _check_listening_conflicts(
            gw_addr,
            container_user=ctx.container_user,
            container_uid=ctx.container_uid,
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

    # 5. Free space >= 2 * db_size + 1 GiB.
    db_path: Path | None = (
        ctx.old_data_dir / "database" / "silvasonic.db"
        if ctx.old_data_dir is not None and ctx.old_data_dir.is_dir()
        else None
    )
    if ctx.old_data_dir is not None and ctx.old_data_dir.is_dir():
        db_bytes = _database_total_bytes(db_path) if db_path is not None else 0
        required_bytes = 2 * db_bytes + FREE_SPACE_MIN_EXTRA_BYTES
        try:
            free_bytes = _disk_free_bytes(ctx.old_data_dir)
            if free_bytes < required_bytes:
                _fail(
                    "free_space",
                    f"insufficient free space on {ctx.old_data_dir}: "
                    f"{free_bytes} bytes free, need at least {required_bytes} "
                    f"(2 * {db_bytes} DB bytes + 1 GiB)",
                )
        except OSError as exc:
            _fail("free_space", f"cannot determine free space on {ctx.old_data_dir}: {exc}")

    # 6. <old-repo>/.env readable, valid gateway hash & encryption key, no key conflict.
    old_repo_dir = _resolve_old_repo_dir(root, old_repo)
    ctx.old_repo_dir = old_repo_dir
    env_file = old_repo_dir / ".env"
    parsed_env: dict[str, str] = {}
    env_ok = False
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
        if not gw_hash or "\n" in gw_hash or "\r" in gw_hash:
            env_issues.append("SILVASONIC_GATEWAY_PASSWORD_HASH is missing or empty in .env")
        if not _is_valid_encryption_key(enc_key):
            env_issues.append(
                "SILVASONIC_ENCRYPTION_KEY is missing or not a valid url-safe base64 32-byte key"
            )
        else:
            if enc_key_path.is_symlink():
                env_issues.append(f"refusing symlink at {enc_key_path}")
            elif enc_key_path.exists():
                if not enc_key_path.is_file():
                    env_issues.append(f"{enc_key_path} exists and is not a regular file")
                else:
                    try:
                        existing_key = enc_key_path.read_text(encoding="utf-8").strip()
                        _register_secret(existing_key)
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

    # 7. Every model in manifest present and hash-verified in <old-data>/models or --models-cache.
    if manifest is not None and ctx.old_data_dir is not None and ctx.old_data_dir.is_dir():
        raw_models = manifest.get("models")
        if raw_models:
            try:
                assets = _install._validate_manifest_models(raw_models)
                missing: list[dict[str, str]] = []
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
                    if _verify_cached_model_readonly(models_cache, asset):
                        continue
                    missing.append({"id": asset.id, "path": asset.path})
                ctx.missing_models = missing
                if missing:
                    if allow_model_download:
                        warnings.append(
                            f"{len(missing)} model(s) missing locally and will be downloaded "
                            "during install (--allow-model-download)"
                        )
                    else:
                        _fail(
                            "models_available",
                            f"{len(missing)} manifest model(s) missing or unverified in "
                            f"{ctx.old_data_dir / 'models'}"
                            + (f" and {models_cache}" if models_cache else "")
                            + " (pass --models-cache or --allow-model-download)",
                        )
            except _install.InstallerError as exc:
                _fail("models_available", str(exc))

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

    # 9. Every active silvasonic-recorder@*.service reports 'recording'.
    try:
        active_units = list(_install._list_active_recorder_units())
        ctx.active_recorder_units = active_units
        ctx.recorder_instances = [_install._instance_from_unit(u) for u in active_units]
        runtime_path = station_env.runtime_path if station_env is not None else STAGE2_RUNTIME_PATH
        now = time.time()
        bad_recorders: list[str] = []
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
        if bad_recorders:
            _fail(
                "recorders_recording",
                "active Recorder(s) not reporting fresh 'recording': " + "; ".join(bad_recorders),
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

    # 11. Reported, not failed: container user service, leftovers, rclone on PATH,
    #     plus systemd state of network-helper and caddy.
    if ctx.container_user is not None and ctx.container_uid is not None:
        ctx.container_service = _query_user_container_service(ctx.container_user, ctx.container_uid)
    else:
        ctx.container_service = {
            "unit": "silvasonic.service",
            "user": None,
            "enabled": False,
            "active": False,
        }

    ctx.leftovers = _find_leftovers(root)
    ctx.rclone_available = shutil.which("rclone") is not None
    if not ctx.rclone_available:
        warnings.append(
            "rclone binary not found on PATH; silvasonic-processor.service calls 'rclone' "
            "directly for Cloud-Sync uploads (install rclone if Cloud-Sync is used)"
        )

    with contextlib.suppress(MigrateError):
        ctx.network_helper_enabled = _is_unit_enabled("silvasonic-network-helper.service")
        ctx.network_helper_active = _is_unit_active("silvasonic-network-helper.service")
        ctx.caddy_enabled = _is_unit_enabled("caddy.service")
        ctx.caddy_active = _is_unit_active("caddy.service")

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
        "station_user": ctx.station_user_info,
        "container_service": ctx.container_service,
        "leftovers": ctx.leftovers,
        "rclone_available": ctx.rclone_available,
        "gateway_address": ctx.gateway_address,
        "plan": _build_forward_plan(ctx, args.tarball, ctx.gateway_address) if ok else [],
    }
    if not ok:
        payload["exit_code"] = EXIT_PRECONDITION
        payload["error_type"] = "PreconditionError"
        payload["error"] = f"{len(ctx.failed_preconditions)} precondition(s) failed: " + ", ".join(
            p["name"] for p in ctx.failed_preconditions
        )
        return EXIT_PRECONDITION, payload
    return EXIT_OK, payload


def cmd_forward(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Execute Stage 1 -> Stage 2 migration (M3, M5)."""
    _ = args
    raise MigrateError(EXIT_ERROR, "forward is not yet implemented")


def cmd_rollback(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Roll a Stage 2 station back to Stage 1 from state.json (M6)."""
    _ = args
    raise MigrateError(EXIT_ERROR, "rollback is not yet implemented")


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
        help="Allow missing models to be downloaded during forward.",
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
        help="Allow missing models to be downloaded during install.",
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
        "--no-auto-rollback",
        action="store_true",
        help="Do not roll back automatically if steps 7-11 fail (exit 1 instead of 5/6).",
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
    p_rb.set_defaults(func=cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint wrapped in one outermost JSON + secret-redaction boundary (M0)."""
    _RUNTIME_SECRETS.clear()
    completed_steps: list[str] = []
    warnings: list[str] = []
    args: argparse.Namespace | None = None
    root: Path | None = None
    try:
        try:
            parser = build_parser()
            args = parser.parse_args(argv)
            raw_root = getattr(args, "root", None)
            root = raw_root if isinstance(raw_root, Path) else None
            if hasattr(args, "check_timeout") and (
                not isinstance(args.check_timeout, (int, float)) or args.check_timeout <= 0
            ):
                raise MigrateError(EXIT_USAGE, "--check-timeout must be a positive number")
            args._completed_steps = completed_steps
            args._warnings = warnings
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
            rendered_err = json.dumps(_redact_json(payload, root=root), indent=2)
            print(rendered_err)
            return exc.code
    except Exception as exc:
        safe_msg = _redact_text(str(exc), root=root)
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
        try:
            rendered_unhandled = json.dumps(_redact_json(err_payload, root=root), indent=2)
        except Exception as _ser_exc:
            rendered_unhandled = json.dumps(err_payload, indent=2, default=str)
        with contextlib.suppress(OSError):
            print(rendered_unhandled)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
