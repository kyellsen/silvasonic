#!/usr/bin/env python3
"""Acceptance check for the native Silvasonic Rust Recorder (ADR-0042, P-6).

Runs on the station as the station user (standard library only, Python 3.11+).
Proves that the installed release binary is actively recording valid,
checksummed segments matching its journal and indexed in the station database,
without ever deleting a recording.

Exit codes:
    0  All checks passed.
    1  One or more checks failed, or a precondition/fault guard refused to run.
    2  CLI usage error.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import dataclasses
import datetime as dt
import errno
import hashlib
import json
import math
import os
import pwd
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1

#: Default timeout (seconds) for config-change and config-remove faults (R2a R1/R3: 5 s).
DEFAULT_CONFIG_FAULT_TIMEOUT_S = 5.0
#: Timeout (seconds) for ``silvasonic-recorder verify`` (``None`` = no limit for long windows).
VERIFY_TIMEOUT_S: float | None = None
#: Brief pause before re-reading the journal when a promoted file lacks a journal line yet.
_JOURNAL_RETRY_PAUSE_S = 0.05

_STATION_ENV_REL = "etc/silvasonic/station.env"
_CURRENT_REL = "opt/silvasonic/current"
_RELEASES_REL = "opt/silvasonic/releases"
_AUDIO_SUFFIXES = (".flac", ".wav")
_SEGMENT_RE = re.compile(
    r"^(?P<ts>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z)_"
    r"(?P<dur>[1-9][0-9]*)s_(?P<run>[0-9a-f]{8})_(?P<seq>[0-9]{8})(?:_unsynced)?\.(?:flac|wav)$"
)
_MAX_CONTRACT_VERSION = 1

_HELP_EPILOG = """exit codes:
  0  all acceptance checks passed
  1  one or more checks failed, precondition refused, or unexpected internal error (JSON on stdout)
  2  CLI usage error
"""

_SQLITE_RO_HELPER = (
    "import json, sqlite3, sys, urllib.parse\n"
    "req = json.loads(sys.stdin.read())\n"
    "uri = 'file:' + urllib.parse.quote(req['db_path']) + '?mode=ro'\n"
    "conn = sqlite3.connect(uri, uri=True, timeout=5.0)\n"
    "try:\n"
    "    conn.execute('PRAGMA query_only = ON')\n"
    "    conn.execute('PRAGMA busy_timeout = 5000')\n"
    "    out = [\n"
    "        [list(r) for r in conn.execute(q['sql'], q.get('params', [])).fetchall()]\n"
    "        for q in req['queries']\n"
    "    ]\n"
    "    print(json.dumps(out))\n"
    "finally:\n"
    "    conn.close()\n"
)

SqliteOwnerRunner = Callable[[int, str, list[str], str], subprocess.CompletedProcess[str]]

_DATA_ROOT_FS_HELPER = """
import contextlib, errno, json, os, secrets, stat, sys

def _check_part(part):
    if not part or part in (".", "..") or "/" in part or "\\x00" in part:
        raise ValueError(f"invalid path component {part!r}")

def _open_dir_chain(base_dir, rel_parts):
    st_root = os.lstat(base_dir)
    if stat.S_ISLNK(st_root.st_mode):
        raise RuntimeError(f"refusing symlink directory: {base_dir}")
    cur_fd = os.open(base_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    traversed = []
    try:
        for part in rel_parts:
            _check_part(part)
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                )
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
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise

