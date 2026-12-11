#!/usr/bin/env python3
"""Install, roll back, inspect, uninstall, and prune Silvasonic native releases.

Runs as ``root`` on a Silvasonic station with the system Python (3.11+,
standard library only).  Every filesystem path is scoped under ``--root``
(default ``/``) and external tools (``systemctl``, ``udevadm``,
``systemd-tmpfiles``, ``runuser``) are resolved on ``PATH``.

Exit codes (also shown in ``--help``):
    0  Success.
    1  Operational or runtime failure.
    2  CLI usage error.
    3  Precondition error (missing or root-owned data root, missing station.env,
       or no previous release to roll back to).
    4  Verification error (corrupted tarball, manifest/checksum mismatch, wrong
       architecture, or binary ``--version`` failure / mismatch).
    5  Rolling Recorder restart check failed (automatic rollback executed when a
       previous release existed).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import errno
import fcntl
import grp
import hashlib
import importlib
import io
import json
import math
import os
import platform
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 3
EXIT_VERIFICATION = 4
EXIT_ROLLBACK = 5

#: Default seconds to wait after restarting one Recorder unit for its status,
#: release version, and ``/proc/<MainPID>/exe`` to match the target release.
DEFAULT_CHECK_TIMEOUT_S = 30.0

#: Poll interval while verifying a restarted Recorder unit.
_CHECK_POLL_S = 0.1

_MAX_CONTRACT_VERSION = 1
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
_CONTRACT_SEMVER_RE = re.compile(
    r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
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
_MANAGED_STATE_REL = "opt/silvasonic/managed-host-files.json"
_STATION_ENV_REL = "etc/silvasonic/station.env"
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

_HELP_EPILOG = """exit codes:
  0  success
  1  operational or runtime failure
  2  CLI usage error
  3  precondition error (missing/root-owned data root, missing station.env, no previous release)
  4  verification error (corrupt tarball, manifest mismatch, arch mismatch, binary --version failed)
  5  rolling Recorder restart check failed (rolled back if a previous release exists)
