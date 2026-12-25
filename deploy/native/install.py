#!/usr/bin/env python3
"""Install, roll back, inspect, uninstall, and prune Silvasonic native releases.

Runs as ``root`` on a Silvasonic station with the system Python (3.11+,
standard library only).  Every filesystem path is scoped under ``--root``
(default ``/``) and external tools (``systemctl``, ``udevadm``,
``systemd-sysusers``, ``systemd-tmpfiles``, ``runuser``) are resolved on
``PATH``; the Caddy binary is
probed at the exact path named in ``caddy.service.d/silvasonic.conf`` under ``--root``.

Exit codes (also shown in ``--help``):
    0  Success.
    1  Operational or runtime failure (also outermost JSON error boundary,
       and failed Stage 2 re-run of the current release with
       ``rolled_back: false``).
    2  CLI usage error.
    3  Precondition error (missing or root-owned data root or database,
       missing gateway.env on Stage 2, malformed station.env, caddy < 2.6.2,
       running containers without
       ``--containers-stopped``, Stage 1 install over an active Stage 2
       release, explicit rollback over a newer database without
       ``--restore-database`` or ``--keep-database``, missing ``zstd`` on
       Python <3.14, or no previous release to roll back to).
    4  Verification error (corrupted tarball, manifest/checksum/model mismatch,
       wrong architecture, or binary ``--version`` / Stage 2 venv import check
       failure).
    5  Rollback outcome: rolling Recorder restart check failed (automatic
       rollback executed when a previous release existed), post-migration
       schema remained below ``min_schema_version`` (database restored), or
       database rollback failed (code rolled back, Stage 2 services left
       stopped).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import dataclasses
import datetime as dt
import errno
import fcntl
import getpass
import grp
import hashlib
import importlib
import importlib.util
import ipaddress
import json
import math
import os
import platform
import pwd
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 3
EXIT_VERIFICATION = 4
EXIT_ROLLBACK = 5

#: Default seconds to wait after restarting one Recorder unit for its status,
#: release version, and ``/proc/<MainPID>/exe`` to match the target release.
DEFAULT_CHECK_TIMEOUT_S = 30.0

#: Minimum supported Caddy version for Stage 2 (Debian 13 ships 2.6.2; C1).
MIN_CADDY_VERSION: tuple[int, int, int] = (2, 6, 2)

#: First Caddy version supporting ``basic_auth`` (below this uses ``basicauth``; C1).
CADDY_BASIC_AUTH_MIN_VERSION: tuple[int, int, int] = (2, 8, 0)

#: Default Caddy binary path matching ``stage2/caddy/caddy.service.d/silvasonic.conf``.
DEFAULT_CADDY_BINARY: str = "/usr/bin/caddy"

#: Legacy per-RAM-class worker drop-in filename left by pre-P6b releases (ADR-0056 §2.7).
_LEGACY_RAM_DROPIN_FILENAME = "20-silvasonic-ram.conf"

#: Boot-time oneshot unit replacing ``20-silvasonic-ram.conf`` (ADR-0056 §2.7, P6b).
_MEMORY_CLASS_UNIT = "silvasonic-memory-class.service"

#: Analysis workers whose memory class is configured at boot by ``silvasonic-memory-class.service``.
_MEMORY_CLASS_WORKERS: tuple[str, ...] = (
    "silvasonic-birdnet.service",
    "silvasonic-bats.service",
)

#: Legacy worker RAM drop-in paths removed on upgrade to P6b and restored on rollback to pre-P6b.
_LEGACY_RAM_DROPIN_RELS: tuple[str, ...] = tuple(
    f"etc/systemd/system/{worker}.d/{_LEGACY_RAM_DROPIN_FILENAME}"
    for worker in _MEMORY_CLASS_WORKERS
)

#: Stage 2 venv import verification statement (S11-2 step 2, run with ``-B`` per B4).
_STAGE2_IMPORT_CHECK_STMT = (
    "import silvasonic.core, silvasonic.api, silvasonic.controller, "
    "silvasonic.processor, silvasonic.birdnet, silvasonic.bats"
)

#: Poll interval while verifying a restarted Recorder unit.
_CHECK_POLL_S = 0.1

_MAX_CONTRACT_VERSION = 1
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
_CONTRACT_SEMVER_RE = re.compile(
    r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
_CADDY_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.+~-]+)?$")
_CADDY_AUTH_DIRECTIVE_RE = re.compile(r"^([ \t]*)(?:basic_auth|basicauth)([ \t]+)")
_MODEL_PATH_SEGMENT = (
    r"(?:[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.[A-Za-z0-9_+@-][A-Za-z0-9._+@-]*"
    r"|\.\.[A-Za-z0-9._+@-]+)"
)
_MODEL_RELPATH_RE = re.compile(f"^{_MODEL_PATH_SEGMENT}(?:/{_MODEL_PATH_SEGMENT})*$")
_HTTPS_URL_RE = re.compile(r"^https://[!-~]+$")
_MODEL_CHUNK_BYTES = 1024 * 1024
_MODEL_DOWNLOAD_TIMEOUT_S = 120.0
_ALLOWED_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {
        "binary",
        "python_env",
        "web_bundle",
        "systemd_unit",
        "udev_rule",
        "tmpfiles_conf",
        "migration",
        "config",
        "contract",
        "other",
    }
)
_HOME_PREFIXES = ("/home", "/var/home", "/root", "/run/user")
_DROPIN_DIR_REL = "etc/systemd/system/silvasonic-recorder@.service.d"
_DROPIN_FILE_REL = f"{_DROPIN_DIR_REL}/10-silvasonic-station.conf"
_CREDENTIALS_DIR_REL = "etc/silvasonic/credentials"
_ENCRYPTION_KEY_REL = f"{_CREDENTIALS_DIR_REL}/encryption-key"
_JOURNALD_DIR_REL = "etc/systemd/journald.conf.d"
_INSTALL_STATE_DIR_REL = "var/lib/silvasonic-install"
_MANAGED_STATE_REL = f"{_INSTALL_STATE_DIR_REL}/managed-host-files.json"
_PRESERVED_DIR_REL = f"{_INSTALL_STATE_DIR_REL}/preserved-host-files"
_SWITCH_RECORD_REL = f"{_INSTALL_STATE_DIR_REL}/switch-in-progress.json"
_LEGACY_MANAGED_STATE_REL = "opt/silvasonic/managed-host-files.json"
_LEGACY_PRESERVED_DIR_REL = "opt/silvasonic/preserved-host-files"
_LEGACY_LAST_MIGRATION_REL = "opt/silvasonic/last-migration.json"
_MIGRATION_JOURNAL_FILENAME = "migration-journal.json"
_ROLLBACK_LOSS_SUMMARY = (
    "Recordings are indexed again from their journals; reviews, settings, and "
    "detections written since the backup remain in the set-aside file only."
)
_BOOT_ID_REL = "proc/sys/kernel/random/boot_id"
_PENDING_MARKER_KEYS: tuple[str, ...] = (
    "reloads_pending",
    "journald_reload_pending",
    "stage2_start_pending",
)
_TRANSIENT_MIGRATE_PROPERTY_KEYS: tuple[str, ...] = (
    "MemoryHigh",
    "MemoryMax",
    "CPUQuota",
    "IOWeight",
    "OOMScoreAdjust",
    "Nice",
    "NoNewPrivileges",
    "PrivateTmp",
    "ProtectSystem",
    "ProtectHome",
    "ProtectKernelTunables",
    "ProtectKernelModules",
    "ProtectKernelLogs",
    "ProtectControlGroups",
    "ProtectClock",
    "LockPersonality",
    "RestrictSUIDSGID",
    "RestrictRealtime",
    "RestrictNamespaces",
    "CapabilityBoundingSet",
    "AmbientCapabilities",
    "DevicePolicy",
    "MemoryDenyWriteExecute",
    "PrivateNetwork",
    "IPAddressDeny",
    "RestrictAddressFamilies",
    "InaccessiblePaths",
)
_DB_BACKUP_STAMP_RE = re.compile(r"\.pre-migration-(\d{8}T\d{6}Z)(?:-\d+)?$")
_DEFAULT_DATA_ROOT = "/var/lib/silvasonic"
_DEFAULT_RUNTIME_PATH = "/run/silvasonic"
_DEFAULT_STATION_USER = "silvasonic"
_DEFAULT_STATION_GROUP = "silvasonic"
_DEFAULT_STATION_UID = 450
_DEFAULT_STATION_GID = 450
_DEFAULT_GATEWAY_USER = "admin"
_FLEET_TOKEN_PREFIX = "sft_"
_BCRYPT_COST = 12
_BCRYPT_HASH_RE = re.compile(r"^\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}$")
_GATEWAY_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_STATION_ENV_REL = "etc/silvasonic/station.env"
_STATION_ID_REL = "etc/silvasonic/station-id"
_GATEWAY_ENV_REL = "etc/silvasonic/gateway.env"
_FLEET_ENV_REL = "etc/silvasonic/fleet.env"
_FLEET_TOKEN_REL = f"{_CREDENTIALS_DIR_REL}/fleet-token"
_NETWORK_HELPER_MARKER_REL = "etc/silvasonic/network-helper.enabled"
_LEGACY_NH_WANTS_DIR_REL = "etc/systemd/system/silvasonic.target.wants"
_LEGACY_NH_LINK_REL = f"{_LEGACY_NH_WANTS_DIR_REL}/silvasonic-network-helper.service"
_SYSUSERS_DIR_REL = "etc/sysusers.d"
_RELEASES_REL = "opt/silvasonic/releases"
_CURRENT_REL = "opt/silvasonic/current"
_PREVIOUS_REL = "opt/silvasonic/previous"
_LOCK_REL = "run/silvasonic-install.lock"
_RECORDER_UNIT_GLOB = "silvasonic-recorder@*.service"
_SILVASONIC_OWNED_DIRS: tuple[str, ...] = (
    "etc/silvasonic",
    "opt/silvasonic",
    "opt/silvasonic/releases",
    _DROPIN_DIR_REL,
)

#: Process-local set of freshly generated secret strings that must never be printed (B5).
_RUNTIME_SECRETS: set[str] = set()

_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # bcrypt hashes ($2a$, $2b$, $2y$)
    (re.compile(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{20,}"), "<REDACTED>"),
    # Argon2 hashes
    (re.compile(r"\$argon2(?:id|i|d)\$[^\s'\",}\]]+"), "<REDACTED>"),
    # Fleet station tokens
    (re.compile(r"\bsft_[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    # 32-byte URL-safe base64 Fernet keys (43 chars + '=')
    (re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}=(?![A-Za-z0-9_=-])"), "<REDACTED>"),
    # Bearer tokens
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1<REDACTED>"),
    # Secret KEY=VALUE assignments
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|HASH|CREDENTIAL|"
            r"API_KEY|ENCRYPTION_KEY|PRIVATE_KEY)[A-Z0-9_]*)\s*=\s*([^\s'\",}\]]+)"
        ),
        r"\1=<REDACTED>",
    ),
    # Embedded URL credentials
    (re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@"), r"\1<REDACTED>:<REDACTED>@"),
)

_MAX_ENV_SCAN_BYTES = 64 * 1024
_NON_SECRET_LITERAL_STOPWORDS: frozenset[str] = frozenset(
    {"true", "false", "null", "none", "root", "admin", "silvasonic", "caddy"}
)
_SECRET_ENV_KEY_RE = re.compile(
    r"(?i)(?:PASSWORD|PASSWD|SECRET|TOKEN|HASH|CREDENTIAL|API_KEY|"
    r"ENCRYPTION_KEY|PRIVATE_KEY|PASSPHRASE|AUTH|SALT|COOKIE|SIGNING|KEY$)"
)
_STRUCTURED_INSTALLER_JSON_KEYS: frozenset[str] = frozenset(
    {
        "encryption_key_path",
        "pruned_backups",
        "backup_path",
        "backup_timestamp",
        "set_aside_path",
        "set_aside_wal_path",
        "set_aside_shm_path",
        "path",
        "data_root",
        "runtime_path",
        "removed_host_files",
        "restored_host_files",
        "restarted_units",
        "stopped_units",
        "release_id",
        "previous_release",
        "current",
        "previous",
        "previous_current",
        "installed_releases",
        "command",
        "error_type",
        "failed_unit",
        "station_user",
        "identity_dir",
        "station_id_path",
        "fleet_env_path",
        "fleet_token_path",
        "marker_path",
        "gateway_user",
        "gateway_address",
        "fleet_url",
    }
)

_HELP_EPILOG = """exit codes:
  0  success
  1  operational or runtime failure (also outermost JSON error boundary, and failed
     Stage 2 re-run of the current release with rolled_back: false)
  2  CLI usage error
  3  precondition error (missing/root-owned data root or database, missing station.env,
     caddy < 2.6.2, running containers without --containers-stopped, Stage 1 install over
     an active Stage 2 release, explicit rollback without --restore-database/--keep-database,
     missing zstd on Python <3.14, or no previous release)
  4  verification error (corrupt tarball, manifest/checksum/model mismatch, arch mismatch,
     binary --version or Stage 2 venv import check failed)
  5  rollback outcome (rolling Recorder restart check failed, post-migration schema
     below min_schema_version, or database rollback failed with Stage 2 stopped)
"""


class InstallerError(RuntimeError):
    """Structured installer error carrying a documented process exit code."""

    def __init__(self, code: int, message: str, extra: dict[str, Any] | None = None) -> None:
        """Create an installer error with process exit code and optional JSON fields."""
        super().__init__(message)
        self.code = code
        self.extra: dict[str, Any] = extra or {}


class ManagedHostStateError(InstallerError):
    """Raised when ``managed-host-files.json`` is unreadable, corrupt, or invalid (C5)."""

    def __init__(self, path: Path, detail: str) -> None:
        """Create a named managed-host-state error carrying the offending file path."""
        self.path = path
        self.detail = detail
        super().__init__(
            EXIT_ERROR,
            f"corrupt managed host state file {path}: {detail}",
            extra={"managed_state_path": str(path)},
        )


def _collect_credential_secrets(
    root: Path | None,
    *,
    identity_dir: Path | None = None,
) -> list[str]:
    """Collect high-confidence secrets (runtime keys and ``credentials/*`` files) (B5)."""
    found: set[str] = {s for s in _RUNTIME_SECRETS if s}
    cred_dirs: list[Path] = []
    if root is not None:
        cred_dirs.append(root / _CREDENTIALS_DIR_REL)
    if identity_dir is not None:
        cred_dirs.append(identity_dir / "credentials")
    for cred_dir in cred_dirs:
        if cred_dir.is_dir() and not cred_dir.is_symlink():
            try:
                cred_entries = sorted(cred_dir.iterdir())
            except OSError:
                cred_entries = []
            for entry in cred_entries:
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    if entry.stat().st_size > _MAX_ENV_SCAN_BYTES:
                        continue
                    raw = entry.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if len(raw) >= 4:
                    found.add(raw)
                for raw_line in raw.splitlines():
                    stripped = raw_line.strip()
                    if len(stripped) >= 4:
                        found.add(stripped)
    return sorted(found, key=len, reverse=True)


def _collect_env_secrets(
    root: Path | None,
    *,
    identity_dir: Path | None = None,
) -> list[str]:
    """Collect secret strings and env lines from env/credential files (B5)."""
    found: set[str] = set(_collect_credential_secrets(root, identity_dir=identity_dir))
    etc_dirs: list[Path] = []
    if root is not None:
        etc_dirs.append(root / "etc" / "silvasonic")
    if identity_dir is not None:
        etc_dirs.append(identity_dir)
    for etc_dir in etc_dirs:
        if etc_dir.is_dir() and not etc_dir.is_symlink():
            try:
                entries = sorted(etc_dir.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                if not entry.name.endswith(".env") or entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    if entry.stat().st_size > _MAX_ENV_SCAN_BYTES:
                        continue
                    raw = entry.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                is_station_env = entry.name == "station.env"
                for raw_line in raw.splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    key = line.split("=", 1)[0].strip() if "=" in line else ""
                    if is_station_env and key in {
                        "SILVASONIC_DATA_ROOT",
                        "SILVASONIC_RUNTIME_PATH",
                    }:
                        continue
                    found.add(line)
                    if "=" in line:
                        val = line.split("=", 1)[1].strip().strip("'\"")
                        if len(val) < 4 or val.lower() in _NON_SECRET_LITERAL_STOPWORDS:
                            continue
                        is_secret_key = bool(_SECRET_ENV_KEY_RE.search(key))
                        # Redact bare values ONLY for secret-bearing keys, never non-secret
                        # usernames or labels like SILVASONIC_GATEWAY_USER=silva (RV2 L1, B5).
                        if not is_secret_key:
                            continue
                        found.add(val)

    return sorted(found, key=len, reverse=True)


def _redact_text_with_literals(text: str, literals: list[str]) -> str:
    result = text
    for literal in literals:
        if literal in result:
            result = result.replace(literal, "<REDACTED>")
    for pattern, repl in _SECRET_REDACTION_PATTERNS:
        result = pattern.sub(repl, result)
    return result


def _redact_secrets(
    text: str,
    *,
    root: Path | None = None,
    identity_dir: Path | None = None,
) -> str:
    """Scrub env lines, hashes, keys, and tokens from ``text`` before output (B5)."""
    return _redact_text_with_literals(text, _collect_env_secrets(root, identity_dir=identity_dir))


def _redact_json(
    obj: Any,
    *,
    root: Path | None = None,
    identity_dir: Path | None = None,
) -> Any:
    """Recursively scrub secrets from JSON output without mangling structured paths (B5, L2)."""
    full_literals = _collect_env_secrets(root, identity_dir=identity_dir)
    cred_literals = _collect_credential_secrets(root, identity_dir=identity_dir)

    def _walk(node: Any, *, path_field: bool = False) -> Any:
        if isinstance(node, str):
            literals = cred_literals if path_field else full_literals
            return _redact_text_with_literals(node, literals)
        if isinstance(node, list):
            return [_walk(item, path_field=path_field) for item in node]
        if isinstance(node, tuple):
            return [_walk(item, path_field=path_field) for item in node]
        if isinstance(node, dict):
            return {
                k: _walk(v, path_field=path_field or (k in _STRUCTURED_INSTALLER_JSON_KEYS))
                for k, v in node.items()
            }
        return node

    return _walk(obj)


def is_stage2_manifest(manifest: dict[str, Any]) -> bool:
    """Return True iff ``manifest`` represents a Stage 2 release (Rule D-A).

    A release is Stage 2 if and only if its manifest lists at least one artifact
    of kind ``python_env``.
    """
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        return False
    return any(isinstance(entry, dict) and entry.get("kind") == "python_env" for entry in artifacts)


def is_stage2_release_dir(release_dir: Path) -> bool:
    """Return True iff ``release_dir / 'manifest.json'`` describes a Stage 2 release."""
    manifest_file = release_dir / "manifest.json"
    if not manifest_file.is_file():
        return False
    try:
        doc = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return False
    return isinstance(doc, dict) and is_stage2_manifest(doc)


def parse_caddy_version(output: str) -> tuple[int, int, int]:
    """Parse ``caddy version`` output into ``(major, minor, patch)`` (B2, C1).

    Accepts outputs such as ``'v2.6.2'``, ``'2.6.2-13+deb13u1'``,
    ``'2.6.2+dfsg1-1 h1:...'``, ``'v2.8.0'``, or ``'2.10.0 h1:...'``.

    Raises:
        ValueError: If ``output`` is empty or does not begin with a valid version.
    """
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        token = line.split()[0]
        match = _CADDY_VERSION_RE.match(token)
        if match is None:
            raise ValueError(f"cannot parse caddy version from {line!r}")
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    raise ValueError(f"cannot parse caddy version from {output!r}")


def caddy_auth_directive(version: tuple[int, int, int]) -> str:
    """Return the Caddy basic-auth directive spelling understood by ``version`` (C1)."""
    return "basic_auth" if version >= CADDY_BASIC_AUTH_MIN_VERSION else "basicauth"


def _render_caddyfile(raw_bytes: bytes, caddy_version: tuple[int, int, int] | None) -> bytes:
    """Render ``Caddyfile`` with the auth directive spelling for ``caddy_version`` (C1)."""
    if caddy_version is None:
        return raw_bytes
    directive = caddy_auth_directive(caddy_version)
    text = raw_bytes.decode("utf-8")
    rendered_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("#"):
            rendered_lines.append(line)
        else:
            rendered_lines.append(_CADDY_AUTH_DIRECTIVE_RE.sub(rf"\1{directive}\2", line, count=1))
    return "".join(rendered_lines).encode("utf-8")


def _validate_absolute_exec_path(raw_path: str, *, source: str) -> str:
    """Validate that an ``ExecStart=`` binary path is absolute and contains no ``..``."""
    if not raw_path.startswith("/") or "\x00" in raw_path:
        raise InstallerError(
            EXIT_VERIFICATION, f"invalid ExecStart binary path {raw_path!r} in {source}"
        )
    parts = [part for part in raw_path.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise InstallerError(
            EXIT_VERIFICATION, f"unsafe ExecStart binary path {raw_path!r} in {source}"
        )
    return "/" + "/".join(parts)


def _parse_dropin_execstart_updates(dropin_text: str) -> list[str | None]:
    """Return ordered ``ExecStart=`` values (``None`` for reset lines) from ``[Service]``."""
    in_service = False
    updates: list[str | None] = []
    for raw_line in dropin_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_service = stripped == "[Service]"
            continue
        if not in_service or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip() != "ExecStart":
            continue
        val = value.strip()
        updates.append(val or None)
    return updates


def _extract_execstart_binary(last_exec: str, *, source: str) -> str:
    """Extract and validate the executable path from one non-empty ``ExecStart=`` value."""
    try:
        tokens = shlex.split(last_exec)
    except ValueError as exc:
        raise InstallerError(EXIT_VERIFICATION, f"malformed ExecStart= in {source}: {exc}") from exc
    if not tokens:
        raise InstallerError(EXIT_VERIFICATION, f"empty ExecStart= command in {source}")
    binary = tokens[0].lstrip("-@+!:")
    return _validate_absolute_exec_path(binary, source=source)


def _caddy_binary_from_dropin(dropin_text: str, *, source: str = "caddy drop-in") -> str:
    """Extract the binary path from the last non-empty ``ExecStart=`` in a Caddy drop-in (C2)."""
    last_exec: str | None = None
    for val in _parse_dropin_execstart_updates(dropin_text):
        last_exec = val
    if last_exec is None:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"missing non-empty ExecStart= in {source}; cannot determine Caddy binary path",
        )
    return _extract_execstart_binary(last_exec, source=source)


def _collect_host_caddy_dropins(root: Path) -> dict[str, tuple[str, str]]:
    """Collect host ``caddy.service.d/*.conf`` drop-ins in systemd precedence order (R2 L3)."""
    merged: dict[str, tuple[str, str]] = {}
    for rel_dir in (
        "usr/lib/systemd/system/caddy.service.d",
        "run/systemd/system/caddy.service.d",
        "etc/systemd/system/caddy.service.d",
    ):
        d = root / rel_dir
        if not d.exists() or d.is_symlink() or not d.is_dir():
            continue
        for entry in sorted(d.iterdir(), key=lambda p: p.name):
            if entry.suffix != ".conf":
                continue
            if entry.is_symlink():
                try:
                    target = os.readlink(entry)
                except OSError as exc:
                    raise InstallerError(
                        EXIT_PRECONDITION, f"unreadable symlink Caddy drop-in {entry}: {exc}"
                    ) from exc
                if target == "/dev/null":
                    merged.pop(entry.name, None)
                    continue
                raise InstallerError(EXIT_PRECONDITION, f"refusing symlink Caddy drop-in: {entry}")
            if not entry.is_file():
                continue
            try:
                text = entry.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise InstallerError(
                    EXIT_PRECONDITION, f"unreadable Caddy drop-in {entry}: {exc}"
                ) from exc
            merged[entry.name] = (str(entry), text)
    return merged


def _resolve_caddy_binary_from_dropins(dropins_by_name: dict[str, tuple[str, str]]) -> str:
    """Merge ``caddy.service.d/*.conf`` sorted by filename and return the final binary (C2/L3)."""
    last_exec: str | None = None
    last_source = "caddy drop-in"
    saw_exec = False
    for name in sorted(dropins_by_name):
        source, text = dropins_by_name[name]
        for val in _parse_dropin_execstart_updates(text):
            saw_exec = True
            last_exec = val
            last_source = source
    if not saw_exec:
        return DEFAULT_CADDY_BINARY
    if last_exec is None:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"missing non-empty ExecStart= in {last_source}; cannot determine Caddy binary path",
        )
    return _extract_execstart_binary(last_exec, source=last_source)


def _resolve_caddy_binary_path_from_mapping(
    files: dict[str, bytes], *, root: Path | None = None
) -> str:
    """Return the effective Caddy binary path merging host and release drop-ins by name (C2)."""
    dropins: dict[str, tuple[str, str]] = (
        _collect_host_caddy_dropins(root) if root is not None else {}
    )
    for prefix in (
        "deploy/native/caddy/caddy.service.d/",
        "deploy/native/stage2/caddy/caddy.service.d/",
    ):
        for rel in sorted(files):
            if rel.startswith(prefix) and rel.endswith(".conf"):
                name = rel[len(prefix) :]
                if "/" not in name:
                    dropins[name] = (rel, files[rel].decode("utf-8", errors="replace"))
    return _resolve_caddy_binary_from_dropins(dropins)


def _resolve_caddy_binary_path_from_release(release_dir: Path, *, root: Path | None = None) -> str:
    """Return the effective Caddy binary path merging host and unpacked release drop-ins (C2)."""
    dropins: dict[str, tuple[str, str]] = (
        _collect_host_caddy_dropins(root) if root is not None else {}
    )
    for rel_dir in (
        "deploy/native/caddy/caddy.service.d",
        "deploy/native/stage2/caddy/caddy.service.d",
    ):
        d = release_dir / rel_dir
        if d.is_dir():
            for path in sorted(d.iterdir(), key=lambda p: p.name):
                if path.is_file() and path.suffix == ".conf":
                    dropins[path.name] = (
                        str(path),
                        path.read_text(encoding="utf-8", errors="replace"),
                    )
    return _resolve_caddy_binary_from_dropins(dropins)


def _check_caddy_version(
    root: Path,
    caddy_exec_path: str = DEFAULT_CADDY_BINARY,
) -> tuple[tuple[int, int, int], str]:
    """Verify the drop-in Caddy binary exists under ``root`` and is >= 2.6.2 (C1/C2)."""
    validated_exec = _validate_absolute_exec_path(caddy_exec_path, source="caddy drop-in")
    caddy_path = under_root(root, validated_exec)
    min_str = ".".join(str(x) for x in MIN_CADDY_VERSION)
    if not caddy_path.is_file() or not os.access(caddy_path, os.X_OK):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"caddy binary not found at {caddy_path} (unit ExecStart={validated_exec}); "
            f"Stage 2 requires Caddy >= {min_str}",
        )
    proc = _run_tool([str(caddy_path), "version"], check=False, timeout=10.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise InstallerError(
            EXIT_PRECONDITION,
            f"caddy version check failed for {caddy_path}: {detail}",
        )
    try:
        parsed = parse_caddy_version(proc.stdout)
    except ValueError as exc:
        first_line = next((ln.strip() for ln in proc.stdout.splitlines() if ln.strip()), "")
        raise InstallerError(
            EXIT_PRECONDITION,
            f"unrecognized caddy version output from {caddy_path}: {first_line!r}",
        ) from exc
    if parsed < MIN_CADDY_VERSION:
        found_str = ".".join(str(x) for x in parsed)
        raise InstallerError(
            EXIT_PRECONDITION,
            f"caddy version {found_str} at {caddy_path} is older than required minimum {min_str}",
        )
    return parsed, proc.stdout.strip()


def _is_systemd_unit_active(unit: str) -> bool:
    """Return True iff ``systemctl is-active <unit>`` reports ``active``."""
    proc = _run_tool(["systemctl", "is-active", unit], check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def _check_no_running_containers(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo | None,
    *,
    current_before: str | None,
    containers_stopped: bool,
) -> None:
    """Refuse Stage 2 install if container API/Controller still runs or isn't attested stopped (B2).

    Performs zero Podman calls as root:
    - When ``--containers-stopped`` is passed (for example by ``migrate_station.py`` right after
      ``podman stop``), trusts the caller's attestation even if a residual ``status.json`` from
      the recently stopped container remains on disk (``heartbeat.py`` does not delete it on stop).
    - Otherwise:
      1. Inspects ``<runtime_path>/{api,controller}/status.json`` and
         ``/run/user/<owner.uid>/silvasonic/{api,controller}/status.json`` under ``root``:
         a fresh (``<= max(3 * interval_s, 60 s)``) status file with ``health.live`` not False
         while the corresponding native systemd unit is inactive causes refusal.
      2. When transitioning from a non-Stage-2 station (existing Stage 1 ``current`` or
         pre-existing ``silvasonic.db``), requires explicit ``--containers-stopped``.
    """
    if containers_stopped:
        return

    cur_is_stage2 = current_before is not None and (
        is_stage2_release_dir(root / _RELEASES_REL / current_before)
        or "etc/systemd/system/silvasonic.target" in _load_managed_host_files(root)
    )
    native_runtime = under_root(root, env.runtime_path)
    podman_runtime = (
        under_root(root, f"/run/user/{owner.uid}/silvasonic") if owner is not None else None
    )
    # On Stage 2 -> Stage 2 upgrades, env.runtime_path belongs to the native units (which may
    # be crash-looping/restarting with a fresh status.json during an upgrade to fix them, L4).
    if cur_is_stage2:
        runtime_dirs = (
            [podman_runtime]
            if podman_runtime is not None and podman_runtime != native_runtime
            else []
        )
    else:
        runtime_dirs = [native_runtime]
        if podman_runtime is not None:
            runtime_dirs.append(podman_runtime)
    now = time.time()
    seen_dirs: set[Path] = set()
    for base in runtime_dirs:
        if base in seen_dirs:
            continue
        seen_dirs.add(base)
        for svc in ("api", "controller"):
            status_path = base / svc / "status.json"
            doc, _, _ = read_and_validate_status(status_path)
            if doc is None:
                continue
            interval_raw = doc.get("interval_s")
            interval_s = float(interval_raw) if isinstance(interval_raw, (int, float)) else 10.0
            max_age_s = max(3.0 * interval_s, 60.0)
            age_s = now - float(doc["timestamp"])
            health = doc.get("health")
            is_live = not (isinstance(health, dict) and health.get("live") is False)
            if (
                age_s <= max_age_s
                and is_live
                and not _is_systemd_unit_active(f"silvasonic-{svc}.service")
            ):
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"container {svc} appears to be running (fresh {status_path} while "
                    f"silvasonic-{svc}.service is inactive); stop the container stack "
                    "and re-run with --containers-stopped",
                )

    existing_stage1 = current_before is not None and not cur_is_stage2
    existing_db = (under_root(root, env.data_root) / "database" / "silvasonic.db").is_file()
    if not cur_is_stage2 and (existing_stage1 or existing_db):
        raise InstallerError(
            EXIT_PRECONDITION,
            "existing non-Stage-2 station detected; stop the container stack (api and "
            "controller) and re-run with --containers-stopped",
        )


def _check_not_stage1_over_stage2(
    root: Path,
    *,
    is_stage2: bool,
    current_before: str | None,
) -> None:
    """Refuse installing a Stage 1 release over an active Stage 2 ``current`` release (B1).

    A Stage 1 ``install`` must never touch Stage 2 host files or Caddy, nor leave Stage 2
    services running without unit files on a migrated database. Use ``rollback`` to return
    cleanly to a previous Stage 1 release or ``uninstall`` first.
    """
    if is_stage2 or current_before is None:
        return
    if is_stage2_release_dir(root / _RELEASES_REL / current_before):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"refusing to install Stage 1 release over active Stage 2 release "
            f"{current_before}; use 'rollback' to return to a previous Stage 1 release "
            f"(stopping Stage 2 services without restoring the database) or run 'uninstall' first",
        )


def _ensure_dir_mode(target: Path, *, mode: int = 0o755, root: Path | None = None) -> None:
    """Create missing directories with explicit ``mode``, unaffected by restrictive root umask.

    Existing non-Silvasonic system directories (such as ``/etc`` or ``/opt``) are left
    untouched; Silvasonic-owned directories under ``root`` are repaired to ``mode`` if
    an earlier run created them with restrictive permissions.
    """
    missing: list[Path] = []
    cur = target
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(missing):
        with contextlib.suppress(FileExistsError):
            os.mkdir(d, mode)
        if not d.is_symlink():
            os.chmod(d, mode)

    if root is not None:
        owned_paths = {(root / rel) for rel in _SILVASONIC_OWNED_DIRS}
        check: Path | None = target
        while check is not None:
            if (
                check in owned_paths
                and check.is_dir()
                and not check.is_symlink()
                and (check.stat().st_mode & 0o777) != mode
            ):
                os.chmod(check, mode)
            if check == root or check.parent == check:
                break
            check = check.parent


@contextlib.contextmanager
def _acquire_install_lock(root: Path) -> Iterator[Path]:
    """Hold one exclusive non-blocking lock outside the data root for the whole run."""
    lock_path = root / _LOCK_REL
    _ensure_dir_mode(lock_path.parent, mode=0o755, root=root)
    if lock_path.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink installer lock: {lock_path}")
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise InstallerError(
            EXIT_PRECONDITION, f"cannot open installer lock file {lock_path}: {exc}"
        ) from exc

    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise InstallerError(
                EXIT_PRECONDITION, f"installer lock path is not a regular file: {lock_path}"
            )
        if os.geteuid() == 0:
            if st.st_uid != 0:
                os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError as exc:
            holder = "unknown"
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 64).decode("utf-8", "replace").strip()
                if raw:
                    holder = raw
            except OSError:
                pass
            raise InstallerError(
                EXIT_PRECONDITION,
                f"another installer process holds {lock_path} (pid {holder})",
                extra={"lock_file": str(lock_path), "holder_pid": holder},
            ) from exc

        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        yield lock_path
    finally:
        if locked:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.fsync(fd)
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


@dataclasses.dataclass(frozen=True)
class OwnerInfo:
    """Resolved owner of the station data root."""

    uid: int
    gid: int
    user: str
    group: str


@dataclasses.dataclass(frozen=True)
class StationEnv:
    """Install-time environment parsed from ``/etc/silvasonic/station.env``."""

    data_root: str
    runtime_path: str


def under_root(root: Path, host_path: str | Path) -> Path:
    """Map an absolute host POSIX path into ``root``."""
    raw = str(host_path)
    if root == Path("/"):
        return Path(raw)
    return root / raw.lstrip("/")


def _validate_abs_env_path(label: str, value: str) -> str:
    """Validate an environment path written to ``station.env``."""
    cleaned = value.strip()
    if not cleaned.startswith("/") or any(
        ch in cleaned for ch in ("\n", "\r", "\t", " ", "'", '"')
    ):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"{label} must be a clean absolute POSIX path without whitespace, got {value!r}",
        )
    normalized = "/" + "/".join(part for part in cleaned.split("/") if part)
    return normalized


def resolve_data_root_owner(root: Path, data_root: str) -> OwnerInfo:
    """Inspect ``data_root`` under ``root`` and refuse if missing or owned by ``root``."""
    target = under_root(root, data_root)
    if not target.exists() or not target.is_dir():
        raise InstallerError(
            EXIT_PRECONDITION,
            f"data root does not exist or is not a directory: {target}",
        )
    st = os.stat(target)
    if st.st_uid == 0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"data root {target} is owned by root (uid 0); refusing to use root as station user",
        )
    try:
        user_name = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user_name = str(st.st_uid)
    if user_name == "root":
        raise InstallerError(
            EXIT_PRECONDITION,
            f"data root {target} resolves to user 'root'; refusing",
        )
    try:
        group_name = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group_name = str(st.st_gid)
    return OwnerInfo(uid=st.st_uid, gid=st.st_gid, user=user_name, group=group_name)


def read_station_env(root: Path) -> StationEnv:
    """Read and validate optional ``<root>/etc/silvasonic/station.env`` (ADR-0056 §2.6).

    An absent file or a file omitting ``SILVASONIC_DATA_ROOT`` /
    ``SILVASONIC_RUNTIME_PATH`` (for example one holding only operator keys)
    uses the ADR-0042 defaults (``/var/lib/silvasonic`` and ``/run/silvasonic``).
    Present path keys are validated strictly.
    """
    env_path = root / _STATION_ENV_REL
    if not env_path.exists() and not env_path.is_symlink():
        return StationEnv(data_root=_DEFAULT_DATA_ROOT, runtime_path=_DEFAULT_RUNTIME_PATH)
    if env_path.is_symlink() or not env_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION,
            f"station environment path is not a regular file: {env_path}",
        )
    try:
        raw_text = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot read station environment file {env_path}: {exc}",
        ) from exc
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise InstallerError(EXIT_PRECONDITION, f"malformed line {lineno} in {env_path}")
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()

    data_root = (
        _validate_abs_env_path("SILVASONIC_DATA_ROOT", parsed["SILVASONIC_DATA_ROOT"])
        if "SILVASONIC_DATA_ROOT" in parsed
        else _DEFAULT_DATA_ROOT
    )
    runtime_path = (
        _validate_abs_env_path("SILVASONIC_RUNTIME_PATH", parsed["SILVASONIC_RUNTIME_PATH"])
        if "SILVASONIC_RUNTIME_PATH" in parsed
        else _DEFAULT_RUNTIME_PATH
    )
    return StationEnv(data_root=data_root, runtime_path=runtime_path)


def _check_gateway_env(root: Path) -> None:
    """Verify ``<root>/etc/silvasonic/gateway.env`` exists with a password hash (ADR-0056 §2.6).

    Called during Stage 2 ``install`` preflight before any host mutation so an
    empty root lacking Gateway credentials fails in one clear refusal leaving
    zero bytes written.
    """
    gw_path = root / _GATEWAY_ENV_REL
    if not gw_path.exists() and not gw_path.is_symlink():
        raise InstallerError(
            EXIT_PRECONDITION,
            f"missing Gateway login file {gw_path} (required for Stage 2): "
            "run `install.py set-gateway-login` before installing",
        )
    if gw_path.is_symlink() or not gw_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION,
            f"Gateway login path is not a regular file: {gw_path}",
        )
    try:
        raw_text = gw_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot read Gateway login file {gw_path}: {exc}",
        ) from exc
    found_hash = False
    for lineno, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise InstallerError(EXIT_PRECONDITION, f"malformed line {lineno} in {gw_path}")
        key, value = line.split("=", 1)
        if key.strip() == "SILVASONIC_GATEWAY_PASSWORD_HASH":
            cleaned = value.strip().strip("'\"")
            if cleaned:
                found_hash = True
    if not found_hash:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"Gateway login file {gw_path} is missing a non-empty SILVASONIC_GATEWAY_PASSWORD_HASH",
        )


def _is_safe_relpath(rel_path: str) -> bool:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return False
    return all(part not in ("", ".", "..") for part in rel_path.split("/"))


#: Streaming chunk size (bytes) for zstd/tar verification, extraction, and file hashing (L5).
_TAR_STREAM_CHUNK_BYTES = 1024 * 1024

#: Upper bound on in-memory buffering for ``manifest.json`` and ``deploy/native/`` host files.
_MAX_RETAINED_HOST_FILE_BYTES = 4 * 1024 * 1024


def _file_size_and_sha256(path: Path, *, max_bytes: int | None = None) -> tuple[int, str]:
    """Return ``(size_bytes, sha256_hex)`` for ``path`` using bounded non-blocking reads."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"not a regular file: {path}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"file {path} size {st.st_size} exceeds manifest size_bytes {max_bytes}",
            )
    except BaseException:
        os.close(fd)
        raise
    hasher = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as fh:
        while True:
            read_len = _TAR_STREAM_CHUNK_BYTES
            if max_bytes is not None:
                remaining = (max_bytes + 1) - total
                if remaining <= 0:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"file {path} exceeded manifest size_bytes {max_bytes}",
                    )
                read_len = min(read_len, remaining)
            chunk = fh.read(read_len)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"file {path} exceeded manifest size_bytes {max_bytes}",
                )
            hasher.update(chunk)
    return total, hasher.hexdigest()


def _should_retain_tarball_member(rel_path: str) -> bool:
    """Return True if a tarball member is small metadata/host-config needed before unpack."""
    return rel_path == "manifest.json" or rel_path.startswith("deploy/native/")


def _decompress_zstd(data: bytes) -> bytes:
    """Decompress a Zstandard frame using Python 3.14 stdlib or the ``zstd`` CLI."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None
    if stdlib_zstd is not None:
        try:
            out: bytes = stdlib_zstd.decompress(data)
            return out
        except Exception as exc:
            raise InstallerError(EXIT_VERIFICATION, f"corrupted zstd tarball: {exc}") from exc

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise InstallerError(
            EXIT_PRECONDITION,
            "zstd is required to unpack .tar.zst on Python <3.14; "
            "install it with: sudo apt-get install -y zstd",
        )
    proc = subprocess.run([zstd_bin, "-dc"], input=data, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise InstallerError(EXIT_VERIFICATION, f"corrupted zstd tarball: {err}")
    return proc.stdout


@contextlib.contextmanager
def _open_zstd_tar_stream(tarball_path: Path) -> Iterator[tarfile.TarFile]:
    """Stream-open a ``.tar.zst`` archive using Python 3.14 stdlib or ``zstd -dc`` (L5)."""
    try:
        stdlib_zstd = importlib.import_module("compression.zstd")
    except ImportError:
        stdlib_zstd = None

    if stdlib_zstd is not None:
        zstd_error_cls = getattr(stdlib_zstd, "ZstdError", None)
        try:
            with stdlib_zstd.open(tarball_path, "rb") as zfh:
                with tarfile.open(fileobj=zfh, mode="r|") as tf:
                    yield tf
                # Drain any trailing tar padding / zstd frame checksum bytes.
                while zfh.read(_TAR_STREAM_CHUNK_BYTES):
                    pass
        except Exception as exc:
            if isinstance(exc, InstallerError):
                raise
            if zstd_error_cls is not None and isinstance(exc, zstd_error_cls):
                raise InstallerError(EXIT_VERIFICATION, f"corrupted zstd tarball: {exc}") from exc
            if isinstance(exc, (tarfile.TarError, EOFError)):
                raise InstallerError(EXIT_VERIFICATION, f"corrupted tar archive: {exc}") from exc
            if isinstance(exc, OSError):
                raise InstallerError(
                    EXIT_VERIFICATION, f"cannot read tarball {tarball_path}: {exc}"
                ) from exc
            raise
        return

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise InstallerError(
            EXIT_PRECONDITION,
            "zstd is required to unpack .tar.zst on Python <3.14; "
            "install it with: sudo apt-get install -y zstd",
        )
    try:
        proc = subprocess.Popen(
            [zstd_bin, "-dc", str(tarball_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise InstallerError(
            EXIT_VERIFICATION, f"cannot launch zstd for {tarball_path}: {exc}"
        ) from exc

    try:
        if proc.stdout is None:
            raise InstallerError(EXIT_VERIFICATION, "zstd stdout pipe unavailable")
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                yield tf
            while proc.stdout.read(_TAR_STREAM_CHUNK_BYTES):
                pass
        except (tarfile.TarError, EOFError) as exc:
            with contextlib.suppress(OSError):
                proc.stdout.close()
            stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
            if proc.stderr is not None:
                with contextlib.suppress(OSError):
                    proc.stderr.close()
            rc = proc.wait()
            if rc != 0:
                err = stderr_bytes.decode("utf-8", "replace").strip()
                raise InstallerError(EXIT_VERIFICATION, f"corrupted zstd tarball: {err}") from exc
            raise InstallerError(EXIT_VERIFICATION, f"corrupted tar archive: {exc}") from exc

        with contextlib.suppress(OSError):
            proc.stdout.close()
        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            err = stderr_bytes.decode("utf-8", "replace").strip()
            raise InstallerError(EXIT_VERIFICATION, f"corrupted zstd tarball: {err}")
    finally:
        if proc.stdout is not None:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                proc.stderr.close()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError):
                    proc.wait(timeout=5)


def _read_and_verify_tarball(
    tarball_path: Path,
) -> tuple[dict[str, Any], dict[str, bytes], str]:
    """Stream ``tarball_path``, verify ``manifest.json`` and every file checksum in O(1) RAM.

    Returns ``(manifest, host_files, release_id)`` where ``host_files`` retains only
    ``manifest.json`` and ``deploy/native/**`` bytes needed for conflict checks and
    ``--dry-run`` previews; all other members are hashed in streaming chunks without
    buffering the full archive in RAM (L5).
    """
    if not tarball_path.is_file():
        raise InstallerError(EXIT_VERIFICATION, f"tarball not found: {tarball_path}")

    member_digests: dict[str, tuple[int, str]] = {}
    host_files: dict[str, bytes] = {}
    with _open_zstd_tar_stream(tarball_path) as tf:
        for member in tf:
            if member.isdir():
                continue
            if not member.isfile():
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"tarball contains unsafe non-regular member: {member.name!r}",
                )
            if not _is_safe_relpath(member.name):
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"tarball contains unsafe member path: {member.name!r}",
                )
            if member.name in member_digests:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"tarball contains duplicate member: {member.name!r}",
                )
            fh = tf.extractfile(member)
            if fh is None:
                raise InstallerError(EXIT_VERIFICATION, f"cannot read member {member.name!r}")
            retain = _should_retain_tarball_member(member.name)
            chunks: list[bytes] = []
            hasher = hashlib.sha256()
            total_size = 0
            while True:
                chunk = fh.read(_TAR_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total_size += len(chunk)
                hasher.update(chunk)
                if retain:
                    if total_size > _MAX_RETAINED_HOST_FILE_BYTES:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"tarball host/metadata member exceeds size limit: {member.name!r}",
                        )
                    chunks.append(chunk)
            member_digests[member.name] = (total_size, hasher.hexdigest())
            if retain:
                host_files[member.name] = b"".join(chunks)

    if "manifest.json" not in host_files:
        raise InstallerError(EXIT_VERIFICATION, "manifest.json is missing from tarball")
    try:
        manifest = json.loads(host_files["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallerError(EXIT_VERIFICATION, f"invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise InstallerError(EXIT_VERIFICATION, "manifest.json must be a JSON object")

    cv = manifest.get("contract_version", 1)
    if not isinstance(cv, int) or isinstance(cv, bool) or cv < 1:
        raise InstallerError(EXIT_VERIFICATION, f"invalid manifest contract_version: {cv!r}")
    if cv > _MAX_CONTRACT_VERSION:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"unsupported release-manifest contract_version {cv} "
            f"(max supported: {_MAX_CONTRACT_VERSION})",
        )

    version = manifest.get("version")
    commit = manifest.get("commit")
    built_at = manifest.get("built_at")
    target_arch = manifest.get("target_arch")
    contracts = manifest.get("contracts")
    artifacts = manifest.get("artifacts")

    if not isinstance(version, str) or not _SEMVER_RE.match(version):
        raise InstallerError(EXIT_VERIFICATION, f"invalid manifest version: {version!r}")
    if not isinstance(commit, str) or not _COMMIT_RE.match(commit):
        raise InstallerError(EXIT_VERIFICATION, f"invalid manifest commit: {commit!r}")
    if not isinstance(built_at, str) or not built_at.strip():
        raise InstallerError(EXIT_VERIFICATION, f"invalid manifest built_at: {built_at!r}")
    try:
        parsed_built_at = dt.datetime.fromisoformat(built_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InstallerError(
            EXIT_VERIFICATION, f"invalid manifest built_at timestamp: {built_at!r}"
        ) from exc
    if parsed_built_at.tzinfo is None:
        raise InstallerError(
            EXIT_VERIFICATION, f"manifest built_at must include timezone offset: {built_at!r}"
        )
    if target_arch not in ("aarch64", "x86_64"):
        raise InstallerError(EXIT_VERIFICATION, f"unsupported target_arch: {target_arch!r}")
    if "target_os" in manifest:
        target_os = manifest["target_os"]
        if not isinstance(target_os, str) or not target_os.strip():
            raise InstallerError(EXIT_VERIFICATION, f"invalid manifest target_os: {target_os!r}")

    host_machine = platform.machine().lower()
    if host_machine in ("aarch64", "x86_64") and target_arch != host_machine:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"release target_arch {target_arch!r} does not match host {host_machine!r}",
        )

    if not isinstance(contracts, dict) or not contracts:
        raise InstallerError(EXIT_VERIFICATION, "manifest contracts must be a non-empty object")
    for cname, cver in contracts.items():
        if (
            not isinstance(cname, str)
            or not cname.strip()
            or not isinstance(cver, str)
            or not _CONTRACT_SEMVER_RE.match(cver)
        ):
            raise InstallerError(
                EXIT_VERIFICATION, f"invalid manifest contract entry {cname!r}: {cver!r}"
            )

    if not isinstance(artifacts, list) or not artifacts:
        raise InstallerError(EXIT_VERIFICATION, "manifest artifacts must be a non-empty list")

    listed: set[str] = set()
    for entry in artifacts:
        if not isinstance(entry, dict):
            raise InstallerError(EXIT_VERIFICATION, "manifest artifact entry must be an object")
        rel = entry.get("path")
        kind = entry.get("kind")
        size = entry.get("size_bytes")
        sha = entry.get("sha256")
        executable = entry.get("executable", False)
        if not isinstance(rel, str) or not _is_safe_relpath(rel):
            raise InstallerError(EXIT_VERIFICATION, f"unsafe artifact path in manifest: {rel!r}")
        if not isinstance(kind, str) or kind not in _ALLOWED_ARTIFACT_KINDS:
            raise InstallerError(
                EXIT_VERIFICATION, f"unsupported artifact kind for {rel}: {kind!r}"
            )
        if not isinstance(executable, bool):
            raise InstallerError(
                EXIT_VERIFICATION,
                f"invalid artifact executable flag for {rel}: {executable!r}",
            )
        if rel in listed:
            raise InstallerError(EXIT_VERIFICATION, f"duplicate artifact path in manifest: {rel!r}")
        listed.add(rel)
        if rel not in member_digests:
            raise InstallerError(EXIT_VERIFICATION, f"manifest artifact missing in tarball: {rel}")
        actual_size, actual_sha = member_digests[rel]
        if not isinstance(size, int) or isinstance(size, bool) or actual_size != size:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"size mismatch for {rel}: manifest={size}, actual={actual_size}",
            )
        if not isinstance(sha, str) or not _SHA256_RE.match(sha):
            raise InstallerError(EXIT_VERIFICATION, f"invalid sha256 for {rel}: {sha!r}")
        if actual_sha != sha:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"sha256 mismatch for {rel}: manifest={sha}, actual={actual_sha}",
            )

    extra = sorted(set(member_digests) - listed - {"manifest.json"})
    if extra:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"unlisted file(s) in tarball: {', '.join(extra)}",
        )
    if "bin/silvasonic-recorder" not in listed:
        raise InstallerError(
            EXIT_VERIFICATION,
            "required binary 'bin/silvasonic-recorder' is missing from release manifest",
        )
    if "min_schema_version" in manifest and manifest["min_schema_version"] is not None:
        msv = manifest["min_schema_version"]
        if not isinstance(msv, int) or isinstance(msv, bool) or msv < 1:
            raise InstallerError(EXIT_VERIFICATION, f"invalid manifest min_schema_version: {msv!r}")
    if "models" in manifest and manifest["models"] is not None:
        _validate_manifest_models(manifest["models"])
    if is_stage2_manifest(manifest) and "venv/bin/python" not in listed:
        raise InstallerError(
            EXIT_VERIFICATION,
            "Stage 2 release manifest is missing required 'venv/bin/python'",
        )

    release_id = f"{version}+{commit[:8]}"
    return manifest, host_files, release_id


def _release_dir_matches_manifest(release_dir: Path, manifest: dict[str, Any]) -> bool:
    """Return True if ``release_dir`` already holds the exact verified release files."""
    manifest_file = release_dir / "manifest.json"
    if not manifest_file.is_file():
        return False
    try:
        installed = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as _exc:
        return False
    if installed != manifest:
        return False
    for entry in manifest.get("artifacts", []):
        target = release_dir / entry["path"]
        if not target.is_file():
            return False
        try:
            actual_size, actual_sha = _file_size_and_sha256(target)
        except OSError as _exc:
            return False
        if actual_size != entry["size_bytes"]:
            return False
        if actual_sha != entry["sha256"]:
            return False
    return True


_DATA_ROOT_MKDIR_HELPER = """
import errno, json, os, stat, sys

def _main():
    req = json.loads(sys.stdin.read())
    data_root = req["data_root"]
    rel_parts = req["rel_parts"]
    dir_mode = int(req.get("mode", 0o755))

    st_root = os.lstat(data_root)
    if stat.S_ISLNK(st_root.st_mode):
        raise RuntimeError(f"refusing symlink data root: {data_root}")
    cur_fd = os.open(data_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    traversed = []
    try:
        for part in rel_parts:
            if not part or part in (".", "..") or "/" in part or "\\x00" in part:
                raise ValueError(f"invalid path component {part!r}")
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                )
            except FileNotFoundError:
                try:
                    os.mkdir(part, dir_mode, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                    )
                except OSError as exc2:
                    try:
                        st2 = os.lstat(part, dir_fd=cur_fd)
                        if stat.S_ISLNK(st2.st_mode):
                            raise RuntimeError(
                                f"refusing symlink component '{joined}' below data root"
                            ) from exc2
                    except OSError:
                        pass
                    raise RuntimeError(
                        f"refusing non-directory component '{joined}' below data root: {exc2}"
                    ) from exc2
                os.fchmod(next_fd, dir_mode)
            except OSError as exc:
                try:
                    st = os.lstat(part, dir_fd=cur_fd)
                    if stat.S_ISLNK(st.st_mode):
                        raise RuntimeError(
                            f"refusing symlink component '{joined}' below data root"
                        ) from exc
                except OSError:
                    pass
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise RuntimeError(
                        f"refusing non-directory or symlink component '{joined}' below data root"
                    ) from exc
                raise RuntimeError(f"cannot open '{joined}' below data root: {exc}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
            traversed.append(part)
    finally:
        os.close(cur_fd)
    print(json.dumps({"ok": True}))

try:
    _main()
except (OSError, RuntimeError, ValueError) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""


_MINIMAL_USER_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _minimal_user_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an explicit minimal environment for station-user tools via ``runuser`` (F10)."""
    env: dict[str, str] = {
        "PATH": _MINIMAL_USER_PATH,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra:
        env.update(extra)
    return env


def _pgrp_alive(pgid: int) -> bool:
    """Return True if any process still exists in process group ``pgid``."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False
    return True


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate and reap the entire process group of ``proc`` before reporting timeout (F10)."""
    pgid = proc.pid
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        proc.poll()
        if proc.poll() is not None and not _pgrp_alive(pgid):
            break
        time.sleep(0.02)
    if proc.poll() is None or _pgrp_alive(pgid):
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            proc.kill()
        kill_deadline = time.monotonic() + 0.5
        while time.monotonic() < kill_deadline:
            proc.poll()
            if proc.poll() is not None and not _pgrp_alive(pgid):
                break
            time.sleep(0.02)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=2.0)
    if proc.stdout is not None:
        with contextlib.suppress(OSError):
            proc.stdout.close()
    if proc.stderr is not None:
        with contextlib.suppress(OSError):
            proc.stderr.close()


def _run_tool(
    cmd: list[str],
    *,
    check: bool = True,
    input_text: str | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an external command resolved via ``PATH`` in its own process group (F10)."""
    exe = shutil.which(cmd[0])
    if exe is None:
        raise InstallerError(EXIT_ERROR, f"required command not found on PATH: {cmd[0]}")
    if cmd[0] in ("runuser", "systemd-run"):
        env = _minimal_user_env(env_extra)
    else:
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
    full_cmd = [exe, *cmd[1:]]
    proc = subprocess.Popen(
        full_cmd,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _terminate_process_group(proc)
        raise InstallerError(
            EXIT_ERROR, f"command {' '.join(cmd)} timed out after {timeout}s"
        ) from exc
    except BaseException:
        _terminate_process_group(proc)
        raise
    completed = subprocess.CompletedProcess(
        args=full_cmd,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )
    if check and completed.returncode != 0:
        detail = (
            completed.stderr.strip() or completed.stdout.strip() or f"exit code {proc.returncode}"
        )
        raise InstallerError(EXIT_ERROR, f"command {' '.join(cmd)} failed: {detail}")
    return completed


def _ensure_data_root_dir_as_owner(
    data_root_dir: Path,
    rel_parts: list[str],
    owner: OwnerInfo,
    *,
    mode: int = 0o755,
) -> None:
    """Ensure ``data_root_dir / rel_parts`` exists strictly as ``owner`` (never as root)."""
    try:
        st_root = os.lstat(data_root_dir)
    except OSError as exc:
        raise InstallerError(EXIT_ERROR, f"cannot stat data root {data_root_dir}: {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode):
        raise InstallerError(EXIT_ERROR, f"refusing symlink data root: {data_root_dir}")
    if not stat.S_ISDIR(st_root.st_mode):
        raise InstallerError(EXIT_ERROR, f"data root is not a directory: {data_root_dir}")
    if st_root.st_uid == 0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"refusing to create directory below root-owned data root {data_root_dir}",
        )

    euid = os.geteuid()
    if euid != st_root.st_uid:
        payload = json.dumps(
            {"data_root": str(data_root_dir), "rel_parts": rel_parts, "mode": mode}
        )
        env_extra = {
            "XDG_RUNTIME_DIR": f"/run/user/{owner.uid}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{owner.uid}/bus",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = _run_tool(
            [
                "runuser",
                "-u",
                owner.user,
                "--",
                sys.executable,
                "-I",
                "-B",
                "-c",
                _DATA_ROOT_MKDIR_HELPER,
            ],
            check=False,
            input_text=payload,
            env_extra=env_extra,
            timeout=15.0,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise InstallerError(
                EXIT_ERROR,
                f"failed to ensure {'/'.join(rel_parts)} below {data_root_dir} as {owner.user}: "
                f"{detail}",
            )
        return

    if euid == 0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"refusing to create directory below {data_root_dir} as root",
        )

    cur_fd = os.open(data_root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    traversed: list[str] = []
    try:
        for part in rel_parts:
            if not part or part in (".", "..") or "/" in part or "\x00" in part:
                raise InstallerError(EXIT_ERROR, f"invalid path component {part!r}")
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, mode, dir_fd=cur_fd)
                try:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                    )
                except OSError as exc2:
                    try:
                        st2 = os.lstat(part, dir_fd=cur_fd)
                        if stat.S_ISLNK(st2.st_mode):
                            raise InstallerError(
                                EXIT_ERROR,
                                f"refusing symlink component '{joined}' below data root",
                            ) from exc2
                    except OSError:
                        pass
                    raise InstallerError(
                        EXIT_ERROR,
                        f"refusing non-directory component '{joined}' below data root: {exc2}",
                    ) from exc2
                os.fchmod(next_fd, mode)
            except OSError as exc:
                try:
                    st = os.lstat(part, dir_fd=cur_fd)
                    if stat.S_ISLNK(st.st_mode):
                        raise InstallerError(
                            EXIT_ERROR,
                            f"refusing symlink component '{joined}' below data root",
                        ) from exc
                except OSError:
                    pass
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise InstallerError(
                        EXIT_ERROR,
                        f"refusing non-directory or symlink component '{joined}' below data root",
                    ) from exc
                raise InstallerError(
                    EXIT_ERROR, f"cannot open '{joined}' below data root: {exc}"
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            traversed.append(part)
    finally:
        os.close(cur_fd)


def _fsync_fd(fd: int) -> None:
    """Flush file descriptor ``fd`` to durable storage."""
    os.fsync(fd)


def _fsync_dir(dir_path: Path) -> None:
    """Fsync directory ``dir_path`` so renames, links, and unlinks inside it are durable."""
    fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _fsync_fd(fd)
    finally:
        os.close(fd)


def _fsync_dir_tree(tree_root: Path) -> None:
    """Fsync every directory under ``tree_root`` bottom-up, ending with ``tree_root`` itself."""
    for dirpath, _dirnames, _filenames in os.walk(tree_root, topdown=False):
        _fsync_dir(Path(dirpath))


def _fsync_release_tree(tree_root: Path) -> None:
    """Fsync every regular file and directory in ``tree_root`` bottom-up (R1 / L4)."""
    for dirpath, _dirnames, filenames in os.walk(tree_root, topdown=False):
        dp = Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            fd = os.open(fp, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                _fsync_fd(fd)
            finally:
                os.close(fd)
        _fsync_dir(dp)


def _atomic_write_bytes(
    dest: Path,
    content: bytes,
    *,
    mode: int,
    uid: int | None = None,
    gid: int | None = None,
    root: Path | None = None,
) -> bool:
    """Write ``content`` to ``dest`` atomically if changed; return True if modified."""
    _ensure_dir_mode(dest.parent, mode=0o755, root=root)
    if dest.is_file() and not dest.is_symlink():
        try:
            if dest.read_bytes() == content and (dest.stat().st_mode & 0o777) == mode:
                return False
        except OSError as _exc:
            pass
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
    try:
        with tmp.open("wb") as fh:
            fh.write(content)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            if os.geteuid() == 0 and uid is not None and gid is not None:
                os.fchown(fh.fileno(), uid, gid)
            _fsync_fd(fh.fileno())
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
    finally:
        if tmp.exists():
            tmp.unlink()
    return True


def _atomic_symlink(link_path: Path, target: str, *, root: Path | None = None) -> bool:
    """Point ``link_path`` atomically at relative ``target``; return True if changed."""
    _ensure_dir_mode(link_path.parent, mode=0o755, root=root)
    if link_path.is_symlink() and os.readlink(link_path) == target:
        return False
    tmp = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    try:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        os.symlink(target, tmp)
        os.replace(tmp, link_path)
        _fsync_dir(link_path.parent)
    finally:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
    return True


def _read_symlink_release(root: Path, rel_link: str) -> str | None:
    """Return the release directory basename referenced by ``<root>/<rel_link>``, or None."""
    link_path = root / rel_link
    if not link_path.is_symlink():
        return None
    target = os.readlink(link_path)
    return Path(target).name


_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


def _atomic_exchange_dirs(dir_a: Path, dir_b: Path) -> None:
    """Atomically exchange two existing directories via Linux ``renameat2(RENAME_EXCHANGE)``."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = libc.renameat2
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    rc = renameat2(
        _AT_FDCWD,
        os.fsencode(dir_a),
        _AT_FDCWD,
        os.fsencode(dir_b),
        _RENAME_EXCHANGE,
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dir_a), None, str(dir_b))


def _check_installed_release_conflict(
    root: Path,
    release_id: str,
    manifest: dict[str, Any],
    incoming_manifest_bytes: bytes,
) -> None:
    """Refuse if ``release_id`` is already installed with a different manifest (O-5).

    If the installed release directory has a missing or torn/unparseable
    ``manifest.json`` (so the tree does not verify against its manifest), allow
    the caller to repair it atomically from the verified tarball (F1 / R2).
    """
    release_dir = root / _RELEASES_REL / release_id
    if not release_dir.exists():
        return
    incoming_sha = hashlib.sha256(incoming_manifest_bytes).hexdigest()
    mf_file = release_dir / "manifest.json"
    if not mf_file.is_file():
        return
    try:
        installed_bytes = mf_file.read_bytes()
        installed_sha = hashlib.sha256(installed_bytes).hexdigest()
        installed_doc = json.loads(installed_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return
    if not isinstance(installed_doc, dict):
        return
    if installed_doc != manifest or installed_sha != incoming_sha:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"release {release_id} is already installed with a different manifest "
            f"(installed_manifest_sha256={installed_sha}, "
            f"incoming_manifest_sha256={incoming_sha}); refusing to overwrite",
        )


def _unpack_release(
    root: Path,
    release_id: str,
    manifest: dict[str, Any],
    files: dict[str, bytes],
    *,
    tarball_path: Path | None = None,
    owner: OwnerInfo | None = None,
) -> Path:
    """Unpack verified release files into ``<root>/opt/silvasonic/releases/<release_id>/``."""
    _check_installed_release_conflict(root, release_id, manifest, files["manifest.json"])
    releases_root = root / _RELEASES_REL
    _ensure_dir_mode(releases_root, mode=0o755, root=root)
    final_dir = releases_root / release_id
    if _release_dir_matches_manifest(final_dir, manifest):
        _fsync_release_tree(final_dir)
        _fsync_dir(releases_root)
        return final_dir

    expected_artifacts: dict[str, tuple[int, str, bool]] = {
        entry["path"]: (
            entry["size_bytes"],
            entry["sha256"],
            bool(entry.get("executable", False)),
        )
        for entry in manifest["artifacts"]
    }
    exec_paths = {path for path, (_, _, is_exec) in expected_artifacts.items() if is_exec}
    expected_manifest_bytes = files["manifest.json"]
    expected_manifest_sha = hashlib.sha256(expected_manifest_bytes).hexdigest()

    stage_dir = releases_root / f".staging-{release_id}-{os.getpid()}"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)

    try:
        is_root = os.geteuid() == 0
        stage_dir.mkdir(mode=0o755)
        if tarball_path is not None:
            extracted: set[str] = set()
            with _open_zstd_tar_stream(tarball_path) as tf:
                for member in tf:
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"tarball contains unsafe non-regular member: {member.name!r}",
                        )
                    if not _is_safe_relpath(member.name):
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"tarball contains unsafe member path: {member.name!r}",
                        )
                    if member.name in extracted:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"tarball contains duplicate member: {member.name!r}",
                        )
                    if member.name == "manifest.json":
                        exp_size = len(expected_manifest_bytes)
                        exp_sha = expected_manifest_sha
                        is_exec = False
                    elif member.name in expected_artifacts:
                        exp_size, exp_sha, is_exec = expected_artifacts[member.name]
                    else:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"unlisted file(s) in tarball: {member.name}",
                        )
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise InstallerError(
                            EXIT_VERIFICATION, f"cannot read member {member.name!r}"
                        )
                    dest = stage_dir / member.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    hasher = hashlib.sha256()
                    written = 0
                    mode = 0o755 if is_exec else 0o644
                    with dest.open("wb") as out_fh:
                        while True:
                            chunk = fh.read(_TAR_STREAM_CHUNK_BYTES)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > exp_size:
                                raise InstallerError(
                                    EXIT_VERIFICATION,
                                    f"tarball changed during unpack: size mismatch for "
                                    f"{member.name} (expected {exp_size})",
                                )
                            hasher.update(chunk)
                            out_fh.write(chunk)
                        actual_sha = hasher.hexdigest()
                        if written != exp_size or actual_sha != exp_sha:
                            raise InstallerError(
                                EXIT_VERIFICATION,
                                f"tarball changed during unpack: checksum/size mismatch for "
                                f"{member.name}",
                            )
                        out_fh.flush()
                        os.fchmod(out_fh.fileno(), mode)
                        if is_root:
                            os.fchown(out_fh.fileno(), 0, 0)
                        _fsync_fd(out_fh.fileno())
                    extracted.add(member.name)
            expected_all = set(expected_artifacts) | {"manifest.json"}
            missing = sorted(expected_all - extracted)
            if missing:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"tarball changed during unpack; missing: {', '.join(missing)}",
                )
        else:
            for rel_path in sorted(files):
                dest = stage_dir / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                mode = 0o755 if rel_path in exec_paths else 0o644
                with dest.open("wb") as out_fh:
                    out_fh.write(files[rel_path])
                    out_fh.flush()
                    os.fchmod(out_fh.fileno(), mode)
                    if is_root:
                        os.fchown(out_fh.fileno(), 0, 0)
                    _fsync_fd(out_fh.fileno())

        # Ensure root ownership and non-group/world writability on every directory, then fsync
        # every directory bottom-up so the entire staged tree is durable before renaming.
        for dirpath, _dirnames, _filenames in os.walk(stage_dir):
            dp = Path(dirpath)
            os.chmod(dp, 0o755)
            if is_root:
                os.chown(dp, 0, 0)
        _fsync_dir_tree(stage_dir)

        if not _release_dir_matches_manifest(stage_dir, manifest):
            raise InstallerError(
                EXIT_VERIFICATION,
                f"staged release directory failed manifest verification before swap: {stage_dir}",
            )

        if final_dir.exists():
            if owner is not None:
                _verify_unpacked_binary_version(stage_dir, release_id, owner)
            # Atomically exchange the verified, synced staging tree with the torn target so
            # ``current`` / ``previous`` never dangle or observe an unverified tree (F1 / R2).
            _atomic_exchange_dirs(stage_dir, final_dir)
            _fsync_dir(final_dir)
            _fsync_dir(releases_root)
            shutil.rmtree(stage_dir)
            _fsync_dir(releases_root)
        else:
            os.replace(stage_dir, final_dir)
            _fsync_dir(final_dir)
            _fsync_dir(releases_root)
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir)

    return final_dir


def _verify_unpacked_binary_version(release_dir: Path, release_id: str, owner: OwnerInfo) -> str:
    """Run ``bin/silvasonic-recorder --version`` as ``owner.user`` and require ``release_id``."""
    binary = release_dir / "bin" / "silvasonic-recorder"
    if not binary.is_file():
        raise InstallerError(EXIT_VERIFICATION, f"release binary missing at {binary}")
    proc = _run_tool(
        ["runuser", "-u", owner.user, "--", str(binary), "--version"],
        check=False,
        timeout=30.0,
    )
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise InstallerError(
            EXIT_VERIFICATION,
            f"unpacked binary failed --version as {owner.user}: {detail}",
        )
    first_line = stdout.splitlines()[0] if stdout else ""
    tokens = first_line.split()
    if release_id not in tokens:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"unpacked binary reported {first_line!r}, expected release {release_id!r}",
        )
    return stdout


def _verify_unpacked_venv_imports(release_dir: Path, owner: OwnerInfo) -> None:
    """Verify Stage 2 station packages import cleanly with ``-I -B`` as ``owner.user`` (B4, F10)."""
    venv_python = release_dir / "venv" / "bin" / "python"
    if not venv_python.is_file():
        raise InstallerError(EXIT_VERIFICATION, f"release venv python missing at {venv_python}")
    proc = _run_tool(
        [
            "runuser",
            "-u",
            owner.user,
            "--",
            str(venv_python),
            "-I",
            "-B",
            "-c",
            _STAGE2_IMPORT_CHECK_STMT,
        ],
        check=False,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
        timeout=60.0,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise InstallerError(
            EXIT_VERIFICATION,
            f"unpacked venv failed import check as {owner.user}: {detail}",
        )


@dataclasses.dataclass(frozen=True)
class _ModelAsset:
    """Validated ``release-manifest`` v1.1.0 ``ModelAsset`` entry."""

    id: str
    path: str
    source_url: str
    sha256: str
    license: str
    size_bytes: int | None = None
    archive_url: str | None = None
    archive_sha256: str | None = None
    archive_member: str | None = None


def _validate_model_relpath(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not (1 <= len(raw) <= 512) or not _MODEL_RELPATH_RE.match(raw):
        raise InstallerError(EXIT_VERIFICATION, f"unsafe or invalid model {label}: {raw!r}")
    return raw


def _validate_model_https_url(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not _HTTPS_URL_RE.match(raw):
        raise InstallerError(EXIT_VERIFICATION, f"invalid HTTPS model {label}: {raw!r}")
    return raw


def _validate_model_sha256(raw: object, *, label: str) -> str:
    if not isinstance(raw, str) or not _SHA256_RE.match(raw):
        raise InstallerError(EXIT_VERIFICATION, f"invalid SHA-256 model {label}: {raw!r}")
    return raw


def _parse_model_asset(entry: object) -> _ModelAsset:
    """Validate one manifest ``models[]`` dict against ``release-manifest`` v1.1.0."""
    if not isinstance(entry, dict):
        raise InstallerError(
            EXIT_VERIFICATION,
            f"manifest model entry must be a JSON object, got {type(entry).__name__}",
        )
    asset_id = entry.get("id")
    if not isinstance(asset_id, str) or not (1 <= len(asset_id) <= 128):
        raise InstallerError(EXIT_VERIFICATION, f"invalid model asset id: {asset_id!r}")

    rel_path = _validate_model_relpath(entry.get("path"), label=f"{asset_id}.path")
    source_url = _validate_model_https_url(entry.get("source_url"), label=f"{asset_id}.source_url")
    sha256 = _validate_model_sha256(entry.get("sha256"), label=f"{asset_id}.sha256")

    license_id = entry.get("license")
    if not isinstance(license_id, str) or not license_id.strip():
        raise InstallerError(
            EXIT_VERIFICATION, f"invalid model asset license for {asset_id}: {license_id!r}"
        )

    raw_size = entry.get("size_bytes")
    size_bytes: int | None
    if raw_size is None:
        size_bytes = None
    elif isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 1:
        size_bytes = raw_size
    else:
        raise InstallerError(
            EXIT_VERIFICATION, f"invalid model asset size_bytes for {asset_id}: {raw_size!r}"
        )

    raw_archive_url = entry.get("archive_url")
    raw_archive_sha = entry.get("archive_sha256")
    raw_archive_member = entry.get("archive_member")

    archive_url = (
        None
        if raw_archive_url is None
        else _validate_model_https_url(raw_archive_url, label=f"{asset_id}.archive_url")
    )
    archive_sha256 = (
        None
        if raw_archive_sha is None
        else _validate_model_sha256(raw_archive_sha, label=f"{asset_id}.archive_sha256")
    )
    archive_member = (
        None
        if raw_archive_member is None
        else _validate_model_relpath(raw_archive_member, label=f"{asset_id}.archive_member")
    )

    if (archive_url is None) != (archive_member is None):
        raise InstallerError(
            EXIT_VERIFICATION,
            f"model asset {asset_id!r}: archive_url and archive_member must be set together",
        )
    if archive_sha256 is not None and archive_url is None:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"model asset {asset_id!r}: archive_sha256 requires archive_url and archive_member",
        )

    return _ModelAsset(
        id=asset_id,
        path=rel_path,
        source_url=source_url,
        sha256=sha256,
        license=license_id,
        size_bytes=size_bytes,
        archive_url=archive_url,
        archive_sha256=archive_sha256,
        archive_member=archive_member,
    )


def _validate_manifest_models(raw_models: object) -> list[_ModelAsset]:
    """Validate the full ``manifest['models']`` list and reject duplicate ids or paths."""
    if not isinstance(raw_models, list):
        raise InstallerError(EXIT_VERIFICATION, "manifest models field must be a list")
    assets: list[_ModelAsset] = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for item in raw_models:
        asset = _parse_model_asset(item)
        if asset.id in seen_ids:
            raise InstallerError(
                EXIT_VERIFICATION, f"duplicate model asset id in manifest: {asset.id!r}"
            )
        if asset.path in seen_paths:
            raise InstallerError(
                EXIT_VERIFICATION, f"duplicate model asset path in manifest: {asset.path!r}"
            )
        seen_ids.add(asset.id)
        seen_paths.add(asset.path)
        assets.append(asset)
    return assets


def _open_dir_chain_nofollow(base_dir: Path, rel_parts: list[str]) -> int:
    """Open ``base_dir / rel_parts`` strictly without following any symlink component."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        cur_fd = os.open(base_dir, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise InstallerError(
            EXIT_VERIFICATION, f"cannot safely open directory {base_dir}: {exc}"
        ) from exc

    traversed: list[str] = []
    try:
        for part in rel_parts:
            if not part or part in (".", "..") or "/" in part or "\x00" in part:
                raise InstallerError(EXIT_VERIFICATION, f"invalid path component {part!r}")
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(part, flags, dir_fd=cur_fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"refusing symlink or non-directory component '{joined}' below {base_dir}",
                    ) from exc
                raise InstallerError(
                    EXIT_VERIFICATION, f"cannot open '{joined}' below {base_dir}: {exc}"
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            traversed.append(part)
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _check_existing_model(data_root_dir: Path, asset: _ModelAsset) -> bool:
    """Return True iff ``<data_root>/models/<asset.path>`` is a verified regular file."""
    parts = asset.path.split("/")
    parent_parts, filename = parts[:-1], parts[-1]
    try:
        dir_fd = _open_dir_chain_nofollow(data_root_dir, ["models", *parent_parts])
    except FileNotFoundError:
        return False

    try:
        try:
            fd = os.open(
                filename,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=dir_fd,
            )
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise InstallerError(
                    EXIT_VERIFICATION, f"refusing symlink at model target {asset.path!r}"
                ) from exc
            raise InstallerError(
                EXIT_VERIFICATION, f"cannot read model target {asset.path!r}: {exc}"
            ) from exc

        try:
            st = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            raise InstallerError(
                EXIT_VERIFICATION, f"cannot stat model target {asset.path!r}: {exc}"
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise InstallerError(
                EXIT_VERIFICATION, f"model target {asset.path!r} is not a regular file"
            )

        with os.fdopen(fd, "rb") as handle:
            if asset.size_bytes is not None and st.st_size != asset.size_bytes:
                return False
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = handle.read(_MODEL_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
            if asset.size_bytes is not None and total != asset.size_bytes:
                return False
            return digest.hexdigest() == asset.sha256
    finally:
        os.close(dir_fd)


def _archive_filename(archive_url: str) -> str:
    parsed = urllib.parse.urlparse(archive_url)
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        raise InstallerError(
            EXIT_VERIFICATION, f"cannot determine archive filename from {archive_url!r}"
        )
    name = parts[-2] if parts[-1] == "content" and len(parts) >= 2 else parts[-1]
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise InstallerError(
            EXIT_VERIFICATION, f"unsafe archive filename {name!r} from {archive_url!r}"
        )
    return name


def _is_regular_non_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def _find_cached_direct(cache_dir: Path | None, asset: _ModelAsset) -> Path | None:
    if cache_dir is None:
        return None
    for candidate in (cache_dir / asset.path, cache_dir / Path(asset.path).name):
        if _is_regular_non_symlink(candidate):
            return candidate
    return None


def _find_cached_archive(cache_dir: Path | None, archive_name: str) -> Path | None:
    if cache_dir is None:
        return None
    for candidate in (cache_dir / archive_name, cache_dir / "archives" / archive_name):
        if _is_regular_non_symlink(candidate):
            return candidate
    return None


def _download_https_to_file(
    url: str,
    out_fh: Any,
    *,
    timeout_s: float,
    max_bytes: int | None = None,
) -> tuple[int, str]:
    _validate_model_https_url(url, label="download URL")
    request = urllib.request.Request(url, headers={"User-Agent": "silvasonic-installer/2.0"})
    digest = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            headers = getattr(response, "headers", None)
            if max_bytes is not None and headers is not None:
                cl_raw = headers.get("Content-Length")
                if cl_raw is not None:
                    try:
                        declared = int(str(cl_raw).strip())
                    except ValueError:
                        declared = None
                    if declared is not None and declared > max_bytes:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"declared Content-Length {declared} exceeds manifest size_bytes "
                            f"{max_bytes} for {url}",
                        )
            while True:
                read_len = _MODEL_CHUNK_BYTES
                if max_bytes is not None:
                    remaining = (max_bytes + 1) - total
                    if remaining <= 0:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"download for {url} exceeded manifest size_bytes {max_bytes}",
                        )
                    read_len = min(read_len, remaining)
                chunk = response.read(read_len)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"download for {url} exceeded manifest size_bytes {max_bytes}",
                    )
                out_fh.write(chunk)
                digest.update(chunk)
    except InstallerError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise InstallerError(EXIT_ERROR, f"model download failed for {url}: {exc}") from exc
    return total, digest.hexdigest()


def _copy_file_to_fh(src: Path, out_fh: Any, *, max_bytes: int | None = None) -> tuple[int, str]:
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise InstallerError(EXIT_VERIFICATION, f"cannot open cached model {src}: {exc}") from exc
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise InstallerError(EXIT_VERIFICATION, f"cannot stat cached model {src}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise InstallerError(EXIT_VERIFICATION, f"cached model {src} is not a regular file")
    if max_bytes is not None and st.st_size > max_bytes:
        os.close(fd)
        raise InstallerError(
            EXIT_VERIFICATION,
            f"cached model {src} size {st.st_size} exceeds manifest size_bytes {max_bytes}",
        )
    digest = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as in_fh:
        while True:
            read_len = _MODEL_CHUNK_BYTES
            if max_bytes is not None:
                remaining = (max_bytes + 1) - total
                if remaining <= 0:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"cached model {src} exceeded manifest size_bytes {max_bytes}",
                    )
                read_len = min(read_len, remaining)
            chunk = in_fh.read(read_len)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"cached model {src} exceeded manifest size_bytes {max_bytes}",
                )
            out_fh.write(chunk)
            digest.update(chunk)
    return total, digest.hexdigest()


def _stream_fh_sha256(fh: Any) -> str:
    """Compute SHA-256 hex digest of an already-open seekable binary file from offset 0."""
    fh.seek(0)
    digest = hashlib.sha256()
    while True:
        chunk = fh.read(_MODEL_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
    fh.seek(0)
    return digest.hexdigest()


class _ModelsArchiveStaging:
    """Root-private, fd-pinned archive staging area under ``<data_root>/models/`` (H1).

    Never ``chown``s the staging directory to the station user; opens ``models/`` and the
    ``0700`` staging directory with ``O_DIRECTORY | O_NOFOLLOW``, creates archive files via
    ``dir_fd`` with ``O_CREAT | O_EXCL | O_NOFOLLOW`` (``0600``), and passes verified open
    file descriptors straight to ``zipfile.ZipFile`` so no path re-open TOCTOU exists.
    """

    def __init__(self, data_root_dir: Path, owner: OwnerInfo) -> None:
        self._data_root_dir = data_root_dir
        self._owner = owner
        self._models_dir = data_root_dir / "models"
        self._models_dir_fd: int | None = None
        self._staging_name: str | None = None
        self._staging_dir_fd: int | None = None
        self._staging_dev_ino: tuple[int, int] | None = None
        self._created_files: list[str] = []
        self._open_handles: list[Any] = []

    def track_handle(self, fh: Any) -> None:
        self._open_handles.append(fh)

    def _ensure_ready(self) -> tuple[int, Path]:
        if self._staging_dir_fd is not None and self._staging_name is not None:
            return self._staging_dir_fd, self._models_dir / self._staging_name
        _ensure_data_root_dir_as_owner(self._data_root_dir, ["models"], self._owner, mode=0o755)
        models_fd = _open_dir_chain_nofollow(self._data_root_dir, ["models"])
        staging_name: str | None = None
        sfd: int | None = None
        try:
            for _ in range(64):
                cand = f".staging-archives-{os.getpid()}-{secrets.token_hex(8)}"
                try:
                    os.mkdir(cand, 0o700, dir_fd=models_fd)
                    staging_name = cand
                    break
                except FileExistsError:
                    continue
                except OSError as exc:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"cannot create model archive staging dir below {self._models_dir}: {exc}",
                    ) from exc
            if staging_name is None:
                raise InstallerError(
                    EXIT_ERROR,
                    f"cannot allocate unique archive staging directory below {self._models_dir}",
                )
            try:
                sfd = os.open(
                    staging_name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=models_fd,
                )
            except OSError as exc:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"refusing unsafe model archive staging dir {staging_name!r}: {exc}",
                ) from exc
            st = os.fstat(sfd)
            if not stat.S_ISDIR(st.st_mode):
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"model archive staging path {staging_name!r} is not a directory",
                )
            os.fchmod(sfd, 0o700)
            st = os.fstat(sfd)
            if (st.st_mode & 0o777) != 0o700:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"model archive staging dir {staging_name!r} mode is not 0700",
                )
            if st.st_uid not in (0, os.getuid()):
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"model archive staging dir {staging_name!r} has unexpected owner {st.st_uid}",
                )
            self._models_dir_fd = models_fd
            self._staging_name = staging_name
            self._staging_dir_fd = sfd
            self._staging_dev_ino = (st.st_dev, st.st_ino)
            return sfd, self._models_dir / staging_name
        except BaseException:
            if sfd is not None:
                with contextlib.suppress(OSError):
                    os.close(sfd)
            with contextlib.suppress(OSError):
                os.close(models_fd)
            raise

    def open_new_archive(self) -> tuple[Any, str]:
        sfd, staging_path = self._ensure_ready()
        for _ in range(64):
            fname = f".dl-{secrets.token_hex(12)}.zip"
            display = str(staging_path / fname)

            def _opener(_path: str, _flags: int, *, name: str = fname, dfd: int = sfd) -> int:
                return os.open(
                    name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=dfd,
                )

            try:
                fh = open(display, "w+b", opener=_opener)  # noqa: SIM115
            except FileExistsError:
                continue
            except OSError as exc:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"cannot create model archive staging file {fname!r}: {exc}",
                ) from exc
            self._created_files.append(fname)
            self._open_handles.append(fh)
            return fh, fname
        raise InstallerError(
            EXIT_ERROR,
            f"cannot allocate unique archive staging file below {staging_path}",
        )

    def discard_archive(self, fh: Any, fname: str) -> None:
        with contextlib.suppress(OSError):
            fh.close()
        if fh in self._open_handles:
            self._open_handles.remove(fh)
        if self._staging_dir_fd is not None:
            with contextlib.suppress(OSError):
                os.unlink(fname, dir_fd=self._staging_dir_fd)
        if fname in self._created_files:
            self._created_files.remove(fname)

    def close_and_cleanup(self) -> None:
        for fh in list(self._open_handles):
            with contextlib.suppress(OSError):
                fh.close()
        self._open_handles.clear()
        if self._staging_dir_fd is not None:
            for fname in list(self._created_files):
                with contextlib.suppress(OSError):
                    os.unlink(fname, dir_fd=self._staging_dir_fd)
            self._created_files.clear()
            with contextlib.suppress(OSError):
                os.close(self._staging_dir_fd)
            self._staging_dir_fd = None
        if self._models_dir_fd is not None:
            if self._staging_name is not None and self._staging_dev_ino is not None:
                try:
                    st_cur = os.lstat(self._staging_name, dir_fd=self._models_dir_fd)
                except OSError:
                    st_cur = None
                if (
                    st_cur is not None
                    and stat.S_ISDIR(st_cur.st_mode)
                    and not stat.S_ISLNK(st_cur.st_mode)
                    and (st_cur.st_dev, st_cur.st_ino) == self._staging_dev_ino
                ):
                    with contextlib.suppress(OSError):
                        os.rmdir(self._staging_name, dir_fd=self._models_dir_fd)
            with contextlib.suppress(OSError):
                os.close(self._models_dir_fd)
            self._models_dir_fd = None
            self._staging_name = None
            self._staging_dev_ino = None


def _obtain_verified_archive(
    *,
    archive_url: str,
    archive_sha256: str | None,
    cache_dir: Path | None,
    staging: _ModelsArchiveStaging,
    verified_archives: dict[str, tuple[Any, str, str | None]],
    timeout_s: float,
    offline_models: bool = False,
) -> tuple[Any, str]:
    """Resolve and verify an archive at most once per ``archive_url`` via open fd (H1)."""
    cached_entry = verified_archives.get(archive_url)
    if cached_entry is not None:
        cached_fh, cached_label, cached_sha = cached_entry
        if archive_sha256 is not None:
            actual_sha = cached_sha
            if actual_sha is None:
                try:
                    actual_sha = _stream_fh_sha256(cached_fh)
                except OSError as exc:
                    raise InstallerError(
                        EXIT_VERIFICATION, f"cannot read model archive {cached_label}: {exc}"
                    ) from exc
                verified_archives[archive_url] = (cached_fh, cached_label, actual_sha)
            if actual_sha != archive_sha256:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"archive SHA-256 mismatch for {archive_url}: "
                    f"expected {archive_sha256}, got {actual_sha}",
                )
        cached_fh.seek(0)
        return cached_fh, cached_label

    archive_name = _archive_filename(archive_url)
    local_cached = _find_cached_archive(cache_dir, archive_name)
    if local_cached is not None:
        try:
            fd = os.open(
                local_cached,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            )
        except OSError as exc:
            raise InstallerError(
                EXIT_VERIFICATION, f"cannot open cached archive {local_cached}: {exc}"
            ) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise InstallerError(
                    EXIT_VERIFICATION, f"cached archive {local_cached} is not a regular file"
                )
        except BaseException:
            os.close(fd)
            raise
        local_fh = os.fdopen(fd, "rb")
        staging.track_handle(local_fh)
        actual_sha: str | None = None
        if archive_sha256 is not None:
            try:
                actual_sha = _stream_fh_sha256(local_fh)
            except OSError as exc:
                raise InstallerError(
                    EXIT_VERIFICATION, f"cannot read cached archive {local_cached}: {exc}"
                ) from exc
            if actual_sha != archive_sha256:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"cached archive SHA-256 mismatch for {local_cached}: "
                    f"expected {archive_sha256}, got {actual_sha}",
                )
        local_fh.seek(0)
        verified_archives[archive_url] = (local_fh, local_cached.name, actual_sha)
        return local_fh, local_cached.name

    if offline_models:
        cache_desc = (
            f"cache {cache_dir}"
            if cache_dir is not None
            else "local cache (no --models-cache given)"
        )
        raise InstallerError(
            EXIT_VERIFICATION,
            f"offline mode: model archive {archive_name!r} for {archive_url} "
            f"is missing from {cache_desc}",
        )

    out_fh, staged_name = staging.open_new_archive()
    try:
        _, downloaded_sha = _download_https_to_file(archive_url, out_fh, timeout_s=timeout_s)
        out_fh.flush()
    except BaseException:
        staging.discard_archive(out_fh, staged_name)
        raise
    if archive_sha256 is not None and downloaded_sha != archive_sha256:
        staging.discard_archive(out_fh, staged_name)
        raise InstallerError(
            EXIT_VERIFICATION,
            f"downloaded archive SHA-256 mismatch for {archive_url}: "
            f"expected {archive_sha256}, got {downloaded_sha}",
        )
    out_fh.seek(0)
    verified_archives[archive_url] = (out_fh, archive_name, downloaded_sha)
    return out_fh, archive_name


def _verify_archive_member_info(
    zf: zipfile.ZipFile,
    member_path: str,
    archive_label: str,
    *,
    expected_size_bytes: int | None = None,
) -> zipfile.ZipInfo:
    """Resolve an archive member strictly by exact full POSIX path (no basename fallback)."""
    _validate_model_relpath(member_path, label="archive_member")
    try:
        info = zf.getinfo(member_path)
    except KeyError as exc:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"exact archive member {member_path!r} not found in {archive_label}",
        ) from exc
    if info.filename != member_path or info.is_dir():
        raise InstallerError(
            EXIT_VERIFICATION,
            f"archive member {member_path!r} in {archive_label} is not a regular file",
        )
    unix_mode = info.external_attr >> 16
    if stat.S_ISLNK(unix_mode):
        raise InstallerError(
            EXIT_VERIFICATION,
            f"refusing symlink archive member {member_path!r} in {archive_label}",
        )
    if expected_size_bytes is not None and info.file_size > expected_size_bytes:
        raise InstallerError(
            EXIT_VERIFICATION,
            f"archive member {member_path!r} declared size {info.file_size} exceeds manifest "
            f"size_bytes {expected_size_bytes}",
        )
    return info


def _set_aside_existing_model_in_dir(
    dir_fd: int,
    parent_dir: Path,
    filename: str,
    asset_path: str,
) -> tuple[str | None, bool]:
    """Preserve an existing differing regular model file under a dated name beside it (F7/B6).

    Returns ``(set_aside_name, created_via_link)``.
    """
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise InstallerError(
            EXIT_VERIFICATION, f"model target {asset_path!r} is not a regular file"
        )
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    for seq in range(1000):
        suffix = f".replaced-{stamp}" if seq == 0 else f".replaced-{stamp}-{seq}"
        candidate = f"{filename}{suffix}"
        try:
            os.link(
                filename,
                candidate,
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
                follow_symlinks=False,
            )
            try:
                st_cand = os.lstat(candidate, dir_fd=dir_fd)
            except OSError as exc:
                with contextlib.suppress(OSError):
                    os.unlink(candidate, dir_fd=dir_fd)
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"cannot stat set-aside model {parent_dir / candidate}: {exc}",
                ) from exc
            if stat.S_ISLNK(st_cand.st_mode) or not stat.S_ISREG(st_cand.st_mode):
                with contextlib.suppress(OSError):
                    os.unlink(candidate, dir_fd=dir_fd)
                raise InstallerError(
                    EXIT_VERIFICATION, f"model target {asset_path!r} is not a regular file"
                )
            return candidate, True
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EXDEV, errno.EOPNOTSUPP):
                try:
                    os.lstat(candidate, dir_fd=dir_fd)
                    continue
                except FileNotFoundError:
                    os.rename(filename, candidate, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    return candidate, False
            raise InstallerError(
                EXIT_ERROR,
                f"cannot set aside existing model {parent_dir / filename}: {exc}",
            ) from exc
    raise InstallerError(
        EXIT_ERROR,
        f"cannot allocate unique set-aside filename for existing model {parent_dir / filename}",
    )


def _install_verified_model_file(
    data_root_dir: Path,
    owner: OwnerInfo,
    asset: _ModelAsset,
    stream_writer: Callable[[Any], tuple[int, str]],
    *,
    actions: list[str] | None = None,
) -> str | None:
    """Atomically stage one verified model file below ``<data_root>/models/``."""
    parts = asset.path.split("/")
    parent_parts, filename = parts[:-1], parts[-1]
    _ensure_data_root_dir_as_owner(data_root_dir, ["models", *parent_parts], owner, mode=0o755)
    parent_dir = data_root_dir.joinpath("models", *parent_parts)
    dir_fd = _open_dir_chain_nofollow(data_root_dir, ["models", *parent_parts])
    tmp_name = f".{filename}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    set_aside_name: str | None = None
    linked_set_aside = False
    try:
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(tmp_fd, "wb") as out_fh:
                actual_size, actual_sha = stream_writer(out_fh)
                if asset.size_bytes is not None and actual_size != asset.size_bytes:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"model size mismatch for {asset.path}: "
                        f"expected {asset.size_bytes} bytes, got {actual_size} bytes",
                    )
                if actual_sha != asset.sha256:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"model SHA-256 mismatch for {asset.path}: "
                        f"expected {asset.sha256}, got {actual_sha}",
                    )
                out_fh.flush()
                os.fchmod(out_fh.fileno(), 0o644)
                if os.geteuid() == 0:
                    os.fchown(out_fh.fileno(), owner.uid, owner.gid)
                os.fsync(out_fh.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        set_aside_name, linked_set_aside = _set_aside_existing_model_in_dir(
            dir_fd, parent_dir, filename, asset.path
        )
        try:
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            if set_aside_name is not None and linked_set_aside:
                with contextlib.suppress(OSError):
                    os.unlink(set_aside_name, dir_fd=dir_fd)
            raise
        replaced = True
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)
    if set_aside_name is not None:
        set_aside_path = parent_dir / set_aside_name
        if actions is not None:
            actions.append(f"set aside {parent_dir / filename} -> {set_aside_path}")
        return str(set_aside_path)
    return None


def _stage_models(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    raw_models: list[dict[str, Any]],
    *,
    models_cache: Path | None,
    dry_run: bool,
    actions: list[str],
    timeout_s: float = _MODEL_DOWNLOAD_TIMEOUT_S,
    offline_models: bool = False,
) -> dict[str, Any]:
    """Verify and atomically stage all Stage 2 ML model assets (stdlib only, R2(c), F5-F7)."""
    assets = _validate_manifest_models(raw_models)
    if not assets:
        empty_summary: dict[str, Any] = {
            "skipped_all": False,
            "fetched": 0,
            "skipped": 0,
            "total": 0,
        }
        if offline_models:
            empty_summary["offline"] = True
        return empty_summary

    data_root_dir = under_root(root, env.data_root)
    fetched = 0
    skipped = 0
    planned = 0
    set_aside_paths: list[str] = []
    staging = _ModelsArchiveStaging(data_root_dir, owner)
    verified_archives: dict[str, tuple[Any, str, str | None]] = {}

    try:
        for asset in assets:
            if _check_existing_model(data_root_dir, asset):
                skipped += 1
                continue

            if dry_run:
                if offline_models:
                    if asset.archive_url is None:
                        cached_dry = _find_cached_direct(models_cache, asset)
                        if cached_dry is None:
                            cache_desc = (
                                f" and cache {models_cache}"
                                if models_cache is not None
                                else " (no --models-cache given)"
                            )
                            raise InstallerError(
                                EXIT_VERIFICATION,
                                f"offline mode: model {asset.path!r} is missing from "
                                f"{data_root_dir / 'models'}{cache_desc}",
                            )
                        actions.append(f"stage model {asset.path} from cache {cached_dry}")
                    else:
                        arch_name_dry = _archive_filename(asset.archive_url)
                        cached_arch_dry = _find_cached_archive(models_cache, arch_name_dry)
                        if cached_arch_dry is None:
                            cache_desc = (
                                f"cache {models_cache}"
                                if models_cache is not None
                                else "local cache (no --models-cache given)"
                            )
                            raise InstallerError(
                                EXIT_VERIFICATION,
                                f"offline mode: model archive {arch_name_dry!r} for "
                                f"{asset.path!r} is missing from {cache_desc}",
                            )
                        actions.append(
                            f"stage model {asset.path} from cached archive {cached_arch_dry} "
                            f"({asset.archive_member})"
                        )
                    planned += 1
                    continue
                planned += 1
                if asset.archive_url is None:
                    actions.append(f"stage model {asset.path} from {asset.source_url}")
                else:
                    actions.append(
                        f"stage model {asset.path} from {asset.archive_url} "
                        f"({asset.archive_member})"
                    )
                continue

            # Dispatch strictly by ``archive_url is None`` — never by URL filename suffix.
            if asset.archive_url is None:
                cached = _find_cached_direct(models_cache, asset)
                if cached is not None:
                    if asset.size_bytes is not None:
                        c_st_size = os.lstat(cached).st_size
                        if c_st_size != asset.size_bytes:
                            raise InstallerError(
                                EXIT_VERIFICATION,
                                f"cached model size mismatch for {asset.path}: "
                                f"expected {asset.size_bytes} bytes, got {c_st_size} bytes",
                            )
                    try:
                        c_size, c_sha = _file_size_and_sha256(cached, max_bytes=asset.size_bytes)
                    except OSError as exc:
                        raise InstallerError(
                            EXIT_VERIFICATION, f"cannot read cached model {cached}: {exc}"
                        ) from exc
                    if asset.size_bytes is not None and c_size != asset.size_bytes:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"cached model size mismatch for {asset.path}: "
                            f"expected {asset.size_bytes} bytes, got {c_size} bytes",
                        )
                    if c_sha != asset.sha256:
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"cached model SHA-256 mismatch for {asset.path}: "
                            f"expected {asset.sha256}, got {c_sha}",
                        )
                    actions.append(f"stage model {asset.path} from cache {cached}")
                    sa = _install_verified_model_file(
                        data_root_dir,
                        owner,
                        asset,
                        lambda out_fh, src=cached, lim=asset.size_bytes: _copy_file_to_fh(
                            src, out_fh, max_bytes=lim
                        ),
                        actions=actions,
                    )
                else:
                    if offline_models:
                        cache_desc = (
                            f" and cache {models_cache}"
                            if models_cache is not None
                            else " (no --models-cache given)"
                        )
                        raise InstallerError(
                            EXIT_VERIFICATION,
                            f"offline mode: model {asset.path!r} is missing from "
                            f"{data_root_dir / 'models'}{cache_desc}",
                        )
                    actions.append(f"stage model {asset.path} from {asset.source_url}")
                    sa = _install_verified_model_file(
                        data_root_dir,
                        owner,
                        asset,
                        lambda out_fh, url=asset.source_url, lim=asset.size_bytes: (
                            _download_https_to_file(url, out_fh, timeout_s=timeout_s, max_bytes=lim)
                        ),
                        actions=actions,
                    )
                if sa is not None:
                    set_aside_paths.append(sa)
                fetched += 1
                continue

            # Archive-extracted asset: obtain & verify archive once, extract exact member path.
            if asset.archive_member is None:
                raise InstallerError(
                    EXIT_VERIFICATION,
                    f"model asset {asset.id!r}: archive_member is required with archive_url",
                )
            archive_fh, archive_label = _obtain_verified_archive(
                archive_url=asset.archive_url,
                archive_sha256=asset.archive_sha256,
                cache_dir=models_cache,
                staging=staging,
                verified_archives=verified_archives,
                timeout_s=timeout_s,
                offline_models=offline_models,
            )
            try:
                archive_fh.seek(0)
                with zipfile.ZipFile(archive_fh, "r") as zf:
                    info = _verify_archive_member_info(
                        zf,
                        asset.archive_member,
                        archive_label,
                        expected_size_bytes=asset.size_bytes,
                    )

                    def _extract_member(
                        out_fh: Any,
                        zip_file: zipfile.ZipFile = zf,
                        zip_info: zipfile.ZipInfo = info,
                        max_bytes: int | None = asset.size_bytes,
                        member_label: str = asset.archive_member,
                    ) -> tuple[int, str]:
                        digest = hashlib.sha256()
                        total = 0
                        with zip_file.open(zip_info, "r") as src_fh:
                            while True:
                                read_len = _MODEL_CHUNK_BYTES
                                if max_bytes is not None:
                                    remaining = (max_bytes + 1) - total
                                    if remaining <= 0:
                                        raise InstallerError(
                                            EXIT_VERIFICATION,
                                            f"archive member {member_label!r} exceeded manifest "
                                            f"size_bytes {max_bytes}",
                                        )
                                    read_len = min(read_len, remaining)
                                chunk = src_fh.read(read_len)
                                if not chunk:
                                    break
                                total += len(chunk)
                                if max_bytes is not None and total > max_bytes:
                                    raise InstallerError(
                                        EXIT_VERIFICATION,
                                        f"archive member {member_label!r} exceeded manifest "
                                        f"size_bytes {max_bytes}",
                                    )
                                out_fh.write(chunk)
                                digest.update(chunk)
                        return total, digest.hexdigest()

                    actions.append(
                        f"stage model {asset.path} from {asset.archive_url} "
                        f"({asset.archive_member})"
                    )
                    sa = _install_verified_model_file(
                        data_root_dir, owner, asset, _extract_member, actions=actions
                    )
                    if sa is not None:
                        set_aside_paths.append(sa)
            except zipfile.BadZipFile as exc:
                raise InstallerError(
                    EXIT_VERIFICATION, f"corrupted model archive {archive_label}: {exc}"
                ) from exc
            fetched += 1
    finally:
        staging.close_and_cleanup()

    summary: dict[str, Any] = {
        "skipped_all": False,
        "fetched": fetched,
        "skipped": skipped,
        "total": len(assets),
    }
    if offline_models:
        summary["offline"] = True
    if set_aside_paths:
        summary["set_aside"] = set_aside_paths
    if dry_run:
        summary["planned"] = planned
    return summary


def _stage_or_skip_models(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    manifest: dict[str, Any],
    *,
    models_cache: Path | None,
    skip_models: bool,
    offline_models: bool = False,
    dry_run: bool,
    actions: list[str],
) -> dict[str, Any]:
    """Handle Stage 2 model staging or ``--skip-models`` consistently."""
    if skip_models and offline_models:
        raise InstallerError(EXIT_USAGE, "--skip-models and --offline-models cannot be combined")
    raw_models = manifest.get("models")
    model_list: list[dict[str, Any]] = raw_models if isinstance(raw_models, list) else []
    if skip_models:
        if model_list:
            actions.append(f"skip {len(model_list)} manifest model asset(s) (--skip-models)")
        return {
            "skipped_all": True,
            "fetched": 0,
            "skipped": len(model_list),
            "total": len(model_list),
        }
    return _stage_models(
        root,
        env,
        owner,
        model_list,
        models_cache=models_cache,
        dry_run=dry_run,
        actions=actions,
        offline_models=offline_models,
    )


def _protect_home_for_data_root(data_root: str) -> str:
    """Return ``ProtectHome=`` as strict as ``data_root`` allows."""
    for prefix in _HOME_PREFIXES:
        if data_root == prefix or data_root.startswith(prefix + "/"):
            return "read-only"
    return "yes"


def _parse_service_section(unit_text: str) -> dict[str, list[str]]:
    """Parse ``[Service]`` key/value directives from a systemd unit or drop-in."""
    directives: dict[str, list[str]] = {}
    in_service = False
    for raw_line in unit_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_service = line[1:-1] == "Service"
            continue
        if in_service and "=" in line:
            key, value = line.split("=", 1)
            directives.setdefault(key.strip(), []).append(value.strip())
    return directives


def _rewrite_unit_rw_paths(raw_tokens: list[str], env: StationEnv) -> tuple[list[str], bool]:
    """Rewrite default ``/var/lib/silvasonic`` and ``/run/silvasonic`` paths using ``env``."""
    rewritten: list[str] = []
    mentions_data_root = False
    data_base = env.data_root.rstrip("/")
    runtime_base = env.runtime_path.rstrip("/")
    for token in raw_tokens:
        clean = token.lstrip("-")
        if clean == "/var/lib/silvasonic":
            rewritten.append(env.data_root)
            mentions_data_root = True
        elif clean.startswith("/var/lib/silvasonic/"):
            suffix = clean[len("/var/lib/silvasonic") :]
            rewritten.append(f"{data_base}{suffix}")
            mentions_data_root = True
        elif clean == "/run/silvasonic":
            rewritten.append(env.runtime_path)
        elif clean.startswith("/run/silvasonic/"):
            suffix = clean[len("/run/silvasonic") :]
            rewritten.append(f"{runtime_base}{suffix}")
        else:
            rewritten.append(clean)
    return rewritten, mentions_data_root


def _is_deviating_host(env: StationEnv, owner: OwnerInfo) -> bool:
    """Return True iff user, group, data root, or runtime path differs from ADR-0042 defaults."""
    return (
        env.data_root.rstrip("/") != _DEFAULT_DATA_ROOT
        or env.runtime_path.rstrip("/") != _DEFAULT_RUNTIME_PATH
        or owner.user != _DEFAULT_STATION_USER
        or owner.group != _DEFAULT_STATION_GROUP
    )


def _render_stage2_unit_dropin(
    unit_name: str,
    unit_text: str,
    env: StationEnv,
    owner: OwnerInfo,
) -> bytes | None:
    """Render ``10-silvasonic-station.conf`` for a Stage 2 service unit on deviating hosts.

    Returns ``None`` on a standard station (user/group ``silvasonic`` and
    default paths, ADR-0056 §2.6). On a deviating host, substitutes the station
    user/group (keeping ``User=root``/``Group=root`` on
    ``silvasonic-network-helper.service`` while overriding its socket group,
    allowed users, and state path), resets/rewrites ``ReadWritePaths=`` and
    ``ProtectHome=``, and adds ``[Unit] RequiresMountsFor=<data_root>`` when
    the data root differs from ``/var/lib/silvasonic``.
    """
    _ = unit_name
    if not _is_deviating_host(env, owner):
        return None
    svc = _parse_service_section(unit_text)
    users = svc.get("User", [])
    groups = svc.get("Group", [])
    env_entries = svc.get("Environment", [])
    data_base = env.data_root.rstrip("/")
    custom_data_root = data_base != _DEFAULT_DATA_ROOT

    if "silvasonic" in users or "silvasonic" in groups:
        orig_tokens: list[str] = []
        for entry in svc.get("ReadWritePaths", []):
            orig_tokens.extend(entry.split())
        rewritten: list[str] = []
        mentions_data_root = False
        orig_clean: list[str] = []
        if orig_tokens:
            rewritten, mentions_data_root = _rewrite_unit_rw_paths(orig_tokens, env)
            orig_clean = [tok.lstrip("-") for tok in orig_tokens]

        lines = ["# Managed by silvasonic deploy/native/install.py — do not edit by hand."]
        if custom_data_root and mentions_data_root:
            lines.extend(["[Unit]", f"RequiresMountsFor={env.data_root}"])
        lines.append("[Service]")
        if "silvasonic" in users:
            lines.append(f"User={owner.user}")
        if "silvasonic" in groups:
            lines.append(f"Group={owner.group}")
        if orig_tokens and rewritten != orig_clean:
            if mentions_data_root:
                lines.append(f"ProtectHome={_protect_home_for_data_root(env.data_root)}")
            lines.append("ReadWritePaths=")
            lines.append(f"ReadWritePaths={' '.join(rewritten)}")
        lines.append("")
        return "\n".join(lines).encode("utf-8")

    env_overrides: list[str] = []
    for entry in env_entries:
        if entry == "SILVASONIC_NETWORK_HELPER_SOCKET_GROUP=silvasonic":
            env_overrides.append(
                f"Environment=SILVASONIC_NETWORK_HELPER_SOCKET_GROUP={owner.group}"
            )
        elif entry == "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS=silvasonic":
            env_overrides.append(
                f"Environment=SILVASONIC_NETWORK_HELPER_ALLOWED_USERS={owner.user}"
            )
        elif custom_data_root and entry.startswith(
            "SILVASONIC_NETWORK_HELPER_STATE_PATH=/var/lib/silvasonic/"
        ):
            suffix = entry[len("SILVASONIC_NETWORK_HELPER_STATE_PATH=/var/lib/silvasonic") :]
            env_overrides.append(
                f"Environment=SILVASONIC_NETWORK_HELPER_STATE_PATH={data_base}{suffix}"
            )
    if env_overrides:
        orig_tokens = []
        for entry in svc.get("ReadWritePaths", []):
            orig_tokens.extend(entry.split())
        rewritten = []
        mentions_data_root = False
        orig_clean = []
        if orig_tokens:
            rewritten, mentions_data_root = _rewrite_unit_rw_paths(orig_tokens, env)
            orig_clean = [tok.lstrip("-") for tok in orig_tokens]

        lines = ["# Managed by silvasonic deploy/native/install.py — do not edit by hand."]
        if custom_data_root and mentions_data_root:
            lines.extend(["[Unit]", f"RequiresMountsFor={env.data_root}"])
        lines.extend(["[Service]", *env_overrides])
        if orig_tokens and rewritten != orig_clean:
            if mentions_data_root:
                lines.append(f"ProtectHome={_protect_home_for_data_root(env.data_root)}")
            lines.append("ReadWritePaths=")
            lines.append(f"ReadWritePaths={' '.join(rewritten)}")
        lines.append("")
        return "\n".join(lines).encode("utf-8")

    return None


def _is_legacy_ram_dropin_rel(rel_path: str) -> bool:
    """Return True iff ``rel_path`` is a legacy pre-P6b worker ``20-silvasonic-ram.conf``."""
    return rel_path in _LEGACY_RAM_DROPIN_RELS


def _clear_worker_runtime_memory_properties(
    root: Path,
    *,
    dry_run: bool,
    actions: list[str] | None,
) -> bool:
    """Remove runtime ``50-Memory{High,Max}.conf`` drop-ins set by ``silvasonic-memory-class``.

    Called on rollback to a pre-P6b release (or Stage 1 / uninstall) before ``daemon-reload``
    so stale ``/run/systemd/system.control/`` overrides do not shadow a restored pre-P6b
    ``20-silvasonic-ram.conf`` in ``/etc``.
    """
    changed = False
    for worker in _MEMORY_CLASS_WORKERS:
        ctrl_dir = root / "run" / "systemd" / "system.control" / f"{worker}.d"
        if not ctrl_dir.is_dir() or ctrl_dir.is_symlink():
            continue
        for fname in ("50-MemoryHigh.conf", "50-MemoryMax.conf"):
            target = ctrl_dir / fname
            if target.is_file() and not target.is_symlink():
                changed = True
                if actions is not None:
                    actions.append(f"remove runtime property drop-in {target}")
                if not dry_run:
                    with contextlib.suppress(OSError):
                        target.unlink()
        if not dry_run:
            with contextlib.suppress(OSError):
                if not any(ctrl_dir.iterdir()):
                    ctrl_dir.rmdir()
    return changed


def _is_stale_stage1_dropin_text(text: str, env: StationEnv) -> bool:
    """Return True iff drop-in text points ReadWritePaths at a home path outside ``data_root``."""
    current_data = env.data_root.rstrip("/")
    svc = _parse_service_section(text)
    tokens: list[str] = []
    for entry in svc.get("ReadWritePaths", []):
        tokens.extend(tok.lstrip("-") for tok in entry.split())
    for tok in tokens:
        in_home = any(tok == p or tok.startswith(p + "/") for p in _HOME_PREFIXES)
        in_current_data = tok == current_data or tok.startswith(current_data + "/")
        if in_home and not in_current_data:
            return True
    return False


def _is_preserved_stale_stage1_dropin(
    root: Path,
    rel_path: str,
    entry: dict[str, Any],
    env: StationEnv,
) -> bool:
    """Return True iff preserved ``rel_path`` is a Stage 1 drop-in stale against ``env``."""
    if (
        not rel_path.startswith(f"{_DROPIN_DIR_REL}/")
        or not rel_path.endswith(".conf")
        or Path(rel_path).name == "10-silvasonic-station.conf"
    ):
        return False
    backup_rel = entry.get("backup")
    if not isinstance(backup_rel, str) or not _is_safe_relpath(backup_rel):
        return False
    backup_path = root / backup_rel
    try:
        fd = os.open(backup_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return False
    except OSError:
        os.close(fd)
        return False
    try:
        with os.fdopen(fd, "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    return _is_stale_stage1_dropin_text(text, env)


def _find_stale_stage1_recorder_dropins(root: Path, env: StationEnv) -> list[Path]:
    """Find Stage 1 Recorder drop-ins pointing at legacy home paths differing from ``data_root``."""
    dropin_dir = root / _DROPIN_DIR_REL
    if not dropin_dir.is_dir() or dropin_dir.is_symlink():
        return []
    stale: list[Path] = []
    for candidate in sorted(dropin_dir.glob("*.conf")):
        if candidate.name == "10-silvasonic-station.conf":
            continue
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _is_stale_stage1_dropin_text(text, env):
            stale.append(candidate)
    return stale


def _read_sysusers_station_ids() -> tuple[int, int]:
    """Return fixed ``(uid, gid)`` for ``silvasonic`` from ``deploy/native/sysusers/`` (R8)."""
    sysusers_path = Path(__file__).resolve().parent / "sysusers" / "silvasonic.conf"
    if sysusers_path.is_file():
        try:
            for raw_line in sysusers_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "u" and parts[1] == _DEFAULT_STATION_USER:
                    id_token = parts[2]
                    if ":" in id_token:
                        uid_s, gid_s = id_token.split(":", 1)
                        return int(uid_s), int(gid_s)
                    val = int(id_token)
                    return val, val
        except (OSError, ValueError) as _exc:
            pass
    return _DEFAULT_STATION_UID, _DEFAULT_STATION_GID


def _resolve_station_gid_for_identity(
    *,
    root: Path | None,
    identity_dir: Path | None,
) -> int:
    """Resolve station group ID without workstation NSS lookups in offline mode (R8)."""
    _, default_gid = _read_sysusers_station_ids()
    if identity_dir is not None:
        return default_gid
    if root is not None and root != Path("/"):
        group_file = root / "etc" / "group"
        if group_file.is_file() and not group_file.is_symlink():
            try:
                for raw_line in group_file.read_text(encoding="utf-8").splitlines():
                    parts = raw_line.split(":")
                    if len(parts) >= 3 and parts[0] == _DEFAULT_STATION_GROUP:
                        return int(parts[2])
            except (OSError, ValueError) as _exc:
                pass
        return default_gid
    # Live station (root == Path("/")): prefer existing data root group, else /etc/group, else 450.
    live_root = root if root is not None else Path("/")
    try:
        env = read_station_env(live_root)
        data_dir = under_root(live_root, env.data_root)
        if data_dir.is_dir() and not data_dir.is_symlink():
            st = os.stat(data_dir)
            if st.st_uid != 0:
                return st.st_gid
    except (InstallerError, OSError) as _exc:
        pass
    try:
        return grp.getgrnam(_DEFAULT_STATION_GROUP).gr_gid
    except KeyError:
        return default_gid


def _ensure_identity_dir_strict(target: Path, *, mode: int) -> None:
    """Create and enforce mode/owner on an identity directory without host NSS lookups."""
    if target.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink identity directory: {target}")
    if target.exists() and not target.is_dir():
        raise InstallerError(EXIT_PRECONDITION, f"identity path is not a directory: {target}")
    if not target.exists():
        # Create missing ancestors (e.g. <root>/etc or <mnt>/identity) safely.
        missing: list[Path] = []
        cur = target
        while not cur.exists():
            if cur.is_symlink():
                raise InstallerError(
                    EXIT_PRECONDITION, f"refusing symlink ancestor directory: {cur}"
                )
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        for ancestor in reversed(missing):
            anc_mode = mode if ancestor == target else 0o755
            os.mkdir(ancestor, anc_mode)
            os.chmod(ancestor, anc_mode)
            if os.geteuid() == 0:
                os.chown(ancestor, 0, 0)
            _fsync_dir(ancestor.parent)
        return
    st = os.lstat(target)
    if stat.S_IMODE(st.st_mode) != mode:
        os.chmod(target, mode)
    if os.geteuid() == 0 and (st.st_uid != 0 or st.st_gid != 0):
        os.chown(target, 0, 0)


_IDENTITY_COMMANDS: frozenset[str] = frozenset(
    {"init-identity", "set-gateway-login", "set-fleet", "set-network-helper"}
)


def _identity_ownership_status(
    uid: int,
    gid: int,
    *,
    dry_run: bool,
    allow_unprivileged: bool = False,
) -> tuple[bool, str | None]:
    """Return ``(applied, warning)`` for numeric ``uid:gid``; refuse non-root unless allowed."""
    if dry_run or os.geteuid() == 0 or (os.geteuid() == uid and os.getegid() == gid):
        return True, None
    if not allow_unprivileged:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot set target ownership {uid}:{gid} without root privileges; "
            "re-run with sudo, or pass --allow-unprivileged for unowned test trees",
        )
    return (
        False,
        f"not running as root: target ownership {uid}:{gid} was not applied "
        "(--allow-unprivileged); re-run with sudo to set file owners",
    )


def _sweep_stale_identity_temps(directory: Path, target_name: str) -> None:
    """Remove dead-PID ``.<target_name>.tmp.<pid>.<hex>`` leftovers from killed writes (L1)."""
    if not directory.is_dir() or directory.is_symlink():
        return
    prefix = f".{target_name}.tmp."
    removed_any = False
    try:
        names = os.listdir(directory)
    except OSError as _exc:
        return
    for name in names:
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix) :]
        parts = suffix.split(".")
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid <= 0 or pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
            continue
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        candidate = directory / name
        try:
            st = os.lstat(candidate)
            if stat.S_ISREG(st.st_mode):
                candidate.unlink()
                removed_any = True
        except OSError as _exc:
            pass
    if removed_any:
        with contextlib.suppress(OSError):
            _fsync_dir(directory)


def _atomic_write_identity_bytes(
    dest: Path,
    content: bytes,
    *,
    mode: int,
    uid: int,
    gid: int,
    parent_mode: int = 0o755,
) -> bool:
    """Write an identity file atomically with ``O_EXCL|O_NOFOLLOW``, mode & owner before rename."""
    if dest.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink identity file: {dest}")
    if dest.exists() and not dest.is_file():
        raise InstallerError(EXIT_PRECONDITION, f"identity path is not a regular file: {dest}")

    _ensure_identity_dir_strict(dest.parent, mode=parent_mode)
    _sweep_stale_identity_temps(dest.parent, dest.name)

    if dest.exists():
        try:
            st = os.lstat(dest)
            owner_matches = os.geteuid() != 0 or (st.st_uid == uid and st.st_gid == gid)
            if (
                stat.S_ISREG(st.st_mode)
                and stat.S_IMODE(st.st_mode) == mode
                and owner_matches
                and dest.read_bytes() == content
            ):
                return False
        except OSError:
            pass

    tmp_path = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        try:
            os.fchmod(fd, mode)
            if os.geteuid() == 0:
                os.fchown(fd, uid, gid)
            view = memoryview(content)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            _fsync_fd(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, dest)
        _fsync_dir(dest.parent)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    return True


def _generate_uuid7() -> str:
    """Return a new RFC 9562 UUIDv7 string using the standard library (Python 3.11+)."""
    uuid7_fn = getattr(uuid, "uuid7", None)
    if callable(uuid7_fn):
        return str(uuid7_fn())
    ts_ms = time.time_ns() // 1_000_000
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    val = ((ts_ms & 0xFFFFFFFFFFFF) << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return str(uuid.UUID(int=val))


def _validate_uuid(label: str, raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise InstallerError(EXIT_PRECONDITION, f"{label} must be a non-empty UUID")
    try:
        return str(uuid.UUID(cleaned))
    except ValueError as exc:
        raise InstallerError(EXIT_PRECONDITION, f"{label} is not a valid UUID: {raw!r}") from exc


_READ_DB_STATION_ID_HELPER = """
import json, os, re, sqlite3, stat, struct, sys, urllib.parse

def _wal_checksum(data, s0, s1, big_endian):
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1

def _pread_exact(fd, size, offset):
    chunks = []
    rem = size
    pos = offset
    while rem > 0:
        chunk = os.pread(fd, rem, pos)
        if not chunk:
            break
        chunks.append(chunk)
        rem -= len(chunk)
        pos += len(chunk)
    return b"".join(chunks)

def _scan_wal_committed_offsets(wal_fd, wal_size):
    if wal_size < 32:
        return None, {}, 0
    hdr = _pread_exact(wal_fd, 32, 0)
    if len(hdr) < 32:
        return None, {}, 0
    magic, fmt_ver, page_size, _ckpt, salt1, salt2, hdr_s0, hdr_s1 = struct.unpack(">8I", hdr)
    if (
        magic not in (0x377F0682, 0x377F0683)
        or fmt_ver != 3007000
        or page_size < 512
        or page_size > 65536
        or (page_size & (page_size - 1)) != 0
    ):
        return None, {}, 0
    big_endian = magic == 0x377F0683
    s0, s1 = _wal_checksum(hdr[:24], 0, 0, big_endian)
    if (s0, s1) != (hdr_s0, hdr_s1):
        return None, {}, 0
    frame_size = 24 + page_size
    offset = 32
    committed = {}
    pending = {}
    committed_db_size = 0
    while offset + frame_size <= wal_size:
        frame = _pread_exact(wal_fd, frame_size, offset)
        if len(frame) < frame_size:
            break
        fhdr = frame[:24]
        page = frame[24:]
        pgno, db_size, fs1, fs2, f_s0, f_s1 = struct.unpack(">6I", fhdr)
        if (fs1, fs2) != (salt1, salt2):
            break
        s0, s1 = _wal_checksum(fhdr[:8], s0, s1, big_endian)
        s0, s1 = _wal_checksum(page, s0, s1, big_endian)
        if (s0, s1) != (f_s0, f_s1):
            break
        pending[pgno] = offset + 24
        if db_size != 0:
            committed.update(pending)
            pending.clear()
            committed_db_size = db_size
            for stale_pgno in [k for k in committed if k > committed_db_size]:
                del committed[stale_pgno]
        offset += frame_size
    return page_size, committed, committed_db_size

def _read_varint(buf, pos):
    val = 0
    for i in range(8):
        if pos >= len(buf):
            raise ValueError("truncated SQLite varint")
        b = buf[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if (b & 0x80) == 0:
            return val, pos
    if pos >= len(buf):
        raise ValueError("truncated 9-byte SQLite varint")
    b = buf[pos]
    pos += 1
    return (val << 8) | b, pos

def _decode_record(payload, encoding):
    hdr_len, pos = _read_varint(payload, 0)
    if hdr_len > len(payload) or hdr_len < pos:
        raise ValueError("invalid SQLite record header")
    stypes = []
    while pos < hdr_len:
        st, pos = _read_varint(payload, pos)
        stypes.append(st)
    bpos = hdr_len
    vals = []
    for st in stypes:
        if st == 0:
            vals.append(None)
        elif st == 1:
            vals.append(struct.unpack(">b", payload[bpos : bpos + 1])[0])
            bpos += 1
        elif st == 2:
            vals.append(struct.unpack(">h", payload[bpos : bpos + 2])[0])
            bpos += 2
        elif st == 3:
            vals.append(int.from_bytes(payload[bpos : bpos + 3], "big", signed=True))
            bpos += 3
        elif st == 4:
            vals.append(struct.unpack(">i", payload[bpos : bpos + 4])[0])
            bpos += 4
        elif st == 5:
            vals.append(int.from_bytes(payload[bpos : bpos + 6], "big", signed=True))
            bpos += 6
        elif st == 6:
            vals.append(struct.unpack(">q", payload[bpos : bpos + 8])[0])
            bpos += 8
        elif st == 7:
            vals.append(struct.unpack(">d", payload[bpos : bpos + 8])[0])
            bpos += 8
        elif st == 8:
            vals.append(0)
        elif st == 9:
            vals.append(1)
        elif st >= 12 and (st % 2 == 0):
            n = (st - 12) // 2
            vals.append(payload[bpos : bpos + n])
            bpos += n
        elif st >= 13 and (st % 2 == 1):
            n = (st - 13) // 2
            vals.append(payload[bpos : bpos + n].decode(encoding))
            bpos += n
        else:
            raise ValueError(f"unsupported SQLite serial type {st}")
    return vals

def _parse_settings_col_indices(sql_text):
    if not isinstance(sql_text, str):
        return 0, 1
    m = re.search(r"\\((.*)\\)", sql_text, re.DOTALL)
    if not m:
        return 0, 1
    cols = []
    depth = 0
    cur = []
    for ch in m.group(1):
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            cols.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        cols.append("".join(cur).strip())
    names = []
    for col in cols:
        first = col.split(None, 1)[0].strip('"`[]').lower() if col else ""
        if first in ("constraint", "primary", "unique", "check", "foreign"):
            continue
        names.append(first)
    if "section" in names and "value" in names:
        return names.index("section"), names.index("value")
    return 0, 1

def _read_station_id_wal_overlay(db_fd, wal_fd, page_size, committed, committed_db_size):
    def read_page(pgno):
        if pgno < 1 or (committed_db_size > 0 and pgno > committed_db_size):
            raise ValueError(f"SQLite page {pgno} out of bounds")
        wal_off = committed.get(pgno)
        if wal_off is not None:
            data = _pread_exact(wal_fd, page_size, wal_off)
        else:
            data = _pread_exact(db_fd, page_size, (pgno - 1) * page_size)
        if len(data) != page_size:
            raise ValueError(f"short read for SQLite page {pgno}")
        return data

    page1 = read_page(1)
    if len(page1) < 100 or page1[:16] != b"SQLite format 3\\x00":
        raise ValueError("not a valid SQLite database header")
    raw_ps = struct.unpack(">H", page1[16:18])[0]
    db_ps = 65536 if raw_ps == 1 else raw_ps
    if db_ps != page_size:
        raise ValueError(f"WAL page size {page_size} disagrees with DB header {db_ps}")
    usable = page_size - page1[20]
    if usable < 480:
        raise ValueError("invalid SQLite usable page size")
    enc_code = struct.unpack(">I", page1[56:60])[0]
    encoding = {1: "utf-8", 2: "utf-16-le", 3: "utf-16-be"}.get(enc_code, "utf-8")

    def read_payload(page, pos, payload_len, max_local):
        if payload_len <= max_local:
            return page[pos : pos + payload_len]
        min_local = ((usable - 12) * 32 // 255) - 23
        k = min_local + ((payload_len - min_local) % (usable - 4))
        local_len = k if k <= max_local else min_local
        chunks = [page[pos : pos + local_len]]
        ovf = struct.unpack(">I", page[pos + local_len : pos + local_len + 4])[0]
        rem = payload_len - local_len
        seen_ovf = set()
        while rem > 0:
            if ovf < 1 or ovf in seen_ovf:
                raise ValueError("corrupt SQLite overflow page chain")
            seen_ovf.add(ovf)
            ovf_page = read_page(ovf)
            next_ovf = struct.unpack(">I", ovf_page[:4])[0]
            take = min(rem, usable - 4)
            chunks.append(ovf_page[4 : 4 + take])
            rem -= take
            ovf = next_ovf
        return b"".join(chunks)

    def iter_btree_records(root_pgno):
        stack = [root_pgno]
        visited = set()
        while stack:
            pgno = stack.pop()
            if pgno in visited:
                raise ValueError("cycle in SQLite B-tree")
            visited.add(pgno)
            page = read_page(pgno)
            hdr_off = 100 if pgno == 1 else 0
            ptype = page[hdr_off]
            cell_count = struct.unpack(">H", page[hdr_off + 3 : hdr_off + 5])[0]
            if ptype == 0x05:
                right_child = struct.unpack(">I", page[hdr_off + 8 : hdr_off + 12])[0]
                ptrs_off = hdr_off + 12
                children = []
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    children.append(struct.unpack(">I", page[cptr : cptr + 4])[0])
                stack.append(right_child)
                for child in reversed(children):
                    stack.append(child)
            elif ptype == 0x0D:
                ptrs_off = hdr_off + 8
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    plen, pos = _read_varint(page, cptr)
                    _rowid, pos = _read_varint(page, pos)
                    yield _decode_record(read_payload(page, pos, plen, usable - 35), encoding)
            elif ptype == 0x02:
                right_child = struct.unpack(">I", page[hdr_off + 8 : hdr_off + 12])[0]
                ptrs_off = hdr_off + 12
                max_local = ((usable - 12) * 64 // 255) - 23
                children = []
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    children.append(struct.unpack(">I", page[cptr : cptr + 4])[0])
                    plen, pos = _read_varint(page, cptr + 4)
                    yield _decode_record(read_payload(page, pos, plen, max_local), encoding)
                stack.append(right_child)
                for child in reversed(children):
                    stack.append(child)
            elif ptype == 0x0A:
                ptrs_off = hdr_off + 8
                max_local = ((usable - 12) * 64 // 255) - 23
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    plen, pos = _read_varint(page, cptr)
                    yield _decode_record(read_payload(page, pos, plen, max_local), encoding)
            else:
                raise ValueError(f"unexpected SQLite B-tree page type 0x{ptype:02x}")

    settings_root = None
    settings_sql = None
    for rec in iter_btree_records(1):
        if len(rec) >= 4 and rec[0] == "table" and rec[1] == "settings":
            settings_root = rec[3]
            settings_sql = rec[4] if len(rec) >= 5 else None
            break
    if not isinstance(settings_root, int) or settings_root < 1:
        return {"status": "absent"}
    sec_idx, val_idx = _parse_settings_col_indices(settings_sql)
    for rec in iter_btree_records(settings_root):
        if len(rec) > max(sec_idx, val_idx) and rec[sec_idx] == "station":
            raw_val = rec[val_idx]
            if raw_val is None:
                return {"status": "absent"}
            doc = json.loads(raw_val)
            if not isinstance(doc, dict):
                raise ValueError("settings.station row is not a JSON object")
            sid = doc.get("id")
            if sid is None or (isinstance(sid, str) and not sid.strip()):
                return {"status": "absent"}
            if not isinstance(sid, str):
                raise ValueError(f"settings.station.id must be a string, got {type(sid).__name__}")
            return {"status": "found", "station_id": sid.strip()}
    return {"status": "absent"}

def _query_station_id(con):
    con.execute("PRAGMA query_only = ON")
    tbl = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='settings'"
    ).fetchone()
    if tbl is None:
        return {"status": "absent"}
    row = con.execute("SELECT value FROM settings WHERE section='station'").fetchone()
    if row is None or row[0] is None:
        return {"status": "absent"}
    doc = json.loads(row[0])
    if not isinstance(doc, dict):
        raise ValueError("settings.station row is not a JSON object")
    sid = doc.get("id")
    if sid is None or (isinstance(sid, str) and not sid.strip()):
        return {"status": "absent"}
    if not isinstance(sid, str):
        raise ValueError(f"settings.station.id must be a string, got {type(sid).__name__}")
    return {"status": "found", "station_id": sid.strip()}

def _main():
    db_path = sys.argv[1]
    st = os.lstat(db_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"database path is not a regular file: {db_path}")
    for attempt in range(2):
        wal_fd = -1
        db_fd = -1
        try:
            try:
                wal_fd = os.open(db_path + "-wal", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                wal_fd = -1
            if wal_fd >= 0:
                wst = os.fstat(wal_fd)
                if not stat.S_ISREG(wst.st_mode):
                    raise RuntimeError(f"database WAL path is not a regular file: {db_path}-wal")
                page_size, committed, committed_db_size = _scan_wal_committed_offsets(
                    wal_fd, wst.st_size
                )
                if committed and page_size is not None:
                    db_fd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        res = _read_station_id_wal_overlay(
                            db_fd, wal_fd, page_size, committed, committed_db_size
                        )
                        print(json.dumps(res))
                        return
                    except ValueError:
                        if attempt == 0:
                            continue
                        raise
        finally:
            if db_fd >= 0:
                os.close(db_fd)
            if wal_fd >= 0:
                os.close(wal_fd)
        if st.st_size == 0:
            print(json.dumps({"status": "absent"}))
            return
        uri = "file:" + urllib.parse.quote(db_path, safe="/") + "?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True, timeout=15.0)
        try:
            print(json.dumps(_query_station_id(con)))
            return
        finally:
            con.close()

try:
    _main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""


def _read_db_station_id(
    db_path: Path,
    *,
    db_owner: OwnerInfo | None = None,
    use_runuser: bool = False,
) -> str | None:
    """Read ``settings.station.id`` read-only in a child process (never sqlite3 in-process).

    Returns ``None`` only when the database does not exist or has no seeded
    ``settings.station.id`` row yet. Refuses with ``EXIT_PRECONDITION`` when an
    existing database file cannot be opened, is corrupt, or holds a non-UUID id.
    """
    if not db_path.exists() and not db_path.is_symlink():
        return None
    if db_path.is_symlink() or not db_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION,
            f"refusing symlink or non-regular database file: {db_path}",
        )
    if use_runuser and os.geteuid() == 0 and db_owner is not None and db_owner.uid != 0:
        cmd = [
            "runuser",
            "-u",
            db_owner.user,
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            _READ_DB_STATION_ID_HELPER,
            str(db_path),
        ]
    else:
        cmd = [sys.executable, "-I", "-B", "-c", _READ_DB_STATION_ID_HELPER, str(db_path)]
    proc = _run_tool(cmd, check=False, timeout=15.0)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot read station identifier from existing database {db_path}: {detail}",
        )
    out = proc.stdout.strip()
    try:
        doc = json.loads(out)
    except json.JSONDecodeError as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot parse station identifier helper output for {db_path}: {exc}",
        ) from exc
    if not isinstance(doc, dict):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"unexpected station identifier helper output for {db_path}",
        )
    if doc.get("status") == "absent":
        return None
    raw_sid = doc.get("station_id")
    if not isinstance(raw_sid, str):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"database {db_path} returned non-string station identifier",
        )
    return _validate_uuid(f"database {db_path} settings.station.id", raw_sid)


def _station_id_mismatch_message(sid_path: Path, file_id: str, db_path: Path, db_id: str) -> str:
    """Format an actionable error message when ``station-id`` and database disagree (R3, F4)."""
    return (
        f"station-id file {sid_path} ({file_id}) disagrees with database {db_path} ({db_id}); "
        "running services and the fleet report the database identifier — "
        f"re-attach the matching data medium or replace {sid_path} with the intended "
        "identifier before re-running"
    )


def _check_station_id_preflight(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo | None,
) -> str | None:
    """Validate existing ``station-id`` and DB identity consistency before mutating (M1, R3, F3).

    When ``station-id`` already exists as a valid UUID, a real mismatch against the database
    is refused in preflight, while an unreadable or damaged database returns a warning message
    naming the database so ``install`` is not blocked from repairing a release or re-applying
    host files (F3, L3).
    """
    sid_path = root / _STATION_ID_REL
    existing_id: str | None = None
    if sid_path.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink station-id file: {sid_path}")
    if sid_path.exists():
        if not sid_path.is_file():
            raise InstallerError(
                EXIT_PRECONDITION, f"station-id path is not a regular file: {sid_path}"
            )
        try:
            raw = sid_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InstallerError(
                EXIT_PRECONDITION, f"cannot read existing station-id {sid_path}: {exc}"
            ) from exc
        existing_id = _validate_uuid(str(sid_path), raw)
    db_path = under_root(root, env.data_root) / "database" / "silvasonic.db"
    if not db_path.exists() and not db_path.is_symlink():
        return None
    is_live = root == Path("/")
    db_owner: OwnerInfo | None = None
    if is_live and os.geteuid() == 0 and owner is not None:
        db_owner = _resolve_db_owner(db_path, owner)
    if existing_id is not None:
        try:
            db_id = _read_db_station_id(db_path, db_owner=db_owner, use_runuser=is_live)
        except InstallerError as exc:
            return (
                f"could not read database {db_path} ({exc}); "
                "station-id and database identifiers were not compared"
            )
        if db_id is not None and db_id.lower() != existing_id.lower():
            raise InstallerError(
                EXIT_PRECONDITION,
                _station_id_mismatch_message(sid_path, existing_id, db_path, db_id),
            )
        return None
    _read_db_station_id(db_path, db_owner=db_owner, use_runuser=is_live)
    return None


def _ensure_encryption_key_in_dir(
    identity_dir: Path,
    *,
    dry_run: bool,
    actions: list[str] | None,
) -> tuple[Path, bool]:
    """Ensure ``<identity_dir>/credentials/encryption-key`` exists (0600 root:root, E-4).

    Never overwrites an existing key file; never logs or prints the key value (B5);
    never performs workstation account lookups (R8).
    """
    cred_dir = identity_dir / "credentials"
    key_path = cred_dir / "encryption-key"
    if identity_dir.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink identity dir: {identity_dir}")
    if cred_dir.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink credentials dir: {cred_dir}")
    if cred_dir.exists() and not cred_dir.is_dir():
        raise InstallerError(
            EXIT_PRECONDITION, f"credentials dir path is not a directory: {cred_dir}"
        )
    if key_path.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink credential file: {key_path}")
    if key_path.exists():
        if not key_path.is_file():
            raise InstallerError(
                EXIT_PRECONDITION, f"encryption-key path is not a regular file: {key_path}"
            )
        st_dir = os.lstat(cred_dir)
        needs_dir_fix = stat.S_IMODE(st_dir.st_mode) != 0o700 or (
            os.geteuid() == 0 and (st_dir.st_uid != 0 or st_dir.st_gid != 0)
        )
        if needs_dir_fix:
            if actions is not None:
                tighten_msg = f"tighten credentials dir {cred_dir} to 0700 root:root"
                if tighten_msg not in actions:
                    actions.append(tighten_msg)
            if not dry_run:
                os.chmod(cred_dir, 0o700)
                if os.geteuid() == 0:
                    os.chown(cred_dir, 0, 0)
        return key_path, False

    if actions is not None:
        gen_msg = f"generate encryption key {key_path} (mode 0600)"
        if gen_msg not in actions:
            actions.append(gen_msg)
    if dry_run:
        return key_path, True

    _ensure_identity_dir_strict(identity_dir, mode=0o755)
    raw_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    _RUNTIME_SECRETS.add(raw_key)
    _atomic_write_identity_bytes(
        key_path,
        raw_key.encode("ascii"),
        mode=0o600,
        uid=0,
        gid=0,
        parent_mode=0o700,
    )
    return key_path, True


def _ensure_encryption_key(
    root: Path,
    *,
    dry_run: bool,
    actions: list[str] | None,
) -> tuple[Path, bool]:
    """Ensure ``<root>/etc/silvasonic/credentials/encryption-key`` exists (0600 root:root, E-4)."""
    return _ensure_encryption_key_in_dir(
        root / "etc" / "silvasonic",
        dry_run=dry_run,
        actions=actions,
    )


def _hash_gateway_password(password: str) -> str:
    """Hash a Gateway plaintext password with bcrypt ``$2b$`` via libcrypt (no argv secrets)."""
    _RUNTIME_SECRETS.add(password)
    if not password:
        raise InstallerError(EXIT_PRECONDITION, "Gateway password must not be empty")
    if "\n" in password or "\r" in password or "\x00" in password:
        raise InstallerError(
            EXIT_PRECONDITION, "Gateway password must not contain newline or NUL characters"
        )
    pw_bytes = password.encode("utf-8")
    if len(pw_bytes) > 72:
        raise InstallerError(
            EXIT_PRECONDITION,
            "Gateway password exceeds bcrypt's 72-byte limit",
        )

    for lib_name in ("libcrypt.so.2", "libcrypt.so.1"):
        try:
            lib = ctypes.CDLL(lib_name)
        except OSError:
            continue
        if not (hasattr(lib, "crypt_gensalt_rn") and hasattr(lib, "crypt_rn")):
            continue
        lib.crypt_gensalt_rn.argtypes = [
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.crypt_gensalt_rn.restype = ctypes.c_char_p
        lib.crypt_rn.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.crypt_rn.restype = ctypes.c_char_p

        salt_buf = ctypes.create_string_buffer(64)
        data_buf = ctypes.create_string_buffer(32768)
        rbytes = secrets.token_bytes(16)
        try:
            salt = lib.crypt_gensalt_rn(
                b"$2b$", _BCRYPT_COST, rbytes, len(rbytes), salt_buf, len(salt_buf)
            )
            if not salt:
                continue
            hashed = lib.crypt_rn(pw_bytes, salt, data_buf, len(data_buf))
            if not hashed:
                continue
            pw_hash = hashed.decode("ascii")
        finally:
            ctypes.memset(ctypes.addressof(data_buf), 0, len(data_buf))
            ctypes.memset(ctypes.addressof(salt_buf), 0, len(salt_buf))
        if _BCRYPT_HASH_RE.fullmatch(pw_hash):
            _RUNTIME_SECRETS.add(pw_hash)
            return pw_hash

    raise InstallerError(
        EXIT_ERROR,
        "unable to hash Gateway password: libxcrypt bcrypt ($2b$) is unavailable on this host",
    )


def _validate_gateway_user(user: str) -> str:
    cleaned = user.strip()
    if not cleaned or not _GATEWAY_USER_RE.fullmatch(cleaned):
        raise InstallerError(
            EXIT_PRECONDITION,
            "Gateway user must match [A-Za-z0-9._-]+ with no whitespace",
        )
    return cleaned


def _validate_gateway_address(address: str) -> str:
    cleaned = address.strip()
    if not cleaned or any(ch.isspace() or ch in ("'", '"', "\x00") for ch in cleaned):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"invalid Gateway listen address: {address!r}",
        )
    if ":" not in cleaned:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"Gateway listen address must include ':port': {address!r}",
        )
    port_str = cleaned.rsplit(":", 1)[1]
    if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"Gateway listen address port must be 1..65535: {address!r}",
        )
    return cleaned


def _is_local_fleet_host(host: str) -> bool:
    if host == "localhost" or (host and "." not in host and ":" not in host):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def _validate_fleet_url(url: str, *, allow_http: bool) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise InstallerError(EXIT_PRECONDITION, "invalid fleet URL: whitespace or control chars")
    parts = urllib.parse.urlsplit(cleaned)
    if parts.username is not None or parts.password is not None:
        raise InstallerError(EXIT_PRECONDITION, "fleet URL must not embed credentials")
    if parts.scheme == "https" and parts.hostname:
        return cleaned
    if parts.scheme == "http" and parts.hostname:
        if not allow_http:
            raise InstallerError(
                EXIT_PRECONDITION,
                "fleet URL uses http:// without --allow-http",
            )
        if not _is_local_fleet_host(parts.hostname):
            raise InstallerError(
                EXIT_PRECONDITION,
                "fleet URL with http:// is permitted for loopback/private/LAN hosts only",
            )
        return cleaned
    raise InstallerError(
        EXIT_PRECONDITION,
        "fleet URL must be a valid https:// URL (or local http:// with --allow-http)",
    )


def _validate_fleet_token(token: str) -> str:
    _RUNTIME_SECRETS.add(token)
    cleaned = token.strip("\r\n")
    _RUNTIME_SECRETS.add(cleaned)
    if not cleaned:
        raise InstallerError(EXIT_PRECONDITION, "fleet station token must not be empty")
    if len(cleaned.encode("utf-8")) > 4096:
        raise InstallerError(EXIT_PRECONDITION, "fleet station token exceeds maximum length")
    if not cleaned.startswith(_FLEET_TOKEN_PREFIX) or len(cleaned) <= len(_FLEET_TOKEN_PREFIX):
        raise InstallerError(
            EXIT_PRECONDITION,
            f"fleet station token must start with {_FLEET_TOKEN_PREFIX}",
        )
    if not cleaned.isascii() or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned
    ):
        raise InstallerError(
            EXIT_PRECONDITION,
            "fleet station token must be ASCII without whitespace or control characters",
        )
    return cleaned


def init_identity(
    identity_dir: Path,
    *,
    station_id: str | None = None,
    db_path: Path | None = None,
    db_owner: OwnerInfo | None = None,
    use_runuser: bool = False,
    dry_run: bool = False,
    allow_unprivileged: bool = False,
    ignore_unreadable_db: bool = False,
    actions: list[str] | None = None,
) -> dict[str, Any]:
    """Ensure ``station-id`` and ``credentials/encryption-key`` in ``identity_dir`` (R1, R8).

    Pure filesystem writer: runs no ``systemctl`` and performs no workstation
    account lookup. Refuses to change an existing ``station-id`` (R8).
    """
    act = actions if actions is not None else []
    provided_id = _validate_uuid("--station-id", station_id) if station_id is not None else None

    if identity_dir.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink identity dir: {identity_dir}")
    if identity_dir.exists() and not identity_dir.is_dir():
        raise InstallerError(EXIT_PRECONDITION, f"identity path is not a directory: {identity_dir}")

    sid_path = identity_dir / "station-id"
    if sid_path.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink station-id file: {sid_path}")
    if sid_path.exists() and not sid_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION, f"station-id path is not a regular file: {sid_path}"
        )

    ownership_applied, owner_warning = _identity_ownership_status(
        0, 0, dry_run=dry_run, allow_unprivileged=allow_unprivileged
    )

    station_id_created = False
    station_id_source: str
    resolved_id: str

    if sid_path.exists():
        try:
            existing_raw = sid_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InstallerError(
                EXIT_PRECONDITION, f"cannot read existing station-id {sid_path}: {exc}"
            ) from exc
        existing_id = _validate_uuid(str(sid_path), existing_raw)
        if provided_id is not None and provided_id.lower() != existing_id.lower():
            raise InstallerError(
                EXIT_PRECONDITION,
                f"station-id already exists at {sid_path} ({existing_id}); "
                "refusing to change an existing station identifier",
            )
        db_id: str | None = None
        if db_path is not None:
            try:
                db_id = _read_db_station_id(db_path, db_owner=db_owner, use_runuser=use_runuser)
            except InstallerError:
                if not ignore_unreadable_db:
                    raise
                db_id = None
        if db_id is not None and db_id.lower() != existing_id.lower():
            assert db_path is not None
            raise InstallerError(
                EXIT_PRECONDITION,
                _station_id_mismatch_message(sid_path, existing_id, db_path, db_id),
            )
        resolved_id = existing_id
        station_id_source = "existing"
        if not dry_run:
            _atomic_write_identity_bytes(
                sid_path,
                f"{resolved_id}\n".encode("ascii"),
                mode=0o644,
                uid=0,
                gid=0,
            )
    else:
        db_id = (
            _read_db_station_id(db_path, db_owner=db_owner, use_runuser=use_runuser)
            if db_path is not None
            else None
        )
        if db_id is not None:
            if provided_id is not None and provided_id.lower() != db_id.lower():
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"database {db_path} already holds station id {db_id}; "
                    f"refusing conflicting --station-id {provided_id}",
                )
            resolved_id = db_id
            station_id_source = "database"
        elif provided_id is not None:
            resolved_id = provided_id
            station_id_source = "argument"
        else:
            resolved_id = _generate_uuid7()
            station_id_source = "generated"
        station_id_created = True
        act.append(f"write station-id {sid_path} ({station_id_source}, mode 0644)")
        if not dry_run:
            _atomic_write_identity_bytes(
                sid_path,
                f"{resolved_id}\n".encode("ascii"),
                mode=0o644,
                uid=0,
                gid=0,
            )

    enc_path, enc_created = _ensure_encryption_key_in_dir(
        identity_dir,
        dry_run=dry_run,
        actions=act,
    )
    res_id: dict[str, Any] = {
        "ok": True,
        "command": "init-identity",
        "dry_run": dry_run,
        "changed": bool(station_id_created or enc_created),
        "identity_dir": str(identity_dir),
        "station_id": resolved_id,
        "station_id_path": str(sid_path),
        "station_id_created": station_id_created,
        "station_id_source": station_id_source,
        "encryption_key_path": str(enc_path),
        "encryption_key_created": enc_created,
        "ownership_applied": ownership_applied,
        "actions": act,
    }
    if owner_warning is not None:
        res_id["warnings"] = [owner_warning]
    return res_id


def set_gateway_login(
    identity_dir: Path,
    *,
    password: str,
    user: str | None = None,
    address: str | None = None,
    dry_run: bool = False,
    allow_unprivileged: bool = False,
    actions: list[str] | None = None,
) -> dict[str, Any]:
    """Write ``<identity_dir>/gateway.env`` (``0600 root:root``) atomically (R1, R3, R8).

    Pure filesystem writer: hashes ``password`` with bcrypt ``$2b$``, runs no
    ``systemctl`` and performs no workstation account lookup. When ``user`` is
    omitted, preserves any existing ``SILVASONIC_GATEWAY_USER`` before falling
    back to ``admin``.
    """
    _RUNTIME_SECRETS.add(password)
    act = actions if actions is not None else []
    validated_addr = _validate_gateway_address(address) if address is not None else None
    pw_hash = _hash_gateway_password(password)

    gw_path = identity_dir / "gateway.env"
    if gw_path.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink gateway.env: {gw_path}")
    if gw_path.exists() and not gw_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION, f"gateway.env path is not a regular file: {gw_path}"
        )

    # Preserve existing SILVASONIC_GATEWAY_USER and SILVASONIC_GATEWAY_ADDRESS on rotation
    # unless explicitly overridden (L2).
    existing_user: str | None = None
    existing_addr: str | None = None
    if gw_path.exists():
        try:
            for raw_line in gw_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                val = v.strip().strip("'\"")
                if key == "SILVASONIC_GATEWAY_USER" and val and existing_user is None:
                    existing_user = val
                elif key == "SILVASONIC_GATEWAY_ADDRESS" and val and existing_addr is None:
                    existing_addr = val
        except (OSError, UnicodeDecodeError) as _exc:
            pass

    effective_user_raw = user if user is not None else (existing_user or _DEFAULT_GATEWAY_USER)
    validated_user = _validate_gateway_user(effective_user_raw)
    effective_addr = validated_addr if validated_addr is not None else existing_addr

    lines = [
        f"SILVASONIC_GATEWAY_USER={validated_user}",
        f"SILVASONIC_GATEWAY_PASSWORD_HASH={pw_hash}",
    ]
    if effective_addr is not None:
        lines.append(f"SILVASONIC_GATEWAY_ADDRESS={effective_addr}")
    payload = ("\n".join(lines) + "\n").encode("utf-8")

    ownership_applied, owner_warning = _identity_ownership_status(
        0, 0, dry_run=dry_run, allow_unprivileged=allow_unprivileged
    )
    owner_note = "" if ownership_applied else "; ownership skipped: not root"
    act.append(f"write {gw_path} (mode 0600, user={validated_user}{owner_note})")
    changed = True
    if not dry_run:
        changed = _atomic_write_identity_bytes(
            gw_path,
            payload,
            mode=0o600,
            uid=0,
            gid=0,
        )
    res_gw: dict[str, Any] = {
        "ok": True,
        "command": "set-gateway-login",
        "dry_run": dry_run,
        "changed": changed,
        "identity_dir": str(identity_dir),
        "path": str(gw_path),
        "gateway_user": validated_user,
        "gateway_address": effective_addr,
        "service_restarted": False,
        "ownership_applied": ownership_applied,
        "actions": act,
    }
    if owner_warning is not None:
        res_gw["warnings"] = [owner_warning]
    return res_gw


def _read_existing_fleet_report_interval(env_path: Path) -> float | None:
    """Read and validate ``SILVASONIC_FLEET_REPORT_INTERVAL_S`` from an existing ``fleet.env``."""
    if not env_path.exists():
        return None
    try:
        text = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot read existing {env_path} to inspect SILVASONIC_FLEET_REPORT_INTERVAL_S: {exc}",
        ) from exc
    raw_interval: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "SILVASONIC_FLEET_REPORT_INTERVAL_S":
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1].strip()
            raw_interval = val
    if raw_interval is None:
        return None
    try:
        parsed = float(raw_interval)
    except ValueError as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"existing {env_path} has invalid SILVASONIC_FLEET_REPORT_INTERVAL_S "
            "(must be a finite number >= 60)",
        ) from exc
    if not math.isfinite(parsed) or parsed < 60.0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"existing {env_path} has invalid SILVASONIC_FLEET_REPORT_INTERVAL_S "
            "(must be a finite number >= 60)",
        )
    return parsed


def set_fleet(
    identity_dir: Path,
    *,
    url: str | None = None,
    token: str | None = None,
    report_interval_s: float | None = None,
    allow_http: bool = False,
    disable: bool = False,
    station_gid: int | None = None,
    dry_run: bool = False,
    allow_unprivileged: bool = False,
    actions: list[str] | None = None,
) -> dict[str, Any]:
    """Write or remove ``fleet.env`` and ``credentials/fleet-token`` atomically (R1, R3, R8).

    Pure filesystem writer: runs no ``systemctl`` and performs no workstation
    account lookup; defaults group ownership of ``fleet.env`` to the fixed
    ``silvasonic`` GID (450) from ``deploy/native/sysusers/silvasonic.conf``.
    """
    if token is not None:
        _RUNTIME_SECRETS.add(token)
    act = actions if actions is not None else []
    env_path = identity_dir / "fleet.env"
    tok_path = identity_dir / "credentials" / "fleet-token"

    for p, label in ((env_path, "fleet.env"), (tok_path, "credentials/fleet-token")):
        if p.is_symlink():
            raise InstallerError(EXIT_PRECONDITION, f"refusing symlink {label}: {p}")
        if p.exists() and not p.is_file():
            raise InstallerError(EXIT_PRECONDITION, f"{label} path is not a regular file: {p}")

    if disable:
        changed = False
        if env_path.exists():
            act.append(f"remove {env_path}")
            if not dry_run:
                env_path.unlink()
                _fsync_dir(env_path.parent)
            changed = True
        if tok_path.exists():
            act.append(f"remove {tok_path}")
            if not dry_run:
                tok_path.unlink()
                _fsync_dir(tok_path.parent)
            changed = True
        return {
            "ok": True,
            "command": "set-fleet",
            "dry_run": dry_run,
            "changed": changed,
            "identity_dir": str(identity_dir),
            "enabled": False,
            "fleet_env_path": str(env_path),
            "fleet_token_path": str(tok_path),
            "fleet_url": None,
            "allow_http": False,
            "report_interval_s": None,
            "service_restarted": False,
            "actions": act,
        }

    if url is None:
        raise InstallerError(EXIT_PRECONDITION, "fleet --url is required unless --disable is set")
    if token is None:
        raise InstallerError(EXIT_PRECONDITION, "fleet station token is required")

    validated_url = _validate_fleet_url(url, allow_http=allow_http)
    validated_token = _validate_fleet_token(token)
    if report_interval_s is not None and (
        not math.isfinite(report_interval_s) or report_interval_s < 60.0
    ):
        raise InstallerError(
            EXIT_PRECONDITION,
            "--report-interval must be a finite number >= 60",
        )

    effective_interval_s = (
        report_interval_s
        if report_interval_s is not None
        else _read_existing_fleet_report_interval(env_path)
    )

    gid = station_gid if station_gid is not None else _read_sysusers_station_ids()[1]
    env_lines = [f"SILVASONIC_FLEET_URL={validated_url}"]
    if effective_interval_s is not None:
        interval_str = (
            str(int(effective_interval_s))
            if float(effective_interval_s).is_integer()
            else str(effective_interval_s)
        )
        env_lines.append(f"SILVASONIC_FLEET_REPORT_INTERVAL_S={interval_str}")
    if allow_http:
        env_lines.append("SILVASONIC_FLEET_ALLOW_HTTP=true")
    env_payload = ("\n".join(env_lines) + "\n").encode("utf-8")
    tok_payload = f"{validated_token}\n".encode("ascii")

    tok_ownership_applied, tok_warning = _identity_ownership_status(
        0, 0, dry_run=dry_run, allow_unprivileged=allow_unprivileged
    )
    env_ownership_applied, env_warning = _identity_ownership_status(
        0, gid, dry_run=dry_run, allow_unprivileged=allow_unprivileged
    )
    ownership_applied = tok_ownership_applied and env_ownership_applied
    fleet_warnings: list[str] = []
    if env_warning is not None:
        fleet_warnings.append(env_warning)
    elif tok_warning is not None:
        fleet_warnings.append(tok_warning)

    act.append(
        f"write {tok_path} (mode 0600)"
        if tok_ownership_applied
        else f"write {tok_path} (mode 0600, target owner 0:0; ownership skipped: not root)"
    )
    act.append(
        f"write {env_path} (mode 0640, gid={gid})"
        if env_ownership_applied
        else f"write {env_path} (mode 0640, target gid={gid}; ownership skipped: not root)"
    )
    changed = True
    if not dry_run:
        _ensure_identity_dir_strict(identity_dir, mode=0o755)
        tok_changed = _atomic_write_identity_bytes(
            tok_path,
            tok_payload,
            mode=0o600,
            uid=0,
            gid=0,
            parent_mode=0o700,
        )
        env_changed = _atomic_write_identity_bytes(
            env_path,
            env_payload,
            mode=0o640,
            uid=0,
            gid=gid,
            parent_mode=0o755,
        )
        changed = tok_changed or env_changed
    res_fl: dict[str, Any] = {
        "ok": True,
        "command": "set-fleet",
        "dry_run": dry_run,
        "changed": changed,
        "identity_dir": str(identity_dir),
        "enabled": True,
        "fleet_env_path": str(env_path),
        "fleet_token_path": str(tok_path),
        "fleet_url": validated_url,
        "allow_http": allow_http,
        "report_interval_s": effective_interval_s,
        "service_restarted": False,
        "ownership_applied": ownership_applied,
        "actions": act,
    }
    if fleet_warnings:
        res_fl["warnings"] = fleet_warnings
    return res_fl


def set_network_helper(
    identity_dir: Path,
    *,
    enabled: bool,
    dry_run: bool = False,
    allow_unprivileged: bool = False,
    actions: list[str] | None = None,
) -> dict[str, Any]:
    """Create or remove ``<identity_dir>/network-helper.enabled`` atomically (R1, R3, R8).

    Pure filesystem writer: runs no ``systemctl`` and performs no workstation
    account lookup.
    """
    act = actions if actions is not None else []
    marker_path = identity_dir / "network-helper.enabled"
    if marker_path.is_symlink():
        raise InstallerError(EXIT_PRECONDITION, f"refusing symlink marker: {marker_path}")
    if marker_path.exists() and not marker_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION, f"network-helper marker path is not a regular file: {marker_path}"
        )

    ownership_applied, owner_warning = (
        _identity_ownership_status(0, 0, dry_run=dry_run, allow_unprivileged=allow_unprivileged)
        if enabled
        else (True, None)
    )
    if enabled:
        content = b"# Enabled by silvasonic install.py set-network-helper\n"
        changed = not marker_path.exists()
        if not dry_run:
            changed = _atomic_write_identity_bytes(
                marker_path,
                content,
                mode=0o644,
                uid=0,
                gid=0,
            )
        if changed:
            owner_note = "" if ownership_applied else "; ownership skipped: not root"
            act.append(f"write {marker_path} (mode 0644{owner_note})")
    else:
        changed = marker_path.exists()
        if changed:
            act.append(f"remove {marker_path}")
            if not dry_run:
                marker_path.unlink()
                _fsync_dir(marker_path.parent)

    res_nh: dict[str, Any] = {
        "ok": True,
        "command": "set-network-helper",
        "dry_run": dry_run,
        "changed": changed,
        "identity_dir": str(identity_dir),
        "enabled": enabled,
        "marker_path": str(marker_path),
        "service_action": None,
        "ownership_applied": ownership_applied,
        "actions": act,
    }
    if owner_warning is not None:
        res_nh["warnings"] = [owner_warning]
    return res_nh


def _release_uses_network_helper_marker(
    release_dir: Path | None = None,
    *,
    source_files: dict[str, bytes] | None = None,
) -> bool:
    """Return True if a release's ``silvasonic.target`` lists network-helper in ``Wants=``."""
    target_rel = "deploy/native/stage2/systemd/silvasonic.target"
    text: str | None = None
    if source_files is not None and target_rel in source_files:
        try:
            text = source_files[target_rel].decode("utf-8")
        except UnicodeDecodeError:
            return False
    elif release_dir is not None:
        target_path = release_dir / target_rel
        if target_path.is_file():
            try:
                text = target_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as _exc:
                return False
    if text is None:
        return False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if (
            line.startswith("Wants=")
            and "silvasonic-network-helper.service" in line.split("=", 1)[1].split()
        ):
            return True
    return False


def _has_legacy_network_helper_link(root: Path) -> bool:
    """Return True if the pre-P4 ``silvasonic-network-helper.service`` enablement link exists."""
    link = root / _LEGACY_NH_LINK_REL
    return link.is_symlink()


def _remove_legacy_network_helper_link(
    root: Path,
    *,
    dry_run: bool,
    actions: list[str] | None,
) -> bool:
    """Remove pre-P4 ``silvasonic-network-helper.service`` enablement link after verification."""
    link = root / _LEGACY_NH_LINK_REL
    if not link.is_symlink():
        return False
    if actions is not None:
        actions.append(f"remove legacy enablement link {link}")
    if not dry_run:
        link.unlink()
        _fsync_dir(link.parent)
        with contextlib.suppress(OSError):
            link.parent.rmdir()
            _fsync_dir(link.parent.parent)
        _run_tool(["systemctl", "daemon-reload"], check=False)
    return True


def _restore_legacy_network_helper_link(
    root: Path,
    *,
    dry_run: bool,
    actions: list[str] | None,
) -> bool:
    """Put back pre-P4 ``silvasonic-network-helper.service`` enablement link on rollback (R4)."""
    link = root / _LEGACY_NH_LINK_REL
    target_val = "/etc/systemd/system/silvasonic-network-helper.service"
    if link.is_symlink() and os.readlink(link) == target_val:
        return False
    if actions is not None:
        actions.append(f"restore legacy enablement link {link} -> {target_val}")
    if not dry_run:
        _atomic_symlink(link, target_val, root=root)
        _run_tool(["systemctl", "daemon-reload"], check=False)
    return True


def _render_dropin(env: StationEnv, owner: OwnerInfo) -> bytes | None:
    """Render the Recorder unit drop-in on deviating hosts; ``None`` on standard hosts."""
    if not _is_deviating_host(env, owner):
        return None
    protect_home = _protect_home_for_data_root(env.data_root)
    data_base = env.data_root.rstrip("/")
    recorder_dir = f"{data_base}/recorder"
    lines = ["# Managed by silvasonic deploy/native/install.py — do not edit by hand."]
    if data_base != _DEFAULT_DATA_ROOT:
        lines.extend(["[Unit]", f"RequiresMountsFor={env.data_root}"])
    lines.extend(
        [
            "[Service]",
            f"User={owner.user}",
            f"Group={owner.group}",
            f"ProtectHome={protect_home}",
            "ReadWritePaths=",
            f"ReadWritePaths={env.runtime_path} {recorder_dir}",
            "",
        ]
    )
    return "\n".join(lines).encode("utf-8")


def _render_tmpfiles(raw_text: str, env: StationEnv, owner: OwnerInfo) -> bytes:
    """Render ``tmpfiles.d`` verbatim on standard hosts, or substitute owner and paths."""
    if not _is_deviating_host(env, owner):
        return raw_text.encode("utf-8")
    data_base = env.data_root.rstrip("/")
    runtime_base = env.runtime_path.rstrip("/")
    rendered: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            rendered.append(line)
            continue
        parts = line.split()
        if len(parts) >= 5:
            path_col = parts[1]
            if path_col == _DEFAULT_RUNTIME_PATH:
                parts[1] = env.runtime_path
            elif path_col.startswith(f"{_DEFAULT_RUNTIME_PATH}/"):
                suffix = path_col[len(_DEFAULT_RUNTIME_PATH) :]
                parts[1] = f"{runtime_base}{suffix}"
            elif path_col == _DEFAULT_DATA_ROOT:
                parts[1] = env.data_root
            elif path_col.startswith(f"{_DEFAULT_DATA_ROOT}/"):
                suffix = path_col[len(_DEFAULT_DATA_ROOT) :]
                parts[1] = f"{data_base}{suffix}"
            if parts[3] == _DEFAULT_STATION_USER:
                parts[3] = owner.user
            elif parts[3] == f":{_DEFAULT_STATION_USER}":
                parts[3] = f":{owner.user}"
            if parts[4] == _DEFAULT_STATION_GROUP:
                parts[4] = owner.group
            elif parts[4] == f":{_DEFAULT_STATION_GROUP}":
                parts[4] = f":{owner.group}"
            rendered.append(" ".join(parts))
        else:
            rendered.append(line)
    return ("\n".join(rendered) + "\n").encode("utf-8")


def _desired_host_files_from_mapping(
    files: dict[str, bytes],
    env: StationEnv,
    owner: OwnerInfo,
    *,
    stage2: bool = False,
    caddy_version: tuple[int, int, int] | None = None,
) -> dict[str, bytes]:
    """Compute the exact map of relative ``etc/...`` host files from release archive bytes."""
    desired: dict[str, bytes] = {}
    stage1_unit_names: set[str] = set()

    for rel in sorted(files):
        parts = rel.split("/")
        if len(parts) == 4 and parts[0] == "deploy" and parts[1] == "native":
            subdir, filename = parts[2], parts[3]
            if subdir == "systemd":
                desired[f"etc/systemd/system/{filename}"] = files[rel]
                stage1_unit_names.add(filename)
            elif subdir == "udev":
                desired[f"etc/udev/rules.d/{filename}"] = files[rel]
            elif subdir == "tmpfiles":
                text = files[rel].decode("utf-8")
                desired[f"etc/tmpfiles.d/{filename}"] = _render_tmpfiles(text, env, owner)
            elif subdir == "sysusers":
                desired[f"{_SYSUSERS_DIR_REL}/{filename}"] = files[rel]
            elif stage2 and subdir == "caddy" and filename == "Caddyfile":
                desired["etc/caddy/Caddyfile"] = _render_caddyfile(files[rel], caddy_version)
            elif stage2 and subdir == "journald":
                desired[f"{_JOURNALD_DIR_REL}/{filename}"] = files[rel]
            continue

        if not stage2:
            continue

        if len(parts) == 5 and parts[:3] == ["deploy", "native", "stage2"]:
            subdir, filename = parts[3], parts[4]
            if subdir == "systemd":
                if filename in stage1_unit_names:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"duplicate systemd unit across Stage 1 and Stage 2: {filename}",
                    )
                desired[f"etc/systemd/system/{filename}"] = files[rel]
            elif subdir == "caddy" and filename == "Caddyfile":
                desired["etc/caddy/Caddyfile"] = _render_caddyfile(files[rel], caddy_version)
            elif subdir == "journald":
                desired[f"{_JOURNALD_DIR_REL}/{filename}"] = files[rel]
        elif len(parts) == 6 and parts[:5] == [
            "deploy",
            "native",
            "stage2",
            "caddy",
            "caddy.service.d",
        ]:
            desired[f"etc/systemd/system/caddy.service.d/{parts[5]}"] = files[rel]
        elif len(parts) == 5 and parts[:4] == ["deploy", "native", "caddy", "caddy.service.d"]:
            desired[f"etc/systemd/system/caddy.service.d/{parts[4]}"] = files[rel]

    for rel in sorted(list(desired)):
        if not rel.startswith("etc/systemd/system/"):
            continue
        unit_name = rel.removeprefix("etc/systemd/system/")
        if "/" in unit_name:
            continue
        if unit_name == "silvasonic-recorder@.service":
            rec_dropin = _render_dropin(env, owner)
            if rec_dropin is not None:
                desired[_DROPIN_FILE_REL] = rec_dropin
        elif unit_name.endswith(".service"):
            dropin = _render_stage2_unit_dropin(unit_name, desired[rel].decode("utf-8"), env, owner)
            if dropin is not None:
                desired[f"etc/systemd/system/{unit_name}.d/10-silvasonic-station.conf"] = dropin

    return desired


def _manifest_artifact_paths(release_dir: Path) -> set[str] | None:
    """Return the set of paths listed in ``release_dir/manifest.json`` artifacts, or None."""
    manifest_file = release_dir / "manifest.json"
    if not manifest_file.is_file():
        return None
    try:
        doc = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return None
    if not isinstance(doc, dict):
        return None
    artifacts = doc.get("artifacts")
    if not isinstance(artifacts, list):
        return None
    paths: set[str] = set()
    for entry in artifacts:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            paths.add(entry["path"])
    return paths


def _desired_host_files(
    release_dir: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    stage2: bool = False,
    caddy_version: tuple[int, int, int] | None = None,
) -> dict[str, bytes]:
    """Compute the exact map of relative ``etc/...`` host files for ``release_dir``."""
    allowed_paths = _manifest_artifact_paths(release_dir)
    files: dict[str, bytes] = {}

    def _collect_dir(rel_dir: str) -> None:
        src_dir = release_dir / rel_dir
        if not src_dir.is_dir():
            return
        for src in sorted(src_dir.iterdir()):
            if not src.is_file():
                continue
            rel = f"{rel_dir}/{src.name}"
            if allowed_paths is not None and rel not in allowed_paths:
                continue
            files[rel] = src.read_bytes()

    for subdir in ("systemd", "udev", "tmpfiles", "sysusers"):
        _collect_dir(f"deploy/native/{subdir}")
    if stage2:
        for rel_dir in (
            "deploy/native/stage2/systemd",
            "deploy/native/stage2/caddy",
            "deploy/native/stage2/caddy/caddy.service.d",
            "deploy/native/stage2/journald",
            "deploy/native/caddy",
            "deploy/native/caddy/caddy.service.d",
            "deploy/native/journald",
        ):
            _collect_dir(rel_dir)

    return _desired_host_files_from_mapping(
        files,
        env,
        owner,
        stage2=stage2,
        caddy_version=caddy_version,
    )


def _read_boot_id(root: Path) -> str | None:
    """Return the kernel boot identifier under ``root`` (falling back to host ``/proc``)."""
    candidates = [root / _BOOT_ID_REL]
    if root != Path("/"):
        candidates.append(Path("/") / _BOOT_ID_REL)
    for path in candidates:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if raw:
            return raw
    return None


def _ensure_install_state_dir(root: Path) -> Path:
    """Create or tighten ``<root>/var/lib/silvasonic-install`` to ``0700 root:root`` (R5)."""
    state_dir = root / _INSTALL_STATE_DIR_REL
    _ensure_dir_mode(state_dir.parent, mode=0o755, root=root)
    try:
        st: os.stat_result | None = os.lstat(state_dir)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise InstallerError(
                EXIT_ERROR, f"refusing non-directory install state dir: {state_dir}"
            )
    else:
        os.mkdir(state_dir, 0o700)
        _fsync_dir(state_dir.parent)
    os.chmod(state_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(state_dir, 0, 0)
    return state_dir


def _cleanup_empty_install_state_dir(root: Path, *, dry_run: bool) -> None:
    """Remove empty ``/var/lib/silvasonic-install`` (and its preserved dir) when nothing remains."""
    if dry_run:
        return
    _cleanup_empty_preserved_dir(root, dry_run=False)
    state_dir = root / _INSTALL_STATE_DIR_REL
    if state_dir.is_dir() and not state_dir.is_symlink():
        with contextlib.suppress(OSError):
            if not any(state_dir.iterdir()):
                state_dir.rmdir()
                _fsync_dir(state_dir.parent)


def _resolve_managed_state_path(root: Path) -> Path:
    """Return the active ``managed-host-files.json`` path (new location, else legacy ``/opt``)."""
    new_path = root / _MANAGED_STATE_REL
    if new_path.exists() or new_path.is_symlink():
        return new_path
    legacy_path = root / _LEGACY_MANAGED_STATE_REL
    if legacy_path.exists() or legacy_path.is_symlink():
        return legacy_path
    return new_path


def _release_uses_legacy_install_records(release_dir: Path) -> bool:
    """Return True when ``release_dir`` ships a pre-P2 ``install.py`` reading ``/opt``."""
    inst_file = release_dir / "deploy" / "native" / "install.py"
    if not inst_file.is_file() or inst_file.is_symlink():
        return False
    try:
        text = inst_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if _INSTALL_STATE_DIR_REL in text:
        return False
    return _LEGACY_MANAGED_STATE_REL in text


def _marker_is_active(
    data: dict[str, Any],
    marker_key: str,
    current_boot_id: str | None,
) -> bool:
    """Return whether a pending marker is active under ``current_boot_id`` (ADR-0056 §2.3)."""
    if not bool(data.get(marker_key, False)):
        return False
    boot_map = data.get("pending_boot_ids")
    if isinstance(boot_map, dict):
        recorded = boot_map.get(marker_key)
        if (
            isinstance(recorded, str)
            and recorded
            and current_boot_id is not None
            and recorded != current_boot_id
        ):
            return False
    return True


def _save_switch_record(
    root: Path,
    *,
    from_release: str | None,
    to_release: str,
) -> None:
    """Durably write ``/var/lib/silvasonic-install/switch-in-progress.json`` (R5)."""
    _ensure_install_state_dir(root)
    record: dict[str, Any] = {
        "from_release": from_release,
        "to_release": to_release,
        "boot_id": _read_boot_id(root),
        "started_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
    }
    payload = (json.dumps(record, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(root / _SWITCH_RECORD_REL, payload, mode=0o644, uid=0, gid=0, root=root)


def _load_switch_record(root: Path) -> dict[str, Any] | None:
    """Read ``/var/lib/silvasonic-install/switch-in-progress.json`` if present and valid."""
    path = root / _SWITCH_RECORD_REL
    if not path.is_file() or path.is_symlink():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return None
    if not isinstance(doc, dict):
        return None
    to_rel = doc.get("to_release")
    from_rel = doc.get("from_release")
    if not isinstance(to_rel, str) or not to_rel:
        return None
    if from_rel is not None and not isinstance(from_rel, str):
        return None
    return doc


def _clear_switch_record(root: Path) -> None:
    """Remove ``/var/lib/silvasonic-install/switch-in-progress.json`` and fsync its parent."""
    path = root / _SWITCH_RECORD_REL
    if path.exists() or path.is_symlink():
        with contextlib.suppress(OSError):
            path.unlink()
            _fsync_dir(path.parent)
    _cleanup_empty_install_state_dir(root, dry_run=False)


def _copy_preserved_file_to_dir(
    root: Path,
    src_rel: str,
    dst_dir_rel: str,
    entry: dict[str, Any],
) -> str:
    """Copy one preserved file strictly to ``<root>/<dst_dir_rel>/<name>`` and return new rel."""
    src_path = root / src_rel
    name = Path(src_rel).name
    dst_rel = f"{dst_dir_rel}/{name}"
    dst_path = root / dst_rel
    if src_rel == dst_rel:
        return dst_rel
    try:
        fd = os.open(src_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        if dst_path.is_file() and not dst_path.is_symlink():
            return dst_rel
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise InstallerError(EXIT_ERROR, f"refusing non-regular preserved file: {src_path}")
    except OSError:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read()
    mode_raw = entry.get("mode")
    mode = (
        (mode_raw & 0o777)
        if isinstance(mode_raw, int) and not isinstance(mode_raw, bool)
        else (st.st_mode & 0o777)
    )
    uid_raw = entry.get("uid")
    gid_raw = entry.get("gid")
    uid = (
        uid_raw
        if isinstance(uid_raw, int) and not isinstance(uid_raw, bool) and uid_raw >= 0
        else st.st_uid
    )
    gid = (
        gid_raw
        if isinstance(gid_raw, int) and not isinstance(gid_raw, bool) and gid_raw >= 0
        else st.st_gid
    )
    _write_preserved_bytes_strict(dst_path, raw, mode=mode, uid=uid, gid=gid)
    return dst_rel


def _remove_legacy_records_from_opt(root: Path) -> None:
    """Remove legacy installer records under ``/opt/silvasonic`` so it holds releases only."""
    opt_dir = root / "opt" / "silvasonic"
    changed = False
    for rel in (_LEGACY_MANAGED_STATE_REL, _LEGACY_LAST_MIGRATION_REL):
        path = root / rel
        if path.exists() or path.is_symlink():
            with contextlib.suppress(OSError):
                path.unlink()
                changed = True
    legacy_pdir = root / _LEGACY_PRESERVED_DIR_REL
    if legacy_pdir.is_dir() and not legacy_pdir.is_symlink():
        for child in list(legacy_pdir.iterdir()):
            if child.is_file() or child.is_symlink():
                with contextlib.suppress(OSError):
                    child.unlink()
        with contextlib.suppress(OSError):
            if not any(legacy_pdir.iterdir()):
                legacy_pdir.rmdir()
                changed = True
    if changed and opt_dir.is_dir():
        _fsync_dir(opt_dir)


def _migrate_legacy_records_to_install_dir(
    root: Path,
    *,
    actions: list[str] | None = None,
) -> None:
    """Move pre-P2 records from ``/opt/silvasonic`` into ``/var/lib/silvasonic-install`` (R5)."""
    new_path = root / _MANAGED_STATE_REL
    legacy_path = root / _LEGACY_MANAGED_STATE_REL
    legacy_pdir = root / _LEGACY_PRESERVED_DIR_REL
    legacy_mig = root / _LEGACY_LAST_MIGRATION_REL

    has_legacy = (
        legacy_path.exists()
        or legacy_path.is_symlink()
        or legacy_pdir.exists()
        or legacy_mig.exists()
        or legacy_mig.is_symlink()
    )
    if not has_legacy:
        return

    if new_path.exists() or new_path.is_symlink():
        # Recovery from a crash after writing new state and before unlinking legacy state:
        # validate new state first, then finish cleaning legacy files from /opt/silvasonic.
        _read_managed_host_state_raw(root, state_path=new_path)
        _remove_legacy_records_from_opt(root)
        return

    if legacy_path.exists() or legacy_path.is_symlink():
        data = _read_managed_host_state_raw(root, state_path=legacy_path)
        assert data is not None
        _ensure_install_state_dir(root)
        migrated_doc = dict(data)
        raw_preserved = data.get("preserved")
        if isinstance(raw_preserved, dict) and raw_preserved:
            _ensure_preserved_dir(root)
            new_preserved: dict[str, dict[str, Any]] = {}
            for rel_key, entry in raw_preserved.items():
                new_entry = dict(entry)
                new_entry["backup"] = _copy_preserved_file_to_dir(
                    root, str(entry["backup"]), _PRESERVED_DIR_REL, entry
                )
                new_preserved[rel_key] = new_entry
            migrated_doc["preserved"] = new_preserved
        if actions is not None:
            actions.append(f"move installer records {legacy_path} -> {new_path}")
        payload = (json.dumps(migrated_doc, indent=2) + "\n").encode("utf-8")
        _atomic_write_bytes(new_path, payload, mode=0o644, uid=0, gid=0, root=root)
    _remove_legacy_records_from_opt(root)


def _move_records_to_legacy(
    root: Path,
    *,
    dry_run: bool,
    actions: list[str] | None = None,
) -> None:
    """Move records back to ``/opt/silvasonic`` before rolling back to a pre-P2 release (R6).

    Leaves no record and no copy in ``/var/lib/silvasonic-install`` so records lie in
    one place at any time (ADR-0056 §6.2 row P2).
    """
    state_dir = root / _INSTALL_STATE_DIR_REL
    new_path = root / _MANAGED_STATE_REL
    legacy_path = root / _LEGACY_MANAGED_STATE_REL

    if not state_dir.exists() and not state_dir.is_symlink():
        return

    if actions is not None:
        actions.append(f"move installer records {state_dir} -> {root / 'opt' / 'silvasonic'}")
    if dry_run:
        return

    if new_path.exists() or new_path.is_symlink():
        data = _read_managed_host_state_raw(root, state_path=new_path)
        assert data is not None
        legacy_doc = dict(data)
        legacy_doc.pop("pending_boot_ids", None)
        raw_preserved = data.get("preserved")
        if isinstance(raw_preserved, dict) and raw_preserved:
            _ensure_preserved_dir(root, legacy=True)
            legacy_preserved: dict[str, dict[str, Any]] = {}
            for rel_key, entry in raw_preserved.items():
                new_entry = dict(entry)
                new_entry["backup"] = _copy_preserved_file_to_dir(
                    root, str(entry["backup"]), _LEGACY_PRESERVED_DIR_REL, entry
                )
                legacy_preserved[rel_key] = new_entry
            legacy_doc["preserved"] = legacy_preserved
        payload = (json.dumps(legacy_doc, indent=2) + "\n").encode("utf-8")
        _atomic_write_bytes(legacy_path, payload, mode=0o644, uid=0, gid=0, root=root)

    # Remove all records from /var/lib/silvasonic-install and delete the directory itself.
    for rel in (_MANAGED_STATE_REL, _SWITCH_RECORD_REL):
        path = root / rel
        if path.exists() or path.is_symlink():
            path.unlink()
    pdir = root / _PRESERVED_DIR_REL
    if pdir.is_dir() and not pdir.is_symlink():
        for child in list(pdir.iterdir()):
            if child.is_file() or child.is_symlink():
                child.unlink()
        with contextlib.suppress(OSError):
            if not any(pdir.iterdir()):
                pdir.rmdir()
    if state_dir.is_dir() and not state_dir.is_symlink():
        with contextlib.suppress(OSError):
            if not any(state_dir.iterdir()):
                state_dir.rmdir()
                _fsync_dir(state_dir.parent)


def _read_managed_host_state_raw(
    root: Path,
    *,
    state_path: Path | None = None,
) -> dict[str, Any] | None:
    """Read and validate ``managed-host-files.json``, returning ``None`` only when absent (C5)."""
    resolved_path = state_path if state_path is not None else _resolve_managed_state_path(root)
    try:
        st = os.lstat(resolved_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ManagedHostStateError(resolved_path, f"cannot stat file: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise ManagedHostStateError(resolved_path, "refusing symlink")
    if not stat.S_ISREG(st.st_mode):
        raise ManagedHostStateError(resolved_path, "not a regular file")

    try:
        raw_text = resolved_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManagedHostStateError(
            resolved_path, f"unreadable ({type(exc).__name__}): {exc}"
        ) from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ManagedHostStateError(resolved_path, f"invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ManagedHostStateError(
            resolved_path, f"expected JSON object, got {type(data).__name__}"
        )

    if "release" in data and not isinstance(data["release"], str):
        raise ManagedHostStateError(
            resolved_path,
            f"key 'release' must be a string, got {type(data['release']).__name__}",
        )

    if "files" not in data:
        raise ManagedHostStateError(resolved_path, "missing required key 'files'")
    files = data["files"]
    if not isinstance(files, list) or any(not isinstance(item, str) for item in files):
        raise ManagedHostStateError(resolved_path, "key 'files' must be a list of strings")
    for item in files:
        if not _is_safe_relpath(item):
            raise ManagedHostStateError(resolved_path, f"unsafe path in key 'files': {item!r}")

    for bool_key in _PENDING_MARKER_KEYS:
        if bool_key in data and not isinstance(data[bool_key], bool):
            raise ManagedHostStateError(
                resolved_path,
                f"key {bool_key!r} must be a boolean, got {type(data[bool_key]).__name__}",
            )

    if "pending_boot_ids" in data:
        raw_boots = data["pending_boot_ids"]
        if not isinstance(raw_boots, dict):
            raise ManagedHostStateError(
                resolved_path,
                f"key 'pending_boot_ids' must be an object, got {type(raw_boots).__name__}",
            )
        for mk, bv in raw_boots.items():
            if mk not in _PENDING_MARKER_KEYS or not isinstance(bv, str) or not bv:
                raise ManagedHostStateError(
                    resolved_path,
                    f"invalid entry in 'pending_boot_ids': {mk!r}={bv!r}",
                )

    if "preserved" in data:
        raw_preserved = data["preserved"]
        if not isinstance(raw_preserved, dict):
            raise ManagedHostStateError(
                resolved_path,
                f"key 'preserved' must be an object, got {type(raw_preserved).__name__}",
            )
        for rel_key, entry in raw_preserved.items():
            if not isinstance(rel_key, str) or not _is_safe_relpath(rel_key):
                raise ManagedHostStateError(
                    resolved_path, f"unsafe key in 'preserved': {rel_key!r}"
                )
            if not isinstance(entry, dict):
                raise ManagedHostStateError(
                    resolved_path,
                    f"preserved entry {rel_key!r} must be an object, got {type(entry).__name__}",
                )
            backup = entry.get("backup")
            if not isinstance(backup, str) or not _is_safe_relpath(backup):
                raise ManagedHostStateError(
                    resolved_path,
                    f"preserved entry {rel_key!r} missing valid safe 'backup' string",
                )
            if "mode" in entry:
                mode_raw = entry["mode"]
                if isinstance(mode_raw, bool) or not isinstance(mode_raw, int) or mode_raw < 0:
                    raise ManagedHostStateError(
                        resolved_path,
                        f"preserved entry {rel_key!r} has invalid 'mode': {mode_raw!r}",
                    )
            for id_key in ("uid", "gid"):
                if id_key in entry:
                    id_raw = entry[id_key]
                    if isinstance(id_raw, bool) or not isinstance(id_raw, int) or id_raw < 0:
                        raise ManagedHostStateError(
                            resolved_path,
                            f"preserved entry {rel_key!r} has invalid {id_key!r}: {id_raw!r}",
                        )

    return data


def _load_managed_host_state(
    root: Path,
) -> tuple[list[str], bool, bool, dict[str, dict[str, Any]]]:
    data = _read_managed_host_state_raw(root)
    if data is None:
        return [], False, False, {}
    boot_id = _read_boot_id(root)
    safe_files = list(data["files"])
    raw_preserved = data.get("preserved", {})
    safe_preserved: dict[str, dict[str, Any]] = {}
    for rel_key, entry in raw_preserved.items():
        safe_preserved[rel_key] = {
            "backup": entry["backup"],
            "mode": entry.get("mode", 0o644) & 0o777,
            "uid": entry.get("uid", 0),
            "gid": entry.get("gid", 0),
        }
    return (
        safe_files,
        _marker_is_active(data, "reloads_pending", boot_id),
        _marker_is_active(data, "journald_reload_pending", boot_id),
        safe_preserved,
    )


def _load_managed_host_files(root: Path) -> list[str]:
    files, _, _, _ = _load_managed_host_state(root)
    return files


def _load_preserved_host_files(root: Path) -> dict[str, dict[str, Any]]:
    _, _, _, preserved = _load_managed_host_state(root)
    return preserved


def _is_stage2_start_pending(root: Path) -> bool:
    """Return True if ``managed-host-files.json`` marks Stage 2 service start pending (D2, R5)."""
    data = _read_managed_host_state_raw(root)
    if data is None:
        return False
    return _marker_is_active(data, "stage2_start_pending", _read_boot_id(root))


def _set_stage2_start_pending(
    root: Path,
    pending: bool,
    *,
    legacy_state_location: bool = False,
) -> None:
    """Update ``stage2_start_pending`` (and its boot id) in ``managed-host-files.json``."""
    target_path = (
        root / _LEGACY_MANAGED_STATE_REL
        if legacy_state_location
        else _resolve_managed_state_path(root)
    )
    data = _read_managed_host_state_raw(root, state_path=target_path)
    if data is None:
        return
    boot_id = _read_boot_id(root)
    new_data = dict(data)
    new_data["stage2_start_pending"] = pending
    if legacy_state_location:
        new_data.pop("pending_boot_ids", None)
    else:
        boot_map = dict(new_data.get("pending_boot_ids") or {})
        if pending and boot_id is not None:
            boot_map["stage2_start_pending"] = boot_id
        else:
            boot_map.pop("stage2_start_pending", None)
        if boot_map:
            new_data["pending_boot_ids"] = boot_map
        else:
            new_data.pop("pending_boot_ids", None)
        if target_path == root / _MANAGED_STATE_REL:
            _ensure_install_state_dir(root)
    if new_data == data:
        return
    payload = (json.dumps(new_data, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(target_path, payload, mode=0o644, uid=0, gid=0, root=root)


def _is_installer_dropin_rel(rel_path: str) -> bool:
    return rel_path.endswith(("/10-silvasonic-station.conf", "/20-silvasonic-ram.conf"))


def _ensure_preserved_dir(root: Path, *, legacy: bool = False) -> Path:
    """Create or tighten preserved-host-files directory to 0700 root:root (F9, R5)."""
    if legacy:
        preserved_dir = root / _LEGACY_PRESERVED_DIR_REL
        _ensure_dir_mode(preserved_dir.parent, mode=0o755, root=root)
    else:
        _ensure_install_state_dir(root)
        preserved_dir = root / _PRESERVED_DIR_REL
    try:
        st: os.stat_result | None = os.lstat(preserved_dir)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise InstallerError(
                EXIT_ERROR, f"refusing non-directory preserved host dir: {preserved_dir}"
            )
    else:
        os.mkdir(preserved_dir, 0o700)
        _fsync_dir(preserved_dir.parent)
    os.chmod(preserved_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(preserved_dir, 0, 0)
    return preserved_dir


def _write_preserved_bytes_strict(
    dest: Path,
    content: bytes,
    *,
    mode: int,
    uid: int,
    gid: int,
) -> None:
    """Atomically write ``content`` to ``dest`` keeping ``mode`` and ``uid:gid``, never wider."""
    clean_mode = mode & 0o777
    # Create strictly owner-only (at most 0600, never wider than clean_mode) so group/other
    # permissions are never exposed before fchown sets the original owner (F9).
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
            if os.geteuid() == 0:
                os.fchown(fh.fileno(), uid, gid)
            os.fchmod(fh.fileno(), clean_mode)
            _fsync_fd(fh.fileno())
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _preserve_pre_existing_host_file(
    root: Path,
    rel_path: str,
    *,
    dry_run: bool,
    actions: list[str] | None,
    allow_dropin: bool = False,
    legacy: bool = False,
) -> dict[str, Any] | None:
    """Snapshot an unmanaged pre-existing file before Stage 2 replaces/removes it (F8, F9)."""
    if not allow_dropin and _is_installer_dropin_rel(rel_path):
        return None
    dest = root / rel_path
    try:
        fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    mode = st.st_mode & 0o777
    uid = st.st_uid
    gid = st.st_gid
    pdir_rel = _LEGACY_PRESERVED_DIR_REL if legacy else _PRESERVED_DIR_REL
    backup_rel = f"{pdir_rel}/{hashlib.sha256(rel_path.encode('utf-8')).hexdigest()}"
    if actions is not None:
        actions.append(f"preserve pre-existing {dest}")
    if not dry_run:
        _ensure_preserved_dir(root, legacy=legacy)
        _write_preserved_bytes_strict(root / backup_rel, raw, mode=mode, uid=uid, gid=gid)
    return {"backup": backup_rel, "mode": mode, "uid": uid, "gid": gid}


def _restore_preserved_host_file(
    root: Path,
    rel_path: str,
    entry: dict[str, Any],
    *,
    dry_run: bool,
    actions: list[str] | None,
    unlink_backup: bool = True,
) -> bool:
    """Restore a previously preserved unmanaged host file back to ``<root>/<rel_path>``."""
    backup_rel = entry.get("backup")
    if not isinstance(backup_rel, str) or not _is_safe_relpath(backup_rel):
        return False
    backup_path = root / backup_rel
    try:
        fd = os.open(backup_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return False
    except OSError:
        os.close(fd)
        return False
    with os.fdopen(fd, "rb") as fh:
        raw = b"" if dry_run else fh.read()
    mode_raw = entry.get("mode")
    mode = (
        (mode_raw & 0o777)
        if isinstance(mode_raw, int) and not isinstance(mode_raw, bool)
        else (st.st_mode & 0o777)
    )
    uid_raw = entry.get("uid")
    gid_raw = entry.get("gid")
    uid = (
        uid_raw
        if isinstance(uid_raw, int) and not isinstance(uid_raw, bool) and uid_raw >= 0
        else st.st_uid
    )
    gid = (
        gid_raw
        if isinstance(gid_raw, int) and not isinstance(gid_raw, bool) and gid_raw >= 0
        else st.st_gid
    )
    dest = root / rel_path
    if actions is not None:
        actions.append(f"restore pre-existing {dest}")
    if not dry_run:
        _ensure_dir_mode(dest.parent, mode=0o755, root=root)
        _write_preserved_bytes_strict(dest, raw, mode=mode, uid=uid, gid=gid)
        if unlink_backup:
            with contextlib.suppress(OSError):
                backup_path.unlink()
    return True


def _unlink_preserved_backup(root: Path, entry: dict[str, Any], *, dry_run: bool) -> None:
    """Remove the backup file backing a ``preserved`` entry once no longer needed."""
    if dry_run:
        return
    backup_rel = entry.get("backup")
    if isinstance(backup_rel, str) and _is_safe_relpath(backup_rel):
        with contextlib.suppress(OSError):
            (root / backup_rel).unlink()


def _cleanup_empty_preserved_dir(root: Path, *, dry_run: bool, legacy: bool = False) -> None:
    pdir_rel = _LEGACY_PRESERVED_DIR_REL if legacy else _PRESERVED_DIR_REL
    preserved_dir = root / pdir_rel
    if not dry_run and preserved_dir.is_dir() and not preserved_dir.is_symlink():
        with contextlib.suppress(OSError):
            if not any(preserved_dir.iterdir()):
                preserved_dir.rmdir()
                _fsync_dir(preserved_dir.parent)


def _reconcile_caddy_after_removal(
    *,
    caddy_touched: bool,
    caddyfile_restored: bool,
    dry_run: bool,
    actions: list[str] | None,
) -> None:
    """Reload active Caddy onto a restored package Caddyfile, or stop it if none remains (L1)."""
    if not caddy_touched:
        return
    if not _is_systemd_unit_active("caddy.service"):
        return
    if caddyfile_restored:
        if actions is not None:
            actions.append("run systemctl reload-or-restart caddy.service")
        if not dry_run:
            _run_tool(["systemctl", "reload-or-restart", "caddy.service"], check=False)
    else:
        if actions is not None:
            actions.append("run systemctl stop caddy.service")
        if not dry_run:
            _run_tool(["systemctl", "stop", "caddy.service"], check=False)


def _active_preserved_systemd_units(
    preserved: dict[str, dict[str, Any]],
    candidate_rels: list[str] | set[str],
) -> list[str]:
    """Return sorted relative paths of preserved top-level units currently active (R2 F7)."""
    active: list[str] = []
    for rel in sorted(set(candidate_rels)):
        if (
            rel in preserved
            and _is_top_level_systemd_unit(rel)
            and _is_systemd_unit_active(Path(rel).name)
        ):
            active.append(rel)
    return active


def _restart_restored_preserved_units(
    active_preserved_rels: list[str],
    restored_rels: set[str],
    *,
    dry_run: bool,
    actions: list[str] | None,
) -> None:
    """Restart preserved foreign units that were active before ``silvasonic.target`` stopped."""
    for rel in active_preserved_rels:
        if rel not in restored_rels:
            continue
        unit_name = Path(rel).name
        if actions is not None:
            actions.append(f"run systemctl restart {unit_name}")
        if not dry_run:
            _run_tool(["systemctl", "restart", unit_name], check=False)


def _is_journald_host_rel(rel_path: str) -> bool:
    return rel_path.startswith(f"{_JOURNALD_DIR_REL}/")


def _is_caddy_host_rel(rel_path: str) -> bool:
    return rel_path.startswith(("etc/caddy/", "etc/systemd/system/caddy.service.d/"))


def _managed_dropin_dirs(paths: set[str]) -> set[str]:
    dirs: set[str] = set()
    for rel in paths:
        if rel.startswith("etc/systemd/system/") and rel.endswith(".conf"):
            parent = str(Path(rel).parent)
            if parent.endswith(".d"):
                dirs.add(parent)
    return dirs


def apply_host_files(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    dry_run: bool = False,
    actions: list[str] | None = None,
    release_id_override: str | None = None,
    source_files: dict[str, bytes] | None = None,
    stage2: bool | None = None,
    changes_out: dict[str, Any] | None = None,
    mark_stage2_start_pending: bool = False,
    caddy_version: tuple[int, int, int] | None = None,
    legacy_state_location: bool = False,
) -> bool:
    """Apply host files from the release ``current`` points to (P-4, S11-4).

    Called identically by ``install`` and ``rollback``: copies systemd units,
    slices, udev rules, tmpfiles entries, and (for Stage 2 releases) Stage 2
    units (including ``silvasonic-memory-class.service``), Caddyfile,
    Caddy/journald drop-ins, and deviating-host station drop-ins from
    ``current`` into ``/etc``, removes previously managed host files absent
    from that release (including legacy ``20-silvasonic-ram.conf`` on upgrade
    to P6b while preserving it in ``preserved-host-files`` for rollback to a
    pre-P6b Stage 2 release, plus stale Stage 1 home-path Recorder drop-ins),
    ensures the fresh Stage 2 encryption key (0600 root:root, never
    overwriting), and reloads systemd, udev, ``systemd-tmpfiles --create``,
    and ``systemd-journald`` when its drop-in changed (never ``udevadm trigger``).

    When ``dry_run=True``, ``release_id_override`` / ``source_files`` let
    ``install`` and ``rollback`` preview the exact target release's actions
    without modifying ``current`` or ``/opt``.

    Returns ``True`` if any host file was created, modified, or removed.
    """
    if source_files is not None:
        current_id = release_id_override or _read_symlink_release(root, _CURRENT_REL)
        if current_id is None:
            raise InstallerError(EXIT_PRECONDITION, f"{root / _CURRENT_REL} symlink does not exist")
        if stage2 is None:
            raw_mf = source_files.get("manifest.json")
            if raw_mf is not None:
                try:
                    mf_doc = json.loads(raw_mf.decode("utf-8"))
                    is_stage2 = isinstance(mf_doc, dict) and is_stage2_manifest(mf_doc)
                except (UnicodeDecodeError, json.JSONDecodeError) as _exc:
                    is_stage2 = False
            else:
                is_stage2 = False
        else:
            is_stage2 = stage2
        effective_caddy_version = caddy_version
        if is_stage2 and effective_caddy_version is None:
            caddy_exec_path = _resolve_caddy_binary_path_from_mapping(source_files, root=root)
            effective_caddy_version, _ = _check_caddy_version(root, caddy_exec_path)
        desired = _desired_host_files_from_mapping(
            source_files,
            env,
            owner,
            stage2=is_stage2,
            caddy_version=effective_caddy_version,
        )
    else:
        current_id = (
            release_id_override
            if release_id_override is not None
            else _read_symlink_release(root, _CURRENT_REL)
        )
        if current_id is None:
            raise InstallerError(EXIT_PRECONDITION, f"{root / _CURRENT_REL} symlink does not exist")
        release_dir = root / _RELEASES_REL / current_id
        if not release_dir.is_dir():
            raise InstallerError(EXIT_ERROR, f"current release directory missing: {release_dir}")
        is_stage2 = is_stage2_release_dir(release_dir) if stage2 is None else stage2
        effective_caddy_version = caddy_version
        if is_stage2 and effective_caddy_version is None:
            caddy_exec_path = _resolve_caddy_binary_path_from_release(release_dir, root=root)
            effective_caddy_version, _ = _check_caddy_version(root, caddy_exec_path)
        desired = _desired_host_files(
            release_dir,
            env,
            owner,
            stage2=is_stage2,
            caddy_version=effective_caddy_version,
        )

    if not dry_run and not legacy_state_location:
        _migrate_legacy_records_to_install_dir(root, actions=actions)

    (
        prev_files,
        previous_reloads_pending,
        previous_journald_pending,
        preserved_before,
    ) = _load_managed_host_state(root)
    previous_managed = set(prev_files)
    obsolete = sorted(previous_managed - set(desired))
    updated_preserved: dict[str, dict[str, Any]] = dict(preserved_before)

    encryption_key_path: Path | None = None
    encryption_key_created = False
    if is_stage2:
        encryption_key_path, encryption_key_created = _ensure_encryption_key(
            root, dry_run=dry_run, actions=actions
        )

    files_to_write: list[tuple[str, Path, bytes]] = []
    for rel_path in sorted(desired):
        dest = root / rel_path
        content = desired[rel_path]
        needs_write = True
        if dest.is_file() and not dest.is_symlink():
            try:
                if dest.read_bytes() == content and (dest.stat().st_mode & 0o777) == 0o644:
                    needs_write = False
            except OSError as _exc:
                needs_write = True
        if needs_write:
            files_to_write.append((rel_path, dest, content))

    has_memory_class = is_stage2 and f"etc/systemd/system/{_MEMORY_CLASS_UNIT}" in desired
    files_to_remove: list[tuple[str, Path]] = []
    files_to_restore: list[tuple[str, dict[str, Any]]] = []
    kept_legacy_ram_dropins: set[str] = set()
    discarded_preserved_entries: list[tuple[str, dict[str, Any]]] = []

    for rel_path in obsolete:
        if _is_legacy_ram_dropin_rel(rel_path):
            if is_stage2 and not has_memory_class:
                worker_rel = f"etc/systemd/system/{Path(rel_path).parent.name[:-2]}"
                if worker_rel in desired:
                    if rel_path in updated_preserved:
                        files_to_restore.append((rel_path, updated_preserved[rel_path]))
                        kept_legacy_ram_dropins.add(rel_path)
                        continue
                    target = root / rel_path
                    if target.is_file() and not target.is_symlink():
                        kept_legacy_ram_dropins.add(rel_path)
                        continue
            target = root / rel_path
            if target.exists() or target.is_symlink():
                files_to_remove.append((rel_path, target))
            continue
        if rel_path in updated_preserved:
            files_to_restore.append((rel_path, updated_preserved[rel_path]))
        else:
            target = root / rel_path
            if target.exists() or target.is_symlink():
                files_to_remove.append((rel_path, target))

    # ADR-0056 §2.7 (P6b R4): legacy 20-silvasonic-ram.conf transition inside the existing
    # managed-host-files / preserved-host-files transaction:
    # - Upgrading to a P6b+ release (has_memory_class): preserve any existing 20-silvasonic-ram.conf
    #   for rollback to a pre-P6b release, then remove it from /etc (and rmdir empty .d dir).
    # - Rolling back to a pre-P6b Stage 2 release (is_stage2 and not has_memory_class): restore any
    #   preserved 20-silvasonic-ram.conf into /etc and keep it tracked in managed-host-files.json.
    # - Rolling back to Stage 1 (not is_stage2): discard any preserved 20-silvasonic-ram.conf.
    queued_restore_set = {rel for rel, _ in files_to_restore}
    queued_remove_set = {rel for rel, _ in files_to_remove}
    if is_stage2 and has_memory_class:
        for ram_rel in _LEGACY_RAM_DROPIN_RELS:
            target = root / ram_rel
            if target.exists() or target.is_symlink():
                if ram_rel not in updated_preserved:
                    snap = _preserve_pre_existing_host_file(
                        root,
                        ram_rel,
                        dry_run=dry_run,
                        actions=actions,
                        allow_dropin=True,
                        legacy=legacy_state_location,
                    )
                    if snap is not None:
                        updated_preserved[ram_rel] = snap
                if ram_rel not in queued_remove_set:
                    files_to_remove.append((ram_rel, target))
                    queued_remove_set.add(ram_rel)
    elif is_stage2 and not has_memory_class:
        for ram_rel in _LEGACY_RAM_DROPIN_RELS:
            worker_rel = f"etc/systemd/system/{Path(ram_rel).parent.name[:-2]}"
            if worker_rel in desired and ram_rel in updated_preserved:
                if ram_rel not in queued_restore_set:
                    files_to_restore.append((ram_rel, updated_preserved[ram_rel]))
                    queued_restore_set.add(ram_rel)
                kept_legacy_ram_dropins.add(ram_rel)
    else:
        for ram_rel in _LEGACY_RAM_DROPIN_RELS:
            if ram_rel in updated_preserved:
                discarded_preserved_entries.append((ram_rel, updated_preserved[ram_rel]))

    # On rollback to Stage 1, restore preserved files that Stage 2 removed without managing —
    # EXCEPT preserved Stage 1 Recorder drop-ins that remain stale against the present
    # station.env (keep those in preserved-host-files and report them in warnings, L1) and
    # EXCEPT legacy Stage 2 20-silvasonic-ram.conf (discarded above).
    host_warnings: list[str] = []
    if not is_stage2:
        for rel_path in sorted(set(updated_preserved) - set(desired)):
            if rel_path in queued_restore_set or _is_legacy_ram_dropin_rel(rel_path):
                continue
            entry = updated_preserved[rel_path]
            if _is_preserved_stale_stage1_dropin(root, rel_path, entry, env):
                warn = (
                    f"kept preserved stale Stage 1 drop-in {rel_path} "
                    f"(backup: {entry.get('backup')}) out of /etc because it conflicts "
                    f"with current SILVASONIC_DATA_ROOT={env.data_root}"
                )
                host_warnings.append(warn)
                if actions is not None:
                    actions.append(f"warning: {warn}")
                continue
            files_to_restore.append((rel_path, entry))
            queued_restore_set.add(rel_path)
    files_to_restore.sort(key=lambda item: item[0])

    # Preserve any unmanaged pre-existing file (e.g. prototype silvasonic-network-helper.service
    # or Debian's /etc/caddy/Caddyfile) even when byte-identical to the shipped file (H1, L1, F3).
    if is_stage2:
        for rel_path in sorted(desired):
            if rel_path not in previous_managed and rel_path not in updated_preserved:
                snap = _preserve_pre_existing_host_file(
                    root,
                    rel_path,
                    dry_run=dry_run,
                    actions=actions,
                    legacy=legacy_state_location,
                )
                if snap is not None:
                    updated_preserved[rel_path] = snap

    stale_stage1_dropins: list[Path] = []
    if is_stage2:
        already_removing = {t for _, t in files_to_remove}
        for stale in _find_stale_stage1_recorder_dropins(root, env):
            if stale not in already_removing:
                stale_rel = stale.relative_to(root).as_posix()
                if stale_rel not in updated_preserved:
                    snap = _preserve_pre_existing_host_file(
                        root,
                        stale_rel,
                        dry_run=dry_run,
                        actions=actions,
                        allow_dropin=True,
                        legacy=legacy_state_location,
                    )
                    if snap is not None:
                        updated_preserved[stale_rel] = snap
                stale_stage1_dropins.append(stale)

    obsolete_rels = [r for r, _ in files_to_remove] + [r for r, _ in files_to_restore]
    journald_changed = any(_is_journald_host_rel(r) for r, _, _ in files_to_write) or any(
        _is_journald_host_rel(r) for r in obsolete_rels
    )
    caddy_changed = any(_is_caddy_host_rel(r) for r, _, _ in files_to_write) or any(
        _is_caddy_host_rel(r) for r in obsolete_rels
    )

    runtime_mem_cleared = False
    if not has_memory_class:
        runtime_mem_cleared = _clear_worker_runtime_memory_properties(
            root, dry_run=dry_run, actions=actions
        )

    files_changed = bool(
        files_to_write
        or files_to_remove
        or files_to_restore
        or stale_stage1_dropins
        or runtime_mem_cleared
    )
    need_reload = files_changed or previous_reloads_pending
    need_journald_restart = journald_changed or previous_journald_pending
    prev_start_pending = _is_stage2_start_pending(root) if is_stage2 else False
    next_start_pending = (
        bool(mark_stage2_start_pending or files_changed or prev_start_pending)
        if is_stage2
        else False
    )

    # O-1: refuse any symlink at tmpfiles-managed paths beneath data_root before mutating disk.
    for rel in sorted(desired):
        if rel.startswith("etc/tmpfiles.d/"):
            _check_no_tmpfiles_data_symlinks(root, desired[rel], env.data_root)

    # Record the union of previously managed and desired files (plus reloads_pending and preserved
    # originals) BEFORE the first write so any rollback, retry, or uninstall knows every host file
    # written, restores any pre-existing foreign file, and re-runs pending reloads on retry.
    # Stage 1 keeps its exact base keys and order (never writes stage2_start_pending, D2).
    boot_id = None if legacy_state_location else _read_boot_id(root)
    state_path = root / (_LEGACY_MANAGED_STATE_REL if legacy_state_location else _MANAGED_STATE_REL)
    union_managed = sorted(previous_managed | set(desired) | kept_legacy_ram_dropins)
    pre_state_obj: dict[str, Any] = {
        "release": current_id,
        "files": union_managed,
        "reloads_pending": need_reload,
    }
    if need_journald_restart:
        pre_state_obj["journald_reload_pending"] = True
    if is_stage2:
        pre_state_obj["stage2_start_pending"] = next_start_pending
    if not legacy_state_location and boot_id is not None:
        pre_boot_ids: dict[str, str] = {}
        if need_reload:
            pre_boot_ids["reloads_pending"] = boot_id
        if need_journald_restart:
            pre_boot_ids["journald_reload_pending"] = boot_id
        if is_stage2 and next_start_pending:
            pre_boot_ids["stage2_start_pending"] = boot_id
        if pre_boot_ids:
            pre_state_obj["pending_boot_ids"] = pre_boot_ids
    if updated_preserved:
        pre_state_obj["preserved"] = updated_preserved
    pre_state_payload = (json.dumps(pre_state_obj, indent=2) + "\n").encode("utf-8")
    if not dry_run and (
        need_reload or not state_path.is_file() or state_path.read_bytes() != pre_state_payload
    ):
        if not legacy_state_location:
            _ensure_install_state_dir(root)
        _atomic_write_bytes(state_path, pre_state_payload, mode=0o644, uid=0, gid=0, root=root)

    for _rel_path, dest, content in files_to_write:
        if actions is not None:
            actions.append(f"write {dest}")
        if not dry_run:
            _atomic_write_bytes(dest, content, mode=0o644, uid=0, gid=0, root=root)

    for _rel_path, target in files_to_remove:
        if actions is not None:
            actions.append(f"remove {target}")
        if not dry_run:
            target.unlink()

    restored_rels: set[str] = set()
    final_preserved = dict(updated_preserved)
    backups_to_unlink_after_commit: list[dict[str, Any]] = []
    for rel_path, entry in files_to_restore:
        if _restore_preserved_host_file(
            root, rel_path, entry, dry_run=dry_run, actions=actions, unlink_backup=False
        ):
            restored_rels.add(rel_path)
            final_preserved.pop(rel_path, None)
            backups_to_unlink_after_commit.append(entry)
        else:
            target = root / rel_path
            if (
                rel_path in previous_managed
                and rel_path not in kept_legacy_ram_dropins
                and (target.exists() or target.is_symlink())
            ):
                if actions is not None:
                    actions.append(f"remove {target}")
                if not dry_run:
                    target.unlink()
            if rel_path in kept_legacy_ram_dropins and not (
                target.is_file() and not target.is_symlink()
            ):
                kept_legacy_ram_dropins.discard(rel_path)
            final_preserved.pop(rel_path, None)
    for rel_path, entry in discarded_preserved_entries:
        final_preserved.pop(rel_path, None)
        backups_to_unlink_after_commit.append(entry)

    for stale in stale_stage1_dropins:
        if actions is not None:
            actions.append(f"remove stale Stage 1 drop-in {stale}")
        if not dry_run:
            stale.unlink()

    # Remove empty drop-in directories whose managed drop-ins are no longer shipped.
    desired_dropin_dirs = (
        _managed_dropin_dirs(set(desired))
        | _managed_dropin_dirs(restored_rels)
        | _managed_dropin_dirs(kept_legacy_ram_dropins)
    )
    candidate_dropin_dirs = (
        _managed_dropin_dirs(previous_managed)
        | _managed_dropin_dirs({rel for rel, _ in files_to_remove})
        | {_DROPIN_DIR_REL}
    )
    for rel_dir in sorted(candidate_dropin_dirs - desired_dropin_dirs):
        dropin_dir = root / rel_dir
        if dropin_dir.is_dir() and not dropin_dir.is_symlink():
            try:
                if not any(dropin_dir.iterdir()):
                    if actions is not None:
                        actions.append(f"rmdir {dropin_dir}")
                    if not dry_run:
                        dropin_dir.rmdir()
            except OSError as _exc:
                pass

    final_state_obj: dict[str, Any] = {
        "release": current_id,
        "files": sorted(set(desired) | kept_legacy_ram_dropins),
        "reloads_pending": False,
    }
    if is_stage2:
        final_state_obj["stage2_start_pending"] = next_start_pending
    if not legacy_state_location and boot_id is not None and is_stage2 and next_start_pending:
        final_state_obj["pending_boot_ids"] = {"stage2_start_pending": boot_id}
    if final_preserved:
        final_state_obj["preserved"] = final_preserved
    state_payload = (json.dumps(final_state_obj, indent=2) + "\n").encode("utf-8")
    sysusers_entries = sorted(rel for rel in desired if rel.startswith(f"{_SYSUSERS_DIR_REL}/"))
    tmpfiles_entries = sorted(rel for rel in desired if rel.startswith("etc/tmpfiles.d/"))
    if need_reload:
        if actions is not None:
            for rel in sysusers_entries:
                actions.append(f"run systemd-sysusers {root / rel}")
            actions.append("run systemctl daemon-reload")
            actions.append("run udevadm control --reload")
            for rel in tmpfiles_entries:
                actions.append(f"run systemd-tmpfiles --create {root / rel}")
            if need_journald_restart:
                actions.append("run systemctl restart systemd-journald")

        if not dry_run:
            for rel in sysusers_entries:
                _run_tool(["systemd-sysusers", str(root / rel)])
            _run_tool(["systemctl", "daemon-reload"])
            _run_tool(["udevadm", "control", "--reload"])
            for rel in tmpfiles_entries:
                _run_tool(["systemd-tmpfiles", "--create", str(root / rel)])
            if need_journald_restart:
                _run_tool(["systemctl", "restart", "systemd-journald"])

    caddy_removed_or_restored = any(_is_caddy_host_rel(r) for r in obsolete_rels)
    if not is_stage2 and caddy_removed_or_restored:
        _reconcile_caddy_after_removal(
            caddy_touched=True,
            caddyfile_restored="etc/caddy/Caddyfile" in restored_rels,
            dry_run=dry_run,
            actions=actions,
        )

    if not state_path.is_file() or state_path.read_bytes() != state_payload:
        if actions is not None:
            actions.append(f"write {state_path}")
        if not dry_run:
            if not legacy_state_location:
                _ensure_install_state_dir(root)
            _atomic_write_bytes(state_path, state_payload, mode=0o644, uid=0, gid=0, root=root)

    # Remove preserved backup files only AFTER final_state_obj is committed so a crash before
    # commit still finds the backup on retry or rollback.
    for entry in backups_to_unlink_after_commit:
        _unlink_preserved_backup(root, entry, dry_run=dry_run)
    _cleanup_empty_preserved_dir(root, dry_run=dry_run, legacy=legacy_state_location)

    if changes_out is not None:
        changes_out["files_changed"] = files_changed
        changes_out["caddy_changed"] = caddy_changed
        changes_out["caddyfile_restored"] = "etc/caddy/Caddyfile" in restored_rels
        changes_out["restored_host_files"] = sorted(restored_rels)
        changes_out["journald_changed"] = journald_changed
        changes_out["stage2"] = is_stage2
        if encryption_key_path is not None:
            changes_out["encryption_key_path"] = str(encryption_key_path)
            changes_out["encryption_key_created"] = encryption_key_created
        if host_warnings:
            changes_out["warnings"] = host_warnings

    return need_reload


def _remove_all_managed_host_files(
    root: Path,
    *,
    actions: list[str] | None = None,
    restored_out: list[str] | None = None,
) -> list[str]:
    """Remove every tracked host file outside ``/opt`` (restoring preserved originals)."""
    managed, _, _, preserved = _load_managed_host_state(root)
    managed_set = set(managed)
    removed: list[str] = []
    restored: list[str] = []
    journald_removed = False
    runtime_mem_cleared = _clear_worker_runtime_memory_properties(
        root, dry_run=False, actions=actions
    )
    for rel in sorted(managed_set | set(preserved)):
        if _is_legacy_ram_dropin_rel(rel):
            if rel in preserved:
                _unlink_preserved_backup(root, preserved[rel], dry_run=False)
            target = root / rel
            if target.exists() or target.is_symlink():
                if actions is not None:
                    actions.append(f"remove {target}")
                removed.append(rel)
                with contextlib.suppress(OSError):
                    target.unlink()
            continue
        if rel in preserved and _restore_preserved_host_file(
            root, rel, preserved[rel], dry_run=False, actions=actions
        ):
            restored.append(rel)
            if _is_journald_host_rel(rel):
                journald_removed = True
            continue
        if rel not in managed_set:
            continue
        target = root / rel
        if target.exists() or target.is_symlink():
            if actions is not None:
                actions.append(f"remove {target}")
            removed.append(rel)
            if _is_journald_host_rel(rel):
                journald_removed = True
            with contextlib.suppress(OSError):
                target.unlink()
    _cleanup_empty_preserved_dir(root, dry_run=False, legacy=False)
    _cleanup_empty_preserved_dir(root, dry_run=False, legacy=True)
    for rel_dir in sorted(
        _managed_dropin_dirs(set(managed) | set(_LEGACY_RAM_DROPIN_RELS)) | {_DROPIN_DIR_REL}
    ):
        dropin_dir = root / rel_dir
        if dropin_dir.is_dir() and not dropin_dir.is_symlink():
            with contextlib.suppress(OSError):
                if not any(dropin_dir.iterdir()):
                    if actions is not None:
                        actions.append(f"rmdir {dropin_dir}")
                    dropin_dir.rmdir()
    for state_rel in (_MANAGED_STATE_REL, _SWITCH_RECORD_REL, _LEGACY_MANAGED_STATE_REL):
        state_path = root / state_rel
        if state_path.exists() or state_path.is_symlink():
            if actions is not None:
                actions.append(f"remove {state_path}")
            with contextlib.suppress(OSError):
                state_path.unlink()
                _fsync_dir(state_path.parent)
    _cleanup_empty_install_state_dir(root, dry_run=False)
    if removed or restored or runtime_mem_cleared:
        if actions is not None:
            actions.append("run systemctl daemon-reload")
            actions.append("run udevadm control --reload")
            if journald_removed:
                actions.append("run systemctl restart systemd-journald")
        _run_tool(["systemctl", "daemon-reload"], check=False)
        _run_tool(["udevadm", "control", "--reload"], check=False)
        if journald_removed:
            _run_tool(["systemctl", "restart", "systemd-journald"], check=False)
    caddy_touched = any(_is_caddy_host_rel(rel) for rel in removed) or any(
        _is_caddy_host_rel(rel) for rel in restored
    )
    _reconcile_caddy_after_removal(
        caddy_touched=caddy_touched,
        caddyfile_restored="etc/caddy/Caddyfile" in restored,
        dry_run=False,
        actions=actions,
    )
    if restored_out is not None:
        restored_out.extend(restored)
    return removed


def _list_recorder_units(*, states: str = "active") -> list[str]:
    """Return sorted names of ``silvasonic-recorder@*.service`` units matching ``states``."""
    proc = _run_tool(
        [
            "systemctl",
            "list-units",
            "--type=service",
            f"--state={states}",
            "--no-legend",
            "--no-pager",
            "--plain",
            _RECORDER_UNIT_GLOB,
        ],
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise InstallerError(
            EXIT_ERROR,
            f"systemctl list-units failed (exit {proc.returncode}): {detail}",
        )
    units: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("silvasonic-recorder@") and parts[0].endswith(".service"):
            units.append(parts[0])
    return sorted(set(units))


def _list_active_recorder_units() -> list[str]:
    """Return sorted names of currently active ``silvasonic-recorder@*.service`` units."""
    return _list_recorder_units(states="active")


def _instance_from_unit(unit: str) -> str:
    return unit.removeprefix("silvasonic-recorder@").removesuffix(".service")


def _unit_main_pid(unit: str) -> int:
    proc = _run_tool(["systemctl", "show", "-p", "MainPID", "--value", unit], check=False)
    if proc.returncode != 0:
        return 0
    raw = proc.stdout.strip()
    return int(raw) if raw.isdigit() else 0


def _read_proc_exe(root: Path, pid: int) -> str | None:
    if pid <= 0:
        return None
    exe_link = root / "proc" / str(pid) / "exe"
    try:
        return os.readlink(exe_link)
    except OSError as _exc:
        return None


def _exe_in_release(root: Path, exe_path: str | None, release_id: str) -> bool:
    """Return True iff ``exe_path`` (resolved) lies inside ``releases/<release_id>/``."""
    if not exe_path or exe_path.endswith(" (deleted)"):
        return False
    expected_prefixes = {
        str((root / _RELEASES_REL / release_id).resolve()) + "/",
        f"/opt/silvasonic/releases/{release_id}/",
    }
    candidates = [exe_path]
    p = Path(exe_path)
    if p.exists():
        with contextlib.suppress(OSError):
            candidates.append(str(p.resolve()))
    return any(cand.startswith(prefix) for cand in candidates for prefix in expected_prefixes)


_RECORDER_CHECK_MOD_NAME = "_silvasonic_recorder_check"


def _load_recorder_check_module(
    root: Path | None = None,
    release_id: str | None = None,
    *,
    fallback_release_id: str | None = None,
) -> Any:
    """Load the shared ``deploy/native/recorder_check.py`` module cleanly under ``python3 -I``.

    Search order:
    1. Sibling ``recorder_check.py`` next to this ``install.py`` (standard repo/bundle layout).
    2. ``<root>/opt/silvasonic/releases/<release_id>/deploy/native/recorder_check.py`` when
       ``install.py`` was staged standalone and the target release is already unpacked.
    3. ``<root>/opt/silvasonic/current/deploy/native/recorder_check.py`` if ``current`` exists.
    4. ``<root>/opt/silvasonic/releases/<fallback_release_id>/deploy/native/recorder_check.py``
       (for example, the release being rolled back from when rolling back to a pre-helper release).
    5. ``<root>/opt/silvasonic/previous/deploy/native/recorder_check.py`` if ``previous`` exists.
    6. An already-loaded module in ``sys.modules`` from earlier in the same installer process.
    """
    candidates: list[Path] = [Path(__file__).resolve().with_name("recorder_check.py")]
    if root is not None:
        if release_id:
            candidates.append(
                root / _RELEASES_REL / release_id / "deploy" / "native" / "recorder_check.py"
            )
        candidates.append(root / _CURRENT_REL / "deploy" / "native" / "recorder_check.py")
        if fallback_release_id and fallback_release_id != release_id:
            candidates.append(
                root
                / _RELEASES_REL
                / fallback_release_id
                / "deploy"
                / "native"
                / "recorder_check.py"
            )
        candidates.append(root / _PREVIOUS_REL / "deploy" / "native" / "recorder_check.py")

    script_path: Path | None = None
    for cand in candidates:
        if cand.is_file():
            script_path = cand.resolve()
            break
    existing = sys.modules.get(_RECORDER_CHECK_MOD_NAME)
    if script_path is None:
        if existing is not None:
            return existing
        searched = ", ".join(str(c) for c in candidates)
        raise InstallerError(
            EXIT_ERROR,
            f"cannot locate shared recorder_check.py helper (searched: {searched})",
        )

    _verify_root_only_writable(script_path, label="recorder_check.py")
    if existing is not None:
        mod_file = getattr(existing, "__file__", None)
        if mod_file and Path(mod_file).resolve() == script_path:
            return existing

    spec = importlib.util.spec_from_file_location(_RECORDER_CHECK_MOD_NAME, script_path)
    if spec is None or spec.loader is None:
        raise InstallerError(EXIT_ERROR, f"cannot load shared helper at {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_RECORDER_CHECK_MOD_NAME] = module
    prev_dwb = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        if __name__ != "__main__":
            sys.dont_write_bytecode = prev_dwb
    return module


def _unit_matches_release(root: Path, env: StationEnv, unit: str, release_id: str) -> bool:
    """Return True iff active ``unit`` already runs ``release_id`` (recording or standby)."""
    if not _is_systemd_unit_active(unit):
        return False
    pid = _unit_main_pid(unit)
    exe = _read_proc_exe(root, pid)
    if not _exe_in_release(root, exe, release_id):
        return False
    instance_id = _instance_from_unit(unit)
    status_path = under_root(root, env.runtime_path) / instance_id / "status.json"
    doc, _st, _err = read_and_validate_status(status_path, expected_instance_id=instance_id)
    if doc is None or doc.get("version") != release_id:
        return False
    rec = doc.get("recorder")
    return isinstance(rec, dict) and rec.get("state") in ("recording", "standby")


def _release_from_exe(root: Path, exe_path: str | None) -> str | None:
    if not exe_path:
        return None
    cleaned = exe_path.removesuffix(" (deleted)")
    for base in (str((root / _RELEASES_REL).resolve()), "/opt/silvasonic/releases"):
        prefix = base.rstrip("/") + "/"
        if cleaned.startswith(prefix):
            rest = cleaned[len(prefix) :]
            return rest.split("/", 1)[0]
    return None


MAX_STATUS_BYTES = 64 * 1024


def _read_status_file_safe(
    status_path: Path,
) -> tuple[bytes | None, os.stat_result | None, str | None]:
    """Read ``status_path`` following ``service-status`` contract §2 safety limits.

    Opens the instance directory with ``O_DIRECTORY | O_NOFOLLOW`` and the file
    relative to it with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC``,
    checks ``fstat`` for a regular file at most ``MAX_STATUS_BYTES`` (64 KiB),
    and returns the bytes and ``fstat`` metadata from that single descriptor.
    """
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        dir_fd = os.open(status_path.parent, dir_flags)
    except FileNotFoundError:
        return None, None, "status_file_missing"
    except OSError as exc:
        return None, None, f"status_unreadable ({exc})"
    try:
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(status_path.name, file_flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return None, None, "status_file_missing"
        except OSError as exc:
            return None, None, f"status_unreadable ({exc})"
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None, None, "status_not_regular_file"
            if st.st_size > MAX_STATUS_BYTES:
                return None, None, f"status_too_large ({st.st_size} > {MAX_STATUS_BYTES})"
            chunks: list[bytes] = []
            remaining = MAX_STATUS_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > MAX_STATUS_BYTES:
                return None, None, f"status_too_large ({len(raw)} > {MAX_STATUS_BYTES})"
            return raw, st, None
        except OSError as exc:
            return None, None, f"status_unreadable ({exc})"
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def read_and_validate_status(
    status_path: Path,
    *,
    expected_instance_id: str | None = None,
) -> tuple[dict[str, Any] | None, os.stat_result | None, str | None]:
    """Read and validate one ``status.json`` against the ``service-status`` contract."""
    raw, st, err = _read_status_file_safe(status_path)
    if raw is None or st is None:
        return None, None, err or "status_unreadable"
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, None, f"status_unreadable ({exc})"
    if not isinstance(doc, dict):
        return None, st, f"status_not_json_object (got {type(doc).__name__})"
    cv = doc.get("contract_version", 1)
    if isinstance(cv, bool) or not isinstance(cv, int) or cv < 1 or cv > _MAX_CONTRACT_VERSION:
        return None, st, f"status_invalid_contract_version ({cv!r})"
    ts = doc.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None, st, f"status_invalid_timestamp ({ts!r})"
    interval_raw = doc.get("interval_s")
    if interval_raw is not None and (
        isinstance(interval_raw, bool)
        or not isinstance(interval_raw, (int, float))
        or not math.isfinite(interval_raw)
        or interval_raw <= 0
    ):
        return None, st, f"status_invalid_interval_s ({interval_raw!r})"
    if expected_instance_id is not None:
        actual_inst = doc.get("instance_id")
        if not isinstance(actual_inst, str) or actual_inst != expected_instance_id:
            return (
                None,
                st,
                "status_instance_id_mismatch "
                f"(got={actual_inst!r}, expected={expected_instance_id!r})",
            )
    return doc, st, None


def _verify_restarted_unit_with_state(
    root: Path,
    env: StationEnv,
    unit: str,
    release_id: str,
    *,
    before_mtime_ns: int,
    before_wall_s: float,
    timeout_s: float,
    before_state: Any | None = None,
    fallback_release_id: str | None = None,
) -> tuple[bool, str, str | None]:
    """Wait up to ``timeout_s`` for a restarted Recorder to satisfy the shared recording check."""
    rc_mod = _load_recorder_check_module(
        root=root, release_id=release_id, fallback_release_id=fallback_release_id
    )
    instance_id = _instance_from_unit(unit)
    status_path = under_root(root, env.runtime_path) / instance_id / "status.json"
    config_path = under_root(root, env.data_root) / "config" / "recorder" / f"{instance_id}.json"
    effective_timeout_s = rc_mod.effective_recorder_check_timeout_s(timeout_s, config_path)
    ok, reason, _rec_ts, obs_state = rc_mod.verify_recorder_after_switch(
        unit=unit,
        instance_id=instance_id,
        status_path=status_path,
        expected_release=release_id,
        before_mtime_ns=before_mtime_ns,
        switch_wall_s=before_wall_s,
        timeout_s=effective_timeout_s,
        is_unit_active=_is_systemd_unit_active,
        unit_main_pid=_unit_main_pid,
        read_proc_exe=lambda pid: _read_proc_exe(root, pid),
        exe_in_release=lambda exe, rel: _exe_in_release(root, exe, rel),
        read_and_validate_status=lambda p, inst: read_and_validate_status(
            p, expected_instance_id=inst
        ),
        before_state=before_state,
        stale_reason="status_not_updated_after_restart",
        poll_sleep=lambda: time.sleep(_CHECK_POLL_S),
    )
    return bool(ok), str(reason), obs_state


def _verify_restarted_unit(
    root: Path,
    env: StationEnv,
    unit: str,
    release_id: str,
    *,
    before_mtime_ns: int,
    before_wall_s: float,
    timeout_s: float,
    before_state: Any | None = None,
) -> tuple[bool, str]:
    """Wait up to ``timeout_s`` for a restarted Recorder unit to prove the target release."""
    ok, reason, _obs_state = _verify_restarted_unit_with_state(
        root,
        env,
        unit,
        release_id,
        before_mtime_ns=before_mtime_ns,
        before_wall_s=before_wall_s,
        timeout_s=timeout_s,
        before_state=before_state,
    )
    return ok, reason


def _restart_recorders_rolling(
    root: Path,
    env: StationEnv,
    units: list[str],
    release_id: str,
    *,
    check_timeout_s: float,
    dry_run: bool,
    actions: list[str],
    before_states_override: dict[str, Any] | None = None,
    before_states_out: dict[str, Any] | None = None,
    fallback_release_id: str | None = None,
) -> tuple[list[str], tuple[str, str, str | None] | None]:
    """Restart ``units`` one at a time, checking each before the next (P-5).

    Returns ``(attempted_units, failure)`` where ``failure`` is ``None`` on
    success or ``(unit_name, failing_check_reason, observed_recorder_state)``
    on the first failed check.
    """
    rc_mod = (
        _load_recorder_check_module(
            root=root, release_id=release_id, fallback_release_id=fallback_release_id
        )
        if (units and not dry_run)
        else None
    )
    attempted: list[str] = []
    for unit in units:
        instance_id = _instance_from_unit(unit)
        status_path = under_root(root, env.runtime_path) / instance_id / "status.json"
        before_doc, before_st, _ = read_and_validate_status(
            status_path, expected_instance_id=instance_id
        )
        before_mtime_ns = before_st.st_mtime_ns if before_st is not None else 0
        before_wall_s = time.time()

        before_state: Any = None
        if before_states_override is not None and unit in before_states_override:
            before_state = before_states_override[unit]
        elif rc_mod is not None:
            before_state = rc_mod.capture_pre_switch_state(before_doc)
        if before_states_out is not None and before_state is not None:
            before_states_out[unit] = before_state

        actions.append(f"restart {unit} and verify release {release_id}")
        if dry_run:
            attempted.append(unit)
            continue

        attempted.append(unit)
        proc = _run_tool(["systemctl", "restart", unit], check=False)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            return attempted, (unit, f"restart_failed ({detail})", None)

        ok, reason, obs_state = _verify_restarted_unit_with_state(
            root,
            env,
            unit,
            release_id,
            before_mtime_ns=before_mtime_ns,
            before_wall_s=before_wall_s,
            timeout_s=check_timeout_s,
            before_state=before_state,
            fallback_release_id=fallback_release_id,
        )
        if not ok:
            return attempted, (unit, reason, obs_state)

    return attempted, None


def _is_top_level_systemd_unit(rel_path: str) -> bool:
    """Return True iff ``rel_path`` is a direct unit file under ``etc/systemd/system/``."""
    prefix = "etc/systemd/system/"
    if not rel_path.startswith(prefix) or rel_path.endswith(".conf"):
        return False
    return "/" not in rel_path[len(prefix) :]


_SQLITE_USER_VERSION_HELPER = """
import json, os, sqlite3, stat, sys, urllib.parse

def _main():
    req = json.loads(sys.stdin.read())
    db_path = req["db_path"]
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
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("PRAGMA user_version").fetchone()
        version = int(row[0]) if row is not None else 0
    finally:
        conn.close()
    print(json.dumps({"user_version": version}))

try:
    _main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""

_DB_SET_HOLD_HELPER = """
import contextlib, json, os, secrets, stat, sys

def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def _main():
    req = json.loads(sys.stdin.read())
    journal_path = req["journal_path"]
    target_version = int(req["target_version"])
    desired_hold = bool(req.get("hold", True))
    try:
        st = os.lstat(journal_path)
    except FileNotFoundError:
        print(json.dumps({"updated": False, "seq": None, "hold": desired_hold}))
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"refusing symlink or non-regular journal: {journal_path}")
    with open(journal_path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        raise RuntimeError(f"invalid migration journal document: {journal_path}")
    entries = doc["entries"]
    spent = {
        int(e["spends_seq"])
        for e in entries
        if isinstance(e, dict)
        and e.get("kind") == "restore"
        and isinstance(e.get("spends_seq"), int)
        and not isinstance(e.get("spends_seq"), bool)
    }
    matching = [
        e
        for e in entries
        if isinstance(e, dict)
        and e.get("kind") == "migration"
        and e.get("to_version") == target_version
        and isinstance(e.get("seq"), int)
        and not isinstance(e.get("seq"), bool)
    ]
    if not matching:
        print(json.dumps({"updated": False, "seq": None, "hold": desired_hold}))
        return
    cand = max(matching, key=lambda e: int(e["seq"]))
    cand_seq = int(cand["seq"])
    if cand_seq in spent:
        print(json.dumps({"updated": False, "seq": cand_seq, "spent": True, "hold": desired_hold}))
        return
    if bool(cand.get("hold", False)) is desired_hold:
        print(
            json.dumps(
                {
                    "updated": False,
                    "seq": cand_seq,
                    "hold": desired_hold,
                    "already_held": desired_hold,
                    "already_set": True,
                }
            )
        )
        return
    cand["hold"] = desired_hold
    payload = (json.dumps(doc, indent=2, ensure_ascii=False) + "\\n").encode("utf-8")
    parent = os.path.dirname(journal_path)
    tmp_path = os.path.join(
        parent, f".migration-journal.json.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    )
    replaced = False
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            st.st_mode & 0o777,
        )
        try:
            with os.fdopen(fd, "wb") as out_fh:
                fd = -1
                out_fh.write(payload)
                out_fh.flush()
                os.fsync(out_fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        os.replace(tmp_path, journal_path)
        replaced = True
        _sync_dir(parent)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
    print(json.dumps({"updated": True, "seq": cand_seq, "hold": desired_hold}))

try:
    _main()
except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""

# Legacy fallback helper: stays only for rolling back to a previous release without
# silvasonic-database-recover.service (ADR-0056 §2.4).
_DB_RESTORE_HELPER = """
import contextlib, datetime as dt, json, os, secrets, stat, sys

_CHUNK = 1024 * 1024

def _exists_in_dir(name, dir_fd):
    try:
        os.lstat(name, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return False

def _allocate_set_aside(db_name, dir_fd):
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = f"{db_name}.rollback-{stamp}"
    candidate = base
    counter = 1
    while (
        _exists_in_dir(candidate, dir_fd)
        or _exists_in_dir(candidate + "-wal", dir_fd)
        or _exists_in_dir(candidate + "-shm", dir_fd)
    ):
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate

def _main():
    req = json.loads(sys.stdin.read())
    db_dir = req["db_dir"]
    db_name = req["db_name"]
    backup_name = req["backup_name"]
    for label, val in (("db_name", db_name), ("backup_name", backup_name)):
        if not val or "/" in val or "\\x00" in val or val in (".", ".."):
            raise ValueError(f"invalid {label}: {val!r}")

    dir_fd = os.open(db_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{db_name}.restore.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        orig_gid = None
        orig_mode = 0o644
        if _exists_in_dir(db_name, dir_fd):
            st_db_pre = os.lstat(db_name, dir_fd=dir_fd)
            if stat.S_ISLNK(st_db_pre.st_mode) or not stat.S_ISREG(st_db_pre.st_mode):
                raise RuntimeError(f"refusing non-regular database file: {db_name}")
            orig_gid = st_db_pre.st_gid
            orig_mode = st_db_pre.st_mode & 0o777

        group_preserved = True
        b_fd = os.open(backup_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            b_st = os.fstat(b_fd)
            if not stat.S_ISREG(b_st.st_mode):
                raise RuntimeError(f"backup is not a regular file: {backup_name}")
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                orig_mode & 0o600,
                dir_fd=dir_fd,
            )
            try:
                with os.fdopen(b_fd, "rb") as src_fh, os.fdopen(tmp_fd, "wb") as dst_fh:
                    b_fd = -1
                    tmp_fd = -1
                    while True:
                        chunk = src_fh.read(_CHUNK)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    if orig_gid is not None and os.fstat(dst_fh.fileno()).st_gid != orig_gid:
                        try:
                            os.fchown(dst_fh.fileno(), -1, orig_gid)
                        except PermissionError:
                            group_preserved = False
                    os.fchmod(dst_fh.fileno(), orig_mode)
                    os.fsync(dst_fh.fileno())
            finally:
                if tmp_fd >= 0:
                    os.close(tmp_fd)
        finally:
            if b_fd >= 0:
                os.close(b_fd)

        set_aside_name = _allocate_set_aside(db_name, dir_fd)
        if _exists_in_dir(db_name, dir_fd):
            st_db = os.lstat(db_name, dir_fd=dir_fd)
            if stat.S_ISLNK(st_db.st_mode) or not stat.S_ISREG(st_db.st_mode):
                raise RuntimeError(f"refusing non-regular database file: {db_name}")
            os.rename(db_name, set_aside_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

        set_aside_wal = None
        set_aside_shm = None
        for suffix in ("-wal", "-shm"):
            side = db_name + suffix
            if _exists_in_dir(side, dir_fd):
                st_side = os.lstat(side, dir_fd=dir_fd)
                if stat.S_ISLNK(st_side.st_mode) or not stat.S_ISREG(st_side.st_mode):
                    raise RuntimeError(f"refusing non-regular SQLite sidecar: {side}")
                target_side = set_aside_name + suffix
                os.rename(side, target_side, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                if suffix == "-wal":
                    set_aside_wal = os.path.join(db_dir, target_side)
                else:
                    set_aside_shm = os.path.join(db_dir, target_side)

        os.replace(tmp_name, db_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)

        print(
            json.dumps(
                {
                    "set_aside_path": os.path.join(db_dir, set_aside_name),
                    "set_aside_wal_path": set_aside_wal,
                    "set_aside_shm_path": set_aside_shm,
                    "restored_from": os.path.join(db_dir, backup_name),
                    "orig_gid": orig_gid,
                    "orig_mode": orig_mode,
                    "group_preserved": group_preserved,
                }
            )
        )
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)

try:
    _main()
except (OSError, RuntimeError, ValueError) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""


def _resolve_db_owner(db_path: Path, fallback_owner: OwnerInfo) -> OwnerInfo:
    """Resolve the non-root owner of ``db_path`` from ``lstat().st_uid`` (S11-3)."""
    try:
        st = os.lstat(db_path)
    except OSError as exc:
        raise InstallerError(EXIT_ERROR, f"cannot stat database file {db_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise InstallerError(
            EXIT_PRECONDITION, f"refusing symlink or non-regular database file: {db_path}"
        )
    if st.st_uid == 0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"database file {db_path} is owned by root (uid 0); refusing to operate as root",
        )
    try:
        user_name = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user_name = fallback_owner.user
    if user_name == "root":
        raise InstallerError(
            EXIT_PRECONDITION,
            f"database file {db_path} resolves to user 'root'; refusing",
        )
    try:
        group_name = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group_name = fallback_owner.group
    return OwnerInfo(uid=st.st_uid, gid=st.st_gid, user=user_name, group=group_name)


def _read_sqlite_user_version(db_path: Path, db_owner: OwnerInfo) -> int:
    """Read ``PRAGMA user_version`` strictly via ``runuser -u <db_owner>`` (never as root)."""
    payload = json.dumps({"db_path": str(db_path)})
    proc = _run_tool(
        [
            "runuser",
            "-u",
            db_owner.user,
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            _SQLITE_USER_VERSION_HELPER,
        ],
        check=False,
        input_text=payload,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
        timeout=30.0,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise InstallerError(
            EXIT_ERROR,
            f"failed to read PRAGMA user_version of {db_path} as {db_owner.user}: {detail}",
        )
    try:
        doc = json.loads(proc.stdout.strip())
        version = doc["user_version"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise InstallerError(
            EXIT_ERROR,
            f"malformed PRAGMA user_version output for {db_path}: {proc.stdout!r}",
        ) from exc
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise InstallerError(EXIT_ERROR, f"invalid PRAGMA user_version {version!r} for {db_path}")
    return version


def _parse_migrate_events(stdout: str) -> dict[str, Any]:
    """Extract backup, version, and prune fields from ``silvasonic.core.database.migrate`` JSONL."""
    info: dict[str, Any] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as _exc:
            continue
        if not isinstance(rec, dict):
            continue
        event = rec.get("event")
        if event == "migrate.backup_written" and isinstance(rec.get("backup"), str):
            info["backup_path"] = rec["backup"]
        elif event == "migrate.backups_pruned" and isinstance(rec.get("removed"), list):
            info["pruned_backups"] = [str(p) for p in rec["removed"]]
        elif event == "migrate.set_aside_pruned" and isinstance(rec.get("removed"), list):
            info["pruned_set_aside"] = [str(p) for p in rec["removed"]]
            if isinstance(rec.get("kept"), str):
                info["kept_set_aside"] = rec["kept"]
        elif event == "migrate.migrated":
            if isinstance(rec.get("backup"), str):
                info["backup_path"] = rec["backup"]
            if isinstance(rec.get("before"), int):
                info["before"] = rec["before"]
            if isinstance(rec.get("version"), int):
                info["after"] = rec["version"]
            if isinstance(rec.get("pruned_backups"), list):
                info["pruned_backups"] = [str(p) for p in rec["pruned_backups"]]
            info["event"] = event
        elif isinstance(event, str):
            info.setdefault("event", event)
    return info


def _read_migration_journal(db_path: Path) -> dict[str, Any] | None:
    """Safely read ``migration-journal.json`` beside ``db_path`` without following symlinks."""
    journal_path = db_path.with_name(_MIGRATION_JOURNAL_FILENAME)
    try:
        fd = os.open(journal_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_RETAINED_HOST_FILE_BYTES:
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        return None
    return doc


def _journal_max_seq(db_path: Path) -> int:
    """Return the highest entry ``seq`` in ``migration-journal.json``, or ``0`` if absent."""
    doc = _read_migration_journal(db_path)
    if doc is None:
        return 0
    best = 0
    for entry in doc["entries"]:
        if isinstance(entry, dict):
            seq = entry.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool) and seq > best:
                best = seq
    return best


def _find_journal_candidate(db_path: Path, current_db_version: int) -> dict[str, Any] | None:
    """Return the single ADR-0056 §2.4 recovery candidate entry for ``current_db_version``."""
    doc = _read_migration_journal(db_path)
    if doc is None:
        return None
    entries = [e for e in doc["entries"] if isinstance(e, dict)]
    spent_seqs = {
        int(e["spends_seq"])
        for e in entries
        if e.get("kind") == "restore"
        and isinstance(e.get("spends_seq"), int)
        and not isinstance(e.get("spends_seq"), bool)
    }
    matching = [
        e
        for e in entries
        if e.get("kind") == "migration"
        and e.get("to_version") == current_db_version
        and isinstance(e.get("seq"), int)
        and not isinstance(e.get("seq"), bool)
    ]
    if not matching:
        return None
    cand = max(matching, key=lambda e: int(e["seq"]))
    cand_seq = int(cand["seq"])
    backup_name = cand.get("backup")
    backup_path = (
        db_path.parent / backup_name
        if isinstance(backup_name, str) and backup_name and "/" not in backup_name
        else None
    )
    return {
        "seq": cand_seq,
        "state": cand.get("state"),
        "from_version": cand.get("from_version"),
        "to_version": cand.get("to_version"),
        "backup_name": backup_name if isinstance(backup_name, str) else None,
        "backup_path": backup_path,
        "recorded_at": cand.get("recorded_at"),
        "applied_at": cand.get("applied_at"),
        "release": cand.get("release"),
        "hold": bool(cand.get("hold", False)),
        "spent": cand_seq in spent_seqs,
    }


def _find_latest_restore_entry(db_path: Path, *, after_seq: int = 0) -> dict[str, Any] | None:
    """Return the newest ``restore`` entry in the journal with ``seq > after_seq``."""
    doc = _read_migration_journal(db_path)
    if doc is None:
        return None
    restores = [
        e
        for e in doc["entries"]
        if isinstance(e, dict)
        and e.get("kind") == "restore"
        and isinstance(e.get("seq"), int)
        and not isinstance(e.get("seq"), bool)
        and int(e["seq"]) > after_seq
    ]
    if not restores:
        return None
    return max(restores, key=lambda e: int(e["seq"]))


def _set_journal_candidate_hold(
    db_path: Path,
    db_owner: OwnerInfo,
    *,
    target_version: int,
    actions: list[str],
    hold: bool = True,
) -> dict[str, Any]:
    """Set or clear ``hold`` on the candidate in ``migration-journal.json`` as ``db_owner``."""
    journal_path = db_path.with_name(_MIGRATION_JOURNAL_FILENAME)
    hold_str = "true" if hold else "false"
    actions.append(
        f"set hold={hold_str} on migration journal {journal_path} candidate for version "
        f"{target_version}"
    )
    payload = json.dumps(
        {"journal_path": str(journal_path), "target_version": target_version, "hold": hold}
    )
    proc = _run_tool(
        [
            "runuser",
            "-u",
            db_owner.user,
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            _DB_SET_HOLD_HELPER,
        ],
        check=False,
        input_text=payload,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
        timeout=30.0,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise InstallerError(
            EXIT_ERROR,
            f"failed to set hold={hold_str} in {journal_path} as {db_owner.user}: {detail}",
        )
    try:
        out: dict[str, Any] = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise InstallerError(
            EXIT_ERROR, f"malformed journal hold helper output: {proc.stdout!r}"
        ) from exc
    return out


_DB_MIGRATE_TIMEOUT_S = 900.0  # 600s migrate.py lock wait + 300s backup/migration headroom (L3)
_DB_MIGRATE_TIMEOUT_START_EXTRA_S = 60
_DB_PRUNE_TIMEOUT_S = 120.0
_DB_PRUNE_TIMEOUT_START_EXTRA_S = 60
_TRANSIENT_STOP_WAIT_S = 30.0
_TRANSIENT_STOP_POLL_S = 0.2


def _stop_transient_unit(
    unit_name: str,
    *,
    actions: list[str],
    wait_s: float | None = None,
    poll_s: float | None = None,
) -> tuple[bool, str]:
    """Stop a transient systemd unit and wait until it is inactive (ADR-0056 L1)."""
    effective_wait = _TRANSIENT_STOP_WAIT_S if wait_s is None else wait_s
    effective_poll = _TRANSIENT_STOP_POLL_S if poll_s is None else poll_s
    actions.append(f"run systemctl stop {unit_name}")
    stop_failed = False
    try:
        stop_proc = _run_tool(["systemctl", "stop", unit_name], check=False, timeout=30.0)
        if stop_proc.returncode != 0:
            stop_failed = True
    except InstallerError:
        stop_failed = True

    deadline = time.monotonic() + max(effective_wait, 0.0)
    last_state = "unknown"
    while True:
        try:
            st_proc = _run_tool(["systemctl", "is-active", unit_name], check=False, timeout=10.0)
            state = st_proc.stdout.strip().lower()
            last_state = state or ("active" if st_proc.returncode == 0 else "inactive")
            if state in ("inactive", "failed") or (state == "" and st_proc.returncode != 0):
                return True, last_state
        except InstallerError:
            last_state = "unknown"
        if time.monotonic() >= deadline:
            return False, (f"{last_state} (stop failed)" if stop_failed else last_state)
        time.sleep(min(effective_poll, max(0.0, deadline - time.monotonic())))


def _build_transient_migrate_cmd(
    release_dir: Path,
    release_id: str,
    env: StationEnv,
    db_path: Path,
    db_owner: OwnerInfo,
    *,
    unit_prefix: str,
    description: str,
    module_args: list[str],
    timeout_start_s: int,
) -> tuple[list[str], str]:
    """Build a ``systemd-run`` command with ``silvasonic-database-migrate.service`` limits (R1)."""
    venv_python = release_dir / "venv" / "bin" / "python"
    if not venv_python.is_file():
        raise InstallerError(EXIT_VERIFICATION, f"release venv python missing at {venv_python}")

    unit_file = (
        release_dir
        / "deploy"
        / "native"
        / "stage2"
        / "systemd"
        / "silvasonic-database-migrate.service"
    )
    directives: dict[str, list[str]] = {}
    if unit_file.is_file() and not unit_file.is_symlink():
        directives = _parse_service_section(unit_file.read_text(encoding="utf-8"))

    prop_args: list[str] = [
        "-p",
        f"User={db_owner.user}",
        "-p",
        f"Group={db_owner.group}",
    ]
    protect_home_override = _protect_home_for_data_root(str(db_path.parent))
    for key in _TRANSIENT_MIGRATE_PROPERTY_KEYS:
        if key == "ProtectHome":
            val = (
                protect_home_override
                if protect_home_override != "yes"
                else (directives.get("ProtectHome", ["yes"])[-1])
            )
            prop_args.extend(["-p", f"ProtectHome={val}"])
        elif key in directives:
            for val in directives[key]:
                prop_args.extend(["-p", f"{key}={val}"])

    # Per systemd.service(5), RuntimeMaxSec= has no effect on Type=oneshot services;
    # TimeoutStartSec= bounds oneshot activation on the service manager side (M1).
    prop_args.extend(
        [
            "-p",
            f"ReadWritePaths={db_path.parent}",
            "-p",
            "SyslogIdentifier=silvasonic-database-migrate",
            "-p",
            f"TimeoutStartSec={max(int(timeout_start_s), 1)}s",
        ]
    )

    env_args = [
        "-E",
        "PYTHONUNBUFFERED=1",
        "-E",
        "PYTHONDONTWRITEBYTECODE=1",
        "-E",
        f"SILVASONIC_DATA_ROOT={env.data_root}",
        "-E",
        "SILVASONIC_DEVELOPMENT_MODE=false",
        "-E",
        f"SILVASONIC_RELEASE_VERSION={release_id}",
    ]

    unit_name = f"{unit_prefix}-{os.getpid()}-{secrets.token_hex(3)}.service"
    cmd = [
        "systemd-run",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--service-type=oneshot",
        f"--unit={unit_name}",
        f"--description={description}",
        *prop_args,
        *env_args,
        "--",
        str(venv_python),
        "-I",
        "-B",
        "-m",
        "silvasonic.core.database.migrate",
        *module_args,
    ]
    return cmd, unit_name


def _run_set_aside_prune(
    release_dir: Path,
    release_id: str,
    env: StationEnv,
    db_path: Path,
    fallback_owner: OwnerInfo,
    *,
    actions: list[str],
    warnings: list[str],
) -> list[str]:
    """Prune older set-aside databases in the transient migrate unit after verified update (R2)."""
    if not db_path.parent.is_dir():
        return []
    unit_name: str | None = None
    try:
        db_owner = (
            _resolve_db_owner(db_path, fallback_owner)
            if (db_path.exists() or db_path.is_symlink())
            else fallback_owner
        )
        timeout_start_s = max(math.ceil(_DB_PRUNE_TIMEOUT_S) + _DB_PRUNE_TIMEOUT_START_EXTRA_S, 1)
        cmd, unit_name = _build_transient_migrate_cmd(
            release_dir,
            release_id,
            env,
            db_path,
            db_owner,
            unit_prefix="silvasonic-database-prune-set-aside",
            description="Silvasonic Set-Aside Database Pruning",
            module_args=["--prune-set-aside", "--database", str(db_path)],
            timeout_start_s=timeout_start_s,
        )
        actions.append(
            f"run transient set-aside database pruning for {release_id} as {db_owner.user}"
        )
        try:
            proc = _run_tool(cmd, check=False, timeout=_DB_PRUNE_TIMEOUT_S)
        except InstallerError as exc:
            if "timed out" in str(exc).lower():
                stopped, last_state = _stop_transient_unit(unit_name, actions=actions)
                if stopped:
                    warn = (
                        f"set-aside database pruning timed out after {_DB_PRUNE_TIMEOUT_S:g}s; "
                        f"transient unit {unit_name} stopped ({last_state})"
                    )
                else:
                    warn = (
                        f"set-aside database pruning timed out after {_DB_PRUNE_TIMEOUT_S:g}s and "
                        f"transient unit {unit_name} is still running ({last_state})"
                    )
                warnings.append(warn)
                actions.append(f"warning: {warn}")
                return []
            raise
        except KeyboardInterrupt:
            stopped, last_state = _stop_transient_unit(unit_name, actions=actions)
            warn = (
                f"set-aside database pruning interrupted; transient unit {unit_name} "
                f"{'stopped' if stopped else 'still running'} ({last_state})"
            )
            warnings.append(warn)
            actions.append(f"warning: {warn}")
            raise
        if proc.returncode < 0 or proc.returncode in (130, 143):
            stopped, last_state = _stop_transient_unit(unit_name, actions=actions)
            warn = (
                f"set-aside database pruning client interrupted (exit {proc.returncode}); "
                f"transient unit {unit_name} {'stopped' if stopped else 'still running'} "
                f"({last_state})"
            )
            warnings.append(warn)
            actions.append(f"warning: {warn}")
            return []
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            warn = f"set-aside database pruning failed (exit {proc.returncode}): {detail}"
            warnings.append(warn)
            actions.append(f"warning: {warn}")
            return []
        events = _parse_migrate_events(proc.stdout)
        return list(events.get("pruned_set_aside", []))
    except Exception as exc:
        warn = f"set-aside database pruning failed: {exc}"
        warnings.append(warn)
        actions.append(f"warning: {warn}")
        return []


def _read_release_manifest_dict(release_dir: Path) -> dict[str, Any] | None:
    mf = release_dir / "manifest.json"
    if not mf.is_file() or mf.is_symlink():
        return None
    try:
        doc = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return None
    return doc if isinstance(doc, dict) else None


def _handle_aborted_migration_post_stop(
    *,
    root: Path,
    env: StationEnv,
    fallback_owner: OwnerInfo,
    current_before: str | None,
    release_id: str,
    db_path: Path,
    db_owner: OwnerInfo,
    pre_version: int,
    unit_name: str,
    reason: str,
    interrupted: bool,
    actions: list[str],
    check_timeout_s: float,
) -> NoReturn:
    """Stop timed-out/interrupted migration unit, check if it committed, and recover if so (L2)."""
    stopped, last_state = _stop_transient_unit(unit_name, actions=actions)
    base_extra: dict[str, Any] = {
        "transient_unit": unit_name,
        "transient_unit_stopped": stopped,
        "transient_unit_state": last_state,
        **({"interrupted": True} if interrupted else {}),
    }
    if not stopped:
        raise InstallerError(
            EXIT_ERROR,
            f"{reason} and transient unit {unit_name} is still running ({last_state}); "
            "keeping switch-in-progress.json",
            extra={
                **base_extra,
                "running_unit": unit_name,
                "keep_switch_record": True,
            },
        )

    try:
        post_ver = _read_sqlite_user_version(db_path, db_owner)
        actions.append(f"check PRAGMA user_version after stopping {unit_name} -> {post_ver}")
    except Exception as read_exc:
        raise InstallerError(
            EXIT_ERROR,
            f"{reason}; transient unit {unit_name} stopped ({last_state}), but failed to verify "
            f"database schema version ({read_exc}); keeping switch-in-progress.json",
            extra={
                **base_extra,
                "version_check_error": str(read_exc),
                "keep_switch_record": True,
            },
        ) from read_exc

    if post_ver <= pre_version:
        raise InstallerError(
            EXIT_ERROR,
            f"{reason}; transient unit {unit_name} stopped ({last_state})",
            extra={**base_extra, "migration_committed": False},
        )

    # Migration already committed before the unit stopped (e.g. during post-commit backup pruning).
    # Recover the currently active previous Stage 2 release so its services do not keep running
    # against a newer schema they refuse (L2).
    prev_dir = (root / _RELEASES_REL / current_before) if current_before is not None else None
    prev_is_stage2 = prev_dir is not None and prev_dir.is_dir() and is_stage2_release_dir(prev_dir)
    database_restored = False
    restored_ver: int | None = None
    set_aside_path: str | None = None
    recovery_error: str | None = None

    if prev_is_stage2 and prev_dir is not None:
        actions.append("run systemctl stop silvasonic.target")
        _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
        prev_has_recover = "silvasonic-database-recover.service" in _release_stage2_service_units(
            prev_dir
        )
        seq_before = _journal_max_seq(db_path)
        try:
            if prev_has_recover:
                _restart_stage2_services(
                    restart_caddy=False,
                    dry_run=False,
                    actions=actions,
                    release_dir=prev_dir,
                    check_timeout_s=check_timeout_s,
                )
                restored_ver = _read_sqlite_user_version(db_path, db_owner)
                if restored_ver <= pre_version:
                    database_restored = True
                    restore_entry = _find_latest_restore_entry(db_path, after_seq=seq_before)
                    if restore_entry and restore_entry.get("set_aside"):
                        set_aside_path = str(db_path.parent / str(restore_entry["set_aside"]))
                else:
                    actions.append("run systemctl stop silvasonic.target")
                    _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                    recovery_error = (
                        f"database remained at schema {restored_ver} (> {pre_version}) "
                        "after silvasonic-database-recover.service"
                    )
            else:
                cand_now = _find_journal_candidate(db_path, post_ver)
                mig_rec = {
                    "from_release": current_before,
                    "to_release": release_id,
                    "database": str(db_path),
                    "pre_version": pre_version,
                    "post_version": post_ver,
                    "backup_path": (
                        str(cand_now["backup_path"])
                        if cand_now and cand_now.get("backup_path")
                        else None
                    ),
                }
                prev_manifest = _read_release_manifest_dict(prev_dir)
                rb_res = _maybe_rollback_database(
                    root,
                    env,
                    fallback_owner,
                    cur_id=release_id,
                    prev_id=current_before,
                    prev_manifest=prev_manifest,
                    target_already_stopped=True,
                    managed_has_target=True,
                    dry_run=False,
                    actions=actions,
                    migration_record=mig_rec,
                    allow_disk_record=False,
                )
                restored_ver = _read_sqlite_user_version(db_path, db_owner)
                if rb_res.get("performed") and restored_ver <= pre_version:
                    _restart_stage2_services(
                        restart_caddy=False,
                        dry_run=False,
                        actions=actions,
                        release_dir=prev_dir,
                        check_timeout_s=check_timeout_s,
                    )
                    database_restored = True
                    if isinstance(rb_res.get("set_aside_path"), str):
                        set_aside_path = rb_res["set_aside_path"]
                else:
                    recovery_error = (
                        f"legacy database rollback did not restore schema {pre_version} "
                        f"(at {restored_ver})"
                    )
        except Exception as rec_exc:
            actions.append("run systemctl stop silvasonic.target")
            _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
            recovery_error = str(rec_exc)
    else:
        recovery_error = "no active Stage 2 previous release available for automatic recovery"

    extra: dict[str, Any] = {
        **base_extra,
        "migration_committed": True,
        "pre_version": pre_version,
        "committed_schema_version": post_ver,
        "database_restored": database_restored,
        **({"restored_schema_version": restored_ver} if restored_ver is not None else {}),
        **({"set_aside_path": set_aside_path} if set_aside_path else {}),
        **(
            {
                "database_recovery_error": recovery_error,
                "keep_switch_record": True,
            }
            if not database_restored
            else {}
        ),
    }
    if database_restored:
        raise InstallerError(
            EXIT_ERROR,
            f"{reason}; transient unit {unit_name} stopped ({last_state}) after committing "
            f"schema version {post_ver} (from {pre_version}); restored previous release "
            f"{current_before} database to schema {restored_ver}",
            extra=extra,
        )
    raise InstallerError(
        EXIT_ERROR,
        f"{reason}; transient unit {unit_name} stopped ({last_state}) after committing "
        f"schema version {post_ver} (from {pre_version}), and automatic recovery failed "
        f"({recovery_error}); silvasonic.target stopped and keeping switch-in-progress.json",
        extra=extra,
    )


def _run_pre_switch_db_migration(
    root: Path,
    env: StationEnv,
    release_dir: Path,
    release_id: str,
    current_before: str | None,
    db_path: Path,
    fallback_owner: OwnerInfo,
    min_schema_version: int,
    *,
    dry_run: bool,
    actions: list[str],
    warnings: list[str],
    prior_switch: dict[str, Any] | None = None,
    check_timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Run pre-switch DB migration in a transient systemd unit (ADR-0056 §2.3, R1/R2/L8)."""
    _ = warnings
    if not db_path.exists() and not db_path.is_symlink():
        return None, []

    db_owner = _resolve_db_owner(db_path, fallback_owner)
    if dry_run:
        actions.append(f"read PRAGMA user_version of {db_path} as {db_owner.user}")
        actions.append(
            f"run transient pre-switch database migration for {release_id} as {db_owner.user}"
        )
        return None, []

    pre_version = _read_sqlite_user_version(db_path, db_owner)
    actions.append(f"read PRAGMA user_version of {db_path} as {db_owner.user} -> {pre_version}")

    timeout_start_s = max(math.ceil(_DB_MIGRATE_TIMEOUT_S) + _DB_MIGRATE_TIMEOUT_START_EXTRA_S, 1)
    cmd, unit_name = _build_transient_migrate_cmd(
        release_dir,
        release_id,
        env,
        db_path,
        db_owner,
        unit_prefix="silvasonic-database-migrate-pre-switch",
        description="Silvasonic Pre-Switch Database Schema Migration",
        module_args=["--database", str(db_path)],
        timeout_start_s=timeout_start_s,
    )

    actions.append(
        f"run transient pre-switch database migration for {release_id} as {db_owner.user}"
    )
    try:
        proc = _run_tool(cmd, check=False, timeout=_DB_MIGRATE_TIMEOUT_S)
    except InstallerError as exc:
        if "timed out" in str(exc).lower():
            _handle_aborted_migration_post_stop(
                root=root,
                env=env,
                fallback_owner=fallback_owner,
                current_before=current_before,
                release_id=release_id,
                db_path=db_path,
                db_owner=db_owner,
                pre_version=pre_version,
                unit_name=unit_name,
                reason=(
                    f"pre-switch database migration timed out for {release_id} after "
                    f"{_DB_MIGRATE_TIMEOUT_S:g}s: {exc}"
                ),
                interrupted=False,
                actions=actions,
                check_timeout_s=check_timeout_s,
            )
        raise
    except KeyboardInterrupt as exc:
        _handle_aborted_migration_post_stop(
            root=root,
            env=env,
            fallback_owner=fallback_owner,
            current_before=current_before,
            release_id=release_id,
            db_path=db_path,
            db_owner=db_owner,
            pre_version=pre_version,
            unit_name=unit_name,
            reason=f"pre-switch database migration interrupted for {release_id} ({exc})",
            interrupted=True,
            actions=actions,
            check_timeout_s=check_timeout_s,
        )
    if proc.returncode < 0 or proc.returncode in (130, 143):
        _handle_aborted_migration_post_stop(
            root=root,
            env=env,
            fallback_owner=fallback_owner,
            current_before=current_before,
            release_id=release_id,
            db_path=db_path,
            db_owner=db_owner,
            pre_version=pre_version,
            unit_name=unit_name,
            reason=(
                f"pre-switch database migration client interrupted for {release_id} "
                f"(exit {proc.returncode})"
            ),
            interrupted=True,
            actions=actions,
            check_timeout_s=check_timeout_s,
        )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise InstallerError(
            EXIT_ERROR,
            f"pre-switch database migration failed for {release_id} (exit {proc.returncode}): "
            f"{detail}",
        )

    events = _parse_migrate_events(proc.stdout)
    pruned: list[str] = list(events.get("pruned_backups", []))
    post_version = _read_sqlite_user_version(db_path, db_owner)
    actions.append(f"verify PRAGMA user_version of {db_path} as {db_owner.user} -> {post_version}")

    cand = _find_journal_candidate(db_path, post_version)
    record: dict[str, Any] | None = None
    if post_version > pre_version:
        record = {
            "from_release": current_before,
            "to_release": release_id,
            "database": str(db_path),
            "pre_version": pre_version,
            "post_version": post_version,
            "backup_path": str(cand["backup_path"]) if cand and cand.get("backup_path") else None,
            "recorded_at": cand.get("recorded_at") if cand else None,
            "journal_seq": cand.get("seq") if cand else None,
        }
    elif (
        post_version == pre_version
        and prior_switch is not None
        and prior_switch.get("from_release") == current_before
        and prior_switch.get("to_release") == release_id
        and cand is not None
        and not cand.get("spent")
        and isinstance(cand.get("from_version"), int)
        and int(cand["from_version"]) < post_version
    ):
        record = {
            "from_release": current_before,
            "to_release": release_id,
            "database": str(db_path),
            "pre_version": int(cand["from_version"]),
            "post_version": post_version,
            "backup_path": str(cand["backup_path"]) if cand.get("backup_path") else None,
            "recorded_at": cand.get("recorded_at"),
            "journal_seq": cand.get("seq"),
        }
        actions.append(
            f"adopted interrupted migration from journal for {current_before} -> {release_id} "
            f"(schema {record['pre_version']} -> {record['post_version']})"
        )

    if post_version < min_schema_version:
        msg = (
            f"database schema version after migration is {post_version}, "
            f"below manifest min_schema_version {min_schema_version}"
        )
        if record is not None:
            cur_dir = (root / _RELEASES_REL / current_before) if current_before else None
            cur_is_stage2 = cur_dir is not None and is_stage2_release_dir(cur_dir)
            cur_has_recover = (
                cur_is_stage2
                and "silvasonic-database-recover.service" in _release_stage2_service_units(cur_dir)
            )
            cur_mf = _read_release_manifest_dict(cur_dir) if cur_dir is not None else None
            managed_now = set(_load_managed_host_files(root))
            managed_has_target = "etc/systemd/system/silvasonic.target" in managed_now

            if cur_has_recover:
                if managed_has_target or cur_is_stage2:
                    actions.append("run systemctl stop silvasonic.target")
                    _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                seq_before = _journal_max_seq(db_path)
                try:
                    _restart_stage2_services(
                        restart_caddy=False,
                        dry_run=False,
                        actions=actions,
                        release_dir=cur_dir,
                    )
                    restored_ver = _read_sqlite_user_version(db_path, db_owner)
                    if restored_ver > int(record["pre_version"]):
                        raise InstallerError(
                            EXIT_ERROR,
                            f"database remained at schema {restored_ver} after recovery",
                        )
                    restore_entry = _find_latest_restore_entry(db_path, after_seq=seq_before)
                    db_rb: dict[str, Any] = {
                        "performed": True,
                        "via": "recover_unit",
                        "from_version": post_version,
                        "to_version": restored_ver,
                        **(
                            {"backup_path": str(db_path.parent / str(restore_entry["backup"]))}
                            if restore_entry and restore_entry.get("backup")
                            else {}
                        ),
                        **(
                            {
                                "set_aside_path": str(
                                    db_path.parent / str(restore_entry["set_aside"])
                                )
                            }
                            if restore_entry and restore_entry.get("set_aside")
                            else {}
                        ),
                    }
                except Exception as db_exc:
                    failed_u = (
                        db_exc.extra.get("failed_unit")
                        if isinstance(db_exc, InstallerError)
                        and isinstance(db_exc.extra.get("failed_unit"), str)
                        else None
                    )
                    restored_after_fail = False
                    db_rb_partial: dict[str, Any] | None = None
                    if failed_u != "silvasonic-database-recover.service":
                        with contextlib.suppress(Exception):
                            restored_ver = _read_sqlite_user_version(db_path, db_owner)
                            if restored_ver <= int(record["pre_version"]):
                                restored_after_fail = True
                                restore_entry = _find_latest_restore_entry(
                                    db_path, after_seq=seq_before
                                )
                                db_rb_partial = {
                                    "performed": True,
                                    "via": "recover_unit",
                                    "from_version": post_version,
                                    "to_version": restored_ver,
                                    **(
                                        {
                                            "backup_path": str(
                                                db_path.parent / str(restore_entry["backup"])
                                            )
                                        }
                                        if restore_entry and restore_entry.get("backup")
                                        else {}
                                    ),
                                    **(
                                        {
                                            "set_aside_path": str(
                                                db_path.parent / str(restore_entry["set_aside"])
                                            )
                                        }
                                        if restore_entry and restore_entry.get("set_aside")
                                        else {}
                                    ),
                                }
                    if restored_after_fail:
                        raise InstallerError(
                            EXIT_ROLLBACK,
                            msg,
                            extra={
                                "release_id": release_id,
                                "rolled_back": True,
                                "database_restored": True,
                                "database_rollback": db_rb_partial,
                                "stage2_services_started": False,
                                "rollback_error": str(db_exc),
                                "actions": actions,
                            },
                        ) from db_exc
                    if managed_has_target or cur_is_stage2:
                        actions.append("run systemctl stop silvasonic.target")
                        _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                    raise InstallerError(
                        EXIT_ROLLBACK,
                        msg,
                        extra={
                            "release_id": release_id,
                            "rolled_back": True,
                            "database_restored": False,
                            "database_rollback_error": str(db_exc),
                            "stage2_services_started": False,
                            "actions": actions,
                        },
                    ) from db_exc
                raise InstallerError(
                    EXIT_ROLLBACK,
                    msg,
                    extra={
                        "release_id": release_id,
                        "rolled_back": True,
                        "database_restored": True,
                        "database_rollback": db_rb,
                        "stage2_services_started": True,
                        "actions": actions,
                    },
                )

            # Legacy fallback: current_before lacks silvasonic-database-recover.service.
            try:
                db_rb = _maybe_rollback_database(
                    root,
                    env,
                    fallback_owner,
                    cur_id=release_id,
                    prev_id=current_before,
                    prev_manifest=cur_mf,
                    target_already_stopped=False,
                    managed_has_target=managed_has_target or cur_is_stage2,
                    dry_run=False,
                    actions=actions,
                    migration_record=record,
                    allow_disk_record=False,
                )
            except Exception as db_exc:
                if managed_has_target or cur_is_stage2:
                    actions.append("run systemctl stop silvasonic.target")
                    _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                raise InstallerError(
                    EXIT_ROLLBACK,
                    msg,
                    extra={
                        "release_id": release_id,
                        "rolled_back": True,
                        "database_restored": False,
                        "database_rollback_error": str(db_exc),
                        "stage2_services_started": False,
                        "actions": actions,
                    },
                ) from db_exc
            stage2_started = False
            stage2_restart_err: str | None = None
            if cur_is_stage2:
                try:
                    _restart_stage2_services(
                        restart_caddy=False,
                        dry_run=False,
                        actions=actions,
                        release_dir=cur_dir,
                    )
                    stage2_started = True
                except Exception as s2_exc:
                    stage2_restart_err = str(s2_exc)
            raise InstallerError(
                EXIT_ROLLBACK,
                msg,
                extra={
                    "release_id": release_id,
                    "rolled_back": True,
                    "database_restored": True,
                    "database_rollback": db_rb,
                    "stage2_services_started": stage2_started,
                    **({"rollback_error": stage2_restart_err} if stage2_restart_err else {}),
                    "actions": actions,
                },
            )
        raise InstallerError(EXIT_ERROR, msg)

    return record, pruned


def _restore_db_from_backup_non_destructive(
    db_path: Path,
    backup_path: Path,
    db_owner: OwnerInfo,
    *,
    actions: list[str],
) -> dict[str, Any]:
    """Set ``silvasonic.db`` (plus ``-wal``/``-shm``) aside and restore ``backup_path``."""
    if backup_path.parent != db_path.parent:
        raise InstallerError(
            EXIT_ERROR,
            f"refusing DB backup outside database directory: {backup_path}",
        )
    actions.append(f"set aside {db_path} and restore backup {backup_path} as {db_owner.user}")
    payload = json.dumps(
        {
            "db_dir": str(db_path.parent),
            "db_name": db_path.name,
            "backup_name": backup_path.name,
        }
    )
    proc = _run_tool(
        [
            "runuser",
            "-u",
            db_owner.user,
            "--",
            sys.executable,
            "-I",
            "-B",
            "-c",
            _DB_RESTORE_HELPER,
        ],
        check=False,
        input_text=payload,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
        timeout=120.0,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise InstallerError(
            EXIT_ERROR,
            f"non-destructive DB restore failed for {db_path} as {db_owner.user}: {detail}",
        )
    try:
        out: dict[str, Any] = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise InstallerError(
            EXIT_ERROR, f"malformed DB restore helper output: {proc.stdout!r}"
        ) from exc
    # If db_owner was not in orig_gid's supplementary groups, finish restoring group as root (L2).
    if (
        out.get("group_preserved") is False
        and isinstance(out.get("orig_gid"), int)
        and not isinstance(out.get("orig_gid"), bool)
        and os.geteuid() == 0
    ):
        orig_gid_root: int = out["orig_gid"]
        raw_mode = out.get("orig_mode")
        orig_mode_root = (
            raw_mode & 0o777
            if isinstance(raw_mode, int) and not isinstance(raw_mode, bool)
            else 0o644
        )
        rfd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            rst = os.fstat(rfd)
            if not stat.S_ISREG(rst.st_mode) or rst.st_uid != db_owner.uid:
                raise InstallerError(
                    EXIT_ERROR,
                    f"restored database {db_path} changed type or owner before group restore",
                )
            os.fchown(rfd, db_owner.uid, orig_gid_root)
            os.fchmod(rfd, orig_mode_root)
        finally:
            os.close(rfd)
    return out


def _select_rollback_backup(
    db_path: Path,
    db_owner: OwnerInfo,
    *,
    target_max_version: int,
    recorded_backup_path: str | None,
) -> Path | None:
    """Validate the recorded pre-migration backup for restoring ``<= target_max_version`` (F6).

    Refuses to silently substitute an unrecorded older ``.pre-migration-*`` backup when the
    recorded backup for the release transition is missing or incompatible.
    """
    if not recorded_backup_path:
        return None
    rec_p = Path(recorded_backup_path)
    if rec_p.parent != db_path.parent or not rec_p.is_file() or rec_p.is_symlink():
        return None
    try:
        ver = _read_sqlite_user_version(rec_p, db_owner)
    except InstallerError:
        return None
    if ver <= target_max_version:
        return rec_p
    return None


def _format_backup_timestamp(
    backup_path: Path | None,
    record: dict[str, Any] | None = None,
) -> str | None:
    """Return an ISO-8601 UTC timestamp string for a pre-migration backup (D5, R4)."""
    if record is not None:
        rec_at = record.get("recorded_at")
        if isinstance(rec_at, str) and rec_at.strip():
            return rec_at.strip()
    if backup_path is not None:
        match = _DB_BACKUP_STAMP_RE.search(backup_path.name)
        if match is not None:
            try:
                parsed = dt.datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=dt.UTC
                )
                return parsed.isoformat().replace("+00:00", "Z")
            except ValueError:
                pass
        try:
            st = os.lstat(backup_path)
            if stat.S_ISREG(st.st_mode):
                return (
                    dt.datetime.fromtimestamp(st.st_mtime, dt.UTC)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
        except OSError:
            pass
    return None


def _preflight_explicit_rollback_db_choice(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    db_mode: str,
    dry_run: bool,
) -> dict[str, Any] | None:
    """Enforce D5 and ADR-0056 §2.5 (R4) before any mutation on explicit ``rollback``.

    Returns a ``database_restore_plan`` dict when the live database is newer than
    the target Stage 2 release so the caller can state the backup time and what
    will be lost before making any change.
    """
    prev_id = _read_symlink_release(root, _PREVIOUS_REL)
    if prev_id is None:
        raise InstallerError(EXIT_PRECONDITION, "no previous release recorded for rollback")
    prev_dir = root / _RELEASES_REL / prev_id
    if not prev_dir.is_dir():
        raise InstallerError(EXIT_PRECONDITION, f"previous release directory missing: {prev_dir}")

    prev_is_stage2 = is_stage2_release_dir(prev_dir)
    if not prev_is_stage2:
        if db_mode == "restore":
            raise InstallerError(
                EXIT_PRECONDITION,
                f"cannot use --restore-database when rolling back to Stage 1 release {prev_id}: "
                "a native Stage 1 release only manages the Recorder (no database access) and "
                "rollback to Stage 1 never restores the database; restore a pre-migration "
                "backup manually if returning to the container stack",
            )
        return None

    db_path = under_root(root, env.data_root) / "database" / "silvasonic.db"
    if not db_path.exists() and not db_path.is_symlink():
        return None

    cur_id = _read_symlink_release(root, _CURRENT_REL)
    switch_rec = _load_switch_record(root)
    switch_incomplete = (
        switch_rec is not None
        and switch_rec.get("to_release") == cur_id
        and switch_rec.get("from_release") in (prev_id, None)
    )

    prev_manifest = _read_release_manifest_dict(prev_dir)
    prev_min_raw = prev_manifest.get("min_schema_version") if prev_manifest is not None else None
    prev_min_schema = (
        prev_min_raw
        if isinstance(prev_min_raw, int) and not isinstance(prev_min_raw, bool)
        else None
    )

    db_owner = _resolve_db_owner(db_path, owner)
    cur_db_ver = _read_sqlite_user_version(db_path, db_owner)
    cand = _find_journal_candidate(db_path, cur_db_ver)

    target_max_ver: int | None = None
    if prev_min_schema is not None and cur_db_ver > prev_min_schema:
        target_max_ver = prev_min_schema
    elif (
        cand is not None
        and not cand.get("spent")
        and isinstance(cand.get("from_version"), int)
        and cur_db_ver > int(cand["from_version"])
        and prev_min_schema is None
    ):
        target_max_ver = int(cand["from_version"])

    if target_max_ver is None:
        return None

    backup_path_obj: Path | None = (
        cand["backup_path"]
        if cand is not None and isinstance(cand.get("backup_path"), Path)
        else None
    )
    recorded_bp = str(backup_path_obj) if backup_path_obj is not None else None
    backup_ts = _format_backup_timestamp(backup_path_obj, cand)
    cand_spent = bool(cand.get("spent")) if cand is not None else False
    cand_hold = bool(cand.get("hold")) if cand is not None else False
    backup_is_regular = False
    if backup_path_obj is not None:
        try:
            st_bp = os.lstat(backup_path_obj)
            backup_is_regular = not stat.S_ISLNK(st_bp.st_mode) and stat.S_ISREG(st_bp.st_mode)
        except OSError:
            backup_is_regular = False

    restore_plan: dict[str, Any] = {
        "will_restore": db_mode != "keep",
        "will_clear_hold": bool(db_mode == "restore" and cand_hold),
        "current_schema_version": cur_db_ver,
        "target_schema_version": target_max_ver,
        "backup_path": recorded_bp,
        "backup_timestamp": backup_ts,
        "loss_summary": _ROLLBACK_LOSS_SUMMARY,
    }

    if db_mode == "keep":
        _ = dry_run
        return restore_plan

    if db_mode == "restore" or (switch_incomplete and not cand_hold):
        _ = dry_run
        way_out = (
            "Re-run rollback with --keep-database to roll back code and Recorders only "
            "(leaving Stage 2 services stopped), start the newer release, or restore a "
            "verified backup manually."
        )
        if cand is None:
            raise InstallerError(
                EXIT_PRECONDITION,
                f"cannot restore database for rollback to {prev_id}: no migration journal "
                f"candidate entry exists for schema version {cur_db_ver} in "
                f"{db_path.with_name(_MIGRATION_JOURNAL_FILENAME)}. {way_out}",
                extra={
                    "current_schema_version": cur_db_ver,
                    "target_schema_version": target_max_ver,
                    "cannot_restore": True,
                    "reason": "no_journal_candidate",
                    "database_restore_plan": restore_plan,
                },
            )
        if cand_spent:
            raise InstallerError(
                EXIT_PRECONDITION,
                f"cannot restore database for rollback to {prev_id}: migration journal "
                f"candidate entry seq={cand['seq']} for schema version {cur_db_ver} is already "
                f"spent and cannot be restored again. {way_out}",
                extra={
                    "current_schema_version": cur_db_ver,
                    "target_schema_version": target_max_ver,
                    "journal_seq": cand["seq"],
                    "backup_path": recorded_bp,
                    "cannot_restore": True,
                    "reason": "candidate_spent",
                    "database_restore_plan": restore_plan,
                },
            )
        if not backup_is_regular:
            raise InstallerError(
                EXIT_PRECONDITION,
                f"cannot restore database for rollback to {prev_id}: pre-migration backup "
                f"{recorded_bp or '(none)'} recorded by journal entry seq={cand['seq']} is "
                f"missing or not a regular file. {way_out}",
                extra={
                    "current_schema_version": cur_db_ver,
                    "target_schema_version": target_max_ver,
                    "journal_seq": cand["seq"],
                    "backup_path": recorded_bp,
                    "cannot_restore": True,
                    "reason": "backup_missing",
                    "database_restore_plan": restore_plan,
                },
            )
        return restore_plan

    state_desc = (
        "the migration journal candidate is on hold"
        if cand_hold
        else (
            "the release switch is already completed"
            if switch_rec is None
            else "no matching incomplete release switch is in progress"
        )
    )
    backup_desc = (
        f"pre-migration backup {recorded_bp} (date: {backup_ts or 'unknown'})"
        if recorded_bp
        else f"no recorded pre-migration backup (date: {backup_ts or 'unknown'})"
    )
    raise InstallerError(
        EXIT_PRECONDITION,
        f"database schema version {cur_db_ver} is newer than target release {prev_id} "
        f"(max schema {target_max_ver}) and {state_desc}; {backup_desc}. "
        f"Restoring will replace the live database with that backup: {_ROLLBACK_LOSS_SUMMARY} "
        "Re-run rollback with --restore-database (clears any hold, sets live database aside, and "
        "restores the backup) or --keep-database (sets hold on the journal entry, rolls back "
        "code and Recorders only, and leaves target Stage 2 services stopped)",
        extra={
            "current_schema_version": cur_db_ver,
            "target_schema_version": target_max_ver,
            "backup_path": recorded_bp,
            "backup_timestamp": backup_ts,
            "loss_summary": _ROLLBACK_LOSS_SUMMARY,
            "database_restore_plan": restore_plan,
            "requires_choice": True,
        },
    )


def _plan_database_rollback(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    cur_id: str | None,
    prev_id: str | None,
    prev_manifest: dict[str, Any] | None,
    dry_run: bool,
    migration_record: dict[str, Any] | None = None,
    allow_disk_record: bool = True,
) -> dict[str, Any]:
    """Read-only check for legacy in-installer DB restore (when ``previous`` lacks recover unit)."""
    _ = (cur_id, prev_id)
    db_path = under_root(root, env.data_root) / "database" / "silvasonic.db"
    if not db_path.exists() and not db_path.is_symlink():
        return {"needed": False}

    if migration_record is None and not allow_disk_record:
        return {"needed": False}

    prev_min_raw = prev_manifest.get("min_schema_version") if prev_manifest is not None else None
    prev_min_schema = (
        prev_min_raw
        if isinstance(prev_min_raw, int) and not isinstance(prev_min_raw, bool)
        else None
    )

    db_owner = _resolve_db_owner(db_path, owner)
    cur_db_ver = _read_sqlite_user_version(db_path, db_owner)
    cand = _find_journal_candidate(db_path, cur_db_ver)

    target_max_ver: int | None = None
    if prev_min_schema is not None and cur_db_ver > prev_min_schema:
        target_max_ver = prev_min_schema
    elif migration_record is not None and cur_db_ver > int(
        migration_record.get("pre_version", cur_db_ver)
    ):
        target_max_ver = int(migration_record["pre_version"])
    elif (
        allow_disk_record
        and cand is not None
        and not cand.get("spent")
        and isinstance(cand.get("from_version"), int)
        and cur_db_ver > int(cand["from_version"])
        and prev_min_schema is None
    ):
        target_max_ver = int(cand["from_version"])

    if target_max_ver is None:
        return {"needed": False, "version": cur_db_ver}

    recorded_bp: str | None = None
    if cand is not None and not cand.get("spent") and isinstance(cand.get("backup_path"), Path):
        recorded_bp = str(cand["backup_path"])
    elif migration_record is not None and isinstance(migration_record.get("backup_path"), str):
        recorded_bp = str(migration_record["backup_path"])

    if dry_run:
        return {
            "needed": False,
            "planned": True,
            "db_path": db_path,
            "backup_path": recorded_bp,
        }

    backup_path = _select_rollback_backup(
        db_path,
        db_owner,
        target_max_version=target_max_ver,
        recorded_backup_path=recorded_bp,
    )
    if backup_path is None:
        if recorded_bp:
            raise InstallerError(
                EXIT_ERROR,
                f"database schema version {cur_db_ver} exceeds target rollback version "
                f"{target_max_ver} and recorded pre-migration backup {recorded_bp} is missing "
                "or incompatible; refusing to restore an unrecorded backup",
            )
        raise InstallerError(
            EXIT_ERROR,
            f"database schema version {cur_db_ver} exceeds target rollback version "
            f"{target_max_ver} and no recorded pre-migration backup exists in {db_path.parent}",
        )

    return {
        "needed": True,
        "db_path": db_path,
        "db_owner": db_owner,
        "cur_db_ver": cur_db_ver,
        "target_max_ver": target_max_ver,
        "backup_path": backup_path,
        "backup_timestamp": _format_backup_timestamp(backup_path, cand or migration_record),
    }


def _plan_database_keep(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    cur_id: str | None,
    prev_id: str | None,
    prev_manifest: dict[str, Any] | None,
    dry_run: bool,
) -> dict[str, Any]:
    """Check whether live DB schema exceeds ``prev_id`` under ``--keep-database`` (D5, R3)."""
    _ = (cur_id, prev_id, dry_run)
    db_path = under_root(root, env.data_root) / "database" / "silvasonic.db"
    if not db_path.exists() and not db_path.is_symlink():
        return {"exceeds_target": False}

    prev_min_raw = prev_manifest.get("min_schema_version") if prev_manifest is not None else None
    prev_min_schema = (
        prev_min_raw
        if isinstance(prev_min_raw, int) and not isinstance(prev_min_raw, bool)
        else None
    )

    db_owner = _resolve_db_owner(db_path, owner)
    cur_db_ver = _read_sqlite_user_version(db_path, db_owner)
    cand = _find_journal_candidate(db_path, cur_db_ver)
    target_max_ver: int | None = None
    if prev_min_schema is not None and cur_db_ver > prev_min_schema:
        target_max_ver = prev_min_schema
    elif (
        cand is not None
        and not cand.get("spent")
        and isinstance(cand.get("from_version"), int)
        and cur_db_ver > int(cand["from_version"])
        and prev_min_schema is None
    ):
        target_max_ver = int(cand["from_version"])
    if target_max_ver is None:
        return {"exceeds_target": False, "version": cur_db_ver}
    return {
        "exceeds_target": True,
        "version": cur_db_ver,
        "target_max_version": target_max_ver,
        "db_path": db_path,
        "db_owner": db_owner,
    }


def _maybe_rollback_database(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    cur_id: str | None,
    prev_id: str | None,
    prev_manifest: dict[str, Any] | None,
    target_already_stopped: bool,
    managed_has_target: bool,
    dry_run: bool,
    actions: list[str],
    migration_record: dict[str, Any] | None = None,
    allow_disk_record: bool = True,
) -> dict[str, Any]:
    """Legacy fallback DB restore: stays only for a ``previous`` without recover unit (R3)."""
    plan = _plan_database_rollback(
        root,
        env,
        owner,
        cur_id=cur_id,
        prev_id=prev_id,
        prev_manifest=prev_manifest,
        dry_run=dry_run,
        migration_record=migration_record,
        allow_disk_record=allow_disk_record,
    )
    if not plan.get("needed", False):
        if dry_run and plan.get("planned"):
            if managed_has_target and not target_already_stopped:
                actions.append("run systemctl stop silvasonic.target")
            actions.append(
                f"set aside {plan['db_path']} and restore backup {plan.get('backup_path')}"
            )
            return {"performed": False, "planned": True}
        if "version" in plan:
            return {"performed": False, "version": plan["version"]}
        return {"performed": False}

    db_path: Path = plan["db_path"]
    db_owner: OwnerInfo = plan["db_owner"]
    cur_db_ver: int = plan["cur_db_ver"]
    backup_path: Path = plan["backup_path"]

    if managed_has_target and not target_already_stopped:
        actions.append("run systemctl stop silvasonic.target")
        _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)

    restore_out = _restore_db_from_backup_non_destructive(
        db_path, backup_path, db_owner, actions=actions
    )
    restored_ver = _read_sqlite_user_version(db_path, db_owner)
    backup_ts = plan.get("backup_timestamp")
    return {
        "performed": True,
        "from_version": cur_db_ver,
        "to_version": restored_ver,
        "backup_path": str(backup_path),
        **({"backup_timestamp": backup_ts} if backup_ts else {}),
        "set_aside_path": restore_out["set_aside_path"],
        **(
            {"set_aside_wal_path": restore_out["set_aside_wal_path"]}
            if restore_out.get("set_aside_wal_path")
            else {}
        ),
        **(
            {"set_aside_shm_path": restore_out["set_aside_shm_path"]}
            if restore_out.get("set_aside_shm_path")
            else {}
        ),
    }


def _execute_rollback(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    target_units: list[str] | None,
    check_timeout_s: float,
    dry_run: bool,
    actions: list[str],
    restore_previous_on_failure: bool = False,
    previous_before: str | None = None,
    migration_record: dict[str, Any] | None = None,
    force_stage2_restart: bool = False,
    automatic: bool = False,
    db_mode: str = "auto",
    caddy_version: tuple[int, int, int] | None = None,
    recorder_before_states: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """ADR-0056 §2.4 rollback: stop target -> switch -> host -> Recorders -> recover/migrate."""
    prev_id = _read_symlink_release(root, _PREVIOUS_REL)
    if prev_id is None:
        raise InstallerError(EXIT_PRECONDITION, "no previous release recorded for rollback")
    prev_dir = root / _RELEASES_REL / prev_id
    if not prev_dir.is_dir():
        raise InstallerError(EXIT_PRECONDITION, f"previous release directory missing: {prev_dir}")

    cur_id = _read_symlink_release(root, _CURRENT_REL)
    cur_is_stage2 = cur_id is not None and is_stage2_release_dir(root / _RELEASES_REL / cur_id)
    prev_is_stage2 = is_stage2_release_dir(prev_dir)
    prev_has_recover = prev_is_stage2 and (
        "silvasonic-database-recover.service" in _release_stage2_service_units(prev_dir)
    )
    prev_manifest = _read_release_manifest_dict(prev_dir)
    prev_min_raw = prev_manifest.get("min_schema_version") if prev_manifest is not None else None
    prev_min_schema = (
        prev_min_raw
        if isinstance(prev_min_raw, int) and not isinstance(prev_min_raw, bool)
        else None
    )
    prev_files_rb, _, _, preserved_rb = _load_managed_host_state(root)
    previous_managed = set(prev_files_rb)
    managed_has_target = "etc/systemd/system/silvasonic.target" in previous_managed

    # Probe Stage 2 host preconditions (Caddy binary) BEFORE stopping services or
    # switching symlinks so a precondition refusal leaves current and /etc untouched (L1).
    effective_caddy_version = caddy_version
    if prev_is_stage2 and effective_caddy_version is None:
        prev_caddy_exec = _resolve_caddy_binary_path_from_release(prev_dir, root=root)
        effective_caddy_version, _ = _check_caddy_version(root, prev_caddy_exec)

    # Preload recorder_check.py BEFORE switching `current` so rolling back from a release that
    # ships the helper to a pre-s2-18 release without it succeeds even with standalone install.py,
    # and missing helpers fail before mutating `current` or `/etc` (H1).
    if not dry_run and (target_units is None or len(target_units) > 0):
        try:
            _load_recorder_check_module(root=root, release_id=prev_id, fallback_release_id=cur_id)
        except InstallerError:
            pending_check_units = (
                target_units if target_units is not None else _list_active_recorder_units()
            )
            if pending_check_units:
                raise

    # D4: Automatic rollbacks restore the DB ONLY when THIS process ran the migration.
    # D5: Explicit rollback to Stage 1 NEVER reads or restores the database.
    # L2: Automatic rollback to Stage 2 still inspects the journal to respect an existing hold.
    allow_disk_record = not automatic
    needs_db_check = migration_record is not None if automatic else prev_is_stage2
    inspect_db_for_hold = automatic and prev_is_stage2 and not needs_db_check

    # Inspect DB version before stopping/switching so we know whether recovery or hold applies.
    db_path = under_root(root, env.data_root) / "database" / "silvasonic.db"
    db_owner_pre: OwnerInfo | None = None
    cur_db_ver_pre: int | None = None
    cand_pre: dict[str, Any] | None = None
    db_exceeds_target = False
    db_inspect_error: str | None = None
    if (needs_db_check or inspect_db_for_hold) and (db_path.exists() or db_path.is_symlink()):
        try:
            db_owner_pre = _resolve_db_owner(db_path, owner)
            cur_db_ver_pre = _read_sqlite_user_version(db_path, db_owner_pre)
            cand_pre = _find_journal_candidate(db_path, cur_db_ver_pre)
            if (prev_min_schema is not None and cur_db_ver_pre > prev_min_schema) or (
                migration_record is not None
                and cur_db_ver_pre > int(migration_record.get("pre_version", cur_db_ver_pre))
            ):
                db_exceeds_target = True
        except Exception as inspect_exc:
            if needs_db_check:
                db_inspect_error = str(inspect_exc)

    auto_rollback_held = bool(
        automatic and db_exceeds_target and cand_pre is not None and cand_pre.get("hold") is True
    )
    if inspect_db_for_hold and not auto_rollback_held:
        db_exceeds_target = False

    symlink_changed = cur_id != prev_id
    prev_start_pending = _is_stage2_start_pending(root) if prev_is_stage2 else False

    # (a) Stop silvasonic.target BEFORE switching current (ADR-0056 §2.4, R3).
    # Stage 1 -> Stage 1 rollbacks skip this completely so F2 behaviour stays unchanged (M2).
    # Repeated already-converged Stage 2 rollbacks skip stopping when nothing is changing.
    target_stopped = False
    active_preserved_units: list[str] = []
    if not prev_is_stage2 and (cur_is_stage2 or managed_has_target):
        prev_desired_keys = set(_desired_host_files(prev_dir, env, owner, stage2=False))
        obsolete_managed = sorted(previous_managed - prev_desired_keys)
        if "etc/systemd/system/silvasonic.target" in obsolete_managed:
            active_preserved_units = _active_preserved_systemd_units(preserved_rb, obsolete_managed)
            actions.append("run systemctl stop silvasonic.target")
            if not dry_run:
                _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
            target_stopped = True
        for rel in obsolete_managed:
            if _is_top_level_systemd_unit(rel) and rel not in preserved_rb:
                unit_name = Path(rel).name
                actions.append(f"run systemctl disable {unit_name}")
                if not dry_run:
                    _run_tool(["systemctl", "disable", unit_name], check=False)
    elif (
        prev_is_stage2
        and (cur_is_stage2 or managed_has_target)
        and (
            symlink_changed
            or force_stage2_restart
            or prev_start_pending
            or db_exceeds_target
            or db_inspect_error is not None
        )
    ):
        actions.append("run systemctl stop silvasonic.target")
        if not dry_run:
            _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
        target_stopped = True

    # M1 & L2: Update migration-journal hold RIGHT AFTER silvasonic.target stops and BEFORE
    # moving install records or switching `current`, so a kill at any later step never leaves
    # the older release facing an unheld database on next boot (M1), and explicit
    # `--restore-database` clears an earlier hold before recover runs (L2).
    db_rollback: dict[str, Any] = {"performed": False}
    db_restore_failed = False
    db_kept_newer_schema = False
    db_hold_active = False
    hold_cleared = False
    db_rollback_error: str | None = None

    if auto_rollback_held and cand_pre is not None:
        db_kept_newer_schema = True
        db_hold_active = True
        if (managed_has_target or prev_is_stage2) and not target_stopped:
            actions.append("run systemctl stop silvasonic.target")
            if not dry_run:
                _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
            target_stopped = True
        hold_msg = (
            f"migration journal candidate seq={cand_pre['seq']} for schema version "
            f"{cur_db_ver_pre} has hold=true; automatic rollback left database untouched "
            "and Stage 2 services stopped"
        )
        actions.append(hold_msg)
        db_rollback = {
            "performed": False,
            "kept": True,
            "hold": True,
            "journal_seq": cand_pre["seq"],
            "version": cur_db_ver_pre,
            **({"target_max_version": prev_min_schema} if prev_min_schema is not None else {}),
            "message": hold_msg,
        }
    elif needs_db_check and db_inspect_error is None and not automatic and db_mode == "keep":
        keep_info = _plan_database_keep(
            root,
            env,
            owner,
            cur_id=cur_id,
            prev_id=prev_id,
            prev_manifest=prev_manifest,
            dry_run=dry_run,
        )
        if keep_info.get("exceeds_target"):
            db_kept_newer_schema = True
            hold_set = False
            if (managed_has_target or prev_is_stage2) and not target_stopped:
                actions.append("run systemctl stop silvasonic.target")
                if not dry_run:
                    _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                target_stopped = True
            if dry_run:
                actions.append(
                    f"set hold=true on migration journal for version {keep_info['version']}"
                )
            else:
                hold_res = _set_journal_candidate_hold(
                    keep_info["db_path"],
                    keep_info["db_owner"],
                    target_version=int(keep_info["version"]),
                    actions=actions,
                    hold=True,
                )
                hold_set = bool(hold_res.get("updated") or hold_res.get("already_held"))
            db_rollback = {
                "performed": False,
                "kept": True,
                "hold_set": hold_set,
                **({"version": keep_info["version"]} if "version" in keep_info else {}),
                **(
                    {"target_max_version": keep_info["target_max_version"]}
                    if "target_max_version" in keep_info
                    else {}
                ),
            }
        else:
            db_rollback = {
                "performed": False,
                "kept": True,
                **({"version": keep_info["version"]} if "version" in keep_info else {}),
            }
    elif (
        needs_db_check
        and db_inspect_error is None
        and not automatic
        and db_mode == "restore"
        and db_exceeds_target
        and cand_pre is not None
        and cand_pre.get("hold") is True
    ):
        if (managed_has_target or prev_is_stage2) and not target_stopped:
            actions.append("run systemctl stop silvasonic.target")
            if not dry_run:
                _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
            target_stopped = True
        if dry_run:
            actions.append(f"set hold=false on migration journal for version {cur_db_ver_pre}")
            hold_cleared = True
        else:
            assert db_owner_pre is not None and cur_db_ver_pre is not None
            clr_res = _set_journal_candidate_hold(
                db_path,
                db_owner_pre,
                target_version=cur_db_ver_pre,
                actions=actions,
                hold=False,
            )
            hold_cleared = bool(clr_res.get("updated"))

    # ADR-0056 §6.2 row P2 (R6): when rolling back to a pre-P2 release that reads
    # /opt/silvasonic/managed-host-files.json, move the host-file list and preserved
    # files back to /opt/silvasonic BEFORE switching current and leave nothing in
    # /var/lib/silvasonic-install so records lie in one place at any time.
    prev_uses_legacy_records = _release_uses_legacy_install_records(prev_dir)
    if prev_uses_legacy_records:
        _move_records_to_legacy(root, dry_run=dry_run, actions=actions)

    if symlink_changed:
        actions.append(f"switch current -> releases/{prev_id}")
    if not dry_run:
        if symlink_changed:
            _atomic_symlink(root / _CURRENT_REL, f"releases/{prev_id}", root=root)
        if restore_previous_on_failure:
            if previous_before is not None and previous_before != prev_id:
                _atomic_symlink(root / _PREVIOUS_REL, f"releases/{previous_before}", root=root)
            else:
                prev_link = root / _PREVIOUS_REL
                if prev_link.exists() or prev_link.is_symlink():
                    prev_link.unlink()
                    _fsync_dir(prev_link.parent)

    rb_apply_changes: dict[str, Any] = {}
    host_changed = apply_host_files(
        root,
        env,
        owner,
        dry_run=dry_run,
        actions=actions,
        release_id_override=prev_id if dry_run else None,
        stage2=prev_is_stage2,
        changes_out=rb_apply_changes,
        mark_stage2_start_pending=prev_is_stage2,
        caddy_version=effective_caddy_version,
        legacy_state_location=prev_uses_legacy_records,
    )

    # ADR-0056 §2.6 / R4 & L4: when rolling back to a pre-P4 Stage 2 release whose
    # silvasonic.target does not list silvasonic-network-helper.service in Wants=,
    # put the legacy enablement link back and remove the marker so that disabling
    # the helper on the older release stays off on the next update.
    network_helper_link_restored = False
    if prev_is_stage2 and not _release_uses_network_helper_marker(prev_dir):
        nh_marker = root / _NETWORK_HELPER_MARKER_REL
        if nh_marker.is_file() and not nh_marker.is_symlink():
            network_helper_link_restored = _restore_legacy_network_helper_link(
                root, dry_run=dry_run, actions=actions
            )
            if actions is not None:
                actions.append(f"remove {nh_marker}")
            if not dry_run:
                nh_marker.unlink()
                _fsync_dir(nh_marker.parent)

    # (b) Restart the Recorders on previous and check them — Recorder has no DB access (D1, R7).
    # Record any verification failure without skipping steps (c) DB recovery and (d) Stage 2 (M1).
    if target_units is not None:
        units = target_units
    else:
        active_units = _list_active_recorder_units()
        units = [
            unit for unit in active_units if not _unit_matches_release(root, env, unit, prev_id)
        ]
    restarted, recorder_failure = _restart_recorders_rolling(
        root,
        env,
        units,
        prev_id,
        check_timeout_s=check_timeout_s,
        dry_run=dry_run,
        actions=actions,
        before_states_override=recorder_before_states,
        fallback_release_id=cur_id,
    )

    # F2: preserve base Stage 1 exit code (1) and JSON error payload when a pure
    # Stage 1 -> Stage 1 rollback fails its own Recorder verification (steps c/d are no-ops).
    pure_stage1_rollback = (
        not cur_is_stage2 and not prev_is_stage2 and not managed_has_target and not needs_db_check
    )
    if pure_stage1_rollback and recorder_failure is not None:
        unit_name, reason, obs_state = recorder_failure
        raise InstallerError(
            EXIT_ERROR,
            f"rollback verification failed for {unit_name}: {reason}",
            extra={
                "failed_unit": unit_name,
                "failed_check": reason,
                **({"failed_recorder_state": obs_state} if obs_state is not None else {}),
                "restarted_units": restarted,
            },
        )

    # (c) Handle DB inspect errors OR legacy in-installer restore when `previous` lacks
    # silvasonic-database-recover.service (`--keep-database` / `hold` was handled before the
    # switch above). When `previous` ships silvasonic-database-recover.service, step (d) runs
    # the §2.4 chain (restart recover -> migrate -> target) directly.
    if needs_db_check and not db_kept_newer_schema and (automatic or db_mode != "keep"):
        if db_inspect_error is not None:
            db_restore_failed = True
            db_rollback_error = db_inspect_error
            db_rollback = {"performed": False, "error": db_rollback_error}
            if (managed_has_target or prev_is_stage2) and not target_stopped:
                actions.append("run systemctl stop silvasonic.target")
                if not dry_run:
                    _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                target_stopped = True
        elif not prev_has_recover:
            # Legacy fallback: stays only for a previous release without recover unit (R3).
            try:
                db_rollback = _maybe_rollback_database(
                    root,
                    env,
                    owner,
                    cur_id=cur_id,
                    prev_id=prev_id,
                    prev_manifest=prev_manifest,
                    target_already_stopped=target_stopped,
                    managed_has_target=managed_has_target or prev_is_stage2,
                    dry_run=dry_run,
                    actions=actions,
                    migration_record=migration_record,
                    allow_disk_record=allow_disk_record,
                )
                if hold_cleared:
                    db_rollback["hold_cleared"] = True
                if db_rollback.get("performed") and (managed_has_target or prev_is_stage2):
                    target_stopped = True
            except Exception as db_exc:
                db_restore_failed = True
                db_rollback_error = str(db_exc)
                db_rollback = {"performed": False, "error": db_rollback_error}
                if (managed_has_target or prev_is_stage2) and not target_stopped:
                    actions.append("run systemctl stop silvasonic.target")
                    if not dry_run:
                        _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                    target_stopped = True
        elif cur_db_ver_pre is not None and not db_exceeds_target:
            db_rollback = {"performed": False, "version": cur_db_ver_pre}

    db_changed = bool(db_rollback.get("performed", False))

    # (d) Start previous release's Stage 2 services (ADR-0056 §2.4 chain: recover -> migrate ->
    # target -> optional caddy). Record any failure without aborting out of _execute_rollback so
    # callers always see the completed code/DB rollback and exit 5 (RV4 M1).
    stage2_services_started = False
    stage2_restart_error: str | None = None
    stage2_restart_failed_unit: str | None = None
    if not db_restore_failed and not db_kept_newer_schema:
        if prev_is_stage2 and (
            symlink_changed
            or host_changed
            or db_changed
            or db_exceeds_target
            or force_stage2_restart
            or prev_start_pending
        ):
            restart_caddy = (
                prev_start_pending
                or bool(rb_apply_changes.get("caddy_changed", False))
                or (prev_manifest is not None and _web_bundle_changed(root, cur_id, prev_manifest))
            )
            seq_before_recover = (
                _journal_max_seq(db_path)
                if (prev_has_recover and db_exceeds_target and not dry_run)
                else 0
            )
            cand_before_recover = (
                _find_journal_candidate(db_path, cur_db_ver_pre)
                if (prev_has_recover and db_exceeds_target and cur_db_ver_pre is not None)
                else None
            )
            try:
                _restart_stage2_services(
                    restart_caddy=restart_caddy,
                    dry_run=dry_run,
                    actions=actions,
                    release_dir=prev_dir,
                    check_timeout_s=check_timeout_s,
                )
                if prev_has_recover and db_exceeds_target:
                    if dry_run:
                        db_rollback = {
                            "performed": False,
                            "planned": True,
                            "via": "recover_unit",
                            **({"hold_cleared": True} if hold_cleared else {}),
                        }
                    else:
                        assert db_owner_pre is not None and cur_db_ver_pre is not None
                        restored_ver = _read_sqlite_user_version(db_path, db_owner_pre)
                        if prev_min_schema is not None and restored_ver > prev_min_schema:
                            actions.append("run systemctl stop silvasonic.target")
                            _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                            db_restore_failed = True
                            db_rollback_error = (
                                f"database remained at schema {restored_ver} (> {prev_min_schema}) "
                                "after silvasonic-database-recover.service"
                            )
                            db_rollback = {
                                "performed": False,
                                "via": "recover_unit",
                                "error": db_rollback_error,
                                **({"hold_cleared": True} if hold_cleared else {}),
                            }
                        else:
                            restore_entry = _find_latest_restore_entry(
                                db_path, after_seq=seq_before_recover
                            )
                            bp_path = (
                                db_path.parent / str(restore_entry["backup"])
                                if restore_entry and restore_entry.get("backup")
                                else (
                                    cand_before_recover["backup_path"]
                                    if cand_before_recover is not None
                                    else None
                                )
                            )
                            backup_ts = _format_backup_timestamp(bp_path, cand_before_recover)
                            db_rollback = {
                                "performed": True,
                                "via": "recover_unit",
                                "from_version": cur_db_ver_pre,
                                "to_version": restored_ver,
                                **({"hold_cleared": True} if hold_cleared else {}),
                                **({"backup_path": str(bp_path)} if bp_path is not None else {}),
                                **({"backup_timestamp": backup_ts} if backup_ts else {}),
                                **(
                                    {
                                        "set_aside_path": str(
                                            db_path.parent / str(restore_entry["set_aside"])
                                        )
                                    }
                                    if restore_entry and restore_entry.get("set_aside")
                                    else {}
                                ),
                            }
                            db_changed = True
                if not db_restore_failed:
                    if not dry_run:
                        _set_stage2_start_pending(
                            root, False, legacy_state_location=prev_uses_legacy_records
                        )
                    stage2_services_started = True
            except Exception as s2_exc:
                failed_u = (
                    s2_exc.extra.get("failed_unit")
                    if isinstance(s2_exc, InstallerError)
                    and isinstance(s2_exc.extra.get("failed_unit"), str)
                    else None
                )
                if prev_has_recover and db_exceeds_target and not dry_run:
                    if failed_u == "silvasonic-database-recover.service":
                        db_restore_failed = True
                        db_rollback_error = str(s2_exc)
                        db_rollback = {
                            "performed": False,
                            "via": "recover_unit",
                            "error": db_rollback_error,
                        }
                    else:
                        # Recover unit already ran before the later unit failed; check whether DB
                        # was restored so the caller sees accurate database_restored state.
                        with contextlib.suppress(Exception):
                            assert db_owner_pre is not None and cur_db_ver_pre is not None
                            restored_ver = _read_sqlite_user_version(db_path, db_owner_pre)
                            if restored_ver < cur_db_ver_pre:
                                restore_entry = _find_latest_restore_entry(
                                    db_path, after_seq=seq_before_recover
                                )
                                bp_path = (
                                    db_path.parent / str(restore_entry["backup"])
                                    if restore_entry and restore_entry.get("backup")
                                    else (
                                        cand_before_recover["backup_path"]
                                        if cand_before_recover is not None
                                        else None
                                    )
                                )
                                backup_ts = _format_backup_timestamp(bp_path, cand_before_recover)
                                db_rollback = {
                                    "performed": True,
                                    "via": "recover_unit",
                                    "from_version": cur_db_ver_pre,
                                    "to_version": restored_ver,
                                    **({"hold_cleared": True} if hold_cleared else {}),
                                    **(
                                        {"backup_path": str(bp_path)} if bp_path is not None else {}
                                    ),
                                    **({"backup_timestamp": backup_ts} if backup_ts else {}),
                                    **(
                                        {
                                            "set_aside_path": str(
                                                db_path.parent / str(restore_entry["set_aside"])
                                            )
                                        }
                                        if restore_entry and restore_entry.get("set_aside")
                                        else {}
                                    ),
                                }
                                db_changed = True
                        stage2_restart_error = str(s2_exc)
                        stage2_restart_failed_unit = failed_u
                else:
                    stage2_restart_error = str(s2_exc)
                    stage2_restart_failed_unit = failed_u
        elif prev_is_stage2:
            # Nothing changed and nothing was pending: take back the marker set above.
            if not dry_run:
                _set_stage2_start_pending(
                    root, False, legacy_state_location=prev_uses_legacy_records
                )
        elif active_preserved_units:
            _restart_restored_preserved_units(
                active_preserved_units,
                set(rb_apply_changes.get("restored_host_files", [])),
                dry_run=dry_run,
                actions=actions,
            )
    elif not prev_is_stage2 and active_preserved_units:
        _restart_restored_preserved_units(
            active_preserved_units,
            set(rb_apply_changes.get("restored_host_files", [])),
            dry_run=dry_run,
            actions=actions,
        )

    if not dry_run and not prev_uses_legacy_records:
        _clear_switch_record(root)

    res_rb: dict[str, Any] = {
        "previous_current": cur_id,
        "current": prev_id,
        "changed": bool(
            symlink_changed
            or host_changed
            or db_changed
            or restarted
            or stage2_services_started
            or network_helper_link_restored
        ),
        "restarted_units": restarted,
    }
    if network_helper_link_restored:
        res_rb["network_helper_link_restored"] = True
    if needs_db_check or db_changed or db_hold_active or prev_is_stage2 or managed_has_target:
        res_rb["database_rollback"] = db_rollback
        if hold_cleared:
            res_rb["hold_cleared"] = True
        if db_rollback.get("set_aside_path"):
            res_rb["set_aside_path"] = db_rollback["set_aside_path"]
        if db_restore_failed:
            res_rb["database_restored"] = False
            res_rb["database_rollback_error"] = db_rollback_error
            res_rb["stage2_services_started"] = False
        elif db_kept_newer_schema:
            res_rb["rolled_back"] = True
            res_rb["database_restored"] = False
            res_rb["database_rollback_error"] = None
            res_rb["stage2_services_started"] = False
            if db_hold_active:
                res_rb["database_hold"] = True
        else:
            if db_changed:
                res_rb["database_restored"] = True
                if db_rollback.get("backup_timestamp"):
                    res_rb["backup_timestamp"] = db_rollback["backup_timestamp"]
            if prev_is_stage2:
                res_rb["stage2_services_started"] = stage2_services_started
    if recorder_failure is not None:
        res_rb["rollback_failed_unit"] = recorder_failure[0]
        res_rb["rollback_failed_check"] = recorder_failure[1]
        if recorder_failure[2] is not None:
            res_rb["rollback_failed_recorder_state"] = recorder_failure[2]
    if stage2_restart_error is not None:
        res_rb["stage2_restart_error"] = stage2_restart_error
        if stage2_restart_failed_unit is not None:
            res_rb["stage2_restart_failed_unit"] = stage2_restart_failed_unit
    rb_warnings = list(rb_apply_changes.get("warnings", []))
    if rb_warnings:
        res_rb["warnings"] = rb_warnings
    return res_rb


def cmd_init_env(args: argparse.Namespace) -> dict[str, Any]:
    """Write ``/etc/silvasonic/station.env`` if absent; never overwrite."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    data_root = _validate_abs_env_path("--data-root", args.data_root)
    runtime_path = _validate_abs_env_path("--runtime-path", args.runtime_path)

    owner = resolve_data_root_owner(root, data_root)
    env_path = root / _STATION_ENV_REL
    actions: list[str] = []

    if env_path.exists():
        existing = read_station_env(root)
        carried = {
            line.split("=", 1)[0].strip()
            for line in env_path.read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        }
        for key, wanted, effective in (
            ("SILVASONIC_DATA_ROOT", data_root, existing.data_root),
            ("SILVASONIC_RUNTIME_PATH", runtime_path, existing.runtime_path),
        ):
            if key not in carried and wanted != effective:
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"{env_path} exists without {key}, so {effective} applies, not {wanted}; "
                    f"add the line {key}={wanted} to it",
                )
        return {
            "ok": True,
            "command": "init-env",
            "dry_run": dry_run,
            "changed": False,
            "already_exists": True,
            "path": str(env_path),
            "data_root": existing.data_root,
            "runtime_path": existing.runtime_path,
            "station_user": owner.user,
            "actions": actions,
        }

    content = f"SILVASONIC_DATA_ROOT={data_root}\nSILVASONIC_RUNTIME_PATH={runtime_path}\n".encode()
    actions.append(f"write {env_path} (mode 0640)")
    if not dry_run:
        _atomic_write_identity_bytes(env_path, content, mode=0o640, uid=0, gid=owner.gid)

    return {
        "ok": True,
        "command": "init-env",
        "dry_run": dry_run,
        "changed": True,
        "already_exists": False,
        "path": str(env_path),
        "data_root": data_root,
        "runtime_path": runtime_path,
        "station_user": owner.user,
        "actions": actions,
    }


def _resolve_identity_command_target(args: argparse.Namespace) -> tuple[Path, bool]:
    """Resolve ``(identity_dir, is_live_host)`` for R1/R8 commands."""
    identity_dir: Path | None = getattr(args, "identity_dir", None)
    root_explicit: bool = bool(getattr(args, "_root_explicit", False))
    root: Path = args.root
    if identity_dir is not None:
        if root_explicit:
            raise InstallerError(
                EXIT_USAGE,
                "--identity-dir cannot be combined with --root; pass one or the other",
            )
        parent = identity_dir.parent
        if parent != identity_dir:
            if not parent.exists():
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"parent directory of --identity-dir does not exist: {parent} "
                    "(the data partition is probably not mounted)",
                )
            if not parent.is_dir():
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"parent of --identity-dir is not a directory: {parent} "
                    "(the data partition is probably not mounted)",
                )
        return identity_dir, False
    return root / "etc" / "silvasonic", root == Path("/")


def _read_secret_from_stdin_or_prompt(
    *,
    from_stdin: bool,
    prompt: str,
    confirm_prompt: str | None = None,
) -> str:
    """Read a secret from stdin or interactive TTY prompt (R1: never from CLI arguments)."""
    if from_stdin or not sys.stdin.isatty():
        raw = sys.stdin.readline()
        if raw.endswith("\r\n"):
            secret = raw[:-2]
        elif raw.endswith("\n"):
            secret = raw[:-1]
        else:
            secret = raw
        _RUNTIME_SECRETS.add(secret)
        return secret
    secret = getpass.getpass(prompt)
    _RUNTIME_SECRETS.add(secret)
    if confirm_prompt is not None:
        confirm = getpass.getpass(confirm_prompt)
        _RUNTIME_SECRETS.add(confirm)
        if secret != confirm:
            raise InstallerError(EXIT_PRECONDITION, "entered secrets do not match")
    return secret


def cmd_init_identity(args: argparse.Namespace) -> dict[str, Any]:
    """CLI handler for ``install.py init-identity`` (ADR-0056 §2.6, R1, R8)."""
    identity_dir, is_live = _resolve_identity_command_target(args)
    dry_run: bool = args.dry_run
    allow_unprivileged: bool = bool(getattr(args, "allow_unprivileged", False))
    station_id_arg: str | None = args.station_id
    explicit_db: Path | None = getattr(args, "database", None)
    db_path: Path | None = None
    db_owner: OwnerInfo | None = None
    if explicit_db is not None:
        db_path = explicit_db
        if is_live and os.geteuid() == 0 and (explicit_db.exists() or explicit_db.is_symlink()):
            root_live: Path = args.root
            env_live = read_station_env(root_live)
            owner_fallback = resolve_data_root_owner(root_live, env_live.data_root)
            db_owner = _resolve_db_owner(explicit_db, owner_fallback)
    elif getattr(args, "identity_dir", None) is not None:
        # On a mounted data partition (deploy/image/persistence.tsv), identity/ sits beside
        # silvasonic/database/silvasonic.db; adopt its station identifier if present (L2).
        sibling_db = identity_dir.parent / "silvasonic" / "database" / "silvasonic.db"
        if sibling_db.exists() or sibling_db.is_symlink():
            db_path = sibling_db
    else:
        root: Path = args.root
        try:
            env = read_station_env(root)
        except InstallerError:
            env = None
        if env is not None:
            candidate_db = under_root(root, env.data_root) / "database" / "silvasonic.db"
            if candidate_db.exists() or candidate_db.is_symlink():
                db_path = candidate_db
                if is_live and os.geteuid() == 0:
                    owner_fallback = resolve_data_root_owner(root, env.data_root)
                    db_owner = _resolve_db_owner(candidate_db, owner_fallback)
    return init_identity(
        identity_dir,
        station_id=station_id_arg,
        db_path=db_path,
        db_owner=db_owner,
        use_runuser=is_live,
        dry_run=dry_run,
        allow_unprivileged=allow_unprivileged,
    )


def cmd_set_gateway_login(args: argparse.Namespace) -> dict[str, Any]:
    """CLI handler for ``install.py set-gateway-login`` (ADR-0056 §2.6, R1, R8)."""
    identity_dir, is_live = _resolve_identity_command_target(args)
    dry_run: bool = args.dry_run
    allow_unprivileged: bool = bool(getattr(args, "allow_unprivileged", False))
    password = _read_secret_from_stdin_or_prompt(
        from_stdin=bool(args.password_stdin),
        prompt="Gateway password: ",
        confirm_prompt="Confirm gateway password: ",
    )
    res = set_gateway_login(
        identity_dir,
        password=password,
        user=args.user,
        address=args.address,
        dry_run=dry_run,
        allow_unprivileged=allow_unprivileged,
    )
    if is_live and not dry_run and _is_systemd_unit_active("caddy.service"):
        res["actions"].append("run systemctl restart caddy.service")
        _run_tool(["systemctl", "restart", "caddy.service"])
        res["service_restarted"] = True
    return res


def cmd_set_fleet(args: argparse.Namespace) -> dict[str, Any]:
    """CLI handler for ``install.py set-fleet`` (ADR-0056 §2.6, R1, R8)."""
    identity_dir, is_live = _resolve_identity_command_target(args)
    dry_run: bool = args.dry_run
    allow_unprivileged: bool = bool(getattr(args, "allow_unprivileged", False))
    disable: bool = bool(args.disable)
    if disable and (args.url is not None or args.token_stdin or args.allow_http):
        raise InstallerError(
            EXIT_USAGE,
            "--disable cannot be combined with --url, --token-stdin, or --allow-http",
        )
    token: str | None = None
    if not disable:
        if args.url is None:
            raise InstallerError(EXIT_USAGE, "--url is required unless --disable is specified")
        token = _read_secret_from_stdin_or_prompt(
            from_stdin=bool(args.token_stdin),
            prompt="Fleet station token (sft_...): ",
        )
    station_gid = _resolve_station_gid_for_identity(
        root=args.root if getattr(args, "identity_dir", None) is None else None,
        identity_dir=getattr(args, "identity_dir", None),
    )
    res = set_fleet(
        identity_dir,
        url=args.url,
        token=token,
        report_interval_s=args.report_interval,
        allow_http=bool(args.allow_http),
        disable=disable,
        station_gid=station_gid,
        dry_run=dry_run,
        allow_unprivileged=allow_unprivileged,
    )
    if is_live and not dry_run and _is_systemd_unit_active("silvasonic.target"):
        if disable:
            if _is_systemd_unit_active("silvasonic-fleet-agent.service"):
                res["actions"].append("run systemctl stop silvasonic-fleet-agent.service")
                _run_tool(["systemctl", "stop", "silvasonic-fleet-agent.service"])
                res["service_restarted"] = True
        else:
            res["actions"].append("run systemctl restart silvasonic-fleet-agent.service")
            _run_tool(["systemctl", "restart", "silvasonic-fleet-agent.service"])
            res["service_restarted"] = True
    return res


def cmd_set_network_helper(args: argparse.Namespace) -> dict[str, Any]:
    """CLI handler for ``install.py set-network-helper on|off`` (ADR-0056 §2.6, R1, R8)."""
    identity_dir, is_live = _resolve_identity_command_target(args)
    dry_run: bool = args.dry_run
    allow_unprivileged: bool = bool(getattr(args, "allow_unprivileged", False))
    enabled = args.state == "on"
    res = set_network_helper(
        identity_dir,
        enabled=enabled,
        dry_run=dry_run,
        allow_unprivileged=allow_unprivileged,
    )
    if is_live and not dry_run:
        if enabled and _is_systemd_unit_active("silvasonic.target"):
            res["actions"].append("run systemctl start silvasonic-network-helper.service")
            _run_tool(["systemctl", "start", "silvasonic-network-helper.service"])
            res["service_action"] = "started"
        elif not enabled and _is_systemd_unit_active("silvasonic-network-helper.service"):
            res["actions"].append("run systemctl stop silvasonic-network-helper.service")
            _run_tool(["systemctl", "stop", "silvasonic-network-helper.service"])
            res["service_action"] = "stopped"
    return res


def _web_bundle_changed(
    root: Path,
    previous_release: str | None,
    new_manifest: dict[str, Any],
) -> bool:
    """Return True if the ``web_bundle`` files changed relative to ``previous_release``."""
    new_web = {
        str(entry["path"]): str(entry["sha256"])
        for entry in new_manifest.get("artifacts", [])
        if isinstance(entry, dict) and entry.get("kind") == "web_bundle"
    }
    if previous_release is None:
        return bool(new_web)
    prev_mf = root / _RELEASES_REL / previous_release / "manifest.json"
    if not prev_mf.is_file():
        return True
    try:
        prev_doc = json.loads(prev_mf.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
        return True
    if not isinstance(prev_doc, dict):
        return True
    prev_web = {
        str(entry["path"]): str(entry["sha256"])
        for entry in prev_doc.get("artifacts", [])
        if isinstance(entry, dict) and entry.get("kind") == "web_bundle"
    }
    return prev_web != new_web


def _systemd_unit_active_state(unit: str) -> str:
    """Return the systemd ActiveState reported by ``systemctl is-active <unit>``."""
    proc = _run_tool(["systemctl", "is-active", unit], check=False)
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if lines:
        return lines[0]
    return "active" if proc.returncode == 0 else "unknown"


def _release_stage2_service_units(
    release_dir: Path | None,
    *,
    include_caddy: bool = False,
) -> list[str]:
    """Return sorted non-template ``.service`` units shipped by a Stage 2 release."""
    units: set[str] = set()
    if release_dir is not None:
        stage2_systemd = release_dir / "deploy" / "native" / "stage2" / "systemd"
        if stage2_systemd.is_dir():
            for entry in stage2_systemd.iterdir():
                if (
                    entry.is_file()
                    and entry.name.endswith(".service")
                    and not entry.name.endswith("@.service")
                ):
                    units.add(entry.name)
        if not units:
            mf = _read_release_manifest_dict(release_dir)
            if mf is not None:
                for item in mf.get("artifacts", []):
                    if not isinstance(item, dict):
                        continue
                    rel = str(item.get("path", ""))
                    if (
                        rel.startswith("deploy/native/stage2/systemd/")
                        and rel.endswith(".service")
                        and not rel.endswith("@.service")
                    ):
                        units.add(Path(rel).name)
    if include_caddy:
        units.add("caddy.service")
    return sorted(units)


def _verify_stage2_services_active(
    release_dir: Path | None,
    *,
    include_caddy: bool,
    timeout_s: float,
) -> None:
    """Wait until ``silvasonic.target`` is active and no release service unit is ``failed``.

    Treats a failed unit or an unsettled target as an acceptance failure
    (``EXIT_ROLLBACK``) naming the failing unit so the caller triggers automatic
    rollback (R4).
    """
    unit_list = _release_stage2_service_units(release_dir, include_caddy=include_caddy)
    deadline = time.monotonic() + timeout_s
    last_failed_unit = "silvasonic.target"
    last_reason = "target_not_active"

    while True:
        target_state = _systemd_unit_active_state("silvasonic.target")
        if target_state == "failed":
            raise InstallerError(
                EXIT_ROLLBACK,
                "Stage 2 acceptance check failed: silvasonic.target entered failed state",
                extra={
                    "failed_unit": "silvasonic.target",
                    "failed_check": "unit_failed (state='failed')",
                },
            )

        pending_unit: tuple[str, str] | None = None
        for unit in unit_list:
            u_state = _systemd_unit_active_state(unit)
            if u_state == "failed":
                raise InstallerError(
                    EXIT_ROLLBACK,
                    f"Stage 2 acceptance check failed: {unit} entered failed state",
                    extra={
                        "failed_unit": unit,
                        "failed_check": "unit_failed (state='failed')",
                    },
                )
            if u_state in ("activating", "reloading", "deactivating") and pending_unit is None:
                pending_unit = (unit, u_state)

        if target_state == "active" and pending_unit is None:
            return

        if target_state != "active":
            last_failed_unit = "silvasonic.target"
            last_reason = f"target_not_active (state={target_state!r})"
        elif pending_unit is not None:
            last_failed_unit = pending_unit[0]
            last_reason = f"unit_not_settled (state={pending_unit[1]!r})"

        if time.monotonic() >= deadline:
            raise InstallerError(
                EXIT_ROLLBACK,
                f"Stage 2 acceptance check failed for {last_failed_unit}: {last_reason}",
                extra={
                    "failed_unit": last_failed_unit,
                    "failed_check": last_reason,
                },
            )
        time.sleep(_CHECK_POLL_S)


def _reset_stage2_start_limits(
    release_dir: Path | None,
    *,
    include_caddy: bool,
    dry_run: bool,
    actions: list[str],
) -> None:
    """Clear failed states and start counters so a deliberate restart is never refused.

    systemd counts the restarts of installs and rollbacks towards ``StartLimitBurst=``;
    a third switch within ten minutes left the analysis workers failed, and with them the
    rollback. The limit stays in force against a unit that crashes on its own.
    """
    units = [
        *_release_stage2_service_units(release_dir, include_caddy=include_caddy),
        "silvasonic.target",
    ]
    actions.append(f"run systemctl reset-failed {' '.join(units)}")
    if not dry_run:
        # Exits non-zero for a unit systemd has not loaded yet; that one has no counter.
        _run_tool(["systemctl", "reset-failed", *units], check=False)


def _restart_stage2_services(
    *,
    restart_caddy: bool,
    dry_run: bool,
    actions: list[str],
    enable_target: bool = True,
    release_dir: Path | None = None,
    check_timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
) -> list[str]:
    """Enable ``silvasonic.target`` (D3), restart Stage 2 units, and verify none failed (R4)."""
    if enable_target:
        actions.append("run systemctl enable silvasonic.target")
        if not dry_run:
            try:
                _run_tool(["systemctl", "enable", "silvasonic.target"])
            except InstallerError as exc:
                raise InstallerError(
                    exc.code, str(exc), extra={**exc.extra, "failed_unit": "silvasonic.target"}
                ) from exc
    release_units = _release_stage2_service_units(release_dir)
    units: list[str] = []
    if "silvasonic-database-recover.service" in release_units:
        units.append("silvasonic-database-recover.service")
    units.append("silvasonic-database-migrate.service")
    if _MEMORY_CLASS_UNIT in release_units:
        units.append(_MEMORY_CLASS_UNIT)
    units.append("silvasonic.target")
    if restart_caddy:
        units.append("caddy.service")
    _reset_stage2_start_limits(
        release_dir, include_caddy=restart_caddy, dry_run=dry_run, actions=actions
    )
    for unit in units:
        actions.append(f"run systemctl restart {unit}")
        if not dry_run:
            try:
                _run_tool(["systemctl", "restart", unit])
            except InstallerError as exc:
                raise InstallerError(
                    exc.code, str(exc), extra={**exc.extra, "failed_unit": unit}
                ) from exc
    if not dry_run:
        _verify_stage2_services_active(
            release_dir,
            include_caddy=restart_caddy,
            timeout_s=check_timeout_s,
        )
    return units


def _start_stage2_target(
    *,
    dry_run: bool,
    actions: list[str],
    release_dir: Path | None = None,
    check_timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
) -> list[str]:
    """Enable (D3), start ``silvasonic.target``, and verify target/units settled (R4)."""
    _reset_stage2_start_limits(release_dir, include_caddy=False, dry_run=dry_run, actions=actions)
    actions.append("run systemctl enable silvasonic.target")
    actions.append("run systemctl start silvasonic.target")
    if not dry_run:
        try:
            _run_tool(["systemctl", "enable", "silvasonic.target"])
            _run_tool(["systemctl", "start", "silvasonic.target"])
        except InstallerError as exc:
            raise InstallerError(
                exc.code, str(exc), extra={**exc.extra, "failed_unit": "silvasonic.target"}
            ) from exc
        _verify_stage2_services_active(
            release_dir,
            include_caddy=False,
            timeout_s=check_timeout_s,
        )
    return ["silvasonic.target"]


def _lookup_user_group(root: Path, user: str, group: str) -> OwnerInfo | None:
    """Resolve ``user`` and ``group`` from ``<root>/etc/{passwd,group}`` or host NSS."""
    if root != Path("/"):
        passwd_path = root / "etc" / "passwd"
        group_path = root / "etc" / "group"
        uid_val: int | None = None
        gid_val: int | None = None
        if passwd_path.is_file() and not passwd_path.is_symlink():
            for line in passwd_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split(":")
                if len(parts) >= 4 and parts[0] == user and parts[2].isdigit():
                    uid_val = int(parts[2])
                    break
        if group_path.is_file() and not group_path.is_symlink():
            for line in group_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and parts[0] == group and parts[2].isdigit():
                    gid_val = int(parts[2])
                    break
        if uid_val is not None and gid_val is not None:
            return OwnerInfo(uid=uid_val, gid=gid_val, user=user, group=group)
    try:
        pw = pwd.getpwnam(user)
        gr = grp.getgrnam(group)
        return OwnerInfo(uid=pw.pw_uid, gid=gr.gr_gid, user=pw.pw_name, group=gr.gr_name)
    except KeyError:
        return None


def _extract_release_sysusers_and_tmpfiles(
    files: dict[str, bytes],
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Return ``(sysusers_files, tmpfiles_files)`` keyed by basename from tarball bytes."""
    sysusers: dict[str, bytes] = {}
    tmpfiles: dict[str, bytes] = {}
    for rel in sorted(files):
        parts = rel.split("/")
        if len(parts) == 4 and parts[0] == "deploy" and parts[1] == "native":
            if parts[2] == "sysusers":
                sysusers[parts[3]] = files[rel]
            elif parts[2] == "tmpfiles":
                tmpfiles[parts[3]] = files[rel]
    return sysusers, tmpfiles


def _tmpfiles_declared_data_dirs(rendered_bytes: bytes, data_root: str) -> list[str]:
    """Return paths at or below ``data_root`` declared with ``d`` in rendered ``tmpfiles.d``."""
    base = data_root.rstrip("/")
    declared: list[str] = []
    for raw_line in rendered_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[0] == "d":
            p = parts[1].rstrip("/") or "/"
            if p == base or p.startswith(f"{base}/"):
                declared.append(p)
    return declared


def _check_no_tmpfiles_data_symlinks(
    root: Path,
    rendered_tmpfiles: bytes,
    data_root: str,
) -> None:
    """Refuse symlinks at ``data_root`` or any ``tmpfiles.d``-declared path beneath it (O-1)."""
    for abs_path in _tmpfiles_declared_data_dirs(rendered_tmpfiles, data_root):
        candidate = under_root(root, abs_path)
        if candidate.is_symlink():
            raise InstallerError(
                EXIT_PRECONDITION,
                f"refusing symlink at tmpfiles-managed data directory: {candidate}",
            )


def _release_can_bootstrap_data_root(files: dict[str, bytes], env: StationEnv) -> bool:
    """Return True iff ``env.data_root`` is the default data root and ``tmpfiles.d`` declares it.

    A deviating ``SILVASONIC_DATA_ROOT`` must already exist on disk and be owned by a
    non-root station user (ADR-0056 §2.6): refusing a missing deviating path prevents a
    mistyped ``station.env`` from silently creating an empty root owned by ``silvasonic``.
    """
    if env.data_root.rstrip("/") != _DEFAULT_DATA_ROOT:
        return False
    _sysusers, tmpfiles = _extract_release_sysusers_and_tmpfiles(files)
    if not tmpfiles:
        return False
    probe_owner = OwnerInfo(
        uid=450, gid=450, user=_DEFAULT_STATION_USER, group=_DEFAULT_STATION_GROUP
    )
    for raw in tmpfiles.values():
        rendered = _render_tmpfiles(raw.decode("utf-8"), env, probe_owner)
        if env.data_root.rstrip("/") in _tmpfiles_declared_data_dirs(rendered, env.data_root):
            return True
    return False


def _bootstrap_user_and_dirs(
    root: Path,
    env: StationEnv,
    files: dict[str, bytes],
    *,
    existing_owner: OwnerInfo | None,
    dry_run: bool,
    actions: list[str],
) -> OwnerInfo:
    """Apply release ``sysusers.d`` and ``tmpfiles.d`` before needing user or data dirs (R1).

    Applies only the release's own ``sysusers.d`` / ``tmpfiles.d`` files via a
    root-only temporary directory under ``<root>/run`` (leaving ``/etc`` untouched
    until ``apply_host_files`` runs after ``current`` switches). Preserves any
    existing user UID/GID and existing directory owner/mode.
    """
    sysusers_files, tmpfiles_files = _extract_release_sysusers_and_tmpfiles(files)
    data_root_dir = under_root(root, env.data_root)

    need_sysusers = bool(sysusers_files) and (
        existing_owner is None
        or (
            root == Path("/")
            and _lookup_user_group(root, _DEFAULT_STATION_USER, _DEFAULT_STATION_GROUP) is None
        )
    )

    tmp_dir: Path | None = None

    def _ensure_bootstrap_tmp_dir() -> Path:
        nonlocal tmp_dir
        if tmp_dir is None:
            run_dir = root / "run"
            _ensure_dir_mode(run_dir, mode=0o755, root=root)
            candidate = run_dir / f".silvasonic-bootstrap-{os.getpid()}-{secrets.token_hex(4)}"
            os.mkdir(candidate, 0o700)
            if os.geteuid() == 0:
                os.chown(candidate, 0, 0)
            tmp_dir = candidate
        return tmp_dir

    try:
        if need_sysusers:
            for name, payload in sorted(sysusers_files.items()):
                if dry_run:
                    actions.append(f"run systemd-sysusers <release:sysusers/{name}>")
                else:
                    bdir = _ensure_bootstrap_tmp_dir()
                    conf_path = bdir / f"sysusers-{name}"
                    _atomic_write_bytes(conf_path, payload, mode=0o644, uid=0, gid=0, root=root)
                    actions.append(f"run systemd-sysusers {conf_path}")
                    _run_tool(["systemd-sysusers", str(conf_path)])

        if existing_owner is not None:
            bootstrap_owner = existing_owner
        else:
            resolved = _lookup_user_group(root, _DEFAULT_STATION_USER, _DEFAULT_STATION_GROUP)
            if resolved is not None:
                bootstrap_owner = resolved
            elif dry_run or (root != Path("/") and need_sysusers):
                bootstrap_owner = OwnerInfo(
                    uid=450,
                    gid=450,
                    user=_DEFAULT_STATION_USER,
                    group=_DEFAULT_STATION_GROUP,
                )
            else:
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"station user '{_DEFAULT_STATION_USER}' does not exist and could not be "
                    "created from release sysusers.d",
                )

        rendered_tmpfiles: list[tuple[str, bytes, list[str]]] = []
        missing_any_dir = not data_root_dir.exists()
        for name, payload in sorted(tmpfiles_files.items()):
            rendered = _render_tmpfiles(payload.decode("utf-8"), env, bootstrap_owner)
            _check_no_tmpfiles_data_symlinks(root, rendered, env.data_root)
            declared = _tmpfiles_declared_data_dirs(rendered, env.data_root)
            if any(not under_root(root, p).exists() for p in declared):
                missing_any_dir = True
            rendered_tmpfiles.append((name, rendered, declared))

        if missing_any_dir:
            if not rendered_tmpfiles and not data_root_dir.exists():
                raise InstallerError(
                    EXIT_PRECONDITION,
                    f"data root does not exist or is not a directory: {data_root_dir}",
                )
            for name, rendered, declared in rendered_tmpfiles:
                if not declared and data_root_dir.exists():
                    continue
                if dry_run:
                    actions.append(f"run systemd-tmpfiles --create <release:tmpfiles/{name}>")
                else:
                    bdir = _ensure_bootstrap_tmp_dir()
                    conf_path = bdir / f"tmpfiles-{name}"
                    _atomic_write_bytes(conf_path, rendered, mode=0o644, uid=0, gid=0, root=root)
                    actions.append(f"run systemd-tmpfiles --create {conf_path}")
                    _run_tool(["systemd-tmpfiles", "--create", str(conf_path)])

        if dry_run and existing_owner is None:
            return bootstrap_owner
        return resolve_data_root_owner(root, env.data_root)
    finally:
        if tmp_dir is not None and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_install(args: argparse.Namespace) -> dict[str, Any]:
    """Verify, unpack, test ``--version``/venv, switch ``current``, apply host files, restart."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    tarball_path: Path = args.tarball
    check_timeout_s: float = args.check_timeout
    models_cache: Path | None = getattr(args, "models_cache", None)
    skip_models: bool = bool(getattr(args, "skip_models", False))
    offline_models: bool = bool(getattr(args, "offline_models", False))
    no_start_target: bool = bool(getattr(args, "no_start_target", False))
    containers_stopped: bool = bool(getattr(args, "containers_stopped", False))
    completed_steps: list[str] | None = getattr(args, "_completed_steps", None)

    if skip_models and offline_models:
        raise InstallerError(EXIT_USAGE, "--skip-models and --offline-models cannot be combined")

    _verify_root_only_writable(tarball_path, label="tarball")

    if dry_run:
        return _cmd_install_unlocked(
            root,
            tarball_path=tarball_path,
            check_timeout_s=check_timeout_s,
            dry_run=True,
            models_cache=models_cache,
            skip_models=skip_models,
            offline_models=offline_models,
            no_start_target=no_start_target,
            containers_stopped=containers_stopped,
            actions_out=completed_steps,
        )

    lock_path = root / _LOCK_REL
    if lock_path.exists() or lock_path.is_symlink():
        with _acquire_install_lock(root):
            return _cmd_install_unlocked(
                root,
                tarball_path=tarball_path,
                check_timeout_s=check_timeout_s,
                dry_run=False,
                models_cache=models_cache,
                skip_models=skip_models,
                offline_models=offline_models,
                no_start_target=no_start_target,
                containers_stopped=containers_stopped,
                actions_out=completed_steps,
            )

    # First run on a clean root: verify tarball and Stage 2 preconditions in memory before
    # creating the lock file so invalid tarballs or unmet preconditions leave zero bytes written.
    env = read_station_env(root)
    data_root_dir = under_root(root, env.data_root)
    owner_pre: OwnerInfo | None = (
        resolve_data_root_owner(root, env.data_root)
        if (data_root_dir.exists() or data_root_dir.is_symlink())
        else None
    )
    manifest, files, release_id = _read_and_verify_tarball(tarball_path)
    if owner_pre is None and not _release_can_bootstrap_data_root(files, env):
        resolve_data_root_owner(root, env.data_root)
    _check_installed_release_conflict(root, release_id, manifest, files["manifest.json"])
    _read_managed_host_state_raw(root)
    current_before_preflight = _read_symlink_release(root, _CURRENT_REL)
    if is_stage2_manifest(manifest):
        _check_gateway_env(root)
        _check_station_id_preflight(root, env, owner_pre)
        caddy_exec_path = _resolve_caddy_binary_path_from_mapping(files, root=root)
        _check_caddy_version(root, caddy_exec_path)
        _check_no_running_containers(
            root,
            env,
            owner_pre,
            current_before=current_before_preflight,
            containers_stopped=containers_stopped,
        )
    else:
        _check_not_stage1_over_stage2(
            root,
            is_stage2=False,
            current_before=current_before_preflight,
        )

    with _acquire_install_lock(root):
        return _cmd_install_unlocked(
            root,
            tarball_path=tarball_path,
            check_timeout_s=check_timeout_s,
            dry_run=False,
            preloaded=(env, owner_pre, manifest, files, release_id),
            models_cache=models_cache,
            skip_models=skip_models,
            offline_models=offline_models,
            no_start_target=no_start_target,
            containers_stopped=containers_stopped,
            actions_out=completed_steps,
        )


def _cmd_install_unlocked(
    root: Path,
    *,
    tarball_path: Path,
    check_timeout_s: float,
    dry_run: bool,
    preloaded: (
        tuple[StationEnv, OwnerInfo | None, dict[str, Any], dict[str, bytes], str] | None
    ) = None,
    models_cache: Path | None = None,
    skip_models: bool = False,
    offline_models: bool = False,
    no_start_target: bool = False,
    containers_stopped: bool = False,
    actions_out: list[str] | None = None,
) -> dict[str, Any]:
    actions: list[str] = actions_out if actions_out is not None else []

    if preloaded is not None:
        env, owner_pre, manifest, files, release_id = preloaded
    else:
        env = read_station_env(root)
        data_root_dir = under_root(root, env.data_root)
        owner_pre = (
            resolve_data_root_owner(root, env.data_root)
            if (data_root_dir.exists() or data_root_dir.is_symlink())
            else None
        )
        manifest, files, release_id = _read_and_verify_tarball(tarball_path)
        if owner_pre is None and not _release_can_bootstrap_data_root(files, env):
            resolve_data_root_owner(root, env.data_root)

    is_stage2 = is_stage2_manifest(manifest)
    current_before = _read_symlink_release(root, _CURRENT_REL)
    previous_before = _read_symlink_release(root, _PREVIOUS_REL)
    release_dir = root / _RELEASES_REL / release_id

    # Refuse before unpacking if release_id is already installed with a different manifest
    # or if managed-host-files.json exists on disk in a corrupt/unreadable state (C5, M1).
    _check_installed_release_conflict(root, release_id, manifest, files["manifest.json"])
    _read_managed_host_state_raw(root)

    # Stage 2 / cross-stage preflight checks (B1, B2, C1, C2, R8): enforce before any mutation.
    caddy_version: tuple[int, int, int] | None = None
    station_id_db_warning: str | None = None
    if is_stage2:
        _check_gateway_env(root)
        station_id_db_warning = _check_station_id_preflight(root, env, owner_pre)
        caddy_exec_path = _resolve_caddy_binary_path_from_mapping(files, root=root)
        caddy_version, _ = _check_caddy_version(root, caddy_exec_path)
        _check_no_running_containers(
            root,
            env,
            owner_pre,
            current_before=current_before,
            containers_stopped=containers_stopped,
        )
    else:
        _check_not_stage1_over_stage2(
            root,
            is_stage2=False,
            current_before=current_before,
        )

    # R1: Apply release sysusers.d and tmpfiles.d before needing user or directories.
    owner = _bootstrap_user_and_dirs(
        root,
        env,
        files,
        existing_owner=owner_pre,
        dry_run=dry_run,
        actions=actions,
    )

    pruned_backups: list[str] = []
    warnings: list[str] = []
    if station_id_db_warning is not None:
        warnings.append(station_id_db_warning)

    # Convergence check: same release already at `current` and verified on disk.
    # Re-apply host files and restart/verify any active Recorder unit not yet running release_id.
    if current_before == release_id and _release_dir_matches_manifest(release_dir, manifest):
        models_summary_conv: dict[str, Any] | None = None
        if is_stage2:
            models_summary_conv = _stage_or_skip_models(
                root,
                env,
                owner,
                manifest,
                models_cache=models_cache,
                skip_models=skip_models,
                offline_models=offline_models,
                dry_run=dry_run,
                actions=actions,
            )
        if is_stage2:
            db_path_conv_id = under_root(root, env.data_root) / "database" / "silvasonic.db"
            db_owner_conv = (
                _resolve_db_owner(db_path_conv_id, owner)
                if root == Path("/") and os.geteuid() == 0 and db_path_conv_id.is_file()
                else owner
            )
            init_identity(
                root / "etc" / "silvasonic",
                db_path=(
                    db_path_conv_id
                    if (db_path_conv_id.exists() or db_path_conv_id.is_symlink())
                    else None
                ),
                db_owner=db_owner_conv,
                use_runuser=root == Path("/"),
                dry_run=dry_run,
                allow_unprivileged=True,
                ignore_unreadable_db=True,
                actions=actions,
            )
            conv_uses_nh_marker = _release_uses_network_helper_marker(release_dir)
            if (
                conv_uses_nh_marker
                and _has_legacy_network_helper_link(root)
                and not (root / _NETWORK_HELPER_MARKER_REL).exists()
            ):
                set_network_helper(
                    root / "etc" / "silvasonic",
                    enabled=True,
                    dry_run=dry_run,
                    allow_unprivileged=True,
                    actions=actions,
                )
        prev_start_pending = _is_stage2_start_pending(root) if is_stage2 else False
        apply_changes: dict[str, Any] = {}
        host_changed = apply_host_files(
            root,
            env,
            owner,
            dry_run=dry_run,
            actions=actions,
            stage2=is_stage2,
            changes_out=apply_changes,
            mark_stage2_start_pending=prev_start_pending,
            caddy_version=caddy_version,
        )
        models_changed = bool(
            models_summary_conv
            and (models_summary_conv.get("fetched", 0) or models_summary_conv.get("planned", 0))
        )
        if is_stage2 and no_start_target:
            return {
                "ok": True,
                "command": "install",
                "dry_run": dry_run,
                "stage": 2,
                "release_id": release_id,
                "changed": host_changed or models_changed,
                "already_current": True,
                "no_start_target": True,
                "restarted_units": [],
                "models": models_summary_conv,
                "pruned_backups": pruned_backups,
                **({"warnings": warnings} if warnings else {}),
                **(
                    {"encryption_key_path": apply_changes["encryption_key_path"]}
                    if "encryption_key_path" in apply_changes
                    else {}
                ),
                "actions": actions,
            }
        started_stage2_conv: list[str] = []
        if is_stage2:
            try:
                if prev_start_pending or host_changed:
                    restart_caddy_conv = (
                        True
                        if prev_start_pending
                        else bool(apply_changes.get("caddy_changed", False))
                    )
                    started_stage2_conv = _restart_stage2_services(
                        restart_caddy=restart_caddy_conv,
                        dry_run=dry_run,
                        actions=actions,
                        release_dir=release_dir,
                        check_timeout_s=check_timeout_s,
                    )
                    if not dry_run:
                        _set_stage2_start_pending(root, False)
                elif not _is_systemd_unit_active("silvasonic.target"):
                    started_stage2_conv = _start_stage2_target(
                        dry_run=dry_run,
                        actions=actions,
                        release_dir=release_dir,
                        check_timeout_s=check_timeout_s,
                    )
            except InstallerError as exc:
                # D4a: A Stage 2 re-run of the current release never rolls back by itself.
                raise InstallerError(
                    EXIT_ERROR,
                    str(exc),
                    extra={
                        **exc.extra,
                        "release_id": release_id,
                        "stage": 2,
                        "already_current": True,
                        "rolled_back": False,
                        "actions": actions,
                    },
                ) from exc
        active_units = _list_active_recorder_units()
        units_to_restart = [
            unit for unit in active_units if not _unit_matches_release(root, env, unit, release_id)
        ]
        if units_to_restart:
            conv_before_states: dict[str, Any] = {}
            attempted, failure = _restart_recorders_rolling(
                root,
                env,
                units_to_restart,
                release_id,
                check_timeout_s=check_timeout_s,
                dry_run=dry_run,
                actions=actions,
                before_states_out=conv_before_states,
            )
            if failure is not None and not dry_run:
                failed_unit, failed_check, failed_state = failure
                if is_stage2:
                    # D4a: Stage 2 re-run of current release reports failure without rollback;
                    # current, host files, and database stay as they are.
                    raise InstallerError(
                        EXIT_ERROR,
                        f"recorder check failed for {failed_unit}: {failed_check} "
                        "(Stage 2 re-run of current release does not auto-roll back)",
                        extra={
                            "release_id": release_id,
                            "stage": 2,
                            "already_current": True,
                            "failed_unit": failed_unit,
                            "failed_check": failed_check,
                            **(
                                {"failed_recorder_state": failed_state}
                                if failed_state is not None
                                else {}
                            ),
                            "rolled_back": False,
                            "actions": actions,
                        },
                    )
                rolled_back = False
                rollback_info: dict[str, Any] | None = None
                if previous_before is not None and previous_before != release_id:
                    rollback_units = [
                        unit
                        for unit in active_units
                        if unit in attempted
                        or not _unit_matches_release(root, env, unit, previous_before)
                    ]
                    rollback_info = _execute_rollback(
                        root,
                        env,
                        owner,
                        target_units=rollback_units,
                        check_timeout_s=check_timeout_s,
                        dry_run=False,
                        actions=actions,
                        restore_previous_on_failure=True,
                        previous_before=previous_before,
                        automatic=True,
                        recorder_before_states=conv_before_states,
                    )
                    rolled_back = True
                raise InstallerError(
                    EXIT_ROLLBACK,
                    f"recorder check failed for {failed_unit}: {failed_check}",
                    extra={
                        "release_id": release_id,
                        "failed_unit": failed_unit,
                        "failed_check": failed_check,
                        **(
                            {"failed_recorder_state": failed_state}
                            if failed_state is not None
                            else {}
                        ),
                        "rolled_back": rolled_back,
                        "rollback": rollback_info,
                        **(
                            {
                                k: rollback_info[k]
                                for k in (
                                    "database_restored",
                                    "database_rollback_error",
                                    "stage2_services_started",
                                )
                                if k in rollback_info
                            }
                            if rollback_info is not None
                            else {}
                        ),
                        **(
                            {
                                "rollback_error": (
                                    f"rollback verification failed for "
                                    f"{rollback_info['rollback_failed_unit']}: "
                                    f"{rollback_info['rollback_failed_check']}"
                                )
                            }
                            if rollback_info is not None and "rollback_failed_unit" in rollback_info
                            else {}
                        ),
                        "actions": actions,
                    },
                )
            pruned_set_aside_conv: list[str] = []
            nh_link_migrated_conv = False
            if is_stage2 and _release_uses_network_helper_marker(release_dir):
                nh_link_migrated_conv = _remove_legacy_network_helper_link(
                    root, dry_run=dry_run, actions=actions
                )
            if not dry_run:
                _clear_switch_record(root)
                if is_stage2:
                    db_path_conv = under_root(root, env.data_root) / "database" / "silvasonic.db"
                    pruned_set_aside_conv = _run_set_aside_prune(
                        release_dir,
                        release_id,
                        env,
                        db_path_conv,
                        owner,
                        actions=actions,
                        warnings=warnings,
                    )
            res: dict[str, Any] = {
                "ok": True,
                "command": "install",
                "dry_run": dry_run,
                "release_id": release_id,
                "changed": True,
                "already_current": False,
                "restarted_units": attempted,
                "actions": actions,
            }
            if is_stage2:
                res["stage"] = 2
                res["models"] = models_summary_conv
                res["pruned_backups"] = pruned_backups
                if pruned_set_aside_conv:
                    res["pruned_set_aside"] = pruned_set_aside_conv
                if nh_link_migrated_conv:
                    res["network_helper_link_migrated"] = True
                if warnings:
                    res["warnings"] = warnings
                if started_stage2_conv:
                    res["started_stage2_units"] = started_stage2_conv
                if "encryption_key_path" in apply_changes:
                    res["encryption_key_path"] = apply_changes["encryption_key_path"]
            return res
        pruned_set_aside_cur: list[str] = []
        nh_link_migrated_cur = False
        if is_stage2 and _release_uses_network_helper_marker(release_dir):
            nh_link_migrated_cur = _remove_legacy_network_helper_link(
                root, dry_run=dry_run, actions=actions
            )
        if not dry_run:
            _clear_switch_record(root)
            if is_stage2:
                db_path_cur = under_root(root, env.data_root) / "database" / "silvasonic.db"
                pruned_set_aside_cur = _run_set_aside_prune(
                    release_dir,
                    release_id,
                    env,
                    db_path_cur,
                    owner,
                    actions=actions,
                    warnings=warnings,
                )
        res_cur: dict[str, Any] = {
            "ok": True,
            "command": "install",
            "dry_run": dry_run,
            "release_id": release_id,
            "changed": (
                host_changed or models_changed or bool(started_stage2_conv) or nh_link_migrated_cur
            ),
            "already_current": True,
            "restarted_units": [],
            "actions": actions,
        }
        if is_stage2:
            res_cur["stage"] = 2
            res_cur["models"] = models_summary_conv
            res_cur["pruned_backups"] = pruned_backups
            if pruned_set_aside_cur:
                res_cur["pruned_set_aside"] = pruned_set_aside_cur
            if nh_link_migrated_cur:
                res_cur["network_helper_link_migrated"] = True
            if warnings:
                res_cur["warnings"] = warnings
            if started_stage2_conv:
                res_cur["started_stage2_units"] = started_stage2_conv
            if "encryption_key_path" in apply_changes:
                res_cur["encryption_key_path"] = apply_changes["encryption_key_path"]
        return res_cur

    actions.append(f"unpack {tarball_path} -> {release_dir}")
    actions.append(
        f"verify {release_dir / 'bin' / 'silvasonic-recorder'} --version as {owner.user}"
    )
    if is_stage2:
        actions.append(
            f"verify {release_dir / 'venv' / 'bin' / 'python'} -I -B imports as {owner.user}"
        )

    version_output = ""
    if not dry_run:
        _unpack_release(root, release_id, manifest, files, tarball_path=tarball_path, owner=owner)
        if (release_dir / "deploy" / "native" / "recorder_check.py").is_file():
            _load_recorder_check_module(root=root, release_id=release_id)
        version_output = _verify_unpacked_binary_version(release_dir, release_id, owner)
        if is_stage2:
            _verify_unpacked_venv_imports(release_dir, owner)

    models_summary: dict[str, Any] | None = None
    if is_stage2:
        models_summary = _stage_or_skip_models(
            root,
            env,
            owner,
            manifest,
            models_cache=models_cache,
            skip_models=skip_models,
            offline_models=offline_models,
            dry_run=dry_run,
            actions=actions,
        )

    prior_switch: dict[str, Any] | None = None
    if not dry_run:
        # Verify systemd is reachable before running DB migrations or switching symlinks.
        _list_active_recorder_units()
        prior_switch = _load_switch_record(root)
        _save_switch_record(root, from_release=current_before, to_release=release_id)

    migration_record: dict[str, Any] | None = None
    min_schema_raw = manifest.get("min_schema_version")
    if (
        is_stage2
        and isinstance(min_schema_raw, int)
        and not isinstance(min_schema_raw, bool)
        and min_schema_raw >= 1
    ):
        db_path = under_root(root, env.data_root) / "database" / "silvasonic.db"
        try:
            migration_record, pruned_backups = _run_pre_switch_db_migration(
                root,
                env,
                release_dir,
                release_id,
                current_before,
                db_path,
                owner,
                min_schema_raw,
                dry_run=dry_run,
                actions=actions,
                warnings=warnings,
                prior_switch=prior_switch,
                check_timeout_s=check_timeout_s,
            )
        except Exception as exc:
            if not dry_run and not (
                isinstance(exc, InstallerError) and exc.extra.get("keep_switch_record")
            ):
                _clear_switch_record(root)
            raise

    if current_before is not None and current_before != release_id:
        actions.append(f"switch previous -> releases/{current_before}")
    actions.append(f"switch current -> releases/{release_id}")

    if not dry_run:
        if current_before is not None and current_before != release_id:
            _atomic_symlink(root / _PREVIOUS_REL, f"releases/{current_before}", root=root)
        _atomic_symlink(root / _CURRENT_REL, f"releases/{release_id}", root=root)

    if dry_run:
        target_uses_nh_marker_dry = is_stage2 and _release_uses_network_helper_marker(
            source_files=files
        )
        if is_stage2:
            db_path_dry_id = under_root(root, env.data_root) / "database" / "silvasonic.db"
            db_owner_dry = (
                _resolve_db_owner(db_path_dry_id, owner)
                if root == Path("/") and os.geteuid() == 0 and db_path_dry_id.is_file()
                else owner
            )
            init_identity(
                root / "etc" / "silvasonic",
                db_path=(
                    db_path_dry_id
                    if (db_path_dry_id.exists() or db_path_dry_id.is_symlink())
                    else None
                ),
                db_owner=db_owner_dry,
                use_runuser=root == Path("/"),
                dry_run=True,
                allow_unprivileged=True,
                ignore_unreadable_db=True,
                actions=actions,
            )
            if (
                target_uses_nh_marker_dry
                and _has_legacy_network_helper_link(root)
                and not (root / _NETWORK_HELPER_MARKER_REL).exists()
            ):
                set_network_helper(
                    root / "etc" / "silvasonic",
                    enabled=True,
                    dry_run=True,
                    allow_unprivileged=True,
                    actions=actions,
                )
        dry_changes: dict[str, Any] = {}
        apply_host_files(
            root,
            env,
            owner,
            dry_run=True,
            actions=actions,
            release_id_override=release_id,
            source_files=files,
            stage2=is_stage2,
            changes_out=dry_changes,
            caddy_version=caddy_version,
        )
        if is_stage2 and no_start_target:
            return {
                "ok": True,
                "command": "install",
                "dry_run": True,
                "stage": 2,
                "release_id": release_id,
                "changed": True,
                "already_current": False,
                "no_start_target": True,
                "restarted_units": [],
                "models": models_summary,
                "pruned_backups": pruned_backups,
                **({"warnings": warnings} if warnings else {}),
                **(
                    {"encryption_key_path": dry_changes["encryption_key_path"]}
                    if "encryption_key_path" in dry_changes
                    else {}
                ),
                "actions": actions,
            }
        if is_stage2:
            restart_caddy_dry = (
                _is_stage2_start_pending(root)
                or bool(dry_changes.get("caddy_changed", False))
                or _web_bundle_changed(root, current_before, manifest)
            )
            _restart_stage2_services(
                restart_caddy=restart_caddy_dry,
                dry_run=True,
                actions=actions,
            )
        active_units = _list_active_recorder_units()
        for unit in active_units:
            actions.append(f"restart {unit} and verify release {release_id}")
        if is_stage2 and target_uses_nh_marker_dry:
            _remove_legacy_network_helper_link(root, dry_run=True, actions=actions)
        dry_res: dict[str, Any] = {
            "ok": True,
            "command": "install",
            "dry_run": True,
            "release_id": release_id,
            "changed": True,
            "already_current": False,
            "restarted_units": active_units,
            "actions": actions,
        }
        if is_stage2:
            dry_res["stage"] = 2
            dry_res["models"] = models_summary
            dry_res["pruned_backups"] = pruned_backups
            dry_res["skip_models"] = skip_models
            if warnings:
                dry_res["warnings"] = warnings
            if "encryption_key_path" in dry_changes:
                dry_res["encryption_key_path"] = dry_changes["encryption_key_path"]
        return dry_res

    apply_changes_live: dict[str, Any] = {}
    prev_start_pending_live = _is_stage2_start_pending(root) if is_stage2 else False
    stage2_restart_attempted = False
    started_stage2_live: list[str] = []
    nh_marker_created_for_move = False
    target_uses_nh_marker = is_stage2 and _release_uses_network_helper_marker(release_dir)
    try:
        if is_stage2:
            db_path_id = under_root(root, env.data_root) / "database" / "silvasonic.db"
            db_owner_live = (
                _resolve_db_owner(db_path_id, owner)
                if root == Path("/") and os.geteuid() == 0 and db_path_id.is_file()
                else owner
            )
            init_identity(
                root / "etc" / "silvasonic",
                db_path=(db_path_id if (db_path_id.exists() or db_path_id.is_symlink()) else None),
                db_owner=db_owner_live,
                use_runuser=root == Path("/"),
                dry_run=False,
                allow_unprivileged=True,
                ignore_unreadable_db=True,
                actions=actions,
            )
            # ADR-0056 §2.6 / R4: write the marker when migrating from a legacy enablement
            # link, but KEEP the link until post-switch verification has passed!
            if (
                target_uses_nh_marker
                and _has_legacy_network_helper_link(root)
                and not (root / _NETWORK_HELPER_MARKER_REL).exists()
            ):
                set_network_helper(
                    root / "etc" / "silvasonic",
                    enabled=True,
                    dry_run=False,
                    allow_unprivileged=True,
                    actions=actions,
                )
                nh_marker_created_for_move = True
        apply_host_files(
            root,
            env,
            owner,
            dry_run=False,
            actions=actions,
            stage2=is_stage2,
            changes_out=apply_changes_live,
            mark_stage2_start_pending=is_stage2,
            caddy_version=caddy_version,
        )
        if is_stage2 and no_start_target:
            _clear_switch_record(root)
            return {
                "ok": True,
                "command": "install",
                "dry_run": False,
                "stage": 2,
                "release_id": release_id,
                "previous_release": current_before,
                "version_output": version_output,
                "changed": True,
                "already_current": False,
                "no_start_target": True,
                "restarted_units": [],
                "models": models_summary,
                "pruned_backups": pruned_backups,
                **({"warnings": warnings} if warnings else {}),
                **(
                    {"encryption_key_path": apply_changes_live["encryption_key_path"]}
                    if "encryption_key_path" in apply_changes_live
                    else {}
                ),
                "actions": actions,
            }
        if is_stage2:
            # A pending start means an earlier run wrote the Caddyfile and never restarted
            # Caddy: it still serves its old configuration, without our login.
            restart_caddy = (
                prev_start_pending_live
                or bool(apply_changes_live.get("caddy_changed", False))
                or _web_bundle_changed(root, current_before, manifest)
            )
            stage2_restart_attempted = True
            started_stage2_live = _restart_stage2_services(
                restart_caddy=restart_caddy,
                dry_run=False,
                actions=actions,
                release_dir=release_dir,
                check_timeout_s=check_timeout_s,
            )
            _set_stage2_start_pending(root, False)
        active_units = _list_active_recorder_units()
    except Exception as exc:
        if nh_marker_created_for_move:
            with contextlib.suppress(InstallerError, OSError):
                set_network_helper(
                    root / "etc" / "silvasonic",
                    enabled=False,
                    dry_run=False,
                    actions=actions,
                )
        rolled_back = False
        rollback_error: str | None = None
        rollback_info_err: dict[str, Any] | None = None
        d1_extra: dict[str, Any] = {}
        db_restore_failed_err = False
        stage2_restart_failed_err = False
        if current_before is not None and current_before != release_id:
            actions.append(f"rollback current -> releases/{current_before}")
            try:
                rollback_info_err = _execute_rollback(
                    root,
                    env,
                    owner,
                    target_units=[],
                    check_timeout_s=check_timeout_s,
                    dry_run=False,
                    actions=actions,
                    restore_previous_on_failure=True,
                    previous_before=previous_before,
                    migration_record=migration_record,
                    force_stage2_restart=stage2_restart_attempted,
                    automatic=True,
                )
                rolled_back = True
                for key in (
                    "database_restored",
                    "database_rollback_error",
                    "database_hold",
                    "stage2_services_started",
                    "backup_timestamp",
                ):
                    if key in rollback_info_err:
                        d1_extra[key] = rollback_info_err[key]
                if rollback_info_err.get("database_restored") is False:
                    db_restore_failed_err = True
                if rollback_info_err.get("stage2_restart_error"):
                    stage2_restart_failed_err = True
                    rollback_error = str(rollback_info_err["stage2_restart_error"])
            except Exception as rb_exc:
                rolled_back = _read_symlink_release(root, _CURRENT_REL) == current_before
                rollback_error = str(rb_exc)
        elif current_before is None:
            target_stopped_fresh = False
            try:
                managed_fresh_list, _, _, preserved_fresh = _load_managed_host_state(root)
                active_preserved_fresh: list[str] = []
                if is_stage2 and (
                    stage2_restart_attempted or _is_systemd_unit_active("silvasonic.target")
                ):
                    active_preserved_fresh = _active_preserved_systemd_units(
                        preserved_fresh, managed_fresh_list
                    )
                    actions.append("run systemctl stop silvasonic.target")
                    _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
                    target_stopped_fresh = True
                cur_link = root / _CURRENT_REL
                if cur_link.exists() or cur_link.is_symlink():
                    cur_link.unlink()
                    _fsync_dir(cur_link.parent)
                restored_fresh: list[str] = []
                _remove_all_managed_host_files(root, actions=actions, restored_out=restored_fresh)
                if active_preserved_fresh:
                    _restart_restored_preserved_units(
                        active_preserved_fresh,
                        set(restored_fresh),
                        dry_run=False,
                        actions=actions,
                    )
                rolled_back = True
            except Exception as rb_exc:
                rollback_error = str(rb_exc)
            if migration_record is not None:
                try:
                    db_rb_fresh = _maybe_rollback_database(
                        root,
                        env,
                        owner,
                        cur_id=release_id,
                        prev_id=None,
                        prev_manifest=None,
                        target_already_stopped=target_stopped_fresh if rolled_back else False,
                        managed_has_target=False,
                        dry_run=False,
                        actions=actions,
                        migration_record=migration_record,
                        allow_disk_record=False,
                    )
                    if db_rb_fresh.get("performed"):
                        d1_extra["database_restored"] = True
                        d1_extra["database_rollback"] = db_rb_fresh
                except Exception as db_exc:
                    db_restore_failed_err = True
                    d1_extra["database_restored"] = False
                    d1_extra["database_rollback_error"] = str(db_exc)
                    d1_extra["stage2_services_started"] = False
        err_code = (
            EXIT_ROLLBACK
            if (db_restore_failed_err or stage2_restart_failed_err)
            else (exc.code if isinstance(exc, InstallerError) else EXIT_ERROR)
        )
        err_extra = (
            exc.extra
            if isinstance(exc, InstallerError)
            else {"original_error_type": type(exc).__name__}
        )
        raise InstallerError(
            err_code,
            str(exc),
            extra={
                **err_extra,
                "release_id": release_id,
                "rolled_back": rolled_back,
                **({"rollback": rollback_info_err} if rollback_info_err is not None else {}),
                **d1_extra,
                **({"rollback_error": rollback_error} if rollback_error else {}),
                **({"pruned_backups": pruned_backups} if is_stage2 else {}),
                **({"warnings": warnings} if warnings else {}),
                "actions": actions,
            },
        ) from exc

    live_before_states: dict[str, Any] = {}
    attempted, failure = _restart_recorders_rolling(
        root,
        env,
        active_units,
        release_id,
        check_timeout_s=check_timeout_s,
        dry_run=False,
        actions=actions,
        before_states_out=live_before_states,
    )
    if failure is not None:
        if nh_marker_created_for_move:
            with contextlib.suppress(InstallerError, OSError):
                set_network_helper(
                    root / "etc" / "silvasonic",
                    enabled=False,
                    dry_run=False,
                    actions=actions,
                )
        failed_unit, failed_check, failed_state = failure
        rolled_back = False
        rollback_info: dict[str, Any] | None = None
        rollback_err_parts: list[str] = []
        if current_before is not None and current_before != release_id:
            try:
                rollback_info = _execute_rollback(
                    root,
                    env,
                    owner,
                    target_units=attempted,
                    check_timeout_s=check_timeout_s,
                    dry_run=False,
                    actions=actions,
                    restore_previous_on_failure=True,
                    previous_before=previous_before,
                    migration_record=migration_record,
                    automatic=True,
                    recorder_before_states=live_before_states,
                )
                rolled_back = True
            except Exception as rb_exc:
                if (
                    not is_stage2
                    and isinstance(rb_exc, InstallerError)
                    and rb_exc.code == EXIT_ERROR
                ):
                    # F2: preserve base Stage 1 exit code 1 when rollback's own check fails.
                    raise
                rolled_back = _read_symlink_release(root, _CURRENT_REL) == current_before
                rollback_err_parts.append(str(rb_exc))
            if rollback_info is not None:
                if "rollback_failed_unit" in rollback_info:
                    rollback_err_parts.append(
                        f"rollback verification failed for "
                        f"{rollback_info['rollback_failed_unit']}: "
                        f"{rollback_info['rollback_failed_check']}"
                    )
                if rollback_info.get("stage2_restart_error"):
                    rollback_err_parts.append(
                        f"Stage 2 restart failed: {rollback_info['stage2_restart_error']}"
                    )
        raise InstallerError(
            EXIT_ROLLBACK,
            f"recorder check failed for {failed_unit}: {failed_check}",
            extra={
                "release_id": release_id,
                "failed_unit": failed_unit,
                "failed_check": failed_check,
                **({"failed_recorder_state": failed_state} if failed_state is not None else {}),
                "rolled_back": rolled_back,
                "rollback": rollback_info,
                **(
                    {
                        k: rollback_info[k]
                        for k in (
                            "database_restored",
                            "database_rollback_error",
                            "database_hold",
                            "stage2_services_started",
                            "backup_timestamp",
                        )
                        if k in rollback_info
                    }
                    if rollback_info is not None
                    else {}
                ),
                **({"rollback_error": "; ".join(rollback_err_parts)} if rollback_err_parts else {}),
                **({"pruned_backups": pruned_backups} if is_stage2 else {}),
                **({"warnings": warnings} if warnings else {}),
                "actions": actions,
            },
        )

    _clear_switch_record(root)
    pruned_set_aside_live: list[str] = []
    nh_link_migrated_live = False
    if is_stage2:
        if target_uses_nh_marker:
            nh_link_migrated_live = _remove_legacy_network_helper_link(
                root, dry_run=False, actions=actions
            )
        db_path_live = under_root(root, env.data_root) / "database" / "silvasonic.db"
        pruned_set_aside_live = _run_set_aside_prune(
            release_dir,
            release_id,
            env,
            db_path_live,
            owner,
            actions=actions,
            warnings=warnings,
        )

    final_res: dict[str, Any] = {
        "ok": True,
        "command": "install",
        "dry_run": False,
        "release_id": release_id,
        "previous_release": current_before,
        "version_output": version_output,
        "changed": True,
        "already_current": False,
        "restarted_units": attempted,
        "actions": actions,
    }
    if is_stage2:
        final_res["stage"] = 2
        final_res["models"] = models_summary
        final_res["pruned_backups"] = pruned_backups
        if pruned_set_aside_live:
            final_res["pruned_set_aside"] = pruned_set_aside_live
        if nh_link_migrated_live:
            final_res["network_helper_link_migrated"] = True
        final_res["skip_models"] = skip_models
        if started_stage2_live:
            final_res["started_stage2_units"] = started_stage2_live
        if warnings:
            final_res["warnings"] = warnings
        if "encryption_key_path" in apply_changes_live:
            final_res["encryption_key_path"] = apply_changes_live["encryption_key_path"]
    return final_res


def cmd_rollback(args: argparse.Namespace) -> dict[str, Any]:
    """Roll ``current`` back to ``previous``, reapply host files, and restart Recorders."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    restore_db: bool = bool(getattr(args, "restore_database", False))
    keep_db: bool = bool(getattr(args, "keep_database", False))
    db_mode = "restore" if restore_db else ("keep" if keep_db else "auto")
    completed_steps: list[str] | None = getattr(args, "_completed_steps", None)

    # Pre-lock D5 check when lock file is absent so a refusal writes zero bytes (even no lock).
    lock_path = root / _LOCK_REL
    if not dry_run and not lock_path.exists() and not lock_path.is_symlink():
        env_pre = read_station_env(root)
        owner_pre = resolve_data_root_owner(root, env_pre.data_root)
        _read_managed_host_state_raw(root)
        prev_pre_id = _read_symlink_release(root, _PREVIOUS_REL)
        if prev_pre_id is not None:
            prev_pre_dir = root / _RELEASES_REL / prev_pre_id
            if prev_pre_dir.is_dir() and is_stage2_release_dir(prev_pre_dir):
                _check_caddy_version(
                    root, _resolve_caddy_binary_path_from_release(prev_pre_dir, root=root)
                )
        _preflight_explicit_rollback_db_choice(
            root, env_pre, owner_pre, db_mode=db_mode, dry_run=False
        )

    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_install_lock(root)
    )
    with lock_cm:
        env = read_station_env(root)
        owner = resolve_data_root_owner(root, env.data_root)
        restore_plan = _preflight_explicit_rollback_db_choice(
            root, env, owner, db_mode=db_mode, dry_run=dry_run
        )
        actions: list[str] = completed_steps if completed_steps is not None else []
        if restore_plan is not None and restore_plan.get("will_restore") is True:
            hold_prefix = (
                "Clearing hold on migration journal entry; "
                if restore_plan.get("will_clear_hold")
                else ""
            )
            notice = (
                f"{hold_prefix}Database will be restored from pre-migration backup "
                f"{restore_plan.get('backup_path') or 'unknown'} "
                f"(time: {restore_plan.get('backup_timestamp') or 'unknown'}). "
                f"{restore_plan['loss_summary']}"
            )
            print(notice, file=sys.stderr, flush=True)
            actions.append(notice)
        info = _execute_rollback(
            root,
            env,
            owner,
            target_units=None,
            check_timeout_s=args.check_timeout,
            dry_run=dry_run,
            actions=actions,
            automatic=False,
            db_mode=db_mode,
        )
        plan_extra: dict[str, Any] = (
            {"database_restore_plan": restore_plan} if restore_plan is not None else {}
        )
        if (
            info.get("database_restored") is False
            and info.get("database_rollback_error") is not None
        ):
            rb_extra: dict[str, Any] = {
                "rolled_back": True,
                **plan_extra,
                **info,
                "actions": actions,
            }
            if "rollback_failed_unit" in info:
                rb_extra["failed_unit"] = info["rollback_failed_unit"]
                rb_extra["failed_check"] = info["rollback_failed_check"]
            raise InstallerError(
                EXIT_ROLLBACK,
                f"code rolled back to {info['current']}, but database restore failed: "
                f"{info.get('database_rollback_error')}",
                extra=rb_extra,
            )
        if "rollback_failed_unit" in info:
            rb_rec_extra: dict[str, Any] = {
                "rolled_back": True,
                "failed_unit": info["rollback_failed_unit"],
                "failed_check": info["rollback_failed_check"],
                **plan_extra,
                **info,
                "actions": actions,
            }
            if info.get("stage2_restart_error"):
                rb_rec_extra["rollback_error"] = info["stage2_restart_error"]
            raise InstallerError(
                EXIT_ROLLBACK,
                f"rollback verification failed for {info['rollback_failed_unit']}: "
                f"{info['rollback_failed_check']}",
                extra=rb_rec_extra,
            )
        if info.get("stage2_restart_error"):
            rb_s2_extra: dict[str, Any] = {
                "rolled_back": True,
                "rollback_error": info["stage2_restart_error"],
                **plan_extra,
                **info,
                "actions": actions,
            }
            if info.get("stage2_restart_failed_unit"):
                rb_s2_extra["failed_unit"] = info["stage2_restart_failed_unit"]
            raise InstallerError(
                EXIT_ROLLBACK,
                f"code rolled back to {info['current']}, but Stage 2 service restart failed: "
                f"{info['stage2_restart_error']}",
                extra=rb_s2_extra,
            )
        return {
            "ok": True,
            "command": "rollback",
            "dry_run": dry_run,
            **plan_extra,
            **info,
            "actions": actions,
        }


def cmd_uninstall(args: argparse.Namespace) -> dict[str, Any]:
    """Stop/disable manifest units and remove host files; keep releases, data, foreign units."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    completed_steps: list[str] | None = getattr(args, "_completed_steps", None)
    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_install_lock(root)
    )
    with lock_cm:
        actions: list[str] = completed_steps if completed_steps is not None else []
        managed, _, _, preserved = _load_managed_host_state(root)
        managed_set = set(managed)

        # Query active Recorders BEFORE stopping/removing anything so systemctl list-units
        # errors abort cleanly with zero host changes (O-8).
        active_units = _list_recorder_units(states="active,activating,reloading")

        stopped_units: list[str] = []
        active_preserved_units: list[str] = []
        if "etc/systemd/system/silvasonic.target" in managed_set:
            active_preserved_units = _active_preserved_systemd_units(preserved, managed_set)
            actions.append("run systemctl stop silvasonic.target")
            if not dry_run:
                _run_tool(["systemctl", "stop", "silvasonic.target"], check=False)
            stopped_units.append("silvasonic.target")

        for unit in active_units:
            actions.append(f"run systemctl stop {unit}")
            if not dry_run:
                _run_tool(["systemctl", "stop", unit], check=False)
            stopped_units.append(unit)

        unit_names = [
            Path(rel).name
            for rel in sorted(managed_set)
            if _is_top_level_systemd_unit(rel) and rel not in preserved
        ]
        for unit_name in unit_names:
            actions.append(f"run systemctl disable {unit_name}")
            if not dry_run:
                _run_tool(["systemctl", "disable", unit_name], check=False)

        removed: list[str] = []
        restored: list[str] = []
        journald_removed = False
        caddy_touched = False
        _clear_worker_runtime_memory_properties(root, dry_run=dry_run, actions=actions)
        for rel in sorted(managed_set | set(preserved)):
            if _is_caddy_host_rel(rel):
                caddy_touched = True
            if _is_legacy_ram_dropin_rel(rel):
                if rel in preserved:
                    _unlink_preserved_backup(root, preserved[rel], dry_run=dry_run)
                target = root / rel
                if target.exists() or target.is_symlink():
                    actions.append(f"remove {target}")
                    removed.append(rel)
                    if not dry_run:
                        target.unlink()
                continue
            if rel in preserved and _restore_preserved_host_file(
                root, rel, preserved[rel], dry_run=dry_run, actions=actions
            ):
                restored.append(rel)
                if _is_journald_host_rel(rel):
                    journald_removed = True
                continue
            if rel not in managed_set:
                continue
            target = root / rel
            if target.exists() or target.is_symlink():
                actions.append(f"remove {target}")
                removed.append(rel)
                if _is_journald_host_rel(rel):
                    journald_removed = True
                if not dry_run:
                    target.unlink()
        _cleanup_empty_preserved_dir(root, dry_run=dry_run, legacy=False)
        _cleanup_empty_preserved_dir(root, dry_run=dry_run, legacy=True)

        restored_dropin_dirs = _managed_dropin_dirs(set(restored))
        for rel_dir in sorted(
            _managed_dropin_dirs(managed_set | set(_LEGACY_RAM_DROPIN_RELS)) | {_DROPIN_DIR_REL}
        ):
            if rel_dir in restored_dropin_dirs:
                continue
            dropin_dir = root / rel_dir
            if dropin_dir.is_dir() and not dropin_dir.is_symlink():
                try:
                    # Only remove directory if empty (never disturb foreign drop-ins such as
                    # caddy.service.d/99-local-admin.conf!).
                    if dry_run:
                        remaining_after = [
                            child
                            for child in dropin_dir.iterdir()
                            if f"{rel_dir}/{child.name}" not in managed_set
                            or f"{rel_dir}/{child.name}" in preserved
                        ]
                        if not remaining_after:
                            actions.append(f"rmdir {dropin_dir}")
                    elif not any(dropin_dir.iterdir()):
                        actions.append(f"rmdir {dropin_dir}")
                        dropin_dir.rmdir()
                except OSError as _exc:
                    pass

        for state_rel in (
            _MANAGED_STATE_REL,
            _SWITCH_RECORD_REL,
            _LEGACY_MANAGED_STATE_REL,
            _LEGACY_LAST_MIGRATION_REL,
        ):
            state_path = root / state_rel
            if state_path.exists() or state_path.is_symlink():
                actions.append(f"remove {state_path}")
                if not dry_run:
                    state_path.unlink()
                    _fsync_dir(state_path.parent)
        _cleanup_empty_install_state_dir(root, dry_run=dry_run)

        cur_id_un = _read_symlink_release(root, _CURRENT_REL)
        cur_is_stage2_un = cur_id_un is not None and is_stage2_release_dir(
            root / _RELEASES_REL / cur_id_un
        )
        if cur_is_stage2_un or "etc/systemd/system/silvasonic.target" in managed_set:
            for link_rel in (_CURRENT_REL, _PREVIOUS_REL):
                link_path = root / link_rel
                if link_path.exists() or link_path.is_symlink():
                    actions.append(f"remove {link_path}")
                    if not dry_run:
                        link_path.unlink()

        if removed or restored or stopped_units:
            actions.append("run systemctl daemon-reload")
            actions.append("run udevadm control --reload")
            if journald_removed:
                actions.append("run systemctl restart systemd-journald")
            if not dry_run:
                _run_tool(["systemctl", "daemon-reload"], check=False)
                _run_tool(["udevadm", "control", "--reload"], check=False)
                if journald_removed:
                    _run_tool(["systemctl", "restart", "systemd-journald"], check=False)

        _reconcile_caddy_after_removal(
            caddy_touched=caddy_touched,
            caddyfile_restored="etc/caddy/Caddyfile" in restored,
            dry_run=dry_run,
            actions=actions,
        )
        if active_preserved_units:
            _restart_restored_preserved_units(
                active_preserved_units,
                set(restored),
                dry_run=dry_run,
                actions=actions,
            )

        un_res: dict[str, Any] = {
            "ok": True,
            "command": "uninstall",
            "dry_run": dry_run,
            "stopped_units": stopped_units,
            "removed_host_files": removed,
            "releases_kept": True,
            "data_kept": True,
            "actions": actions,
        }
        if restored:
            un_res["restored_host_files"] = restored
        return un_res


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    """Report installed releases, ``current`` symlink, and active Recorders with their release."""
    root: Path = args.root
    releases_root = root / _RELEASES_REL
    installed: list[str] = []
    if releases_root.is_dir():
        installed = sorted(
            p.name for p in releases_root.iterdir() if p.is_dir() and not p.name.startswith(".")
        )
    current = _read_symlink_release(root, _CURRENT_REL)
    previous = _read_symlink_release(root, _PREVIOUS_REL)

    runtime_path: str | None = None
    try:
        runtime_path = read_station_env(root).runtime_path
    except InstallerError:
        runtime_path = None

    recorders: list[dict[str, Any]] = []
    for unit in _list_active_recorder_units():
        pid = _unit_main_pid(unit)
        exe = _read_proc_exe(root, pid)
        status_version: str | None = None
        status_state: str | None = None
        status_error: str | None = None
        if runtime_path is not None:
            inst_id = _instance_from_unit(unit)
            status_file = under_root(root, runtime_path) / inst_id / "status.json"
            doc, _, err = read_and_validate_status(status_file, expected_instance_id=inst_id)
            if doc is not None:
                raw_ver = doc.get("version")
                status_version = raw_ver if isinstance(raw_ver, str) else None
                rec = doc.get("recorder")
                if isinstance(rec, dict):
                    raw_state = rec.get("state")
                    status_state = raw_state if isinstance(raw_state, str) else None
            elif err is not None:
                status_error = err
        recorders.append(
            {
                "unit": unit,
                "main_pid": pid,
                "exe": exe,
                "release": _release_from_exe(root, exe),
                "status_version": status_version,
                "state": status_state,
                "status_error": status_error,
            }
        )

    return {
        "ok": True,
        "command": "status",
        "installed_releases": installed,
        "current": current,
        "previous": previous,
        "active_recorders": recorders,
    }


def cmd_prune(args: argparse.Namespace) -> dict[str, Any]:
    """Remove older releases while never removing ``current`` or ``previous``."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    keep: int = args.keep
    if keep < 1:
        raise InstallerError(EXIT_USAGE, "--keep must be >= 1")

    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_install_lock(root)
    )
    with lock_cm:
        releases_root = root / _RELEASES_REL
        protected = {
            rid
            for rid in (
                _read_symlink_release(root, _CURRENT_REL),
                _read_symlink_release(root, _PREVIOUS_REL),
            )
            if rid is not None
        }
        actions: list[str] = []
        if not releases_root.is_dir():
            return {
                "ok": True,
                "command": "prune",
                "dry_run": dry_run,
                "removed": [],
                "kept": [],
                "actions": actions,
            }

        candidates: list[tuple[float, str, Path]] = []
        for entry in releases_root.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            candidates.append((entry.stat().st_mtime, entry.name, entry))
        # Newest first
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

        kept_by_count = {name for _, name, _ in candidates[:keep]}
        keep_set = kept_by_count | protected

        removed: list[str] = []
        kept: list[str] = []
        for _, name, path in candidates:
            if name in keep_set:
                kept.append(name)
            else:
                actions.append(f"rmtree {path}")
                removed.append(name)
                if not dry_run:
                    shutil.rmtree(path)

        return {
            "ok": True,
            "command": "prune",
            "dry_run": dry_run,
            "kept": sorted(kept),
            "removed": sorted(removed),
            "protected": sorted(protected),
            "actions": actions,
        }


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose CLI usage errors flow through the JSON error boundary (L2)."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise InstallerError(EXIT_USAGE, message)


class _TrackRootAction(argparse.Action):
    """Store ``--root`` as a Path and record that ``--root`` was explicitly passed."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        _ = parser, option_string
        setattr(namespace, self.dest, Path(values))
        namespace._root_explicit = True


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for ``deploy/native/install.py``."""
    parser = _JsonArgumentParser(
        prog="install.py",
        description="Manage Silvasonic native releases under /opt/silvasonic/releases/.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--root",
        action=_TrackRootAction,
        default=Path("/"),
        help="Root filesystem prefix for all operations (default: /).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned actions without modifying any file or service.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_env = sub.add_parser(
        "init-env",
        help="Write /etc/silvasonic/station.env if absent (never overwrites).",
    )
    p_env.add_argument("--data-root", required=True, help="Station data root directory.")
    p_env.add_argument(
        "--runtime-path",
        default="/run/silvasonic",
        help="Station runtime status directory (default: /run/silvasonic).",
    )
    p_env.set_defaults(func=cmd_init_env)

    p_id = sub.add_parser(
        "init-identity",
        help="Write station-id and credentials/encryption-key (never overwrites existing values).",
    )
    p_id.add_argument(
        "--identity-dir",
        type=Path,
        default=None,
        help="Target identity directory directly (e.g. <data>/identity on an offline medium).",
    )
    p_id.add_argument(
        "--station-id",
        default=None,
        help="Explicit station UUID to write when none exists yet (refuses changing existing).",
    )
    p_id.add_argument(
        "--database",
        type=Path,
        default=None,
        help="Optional station SQLite database path from which to adopt an existing station UUID.",
    )
    p_id.add_argument(
        "--allow-unprivileged",
        action="store_true",
        help="Allow non-root runs without setting root:root file ownership (for test trees only).",
    )
    p_id.set_defaults(func=cmd_init_identity)

    p_gw = sub.add_parser(
        "set-gateway-login",
        help="Write gateway.env with a bcrypt hash from stdin or interactive prompt.",
    )
    p_gw.add_argument(
        "--identity-dir",
        type=Path,
        default=None,
        help="Target identity directory directly (e.g. <data>/identity on an offline medium).",
    )
    p_gw.add_argument(
        "--user",
        default=None,
        help=(
            "Gateway Basic-Auth username (preserves existing SILVASONIC_GATEWAY_USER on "
            f"rotation; defaults to {_DEFAULT_GATEWAY_USER} on first write)."
        ),
    )
    p_gw.add_argument(
        "--address",
        default=None,
        help="Optional Caddy listen address written as SILVASONIC_GATEWAY_ADDRESS (e.g. :80).",
    )
    p_gw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the Gateway password from standard input (one line).",
    )
    p_gw.add_argument(
        "--allow-unprivileged",
        action="store_true",
        help="Allow non-root runs without setting root:root file ownership (for test trees only).",
    )
    p_gw.set_defaults(func=cmd_set_gateway_login)

    p_fl = sub.add_parser(
        "set-fleet",
        help="Configure or disable fleet status reporting (fleet.env + credentials/fleet-token).",
    )
    p_fl.add_argument(
        "--identity-dir",
        type=Path,
        default=None,
        help="Target identity directory directly (e.g. <data>/identity on an offline medium).",
    )
    p_fl.add_argument(
        "--url",
        default=None,
        help="Fleet server URL (https://..., or local http://... with --allow-http).",
    )
    p_fl.add_argument(
        "--report-interval",
        type=float,
        default=None,
        help="Optional reporting interval in seconds (>= 60).",
    )
    p_fl.add_argument(
        "--allow-http",
        action="store_true",
        help="Allow plain http:// for a fleet server on loopback/LAN.",
    )
    p_fl.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read the sft_... fleet station token from standard input (one line).",
    )
    p_fl.add_argument(
        "--disable",
        action="store_true",
        help="Remove fleet.env and credentials/fleet-token to disable fleet reporting.",
    )
    p_fl.add_argument(
        "--allow-unprivileged",
        action="store_true",
        help="Allow non-root runs without setting root:450 file ownership (for test trees only).",
    )
    p_fl.set_defaults(func=cmd_set_fleet)

    p_nh = sub.add_parser(
        "set-network-helper",
        help="Enable or disable the network helper opt-in marker (network-helper.enabled).",
    )
    p_nh.add_argument(
        "state",
        choices=("on", "off"),
        help="Turn the network helper opt-in marker on or off.",
    )
    p_nh.add_argument(
        "--identity-dir",
        type=Path,
        default=None,
        help="Target identity directory directly (e.g. <data>/identity on an offline medium).",
    )
    p_nh.add_argument(
        "--allow-unprivileged",
        action="store_true",
        help="Allow non-root runs without setting root:root file ownership (for test trees only).",
    )
    p_nh.set_defaults(func=cmd_set_network_helper)

    p_inst = sub.add_parser(
        "install",
        help="Verify, unpack, activate, and roll out a release tarball.",
    )
    p_inst.add_argument(
        "tarball", type=Path, help="Path to silvasonic-<ver>+<sha>-linux-<arch>.tar.zst."
    )
    p_inst.add_argument(
        "--check-timeout",
        type=float,
        default=DEFAULT_CHECK_TIMEOUT_S,
        help=f"Seconds to wait per restarted Recorder check (default: {DEFAULT_CHECK_TIMEOUT_S}).",
    )
    p_inst.add_argument(
        "--models-cache",
        type=Path,
        default=None,
        help="Local cache directory for Stage 2 ML model files and archives.",
    )
    p_inst.add_argument(
        "--skip-models",
        action="store_true",
        help="Skip Stage 2 ML model verification/fetching (for offline testing).",
    )
    p_inst.add_argument(
        "--offline-models",
        action="store_true",
        help=(
            "Stage 2: require every manifest ML model asset to be verified locally "
            "(<data_root>/models or --models-cache); fail instead of downloading."
        ),
    )
    p_inst.add_argument(
        "--no-start-target",
        action="store_true",
        help=(
            "Stage 2: return right after applying host files and reloads without "
            "starting/restarting silvasonic-database-recover, silvasonic-database-migrate, "
            "silvasonic.target, caddy.service, or active Recorders."
        ),
    )
    p_inst.add_argument(
        "--containers-stopped",
        action="store_true",
        help=(
            "Attest that legacy Podman station containers (API/Controller) have been "
            "stopped before transitioning a station to Stage 2."
        ),
    )
    p_inst.set_defaults(func=cmd_install)

    p_rb = sub.add_parser(
        "rollback",
        help="Switch current back to the previous release and reapply host files.",
    )
    p_rb.add_argument(
        "--check-timeout",
        type=float,
        default=DEFAULT_CHECK_TIMEOUT_S,
        help=f"Seconds to wait per restarted Recorder check (default: {DEFAULT_CHECK_TIMEOUT_S}).",
    )
    rb_db_group = p_rb.add_mutually_exclusive_group()
    rb_db_group.add_argument(
        "--restore-database",
        action="store_true",
        help=(
            "Explicitly set aside the live database and restore the recorded pre-migration "
            "backup when rolling back to a Stage 2 release with an older schema (D5)."
        ),
    )
    rb_db_group.add_argument(
        "--keep-database",
        action="store_true",
        help=(
            "Roll back code and Recorders only while keeping the live database untouched "
            "and leaving target Stage 2 services stopped (D5)."
        ),
    )
    p_rb.set_defaults(func=cmd_rollback)

    p_un = sub.add_parser(
        "uninstall",
        help="Stop/disable units and remove host files outside /opt; keep releases and data.",
    )
    p_un.set_defaults(func=cmd_uninstall)

    p_st = sub.add_parser(
        "status",
        help="Show installed releases, current target, and active Recorder units.",
    )
    p_st.set_defaults(func=cmd_status)

    p_pr = sub.add_parser(
        "prune",
        help="Remove older releases while never removing current or previous.",
    )
    p_pr.add_argument("--keep", type=int, required=True, help="Number of newest releases to keep.")
    p_pr.set_defaults(func=cmd_prune)

    return parser


#: Single source of truth for the native scripts an operator must stage together
#: in a root-owned ``0700`` directory before running ``install.py`` or
#: ``migrate_station.py`` as ``root``.
OPERATOR_STAGED_FILES: tuple[str, ...] = (
    "install.py",
    "migrate_station.py",
    "recorder_check.py",
)

_STAGE_FILES_CLI = " ".join(OPERATOR_STAGED_FILES)
_STAGE_HINT = (
    f"stage {_STAGE_FILES_CLI} in a root-owned directory first: "
    "sudo install -d -m 0700 /root/silvasonic-release && "
    f"sudo install -m 0644 {_STAGE_FILES_CLI} /root/silvasonic-release/ && "
    "sudo python3 -I /root/silvasonic-release/install.py ..."
)


def _ancestor_dirs(path: Path) -> list[Path]:
    """Return every ancestor directory along both the lexical and resolved path up to ``/``."""
    seen: set[str] = set()
    dirs: list[Path] = []
    for base in (path.absolute(), path.resolve()):
        for ancestor in base.parents:
            norm = os.path.normpath(os.fspath(ancestor))
            if norm not in seen:
                seen.add(norm)
                dirs.append(ancestor)
    return dirs


def _verify_root_only_writable(path: Path, *, label: str) -> None:
    """When running as root, refuse if ``path`` or any ancestor dir is writable by non-root."""
    if os.geteuid() != 0:
        return
    try:
        lst = os.lstat(path)
    except OSError as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot inspect {label} ({path}) when running as root: {exc}; {_STAGE_HINT}",
        ) from exc
    if stat.S_ISLNK(lst.st_mode) and lst.st_uid != 0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"refusing non-root symlink for {label} ({path}, uid={lst.st_uid}); {_STAGE_HINT}",
        )
    try:
        st = os.stat(path)
    except OSError as exc:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"cannot inspect {label} ({path}) when running as root: {exc}; {_STAGE_HINT}",
        ) from exc
    if st.st_uid != 0 or (st.st_mode & 0o022) != 0:
        raise InstallerError(
            EXIT_PRECONDITION,
            f"refusing {label} ({path}) writable by non-root "
            f"(uid={st.st_uid}, mode={oct(st.st_mode & 0o7777)}); {_STAGE_HINT}",
        )
    for directory in _ancestor_dirs(path):
        try:
            dir_lst = os.lstat(directory)
            dir_st = os.stat(directory)
        except OSError as exc:
            raise InstallerError(
                EXIT_PRECONDITION,
                f"cannot inspect directory for {label} ({directory}): {exc}; {_STAGE_HINT}",
            ) from exc
        if stat.S_ISLNK(dir_lst.st_mode) and dir_lst.st_uid != 0:
            raise InstallerError(
                EXIT_PRECONDITION,
                f"refusing non-root symlink directory {directory} for {label} "
                f"(uid={dir_lst.st_uid}); {_STAGE_HINT}",
            )
        if dir_st.st_uid != 0 or (dir_st.st_mode & 0o022) != 0:
            raise InstallerError(
                EXIT_PRECONDITION,
                f"refusing {label} in directory {directory} writable by non-root "
                f"(uid={dir_st.st_uid}, mode={oct(dir_st.st_mode & 0o7777)}); {_STAGE_HINT}",
            )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint wrapped in one outermost JSON exception boundary (S11-2, B5)."""
    completed_steps: list[str] = []
    args: argparse.Namespace | None = None
    root: Path | None = None
    identity_dir: Path | None = None
    try:
        try:
            parser = build_parser()
            args = parser.parse_args(argv)
            raw_root = getattr(args, "root", None)
            root = raw_root if isinstance(raw_root, Path) else None
            raw_id_dir = getattr(args, "identity_dir", None)
            identity_dir = raw_id_dir if isinstance(raw_id_dir, Path) else None
            args._completed_steps = completed_steps
            is_offline_identity_cmd = getattr(args, "command", None) in _IDENTITY_COMMANDS and (
                identity_dir is not None or (root is not None and root != Path("/"))
            )
            if not is_offline_identity_cmd:
                _verify_root_only_writable(Path(__file__), label="install.py")
            result = args.func(args)
            redacted = (
                _redact_json(result, root=root, identity_dir=identity_dir)
                if identity_dir is not None
                else _redact_json(result, root=root)
            )
            rendered = json.dumps(redacted, indent=2)
        except InstallerError as exc:
            payload: dict[str, Any] = {
                "ok": False,
                "command": getattr(args, "command", None),
                "exit_code": exc.code,
                "error_type": type(exc).__name__,
                "error": str(exc),
                **exc.extra,
            }
            if "completed_steps" not in payload and completed_steps:
                payload["completed_steps"] = list(completed_steps)
            redacted_err = (
                _redact_json(payload, root=root, identity_dir=identity_dir)
                if identity_dir is not None
                else _redact_json(payload, root=root)
            )
            rendered_err = json.dumps(redacted_err, indent=2)
            print(rendered_err)
            return exc.code
        print(rendered)
        return EXIT_OK
    except Exception as exc:
        safe_msg = (
            _redact_secrets(str(exc), root=root, identity_dir=identity_dir)
            if identity_dir is not None
            else _redact_secrets(str(exc), root=root)
        )
        safe_tb = (
            _redact_secrets(traceback.format_exc(), root=root, identity_dir=identity_dir)
            if identity_dir is not None
            else _redact_secrets(traceback.format_exc(), root=root)
        )
        with contextlib.suppress(OSError):
            sys.stderr.write(f"{type(exc).__name__}: {safe_msg}\n")
        cmd_raw = getattr(args, "command", None)
        cmd_str = cmd_raw if isinstance(cmd_raw, str) else None
        err_payload: dict[str, Any] = {
            "ok": False,
            "command": cmd_str,
            "exit_code": EXIT_ERROR,
            "error_type": type(exc).__name__,
            "error": safe_msg,
            "completed_steps": [
                (
                    _redact_secrets(str(step), root=root, identity_dir=identity_dir)
                    if identity_dir is not None
                    else _redact_secrets(str(step), root=root)
                )
                for step in completed_steps
            ],
            "traceback": safe_tb,
        }
        try:
            redacted_unhandled = (
                _redact_json(err_payload, root=root, identity_dir=identity_dir)
                if identity_dir is not None
                else _redact_json(err_payload, root=root)
            )
            rendered_unhandled = json.dumps(redacted_unhandled, indent=2)
        except Exception:
            rendered_unhandled = json.dumps(err_payload, indent=2, default=str)
        with contextlib.suppress(OSError):
            print(rendered_unhandled)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