def _main():
    req = json.loads(sys.stdin.read())
    op = req["op"]
    base_dir = req["base_dir"]
    dir_parts = req["dir_parts"]
    filename = req["filename"]
    _check_part(filename)
    parent_fd = _open_dir_chain(base_dir, dir_parts)
    try:
        joined = "/".join([*dir_parts, filename])
        if op == "write_file":
            tmp_name = req.get("tmp_name") or f".{filename}.{secrets.token_hex(12)}.tmp"
            _check_part(tmp_name)
            mode = int(req.get("mode", 0o644))
            content_bytes = req["content"].encode("utf-8")
            try:
                tgt_st = os.lstat(filename, dir_fd=parent_fd)
            except FileNotFoundError:
                tgt_st = None
            if tgt_st is not None and stat.S_ISLNK(tgt_st.st_mode):
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if tgt_st is not None and not stat.S_ISREG(tgt_st.st_mode):
                raise RuntimeError(f"refusing non-regular target '{joined}' below data root")
            try:
                fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    mode,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                joined_tmp = "/".join([*dir_parts, tmp_name])
                try:
                    tmp_st = os.lstat(tmp_name, dir_fd=parent_fd)
                    if stat.S_ISLNK(tmp_st.st_mode):
                        raise RuntimeError(
                            f"refusing symlink at temporary path '{joined_tmp}' below data root"
                        ) from exc
                except OSError:
                    pass
                raise RuntimeError(
                    f"refusing existing or invalid temporary path '{joined_tmp}' below data root: "
                    f"{exc}"
                ) from exc
            created_tmp = True
            try:
                try:
                    view = memoryview(content_bytes)
                    written = 0
                    while written < len(view):
                        written += os.write(fd, view[written:])
                    os.fchmod(fd, mode)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                try:
                    tgt_st2 = os.lstat(filename, dir_fd=parent_fd)
                except FileNotFoundError:
                    tgt_st2 = None
                if tgt_st2 is not None and stat.S_ISLNK(tgt_st2.st_mode):
                    raise RuntimeError(f"refusing symlink target '{joined}' below data root")
                os.replace(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                created_tmp = False
            finally:
                if created_tmp:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name, dir_fd=parent_fd)
            print(json.dumps({"ok": True}))
        elif op == "unlink_file":
            src_st = os.lstat(filename, dir_fd=parent_fd)
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular target '{joined}' below data root")
            os.unlink(filename, dir_fd=parent_fd)
            print(json.dumps({"ok": True}))
        elif op == "rename_file":
            dst_name = req["dst_name"]
            _check_part(dst_name)
            allow_replace = bool(req.get("allow_replace", False))
            src_st = os.lstat(filename, dir_fd=parent_fd)
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink source '{joined}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular source '{joined}' below data root")
            joined_dst = "/".join([*dir_parts, dst_name])
            try:
                dst_st = os.lstat(dst_name, dir_fd=parent_fd)
            except FileNotFoundError:
                dst_st = None
            if dst_st is not None:
                if stat.S_ISLNK(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing symlink target '{joined_dst}' below data root"
                    )
                if not allow_replace:
                    raise RuntimeError(
                        f"refusing existing destination '{joined_dst}' below data root"
                    )
                if not stat.S_ISREG(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing non-regular target '{joined_dst}' below data root"
                    )
            os.replace(filename, dst_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            print(json.dumps({"ok": True}))
        else:
            raise ValueError(f"unsupported op {op!r}")
    finally:
        os.close(parent_fd)

try:
    _main()
except (OSError, RuntimeError, ValueError) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""


@dataclasses.dataclass(frozen=True)
class RecorderTarget:
    """One configured native Recorder instance discovered from its config file."""

    instance_id: str
    unit: str
    config_path: Path
    workspace_name: str
    workspace_dir: Path
    raw_enabled: bool
    processed_enabled: bool
    segment_duration_s: int
    sample_rate_hz: int
    output_format: str
    heartbeat_interval_s: float
    revision: int
    data_root_dir: Path | None = None


def _under_root(root: Path, host_path: str | Path) -> Path:
    raw = str(host_path)
    if root == Path("/"):
        return Path(raw)
    return root / raw.lstrip("/")


def _parse_iso_utc(raw: str) -> dt.datetime:
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _try_parse_iso_utc(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _parse_iso_utc(raw)
    except ValueError as _exc:
        return None


def _extract_start_count(doc: dict[str, Any] | None) -> int | None:
    if not isinstance(doc, dict):
        return None
    rec = doc.get("recorder")
    if not isinstance(rec, dict):
        return None
    sc = rec.get("start_count")
    if isinstance(sc, bool) or not isinstance(sc, int) or sc < 1:
        return None
    return sc


def _parse_segment_filename_ts(filename: str) -> dt.datetime | None:
    match = _SEGMENT_RE.match(filename)
    if not match:
        return None
    ts = match.group("ts")[:-1]
    return dt.datetime.strptime(ts, "%Y-%m-%dT%H-%M-%S").replace(tzinfo=dt.UTC)


_DEFAULT_DATA_ROOT = "/var/lib/silvasonic"
_DEFAULT_RUNTIME_PATH = "/run/silvasonic"


def _validate_abs_env_path(label: str, value: str) -> str:
    cleaned = value.strip()
    if not cleaned.startswith("/") or any(
        ch in cleaned for ch in ("\n", "\r", "\t", " ", "'", '"')
    ):
        raise RuntimeError(
            f"{label} must be a clean absolute POSIX path without whitespace, got {value!r}"
        )
    return "/" + "/".join(part for part in cleaned.split("/") if part)


def _read_station_env(root: Path, env_file: Path | None) -> tuple[str, str]:
    path = _under_root(root, env_file) if env_file is not None else root / _STATION_ENV_REL
    if env_file is None and not path.exists() and not path.is_symlink():
        return _DEFAULT_DATA_ROOT, _DEFAULT_RUNTIME_PATH
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"missing station.env at {path}")
    parsed: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        parsed[k.strip()] = v.strip()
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
    return data_root, runtime_path


def _resolve_current_release(root: Path) -> tuple[str, Path]:
    current_link = root / _CURRENT_REL
    if not current_link.is_symlink():
        raise RuntimeError(f"current release symlink missing: {current_link}")
    release_id = Path(os.readlink(current_link)).name
    release_dir = root / _RELEASES_REL / release_id
    if not release_dir.is_dir():
        raise RuntimeError(f"current release directory missing: {release_dir}")
    return release_id, release_dir


def _run_tool(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return subprocess.CompletedProcess(cmd, 127, "", f"command not found: {cmd[0]}")
    return subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, check=False)


def _systemctl_is_active(unit: str) -> bool:
    proc = _run_tool(["systemctl", "is-active", unit])
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def _systemctl_show(unit: str, props: list[str]) -> dict[str, str]:
    proc = _run_tool(["systemctl", "show", "-p", ",".join(props), unit])
    out: dict[str, str] = {}
    if proc.returncode != 0:
        return out
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _parse_systemd_duration_s(raw: str, default: float = 5.0) -> float:
    """Parse systemd duration strings like ``2s``, ``500ms``, ``1min 30s``, or ``2000000``."""
    text = raw.strip()
    if not text or text == "infinity":
        return default
    if text.isdigit():
        # Raw microseconds
        return int(text) / 1_000_000.0
    total = 0.0
    matched = False
    for num_str, unit in re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*(us|ms|s|min|m|h)\b", text):
        matched = True
        val = float(num_str)
        if unit == "us":
            total += val / 1_000_000.0
        elif unit == "ms":
            total += val / 1_000.0
        elif unit == "s":
            total += val
        elif unit in ("min", "m"):
            total += val * 60.0
        elif unit == "h":
            total += val * 3600.0
    return total if matched else default


def _parse_int_prop(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text or text in ("infinity", "[not set]"):
        return None
    return int(text) if text.isdigit() else None


def _read_proc_exe(root: Path, pid: int) -> str | None:
    if pid <= 0:
        return None
    try:
        return os.readlink(root / "proc" / str(pid) / "exe")
    except OSError as _exc:
        return None


def _exe_in_release(root: Path, exe_path: str | None, release_id: str) -> bool:
    if not exe_path or exe_path.endswith(" (deleted)"):
        return False
    prefixes = {
        str((root / _RELEASES_REL / release_id).resolve()) + "/",
        f"/opt/silvasonic/releases/{release_id}/",
    }
    return any(exe_path.startswith(prefix) for prefix in prefixes)


def _validate_safe_identifier(value: Any, *, field: str, path: Path) -> str:
    """Require a non-empty single path component without separators or ``..``."""
    if not isinstance(value, str) or not _is_safe_segment_filename(value) or ".." in value:
        raise ValueError(f"invalid {field} {value!r} in {path}")
    return value


def _read_config_text(path: Path) -> str:
    """Read a recorder config file, refusing symlinks and non-regular files when run as root."""
    if os.geteuid() != 0:
        return path.read_text(encoding="utf-8")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RuntimeError(f"refusing or unreadable config {path} as root: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"refusing non-regular config {path} as root")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _load_targets(data_root_dir: Path, config_overrides: list[Path] | None) -> list[RecorderTarget]:
    cfg_dir = data_root_dir / "config" / "recorder"
    if config_overrides:
        cfg_files = sorted(config_overrides)
    elif os.geteuid() == 0:
        cfg_files = _verify_root_live_config_dir(data_root_dir)
    elif cfg_dir.is_dir():
        cfg_files = sorted(
            p for p in cfg_dir.glob("*.json") if p.is_file() and not p.name.startswith(".")
        )
    else:
        cfg_files = []

    targets: list[RecorderTarget] = []
    for path in cfg_files:
        doc = json.loads(_read_config_text(path))
        instance_id = _validate_safe_identifier(
            doc.get("instance_id"), field="instance_id", path=path
        )
        workspace_name = _validate_safe_identifier(
            doc.get("workspace_name"), field="workspace_name", path=path
        )
        stream = doc.get("stream") or {}
        audio = doc.get("audio") or {}
        targets.append(
            RecorderTarget(
                instance_id=instance_id,
                unit=f"silvasonic-recorder@{instance_id}.service",
                config_path=path,
                workspace_name=workspace_name,
                workspace_dir=data_root_dir / "recorder" / workspace_name,
                raw_enabled=bool(stream.get("raw_enabled", True)),
                processed_enabled=bool(stream.get("processed_enabled", True)),
                segment_duration_s=int(stream.get("segment_duration_s", 10)),
                sample_rate_hz=int(audio.get("sample_rate_hz", 48000)),
                output_format=str(doc.get("output_format", "flac")),
                heartbeat_interval_s=float(doc.get("heartbeat_interval_s", 10.0)),
                revision=int(doc.get("revision", 1)),
                data_root_dir=data_root_dir,
            )
        )
    return targets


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
) -> tuple[dict[str, Any] | None, float | None, str | None]:
    """Read and validate one ``status.json`` against the ``service-status`` contract."""
    raw, st, err = _read_status_file_safe(status_path)
    if raw is None or st is None:
        return None, None, err or "status_unreadable"
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, None, f"status_unreadable ({exc})"
    age_s = max(0.0, time.time() - st.st_mtime)
    if not isinstance(doc, dict):
        return None, age_s, f"status_not_json_object (got {type(doc).__name__})"
    cv = doc.get("contract_version", 1)
    if isinstance(cv, bool) or not isinstance(cv, int) or cv < 1 or cv > _MAX_CONTRACT_VERSION:
        return None, age_s, f"status_invalid_contract_version ({cv!r})"
    ts = doc.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None, age_s, f"status_invalid_timestamp ({ts!r})"
    interval_raw = doc.get("interval_s")
    if interval_raw is not None and (
        isinstance(interval_raw, bool)
        or not isinstance(interval_raw, (int, float))
        or not math.isfinite(interval_raw)
        or interval_raw <= 0
    ):
        return None, age_s, f"status_invalid_interval_s ({interval_raw!r})"
    if expected_instance_id is not None:
        actual_inst = doc.get("instance_id")
        if not isinstance(actual_inst, str) or actual_inst != expected_instance_id:
            return (
                None,
                age_s,
                "status_instance_id_mismatch "
                f"(got={actual_inst!r}, expected={expected_instance_id!r})",
            )
    return doc, age_s, None


def _read_status(runtime_dir: Path, instance_id: str) -> tuple[dict[str, Any] | None, float | None]:
    """Read and validate ``status.json`` and return ``(document, age_seconds)``."""
    doc, age_s, _ = read_and_validate_status(
        runtime_dir / instance_id / "status.json",
        expected_instance_id=instance_id,
    )
    return doc, age_s


def _strict_int(value: Any, *, min_value: int) -> int | None:
    """Return ``value`` as an int iff it is a non-bool integer >= ``min_value``."""
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        return None
    return value


def _is_safe_segment_filename(name: Any) -> bool:
    """Return True iff ``name`` is a single safe basename with no path separators or traversal."""
    return (
        isinstance(name, str)
        and bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
        and Path(name).name == name
    )


def _load_journal_entries(workspace_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Read all daily ``journal/segments-YYYY-MM-DD.jsonl`` files sorted chronologically."""
    journal_dir = workspace_dir / "journal"
    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    if not journal_dir.is_dir():
        return entries, errors

    for jfile in sorted(journal_dir.glob("segments-*.jsonl")):
        try:
            raw_text = jfile.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"cannot read journal {jfile.name}: {exc}")
            continue
        lines = raw_text.splitlines(keepends=True)
        for line_no, raw_line in enumerate(lines, start=1):
            # Ignore a trailing incomplete line without newline (segment-journal spec §2).
            if not raw_line.endswith("\n") and line_no == len(lines):
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            loc = f"{jfile.name}:{line_no}"
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as exc:
                errors.append(f"{loc}: invalid JSON ({exc})")
                continue
            if not isinstance(entry, dict):
                errors.append(f"{loc}: journal entry must be an object")
                continue

            line_errors: list[str] = []
            v = entry.get("v", 1)
            if _strict_int(v, min_value=1) is None or v > _MAX_CONTRACT_VERSION:
                line_errors.append(f"{loc}: invalid v={v!r}")
            started_raw = entry.get("started_at")
            if _try_parse_iso_utc(started_raw) is None:
                line_errors.append(f"{loc}: invalid started_at={started_raw!r}")
            seq_raw = entry.get("sequence")
            if _strict_int(seq_raw, min_value=0) is None:
                line_errors.append(f"{loc}: invalid sequence={seq_raw!r}")
            if "frames_lost_before" not in entry:
                line_errors.append(f"{loc}: missing frames_lost_before")
            else:
                lost_raw = entry.get("frames_lost_before")
                if _strict_int(lost_raw, min_value=0) is None:
                    line_errors.append(f"{loc}: invalid frames_lost_before={lost_raw!r}")

            files_obj = entry.get("files")
            if not isinstance(files_obj, dict):
                line_errors.append(f"{loc}: invalid files={files_obj!r} (expected object)")
            else:
                streams_to_validate: list[tuple[str, Any]] = []
                if "raw" not in files_obj:
                    line_errors.append(f"{loc}: missing files.raw")
                else:
                    streams_to_validate.append(("raw", files_obj["raw"]))
                if "processed" in files_obj and files_obj["processed"] is not None:
                    streams_to_validate.append(("processed", files_obj["processed"]))
                # Unknown nested keys under `files` are ignored within major version 1 (B-2).
                for stream_name, finfo in streams_to_validate:
                    if not isinstance(finfo, dict):
                        line_errors.append(
                            f"{loc}: invalid files.{stream_name}={finfo!r} (expected object)"
                        )
                        continue
                    fname = finfo.get("name")
                    if not _is_safe_segment_filename(fname):
                        line_errors.append(f"{loc}: invalid files.{stream_name}.name={fname!r}")
                    sha = finfo.get("sha256")
                    if not isinstance(sha, str) or not sha:
                        line_errors.append(f"{loc}: invalid files.{stream_name}.sha256={sha!r}")
                    sz = finfo.get("size_bytes")
                    if _strict_int(sz, min_value=1) is None:
                        line_errors.append(f"{loc}: invalid files.{stream_name}.size_bytes={sz!r}")
                    rate = finfo.get("sample_rate_hz")
                    if _strict_int(rate, min_value=1) is None:
                        line_errors.append(
                            f"{loc}: invalid files.{stream_name}.sample_rate_hz={rate!r}"
                        )
                    frames = finfo.get("frames")
                    if _strict_int(frames, min_value=1) is None:
                        line_errors.append(f"{loc}: invalid files.{stream_name}.frames={frames!r}")

            if line_errors:
                errors.extend(line_errors)
                continue
            entries.append(entry)

    entries.sort(
        key=lambda e: (
            _try_parse_iso_utc(e.get("started_at")) or dt.datetime.min.replace(tzinfo=dt.UTC),
            int(e["sequence"]),
        )
    )
    return entries, errors


def _list_audio_files(workspace_dir: Path, stream: str) -> set[str]:
    stream_dir = workspace_dir / "data" / stream
    if not stream_dir.is_dir():
        return set()
    return {
        entry.name
        for entry in stream_dir.iterdir()
        if entry.is_file() and entry.name.endswith(_AUDIO_SUFFIXES)
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _check_unit_and_status(
    root: Path,
    runtime_dir: Path,
    release_id: str,
    targets: list[RecorderTarget],
) -> dict[str, Any]:
    """Check 1: unit active, fresh status, ``state == recording``, version & exe match current."""
    issues: list[str] = []
    details: dict[str, Any] = {}

    for target in targets:
        active = _systemctl_is_active(target.unit)
        props = _systemctl_show(target.unit, ["MainPID"])
        pid = _parse_int_prop(props.get("MainPID")) or 0
        exe = _read_proc_exe(root, pid)
        exe_ok = _exe_in_release(root, exe, release_id)
        doc, age_s, status_err = read_and_validate_status(
            runtime_dir / target.instance_id / "status.json",
            expected_instance_id=target.instance_id,
        )

        unit_issues: list[str] = []
        if not active:
            unit_issues.append("unit is not active")
        if not exe_ok:
            unit_issues.append(f"main process exe {exe!r} is outside release {release_id}")
        if doc is None or age_s is None:
            unit_issues.append(status_err or "status.json missing or unreadable")
        else:
            interval_raw = doc.get("interval_s")
            interval_s = (
                float(interval_raw)
                if interval_raw is not None
                else float(target.heartbeat_interval_s or 10.0)
            )
            fresh_limit = max(30.0, 3.0 * interval_s)
            if age_s > fresh_limit:
                unit_issues.append(f"status is stale (age {age_s:.1f}s > {fresh_limit:.1f}s)")
            if doc.get("version") != release_id:
                unit_issues.append(
                    f"status version {doc.get('version')!r} != current release {release_id!r}"
                )
            rec = doc.get("recorder")
            if not isinstance(rec, dict) or rec.get("state") != "recording":
                state = rec.get("state") if isinstance(rec, dict) else None
                unit_issues.append(f"recorder state is {state!r}, expected 'recording'")

        details[target.instance_id] = {
            "unit": target.unit,
            "active": active,
            "main_pid": pid,
            "exe": exe,
            "status_age_s": round(age_s, 3) if age_s is not None else None,
            "status_version": doc.get("version") if doc else None,
            "issues": unit_issues,
        }
        issues.extend(f"{target.instance_id}: {msg}" for msg in unit_issues)

    return {"name": "unit_and_status", "ok": not issues, "issues": issues, "instances": details}


def _evaluate_window_for_target(
    target: RecorderTarget,
    *,
    window_entries: list[dict[str, Any]],
    window_files: dict[str, set[str]],
    wall_s: float,
    window_start: dt.datetime | None,
    journal_parse_errors: list[str],
    is_live_window: bool = False,
) -> tuple[list[str], dict[str, Any], list[Path]]:
    """Verify segments, journal bijection, checksums, and frame arithmetic for one microphone."""
    issues: list[str] = list(journal_parse_errors)
    verified_paths: list[Path] = []
    enabled_streams = ["raw"]
    if target.processed_enabled:
        enabled_streams.append("processed")

    for stream in enabled_streams:
        if not window_files.get(stream):
            issues.append(f"stream '{stream}' gained no segments in window")

    if not window_entries:
        issues.append("journal gained no entries in window")

    # Detect duplicate stems in the window.
    seen_stems: set[str] = set()
    journal_files_by_stream: dict[str, set[str]] = {s: set() for s in enabled_streams}

    for entry in window_entries:
        stem = str(entry.get("segment", ""))
        if stem in seen_stems:
            issues.append(f"duplicate journal line for segment {stem}")
        seen_stems.add(stem)

        files_obj = entry.get("files")
        if not isinstance(files_obj, dict):
            issues.append(f"segment {stem}: missing 'files' object")
            continue

        for stream in enabled_streams:
            finfo = files_obj.get(stream)
            if not isinstance(finfo, dict):
                issues.append(f"segment {stem}: missing '{stream}' file metadata in journal")
                continue
            fname = str(finfo.get("name", ""))
            journal_files_by_stream[stream].add(fname)
            fpath = target.workspace_dir / "data" / stream / fname
            if not fpath.is_file():
                issues.append(f"segment {stem}: journal lists {stream}/{fname} but file is missing")
                continue
            actual_size = fpath.stat().st_size
            expected_size = finfo.get("size_bytes")
            if actual_size != expected_size:
                issues.append(
                    f"segment {stem}: {stream}/{fname} size mismatch "
                    f"(journal={expected_size}, disk={actual_size})"
                )
            actual_sha = _sha256_file(fpath)
            expected_sha = finfo.get("sha256")
            if not isinstance(expected_sha, str) or actual_sha != expected_sha.lower():
                issues.append(
                    f"segment {stem}: {stream}/{fname} sha256 mismatch "
                    f"(journal={expected_sha}, disk={actual_sha})"
                )
            verified_paths.append(fpath)

    # Every file on disk in the window must have a journal line.
    for stream in enabled_streams:
        unjournaled = sorted(window_files.get(stream, set()) - journal_files_by_stream[stream])
        for fname in unjournaled:
            issues.append(f"file {stream}/{fname} has no journal line")

    # Frame arithmetic: wall time vs recorded frames / rate + recorded frames_lost_before.
    recorded_s = 0.0
    gap_s = 0.0
    total_frames_lost = 0

    for idx, entry in enumerate(window_entries):
        files_obj = entry.get("files")
        if not isinstance(files_obj, dict):
            continue
        raw_info = files_obj.get("raw")
        if not isinstance(raw_info, dict):
            continue
        rate = _strict_int(raw_info.get("sample_rate_hz"), min_value=1)
        frames = _strict_int(raw_info.get("frames"), min_value=1)
        lost = _strict_int(entry.get("frames_lost_before"), min_value=0)
        if rate is None or frames is None:
            issues.append(f"segment {entry.get('segment')}: invalid sample_rate_hz or frames")
            continue
        if lost is None:
            issues.append(f"segment {entry.get('segment')}: invalid frames_lost_before")
            continue
        seg_dur_s = frames / rate
        recorded_s += seg_dur_s

        # Determine whether frames_lost_before of the first segment fell inside the window.
        include_lost = True
        if idx == 0 and window_start is not None and lost > 0:
            start_dt = _try_parse_iso_utc(entry.get("started_at"))
            if start_dt is not None:
                delta_s = (start_dt - window_start).total_seconds()
                if delta_s < (lost / rate) - 1.0:
                    in_window_gap_s = max(0.0, delta_s)
                    gap_s += in_window_gap_s
                    total_frames_lost += round(in_window_gap_s * rate)
                    include_lost = False
        if include_lost:
            gap_s += lost / rate
            total_frames_lost += lost

        # Check pairwise contiguity across consecutive entries in the same run_id.
        if idx > 0:
            prev = window_entries[idx - 1]
            prev_files = prev.get("files")
            prev_raw = prev_files.get("raw") if isinstance(prev_files, dict) else None
            prev_start = _try_parse_iso_utc(prev.get("started_at"))
            curr_start = _try_parse_iso_utc(entry.get("started_at"))
            prev_rate = (
                _strict_int(prev_raw.get("sample_rate_hz"), min_value=1)
                if isinstance(prev_raw, dict)
                else None
            )
            prev_frames = (
                _strict_int(prev_raw.get("frames"), min_value=1)
                if isinstance(prev_raw, dict)
                else None
            )
            if (
                prev_start is not None
                and curr_start is not None
                and prev.get("run_id") == entry.get("run_id")
                and prev_rate is not None
                and prev_frames is not None
            ):
                expected_start = prev_start + dt.timedelta(seconds=(prev_frames + lost) / prev_rate)
                drift_s = abs((curr_start - expected_start).total_seconds())
                pair_tol = min(1.5, max(0.5, target.segment_duration_s * 0.5))
                if drift_s > pair_tol:
                    issues.append(
                        f"segment {entry.get('segment')}: unrecorded gap/drift of "
                        f"{drift_s:.2f}s (expected {expected_start.isoformat()}, "
                        f"got {curr_start.isoformat()}, frames_lost_before={lost})"
                    )

    if window_entries and wall_s > 0:
        accounted_s = recorded_s + gap_s
        diff_s = abs(wall_s - accounted_s)
        live_jitter_s = (
            min(1.5, max(0.5, float(target.segment_duration_s) * 0.1)) if is_live_window else 0.0
        )
        wall_limit_s = float(target.segment_duration_s) + live_jitter_s
        if diff_s > wall_limit_s:
            issues.append(
                f"frame arithmetic mismatch: wall={wall_s:.2f}s, "
                f"recorded={recorded_s:.2f}s + gap={gap_s:.2f}s = {accounted_s:.2f}s "
                f"(diff {diff_s:.2f}s > limit {wall_limit_s:.2f}s)"
            )

    summary = {
        "segments": len(window_entries),
        "wall_s": round(wall_s, 3),
        "recorded_s": round(recorded_s, 3),
        "gap_s": round(gap_s, 3),
        "frames_lost": total_frames_lost,
        "issues": issues,
    }
    return issues, summary, verified_paths


@contextlib.contextmanager
def _readable_config_for_owner(
    cfg_path: Path,
    data_root_dir: Path,
    owner_uid: int,
    owner_gid: int,
) -> Iterator[Path]:
    """Yield a config path readable by the station user when running ``verify`` as root.

    Live configs under ``<data_root>/config/recorder/`` already readable by the
    station user are passed directly. Staged root-only configs (e.g. inside a
    ``0700`` staging directory) are copied into a temporary ``0710``
    ``root:<owner_gid>`` directory as a ``0440`` file and removed afterwards.
    """
    live_cfg_dir = data_root_dir / "config" / "recorder"
    same_parent = os.path.normpath(os.fspath(cfg_path.parent)) == os.path.normpath(
        os.fspath(live_cfg_dir)
    )
    if same_parent:
        cfg_st = os.lstat(cfg_path)
        owner_can_read = (
            cfg_st.st_uid == owner_uid
            or (cfg_st.st_mode & 0o004) != 0
            or (cfg_st.st_gid == owner_gid and (cfg_st.st_mode & 0o040) != 0)
        )
        if owner_can_read:
            yield cfg_path
            return

    raw_bytes = _read_config_text(cfg_path).encode("utf-8")
    tmp_dir = Path(tempfile.mkdtemp(prefix="silvasonic-verify-"))
    try:
        staged = tmp_dir / cfg_path.name
        fd = os.open(
            os.fspath(staged),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o440,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        os.chown(staged, 0, owner_gid)
        os.chmod(staged, 0o440)
        os.chown(tmp_dir, 0, owner_gid)
        os.chmod(tmp_dir, 0o710)
        yield staged
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _check_recorder_verify(
    release_dir: Path,
    targets: list[RecorderTarget],
    verified_paths_by_instance: dict[str, list[Path]],
) -> dict[str, Any]:
    """Check 3: invoke ``silvasonic-recorder verify --config <file> <files...>``."""
    binary = release_dir / "bin" / "silvasonic-recorder"
    issues: list[str] = []
    results: dict[str, Any] = {}

    if not binary.is_file():
        return {
            "name": "recorder_verify",
            "ok": False,
            "issues": [f"recorder binary missing at {binary}"],
            "instances": {},
        }

    for target in targets:
        paths = verified_paths_by_instance.get(target.instance_id, [])
        if not paths:
            issues.append(f"{target.instance_id}: no window files available to verify")
            results[target.instance_id] = {"ok": False, "checked": 0}
            continue
        if os.geteuid() == 0:
            try:
                dr_st = os.stat(target.data_root_dir)
            except OSError as exc:
                issues.append(f"{target.instance_id}: cannot inspect data root for verify: {exc}")
                results[target.instance_id] = {"ok": False, "exit_code": 1, "checked": len(paths)}
                continue
            if dr_st.st_uid == 0:
                issues.append(
                    f"{target.instance_id}: refusing to run recorder verify as root "
                    f"(data root {target.data_root_dir} is owned by uid 0)"
                )
                results[target.instance_id] = {"ok": False, "exit_code": 1, "checked": len(paths)}
                continue
            try:
                pw_entry = pwd.getpwuid(dr_st.st_uid)
                owner_user = pw_entry.pw_name
                owner_gid = pw_entry.pw_gid
            except KeyError:
                owner_user = str(dr_st.st_uid)
                owner_gid = dr_st.st_gid
            try:
                with _readable_config_for_owner(
                    target.config_path,
                    target.data_root_dir,
                    dr_st.st_uid,
                    owner_gid,
                ) as verify_cfg:
                    cmd = [
                        str(binary),
                        "verify",
                        "--config",
                        str(verify_cfg),
                        *(str(p) for p in paths),
                    ]
                    if _sqlite_owner_runner is _DEFAULT_SQLITE_OWNER_RUNNER:
                        proc = _run_as_owner(
                            dr_st.st_uid, owner_user, cmd, "", timeout=VERIFY_TIMEOUT_S
                        )
                    else:
                        proc = _sqlite_owner_runner(dr_st.st_uid, owner_user, cmd, "")
            except subprocess.TimeoutExpired as exc:
                issues.append(f"{target.instance_id}: verify timed out after {exc.timeout}s")
                results[target.instance_id] = {
                    "ok": False,
                    "exit_code": 124,
                    "checked": len(paths),
                    "output": None,
                }
                continue
            except (OSError, RuntimeError) as exc:
                issues.append(f"{target.instance_id}: verify failed to stage config: {exc}")
                results[target.instance_id] = {
                    "ok": False,
                    "exit_code": 1,
                    "checked": len(paths),
                    "output": None,
                }
                continue
        else:
            cmd = [
                str(binary),
                "verify",
                "--config",
                str(target.config_path),
                *(str(p) for p in paths),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=VERIFY_TIMEOUT_S,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                issues.append(f"{target.instance_id}: verify timed out after {exc.timeout}s")
                results[target.instance_id] = {
                    "ok": False,
                    "exit_code": 124,
                    "checked": len(paths),
                    "output": None,
                }
                continue
        parsed_out: Any = None
        if proc.stdout.strip():
            with contextlib.suppress(json.JSONDecodeError):
                parsed_out = json.loads(proc.stdout.strip())
        ok = proc.returncode == 0
        if not ok:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            issues.append(f"{target.instance_id}: verify failed: {detail}")
        results[target.instance_id] = {
            "ok": ok,
            "exit_code": proc.returncode,
            "checked": len(paths),
            "output": parsed_out,
        }

    return {"name": "recorder_verify", "ok": not issues, "issues": issues, "instances": results}


@dataclasses.dataclass(frozen=True)
class CgroupMemorySample:
    """Parsed snapshot of a systemd unit's cgroup v2 memory files."""

    memory_current: int | None
    anon: int | None
    file: int | None
    active_file: int | None
    inactive_file: int | None
    file_dirty: int | None
    file_writeback: int | None
    shmem: int | None
    events_high: int | None
    events_oom_kill: int | None


@dataclasses.dataclass(frozen=True)
class MemoryVerdict:
    """Result of judging a unit's memory footprint against ``MemoryHigh`` and OOM counters."""

    issues: tuple[str, ...]
    mode: str
    fallback_reason: str | None
    memory_current: int | None
    non_file: int | None
    anon: int | None
    file: int | None
    active_file: int | None
    inactive_file: int | None
    file_dirty: int | None
    file_writeback: int | None
    shmem: int | None
    high_delta: int | None
    oom_kill_delta: int | None


def parse_cgroup_uint(text: str) -> int | None:
    """Parse a single non-negative integer from a cgroup file such as ``memory.current``."""
    stripped = text.strip()
    if not stripped or not stripped.isascii() or not stripped.isdigit():
        return None
    return int(stripped)


def parse_cgroup_kv(text: str) -> dict[str, int]:
    """Parse ``key value`` integer lines from cgroup ``memory.stat`` or ``memory.events``."""
    parsed: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key, raw_val = parts
        if raw_val.isascii() and raw_val.isdigit():
            parsed[key] = int(raw_val)
    return parsed


def parse_cgroup_memory(
    current_text: str,
    stat_text: str,
    events_text: str,
) -> CgroupMemorySample:
    """Pure parser combining cgroup ``memory.current``, ``memory.stat``, and ``memory.events``."""
    stat_map = parse_cgroup_kv(stat_text)
    events_map = parse_cgroup_kv(events_text)
    return CgroupMemorySample(
        memory_current=parse_cgroup_uint(current_text),
        anon=stat_map.get("anon"),
        file=stat_map.get("file"),
        active_file=stat_map.get("active_file"),
        inactive_file=stat_map.get("inactive_file"),
        file_dirty=stat_map.get("file_dirty"),
        file_writeback=stat_map.get("file_writeback"),
        shmem=stat_map.get("shmem"),
        events_high=events_map.get("high"),
        events_oom_kill=events_map.get("oom_kill"),
    )


def _counter_rise(before: int | None, after: int | None, *, require_before: bool) -> int | None:
    """Compute non-negative counter rise across a window (handling cgroup reset on restart)."""
    if after is None:
        return None
    if isinstance(before, int) and not isinstance(before, bool):
        return after - before if after >= before else after
    return None if require_before else after


def evaluate_memory_verdict(
    *,
    sample: CgroupMemorySample | None,
    cgroup_error: str | None,
    before_events_high: int | None,
    before_events_oom_kill: int | None,
    systemd_mem_current: int | None,
    systemd_mem_current_raw: str | None,
    systemd_mem_high: int | None,
    systemd_mem_high_raw: str | None,
    systemd_result: str,
    systemd_oom_kills: int,
) -> MemoryVerdict:
    """Judge unit memory from cgroup files, falling back to ``MemoryCurrent < MemoryHigh``.

    When cgroup ``memory.current``, ``memory.stat`` (``file``, ``active_file``,
    ``inactive_file``, ``file_dirty``, ``file_writeback``, ``shmem``), and
    ``memory.events:oom_kill`` are available, excludes only clean page cache
    (``max(0, inactive_file + active_file - file_dirty - file_writeback)``) and
    fails iff the remaining memory reaches 80% of ``MemoryHigh`` or ``oom_kill``
    rose during the window (plus systemd's ``Result`` / ``OOMKills``).
    ``memory.events:high`` delta and the raw stat counters are reported without
    judgment.
    """
    issues: list[str] = []
    if systemd_result == "oom-kill" or systemd_oom_kills > 0:
        issues.append(
            f"OOM kill detected (Result={systemd_result!r}, OOMKills={systemd_oom_kills})"
        )

    high_delta = (
        _counter_rise(before_events_high, sample.events_high, require_before=True)
        if sample is not None
        else None
    )
    oom_kill_delta = (
        _counter_rise(before_events_oom_kill, sample.events_oom_kill, require_before=False)
        if sample is not None
        else None
    )
    if oom_kill_delta is not None and oom_kill_delta > 0:
        after_oom = sample.events_oom_kill if sample is not None else None
        issues.append(
            f"cgroup memory.events oom_kill rose by {oom_kill_delta} during window "
            f"(before={before_events_oom_kill}, after={after_oom})"
        )

    missing_keys: list[str] = []
    if sample is not None and cgroup_error is None:
        if sample.memory_current is None:
            missing_keys.append("memory.current")
        if sample.file is None:
            missing_keys.append("memory.stat:file")
        if sample.active_file is None:
            missing_keys.append("memory.stat:active_file")
        if sample.inactive_file is None:
            missing_keys.append("memory.stat:inactive_file")
        if sample.file_dirty is None:
            missing_keys.append("memory.stat:file_dirty")
        if sample.file_writeback is None:
            missing_keys.append("memory.stat:file_writeback")
        if sample.shmem is None:
            missing_keys.append("memory.stat:shmem")
        if sample.events_oom_kill is None:
            missing_keys.append("memory.events:oom_kill")

    if (
        sample is not None
        and cgroup_error is None
        and not missing_keys
        and sample.memory_current is not None
        and sample.file is not None
        and sample.active_file is not None
        and sample.inactive_file is not None
        and sample.file_dirty is not None
        and sample.file_writeback is not None
        and sample.shmem is not None
    ):
        clean_file_cache = max(
            0,
            sample.inactive_file + sample.active_file - sample.file_dirty - sample.file_writeback,
        )
        non_file = max(0, sample.memory_current - clean_file_cache)
        if systemd_mem_high is None:
            issues.append(f"MemoryHigh unavailable or unbounded ({systemd_mem_high_raw!r})")
        elif non_file * 5 >= systemd_mem_high * 4:
            limit_80 = (systemd_mem_high * 4) // 5
            issues.append(
                f"non-clean-cache memory ({non_file}) >= 80% of MemoryHigh ({limit_80}, "
                f"MemoryHigh={systemd_mem_high}, memory.current={sample.memory_current}, "
                f"clean_file_cache={clean_file_cache}, file={sample.file}, "
                f"active_file={sample.active_file}, inactive_file={sample.inactive_file}, "
                f"file_dirty={sample.file_dirty}, file_writeback={sample.file_writeback}, "
                f"shmem={sample.shmem})"
            )
        return MemoryVerdict(
            issues=tuple(issues),
            mode="cgroup",
            fallback_reason=None,
            memory_current=sample.memory_current,
            non_file=non_file,
            anon=sample.anon,
            file=sample.file,
            active_file=sample.active_file,
            inactive_file=sample.inactive_file,
            file_dirty=sample.file_dirty,
            file_writeback=sample.file_writeback,
            shmem=sample.shmem,
            high_delta=high_delta,
            oom_kill_delta=oom_kill_delta,
        )

    if cgroup_error is not None:
        fallback_reason = f"{cgroup_error}; fell back to MemoryCurrent < MemoryHigh"
    elif missing_keys:
        fallback_reason = (
            f"cgroup missing required key(s) {', '.join(missing_keys)}; "
            "fell back to MemoryCurrent < MemoryHigh"
        )
    else:
        fallback_reason = "cgroup memory files unavailable; fell back to MemoryCurrent < MemoryHigh"

    if systemd_mem_current is None:
        issues.append(f"MemoryCurrent unavailable ({systemd_mem_current_raw!r})")
    if systemd_mem_high is None:
        issues.append(f"MemoryHigh unavailable or unbounded ({systemd_mem_high_raw!r})")
    if (
        systemd_mem_current is not None
        and systemd_mem_high is not None
        and systemd_mem_current >= systemd_mem_high
    ):
        issues.append(f"MemoryCurrent ({systemd_mem_current}) >= MemoryHigh ({systemd_mem_high})")

    return MemoryVerdict(
        issues=tuple(issues),
        mode="fallback",
        fallback_reason=fallback_reason,
        memory_current=systemd_mem_current,
        non_file=None,
        anon=sample.anon if sample is not None else None,
        file=sample.file if sample is not None else None,
        active_file=sample.active_file if sample is not None else None,
        inactive_file=sample.inactive_file if sample is not None else None,
        file_dirty=sample.file_dirty if sample is not None else None,
        file_writeback=sample.file_writeback if sample is not None else None,
        shmem=sample.shmem if sample is not None else None,
        high_delta=high_delta,
        oom_kill_delta=oom_kill_delta,
    )


def _resolve_cgroup_dir(root: Path, control_group: str | None) -> tuple[Path | None, str | None]:
    """Resolve ``/sys/fs/cgroup<ControlGroup>`` safely below ``root``."""
    if not control_group or not control_group.strip():
        return None, "ControlGroup property empty or unavailable"
    cg = control_group.strip()
    if not cg.startswith("/") or cg == "/" or "\x00" in cg:
        return None, f"ControlGroup path invalid ({cg!r})"
    rel_parts = [p for p in cg.split("/") if p]
    if not rel_parts or any(p in (".", "..") for p in rel_parts):
        return None, f"ControlGroup path invalid ({cg!r})"
    return root / "sys" / "fs" / "cgroup" / Path(*rel_parts), None


def _read_cgroup_events(root: Path, control_group: str | None) -> tuple[int | None, int | None]:
    """Read ``(high, oom_kill)`` from a unit's cgroup ``memory.events`` if readable."""
    cg_dir, _err = _resolve_cgroup_dir(root, control_group)
    if cg_dir is None:
        return None, None
    try:
        events_text = (cg_dir / "memory.events").read_text(encoding="utf-8")
    except OSError:
        return None, None
    events_map = parse_cgroup_kv(events_text)
    return events_map.get("high"), events_map.get("oom_kill")


def _read_cgroup_memory(
    root: Path, control_group: str | None
) -> tuple[CgroupMemorySample | None, str | None]:
    """Read ``memory.current``, ``memory.stat``, and ``memory.events`` for ``control_group``."""
    cg_dir, err = _resolve_cgroup_dir(root, control_group)
    if cg_dir is None:
        return None, err
    try:
        current_text = (cg_dir / "memory.current").read_text(encoding="utf-8")
        stat_text = (cg_dir / "memory.stat").read_text(encoding="utf-8")
        events_text = (cg_dir / "memory.events").read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"cannot read cgroup memory files under {cg_dir}: {exc}"
    return parse_cgroup_memory(current_text, stat_text, events_text), None


def _check_stability_and_memory(
    root: Path,
    runtime_dir: Path,
    targets: list[RecorderTarget],
    before_snapshots: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], int, dict[str, dict[str, Any]]]:
    """Check 4: no restart, no OOM kill, non-clean-cache memory below 80% of MemoryHigh."""
    issues: list[str] = []
    details: dict[str, Any] = {}
    after_snapshots: dict[str, dict[str, Any]] = {}
    restarts_total = 0

    for target in targets:
        before = before_snapshots[target.instance_id]
        doc, _ = _read_status(runtime_dir, target.instance_id)
        rec = doc.get("recorder") if isinstance(doc, dict) else None
        after_start_count = rec.get("start_count") if isinstance(rec, dict) else None
        if isinstance(after_start_count, bool):
            after_start_count = None

        props = _systemctl_show(
            target.unit,
            ["NRestarts", "Result", "MemoryCurrent", "MemoryHigh", "OOMKills", "ControlGroup"],
        )
        after_nrestarts = _parse_int_prop(props.get("NRestarts"))
        result_str = props.get("Result", "")
        mem_current = _parse_int_prop(props.get("MemoryCurrent"))
        mem_high = _parse_int_prop(props.get("MemoryHigh"))
        oom_kills = _parse_int_prop(props.get("OOMKills")) or 0
        cg_sample, cg_error = _read_cgroup_memory(root, props.get("ControlGroup"))

        after_snapshots[target.instance_id] = {
            "start_count": after_start_count if isinstance(after_start_count, int) else None,
            "n_restarts": after_nrestarts,
            "cgroup_events_high": cg_sample.events_high if cg_sample is not None else None,
            "cgroup_events_oom_kill": (
                cg_sample.events_oom_kill if cg_sample is not None else None
            ),
        }

        unit_issues: list[str] = []
        before_sc = before.get("start_count")
        before_nr = before.get("n_restarts")

        sc_delta = 0
        if (
            not isinstance(before_sc, int)
            or isinstance(before_sc, bool)
            or not isinstance(after_start_count, int)
        ):
            unit_issues.append(
                f"start_count unavailable (before={before_sc!r}, after={after_start_count!r})"
            )
        elif after_start_count != before_sc:
            sc_delta = max(0, after_start_count - before_sc)
            unit_issues.append(
                f"start_count changed during window ({before_sc} -> {after_start_count})"
            )

        nr_delta = 0
        if (
            not isinstance(before_nr, int)
            or isinstance(before_nr, bool)
            or not isinstance(after_nrestarts, int)
        ):
            unit_issues.append(
                f"NRestarts unavailable (before={before_nr!r}, after={after_nrestarts!r})"
            )
        elif after_nrestarts != before_nr:
            nr_delta = max(0, after_nrestarts - before_nr)
            unit_issues.append(
                f"NRestarts changed during window ({before_nr} -> {after_nrestarts})"
            )

        restarts_total += max(sc_delta, nr_delta)

        before_high = before.get("cgroup_events_high")
        before_oom_kill = before.get("cgroup_events_oom_kill")
        verdict = evaluate_memory_verdict(
            sample=cg_sample,
            cgroup_error=cg_error,
            before_events_high=before_high if isinstance(before_high, int) else None,
            before_events_oom_kill=before_oom_kill if isinstance(before_oom_kill, int) else None,
            systemd_mem_current=mem_current,
            systemd_mem_current_raw=props.get("MemoryCurrent"),
            systemd_mem_high=mem_high,
            systemd_mem_high_raw=props.get("MemoryHigh"),
            systemd_result=result_str,
            systemd_oom_kills=oom_kills,
        )
        unit_issues.extend(verdict.issues)

        details[target.instance_id] = {
            "start_count_before": before_sc,
            "start_count_after": after_start_count,
            "n_restarts_before": before_nr,
            "n_restarts_after": after_nrestarts,
            "result": result_str,
            "oom_kills": oom_kills,
            "memory_current": verdict.memory_current,
            "memory_high": mem_high,
            "memory_non_file": verdict.non_file,
            "anon": verdict.anon,
            "file": verdict.file,
            "active_file": verdict.active_file,
            "inactive_file": verdict.inactive_file,
            "file_dirty": verdict.file_dirty,
            "file_writeback": verdict.file_writeback,
            "shmem": verdict.shmem,
            "memory_events_high_delta": verdict.high_delta,
            "memory_events_oom_kill_delta": verdict.oom_kill_delta,
            "memory_check_mode": verdict.mode,
            "memory_fallback_reason": verdict.fallback_reason,
            "issues": unit_issues,
        }
        issues.extend(f"{target.instance_id}: {msg}" for msg in unit_issues)

    return (
        {
            "name": "stability_and_memory",
            "ok": not issues,
            "issues": issues,
            "instances": details,
        },
        restarts_total,
        after_snapshots,
    )


def _run_as_owner(
    uid: int,
    user: str,
    cmd: list[str],
    stdin_data: str,
    *,
    timeout: float | None = 15.0,
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` as ``user`` via ``runuser`` with ``stdin_data`` and an optional timeout."""
    exe = shutil.which("runuser")
    if exe is None:
        return subprocess.CompletedProcess(
            ["runuser", "-u", user, "--", *cmd], 127, "", "command not found: runuser"
        )
    env = {
        **os.environ,
        "XDG_RUNTIME_DIR": f"/run/user/{uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus",
    }
    return subprocess.run(
        [exe, "-u", user, "--", *cmd],
        input=stdin_data,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def _sqlite_owner_runner(
    uid: int,
    user: str,
    cmd: list[str],
    stdin_data: str,
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` as the database owner via ``runuser`` with ``stdin_data`` (15 s timeout)."""
    return _run_as_owner(uid, user, cmd, stdin_data, timeout=15.0)


_DEFAULT_SQLITE_OWNER_RUNNER = _sqlite_owner_runner


def query_sqlite_ro(
    db_path: Path,
    queries: list[dict[str, Any]],
    *,
    runner: SqliteOwnerRunner | None = None,
) -> list[list[list[Any]]]:
    """Execute read-only SQLite queries as the owner of ``db_path`` (never as root).

    When ``os.geteuid()`` differs from the database file owner, delegates the
    read to a subprocess running as that owner so a root process never opens
    ``silvasonic.db`` or creates root-owned WAL sidecar files.
    """
    if not db_path.is_file():
        raise RuntimeError(f"station database not found at {db_path}")
    st = os.stat(db_path)
    db_uid = st.st_uid
    try:
        db_user = pwd.getpwuid(db_uid).pw_name
    except KeyError:
        db_user = str(db_uid)

    euid = os.geteuid()
    if euid != db_uid:
        exec_runner = runner if runner is not None else _sqlite_owner_runner
        payload = json.dumps({"db_path": str(db_path), "queries": queries})
        try:
            proc = exec_runner(
                db_uid, db_user, [sys.executable, "-I", "-c", _SQLITE_RO_HELPER], payload
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"timed out querying {db_path} as {db_user}") from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RuntimeError(f"failed to query {db_path} as {db_user}: {detail}")
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from sqlite reader on {db_path}: {exc}") from exc
        if not isinstance(parsed, list):
            raise RuntimeError(f"unexpected result shape from sqlite reader on {db_path}")
        return parsed

    if euid == 0:
        raise RuntimeError(f"refusing to open root-owned database {db_path} as root")

    uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        results: list[list[list[Any]]] = []
        for query in queries:
            rows = conn.execute(str(query["sql"]), list(query.get("params", []))).fetchall()
            results.append([list(row) for row in rows])
        return results
    finally:
        conn.close()


def _lookup_indexed_sqlite(db_path: Path, raw_paths: list[str]) -> set[str]:
    """Query ``recordings.raw_path`` from SQLite opened strictly read-only as DB owner."""
    if not raw_paths:
        return set()
    queries: list[dict[str, Any]] = []
    chunk_size = 500
    for idx in range(0, len(raw_paths), chunk_size):
        batch = raw_paths[idx : idx + chunk_size]
        placeholders = ",".join("?" for _ in batch)
        queries.append(
            {
                "sql": f"SELECT raw_path FROM recordings WHERE raw_path IN ({placeholders})",
                "params": batch,
            }
        )
    found: set[str] = set()
    for batch_rows in query_sqlite_ro(db_path, queries):
        found.update(str(row[0]) for row in batch_rows)
    return found


def _lookup_indexed_api(
    api_url: str,
    instance_ids: set[str],
    started_times: list[dt.datetime],
) -> dict[str, list[dt.datetime]]:
    """Return the start times that the Station API knows per microphone (read-only)."""
    base = api_url.rstrip("/")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    with opener.open(f"{base}/api/v1/microphones", timeout=10.0) as resp:
        mic_page = json.loads(resp.read().decode("utf-8"))
    hw_to_uuid: dict[str, str] = {}
    for item in mic_page.get("items", []):
        hw = item.get("hardware_id")
        uid = item.get("id")
        if isinstance(hw, str) and isinstance(uid, str):
            hw_to_uuid[hw] = uid

    missing_mics = sorted(inst for inst in instance_ids if inst not in hw_to_uuid)
    if missing_mics:
        raise RuntimeError(
            f"microphone(s) not found in Station API /api/v1/microphones: {', '.join(missing_mics)}"
        )

    earliest = min(started_times) - dt.timedelta(seconds=5)
    latest = max(started_times) + dt.timedelta(seconds=5)
    found: dict[str, list[dt.datetime]] = {inst: [] for inst in instance_ids}
    for inst in sorted(instance_ids):
        mic_uuid = hw_to_uuid[inst]
        cursor: str | None = None
        while True:
            params: dict[str, str] = {
                "microphone_id": mic_uuid,
                "from": earliest.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": latest.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "deleted": "include",
                "limit": "200",
            }
            if cursor:
                params["cursor"] = cursor
            url = f"{base}/api/v1/recordings?{urllib.parse.urlencode(params)}"
            with opener.open(url, timeout=10.0) as resp:
                page = json.loads(resp.read().decode("utf-8"))
            for item in page.get("items", []):
                if str(item.get("microphone_id", "")) != mic_uuid:
                    continue
                ts = item.get("started_at")
                if isinstance(ts, str):
                    found[inst].append(_parse_iso_utc(ts))
            cursor = page.get("next_cursor")
            if not cursor:
                break
    return found


#: How far a row may start from its journal line: the API may cut to whole seconds.
_INDEXED_TOLERANCE = dt.timedelta(seconds=1)


def _reanchor_offsets(entries: list[dict[str, Any]]) -> dict[str, tuple[int, dt.timedelta]]:
    """Return ``{run_id: (at_sequence, offset)}`` from the clock corrections in the journal."""
    offsets: dict[str, tuple[int, dt.timedelta]] = {}
    for entry in entries:
        anchor = entry.get("clock_reanchor")
        if not isinstance(anchor, dict):
            continue
        run_id, seq, offset = (anchor.get(k) for k in ("run_id", "at_sequence", "offset_s"))
        if isinstance(run_id, str) and isinstance(seq, int) and isinstance(offset, int | float):
            with contextlib.suppress(OverflowError, ValueError):
                offsets[run_id] = (seq, dt.timedelta(seconds=offset))
    return offsets


def _has_start_near(known: list[dt.datetime], start: dt.datetime) -> bool:
    """Whether the sorted ``known`` holds a time within the tolerance around ``start``."""
    idx = bisect.bisect_left(known, start - _INDEXED_TOLERANCE)
    return idx < len(known) and known[idx] <= start + _INDEXED_TOLERANCE


def _possible_starts(
    entry: dict[str, Any],
    started: dt.datetime,
    offsets: dict[str, tuple[int, dt.timedelta]],
) -> list[dt.datetime]:
    """Return the times a row of this journal line may carry.

    The Processor moves the rows recorded before the clock was synchronised; the file and
    the journal line keep the time as recorded.
    """
    starts = [started]
    anchor = offsets.get(str(entry.get("run_id")))
    if anchor is not None and int(entry.get("sequence", 0)) < anchor[0]:
        with contextlib.suppress(OverflowError):
            starts.append(started + anchor[1])
    return starts


def _check_indexed(
    data_root_dir: Path,
    targets: list[RecorderTarget],
    *,
    index_grace_s: float,
    db_path: Path | None,
    api_url: str | None,
    reference_now: dt.datetime,
) -> dict[str, Any]:
    """Check 5: every journal line older than ``index_grace_s`` has a ``recordings`` row."""
    cutoff = reference_now - dt.timedelta(seconds=index_grace_s)
    issues: list[str] = []
    source = "api" if api_url else "sqlite_ro"
    checked_count = 0
    missing_all: list[str] = []

    expected_paths: list[tuple[str, str, list[dt.datetime]]] = []
    for target in targets:
        entries, _ = _load_journal_entries(target.workspace_dir)
        offsets = _reanchor_offsets(entries)
        for entry in entries:
            started_dt = _try_parse_iso_utc(entry.get("started_at"))
            raw_info = (entry.get("files") or {}).get("raw")
            if started_dt is None or not isinstance(raw_info, dict):
                continue
            if started_dt <= cutoff:
                raw_name = str(raw_info.get("name", ""))
                rel = f"{target.workspace_name}/data/raw/{raw_name}"
                expected_paths.append(
                    (target.instance_id, rel, _possible_starts(entry, started_dt, offsets))
                )

    checked_count = len(expected_paths)
    if expected_paths:
        try:
            if api_url:
                rows = _lookup_indexed_api(
                    api_url,
                    {item[0] for item in expected_paths},
                    [start for item in expected_paths for start in item[2]],
                )
                known = {inst: sorted(times) for inst, times in rows.items()}
                for inst, rel, starts in expected_paths:
                    if not any(_has_start_near(known[inst], start) for start in starts):
                        missing_all.append(rel)
                        issues.append(f"{inst}: missing recordings row for {rel}")
            else:
                resolved_db = (
                    db_path if db_path is not None else data_root_dir / "database" / "silvasonic.db"
                )
                present = _lookup_indexed_sqlite(resolved_db, [item[1] for item in expected_paths])
                for inst, rel, _ in expected_paths:
                    if rel not in present:
                        missing_all.append(rel)
                        issues.append(f"{inst}: missing recordings row for {rel}")
        except (OSError, RuntimeError, sqlite3.Error, urllib.error.URLError) as exc:
            issues.append(f"failed to read recordings from {source}: {exc}")

    return {
        "name": "indexed",
        "ok": not issues,
        "source": source,
        "index_grace_s": index_grace_s,
        "checked": checked_count,
        "missing": missing_all,
        "issues": issues,
    }


def _generate_tmp_name(filename: str) -> str:
    """Return an unpredictable sibling temporary filename below the data root."""
    return f".{filename}.{secrets.token_hex(12)}.tmp"


def _resolve_base_and_parts(path: Path, data_root_dir: Path | None) -> tuple[Path, list[str], str]:
    """Lexically split ``path`` under ``data_root_dir`` (never calling ``resolve()``)."""
    if data_root_dir is not None:
        try:
            rel = path.relative_to(data_root_dir)
        except ValueError:
            pass
        else:
            if rel.parts:
                return data_root_dir, list(rel.parts[:-1]), rel.parts[-1]
    return path.parent, [], path.name


def _check_rel_part(part: str) -> None:
    if not part or part in (".", "..") or "/" in part or "\x00" in part:
        raise RuntimeError(f"invalid path component {part!r}")


def _open_dir_chain_local(base_dir: Path, rel_parts: list[str]) -> int:
    try:
        st_root = os.lstat(base_dir)
    except OSError as exc:
        raise RuntimeError(f"cannot stat directory {base_dir}: {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode):
        raise RuntimeError(f"refusing symlink directory: {base_dir}")
    cur_fd = os.open(base_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    traversed: list[str] = []
    try:
        for part in rel_parts:
            _check_rel_part(part)
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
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
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _data_root_fs_op(
    base_dir: Path,
    op: dict[str, Any],
    *,
    runner: SqliteOwnerRunner | None = None,
) -> dict[str, Any]:
    """Perform a filesystem mutation below ``base_dir`` strictly as its owner (never as root)."""
    try:
        st = os.lstat(base_dir)
    except OSError as exc:
        raise RuntimeError(f"cannot stat directory {base_dir}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing symlink directory: {base_dir}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"not a directory: {base_dir}")
    owner_uid = st.st_uid
    if owner_uid == 0 and os.geteuid() == 0:
        raise RuntimeError(f"refusing to write below root-owned directory {base_dir} as root")
    try:
        owner_user = pwd.getpwuid(owner_uid).pw_name
    except KeyError:
        owner_user = str(owner_uid)

    euid = os.geteuid()
    if euid != owner_uid:
        exec_runner = runner if runner is not None else _sqlite_owner_runner
        payload = json.dumps({"base_dir": str(base_dir), **op})
        try:
            proc = exec_runner(
                owner_uid, owner_user, [sys.executable, "-I", "-c", _DATA_ROOT_FS_HELPER], payload
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"timed out modifying {base_dir} as {owner_user}") from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RuntimeError(detail)
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid JSON from data-root helper on {base_dir}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"unexpected result from data-root helper on {base_dir}")
        return parsed

    if euid == 0:
        raise RuntimeError(f"refusing to write below {base_dir} as root")

    dir_parts = list(op["dir_parts"])
    filename = str(op["filename"])
    _check_rel_part(filename)
    parent_fd = _open_dir_chain_local(base_dir, dir_parts)
    try:
        joined = "/".join([*dir_parts, filename])
        if op["op"] == "write_file":
            tmp_name = str(op.get("tmp_name") or _generate_tmp_name(filename))
            _check_rel_part(tmp_name)
            mode = int(op.get("mode", 0o644))
            content_bytes = str(op["content"]).encode("utf-8")
            try:
                tgt_st: os.stat_result | None = os.lstat(filename, dir_fd=parent_fd)
            except FileNotFoundError:
                tgt_st = None
            if tgt_st is not None and stat.S_ISLNK(tgt_st.st_mode):
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if tgt_st is not None and not stat.S_ISREG(tgt_st.st_mode):
                raise RuntimeError(f"refusing non-regular target '{joined}' below data root")
            try:
                fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    mode,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                joined_tmp = "/".join([*dir_parts, tmp_name])
                try:
                    tmp_st = os.lstat(tmp_name, dir_fd=parent_fd)
                    if stat.S_ISLNK(tmp_st.st_mode):
                        raise RuntimeError(
                            f"refusing symlink at temporary path '{joined_tmp}' below data root"
                        ) from exc
                except OSError:
                    pass
                raise RuntimeError(
                    f"refusing existing or invalid temporary path '{joined_tmp}' below data root: "
                    f"{exc}"
                ) from exc
            created_tmp = True
            try:
                try:
                    view = memoryview(content_bytes)
                    written = 0
                    while written < len(view):
                        written += os.write(fd, view[written:])
                    os.fchmod(fd, mode)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                try:
                    tgt_st2: os.stat_result | None = os.lstat(filename, dir_fd=parent_fd)
                except FileNotFoundError:
                    tgt_st2 = None
                if tgt_st2 is not None and stat.S_ISLNK(tgt_st2.st_mode):
                    raise RuntimeError(f"refusing symlink target '{joined}' below data root")
                os.replace(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                created_tmp = False
            finally:
                if created_tmp:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name, dir_fd=parent_fd)
            return {"ok": True}
        if op["op"] == "unlink_file":
            src_st = os.lstat(filename, dir_fd=parent_fd)
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular target '{joined}' below data root")
            os.unlink(filename, dir_fd=parent_fd)
            return {"ok": True}
        if op["op"] == "rename_file":
            dst_name = str(op["dst_name"])
            _check_rel_part(dst_name)
            allow_replace = bool(op.get("allow_replace", False))
            src_st = os.lstat(filename, dir_fd=parent_fd)
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink source '{joined}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular source '{joined}' below data root")
            joined_dst = "/".join([*dir_parts, dst_name])
            try:
                dst_st: os.stat_result | None = os.lstat(dst_name, dir_fd=parent_fd)
            except FileNotFoundError:
                dst_st = None
            if dst_st is not None:
                if stat.S_ISLNK(dst_st.st_mode):
                    raise RuntimeError(f"refusing symlink target '{joined_dst}' below data root")
                if not allow_replace:
                    raise RuntimeError(
                        f"refusing existing destination '{joined_dst}' below data root"
                    )
                if not stat.S_ISREG(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing non-regular target '{joined_dst}' below data root"
                    )
            os.replace(filename, dst_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            return {"ok": True}
        raise RuntimeError(f"unsupported data-root op {op['op']!r}")
    finally:
        os.close(parent_fd)


def _atomic_write_text(
    path: Path,
    text: str,
    *,
    data_root_dir: Path | None = None,
    runner: SqliteOwnerRunner | None = None,
) -> None:
    base_dir, dir_parts, filename = _resolve_base_and_parts(path, data_root_dir)
    _data_root_fs_op(
        base_dir,
        {
            "op": "write_file",
            "dir_parts": dir_parts,
            "filename": filename,
            "tmp_name": _generate_tmp_name(filename),
            "content": text,
            "mode": 0o644,
        },
        runner=runner,
    )


def _rename_data_root_file(
    path: Path,
    dst_name: str,
    *,
    data_root_dir: Path | None = None,
    runner: SqliteOwnerRunner | None = None,
    allow_replace: bool = False,
) -> Path:
    base_dir, dir_parts, filename = _resolve_base_and_parts(path, data_root_dir)
    _data_root_fs_op(
        base_dir,
        {
            "op": "rename_file",
            "dir_parts": dir_parts,
            "filename": filename,
            "dst_name": dst_name,
            "allow_replace": allow_replace,
        },
        runner=runner,
    )
    return path.parent / dst_name


def _unlink_data_root_file(
    path: Path,
    *,
    data_root_dir: Path | None = None,
    runner: SqliteOwnerRunner | None = None,
) -> None:
    base_dir, dir_parts, filename = _resolve_base_and_parts(path, data_root_dir)
    _data_root_fs_op(
        base_dir,
        {
            "op": "unlink_file",
            "dir_parts": dir_parts,
            "filename": filename,
        },
        runner=runner,
    )


def _entry_files_verify(target: RecorderTarget, entry: dict[str, Any]) -> tuple[bool, str | None]:
    """Verify raw (and enabled processed) files exist with matching size, SHA-256, and frames."""
    files_obj = entry.get("files")
    if not isinstance(files_obj, dict):
        return False, "missing 'files' object in journal entry"
    streams = ("raw", "processed") if target.processed_enabled else ("raw",)
    for stream in streams:
        finfo = files_obj.get(stream)
        if not isinstance(finfo, dict):
            return False, f"missing '{stream}' file metadata in journal entry"
        fname = finfo.get("name")
        if not _is_safe_segment_filename(fname):
            return False, f"invalid '{stream}' filename in journal entry"
        frames = finfo.get("frames")
        rate = finfo.get("sample_rate_hz")
        expected_size = finfo.get("size_bytes")
        expected_sha = finfo.get("sha256")
        if (
            isinstance(frames, bool)
            or not isinstance(frames, int)
            or frames <= 0
            or isinstance(rate, bool)
            or not isinstance(rate, int)
            or rate <= 0
        ):
            return False, f"invalid frames/sample_rate_hz for {stream}/{fname}"
        if (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size < 1
        ):
            return False, f"invalid size_bytes for {stream}/{fname}"
        if not isinstance(expected_sha, str) or not expected_sha:
            return False, f"missing sha256 for {stream}/{fname}"
        fpath = target.workspace_dir / "data" / stream / fname
        if not fpath.is_file():
            return False, f"file {stream}/{fname} missing on disk"
        actual_size = fpath.stat().st_size
        if actual_size != expected_size:
            return (
                False,
                f"file {stream}/{fname} size mismatch "
                f"(journal={expected_size}, disk={actual_size})",
            )
        actual_sha = _sha256_file(fpath)
        if actual_sha != expected_sha.lower():
            return (
                False,
                f"file {stream}/{fname} sha256 mismatch "
                f"(journal={expected_sha}, disk={actual_sha})",
            )
    return True, None


def _entry_files_exist(target: RecorderTarget, entry: dict[str, Any]) -> bool:
    """Return True iff the raw (and enabled processed) files verify against ``entry``."""
    ok, _ = _entry_files_verify(target, entry)
    return ok


def _run_fault_sigkill(
    root: Path,
    runtime_dir: Path,
    release_id: str,
    target: RecorderTarget,
    timeout_override: float | None,
) -> dict[str, Any]:
    """Kill MainPID once via SIGKILL; verify restart, rescued segment, and cross-run gap."""
    issues: list[str] = []
    props = _systemctl_show(target.unit, ["MainPID", "RestartUSec"])
    old_pid = _parse_int_prop(props.get("MainPID")) or 0
    if old_pid <= 0:
        return {
            "name": "fault_sigkill",
            "ok": False,
            "issues": [f"{target.instance_id}: no valid MainPID to kill"],
        }

    restart_delay_s = _parse_systemd_duration_s(props.get("RestartUSec", ""), default=5.0)
    max_cross_run_gap_s = restart_delay_s + 10.0
    restart_wait_s = timeout_override if timeout_override is not None else max_cross_run_gap_s
    gap_wait_s = float(target.segment_duration_s) + 10.0

    before_status, _ = _read_status(runtime_dir, target.instance_id)
    before_sc = _extract_start_count(before_status)
    if before_sc is None:
        return {
            "name": "fault_sigkill",
            "ok": False,
            "instance_id": target.instance_id,
            "issues": [
                f"{target.instance_id}: missing or invalid recorder.start_count "
                "in status.json before SIGKILL"
            ],
        }
    before_entries, _ = _load_journal_entries(target.workspace_dir)
    before_stems = {str(e.get("segment")) for e in before_entries}
    before_run_ids = {str(e.get("run_id")) for e in before_entries if e.get("run_id")}
    kill_utc = dt.datetime.now(dt.UTC)

    try:
        os.kill(old_pid, signal.SIGKILL)
    except OSError as exc:
        return {
            "name": "fault_sigkill",
            "ok": False,
            "issues": [f"failed to send SIGKILL to pid {old_pid}: {exc}"],
        }

    restart_deadline = time.monotonic() + restart_wait_s
    gap_deadline: float | None = None
    restarted_ok = False
    new_pid = 0
    rescued = False
    rescue_error: str | None = None
    next_entry_seen = False
    gap_ok = False
    gap_error: str | None = None
    cross_run_gap_s: float | None = None

    while True:
        active = _systemctl_is_active(target.unit)
        cur_props = _systemctl_show(target.unit, ["MainPID"])
        cur_pid = _parse_int_prop(cur_props.get("MainPID")) or 0
        exe_ok = _exe_in_release(root, _read_proc_exe(root, cur_pid), release_id)
        doc, _ = _read_status(runtime_dir, target.instance_id)
        rec = doc.get("recorder") if isinstance(doc, dict) else None
        cur_sc = _extract_start_count(doc)
        state = rec.get("state") if isinstance(rec, dict) else None

        if (
            not restarted_ok
            and active
            and cur_pid > 0
            and cur_pid != old_pid
            and exe_ok
            and state == "recording"
            and cur_sc is not None
            and cur_sc > before_sc
        ):
            restarted_ok = True
            new_pid = cur_pid
            gap_deadline = max(restart_deadline, time.monotonic() + gap_wait_s)

        after_entries, _ = _load_journal_entries(target.workspace_dir)

        # 1. Identify the rescued segment from the killed run.
        rescued_idx: int | None = None
        rescued_entry: dict[str, Any] | None = None
        for idx, entry in enumerate(after_entries):
            if str(entry.get("segment")) in before_stems:
                continue
            if before_run_ids:
                if str(entry.get("run_id")) in before_run_ids:
                    rescued_idx = idx
                    rescued_entry = entry
            else:
                started_raw = entry.get("started_at")
                if isinstance(started_raw, str):
                    try:
                        if _parse_iso_utc(started_raw) <= kill_utc:
                            rescued_idx = idx
                            rescued_entry = entry
                    except ValueError as _exc:
                        continue

        rescued = False
        rescue_error = None
        next_entry_seen = False
        gap_ok = False
        gap_error = None
        cross_run_gap_s = None

        if rescued_entry is not None and rescued_idx is not None:
            rescued_ok_files, r_err = _entry_files_verify(target, rescued_entry)
            if rescued_ok_files:
                rescued = True
            else:
                rescue_error = r_err

            # 2 & 3. Inspect the next journal line after the rescued segment.
            if rescued_idx + 1 < len(after_entries):
                next_entry = after_entries[rescued_idx + 1]
                if str(next_entry.get("segment")) not in before_stems:
                    next_entry_seen = True
                    killed_run_id = str(rescued_entry.get("run_id", ""))
                    next_run_id = str(next_entry.get("run_id", ""))
                    next_seq = next_entry.get("sequence")
                    next_files_ok, next_files_err = _entry_files_verify(target, next_entry)

                    if (
                        not next_run_id
                        or next_run_id == killed_run_id
                        or next_run_id in before_run_ids
                    ):
                        gap_error = (
                            f"post-restart journal line did not start a new run_id "
                            f"(killed={killed_run_id!r}, next={next_run_id!r})"
                        )
                    elif isinstance(next_seq, bool) or next_seq != 0:
                        gap_error = (
                            f"post-restart run first line must have sequence 0, got {next_seq!r}"
                        )
                    elif not next_files_ok:
                        gap_error = (
                            f"post-restart segment files failed verification: {next_files_err}"
                        )
                    else:
                        rescued_raw = (rescued_entry.get("files") or {}).get("raw") or {}
                        try:
                            rescued_start = _parse_iso_utc(str(rescued_entry["started_at"]))
                            rescued_dur_s = int(rescued_raw["frames"]) / int(
                                rescued_raw["sample_rate_hz"]
                            )
                            killed_end = rescued_start + dt.timedelta(seconds=rescued_dur_s)
                            next_start = _parse_iso_utc(str(next_entry["started_at"]))
                            cross_run_gap_s = round((next_start - killed_end).total_seconds(), 3)
                        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
                            gap_error = f"cannot compute cross_run_gap_s from journal: {exc}"
                        else:
                            if cross_run_gap_s <= 0.0:
                                gap_error = f"cross_run_gap_s ({cross_run_gap_s:.3f}s) must be > 0"
                            elif cross_run_gap_s >= max_cross_run_gap_s:
                                gap_error = (
                                    f"cross_run_gap_s ({cross_run_gap_s:.3f}s) >= "
                                    f"RestartUSec + 10s ({max_cross_run_gap_s:.1f}s)"
                                )
                            else:
                                gap_ok = True

        if restarted_ok and next_entry_seen:
            break

        now_mono = time.monotonic()
        if not (restarted_ok and rescued):
            if now_mono >= restart_deadline:
                break
        elif gap_deadline is not None and now_mono >= gap_deadline:
            break
        time.sleep(0.1)

    if not restarted_ok:
        issues.append(
            f"unit did not return to recording with a new MainPID within {restart_wait_s:.1f}s"
        )
    if not rescued:
        if rescue_error:
            issues.append(f"rescued segment failed verification after SIGKILL: {rescue_error}")
        else:
            issues.append("no rescued segment with journal line found after SIGKILL")
    if not gap_ok:
        if gap_error:
            issues.append(gap_error)
        else:
            issues.append("no post-restart new-run journal line observed after SIGKILL")

    return {
        "name": "fault_sigkill",
        "ok": not issues,
        "instance_id": target.instance_id,
        "old_pid": old_pid,
        "new_pid": new_pid,
        "wait_limit_s": restart_wait_s,
        "gap_wait_limit_s": gap_wait_s,
        "max_cross_run_gap_s": max_cross_run_gap_s,
        "cross_run_gap_s": cross_run_gap_s,
        "rescued": rescued,
        "gap_recorded": gap_ok,
        "issues": issues,
    }


def _run_fault_config_change(
    runtime_dir: Path,
    target: RecorderTarget,
    timeout_s: float,
) -> dict[str, Any]:
    """Rewrite config with bumped revision, verify in-place reload (same start_count), restore."""
    original_text = target.config_path.read_text(encoding="utf-8")
    original_doc = json.loads(original_text)
    before_status, _ = _read_status(runtime_dir, target.instance_id)
    before_sc = _extract_start_count(before_status)
    if before_sc is None:
        return {
            "name": "fault_config_change",
            "ok": False,
            "instance_id": target.instance_id,
            "issues": [
                f"{target.instance_id}: missing or invalid recorder.start_count "
                "in status.json before config-change"
            ],
        }
    orig_rev = int(original_doc["revision"])
    bumped_rev = orig_rev + 1
    issues: list[str] = []
    may_have_written = False
    written = False
    restored_file = False

    handled_signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_handlers: dict[int, Any] = {}
    interrupted_signum: int | None = None

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted_signum
        if interrupted_signum is None:
            interrupted_signum = signum

    if is_main_thread:
        for sig in handled_signals:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

    try:
        updated = dict(original_doc)
        updated["revision"] = bumped_rev
        may_have_written = True
        if is_main_thread:
            signal.pthread_sigmask(signal.SIG_BLOCK, handled_signals)
        try:
            _atomic_write_text(
                target.config_path,
                json.dumps(updated, indent=2) + "\n",
                data_root_dir=target.data_root_dir,
            )
            written = True
        finally:
            if is_main_thread:
                signal.pthread_sigmask(signal.SIG_UNBLOCK, handled_signals)

        deadline = time.monotonic() + timeout_s
        applied = False
        while interrupted_signum is None and time.monotonic() < deadline:
            doc, _ = _read_status(runtime_dir, target.instance_id)
            if interrupted_signum is not None:
                break
            rec = doc.get("recorder") if isinstance(doc, dict) else None
            if (
                isinstance(rec, dict)
                and rec.get("state") == "recording"
                and rec.get("config_revision") == bumped_rev
            ):
                cur_sc = _extract_start_count(doc)
                if cur_sc != before_sc:
                    issues.append(f"start_count changed on config change ({before_sc} -> {cur_sc})")
                applied = True
                break
            if interrupted_signum is not None:
                break
            time.sleep(0.05)

        if interrupted_signum is None and not applied:
            issues.append(f"config revision {bumped_rev} not applied within {timeout_s:.1f}s")
    finally:
        if is_main_thread:
            for sig in handled_signals:
                signal.signal(sig, signal.SIG_IGN)
        try:
            needs_restore = written
            if not needs_restore and may_have_written:
                try:
                    needs_restore = _read_config_text(target.config_path) != original_text
                except (OSError, RuntimeError) as _exc:
                    needs_restore = True
            if needs_restore and not restored_file:
                _atomic_write_text(
                    target.config_path, original_text, data_root_dir=target.data_root_dir
                )
                restored_file = True
        finally:
            if is_main_thread:
                for sig, prev in prev_handlers.items():
                    signal.signal(sig, prev)

    if interrupted_signum is not None:
        raise SystemExit(128 + interrupted_signum)

    # Wait for restored original revision to take effect.
    deadline = time.monotonic() + timeout_s
    restored = False
    while time.monotonic() < deadline:
        doc, _ = _read_status(runtime_dir, target.instance_id)
        rec = doc.get("recorder") if isinstance(doc, dict) else None
        if (
            isinstance(rec, dict)
            and rec.get("state") == "recording"
            and rec.get("config_revision") == orig_rev
        ):
            cur_sc = _extract_start_count(doc)
            if cur_sc != before_sc:
                issues.append(f"start_count changed on config restore ({before_sc} -> {cur_sc})")
            restored = True
            break
        time.sleep(0.05)

    if not restored:
        issues.append(f"original config revision {orig_rev} not restored within {timeout_s:.1f}s")

    return {
        "name": "fault_config_change",
        "ok": not issues,
        "instance_id": target.instance_id,
        "issues": issues,
    }


def _run_fault_config_remove(
    runtime_dir: Path,
    target: RecorderTarget,
    timeout_s: float,
) -> dict[str, Any]:
    """Move config aside on disk (as owner), expect finalised segment + standby, restore, resume."""
    before_entries, _ = _load_journal_entries(target.workspace_dir)
    before_stems = {str(e.get("segment")) for e in before_entries}
    issues: list[str] = []

    ts = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    aside_name = f"{target.config_path.name}.accept-fault.{ts}.{secrets.token_hex(6)}"
    aside_path = target.config_path.parent / aside_name
    may_have_moved = False
    moved_aside = False
    restored_file = False

    handled_signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_handlers: dict[int, Any] = {}
    entered_standby = False
    finalised = False
    config_reappeared = False
    interrupted_signum: int | None = None

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted_signum
        if interrupted_signum is None:
            interrupted_signum = signum

    if is_main_thread:
        for sig in handled_signals:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

    try:
        may_have_moved = True
        if is_main_thread:
            signal.pthread_sigmask(signal.SIG_BLOCK, handled_signals)
        try:
            aside_path = _rename_data_root_file(
                target.config_path,
                aside_name,
                data_root_dir=target.data_root_dir,
                allow_replace=False,
            )
            moved_aside = True
        finally:
            if is_main_thread:
                signal.pthread_sigmask(signal.SIG_UNBLOCK, handled_signals)
        deadline = time.monotonic() + timeout_s
        while interrupted_signum is None and time.monotonic() < deadline:
            doc, _ = _read_status(runtime_dir, target.instance_id)
            if interrupted_signum is not None:
                break
            rec = doc.get("recorder") if isinstance(doc, dict) else None
            if (
                isinstance(rec, dict)
                and rec.get("state") == "standby"
                and rec.get("reason") == "no_config"
            ):
                entered_standby = True
            after_entries, _ = _load_journal_entries(target.workspace_dir)
            if interrupted_signum is not None:
                break
            if any(
                str(e.get("segment")) not in before_stems and _entry_files_exist(target, e)
                for e in after_entries
            ):
                finalised = True
            if interrupted_signum is not None:
                break
            if entered_standby and finalised:
                break
            if not entered_standby and os.path.lexists(target.config_path):
                config_reappeared = True
                break
            time.sleep(0.05)

        if interrupted_signum is None:
            if config_reappeared:
                issues.append(
                    f"{target.config_path.name} reappeared on disk before recorder entered "
                    "standby(no_config) (a running Controller rewrites removed configs within "
                    "~1s); stop the Controller before running --fault config-remove"
                )
            else:
                if not entered_standby:
                    issues.append(
                        f"recorder did not enter standby(no_config) within {timeout_s:.1f}s "
                        "after removal"
                    )
                if not finalised:
                    issues.append(
                        f"open segment was not finalised to journal within {timeout_s:.1f}s "
                        "after removal"
                    )
    finally:
        if is_main_thread:
            for sig in handled_signals:
                signal.signal(sig, signal.SIG_IGN)
        try:
            needs_restore = moved_aside or (may_have_moved and os.path.lexists(aside_path))
            if needs_restore and not restored_file:
                keep_reappeared = False
                if config_reappeared and os.path.lexists(target.config_path):
                    try:
                        current_doc = json.loads(_read_config_text(target.config_path))
                        keep_reappeared = isinstance(current_doc, dict)
                    except (OSError, RuntimeError, ValueError) as _exc:
                        keep_reappeared = False
                if keep_reappeared:
                    _unlink_data_root_file(aside_path, data_root_dir=target.data_root_dir)
                else:
                    _rename_data_root_file(
                        aside_path,
                        target.config_path.name,
                        data_root_dir=target.data_root_dir,
                        allow_replace=True,
                    )
                restored_file = True
        finally:
            if is_main_thread:
                for sig, prev in prev_handlers.items():
                    signal.signal(sig, prev)

    if interrupted_signum is not None:
        raise SystemExit(128 + interrupted_signum)

    if not config_reappeared:
        deadline = time.monotonic() + timeout_s
        resumed = False
        while time.monotonic() < deadline:
            doc, _ = _read_status(runtime_dir, target.instance_id)
            rec = doc.get("recorder") if isinstance(doc, dict) else None
            if isinstance(rec, dict) and rec.get("state") == "recording":
                resumed = True
                break
            time.sleep(0.05)

        if not resumed:
            issues.append(
                f"recorder did not resume recording within {timeout_s:.1f}s after config restore"
            )

    return {
        "name": "fault_config_remove",
        "ok": not issues,
        "instance_id": target.instance_id,
        "finalised": finalised,
        "config_reappeared": config_reappeared,
        "issues": issues,
    }


def _run_fault_usb_unbind(
    root: Path,
    runtime_dir: Path,
    target: RecorderTarget,
    usb_device: str,
    timeout_s: float,
) -> dict[str, Any]:
    """Root-only USB unbind/rebind fault check scoped under ``root``."""
    unbind_path = _under_root(root, "/sys/bus/usb/drivers/usb/unbind")
    bind_path = _under_root(root, "/sys/bus/usb/drivers/usb/bind")
    issues: list[str] = []
    unbound = False
    rebound = False

    handled_signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_handlers: dict[int, Any] = {}
    interrupted_signum: int | None = None

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted_signum
        if interrupted_signum is None:
            interrupted_signum = signum

    if is_main_thread:
        for sig in handled_signals:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

    try:
        if is_main_thread:
            signal.pthread_sigmask(signal.SIG_BLOCK, handled_signals)
        try:
            try:
                unbind_path.write_text(usb_device, encoding="utf-8")
                unbound = True
            except OSError as exc:
                issues.append(f"failed to unbind USB device {usb_device!r} at {unbind_path}: {exc}")
        finally:
            if is_main_thread:
                signal.pthread_sigmask(signal.SIG_UNBLOCK, handled_signals)

        if unbound:
            deadline = time.monotonic() + timeout_s
            missing_seen = False
            while interrupted_signum is None and time.monotonic() < deadline:
                doc, _ = _read_status(runtime_dir, target.instance_id)
                if interrupted_signum is not None:
                    break
                rec = doc.get("recorder") if isinstance(doc, dict) else None
                if (
                    isinstance(rec, dict)
                    and rec.get("state") == "standby"
                    and rec.get("reason") == "device_missing"
                ):
                    missing_seen = True
                    break
                if interrupted_signum is not None:
                    break
                time.sleep(0.1)
            if interrupted_signum is None and not missing_seen:
                issues.append(
                    f"recorder did not enter standby(device_missing) within {timeout_s:.1f}s"
                )
    finally:
        if is_main_thread:
            for sig in handled_signals:
                signal.signal(sig, signal.SIG_IGN)
        try:
            if unbound and not rebound:
                try:
                    bind_path.write_text(usb_device, encoding="utf-8")
                    rebound = True
                except OSError as exc:
                    issues.append(
                        f"failed to rebind USB device {usb_device!r} at {bind_path}: {exc}"
                    )
        finally:
            if is_main_thread:
                for sig, prev in prev_handlers.items():
                    signal.signal(sig, prev)

    if interrupted_signum is not None:
        raise SystemExit(128 + interrupted_signum)

    if unbound:
        deadline = time.monotonic() + timeout_s
        resumed = False
        while time.monotonic() < deadline:
            doc, _ = _read_status(runtime_dir, target.instance_id)
            rec = doc.get("recorder") if isinstance(doc, dict) else None
            if isinstance(rec, dict) and rec.get("state") == "recording":
                resumed = True
                break
            time.sleep(0.1)
        if not resumed:
            issues.append(
                f"recorder did not resume recording within {timeout_s:.1f}s after USB rebind"
            )

    return {
        "name": "fault_usb_unbind",
        "ok": not issues,
        "usb_device": usb_device,
        "issues": issues,
    }


def _run_core_round(
    *,
    root: Path,
    data_root_dir: Path,
    runtime_dir: Path,
    release_id: str,
    release_dir: Path,
    targets: list[RecorderTarget],
    window_s: float,
    window_start: dt.datetime | None,
    window_end: dt.datetime | None,
    index_grace_s: float,
    db_path: Path | None,
    api_url: str | None,
    baseline_snapshots: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, dict[str, Any]]]:
    """Run checks 1 to 5 once and return ``(checks_list, round_totals, after_snapshots)``."""
    # Pre-window snapshots
    before_snapshots: dict[str, dict[str, Any]] = {}
    before_files: dict[str, dict[str, set[str]]] = {}
    before_stems: dict[str, set[str]] = {}
    before_mono: dict[str, float] = {}

    for target in targets:
        # Snapshot in reverse write order (journal -> processed -> raw) before
        # `systemctl show` so a healthy segment promoted mid-snapshot cannot
        # enter `before_stems` while missing from `before_files`.
        before_mono[target.instance_id] = time.monotonic()
        entries, _ = _load_journal_entries(target.workspace_dir)
        before_stems[target.instance_id] = {str(e.get("segment")) for e in entries}
        before_files[target.instance_id] = {
            "processed": (
                _list_audio_files(target.workspace_dir, "processed")
                if target.processed_enabled
                else set()
            ),
            "raw": _list_audio_files(target.workspace_dir, "raw"),
        }
        doc, _ = _read_status(runtime_dir, target.instance_id)
        rec = doc.get("recorder") if isinstance(doc, dict) else None
        props = _systemctl_show(target.unit, ["NRestarts", "ControlGroup"])
        before_high, before_oom_kill = _read_cgroup_events(root, props.get("ControlGroup"))
        sc = rec.get("start_count") if isinstance(rec, dict) else None
        before_snapshots[target.instance_id] = {
            "start_count": sc if isinstance(sc, int) and not isinstance(sc, bool) else None,
            "n_restarts": _parse_int_prop(props.get("NRestarts")),
            "cgroup_events_high": before_high,
            "cgroup_events_oom_kill": before_oom_kill,
        }

    live_start_utc = dt.datetime.now(dt.UTC)
    is_live_window = window_start is None or window_end is None
    if window_start is None and window_s > 0:
        time.sleep(window_s)
    effective_window_start = window_start if window_start is not None else live_start_utc

    check_1 = _check_unit_and_status(root, runtime_dir, release_id, targets)

    # Check 2: segments, journal, checksums, and frame arithmetic
    c2_issues: list[str] = []
    c2_instances: dict[str, Any] = {}
    verified_paths_by_instance: dict[str, list[Path]] = {}
    round_segments = 0
    round_frames_lost = 0

    for target in targets:
        if window_start is not None and window_end is not None:
            target_wall_s = (window_end - window_start).total_seconds()
            win_files: dict[str, set[str]] = {}
            for stream in ("raw", "processed") if target.processed_enabled else ("raw",):
                all_f = _list_audio_files(target.workspace_dir, stream)
                selected: set[str] = set()
                for fname in all_f:
                    ts = _parse_segment_filename_ts(fname)
                    if ts is not None and window_start <= ts < window_end:
                        selected.add(fname)
                win_files[stream] = selected
            entries, parse_errors = _load_journal_entries(target.workspace_dir)
            win_entries = [
                e
                for e in entries
                if (st_dt := _try_parse_iso_utc(e.get("started_at"))) is not None
                and window_start <= st_dt < window_end
            ]
        else:
            # Snapshot in write order (raw -> processed -> journal) so a healthy
            # segment promoted while journal files are read cannot appear in
            # `win_files` without its matching journal entry.
            after_raw = _list_audio_files(target.workspace_dir, "raw")
            after_processed = (
                _list_audio_files(target.workspace_dir, "processed")
                if target.processed_enabled
                else set()
            )
            entries, parse_errors = _load_journal_entries(target.workspace_dir)
            target_wall_s = max(0.0, time.monotonic() - before_mono[target.instance_id])
            before_stem_set = before_stems[target.instance_id]
            win_entries = [e for e in entries if str(e.get("segment")) not in before_stem_set]
            win_files = {
                "raw": {
                    fname
                    for fname in (after_raw - before_files[target.instance_id]["raw"])
                    if Path(fname).stem not in before_stem_set
                },
            }
            if target.processed_enabled:
                win_files["processed"] = {
                    fname
                    for fname in (after_processed - before_files[target.instance_id]["processed"])
                    if Path(fname).stem not in before_stem_set
                }
            # Close the micro-race where audio files were promoted before the journal
            # append flushed: pause briefly and re-read the journal once before failing.
            journal_stems = {str(e.get("segment")) for e in win_entries}
            file_stems = {Path(fname).stem for fname in win_files["raw"]}
            if target.processed_enabled:
                file_stems |= {Path(fname).stem for fname in win_files["processed"]}
            if file_stems - journal_stems:
                time.sleep(_JOURNAL_RETRY_PAUSE_S)
                entries, parse_errors = _load_journal_entries(target.workspace_dir)
                win_entries = [e for e in entries if str(e.get("segment")) not in before_stem_set]

        t_issues, t_summary, t_paths = _evaluate_window_for_target(
            target,
            window_entries=win_entries,
            window_files=win_files,
            wall_s=target_wall_s,
            window_start=effective_window_start,
            journal_parse_errors=parse_errors,
            is_live_window=is_live_window,
        )
        c2_instances[target.instance_id] = t_summary
        verified_paths_by_instance[target.instance_id] = t_paths
        c2_issues.extend(f"{target.instance_id}: {msg}" for msg in t_issues)
        round_segments += t_summary["segments"]
        round_frames_lost += t_summary["frames_lost"]

    check_2 = {
        "name": "window_segments_and_journal",
        "ok": not c2_issues,
        "issues": c2_issues,
        "instances": c2_instances,
    }

    check_3 = _check_recorder_verify(release_dir, targets, verified_paths_by_instance)
    stability_baseline = baseline_snapshots if baseline_snapshots is not None else before_snapshots
    check_4, restarts_delta, after_snapshots = _check_stability_and_memory(
        root, runtime_dir, targets, stability_baseline
    )
    check_5 = _check_indexed(
        data_root_dir,
        targets,
        index_grace_s=index_grace_s,
        db_path=db_path,
        api_url=api_url,
        reference_now=dt.datetime.now(dt.UTC),
    )

    return (
        [check_1, check_2, check_3, check_4, check_5],
        {
            "segments": round_segments,
            "frames_lost": round_frames_lost,
            "restarts": restarts_delta,
        },
        after_snapshots,
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for ``deploy/native/accept_recorder.py``."""
    parser = argparse.ArgumentParser(
        prog="accept_recorder.py",
        description="Automated acceptance check for the native Silvasonic Rust Recorder.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("/"),
        help="Root filesystem prefix (default: /).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to station.env (default: <root>/etc/silvasonic/station.env).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        action="append",
        default=None,
        help="Restrict checks to specific recorder config JSON file(s).",
    )
    parser.add_argument(
        "--window",
        type=float,
        default=120.0,
        help="Observation window length in seconds (default: 120).",
    )
    parser.add_argument(
        "--window-start",
        default=None,
        help="Optional UTC RFC 3339 start for evaluating an existing window without sleeping.",
    )
    parser.add_argument(
        "--window-end",
        default=None,
        help="Optional UTC RFC 3339 end paired with --window-start.",
    )
    parser.add_argument(
        "--index-grace",
        type=float,
        default=600.0,
        help="Grace seconds before a journal line must appear in recordings (default: 600).",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help=(
            "Override read-only SQLite database path (default: <data-root>/database/silvasonic.db)."
        ),
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="Optional Station API base URL to query recordings instead of read-only SQLite.",
    )
    parser.add_argument(
        "--fault",
        action="append",
        choices=("sigkill", "config-change", "config-remove"),
        default=[],
        help="Fault-injection check to execute after the core checks (repeatable).",
    )
    parser.add_argument(
        "--fault-timeout",
        type=float,
        default=None,
        help="Override timeout in seconds for fault-injection checks.",
    )
    parser.add_argument(
        "--fault-usb-unbind",
        default=None,
        help="Root-only fault: unbind and rebind a USB sysfs device ID (refuses without root).",
    )
    parser.add_argument(
        "--soak",
        type=float,
        default=None,
        help="Repeat checks 1 to 5 every 5 minutes for the given number of hours.",
    )
    parser.add_argument(
        "--soak-interval",
        type=float,
        default=300.0,
        help="Seconds between soak rounds (default: 300).",
    )
    parser.add_argument(
        "--soak-rounds",
        type=int,
        default=None,
        help="Optional explicit number of soak rounds (overrides duration calculation).",
    )
    return parser


_STAGE_HINT = (
    "stage accept_recorder.py in a root-owned directory first: "
    "sudo install -d -m 0700 /root/silvasonic-release && "
    "sudo install -m 0644 accept_recorder.py /root/silvasonic-release/ && "
    "sudo python3 -I /root/silvasonic-release/accept_recorder.py ..."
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
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(
            f"cannot inspect {label} ({path}) when running as root: {exc}; {_STAGE_HINT}"
        ) from exc
    if stat.S_ISLNK(lst.st_mode) and lst.st_uid != 0:
        raise RuntimeError(
            f"refusing non-root symlink for {label} ({path}, uid={lst.st_uid}); {_STAGE_HINT}"
        )
    try:
        st = os.stat(path)
    except OSError as exc:
        raise RuntimeError(
            f"cannot inspect {label} ({path}) when running as root: {exc}; {_STAGE_HINT}"
        ) from exc
    if st.st_uid != 0 or (st.st_mode & 0o022) != 0:
        raise RuntimeError(
            f"refusing {label} ({path}) writable by non-root "
            f"(uid={st.st_uid}, mode={oct(st.st_mode & 0o7777)}); {_STAGE_HINT}"
        )
    for directory in _ancestor_dirs(path):
        try:
            dir_lst = os.lstat(directory)
            dir_st = os.stat(directory)
        except OSError as exc:
            raise RuntimeError(
                f"cannot inspect directory for {label} ({directory}): {exc}; {_STAGE_HINT}"
            ) from exc
        if stat.S_ISLNK(dir_lst.st_mode) and dir_lst.st_uid != 0:
            raise RuntimeError(
                f"refusing non-root symlink directory {directory} for {label} "
                f"(uid={dir_lst.st_uid}); {_STAGE_HINT}"
            )
        if dir_st.st_uid != 0 or (dir_st.st_mode & 0o022) != 0:
            raise RuntimeError(
                f"refusing {label} in directory {directory} writable by non-root "
                f"(uid={dir_st.st_uid}, mode={oct(dir_st.st_mode & 0o7777)}); {_STAGE_HINT}"
            )


def _verify_root_config_path(cfg_path: Path, data_root_dir: Path) -> None:
    """Validate ``--config`` when running as root.

    Allows a regular, non-symlink live station config directly inside
    ``<data-root>/config/recorder/`` owned by the data root's owner (required for
    root-only ``--fault-usb-unbind`` on multi-microphone stations), while refusing
    symlinks anywhere along that path and requiring root-only ownership for any
    ``--config`` outside ``<data-root>/config/recorder/``.
    """
    if os.geteuid() != 0:
        return
    try:
        lst = os.lstat(cfg_path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(
            f"cannot inspect --config ({cfg_path}) when running as root: {exc}; {_STAGE_HINT}"
        ) from exc
    if stat.S_ISLNK(lst.st_mode):
        raise RuntimeError(
            f"refusing symlink --config ({cfg_path}, uid={lst.st_uid}); {_STAGE_HINT}"
        )

    live_cfg_dir = data_root_dir / "config" / "recorder"
    same_parent = os.path.normpath(os.fspath(cfg_path.parent)) == os.path.normpath(
        os.fspath(live_cfg_dir)
    )
    if same_parent:
        # Verify none of data_root, config, or recorder is a symlink.
        cur = data_root_dir
        dr_uid: int | None = None
        dr_gid: int | None = None
        for idx, part in enumerate(("", "config", "recorder")):
            if part:
                cur = cur / part
            try:
                p_st = os.lstat(cur)
            except OSError as exc:
                raise RuntimeError(
                    f"cannot inspect live config directory {cur} when running as root: {exc}"
                ) from exc
            if stat.S_ISLNK(p_st.st_mode):
                raise RuntimeError(f"refusing symlink directory {cur} for --config ({cfg_path})")
            if not stat.S_ISDIR(p_st.st_mode):
                raise RuntimeError(f"not a directory: {cur}")
            if idx == 0:
                dr_uid = p_st.st_uid
                dr_gid = p_st.st_gid
        if not stat.S_ISREG(lst.st_mode):
            raise RuntimeError(f"refusing non-regular --config ({cfg_path})")
        world_writable = (lst.st_mode & 0o002) != 0
        foreign_group_writable = (lst.st_mode & 0o020) != 0 and lst.st_gid != dr_gid
        if (
            dr_uid is not None
            and lst.st_uid in (0, dr_uid)
            and not world_writable
            and not foreign_group_writable
        ):
            return
        raise RuntimeError(
            f"refusing --config ({cfg_path}) with unexpected owner/mode "
            f"(uid={lst.st_uid}, mode={oct(lst.st_mode & 0o7777)}); {_STAGE_HINT}"
        )

    _verify_root_only_writable(cfg_path, label="--config")


def _verify_root_live_config_dir(data_root_dir: Path) -> list[Path]:
    """Validate live ``<data-root>/config/recorder/*.json`` when running as root.

    Used when ``--config`` is omitted. Refuses symlinks anywhere along
    ``<data-root>/config/recorder`` or on any ``.json`` entry inside it, and
    enforces ``_verify_root_config_path`` on every discovered config before read.
    """
    cur = data_root_dir
    for idx, part in enumerate(("", "config", "recorder")):
        if part:
            cur = cur / part
        try:
            p_st = os.lstat(cur)
        except FileNotFoundError:
            if idx == 0:
                raise RuntimeError(f"data root does not exist: {cur}") from None
            return []
        except OSError as exc:
            raise RuntimeError(
                f"cannot inspect live config directory {cur} when running as root: {exc}"
            ) from exc
        if stat.S_ISLNK(p_st.st_mode):
            raise RuntimeError(f"refusing symlink directory {cur} when running as root")
        if not stat.S_ISDIR(p_st.st_mode):
            raise RuntimeError(f"not a directory: {cur}")

    discovered: list[Path] = []
    with os.scandir(cur) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".json"):
            continue
        entry_path = Path(entry.path)
        _verify_root_config_path(entry_path, data_root_dir)
        discovered.append(entry_path)
    return discovered


def _run_main(args: argparse.Namespace) -> int:
    """Execute the acceptance CLI with validated arguments."""
    try:
        _verify_root_only_writable(Path(__file__), label="accept_recorder.py")
    except RuntimeError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "checks": []}, indent=2))
        return EXIT_FAIL

    if args.fault_usb_unbind is not None and os.geteuid() != 0:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "--fault-usb-unbind requires root privileges; refusing to run",
                    "checks": [],
                },
                indent=2,
            )
        )
        return EXIT_FAIL

    try:
        data_root_str, runtime_path_str = _read_station_env(args.root, args.env_file)
        data_root_dir = _under_root(args.root, data_root_str)
        if args.config:
            for cfg_path in args.config:
                _verify_root_config_path(cfg_path, data_root_dir)
        elif os.geteuid() == 0:
            _verify_root_live_config_dir(data_root_dir)
        release_id, release_dir = _resolve_current_release(args.root)
        runtime_dir = _under_root(args.root, runtime_path_str)
        targets = _load_targets(data_root_dir, args.config)
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc), "checks": []}, indent=2))
        return EXIT_FAIL

    if not targets:
        print(
            json.dumps(
                {
                    "ok": False,
                    "release_id": release_id,
                    "error": (
                        "no recorder configuration files found under "
                        f"{data_root_dir / 'config' / 'recorder'}"
                    ),
                    "checks": [
                        {
                            "name": "configs_present",
                            "ok": False,
                            "issues": ["no recorder configuration files found"],
                        }
                    ],
                },
                indent=2,
            )
        )
        return EXIT_FAIL

    window_start = _parse_iso_utc(args.window_start) if args.window_start else None
    window_end = _parse_iso_utc(args.window_end) if args.window_end else None

    if args.soak is not None:
        soak_end = time.monotonic() + max(0.0, args.soak * 3600.0)
        rounds: list[dict[str, Any]] = []
        totals = {"segments": 0, "frames_lost": 0, "restarts": 0}
        prev_snapshots: dict[str, dict[str, Any]] | None = None
        round_idx = 0
        while True:
            round_idx += 1
            round_start_mono = time.monotonic()
            checks, r_totals, after_snapshots = _run_core_round(
                root=args.root,
                data_root_dir=data_root_dir,
                runtime_dir=runtime_dir,
                release_id=release_id,
                release_dir=release_dir,
                targets=targets,
                window_s=args.window,
                window_start=window_start,
                window_end=window_end,
                index_grace_s=args.index_grace,
                db_path=args.db_path,
                api_url=args.api_url,
                baseline_snapshots=prev_snapshots,
            )
            prev_snapshots = after_snapshots
            round_ok = all(c["ok"] for c in checks)
            rounds.append(
                {
                    "round": round_idx,
                    "timestamp": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "ok": round_ok,
                    "checks": checks,
                    **r_totals,
                }
            )
            totals["segments"] += r_totals["segments"]
            totals["frames_lost"] += r_totals["frames_lost"]
            totals["restarts"] += r_totals["restarts"]

            if args.soak_rounds is not None:
                if round_idx >= args.soak_rounds:
                    break
            elif time.monotonic() >= soak_end:
                break
            round_elapsed = time.monotonic() - round_start_mono
            sleep_s = max(0.0, args.soak_interval - round_elapsed)
            if sleep_s > 0:
                time.sleep(sleep_s)

        all_ok = all(r["ok"] for r in rounds)
        print(
            json.dumps(
                {
                    "ok": all_ok,
                    "release_id": release_id,
                    "soak_hours": args.soak,
                    "rounds": rounds,
                    "totals": totals,
                },
                indent=2,
            )
        )
        return EXIT_OK if all_ok else EXIT_FAIL

    checks, round_totals, _ = _run_core_round(
        root=args.root,
        data_root_dir=data_root_dir,
        runtime_dir=runtime_dir,
        release_id=release_id,
        release_dir=release_dir,
        targets=targets,
        window_s=args.window,
        window_start=window_start,
        window_end=window_end,
        index_grace_s=args.index_grace,
        db_path=args.db_path,
        api_url=args.api_url,
    )

    fault_timeout = (
        args.fault_timeout if args.fault_timeout is not None else DEFAULT_CONFIG_FAULT_TIMEOUT_S
    )
    primary_target = targets[0]
    for fault in args.fault:
        if fault == "sigkill":
            checks.append(
                _run_fault_sigkill(
                    args.root, runtime_dir, release_id, primary_target, args.fault_timeout
                )
            )
        elif fault == "config-change":
            checks.append(_run_fault_config_change(runtime_dir, primary_target, fault_timeout))
        elif fault == "config-remove":
            checks.append(_run_fault_config_remove(runtime_dir, primary_target, fault_timeout))

    if args.fault_usb_unbind is not None:
        checks.append(
            _run_fault_usb_unbind(
                args.root, runtime_dir, primary_target, args.fault_usb_unbind, fault_timeout
            )
        )

    all_ok = all(c["ok"] for c in checks)
    print(
        json.dumps(
            {
                "ok": all_ok,
                "release_id": release_id,
                "totals": round_totals,
                "checks": checks,
            },
            indent=2,
        )
    )
    return EXIT_OK if all_ok else EXIT_FAIL