"""


class InstallerError(RuntimeError):
    """Structured installer error carrying a documented process exit code."""

    def __init__(self, code: int, message: str, extra: dict[str, Any] | None = None) -> None:
        """Create an installer error with process exit code and optional JSON fields."""
        super().__init__(message)
        self.code = code
        self.extra: dict[str, Any] = extra or {}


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
    """Read and validate ``<root>/etc/silvasonic/station.env``."""
    env_path = root / _STATION_ENV_REL
    if not env_path.is_file():
        raise InstallerError(
            EXIT_PRECONDITION,
            f"missing station environment file {env_path}; run 'init-env' first",
        )
    parsed: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise InstallerError(EXIT_PRECONDITION, f"malformed line in {env_path}: {raw_line!r}")
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()

    expected_keys = {"SILVASONIC_DATA_ROOT", "SILVASONIC_RUNTIME_PATH"}
    if not expected_keys.issubset(parsed):
        missing = sorted(expected_keys - set(parsed))
        raise InstallerError(
            EXIT_PRECONDITION,
            f"{env_path} is missing required key(s): {', '.join(missing)}",
        )
    return StationEnv(
        data_root=_validate_abs_env_path("SILVASONIC_DATA_ROOT", parsed["SILVASONIC_DATA_ROOT"]),
        runtime_path=_validate_abs_env_path(
            "SILVASONIC_RUNTIME_PATH", parsed["SILVASONIC_RUNTIME_PATH"]
        ),
    )


def _is_safe_relpath(rel_path: str) -> bool:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return False
    return all(part not in ("", ".", "..") for part in rel_path.split("/"))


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


def _read_and_verify_tarball(
    tarball_path: Path,
) -> tuple[dict[str, Any], dict[str, bytes], str]:
    """Read ``tarball_path``, verify ``manifest.json`` and every file checksum in memory."""
    if not tarball_path.is_file():
        raise InstallerError(EXIT_VERIFICATION, f"tarball not found: {tarball_path}")
    try:
        raw_bytes = tarball_path.read_bytes()
    except OSError as exc:
        raise InstallerError(EXIT_VERIFICATION, f"cannot read tarball {tarball_path}: {exc}") from (
            exc
        )

    tar_bytes = _decompress_zstd(raw_bytes)
    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            for member in tf.getmembers():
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
                if member.name in files:
                    raise InstallerError(
                        EXIT_VERIFICATION,
                        f"tarball contains duplicate member: {member.name!r}",
                    )
                fh = tf.extractfile(member)
                if fh is None:
                    raise InstallerError(EXIT_VERIFICATION, f"cannot read member {member.name!r}")
                files[member.name] = fh.read()
    except tarfile.TarError as exc:
        raise InstallerError(EXIT_VERIFICATION, f"corrupted tar archive: {exc}") from exc

    if "manifest.json" not in files:
        raise InstallerError(EXIT_VERIFICATION, "manifest.json is missing from tarball")
    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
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
        if rel not in files:
            raise InstallerError(EXIT_VERIFICATION, f"manifest artifact missing in tarball: {rel}")
        data = files[rel]
        if not isinstance(size, int) or isinstance(size, bool) or len(data) != size:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"size mismatch for {rel}: manifest={size}, actual={len(data)}",
            )
        if not isinstance(sha, str) or not _SHA256_RE.match(sha):
            raise InstallerError(EXIT_VERIFICATION, f"invalid sha256 for {rel}: {sha!r}")
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"sha256 mismatch for {rel}: manifest={sha}, actual={actual}",
            )

    extra = sorted(set(files) - listed - {"manifest.json"})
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

    release_id = f"{version}+{commit[:8]}"
    return manifest, files, release_id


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
        data = target.read_bytes()
        if len(data) != entry["size_bytes"]:
            return False
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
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


def _run_tool(
    cmd: list[str],
    *,
    check: bool = True,
    input_text: str | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an external command resolved via ``PATH``."""
    exe = shutil.which(cmd[0])
    if exe is None:
        raise InstallerError(EXIT_ERROR, f"required command not found on PATH: {cmd[0]}")
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [exe, *cmd[1:]],
        input=input_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise InstallerError(EXIT_ERROR, f"command {' '.join(cmd)} failed: {detail}")
    return proc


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
        }
        proc = _run_tool(
            [
                "runuser",
                "-u",
                owner.user,
                "--",
                sys.executable,
                "-I",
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
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        if os.geteuid() == 0 and uid is not None and gid is not None:
            os.chown(tmp, uid, gid)
        os.replace(tmp, dest)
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


def _check_installed_release_conflict(
    root: Path,
    release_id: str,
    manifest: dict[str, Any],
    incoming_manifest_bytes: bytes,
) -> None:
    """Refuse if ``release_id`` is already installed with a different manifest (O-5)."""
    release_dir = root / _RELEASES_REL / release_id
    if not release_dir.exists():
        return
    incoming_sha = hashlib.sha256(incoming_manifest_bytes).hexdigest()
    mf_file = release_dir / "manifest.json"
    if mf_file.is_file():
        try:
            installed_bytes = mf_file.read_bytes()
            installed_sha = hashlib.sha256(installed_bytes).hexdigest()
            installed_doc = json.loads(installed_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"release {release_id} is already installed with an unreadable manifest "
                f"(incoming_manifest_sha256={incoming_sha}): {exc}; refusing to overwrite",
            ) from exc
        if installed_doc != manifest or installed_sha != incoming_sha:
            raise InstallerError(
                EXIT_VERIFICATION,
                f"release {release_id} is already installed with a different manifest "
                f"(installed_manifest_sha256={installed_sha}, "
                f"incoming_manifest_sha256={incoming_sha}); refusing to overwrite",
            )
        return
    cur = _read_symlink_release(root, _CURRENT_REL)
    prev = _read_symlink_release(root, _PREVIOUS_REL)
    if release_id in (cur, prev):
        raise InstallerError(
            EXIT_VERIFICATION,
            f"release {release_id} is referenced by current/previous without a valid manifest "
            f"(incoming_manifest_sha256={incoming_sha}); refusing to replace in place",
        )


def _unpack_release(
    root: Path,
    release_id: str,
    manifest: dict[str, Any],
    files: dict[str, bytes],
) -> Path:
    """Unpack verified release files into ``<root>/opt/silvasonic/releases/<release_id>/``."""
    _check_installed_release_conflict(root, release_id, manifest, files["manifest.json"])
    releases_root = root / _RELEASES_REL
    _ensure_dir_mode(releases_root, mode=0o755, root=root)
    final_dir = releases_root / release_id
    if _release_dir_matches_manifest(final_dir, manifest):
        return final_dir
    cur = _read_symlink_release(root, _CURRENT_REL)
    prev = _read_symlink_release(root, _PREVIOUS_REL)
    if final_dir.exists() and release_id in (cur, prev):
        raise InstallerError(
            EXIT_VERIFICATION,
            f"refusing to replace directory referenced by current/previous in place: {final_dir}",
        )

    exec_paths = {
        entry["path"] for entry in manifest["artifacts"] if bool(entry.get("executable", False))
    }
    stage_dir = releases_root / f".staging-{release_id}-{os.getpid()}"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)

    try:
        stage_dir.mkdir(mode=0o755)
        for rel_path in sorted(files):
            dest = stage_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(files[rel_path])
            mode = 0o755 if rel_path in exec_paths else 0o644
            os.chmod(dest, mode)

        # Ensure root ownership and non-group/world writability on every directory and file.
        is_root = os.geteuid() == 0
        for dirpath, _dirnames, filenames in os.walk(stage_dir):
            dp = Path(dirpath)
            os.chmod(dp, 0o755)
            if is_root:
                os.chown(dp, 0, 0)
            for fname in filenames:
                fp = dp / fname
                cur_mode = fp.stat().st_mode & 0o777
                os.chmod(fp, cur_mode & ~0o022)
                if is_root:
                    os.chown(fp, 0, 0)

        if final_dir.exists():
            backup_old = releases_root / f".replaced-{release_id}-{os.getpid()}"
            if backup_old.exists():
                shutil.rmtree(backup_old)
            os.replace(final_dir, backup_old)
            try:
                os.replace(stage_dir, final_dir)
            except OSError:
                os.replace(backup_old, final_dir)
                raise
            shutil.rmtree(backup_old)
        else:
            os.replace(stage_dir, final_dir)
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir)

    return final_dir


def _verify_unpacked_binary_version(release_dir: Path, release_id: str, owner: OwnerInfo) -> str:
    """Run ``bin/silvasonic-recorder --version`` as ``owner.user`` and require ``release_id``."""
    binary = release_dir / "bin" / "silvasonic-recorder"
    if not binary.is_file():
        raise InstallerError(EXIT_VERIFICATION, f"release binary missing at {binary}")
    proc = _run_tool(["runuser", "-u", owner.user, "--", str(binary), "--version"], check=False)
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


def _protect_home_for_data_root(data_root: str) -> str:
    """Return ``ProtectHome=`` as strict as ``data_root`` allows."""
    for prefix in _HOME_PREFIXES:
        if data_root == prefix or data_root.startswith(prefix + "/"):
            return "read-only"
    return "yes"


def _render_dropin(env: StationEnv, owner: OwnerInfo) -> bytes:
    """Render the Recorder unit drop-in from ``station.env`` and the data root's owner."""
    protect_home = _protect_home_for_data_root(env.data_root)
    recorder_dir = f"{env.data_root.rstrip('/')}/recorder"
    lines = [
        "# Managed by silvasonic deploy/native/install.py — do not edit by hand.",
        "[Service]",
        f"User={owner.user}",
        f"Group={owner.group}",
        f"ProtectHome={protect_home}",
        "ReadWritePaths=",
        f"ReadWritePaths={env.runtime_path} {recorder_dir}",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _render_tmpfiles(raw_text: str, env: StationEnv, owner: OwnerInfo) -> bytes:
    """Substitute the station owner and runtime path into a release's ``tmpfiles.d`` entry."""
    rendered: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            rendered.append(line)
            continue
        parts = line.split()
        if len(parts) >= 5:
            path_col = parts[1]
            if path_col == "/run/silvasonic":
                parts[1] = env.runtime_path
            elif path_col.startswith("/run/silvasonic/"):
                suffix = path_col[len("/run/silvasonic") :]
                parts[1] = f"{env.runtime_path.rstrip('/')}{suffix}"
            if parts[3] == "silvasonic":
                parts[3] = owner.user
            if parts[4] == "silvasonic":
                parts[4] = owner.group
            rendered.append(" ".join(parts))
        else:
            rendered.append(line)
    return ("\n".join(rendered) + "\n").encode("utf-8")


def _desired_host_files_from_mapping(
    files: dict[str, bytes], env: StationEnv, owner: OwnerInfo
) -> dict[str, bytes]:
    """Compute the exact map of relative ``etc/...`` host files from release archive bytes."""
    desired: dict[str, bytes] = {}
    has_recorder_unit = False

    for rel in sorted(files):
        parts = rel.split("/")
        if len(parts) != 4 or parts[0] != "deploy" or parts[1] != "native":
            continue
        subdir, filename = parts[2], parts[3]
        if subdir == "systemd":
            desired[f"etc/systemd/system/{filename}"] = files[rel]
            if filename == "silvasonic-recorder@.service":
                has_recorder_unit = True
        elif subdir == "udev":
            desired[f"etc/udev/rules.d/{filename}"] = files[rel]
        elif subdir == "tmpfiles":
            text = files[rel].decode("utf-8")
            desired[f"etc/tmpfiles.d/{filename}"] = _render_tmpfiles(text, env, owner)

    if has_recorder_unit:
        desired[_DROPIN_FILE_REL] = _render_dropin(env, owner)

    return desired


def _desired_host_files(release_dir: Path, env: StationEnv, owner: OwnerInfo) -> dict[str, bytes]:
    """Compute the exact map of relative ``etc/...`` host files for ``release_dir``."""
    files: dict[str, bytes] = {}
    for subdir in ("systemd", "udev", "tmpfiles"):
        src_dir = release_dir / "deploy" / "native" / subdir
        if src_dir.is_dir():
            for src in sorted(src_dir.iterdir()):
                if src.is_file():
                    files[f"deploy/native/{subdir}/{src.name}"] = src.read_bytes()
    return _desired_host_files_from_mapping(files, env, owner)


def _load_managed_host_state(root: Path) -> tuple[list[str], bool]:
    state_path = root / _MANAGED_STATE_REL
    if not state_path.is_file():
        return [], False
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as _exc:
        return [], False
    if not isinstance(data, dict):
        return [], False
    files = data.get("files", [])
    safe_files = [str(item) for item in files if isinstance(item, str) and _is_safe_relpath(item)]
    return safe_files, bool(data.get("reloads_pending", False))


def _load_managed_host_files(root: Path) -> list[str]:
    files, _ = _load_managed_host_state(root)
    return files


def apply_host_files(
    root: Path,
    env: StationEnv,
    owner: OwnerInfo,
    *,
    dry_run: bool = False,
    actions: list[str] | None = None,
    release_id_override: str | None = None,
    source_files: dict[str, bytes] | None = None,
) -> bool:
    """Apply host files from the release ``current`` points to (P-4).

    Called identically by ``install`` and ``rollback``: copies systemd units,
    slices, udev rules, and tmpfiles entries from ``current`` into ``/etc``,
    removes previously managed host files absent from that release, writes the
    Recorder drop-in and owner-rendered tmpfiles entry, and reloads systemd,
    udev, and ``systemd-tmpfiles --create`` (never ``udevadm trigger``).

    When ``dry_run=True``, ``release_id_override`` / ``source_files`` let
    ``install`` and ``rollback`` preview the exact target release's actions
    without modifying ``current`` or ``/opt``.

    Returns ``True`` if any host file was created, modified, or removed.
    """
    if source_files is not None:
        current_id = release_id_override or _read_symlink_release(root, _CURRENT_REL)
        if current_id is None:
            raise InstallerError(EXIT_PRECONDITION, f"{root / _CURRENT_REL} symlink does not exist")
        desired = _desired_host_files_from_mapping(source_files, env, owner)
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
        desired = _desired_host_files(release_dir, env, owner)
    prev_files, previous_reloads_pending = _load_managed_host_state(root)
    previous_managed = set(prev_files)
    obsolete = sorted(previous_managed - set(desired))

    # Ensure <data_root>/recorder exists as owner (never mkdir/chown by root; refuse symlinks).
    data_root_dir = under_root(root, env.data_root)
    recorder_dir = data_root_dir / "recorder"
    try:
        rec_st: os.stat_result | None = os.lstat(recorder_dir)
    except FileNotFoundError:
        rec_st = None
    if rec_st is not None:
        if stat.S_ISLNK(rec_st.st_mode):
            raise InstallerError(EXIT_ERROR, f"refusing symlink '{recorder_dir}' below data root")
        if not stat.S_ISDIR(rec_st.st_mode):
            raise InstallerError(
                EXIT_ERROR, f"refusing non-directory '{recorder_dir}' below data root"
            )
    else:
        if actions is not None:
            actions.append(f"mkdir {recorder_dir}")
        if not dry_run:
            _ensure_data_root_dir_as_owner(data_root_dir, ["recorder"], owner, mode=0o755)

    files_to_write: list[tuple[Path, bytes]] = []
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
            files_to_write.append((dest, content))

    files_to_remove: list[Path] = []
    for rel_path in obsolete:
        target = root / rel_path
        if target.exists() or target.is_symlink():
            files_to_remove.append(target)

    files_changed = bool(files_to_write or files_to_remove)
    need_reload = files_changed or previous_reloads_pending

    # Record the union of previously managed and desired files (plus reloads_pending) BEFORE
    # the first write so any rollback, retry, or uninstall knows every host file written and
    # re-runs pending systemd/udev/tmpfiles reloads after a partial or reload failure.
    state_path = root / _MANAGED_STATE_REL
    union_managed = sorted(previous_managed | set(desired))
    pre_state_payload = (
        json.dumps(
            {
                "release": current_id,
                "files": union_managed,
                "reloads_pending": need_reload,
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    if not dry_run and (
        need_reload or not state_path.is_file() or state_path.read_bytes() != pre_state_payload
    ):
        _atomic_write_bytes(state_path, pre_state_payload, mode=0o644, uid=0, gid=0, root=root)

    for dest, content in files_to_write:
        if actions is not None:
            actions.append(f"write {dest}")
        if not dry_run:
            _atomic_write_bytes(dest, content, mode=0o644, uid=0, gid=0, root=root)

    for target in files_to_remove:
        if actions is not None:
            actions.append(f"remove {target}")
        if not dry_run:
            target.unlink()

    # Remove empty drop-in directory if no drop-in is shipped.
    dropin_dir = root / _DROPIN_DIR_REL
    if _DROPIN_FILE_REL not in desired and dropin_dir.is_dir():
        try:
            if not any(dropin_dir.iterdir()):
                if actions is not None:
                    actions.append(f"rmdir {dropin_dir}")
                if not dry_run:
                    dropin_dir.rmdir()
        except OSError as _exc:
            pass

    state_payload = (
        json.dumps(
            {
                "release": current_id,
                "files": sorted(desired),
                "reloads_pending": False,
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    tmpfiles_entries = sorted(rel for rel in desired if rel.startswith("etc/tmpfiles.d/"))
    if need_reload:
        if actions is not None:
            actions.append("run systemctl daemon-reload")
            actions.append("run udevadm control --reload")
            for rel in tmpfiles_entries:
                actions.append(f"run systemd-tmpfiles --create {root / rel}")

        if not dry_run:
            _run_tool(["systemctl", "daemon-reload"])
            _run_tool(["udevadm", "control", "--reload"])
            for rel in tmpfiles_entries:
                _run_tool(["systemd-tmpfiles", "--create", str(root / rel)])

    if not state_path.is_file() or state_path.read_bytes() != state_payload:
        if actions is not None:
            actions.append(f"write {state_path}")
        if not dry_run:
            _atomic_write_bytes(state_path, state_payload, mode=0o644, uid=0, gid=0, root=root)

    return need_reload


def _remove_all_managed_host_files(root: Path, *, actions: list[str] | None = None) -> list[str]:
    """Remove every tracked host file outside ``/opt`` (used by fresh-install cleanup)."""
    managed = _load_managed_host_files(root)
    removed: list[str] = []
    for rel in sorted(managed):
        target = root / rel
        if target.exists() or target.is_symlink():
            if actions is not None:
                actions.append(f"remove {target}")
            removed.append(rel)
            with contextlib.suppress(OSError):
                target.unlink()
    dropin_dir = root / _DROPIN_DIR_REL
    if dropin_dir.is_dir():
        with contextlib.suppress(OSError):
            if not any(dropin_dir.iterdir()):
                if actions is not None:
                    actions.append(f"rmdir {dropin_dir}")
                dropin_dir.rmdir()
    state_path = root / _MANAGED_STATE_REL
    if state_path.exists() or state_path.is_symlink():
        if actions is not None:
            actions.append(f"remove {state_path}")
        with contextlib.suppress(OSError):
            state_path.unlink()
    if removed:
        if actions is not None:
            actions.append("run systemctl daemon-reload")
            actions.append("run udevadm control --reload")
        _run_tool(["systemctl", "daemon-reload"], check=False)
        _run_tool(["udevadm", "control", "--reload"], check=False)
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


def _unit_matches_release(root: Path, env: StationEnv, unit: str, release_id: str) -> bool:
    """Return True iff active ``unit`` runs ``release_id`` with a healthy matching status.json."""
    active_proc = _run_tool(["systemctl", "is-active", unit], check=False)
    if active_proc.returncode != 0 or active_proc.stdout.strip() != "active":
        return False
    pid = _unit_main_pid(unit)
    exe = _read_proc_exe(root, pid)
    if not _exe_in_release(root, exe, release_id):
        return False
    instance_id = _instance_from_unit(unit)
    status_path = under_root(root, env.runtime_path) / instance_id / "status.json"
    doc, _st, _err = read_and_validate_status(status_path, expected_instance_id=instance_id)
    if doc is None:
        return False
    if doc.get("version") != release_id:
        return False
    rec = doc.get("recorder")
    return not (isinstance(rec, dict) and rec.get("state") == "stopped")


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


def _verify_restarted_unit(
    root: Path,
    env: StationEnv,
    unit: str,
    release_id: str,
    *,
    before_mtime_ns: int,
    before_wall_s: float,
    timeout_s: float,
) -> tuple[bool, str]:
    """Wait up to ``timeout_s`` for a restarted Recorder unit to prove the target release."""
    instance_id = _instance_from_unit(unit)
    status_path = under_root(root, env.runtime_path) / instance_id / "status.json"
    deadline = time.monotonic() + timeout_s
    last_reason = "status_not_updated"

    while True:
        active_proc = _run_tool(["systemctl", "is-active", unit], check=False)
        if active_proc.returncode != 0 or active_proc.stdout.strip() != "active":
            last_reason = "unit_not_active"
        else:
            pid = _unit_main_pid(unit)
            exe = _read_proc_exe(root, pid)
            if not _exe_in_release(root, exe, release_id):
                last_reason = f"exe_outside_release (pid={pid}, exe={exe!r})"
            else:
                doc, st, err = read_and_validate_status(
                    status_path, expected_instance_id=instance_id
                )
                if doc is None or st is None:
                    last_reason = err or "status_invalid"
                else:
                    ts_val = float(doc["timestamp"])
                    written_after = (
                        st.st_mtime_ns > before_mtime_ns
                        if before_mtime_ns > 0
                        else ts_val >= before_wall_s - 2.0 or st.st_mtime >= before_wall_s - 2.0
                    )
                    if not written_after:
                        last_reason = "status_not_updated_after_restart"
                    elif doc.get("version") != release_id:
                        last_reason = (
                            f"version_mismatch (got={doc.get('version')!r}, "
                            f"expected={release_id!r})"
                        )
                    else:
                        rec = doc.get("recorder")
                        if isinstance(rec, dict) and rec.get("state") == "stopped":
                            last_reason = f"recorder_stopped (reason={rec.get('reason')!r})"
                        else:
                            return True, "ok"

        if time.monotonic() >= deadline:
            return False, last_reason
        time.sleep(_CHECK_POLL_S)


def _restart_recorders_rolling(
    root: Path,
    env: StationEnv,
    units: list[str],
    release_id: str,
    *,
    check_timeout_s: float,
    dry_run: bool,
    actions: list[str],
) -> tuple[list[str], tuple[str, str] | None]:
    """Restart ``units`` one at a time, checking each before the next (P-5).

    Returns ``(attempted_units, failure)`` where ``failure`` is ``None`` on
    success or ``(unit_name, failing_check_reason)`` on the first failed check.
    """
    attempted: list[str] = []
    for unit in units:
        instance_id = _instance_from_unit(unit)
        status_path = under_root(root, env.runtime_path) / instance_id / "status.json"
        _, before_st, _ = _read_status_file_safe(status_path)
        before_mtime_ns = before_st.st_mtime_ns if before_st is not None else 0
        before_wall_s = time.time()

        actions.append(f"restart {unit} and verify release {release_id}")
        if dry_run:
            attempted.append(unit)
            continue

        attempted.append(unit)
        proc = _run_tool(["systemctl", "restart", unit], check=False)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            return attempted, (unit, f"restart_failed ({detail})")

        ok, reason = _verify_restarted_unit(
            root,
            env,
            unit,
            release_id,
            before_mtime_ns=before_mtime_ns,
            before_wall_s=before_wall_s,
            timeout_s=check_timeout_s,
        )
        if not ok:
            return attempted, (unit, reason)

    return attempted, None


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
) -> dict[str, Any]:
    """Switch ``current`` to ``previous``, apply host files, and restart ``target_units``."""
    prev_id = _read_symlink_release(root, _PREVIOUS_REL)
    if prev_id is None:
        raise InstallerError(EXIT_PRECONDITION, "no previous release recorded for rollback")
    prev_dir = root / _RELEASES_REL / prev_id
    if not prev_dir.is_dir():
        raise InstallerError(EXIT_PRECONDITION, f"previous release directory missing: {prev_dir}")

    cur_id = _read_symlink_release(root, _CURRENT_REL)
    symlink_changed = cur_id != prev_id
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

    host_changed = apply_host_files(
        root,
        env,
        owner,
        dry_run=dry_run,
        actions=actions,
        release_id_override=prev_id if dry_run else None,
    )

    if target_units is not None:
        units = target_units
    else:
        active_units = _list_active_recorder_units()
        units = [
            unit for unit in active_units if not _unit_matches_release(root, env, unit, prev_id)
        ]
    restarted, failure = _restart_recorders_rolling(
        root,
        env,
        units,
        prev_id,
        check_timeout_s=check_timeout_s,
        dry_run=dry_run,
        actions=actions,
    )
    if failure is not None:
        unit_name, reason = failure
        raise InstallerError(
            EXIT_ERROR,
            f"rollback verification failed for {unit_name}: {reason}",
            extra={"failed_unit": unit_name, "failed_check": reason, "restarted_units": restarted},
        )
    return {
        "previous_current": cur_id,
        "current": prev_id,
        "changed": bool(symlink_changed or host_changed or restarted),
        "restarted_units": restarted,
    }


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
        _atomic_write_bytes(env_path, content, mode=0o640, uid=0, gid=owner.gid, root=root)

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


def cmd_install(args: argparse.Namespace) -> dict[str, Any]:
    """Verify, unpack, test ``--version``, switch ``current``, apply host files, and restart."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    tarball_path: Path = args.tarball
    check_timeout_s: float = args.check_timeout

    _verify_root_only_writable(tarball_path, label="tarball")

    if dry_run:
        return _cmd_install_unlocked(
            root,
            tarball_path=tarball_path,
            check_timeout_s=check_timeout_s,
            dry_run=True,
        )

    lock_path = root / _LOCK_REL
    if lock_path.exists() or lock_path.is_symlink():
        with _acquire_install_lock(root):
            return _cmd_install_unlocked(
                root,
                tarball_path=tarball_path,
                check_timeout_s=check_timeout_s,
                dry_run=False,
            )

    # First run on a clean root: verify tarball in memory before creating the lock file
    # so invalid tarballs leave zero bytes written under --root.
    env = read_station_env(root)
    owner = resolve_data_root_owner(root, env.data_root)
    manifest, files, release_id = _read_and_verify_tarball(tarball_path)
    _check_installed_release_conflict(root, release_id, manifest, files["manifest.json"])

    with _acquire_install_lock(root):
        return _cmd_install_unlocked(
            root,
            tarball_path=tarball_path,
            check_timeout_s=check_timeout_s,
            dry_run=False,
            preloaded=(env, owner, manifest, files, release_id),
        )


def _cmd_install_unlocked(
    root: Path,
    *,
    tarball_path: Path,
    check_timeout_s: float,
    dry_run: bool,
    preloaded: tuple[StationEnv, OwnerInfo, dict[str, Any], dict[str, bytes], str] | None = None,
) -> dict[str, Any]:
    actions: list[str] = []

    if preloaded is not None:
        env, owner, manifest, files, release_id = preloaded
    else:
        env = read_station_env(root)
        owner = resolve_data_root_owner(root, env.data_root)
        manifest, files, release_id = _read_and_verify_tarball(tarball_path)

    current_before = _read_symlink_release(root, _CURRENT_REL)
    previous_before = _read_symlink_release(root, _PREVIOUS_REL)
    release_dir = root / _RELEASES_REL / release_id

    # Refuse before unpacking if release_id is already installed with a different manifest.
    _check_installed_release_conflict(root, release_id, manifest, files["manifest.json"])

    # Convergence check: same release already at `current` and verified on disk.
    # Re-apply host files and restart/verify any active Recorder unit not yet running release_id.
    if current_before == release_id and _release_dir_matches_manifest(release_dir, manifest):
        host_changed = apply_host_files(root, env, owner, dry_run=dry_run, actions=actions)
        active_units = _list_active_recorder_units()
        units_to_restart = [
            unit for unit in active_units if not _unit_matches_release(root, env, unit, release_id)
        ]
        if units_to_restart:
            attempted, failure = _restart_recorders_rolling(
                root,
                env,
                units_to_restart,
                release_id,
                check_timeout_s=check_timeout_s,
                dry_run=dry_run,
                actions=actions,
            )
            if failure is not None and not dry_run:
                failed_unit, failed_check = failure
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
                    )
                    rolled_back = True
                raise InstallerError(
                    EXIT_ROLLBACK,
                    f"recorder check failed for {failed_unit}: {failed_check}",
                    extra={
                        "release_id": release_id,
                        "failed_unit": failed_unit,
                        "failed_check": failed_check,
                        "rolled_back": rolled_back,
                        "rollback": rollback_info,
                        "actions": actions,
                    },
                )
            return {
                "ok": True,
                "command": "install",
                "dry_run": dry_run,
                "release_id": release_id,
                "changed": True,
                "already_current": False,
                "restarted_units": attempted,
                "actions": actions,
            }
        return {
            "ok": True,
            "command": "install",
            "dry_run": dry_run,
            "release_id": release_id,
            "changed": host_changed,
            "already_current": True,
            "restarted_units": [],
            "actions": actions,
        }

    actions.append(f"unpack {tarball_path} -> {release_dir}")
    actions.append(
        f"verify {release_dir / 'bin' / 'silvasonic-recorder'} --version as {owner.user}"
    )

    version_output = ""
    if not dry_run:
        _unpack_release(root, release_id, manifest, files)
        version_output = _verify_unpacked_binary_version(release_dir, release_id, owner)
        # Verify systemd is reachable before switching symlinks or modifying /etc/.
        _list_active_recorder_units()

    if current_before is not None and current_before != release_id:
        actions.append(f"switch previous -> releases/{current_before}")
    actions.append(f"switch current -> releases/{release_id}")

    if not dry_run:
        if current_before is not None and current_before != release_id:
            _atomic_symlink(root / _PREVIOUS_REL, f"releases/{current_before}", root=root)
        _atomic_symlink(root / _CURRENT_REL, f"releases/{release_id}", root=root)

    if dry_run:
        apply_host_files(
            root,
            env,
            owner,
            dry_run=True,
            actions=actions,
            release_id_override=release_id,
            source_files=files,
        )
        active_units = _list_active_recorder_units()
        for unit in active_units:
            actions.append(f"restart {unit} and verify release {release_id}")
        return {
            "ok": True,
            "command": "install",
            "dry_run": True,
            "release_id": release_id,
            "changed": True,
            "already_current": False,
            "restarted_units": active_units,
            "actions": actions,
        }

    try:
        apply_host_files(root, env, owner, dry_run=False, actions=actions)
        active_units = _list_active_recorder_units()
    except InstallerError as exc:
        rolled_back = False
        rollback_error: str | None = None
        if current_before is not None and current_before != release_id:
            actions.append(f"rollback current -> releases/{current_before}")
            _atomic_symlink(root / _CURRENT_REL, f"releases/{current_before}", root=root)
            if previous_before is not None and previous_before != current_before:
                _atomic_symlink(root / _PREVIOUS_REL, f"releases/{previous_before}", root=root)
            else:
                prev_link = root / _PREVIOUS_REL
                if prev_link.exists() or prev_link.is_symlink():
                    prev_link.unlink()
            try:
                apply_host_files(root, env, owner, dry_run=False, actions=actions)
                rolled_back = True
            except InstallerError as rb_exc:
                rollback_error = str(rb_exc)
        elif current_before is None:
            cur_link = root / _CURRENT_REL
            if cur_link.exists() or cur_link.is_symlink():
                cur_link.unlink()
            _remove_all_managed_host_files(root, actions=actions)
        raise InstallerError(
            exc.code,
            str(exc),
            extra={
                **exc.extra,
                "release_id": release_id,
                "rolled_back": rolled_back,
                **({"rollback_error": rollback_error} if rollback_error else {}),
                "actions": actions,
            },
        ) from exc

    attempted, failure = _restart_recorders_rolling(
        root,
        env,
        active_units,
        release_id,
        check_timeout_s=check_timeout_s,
        dry_run=False,
        actions=actions,
    )
    if failure is not None:
        failed_unit, failed_check = failure
        rolled_back = False
        rollback_info: dict[str, Any] | None = None
        if current_before is not None and current_before != release_id:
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
            )
            rolled_back = True
        raise InstallerError(
            EXIT_ROLLBACK,
            f"recorder check failed for {failed_unit}: {failed_check}",
            extra={
                "release_id": release_id,
                "failed_unit": failed_unit,
                "failed_check": failed_check,
                "rolled_back": rolled_back,
                "rollback": rollback_info,
                "actions": actions,
            },
        )

    return {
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


def cmd_rollback(args: argparse.Namespace) -> dict[str, Any]:
    """Roll ``current`` back to ``previous``, reapply host files, and restart Recorders."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_install_lock(root)
    )
    with lock_cm:
        env = read_station_env(root)
        owner = resolve_data_root_owner(root, env.data_root)
        actions: list[str] = []
        info = _execute_rollback(
            root,
            env,
            owner,
            target_units=None,
            check_timeout_s=args.check_timeout,
            dry_run=dry_run,
            actions=actions,
        )
        return {
            "ok": True,
            "command": "rollback",
            "dry_run": dry_run,
            **info,
            "actions": actions,
        }


def cmd_uninstall(args: argparse.Namespace) -> dict[str, Any]:
    """Stop/disable units and remove host files outside ``/opt``; keep releases and data."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    lock_cm: contextlib.AbstractContextManager[Any] = (
        contextlib.nullcontext() if dry_run else _acquire_install_lock(root)
    )
    with lock_cm:
        actions: list[str] = []

        active_units = _list_recorder_units(states="active,activating,reloading")
        for unit in active_units:
            actions.append(f"run systemctl stop {unit}")
            if not dry_run:
                _run_tool(["systemctl", "stop", unit], check=False)

        managed = _load_managed_host_files(root)
        unit_names = [
            Path(rel).name
            for rel in managed
            if rel.startswith("etc/systemd/system/") and not rel.endswith(".conf")
        ]
        for unit_name in unit_names:
            actions.append(f"run systemctl disable {unit_name}")
            if not dry_run:
                _run_tool(["systemctl", "disable", unit_name], check=False)

        removed: list[str] = []
        for rel in sorted(managed):
            target = root / rel
            if target.exists() or target.is_symlink():
                actions.append(f"remove {target}")
                removed.append(rel)
                if not dry_run:
                    target.unlink()

        dropin_dir = root / _DROPIN_DIR_REL
        if dropin_dir.is_dir():
            actions.append(f"rmdir {dropin_dir}")
            if not dry_run:
                with contextlib.suppress(OSError):
                    dropin_dir.rmdir()

        state_path = root / _MANAGED_STATE_REL
        if state_path.exists():
            actions.append(f"remove {state_path}")
            if not dry_run:
                state_path.unlink()

        if removed or active_units:
            actions.append("run systemctl daemon-reload")
            actions.append("run udevadm control --reload")
            if not dry_run:
                _run_tool(["systemctl", "daemon-reload"], check=False)
                _run_tool(["udevadm", "control", "--reload"], check=False)

        return {
            "ok": True,
            "command": "uninstall",
            "dry_run": dry_run,
            "stopped_units": active_units,
            "removed_host_files": removed,
            "releases_kept": True,
            "data_kept": True,
            "actions": actions,
        }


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


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for ``deploy/native/install.py``."""
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Manage Silvasonic native releases under /opt/silvasonic/releases/.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--root",
        type=Path,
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


_STAGE_HINT = (
    "stage install.py in a root-owned directory first: "
    "sudo install -d -m 0700 /root/silvasonic-release && "
    "sudo install -m 0644 install.py /root/silvasonic-release/ && "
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
    """CLI entrypoint printing one JSON object to stdout."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _verify_root_only_writable(Path(__file__), label="install.py")
        result = args.func(args)
    except InstallerError as exc:
        payload: dict[str, Any] = {
            "ok": False,
            "command": args.command,
            "exit_code": exc.code,
            "error_type": type(exc).__name__,
            "error": str(exc),
            **exc.extra,
        }
        print(json.dumps(payload, indent=2))
        return exc.code
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        err_payload: dict[str, Any] = {
            "ok": False,
            "command": getattr(args, "command", None),
            "exit_code": EXIT_ERROR,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        print(json.dumps(err_payload, indent=2))
        return EXIT_ERROR
    print(json.dumps(result, indent=2))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