def _validate_window_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> tuple[dt.datetime | None, dt.datetime | None]:
    """Validate ``--window-start`` and ``--window-end`` at CLI parse time (exit 2 on error)."""
    if (args.window_start is None) != (args.window_end is None):
        parser.error("--window-start and --window-end must be supplied together")
    if args.window_start is None:
        return None, None
    try:
        parsed_start = _parse_iso_utc(args.window_start)
    except ValueError as exc:
        parser.error(f"invalid --window-start timestamp {args.window_start!r}: {exc}")
    try:
        parsed_end = _parse_iso_utc(args.window_end)
    except ValueError as exc:
        parser.error(f"invalid --window-end timestamp {args.window_end!r}: {exc}")
    if parsed_end <= parsed_start:
        parser.error(
            f"--window-end ({args.window_end}) must be strictly after "
            f"--window-start ({args.window_start})"
        )
    return parsed_start, parsed_end


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint printing one JSON object and exiting 0 on pass, 1 on fail."""
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_window_args(parser, args)
    if args.soak is not None and (args.fault or args.fault_usb_unbind is not None):
        parser.error("--soak cannot be combined with --fault or --fault-usb-unbind")
    try:
        return _run_main(args)
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": EXIT_FAIL,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "checks": [],
                },
                indent=2,
            )
        )
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
