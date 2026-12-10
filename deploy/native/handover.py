#!/usr/bin/env python3
"""Stage 1 hand-over for switching one microphone to the native Recorder and back.

Runs as ``root`` on a Silvasonic station with the system Python (3.11+,
standard library only).  This is a Stage 1 soak tool and is retired in Stage 2.
It never deletes, moves, or rewrites any recording, journal, or database file,
never starts/stops/removes containers, takes no credentials, and scopes all
paths under ``--root`` (default ``/``).

Exit codes (also shown in ``--help``):
    0  Success.
    1  Operational or step failure.
    2  CLI usage error.
    3  Precondition failure (``.flac`` support, recording state, disk space, or data root).
    4  Abort criterion triggered (no indexed native recording within ``--abort-after``;
       automatic ``back`` was executed).
    6  Station API requires authentication (HTTP 401/403); switch microphone in web app
       and use ``forward --microphone-is-off`` / ``back --wait-recording``.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import errno
import grp
import json
import math
import os
import pwd
import re
import secrets
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PRECONDITION = 3
EXIT_ABORTED = 4
EXIT_AUTH_REQUIRED = 6

#: Default seconds to wait for the container Recorder to exit and release ALSA.
DEFAULT_DEVICE_FREE_TIMEOUT_S = 60.0
#: Default seconds to wait for native Recorder to reach ``state == recording``.
DEFAULT_START_TIMEOUT_S = 30.0
#: Default seconds to wait for the first native segment to appear in ``recordings``.
DEFAULT_ABORT_AFTER_S = 600.0
#: Default seconds to wait for container Recorder to resume on ``back``.
DEFAULT_BACK_WAIT_TIMEOUT_S = 90.0

_STATION_ENV_REL = "etc/silvasonic/station.env"
_CURRENT_REL = "opt/silvasonic/current"
_RELEASES_REL = "opt/silvasonic/releases"
_AUDIO_SUFFIXES = (".flac", ".wav")
_SEGMENT_RE = re.compile(
    r"^(?P<ts>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}Z)_"
    r"(?P<dur>[1-9][0-9]*)s_(?P<run>[0-9a-f]{8})_(?P<seq>[0-9]{8})(?:_unsynced)?\.(?:flac|wav)$"
)
_SAMPLE_BYTES: dict[str, int] = {"S16LE": 2, "S24LE": 3, "S32LE": 4}
_ANALYSIS_RATE_HZ = 48000
_SQLITE_IN_CHUNK = 500
_MAX_CONTRACT_VERSION = 1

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

def _open_dir_chain(data_root, rel_parts, create, dir_mode):
    try:
        st_root = os.lstat(data_root)
    except OSError as exc:
        raise RuntimeError(f"cannot stat data root {data_root}: {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode):
        raise RuntimeError(f"refusing symlink data root: {data_root}")
    try:
        cur_fd = os.open(data_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise RuntimeError(
            f"refusing non-directory or symlink data root {data_root}: {exc}"
        ) from exc
    traversed = []
    created_any = False
    try:
        for part in rel_parts:
            _check_part(part)
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd
                )
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_mode, dir_fd=cur_fd)
                    created_any = True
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
            else:
                if create:
                    os.fchmod(next_fd, dir_mode)
            os.close(cur_fd)
            cur_fd = next_fd
            traversed.append(part)
        return cur_fd, created_any
    except Exception:
        os.close(cur_fd)
        raise

def _main():
    req = json.loads(sys.stdin.read())
    op = req["op"]
    data_root = req["data_root"]
    if op == "write_file":
        dir_parts = req["dir_parts"]
        filename = req["filename"]
        _check_part(filename)
        tmp_name = req.get("tmp_name") or f".{filename}.{secrets.token_hex(12)}.tmp"
        _check_part(tmp_name)
        mode = int(req.get("mode", 0o644))
        dir_mode = int(req.get("dir_mode", 0o755))
        create_parents = bool(req.get("create_parents", False))
        content_bytes = req["content"].encode("utf-8")
        parent_fd, _ = _open_dir_chain(data_root, dir_parts, create_parents, dir_mode)
        created_tmp = False
        try:
            try:
                tgt_st = os.lstat(filename, dir_fd=parent_fd)
            except FileNotFoundError:
                tgt_st = None
            if tgt_st is not None and stat.S_ISLNK(tgt_st.st_mode):
                joined = "/".join([*dir_parts, filename])
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if tgt_st is not None and not stat.S_ISREG(tgt_st.st_mode):
                joined = "/".join([*dir_parts, filename])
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
                joined = "/".join([*dir_parts, filename])
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            os.replace(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            created_tmp = False
            print(json.dumps({"ok": True}))
        finally:
            if created_tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
            os.close(parent_fd)
    elif op == "stage_file":
        dir_parts = req["dir_parts"]
        tmp_name = req["tmp_name"]
        _check_part(tmp_name)
        mode = int(req.get("mode", 0o644))
        dir_mode = int(req.get("dir_mode", 0o755))
        create_parents = bool(req.get("create_parents", False))
        content_bytes = req["content"].encode("utf-8")
        parent_fd, _ = _open_dir_chain(data_root, dir_parts, create_parents, dir_mode)
        created_tmp = False
        try:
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
                view = memoryview(content_bytes)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
                os.fchmod(fd, mode)
                os.fsync(fd)
            finally:
                os.close(fd)
            created_tmp = False
            print(json.dumps({"ok": True}))
        finally:
            if created_tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
            os.close(parent_fd)
    elif op == "unlink_file":
        dir_parts = req["dir_parts"]
        filename = req["filename"]
        _check_part(filename)
        try:
            parent_fd, _ = _open_dir_chain(data_root, dir_parts, False, 0o755)
        except FileNotFoundError:
            print(json.dumps({"ok": True, "removed": False}))
            return
        try:
            try:
                src_st = os.lstat(filename, dir_fd=parent_fd)
            except FileNotFoundError:
                print(json.dumps({"ok": True, "removed": False}))
                return
            joined = "/".join([*dir_parts, filename])
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular target '{joined}' below data root")
            os.unlink(filename, dir_fd=parent_fd)
            print(json.dumps({"ok": True, "removed": True}))
        finally:
            os.close(parent_fd)
    elif op == "rename_file":
        dir_parts = req["dir_parts"]
        src_name = req["src_name"]
        dst_name = req["dst_name"]
        _check_part(src_name)
        _check_part(dst_name)
        try:
            parent_fd, _ = _open_dir_chain(data_root, dir_parts, False, 0o755)
        except FileNotFoundError:
            print(json.dumps({"ok": True, "moved": False}))
            return
        try:
            try:
                src_st = os.lstat(src_name, dir_fd=parent_fd)
            except FileNotFoundError:
                print(json.dumps({"ok": True, "moved": False}))
                return
            joined_src = "/".join([*dir_parts, src_name])
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink source '{joined_src}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular source '{joined_src}' below data root")
            joined_dst = "/".join([*dir_parts, dst_name])
            try:
                dst_st = os.lstat(dst_name, dir_fd=parent_fd)
            except FileNotFoundError:
                dst_st = None
            if dst_st is not None:
                if stat.S_ISLNK(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing symlink destination '{joined_dst}' below data root"
                    )
                if req.get("exclusive_dst", True):
                    raise RuntimeError(
                        f"destination already exists below data root: '{joined_dst}'"
                    )
                if not stat.S_ISREG(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing non-regular destination '{joined_dst}' below data root"
                    )
            os.replace(src_name, dst_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            print(json.dumps({"ok": True, "moved": True}))
        finally:
            os.close(parent_fd)
    else:
        raise ValueError(f"unsupported op {op!r}")

try:
    _main()
except (OSError, RuntimeError, ValueError) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""

_PROCESSOR_FLAC_PROBE = (
    "import inspect, soundfile as sf; "
    "from silvasonic.processor import indexer, janitor; "
    "assert 'FLAC' in sf.available_formats(), 'libsndfile lacks FLAC'; "
    "assert '.flac' in getattr(indexer, '_AUDIO_SUFFIXES', ()), 'indexer lacks .flac'; "
    "indexer.parse_timestamp('2027-01-01T00-00-00Z_10s_1a2b3c4d_00000000.flac'); "
    "assert '.flac' in inspect.getsource(janitor._finished_segment_files), 'janitor walk'; "
    "assert '.flac' in inspect.getsource(janitor._unlink_segment), 'janitor unlink lacks .flac'; "
    "print('flac_ok')"
)

_API_FLAC_PROBE = (
    "import inspect, soundfile as sf; "
    "from pathlib import Path; "
    "from silvasonic.api import media, spectrogram; "
    "assert 'FLAC' in sf.available_formats(), 'libsndfile lacks FLAC'; "
    "assert media.audio_media_type(Path('seg.flac')) == 'audio/flac', 'media lacks audio/flac'; "
    "assert 'SoundFile' in inspect.getsource(spectrogram.render), 'spectrogram lacks SoundFile'; "
    "print('flac_ok')"
)

_BIRDNET_FLAC_PROBE = (
    "import inspect, soundfile as sf; "
    "from silvasonic.birdnet import service; "
    "assert 'FLAC' in sf.available_formats(), 'libsndfile lacks FLAC'; "
    "src = inspect.getsource(service); "
    "assert 'sf.read' in src and 'sf.info' in src, 'birdnet lacks soundfile'; "
    "print('flac_ok')"
)

_BATS_FLAC_PROBE = (
    "import inspect, soundfile as sf; "
    "from silvasonic.bats import analysis; "
    "assert 'FLAC' in sf.available_formats(), 'libsndfile lacks FLAC'; "
    "assert 'SoundFile' in inspect.getsource(analysis), 'bats lacks SoundFile'; "
    "print('flac_ok')"
)

_HELP_EPILOG = """exit codes:
  0  success
  1  operational or step failure
  2  CLI usage error
  3  precondition failure (.flac support, recording state, disk space, data root)
  4  abort criterion triggered (no native recordings row within --abort-after; rolled back)
  6  Station API requires auth (switch mic in app; use --microphone-is-off / --wait-recording)
"""


class HandoverError(RuntimeError):
    """Structured handover error with exit code and failed step context."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        failed_step: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Create a handover error with exit code, optional step name, and extra JSON payload."""
        super().__init__(message)
        self.code = code
        self.failed_step = failed_step
        self.extra: dict[str, Any] = extra or {}


class ApiAuthRequiredError(HandoverError):
    """Raised when the Station API answers HTTP 401 or 403."""

    def __init__(self, message: str) -> None:
        """Create an auth-required error pointing the operator to the manual switch path."""
        super().__init__(EXIT_AUTH_REQUIRED, message, extra={"api_auth_required": True})


@dataclasses.dataclass(frozen=True)
class OwnerInfo:
    """Resolved owner of the station data root."""

    uid: int
    gid: int
    user: str
    group: str


def _under_root(root: Path, host_path: str | Path) -> Path:
    raw = str(host_path)
    if root == Path("/"):
        return Path(raw)
    return root / raw.lstrip("/")


def _read_station_env_if_present(root: Path) -> tuple[str | None, str | None]:
    env_path = root / _STATION_ENV_REL
    if not env_path.is_file():
        return None, None
    parsed: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        parsed[k.strip()] = v.strip()
    return parsed.get("SILVASONIC_DATA_ROOT"), parsed.get("SILVASONIC_RUNTIME_PATH")


def _resolve_paths(
    root: Path, data_root_arg: str | None, runtime_path_arg: str | None
) -> tuple[str, str, bool]:
    env_data, env_runtime = _read_station_env_if_present(root)
    env_exists = env_data is not None and env_runtime is not None
    data_root = env_data or data_root_arg
    runtime_path = env_runtime or runtime_path_arg or "/run/silvasonic"
    if not data_root:
        raise HandoverError(
            EXIT_PRECONDITION,
            "station.env is absent and --data-root was not specified",
            failed_step="preconditions",
        )
    return data_root, runtime_path, env_exists


def _resolve_owner(root: Path, data_root: str) -> OwnerInfo:
    target = _under_root(root, data_root)
    if not target.is_dir():
        raise HandoverError(
            EXIT_PRECONDITION,
            f"data root missing or not a directory: {target}",
            failed_step="preconditions",
        )
    st = os.stat(target)
    if st.st_uid == 0:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"data root {target} is owned by root; refusing",
            failed_step="preconditions",
        )
    try:
        user_name = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user_name = str(st.st_uid)
    try:
        group_name = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group_name = str(st.st_gid)
    return OwnerInfo(uid=st.st_uid, gid=st.st_gid, user=user_name, group=group_name)


def _run_tool(
    cmd: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    exe = shutil.which(cmd[0])
    if exe is None:
        return subprocess.CompletedProcess(cmd, 127, "", f"command not found on PATH: {cmd[0]}")
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [exe, *cmd[1:]],
        input=input_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def _run_as_station_user(
    owner: OwnerInfo,
    cmd: list[str],
    *,
    input_text: str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    env_extra = {
        "XDG_RUNTIME_DIR": f"/run/user/{owner.uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{owner.uid}/bus",
    }
    return _run_tool(
        ["runuser", "-u", owner.user, "--", *cmd],
        env_extra=env_extra,
        input_text=input_text,
        timeout=timeout,
    )


def _sqlite_owner_runner(
    uid: int,
    user: str,
    cmd: list[str],
    stdin_data: str,
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` as the database file owner through ``_run_as_station_user``."""
    owner = OwnerInfo(uid=uid, gid=0, user=user, group=user)
    return _run_as_station_user(owner, cmd, input_text=stdin_data, timeout=15.0)


def query_sqlite_ro(
    db_path: Path,
    queries: list[dict[str, Any]],
    *,
    runner: SqliteOwnerRunner | None = None,
) -> list[list[list[Any]]]:
    """Execute read-only SQLite queries as the owner of ``db_path`` (never as root).

    When ``os.geteuid()`` differs from the owner of ``db_path``, delegates the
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


def _generate_tmp_name(filename: str) -> str:
    """Return an unpredictable sibling temporary filename below the data root."""
    return f".{filename}.{secrets.token_hex(12)}.tmp"


def _check_rel_part(part: str) -> None:
    if not part or part in (".", "..") or "/" in part or "\x00" in part:
        raise RuntimeError(f"invalid path component {part!r}")


def _open_data_root_dir_chain(
    data_root_dir: Path,
    rel_parts: list[str],
    *,
    create: bool,
    dir_mode: int,
) -> tuple[int, bool]:
    """Open ``data_root_dir / rel_parts`` strictly via ``dir_fd`` without following symlinks."""
    try:
        st_root = os.lstat(data_root_dir)
    except OSError as exc:
        raise RuntimeError(f"cannot stat data root {data_root_dir}: {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode):
        raise RuntimeError(f"refusing symlink data root: {data_root_dir}")
    try:
        cur_fd = os.open(data_root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise RuntimeError(
            f"refusing non-directory or symlink data root {data_root_dir}: {exc}"
        ) from exc
    traversed: list[str] = []
    created_any = False
    try:
        for part in rel_parts:
            _check_rel_part(part)
            joined = "/".join([*traversed, part])
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_mode, dir_fd=cur_fd)
                    created_any = True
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
            else:
                if create:
                    os.fchmod(next_fd, dir_mode)
            os.close(cur_fd)
            cur_fd = next_fd
            traversed.append(part)
        return cur_fd, created_any
    except Exception:
        os.close(cur_fd)
        raise


def _exec_data_root_fs_op_local(data_root_dir: Path, req: dict[str, Any]) -> dict[str, Any]:
    op = req["op"]
    if op == "write_file":
        dir_parts: list[str] = list(req["dir_parts"])
        filename = str(req["filename"])
        _check_rel_part(filename)
        tmp_name = str(req.get("tmp_name") or _generate_tmp_name(filename))
        _check_rel_part(tmp_name)
        mode = int(req.get("mode", 0o644))
        dir_mode = int(req.get("dir_mode", 0o755))
        create_parents = bool(req.get("create_parents", False))
        content_bytes = str(req["content"]).encode("utf-8")
        parent_fd, _ = _open_data_root_dir_chain(
            data_root_dir, dir_parts, create=create_parents, dir_mode=dir_mode
        )
        created_tmp = False
        try:
            try:
                tgt_st: os.stat_result | None = os.lstat(filename, dir_fd=parent_fd)
            except FileNotFoundError:
                tgt_st = None
            if tgt_st is not None and stat.S_ISLNK(tgt_st.st_mode):
                joined = "/".join([*dir_parts, filename])
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if tgt_st is not None and not stat.S_ISREG(tgt_st.st_mode):
                joined = "/".join([*dir_parts, filename])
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
                joined = "/".join([*dir_parts, filename])
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            os.replace(tmp_name, filename, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            created_tmp = False
            return {"ok": True}
        finally:
            if created_tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
            os.close(parent_fd)
    if op == "stage_file":
        dir_parts = list(req["dir_parts"])
        tmp_name = str(req["tmp_name"])
        _check_rel_part(tmp_name)
        mode = int(req.get("mode", 0o644))
        dir_mode = int(req.get("dir_mode", 0o755))
        create_parents = bool(req.get("create_parents", False))
        content_bytes = str(req["content"]).encode("utf-8")
        parent_fd, _ = _open_data_root_dir_chain(
            data_root_dir, dir_parts, create=create_parents, dir_mode=dir_mode
        )
        created_tmp = False
        try:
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
                view = memoryview(content_bytes)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
                os.fchmod(fd, mode)
                os.fsync(fd)
            finally:
                os.close(fd)
            created_tmp = False
            return {"ok": True}
        finally:
            if created_tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)
            os.close(parent_fd)
    if op == "unlink_file":
        dir_parts = list(req["dir_parts"])
        filename = str(req["filename"])
        _check_rel_part(filename)
        try:
            parent_fd, _ = _open_data_root_dir_chain(
                data_root_dir, dir_parts, create=False, dir_mode=0o755
            )
        except FileNotFoundError:
            return {"ok": True, "removed": False}
        try:
            try:
                src_st = os.lstat(filename, dir_fd=parent_fd)
            except FileNotFoundError:
                return {"ok": True, "removed": False}
            joined = "/".join([*dir_parts, filename])
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink target '{joined}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular target '{joined}' below data root")
            os.unlink(filename, dir_fd=parent_fd)
            return {"ok": True, "removed": True}
        finally:
            os.close(parent_fd)
    if op == "rename_file":
        dir_parts = list(req["dir_parts"])
        src_name = str(req["src_name"])
        dst_name = str(req["dst_name"])
        _check_rel_part(src_name)
        _check_rel_part(dst_name)
        try:
            parent_fd, _ = _open_data_root_dir_chain(
                data_root_dir, dir_parts, create=False, dir_mode=0o755
            )
        except FileNotFoundError:
            return {"ok": True, "moved": False}
        try:
            try:
                src_st = os.lstat(src_name, dir_fd=parent_fd)
            except FileNotFoundError:
                return {"ok": True, "moved": False}
            joined_src = "/".join([*dir_parts, src_name])
            if stat.S_ISLNK(src_st.st_mode):
                raise RuntimeError(f"refusing symlink source '{joined_src}' below data root")
            if not stat.S_ISREG(src_st.st_mode):
                raise RuntimeError(f"refusing non-regular source '{joined_src}' below data root")
            joined_dst = "/".join([*dir_parts, dst_name])
            try:
                dst_st: os.stat_result | None = os.lstat(dst_name, dir_fd=parent_fd)
            except FileNotFoundError:
                dst_st = None
            if dst_st is not None:
                if stat.S_ISLNK(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing symlink destination '{joined_dst}' below data root"
                    )
                if req.get("exclusive_dst", True):
                    raise RuntimeError(
                        f"destination already exists below data root: '{joined_dst}'"
                    )
                if not stat.S_ISREG(dst_st.st_mode):
                    raise RuntimeError(
                        f"refusing non-regular destination '{joined_dst}' below data root"
                    )
            os.replace(src_name, dst_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            return {"ok": True, "moved": True}
        finally:
            os.close(parent_fd)
    raise RuntimeError(f"unsupported data-root filesystem op {op!r}")


def data_root_fs_op(
    data_root_dir: Path,
    op: dict[str, Any],
    *,
    runner: SqliteOwnerRunner | None = None,
) -> dict[str, Any]:
    """Perform a filesystem write/rename below ``data_root_dir`` strictly as its owner.

    When ``os.geteuid()`` differs from the owner of ``data_root_dir``, delegates
    via ``runuser`` so a root process never creates, writes, renames, chmods, or
    chowns any path below the data root.
    """
    try:
        st = os.lstat(data_root_dir)
    except OSError as exc:
        raise RuntimeError(f"cannot stat data root {data_root_dir}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing symlink data root: {data_root_dir}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"data root is not a directory: {data_root_dir}")
    owner_uid = st.st_uid
    if owner_uid == 0:
        raise RuntimeError(f"refusing to write below root-owned data root {data_root_dir}")
    try:
        owner_user = pwd.getpwuid(owner_uid).pw_name
    except KeyError:
        owner_user = str(owner_uid)

    euid = os.geteuid()
    if euid != owner_uid:
        exec_runner = runner if runner is not None else _sqlite_owner_runner
        payload = json.dumps({"data_root": str(data_root_dir), **op})
        try:
            proc = exec_runner(
                owner_uid, owner_user, [sys.executable, "-I", "-c", _DATA_ROOT_FS_HELPER], payload
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"timed out modifying {data_root_dir} as {owner_user}") from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RuntimeError(detail)
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"invalid JSON from data-root helper on {data_root_dir}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"unexpected result from data-root helper on {data_root_dir}")
        return parsed

    if euid == 0:
        raise RuntimeError(f"refusing to write below {data_root_dir} as root")

    return _exec_data_root_fs_op_local(data_root_dir, op)


def _write_data_root_file_as_owner(
    data_root_dir: Path,
    dir_parts: list[str],
    filename: str,
    content: str,
    *,
    mode: int = 0o644,
    dir_mode: int = 0o755,
    create_parents: bool = True,
) -> None:
    data_root_fs_op(
        data_root_dir,
        {
            "op": "write_file",
            "dir_parts": dir_parts,
            "filename": filename,
            "tmp_name": _generate_tmp_name(filename),
            "content": content,
            "mode": mode,
            "dir_mode": dir_mode,
            "create_parents": create_parents,
        },
    )


def _stage_data_root_file_as_owner(
    data_root_dir: Path,
    dir_parts: list[str],
    tmp_name: str,
    content: str,
    *,
    mode: int = 0o644,
    dir_mode: int = 0o755,
    create_parents: bool = True,
) -> None:
    data_root_fs_op(
        data_root_dir,
        {
            "op": "stage_file",
            "dir_parts": dir_parts,
            "tmp_name": tmp_name,
            "content": content,
            "mode": mode,
            "dir_mode": dir_mode,
            "create_parents": create_parents,
        },
    )


def _unlink_data_root_file_as_owner(
    data_root_dir: Path,
    dir_parts: list[str],
    filename: str,
) -> bool:
    res = data_root_fs_op(
        data_root_dir,
        {
            "op": "unlink_file",
            "dir_parts": dir_parts,
            "filename": filename,
        },
    )
    return bool(res.get("removed", False))


def _rename_data_root_file_as_owner(
    data_root_dir: Path,
    dir_parts: list[str],
    src_name: str,
    dst_name: str,
    *,
    exclusive_dst: bool = True,
) -> bool:
    res = data_root_fs_op(
        data_root_dir,
        {
            "op": "rename_file",
            "dir_parts": dir_parts,
            "src_name": src_name,
            "dst_name": dst_name,
            "exclusive_dst": exclusive_dst,
        },
    )
    return bool(res.get("moved", False))


def _check_no_symlinks_below_data_root(data_root_dir: Path, rel_parts: list[str]) -> None:
    """Read-only symlink check for ``--dry-run`` preview paths below ``data_root_dir``."""
    if data_root_dir.is_symlink():
        raise RuntimeError(f"refusing symlink data root: {data_root_dir}")
    cur = data_root_dir
    traversed: list[str] = []
    for part in rel_parts:
        cur = cur / part
        traversed.append(part)
        if cur.is_symlink():
            raise RuntimeError(
                f"refusing symlink component '{'/'.join(traversed)}' below data root"
            )
        if not cur.exists():
            return


_STAGE_HINT = (
    "stage scripts and config in a root-owned directory first: "
    "sudo install -d -m 0700 /root/silvasonic-stage1 && "
    "sudo install -m 0644 <files> /root/silvasonic-stage1/ && "
    "sudo python3 -I /root/silvasonic-stage1/handover.py ..."
)


def _verify_root_only_writable(path: Path, *, label: str) -> None:
    """When running as root, refuse if ``path`` or its directory is writable by non-root."""
    if os.geteuid() != 0:
        return
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"cannot inspect {label} ({path}) when running as root: {exc}; {_STAGE_HINT}",
            failed_step="preconditions",
        ) from exc
    if stat.S_ISLNK(lst.st_mode) and lst.st_uid != 0:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"refusing non-root symlink for {label} ({path}, uid={lst.st_uid}); {_STAGE_HINT}",
            failed_step="preconditions",
        )
    try:
        st = os.stat(path)
    except OSError as exc:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"cannot inspect {label} ({path}) when running as root: {exc}; {_STAGE_HINT}",
            failed_step="preconditions",
        ) from exc
    if st.st_uid != 0 or (st.st_mode & 0o022) != 0:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"refusing {label} ({path}) writable by non-root "
            f"(uid={st.st_uid}, mode={oct(st.st_mode & 0o7777)}); {_STAGE_HINT}",
            failed_step="preconditions",
        )
    dirs_to_check = [path.parent]
    resolved_parent = path.resolve().parent
    if resolved_parent != path.parent:
        dirs_to_check.append(resolved_parent)
    for directory in dirs_to_check:
        try:
            dir_st = os.stat(directory)
        except OSError as exc:
            raise HandoverError(
                EXIT_PRECONDITION,
                f"cannot inspect directory for {label} ({directory}): {exc}; {_STAGE_HINT}",
                failed_step="preconditions",
            ) from exc
        if dir_st.st_uid != 0 or (dir_st.st_mode & 0o022) != 0:
            raise HandoverError(
                EXIT_PRECONDITION,
                f"refusing {label} in directory {directory} writable by non-root "
                f"(uid={dir_st.st_uid}, mode={oct(dir_st.st_mode & 0o7777)}); {_STAGE_HINT}",
                failed_step="preconditions",
            )


def _api_request(
    api_url: str,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    url = f"{api_url.rstrip('/')}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    # Bypass ambient HTTP_PROXY variables for local Station API calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10.0) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            payload = json.loads(resp.read().decode("utf-8"))
            return resp.status, resp_headers, payload
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ApiAuthRequiredError(
                f"Station API {method} {path} returned HTTP {exc.code}; "
                "switch the microphone in the web app and use "
                "'forward --microphone-is-off' or 'back --wait-recording'"
            ) from exc
        raw = exc.read().decode("utf-8", "replace")
        raise HandoverError(
            EXIT_ERROR,
            f"Station API {method} {path} failed with HTTP {exc.code}: {raw}",
        ) from exc
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"Station API {method} {path} unreachable at {api_url}: {exc}",
        ) from exc


def _list_podman_containers(owner: OwnerInfo) -> list[dict[str, str]]:
    """Read-only ``podman ps`` listing running containers and their Silvasonic labels."""
    fmt = (
        '{{.Names}}\t{{index .Labels "io.silvasonic.service"}}\t'
        '{{index .Labels "io.silvasonic.device_id"}}'
    )
    proc = _run_as_station_user(owner, ["podman", "ps", "--format", fmt])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise HandoverError(
            EXIT_PRECONDITION,
            f"unable to list running containers via podman ps: {detail}",
            failed_step="preconditions",
        )
    containers: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        name = parts[0].strip()
        service = parts[1].strip() if len(parts) > 1 else ""
        device_id = parts[2].strip() if len(parts) > 2 else ""
        containers.append({"name": name, "service": service, "device_id": device_id})
    return containers


def _read_enabled_analyzers_sqlite(db_path: Path) -> set[str]:
    """Read enabled analyzer module IDs from ``silvasonic.db`` (raises on read failure)."""
    try:
        rows = query_sqlite_ro(
            db_path,
            [{"sql": "SELECT id FROM modules WHERE enabled != 0 AND id IN ('birdnet', 'bats')"}],
        )[0]
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise RuntimeError(f"cannot read enabled analyzers from {db_path}: {exc}") from exc
    return {str(r[0]) for r in rows}


def _check_running_flac_support(
    owner: OwnerInfo,
    data_root_dir: Path,
    api_url: str | None,
    *,
    allow_api: bool,
) -> dict[str, Any]:
    """Prove ``.flac`` support from running containers via read-only ``podman exec``."""
    containers = _list_podman_containers(owner)
    running_names = {c["name"] for c in containers}

    enabled_analyzers: set[str] | None = None
    analyzers_error: str | None = None
    db_path = data_root_dir / "database" / "silvasonic.db"
    if allow_api and api_url:
        try:
            _, _, mods = _api_request(api_url, "GET", "/api/v1/modules")
            items = mods.get("items")
            if not isinstance(items, list):
                raise RuntimeError("unexpected /api/v1/modules response shape")
            enabled_analyzers = {
                str(item["id"])
                for item in items
                if isinstance(item, dict)
                and item.get("enabled")
                and item.get("id") in ("birdnet", "bats")
            }
        except (HandoverError, RuntimeError) as _exc:
            enabled_analyzers = None

    if enabled_analyzers is None:
        try:
            enabled_analyzers = _read_enabled_analyzers_sqlite(db_path)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            analyzers_error = str(exc)

    probes: list[tuple[str, str, bool | None]] = [
        ("silvasonic-processor", _PROCESSOR_FLAC_PROBE, True),
        ("silvasonic-api", _API_FLAC_PROBE, True),
        (
            "silvasonic-birdnet",
            _BIRDNET_FLAC_PROBE,
            None if enabled_analyzers is None else ("birdnet" in enabled_analyzers),
        ),
        (
            "silvasonic-bats",
            _BATS_FLAC_PROBE,
            None if enabled_analyzers is None else ("bats" in enabled_analyzers),
        ),
    ]

    results: dict[str, Any] = {}
    issues: list[str] = []
    if analyzers_error is not None:
        issues.append(analyzers_error)

    for container, script, required in probes:
        if container not in running_names:
            if required is True:
                issues.append(
                    f"required container {container!r} is not running; cannot prove .flac support"
                )
                results[container] = {"ok": False, "status": "not_running"}
            elif required is None:
                results[container] = {"ok": False, "status": "unknown_enabled_state"}
            else:
                results[container] = {"ok": True, "status": "not_running_optional"}
            continue
        proc = _run_as_station_user(owner, ["podman", "exec", container, "python", "-c", script])
        if proc.returncode != 0 or "flac_ok" not in proc.stdout:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            issues.append(f"running container {container!r} failed .flac probe: {detail}")
            results[container] = {"ok": False, "status": "probe_failed", "detail": detail}
        else:
            results[container] = {"ok": True, "status": "verified"}

    return {
        "name": "flac_support",
        "ok": not issues,
        "method": "podman_exec_readonly_probe",
        "containers": results,
        "issues": issues,
    }


def _read_warning_percent(data_root_dir: Path, api_url: str | None, *, allow_api: bool) -> float:
    """Read storage ``warning_percent`` from Station API or SQLite (never guesses on failure)."""
    if allow_api and api_url:
        try:
            _, _, settings = _api_request(api_url, "GET", "/api/v1/settings")
            storage = settings.get("storage")
            if isinstance(storage, dict):
                val = storage.get("warning_percent")
                if (
                    not isinstance(val, bool)
                    and isinstance(val, (int, float))
                    and math.isfinite(val)
                    and 0.0 < float(val) <= 100.0
                ):
                    return float(val)
        except HandoverError:
            pass
    db_path = data_root_dir / "database" / "silvasonic.db"
    try:
        rows = query_sqlite_ro(
            db_path,
            [{"sql": "SELECT value FROM settings WHERE section = 'storage'"}],
        )[0]
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise RuntimeError(f"cannot read storage warning_percent from {db_path}: {exc}") from exc
    if not rows:
        return 70.0
    try:
        parsed = json.loads(str(rows[0][0]))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"invalid JSON in settings.storage at {db_path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"settings.storage in {db_path} is not a JSON object")
    if "warning_percent" not in parsed or parsed["warning_percent"] is None:
        return 70.0
    val = parsed["warning_percent"]
    if (
        isinstance(val, bool)
        or not isinstance(val, (int, float))
        or not math.isfinite(val)
        or not (0.0 < float(val) <= 100.0)
    ):
        raise RuntimeError(f"invalid storage warning_percent={val!r} in {db_path}")
    return float(val)


def _read_enabled_microphones_sqlite(
    db_path: Path, *, skip_hardware_id: str = ""
) -> list[dict[str, Any]]:
    """Read enabled enrolled microphones and their profile capture configs from SQLite."""
    sql = (
        "SELECT m.hardware_id, m.enabled, m.enrollment_state, m.profile_slug, p.config "
        "FROM microphones m "
        "LEFT JOIN microphone_profiles p ON p.slug = m.profile_slug "
        "WHERE m.enabled != 0 AND m.enrollment_state = 'enrolled'"
    )
    try:
        rows = query_sqlite_ro(db_path, [{"sql": sql}])[0]
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise RuntimeError(f"cannot read enabled microphones from {db_path}: {exc}") from exc

    mics: list[dict[str, Any]] = []
    for row in rows:
        hw_id = str(row[0])
        enabled = bool(row[1])
        enrollment_state = str(row[2])
        profile_slug = row[3]
        raw_cfg = row[4]
        if skip_hardware_id and hw_id == skip_hardware_id:
            continue
        if raw_cfg is None:
            raise RuntimeError(
                f"enabled microphone {hw_id!r} has no readable profile "
                f"(profile_slug={profile_slug!r}) in {db_path}"
            )
        try:
            cfg = json.loads(str(raw_cfg)) if isinstance(raw_cfg, str) else raw_cfg
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"invalid profile config JSON for microphone {hw_id!r} in {db_path}: {exc}"
            ) from exc
        if not isinstance(cfg, dict):
            raise RuntimeError(
                f"profile config for microphone {hw_id!r} in {db_path} is not a JSON object"
            )
        audio = cfg.get("audio")
        stream = cfg.get("stream") if isinstance(cfg.get("stream"), dict) else {}
        if not isinstance(audio, dict):
            raise RuntimeError(
                f"profile config for microphone {hw_id!r} in {db_path} lacks 'audio' object"
            )
        sr = audio.get("sample_rate_hz")
        if isinstance(sr, bool) or not isinstance(sr, int) or sr <= 0:
            raise RuntimeError(
                f"profile config for microphone {hw_id!r} has invalid sample_rate_hz={sr!r}"
            )
        ch = audio.get("channels", 1)
        if isinstance(ch, bool) or not isinstance(ch, int) or ch <= 0:
            raise RuntimeError(
                f"profile config for microphone {hw_id!r} has invalid channels={ch!r}"
            )
        seg_dur = stream.get("segment_duration_s", 10)
        if isinstance(seg_dur, bool) or not isinstance(seg_dur, int) or seg_dur <= 0:
            raise RuntimeError(
                f"profile config for microphone {hw_id!r} has invalid "
                f"segment_duration_s={seg_dur!r}"
            )
        mics.append(
            {
                "hardware_id": hw_id,
                "enabled": enabled,
                "enrollment_state": enrollment_state,
                "profile_slug": profile_slug,
                "capture": {
                    "sample_rate_hz": sr,
                    "channels": ch,
                    "sample_format": str(audio.get("sample_format", "S16LE")),
                    "raw_enabled": bool(stream.get("raw_enabled", True)),
                    "processed_enabled": bool(stream.get("processed_enabled", True)),
                    "segment_duration_s": seg_dur,
                },
            }
        )
    return mics


def _wav_bytes_per_day(
    *,
    sample_rate_hz: int,
    channels: int,
    sample_format: str,
    processed_enabled: bool,
    segment_duration_s: int,
) -> int:
    bps = _SAMPLE_BYTES.get(sample_format, 2)
    segs_per_day = max(1, 86400 // max(1, segment_duration_s))
    raw_bytes = sample_rate_hz * channels * bps * 86400 + 44 * segs_per_day
    proc_bytes = (
        (_ANALYSIS_RATE_HZ * channels * 2 * 86400 + 44 * segs_per_day) if processed_enabled else 0
    )
    return raw_bytes + proc_bytes


def _validate_positive_int(value: Any, *, field: str, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"invalid {field}={value!r} in {source}: expected positive integer",
            failed_step="preconditions",
        )
    return value


def _extract_config_sizing(
    config_doc: dict[str, Any], *, source: str = "config"
) -> tuple[int, int, str, bool, int]:
    """Validate and extract disk-sizing fields from a native Recorder config document."""
    if "audio" in config_doc:
        audio = config_doc["audio"]
        if not isinstance(audio, dict):
            raise HandoverError(
                EXIT_PRECONDITION,
                f"invalid 'audio' section in {source}: expected JSON object "
                f"(got {type(audio).__name__})",
                failed_step="preconditions",
            )
    else:
        audio = {}

    if "stream" in config_doc:
        stream = config_doc["stream"]
        if not isinstance(stream, dict):
            raise HandoverError(
                EXIT_PRECONDITION,
                f"invalid 'stream' section in {source}: expected JSON object "
                f"(got {type(stream).__name__})",
                failed_step="preconditions",
            )
    else:
        stream = {}

    sample_rate_hz = (
        _validate_positive_int(audio["sample_rate_hz"], field="audio.sample_rate_hz", source=source)
        if "sample_rate_hz" in audio
        else 384000
    )
    channels = (
        _validate_positive_int(audio["channels"], field="audio.channels", source=source)
        if "channels" in audio
        else 1
    )
    if "sample_format" in audio:
        sample_format = audio["sample_format"]
        if not isinstance(sample_format, str) or sample_format not in _SAMPLE_BYTES:
            raise HandoverError(
                EXIT_PRECONDITION,
                f"invalid audio.sample_format={sample_format!r} in {source}: "
                f"expected one of {sorted(_SAMPLE_BYTES)}",
                failed_step="preconditions",
            )
    else:
        sample_format = "S16LE"

    if "processed_enabled" in stream:
        processed_enabled = stream["processed_enabled"]
        if not isinstance(processed_enabled, bool):
            raise HandoverError(
                EXIT_PRECONDITION,
                f"invalid stream.processed_enabled={processed_enabled!r} in {source}: "
                "expected boolean",
                failed_step="preconditions",
            )
    else:
        processed_enabled = True

    segment_duration_s = (
        _validate_positive_int(
            stream["segment_duration_s"], field="stream.segment_duration_s", source=source
        )
        if "segment_duration_s" in stream
        else 10
    )
    return sample_rate_hz, channels, sample_format, processed_enabled, segment_duration_s


def _check_free_space(
    data_root_dir: Path,
    *,
    warning_percent: float,
    config_doc: dict[str, Any] | None,
    microphones: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    usage = shutil.disk_usage(data_root_dir)
    writable = usage.used + usage.free
    headroom_bytes = int(writable * (warning_percent / 100.0)) - usage.used

    one_day_bytes = 0
    config_inst = str(config_doc.get("instance_id", "")) if config_doc else ""
    if config_doc:
        sr, ch, fmt, proc_en, seg_dur = _extract_config_sizing(config_doc, source="--config")
        one_day_bytes += _wav_bytes_per_day(
            sample_rate_hz=sr,
            channels=ch,
            sample_format=fmt,
            processed_enabled=proc_en,
            segment_duration_s=seg_dur,
        )
    for mic in microphones or []:
        if not mic.get("enabled") or mic.get("enrollment_state") != "enrolled":
            continue
        if config_inst and mic.get("hardware_id") == config_inst:
            continue
        cap = mic.get("capture")
        if isinstance(cap, dict):
            mic_src = f"microphone {mic.get('hardware_id', '<unknown>')!r} capture"
            mic_sr = (
                _validate_positive_int(
                    cap["sample_rate_hz"], field="sample_rate_hz", source=mic_src
                )
                if "sample_rate_hz" in cap
                else 48000
            )
            mic_ch = (
                _validate_positive_int(cap["channels"], field="channels", source=mic_src)
                if "channels" in cap
                else 1
            )
            mic_fmt = cap.get("sample_format", "S16LE")
            if not isinstance(mic_fmt, str) or mic_fmt not in _SAMPLE_BYTES:
                raise HandoverError(
                    EXIT_PRECONDITION,
                    f"invalid sample_format={mic_fmt!r} in {mic_src}: "
                    f"expected one of {sorted(_SAMPLE_BYTES)}",
                    failed_step="preconditions",
                )
            mic_proc = cap.get("processed_enabled", True)
            if not isinstance(mic_proc, bool):
                raise HandoverError(
                    EXIT_PRECONDITION,
                    f"invalid processed_enabled={mic_proc!r} in {mic_src}: expected boolean",
                    failed_step="preconditions",
                )
            mic_seg = (
                _validate_positive_int(
                    cap["segment_duration_s"], field="segment_duration_s", source=mic_src
                )
                if "segment_duration_s" in cap
                else 10
            )
            one_day_bytes += _wav_bytes_per_day(
                sample_rate_hz=mic_sr,
                channels=mic_ch,
                sample_format=mic_fmt,
                processed_enabled=mic_proc,
                segment_duration_s=mic_seg,
            )

    if one_day_bytes == 0:
        # Conservative fallback: 1 day of 384 kHz mono S16LE dual-stream WAV.
        one_day_bytes = _wav_bytes_per_day(
            sample_rate_hz=384000,
            channels=1,
            sample_format="S16LE",
            processed_enabled=True,
            segment_duration_s=10,
        )

    ok = headroom_bytes > one_day_bytes
    issues: list[str] = []
    if not ok:
        issues.append(
            f"insufficient disk headroom below janitor {warning_percent:.1f}% threshold: "
            f"headroom={headroom_bytes} B <= 1-day WAV={one_day_bytes} B"
        )
    return {
        "name": "free_space",
        "ok": ok,
        "warning_percent": warning_percent,
        "writable_bytes": writable,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "headroom_below_threshold_bytes": headroom_bytes,
        "one_day_wav_bytes": one_day_bytes,
        "issues": issues,
    }


def _check_enabled_mics_recording(
    api_url: str, target_mic_id: str | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _, _, page = _api_request(api_url, "GET", "/api/v1/microphones")
    items = page.get("items", [])
    if not isinstance(items, list):
        raise HandoverError(EXIT_PRECONDITION, "unexpected /api/v1/microphones response shape")

    enabled = [m for m in items if m.get("enabled") and m.get("enrollment_state") == "enrolled"]
    issues: list[str] = []
    if not enabled:
        issues.append("no enabled enrolled microphone found in Station API")

    for mic in enabled:
        state = (mic.get("recording") or {}).get("state")
        if state != "recording":
            hid = mic.get("hardware_id")
            issues.append(f"enabled microphone {hid!r} is in state {state!r}, not 'recording'")

    if target_mic_id is not None and not any(m.get("hardware_id") == target_mic_id for m in items):
        issues.append(f"target microphone {target_mic_id!r} not found in Station API")

    return (
        {
            "name": "microphones_recording",
            "ok": not issues,
            "enabled_count": len(enabled),
            "issues": issues,
        },
        items,
    )


def _find_microphone_uuid(api_url: str, hardware_id: str) -> str:
    _, _, page = _api_request(api_url, "GET", "/api/v1/microphones")
    for item in page.get("items", []):
        if item.get("hardware_id") == hardware_id:
            return str(item["id"])
    raise HandoverError(EXIT_ERROR, f"microphone {hardware_id!r} not found in Station API")


def _set_microphone_enabled(api_url: str, hardware_id: str, enabled: bool) -> dict[str, Any]:
    mic_uuid = _find_microphone_uuid(api_url, hardware_id)
    _, headers, _ = _api_request(api_url, "GET", f"/api/v1/microphones/{mic_uuid}")
    etag = headers.get("etag")
    if not etag:
        raise HandoverError(EXIT_ERROR, f"GET /api/v1/microphones/{mic_uuid} returned no ETag")
    _, _, updated = _api_request(
        api_url,
        "PATCH",
        f"/api/v1/microphones/{mic_uuid}",
        body={"enabled": enabled},
        headers={"If-Match": etag},
    )
    return updated


def _resolve_alsa_status_paths(root: Path, device_cfg: dict[str, Any]) -> list[Path]:
    """Locate ``/proc/asound/card<N>/pcm*c/sub<S>/status`` for ``device_cfg``."""
    asound = root / "proc" / "asound"
    kind = device_cfg.get("kind")

    if kind == "alsa":
        alsa_dev = str(device_cfg.get("alsa_device", ""))
        prefix_match = re.match(r"^(?:hw|plughw|default|sysdefault|dsnoop):(.+)$", alsa_dev)
        if prefix_match:
            tokens = [tok.strip() for tok in prefix_match.group(1).split(",") if tok.strip()]
            card: str | None = None
            dev = "0"
            sub = "0"
            valid_parse = True
            if any("=" in tok for tok in tokens):
                kv: dict[str, str] = {}
                for tok in tokens:
                    if "=" not in tok:
                        valid_parse = False
                        break
                    k, v = tok.split("=", 1)
                    kv[k.upper()] = v
                card = kv.get("CARD")
                dev = kv.get("DEV", "0")
                sub = kv.get("SUBDEV", "0")
                if not dev.isdigit() or not sub.isdigit():
                    valid_parse = False
            elif 1 <= len(tokens) <= 3:
                card = tokens[0]
                if len(tokens) >= 2:
                    dev = tokens[1]
                if len(tokens) == 3:
                    sub = tokens[2]
                if not dev.isdigit() or not sub.isdigit():
                    valid_parse = False
            else:
                valid_parse = False

            if (
                valid_parse
                and card is not None
                and re.fullmatch(r"[A-Za-z0-9_.-]+", card)
                and card not in (".", "..")
            ):
                card_dir_name = f"card{card}" if card.isdigit() else card
                return [asound / card_dir_name / f"pcm{dev}c" / f"sub{sub}" / "status"]

    if kind in ("usb_serial", "usb_port"):
        want_vid = str(device_cfg.get("usb_vendor_id", "")).lower()
        want_pid = str(device_cfg.get("usb_product_id", "")).lower()
        want_serial = str(device_cfg.get("usb_serial", ""))
        want_bus = str(device_cfg.get("usb_bus_path", ""))
        subdev = int(device_cfg.get("alsa_subdevice", 0))
        sys_sound = root / "sys" / "class" / "sound"
        if sys_sound.is_dir():
            for card_dir in sorted(sys_sound.glob("card[0-9]*")):
                dev_link = card_dir / "device"
                if not dev_link.exists():
                    continue
                usb_parent = dev_link.resolve().parent
                vid_f = usb_parent / "idVendor"
                pid_f = usb_parent / "idProduct"
                if not (vid_f.is_file() and pid_f.is_file()):
                    continue
                if (
                    vid_f.read_text(encoding="utf-8").strip().lower() != want_vid
                    or pid_f.read_text(encoding="utf-8").strip().lower() != want_pid
                ):
                    continue
                if kind == "usb_serial":
                    ser_f = usb_parent / "serial"
                    if (
                        not ser_f.is_file()
                        or ser_f.read_text(encoding="utf-8").strip() != want_serial
                    ):
                        continue
                elif usb_parent.name != want_bus:
                    continue
                card_num = card_dir.name.removeprefix("card")
                card_asound = asound / f"card{card_num}"
                pcm_dirs = sorted(card_asound.glob("pcm*c")) if card_asound.is_dir() else []
                if pcm_dirs:
                    return [pcm_dir / f"sub{subdev}" / "status" for pcm_dir in pcm_dirs]
                return [card_asound / "pcm0c" / f"sub{subdev}" / "status"]

    return []


def _alsa_device_is_closed(root: Path, device_cfg: dict[str, Any]) -> tuple[bool, str]:
    paths = _resolve_alsa_status_paths(root, device_cfg)
    if not paths:
        return False, "could not resolve ALSA capture substream status file"
    for path in paths:
        if not path.is_file():
            return False, f"ALSA status file missing: {path}"
        content = path.read_text(encoding="utf-8").strip()
        if content != "closed":
            return False, f"{path} reports {content!r}, expected 'closed'"
    return True, "closed"


def _container_recorder_running(owner: OwnerInfo, mic_id: str, workspace_name: str) -> bool:
    for c in _list_podman_containers(owner):
        if c.get("device_id") == mic_id:
            return True
        name = c.get("name", "")
        if c.get("service") == "recorder" and (mic_id in name or workspace_name in name):
            return True
        if name.startswith("silvasonic-recorder-") and (mic_id in name or workspace_name in name):
            return True
    return False


_WAV_MAX_CHUNKS = 64


def _wav_duration_s(path: Path) -> float | None:
    """Return actual audio duration in seconds from a PCM WAV header and file size."""
    frame_bytes = 0
    rate = 0
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            riff = handle.read(12)
            if len(riff) < 12 or riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
                return None
            offset = 12
            for _ in range(_WAV_MAX_CHUNKS):
                handle.seek(offset)
                head = handle.read(8)
                if len(head) < 8:
                    return None
                chunk, length = struct.unpack("<4sI", head)
                if chunk == b"fmt ":
                    fmt = handle.read(16)
                    if len(fmt) < 16:
                        return None
                    _tag, _channels, rate, _byte_rate, frame_bytes = struct.unpack_from(
                        "<HHIIH", fmt
                    )
                elif chunk == b"data":
                    if rate <= 0 or frame_bytes <= 0:
                        return None
                    avail = max(size - (offset + 8), 0)
                    data_bytes = length if 0 < length <= avail else avail
                    return data_bytes / frame_bytes / rate
                offset += 8 + length + (length & 1)
    except (OSError, struct.error) as _exc:
        return None
    return None


def _flac_duration_s(path: Path) -> float | None:
    """Return actual audio duration in seconds from a FLAC ``STREAMINFO`` block."""
    try:
        with path.open("rb") as handle:
            hdr = handle.read(42)
    except OSError as _exc:
        return None
    if len(hdr) < 42 or hdr[:4] != b"fLaC":
        return None
    if (hdr[4] & 0x7F) != 0 or int.from_bytes(hdr[5:8], "big") != 34:
        return None
    packed = int.from_bytes(hdr[18:26], "big")
    rate = (packed >> 44) & 0xFFFFF
    total_samples = packed & 0xFFFFFFFFF
    if rate <= 0 or total_samples <= 0:
        return None
    return total_samples / rate


def _journal_durations(workspace_dir: Path) -> dict[str, float]:
    """Map raw segment filename to actual duration (seconds) from ``segment-journal``."""
    journal_dir = workspace_dir / "journal"
    if not journal_dir.is_dir():
        return {}
    durations: dict[str, float] = {}
    for jfile in sorted(journal_dir.glob("segments-*.jsonl")):
        try:
            text = jfile.read_text(encoding="utf-8")
        except OSError as _exc:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as _exc:
                continue
            raw_info = (entry.get("files") or {}).get("raw")
            if not isinstance(raw_info, dict):
                continue
            name = raw_info.get("name")
            frames = raw_info.get("frames")
            rate = raw_info.get("sample_rate_hz")
            if (
                isinstance(name, str)
                and isinstance(frames, int)
                and not isinstance(frames, bool)
                and frames > 0
                and isinstance(rate, int)
                and not isinstance(rate, bool)
                and rate > 0
            ):
                durations[name] = frames / rate
    return durations


def _segment_bounds(workspace_dir: Path) -> list[tuple[dt.datetime, dt.datetime, str]]:
    """Return sorted ``(start_utc, end_utc, filename)`` for all audio files in ``data/raw/``.

    Actual duration comes from ``segment-journal`` (``frames / sample_rate_hz``),
    WAV RIFF/data headers, or FLAC ``STREAMINFO`` headers, falling back to the
    filename's nominal duration token only when a file cannot be parsed.
    """
    raw_dir = workspace_dir / "data" / "raw"
    if not raw_dir.is_dir():
        return []
    journal_durs = _journal_durations(workspace_dir)
    found: list[tuple[dt.datetime, dt.datetime, str]] = []
    for entry in raw_dir.iterdir():
        if not entry.is_file() or not entry.name.endswith(_AUDIO_SUFFIXES):
            continue
        match = _SEGMENT_RE.match(entry.name)
        if not match:
            continue
        ts = dt.datetime.strptime(match.group("ts")[:-1], "%Y-%m-%dT%H-%M-%S").replace(
            tzinfo=dt.UTC
        )
        dur_s = journal_durs.get(entry.name)
        if dur_s is None:
            if entry.name.endswith(".wav"):
                dur_s = _wav_duration_s(entry)
            elif entry.name.endswith(".flac"):
                dur_s = _flac_duration_s(entry)
        if dur_s is None:
            dur_s = float(int(match.group("dur")))
        found.append((ts, ts + dt.timedelta(seconds=dur_s), entry.name))
    found.sort(key=lambda item: (item[0], item[2]))
    return found


def _measure_switch_gap_s(
    before_segments: list[tuple[dt.datetime, dt.datetime, str]],
    after_segments: list[tuple[dt.datetime, dt.datetime, str]],
) -> float | None:
    """Measure seconds without recording from the last segment before to the first after."""
    before_names = {item[2] for item in before_segments}
    new_after = [item for item in after_segments if item[2] not in before_names]
    if not before_segments or not new_after:
        return None
    last_end = before_segments[-1][1]
    first_start = new_after[0][0]
    return round(max(0.0, (first_start - last_end).total_seconds()), 3)


def _read_native_journal_raw_paths(workspace_dir: Path, workspace_name: str) -> list[str]:
    journal_dir = workspace_dir / "journal"
    if not journal_dir.is_dir():
        return []
    paths: list[str] = []
    for jfile in sorted(journal_dir.glob("segments-*.jsonl")):
        for line in jfile.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as _exc:
                continue
            raw_info = (entry.get("files") or {}).get("raw")
            if isinstance(raw_info, dict) and isinstance(raw_info.get("name"), str):
                paths.append(f"{workspace_name}/data/raw/{raw_info['name']}")
    return paths


def _any_row_indexed_sqlite(db_path: Path, raw_paths: list[str]) -> str | None:
    """Return any ``raw_path`` present in ``recordings``, raising on DB read failures."""
    if not raw_paths:
        return None
    queries: list[dict[str, Any]] = []
    for idx in range(0, len(raw_paths), _SQLITE_IN_CHUNK):
        batch = raw_paths[idx : idx + _SQLITE_IN_CHUNK]
        placeholders = ",".join("?" for _ in batch)
        queries.append(
            {
                "sql": (
                    f"SELECT raw_path FROM recordings WHERE raw_path IN ({placeholders}) LIMIT 1"
                ),
                "params": batch,
            }
        )
    try:
        batches = query_sqlite_ro(db_path, queries)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise RuntimeError(f"cannot query recordings in {db_path}: {exc}") from exc
    for rows in batches:
        if rows:
            return str(rows[0][0])
    return None


def read_and_validate_status(
    status_path: Path,
    *,
    expected_instance_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate one ``status.json`` against the ``service-status`` contract."""
    if not status_path.is_file():
        return None, "status_file_missing"
    try:
        doc = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"status_unreadable ({exc})"
    if not isinstance(doc, dict):
        return None, f"status_not_json_object (got {type(doc).__name__})"
    cv = doc.get("contract_version", 1)
    if isinstance(cv, bool) or not isinstance(cv, int) or cv < 1 or cv > _MAX_CONTRACT_VERSION:
        return None, f"status_invalid_contract_version ({cv!r})"
    ts = doc.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None, f"status_invalid_timestamp ({ts!r})"
    interval_raw = doc.get("interval_s")
    if interval_raw is not None and (
        isinstance(interval_raw, bool)
        or not isinstance(interval_raw, (int, float))
        or not math.isfinite(interval_raw)
        or interval_raw <= 0
    ):
        return None, f"status_invalid_interval_s ({interval_raw!r})"
    if expected_instance_id is not None:
        actual_inst = doc.get("instance_id")
        if not isinstance(actual_inst, str) or actual_inst != expected_instance_id:
            return (
                None,
                "status_instance_id_mismatch "
                f"(got={actual_inst!r}, expected={expected_instance_id!r})",
            )
    return doc, None


def _read_recorder_status(runtime_dir: Path, instance_id: str) -> dict[str, Any] | None:
    doc, _ = read_and_validate_status(
        runtime_dir / instance_id / "status.json",
        expected_instance_id=instance_id,
    )
    return doc


def _find_workspace_for_mic(data_root_dir: Path, mic_id: str) -> str | None:
    cfg_dir = data_root_dir / "config" / "recorder"
    candidates = [cfg_dir / f"{mic_id}.json"]
    if cfg_dir.is_dir():
        candidates.extend(sorted(cfg_dir.glob(f"{mic_id}.json.disabled-*"), reverse=True))
    for path in candidates:
        if path.is_file():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                ws = doc.get("workspace_name")
                if isinstance(ws, str) and ws:
                    return ws
            except (OSError, json.JSONDecodeError) as _exc:
                continue
    return None


def _run_preconditions(
    *,
    root: Path,
    api_url: str,
    data_root_arg: str | None,
    runtime_path_arg: str | None,
    mic_id: str | None,
    config_doc: dict[str, Any] | None,
    skip_api_mic_check: bool,
) -> tuple[bool, dict[str, Any], OwnerInfo, str, str, bool]:
    """Run all Step 1 preconditions without changing anything on disk."""
    data_root, runtime_path, env_exists = _resolve_paths(root, data_root_arg, runtime_path_arg)
    owner = _resolve_owner(root, data_root)
    data_root_dir = _under_root(root, data_root)

    checks: list[dict[str, Any]] = []
    microphones: list[dict[str, Any]] | None = None
    api_auth_required = False
    api_auth_reason: str | None = None
    db_path = data_root_dir / "database" / "silvasonic.db"
    config_inst = str(config_doc.get("instance_id", "")) if config_doc else ""

    # 1a. Running containers .flac support
    flac_check = _check_running_flac_support(
        owner, data_root_dir, api_url, allow_api=not skip_api_mic_check
    )
    checks.append(flac_check)

    # 1b. Every enabled microphone records (Station API)
    if not skip_api_mic_check:
        try:
            mic_check, microphones = _check_enabled_mics_recording(api_url, mic_id)
            checks.append(mic_check)
        except ApiAuthRequiredError as exc:
            api_auth_required = True
            api_auth_reason = str(exc)
            checks.append(
                {
                    "name": "microphones_recording",
                    "ok": False,
                    "undecided": True,
                    "api_auth_required": True,
                    "reason": api_auth_reason,
                    "issues": [api_auth_reason],
                }
            )
    else:
        checks.append(
            {
                "name": "microphones_recording",
                "ok": True,
                "skipped": True,
                "reason": "--microphone-is-off supplied",
            }
        )

    # 1c. Free disk space > janitor warning threshold + 1 day WAV across all enabled microphones
    space_issues: list[str] = []
    warning_pct: float | None = None
    try:
        warning_pct = _read_warning_percent(
            data_root_dir,
            api_url,
            allow_api=not skip_api_mic_check and not api_auth_required,
        )
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        space_issues.append(str(exc))

    if microphones is None:
        try:
            microphones = _read_enabled_microphones_sqlite(db_path, skip_hardware_id=config_inst)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            space_issues.append(str(exc))

    if space_issues or warning_pct is None:
        checks.append(
            {
                "name": "free_space",
                "ok": False,
                "issues": space_issues or ["cannot determine disk headroom requirements"],
            }
        )
    else:
        space_check = _check_free_space(
            data_root_dir,
            warning_percent=warning_pct,
            config_doc=config_doc,
            microphones=microphones,
        )
        checks.append(space_check)

    # 1d. station.env exists or init-env can run
    checks.append(
        {
            "name": "station_env",
            "ok": True,
            "present": env_exists,
            "data_root": data_root,
            "runtime_path": runtime_path,
            "station_user": owner.user,
            "will_init_env": not env_exists,
        }
    )

    all_ok = all(c["ok"] for c in checks)
    decidable_failed = [str(c["name"]) for c in checks if not c["ok"] and not c.get("undecided")]
    pre_data: dict[str, Any] = {"checks": checks}
    if api_auth_required:
        pre_data["api_auth_required"] = True
        if decidable_failed:
            pre_data["error"] = (
                f"handover preconditions failed ({', '.join(decidable_failed)}); "
                "resolve these failures before switching the microphone off"
            )
        else:
            pre_data["error"] = api_auth_reason
    elif decidable_failed:
        pre_data["error"] = f"handover preconditions failed ({', '.join(decidable_failed)})"
    return all_ok, pre_data, owner, data_root, runtime_path, env_exists


def _do_back(
    *,
    root: Path,
    api_url: str,
    data_root_arg: str | None,
    runtime_path_arg: str | None,
    mic_id: str,
    wait_recording: bool,
    wait_timeout_s: float,
    dry_run: bool,
) -> dict[str, Any]:
    """Execute ``handover.py back`` (also called automatically by ``forward`` abort criterion)."""
    data_root, runtime_path, _ = _resolve_paths(root, data_root_arg, runtime_path_arg)
    owner = _resolve_owner(root, data_root)
    data_root_dir = _under_root(root, data_root)
    runtime_dir = _under_root(root, runtime_path)
    workspace_name = _find_workspace_for_mic(data_root_dir, mic_id)
    workspace_dir = data_root_dir / "recorder" / workspace_name if workspace_name else None
    before_segments: list[tuple[dt.datetime, dt.datetime, str]] = []
    actions: list[str] = []
    changed_so_far: list[str] = []

    cfg_path = data_root_dir / "config" / "recorder" / f"{mic_id}.json"
    unit = f"silvasonic-recorder@{mic_id}.service"
    disabled_path: Path | None = None

    if not wait_recording:
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        disabled_name = f"{mic_id}.json.disabled-{stamp}"
        disabled_path = cfg_path.with_name(disabled_name)
        if dry_run:
            try:
                _check_no_symlinks_below_data_root(
                    data_root_dir, ["config", "recorder", f"{mic_id}.json"]
                )
            except RuntimeError as exc:
                raise HandoverError(
                    EXIT_ERROR,
                    f"failed to move native recorder config aside: {exc}",
                    failed_step="disable_native_config",
                    extra={"changed_so_far": changed_so_far, "actions": actions},
                ) from exc
            if cfg_path.is_file():
                actions.append(f"rename {cfg_path} -> {disabled_path}")
            else:
                disabled_path = None
        else:
            try:
                moved = _rename_data_root_file_as_owner(
                    data_root_dir,
                    ["config", "recorder"],
                    f"{mic_id}.json",
                    disabled_name,
                )
            except (OSError, RuntimeError) as exc:
                raise HandoverError(
                    EXIT_ERROR,
                    f"failed to move native recorder config aside: {exc}",
                    failed_step="disable_native_config",
                    extra={"changed_so_far": changed_so_far, "actions": actions},
                ) from exc
            if moved:
                actions.append(f"rename {cfg_path} -> {disabled_path}")
                changed_so_far.append(f"moved config aside to {disabled_path}")
                # Wait briefly for Recorder to finalise open segment and reach standby/stopped.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    st = _read_recorder_status(runtime_dir, mic_id)
                    rec = st.get("recorder") if isinstance(st, dict) else None
                    if isinstance(rec, dict) and rec.get("state") in ("standby", "stopped"):
                        break
                    time.sleep(0.1)
            else:
                disabled_path = None

        actions.append(f"run systemctl stop {unit}")
        if not dry_run:
            stop_deadline = time.monotonic() + min(wait_timeout_s, 1.0)
            proc_stop = _run_tool(["systemctl", "stop", unit])
            while proc_stop.returncode not in (0, 5) and time.monotonic() < stop_deadline:
                time.sleep(0.2)
                proc_stop = _run_tool(["systemctl", "stop", unit])
            if proc_stop.returncode not in (0, 5):
                detail = (
                    proc_stop.stderr.strip()
                    or proc_stop.stdout.strip()
                    or f"exit {proc_stop.returncode}"
                )
                raise HandoverError(
                    EXIT_ERROR,
                    f"systemctl stop {unit} failed: {detail}; stop {unit} manually and "
                    f"re-enable microphone {mic_id!r} in the Station web app",
                    failed_step="stop_native_unit",
                    extra={"changed_so_far": changed_so_far, "actions": actions},
                )
            changed_so_far.append(f"stopped {unit}")
            # Snapshot pre-switch segments AFTER the native Recorder has finalised and stopped,
            # BEFORE re-enabling the container Recorder.
            before_segments = _segment_bounds(workspace_dir) if workspace_dir else []

        actions.append(f"PATCH {api_url}/api/v1/microphones/<uuid> enabled=true")
        if not dry_run:
            enable_deadline = time.monotonic() + min(wait_timeout_s, 2.0)
            last_enable_err: str | None = None
            while True:
                try:
                    _set_microphone_enabled(api_url, mic_id, True)
                    changed_so_far.append(f"enabled microphone {mic_id} via Station API")
                    last_enable_err = None
                    break
                except ApiAuthRequiredError:
                    return {
                        "ok": True,
                        "command": "back",
                        "dry_run": False,
                        "microphone": mic_id,
                        "config_moved_to": str(disabled_path) if disabled_path else None,
                        "manual_action_required": True,
                        "instruction": (
                            f"Station API requires authentication. Switch microphone '{mic_id}' "
                            f"back on in the web app, then run: "
                            f"handover.py back --microphone {mic_id} --wait-recording"
                        ),
                        "switch_gap_s": None,
                        "changed_so_far": changed_so_far,
                        "actions": actions,
                    }
                except HandoverError as exc:
                    last_enable_err = str(exc)
                    if time.monotonic() >= enable_deadline:
                        break
                    time.sleep(0.2)
            if last_enable_err is not None:
                raise HandoverError(
                    EXIT_ERROR,
                    f"failed to re-enable microphone {mic_id!r} via Station API: "
                    f"{last_enable_err}; native unit is stopped and microphone {mic_id!r} is "
                    f"still off — re-enable it in the Station web app and run "
                    f"'handover.py back --microphone {mic_id} --wait-recording'",
                    failed_step="enable_microphone",
                    extra={"changed_so_far": changed_so_far, "actions": actions},
                )
    elif workspace_dir is not None and not dry_run:
        # In --wait-recording mode (auth-required flow), separate native journaled segments
        # from any post-switch container segments written after the operator toggled the mic on.
        all_now = _segment_bounds(workspace_dir)
        native_names = (
            {Path(p).name for p in _read_native_journal_raw_paths(workspace_dir, workspace_name)}
            if workspace_name
            else set()
        )
        native_segs = [seg for seg in all_now if seg[2] in native_names]
        if native_segs:
            last_native_start = native_segs[-1][0]
            before_segments = [
                seg for seg in all_now if seg[2] in native_names or seg[0] < last_native_start
            ]
        else:
            before_segments = all_now

    if dry_run:
        actions.append(f"wait up to {wait_timeout_s:.0f}s for container Recorder to record")
        return {
            "ok": True,
            "command": "back",
            "dry_run": True,
            "microphone": mic_id,
            "switch_gap_s": None,
            "actions": actions,
        }

    # Wait for container Recorder to be running, recording, and have promoted at least one
    # post-switch segment file (so switch_gap_s is measured from real files).
    before_names = {seg[2] for seg in before_segments}
    deadline = time.monotonic() + wait_timeout_s
    container_ready = False
    last_wait_reason = "container Recorder not running yet"
    after_segments: list[tuple[dt.datetime, dt.datetime, str]] = []
    while time.monotonic() < deadline:
        ws_check = workspace_name or mic_id
        try:
            c_running = _container_recorder_running(owner, mic_id, ws_check)
        except (HandoverError, OSError, RuntimeError) as exc:
            c_running = False
            last_wait_reason = f"podman ps failed ({exc})"
        else:
            if not c_running:
                last_wait_reason = "container Recorder not running yet"
        api_recording = False
        if c_running:
            try:
                _, _, page = _api_request(api_url, "GET", "/api/v1/microphones")
                for item in page.get("items", []):
                    if item.get("hardware_id") == mic_id:
                        api_recording = (item.get("recording") or {}).get("state") == "recording"
                if not api_recording:
                    last_wait_reason = "Station API does not report recording yet"
            except ApiAuthRequiredError:
                # In auth-required mode, accept running container once a post-switch segment lands.
                api_recording = c_running
            except HandoverError as exc:
                api_recording = False
                last_wait_reason = f"Station API check failed ({exc})"

        if c_running and api_recording:
            if workspace_dir is None:
                container_ready = True
                break
            after_segments = _segment_bounds(workspace_dir)
            if any(seg[2] not in before_names for seg in after_segments):
                container_ready = True
                break
            last_wait_reason = "waiting for first post-switch container segment"
        time.sleep(0.2)

    if not container_ready:
        raise HandoverError(
            EXIT_ERROR,
            (
                f"container Recorder for {mic_id!r} did not resume recording "
                f"within {wait_timeout_s:.1f}s ({last_wait_reason}); verify microphone "
                f"{mic_id!r} is enabled in the Station web app and inspect podman ps"
            ),
            failed_step="wait_container_recording",
            extra={"changed_so_far": changed_so_far, "actions": actions},
        )

    if workspace_dir is not None and not after_segments:
        after_segments = _segment_bounds(workspace_dir)
    switch_gap_s = _measure_switch_gap_s(before_segments, after_segments)
    return {
        "ok": True,
        "command": "back",
        "dry_run": False,
        "microphone": mic_id,
        "config_moved_to": str(disabled_path) if disabled_path else None,
        "manual_action_required": False,
        "switch_gap_s": switch_gap_s,
        "changed_so_far": changed_so_far,
        "actions": actions,
    }


def _load_config_file(config_src: Path) -> tuple[str, dict[str, Any]]:
    """Read and parse ``--config`` once, failing with ``EXIT_PRECONDITION`` on non-object JSON."""
    if not config_src.is_file():
        raise HandoverError(
            EXIT_PRECONDITION,
            f"config file not found: {config_src}",
            failed_step="preconditions",
        )
    try:
        raw_text = config_src.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"cannot read config file {config_src}: {exc}",
            failed_step="preconditions",
        ) from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise HandoverError(
            EXIT_PRECONDITION,
            f"config file {config_src} is not valid JSON: {exc}",
            failed_step="preconditions",
        ) from exc
    if not isinstance(parsed, dict):
        raise HandoverError(
            EXIT_PRECONDITION,
            f"config file {config_src} must be a JSON object (got {type(parsed).__name__})",
            failed_step="preconditions",
        )
    _extract_config_sizing(parsed, source=str(config_src))
    return raw_text, parsed


def cmd_check(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Run preconditions alone without changing anything."""
    config_doc: dict[str, Any] | None = None
    if args.config is not None:
        _, config_doc = _load_config_file(args.config)

    all_ok, pre_data, _, _, _, _ = _run_preconditions(
        root=args.root,
        api_url=args.api_url,
        data_root_arg=args.data_root,
        runtime_path_arg=args.runtime_path,
        mic_id=args.microphone,
        config_doc=config_doc,
        skip_api_mic_check=False,
    )
    payload = {
        "ok": all_ok,
        "command": "check",
        "dry_run": args.dry_run,
        **pre_data,
    }
    has_decidable_failure = any(
        not c["ok"] and not c.get("undecided") for c in pre_data.get("checks", [])
    )
    if pre_data.get("api_auth_required") and not has_decidable_failure:
        return EXIT_AUTH_REQUIRED, payload
    return (EXIT_OK if all_ok else EXIT_PRECONDITION), payload


def cmd_forward(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Execute Stage 1 handover steps 1 to 9 in strict order."""
    root: Path = args.root
    dry_run: bool = args.dry_run
    mic_id: str = args.microphone
    tarball: Path = args.tarball
    config_src: Path = args.config
    install_script: Path = args.install_script
    accept_script: Path | None = args.accept_script

    config_text, config_doc = _load_config_file(config_src)
    workspace_name = str(config_doc.get("workspace_name", ""))
    device_cfg = config_doc.get("device")
    if not workspace_name or not isinstance(device_cfg, dict):
        raise HandoverError(
            EXIT_PRECONDITION,
            "config file must define workspace_name and device",
            failed_step="preconditions",
        )

    steps_completed: list[str] = []
    steps_skipped: list[str] = []
    changed_so_far: list[str] = []
    actions: list[str] = []

    # Step 1: Preconditions (+ init-env if station.env absent)
    pre_ok, pre_data, owner, data_root, runtime_path, env_exists = _run_preconditions(
        root=root,
        api_url=args.api_url,
        data_root_arg=args.data_root,
        runtime_path_arg=args.runtime_path,
        mic_id=mic_id,
        config_doc=config_doc,
        skip_api_mic_check=args.microphone_is_off,
    )
    if not pre_ok:
        has_decidable_failure = any(
            not c["ok"] and not c.get("undecided") for c in pre_data.get("checks", [])
        )
        if pre_data.get("api_auth_required") and not has_decidable_failure:
            raise HandoverError(
                EXIT_AUTH_REQUIRED,
                str(pre_data.get("error") or "Station API requires authentication"),
                failed_step="preconditions",
                extra={
                    "api_auth_required": True,
                    "preconditions": pre_data["checks"],
                    "steps_completed": steps_completed,
                    "changed_so_far": changed_so_far,
                },
            )
        extra_fail: dict[str, Any] = {
            "preconditions": pre_data["checks"],
            "steps_completed": steps_completed,
            "changed_so_far": changed_so_far,
        }
        if pre_data.get("api_auth_required"):
            extra_fail["api_auth_required"] = True
        raise HandoverError(
            EXIT_PRECONDITION,
            str(pre_data.get("error") or "one or more handover preconditions failed"),
            failed_step="preconditions",
            extra=extra_fail,
        )

    if not env_exists:
        actions.append(
            f"run install.py init-env --data-root {data_root} --runtime-path {runtime_path}"
        )
        if not dry_run:
            proc_env = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(install_script),
                    "--root",
                    str(root),
                    "init-env",
                    "--data-root",
                    data_root,
                    "--runtime-path",
                    runtime_path,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc_env.returncode != 0:
                raise HandoverError(
                    EXIT_ERROR,
                    f"init-env failed: {proc_env.stdout.strip() or proc_env.stderr.strip()}",
                    failed_step="preconditions",
                    extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
                )
            changed_so_far.append("initialized /etc/silvasonic/station.env")

    steps_completed.append("preconditions")
    data_root_dir = _under_root(root, data_root)
    runtime_dir = _under_root(root, runtime_path)
    workspace_dir = data_root_dir / "recorder" / workspace_name

    if dry_run:
        actions.extend(
            [
                f"run install.py install {tarball}",
                f"run check-config --instance {mic_id} {config_src} as {owner.user}",
                (
                    "skip API microphone disable (--microphone-is-off)"
                    if args.microphone_is_off
                    else f"PATCH {args.api_url}/api/v1/microphones/<uuid> enabled=false"
                ),
                (
                    f"wait up to {args.device_free_timeout:.0f}s "
                    "for container Recorder gone and ALSA closed"
                ),
                (
                    "place config atomically at "
                    f"{data_root_dir / 'config' / 'recorder' / f'{mic_id}.json'}"
                ),
                f"start silvasonic-recorder@{mic_id}.service and wait for recording",
                f"run accept_recorder.py --window {args.accept_window} --fault sigkill",
                f"wait up to {args.abort_after:.0f}s for native recordings row in SQLite",
            ]
        )
        return EXIT_OK, {
            "ok": True,
            "command": "forward",
            "dry_run": True,
            "microphone": mic_id,
            "preconditions": pre_data["checks"],
            "actions": actions,
        }

    # Step 2: Install release
    proc_inst = subprocess.run(
        [
            sys.executable,
            "-I",
            str(install_script),
            "--root",
            str(root),
            "install",
            str(tarball),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc_inst.returncode != 0:
        raise HandoverError(
            EXIT_ERROR,
            f"release install failed: {proc_inst.stdout.strip() or proc_inst.stderr.strip()}",
            failed_step="install",
            extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
        )
    steps_completed.append("install")
    changed_so_far.append(f"installed release from {tarball.name}")

    # Step 3: Stage config bytes as data-root owner and validate the staged file (O-11)
    current_link = root / _CURRENT_REL
    release_dir = (
        root / _RELEASES_REL / Path(os.readlink(current_link)).name
        if current_link.is_symlink()
        else None
    )
    binary = release_dir / "bin" / "silvasonic-recorder" if release_dir else Path("")
    staged_name = _generate_tmp_name(f"{mic_id}.json")
    staged_path = data_root_dir / "config" / "recorder" / staged_name
    staged_pending = False
    try:
        try:
            _stage_data_root_file_as_owner(
                data_root_dir,
                ["config", "recorder"],
                staged_name,
                config_text,
                mode=0o644,
                dir_mode=0o755,
                create_parents=True,
            )
            staged_pending = True
        except (OSError, RuntimeError) as exc:
            raise HandoverError(
                EXIT_ERROR,
                f"failed to stage native recorder config below {data_root_dir}: {exc}",
                failed_step="check_config",
                extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
            ) from exc

        proc_cfg = _run_as_station_user(
            owner, [str(binary), "check-config", "--instance", mic_id, str(staged_path)]
        )
        if proc_cfg.returncode != 0:
            detail = (
                proc_cfg.stderr.strip() or proc_cfg.stdout.strip() or f"exit {proc_cfg.returncode}"
            )
            raise HandoverError(
                EXIT_ERROR,
                f"check-config rejected staged config from {config_src}: {detail}",
                failed_step="check_config",
                extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
            )
        steps_completed.append("check_config")

        # Step 4: Switch microphone off through Station API (unless --microphone-is-off)
        if not args.microphone_is_off:
            disable_deadline = time.monotonic() + min(args.device_free_timeout, 2.0)
            while True:
                try:
                    _set_microphone_enabled(args.api_url, mic_id, False)
                    break
                except ApiAuthRequiredError as exc:
                    raise HandoverError(
                        EXIT_AUTH_REQUIRED,
                        str(exc),
                        failed_step="disable_microphone",
                        extra={
                            **exc.extra,
                            "steps_completed": steps_completed,
                            "changed_so_far": changed_so_far,
                        },
                    ) from exc
                except HandoverError as exc:
                    # Retry transient unreachable/timeout API errors briefly; fail fast on 4xx/5xx.
                    if exc.code == EXIT_PRECONDITION and time.monotonic() < disable_deadline:
                        time.sleep(0.2)
                        continue
                    # After Step 2 installed the release, never report EXIT_PRECONDITION.
                    err_code = EXIT_ERROR if exc.code == EXIT_PRECONDITION else exc.code
                    raise HandoverError(
                        err_code,
                        f"{exc}; check Station API status — microphone {mic_id!r} may still be "
                        f"controlled by the container Recorder",
                        failed_step="disable_microphone",
                        extra={
                            **exc.extra,
                            "steps_completed": steps_completed,
                            "changed_so_far": changed_so_far,
                        },
                    ) from exc
            changed_so_far.append(f"disabled microphone {mic_id} via Station API")
            steps_completed.append("disable_microphone")
        else:
            steps_skipped.append("disable_microphone")

        mic_off_remediation = (
            f"microphone {mic_id!r} is currently off — re-enable it in the Station web app "
            f"or run 'handover.py back --microphone {mic_id}'"
        )

        # Step 5: Wait until container Recorder is gone (podman ps) and ALSA substream closed
        deadline = time.monotonic() + args.device_free_timeout
        free_ok = False
        last_reason = "container still running or ALSA open"
        while time.monotonic() < deadline:
            try:
                c_running = _container_recorder_running(owner, mic_id, workspace_name)
            except (HandoverError, OSError, RuntimeError) as exc:
                last_reason = f"podman ps failed ({exc})"
                time.sleep(0.1)
                continue
            alsa_closed, alsa_msg = _alsa_device_is_closed(root, device_cfg)
            if not c_running and alsa_closed:
                free_ok = True
                break
            last_reason = (
                "container Recorder still running"
                if c_running
                else f"ALSA device not free ({alsa_msg})"
            )
            time.sleep(0.1)

        if not free_ok:
            raise HandoverError(
                EXIT_ERROR,
                (
                    f"capture device did not become free within "
                    f"{args.device_free_timeout:.1f}s: {last_reason}; {mic_off_remediation}"
                ),
                failed_step="wait_device_free",
                extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
            )
        steps_completed.append("wait_device_free")
        # Snapshot pre-switch segments AFTER the container Recorder is gone and ALSA closed.
        before_segments = _segment_bounds(workspace_dir)
        before_journal_paths = set(_read_native_journal_raw_paths(workspace_dir, workspace_name))

        # Step 6: Atomically rename the Step-3-validated staged config into place as owner
        placed_cfg = data_root_dir / "config" / "recorder" / f"{mic_id}.json"
        try:
            moved = _rename_data_root_file_as_owner(
                data_root_dir,
                ["config", "recorder"],
                staged_name,
                f"{mic_id}.json",
                exclusive_dst=False,
            )
            if not moved:
                raise RuntimeError(f"staged config '{staged_name}' disappeared before Step 6")
            staged_pending = False
        except (OSError, RuntimeError) as exc:
            raise HandoverError(
                EXIT_ERROR,
                (
                    f"failed to place native recorder config at {placed_cfg}: {exc}; "
                    f"{mic_off_remediation}"
                ),
                failed_step="place_config",
                extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
            ) from exc
        steps_completed.append("place_config")
        changed_so_far.append(f"placed native recorder config at {placed_cfg}")
    finally:
        if staged_pending:
            with contextlib.suppress(OSError, RuntimeError):
                _unlink_data_root_file_as_owner(data_root_dir, ["config", "recorder"], staged_name)

    # Step 7: Start native unit and wait for active unit + fresh matching status == recording
    expected_release = release_dir.name if release_dir is not None else None
    status_path = runtime_dir / mic_id / "status.json"
    before_mtime_ns = status_path.stat().st_mtime_ns if status_path.is_file() else 0
    step7_started_wall = time.time()
    unit = f"silvasonic-recorder@{mic_id}.service"
    start_retry_deadline = time.monotonic() + min(args.start_timeout, 2.0)
    proc_start = _run_tool(["systemctl", "start", unit])
    while proc_start.returncode != 0 and time.monotonic() < start_retry_deadline:
        time.sleep(0.2)
        proc_start = _run_tool(["systemctl", "start", unit])
    if proc_start.returncode != 0:
        detail = proc_start.stderr.strip() or proc_start.stdout.strip()
        raise HandoverError(
            EXIT_ERROR,
            f"systemctl start {unit} failed: {detail}; {mic_off_remediation}",
            failed_step="start_native_unit",
            extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
        )
    changed_so_far.append(f"started {unit}")

    deadline = time.monotonic() + args.start_timeout
    recording_reached = False
    last_reason = "status_not_updated"
    while time.monotonic() < deadline:
        active_proc = _run_tool(["systemctl", "is-active", unit])
        if active_proc.returncode != 0 or active_proc.stdout.strip() != "active":
            last_reason = "unit_not_active"
        else:
            st, st_err = read_and_validate_status(status_path, expected_instance_id=mic_id)
            if st is None:
                last_reason = st_err or "status_invalid"
            else:
                try:
                    st_stat = status_path.stat()
                except OSError as exc:
                    last_reason = f"status_stat_failed ({exc})"
                else:
                    ts_val = float(st["timestamp"])
                    written_after = (
                        st_stat.st_mtime_ns > before_mtime_ns and ts_val >= step7_started_wall - 2.0
                        if before_mtime_ns > 0
                        else ts_val >= step7_started_wall - 2.0
                    )
                    rec = st.get("recorder")
                    state = rec.get("state") if isinstance(rec, dict) else None
                    if not written_after:
                        last_reason = "status_not_updated_after_start"
                    elif expected_release is not None and st.get("version") != expected_release:
                        last_reason = (
                            f"version_mismatch (got={st.get('version')!r}, "
                            f"expected={expected_release!r})"
                        )
                    elif state != "recording":
                        last_reason = f"recorder_state={state!r}"
                    else:
                        recording_reached = True
                        break
        time.sleep(0.1)

    if not recording_reached:
        raise HandoverError(
            EXIT_ERROR,
            f"{unit} did not reach state 'recording' within {args.start_timeout:.1f}s "
            f"({last_reason}); {mic_off_remediation}",
            failed_step="start_native_unit",
            extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
        )
    steps_completed.append("start_native_unit")

    # Step 8: Run acceptance check as station user with --window and --fault sigkill
    resolved_accept = (
        accept_script
        if accept_script is not None
        else (
            release_dir / "deploy" / "native" / "accept_recorder.py"
            if release_dir is not None
            and (release_dir / "deploy" / "native" / "accept_recorder.py").is_file()
            else Path(__file__).resolve().parent / "accept_recorder.py"
        )
    )
    proc_acc = _run_as_station_user(
        owner,
        [
            sys.executable,
            "-I",
            str(resolved_accept),
            "--root",
            str(root),
            "--window",
            str(args.accept_window),
            "--fault",
            "sigkill",
            "--config",
            str(placed_cfg),
        ],
    )
    if proc_acc.returncode != 0:
        detail = proc_acc.stdout.strip() or proc_acc.stderr.strip()
        raise HandoverError(
            EXIT_ERROR,
            f"acceptance check failed: {detail}; {mic_off_remediation}",
            failed_step="acceptance",
            extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
        )
    steps_completed.append("acceptance")

    # Step 9: Abort criterion — wait up to --abort-after seconds from the first native segment
    # of this handover for a recordings row in SQLite (ignoring any prior soak's journals).
    db_path = data_root_dir / "database" / "silvasonic.db"
    first_native_wall: float | None = None
    indexed_row: str | None = None
    last_db_err: str | None = None
    db_succeeded_once = False
    while True:
        all_native_paths = _read_native_journal_raw_paths(workspace_dir, workspace_name)
        current_native_paths = [p for p in all_native_paths if p not in before_journal_paths]
        if current_native_paths:
            if first_native_wall is None:
                mtimes: list[float] = []
                for rel in current_native_paths:
                    fpath = workspace_dir / "data" / "raw" / Path(rel).name
                    if fpath.is_file():
                        mtimes.append(fpath.stat().st_mtime)
                first_native_wall = (
                    max(step7_started_wall, min(mtimes)) if mtimes else step7_started_wall
                )
            try:
                indexed_row = _any_row_indexed_sqlite(db_path, current_native_paths)
                db_succeeded_once = True
                last_db_err = None
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                last_db_err = str(exc)
            if indexed_row is not None:
                break
        anchor_wall = first_native_wall if first_native_wall is not None else step7_started_wall
        if time.time() >= anchor_wall + args.abort_after:
            break
        time.sleep(0.1)

    if indexed_row is None and last_db_err is not None and not db_succeeded_once:
        raise HandoverError(
            EXIT_ERROR,
            f"failed to query station database for indexed recordings: {last_db_err}; "
            f"{mic_off_remediation}",
            failed_step="verify_indexed",
            extra={"steps_completed": steps_completed, "changed_so_far": changed_so_far},
        )

    if indexed_row is None:
        # Automatic abort -> run `back` cleanly!
        try:
            back_res = _do_back(
                root=root,
                api_url=args.api_url,
                data_root_arg=data_root,
                runtime_path_arg=runtime_path,
                mic_id=mic_id,
                wait_recording=False,
                wait_timeout_s=args.wait_timeout,
                dry_run=False,
            )
        except HandoverError as back_exc:
            back_res = {"ok": False, "error": str(back_exc)}
        raise HandoverError(
            EXIT_ABORTED,
            f"abort criterion: no recordings row appeared for any native segment within "
            f"{args.abort_after:.1f}s; executed automatic back",
            failed_step="verify_indexed",
            extra={
                "steps_completed": steps_completed,
                "changed_so_far": changed_so_far,
                "aborted_to_back": True,
                "back_result": back_res,
            },
        )

    steps_completed.append("verify_indexed")
    after_segments = _segment_bounds(workspace_dir)
    switch_gap_s = _measure_switch_gap_s(before_segments, after_segments)

    return EXIT_OK, {
        "ok": True,
        "command": "forward",
        "dry_run": False,
        "microphone": mic_id,
        "indexed_native_row": indexed_row,
        "switch_gap_s": switch_gap_s,
        "steps_completed": steps_completed,
        "steps_skipped": steps_skipped,
        "changed_so_far": changed_so_far,
    }


def cmd_back(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Execute Stage 1 handover back to the container Recorder."""
    res = _do_back(
        root=args.root,
        api_url=args.api_url,
        data_root_arg=args.data_root,
        runtime_path_arg=args.runtime_path,
        mic_id=args.microphone,
        wait_recording=args.wait_recording,
        wait_timeout_s=args.wait_timeout,
        dry_run=args.dry_run,
    )
    return EXIT_OK, res


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for ``deploy/native/handover.py``."""
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        prog="handover.py",
        description="Stage 1 native Recorder hand-over (check, forward, back).",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", type=Path, default=Path("/"), help="Root prefix (default: /).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned actions without changing files, API state, or units.",
    )
    parser.add_argument(
        "--api-url",
        default="http://127.0.0.1:8000",
        help="Local Station API base URL (takes no credentials; default: http://127.0.0.1:8000).",
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="Existing station data root (used when /etc/silvasonic/station.env is absent).",
    )
    parser.add_argument(
        "--runtime-path",
        default="/run/silvasonic",
        help="Station runtime directory (default: /run/silvasonic).",
    )
    parser.add_argument(
        "--install-script",
        type=Path,
        default=here / "install.py",
        help="Path to deploy/native/install.py.",
    )
    parser.add_argument(
        "--accept-script",
        type=Path,
        default=None,
        help=(
            "Optional path to accept_recorder.py "
            "(default: installed release's deploy/native/accept_recorder.py)."
        ),
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_chk = sub.add_parser("check", help="Run handover preconditions without changing anything.")
    p_chk.add_argument("--microphone", default=None, help="Target microphone instance_id.")
    p_chk.add_argument("--config", type=Path, default=None, help="Hand-written recorder config.")
    p_chk.set_defaults(func=cmd_check)

    p_fwd = sub.add_parser(
        "forward", help="Install release and switch one microphone to the native Recorder."
    )
    p_fwd.add_argument("tarball", type=Path, help="Release .tar.zst tarball to install.")
    p_fwd.add_argument("--microphone", required=True, help="Target microphone instance_id.")
    p_fwd.add_argument("--config", type=Path, required=True, help="Hand-written recorder config.")
    p_fwd.add_argument(
        "--microphone-is-off",
        action="store_true",
        help="Skip Station API disable step (operator already switched microphone off in app).",
    )
    p_fwd.add_argument(
        "--device-free-timeout",
        type=float,
        default=DEFAULT_DEVICE_FREE_TIMEOUT_S,
        help=(
            "Seconds to wait for container exit & ALSA closed "
            f"(default: {DEFAULT_DEVICE_FREE_TIMEOUT_S})."
        ),
    )
    p_fwd.add_argument(
        "--start-timeout",
        type=float,
        default=DEFAULT_START_TIMEOUT_S,
        help=(
            "Seconds to wait for native Recorder recording state "
            f"(default: {DEFAULT_START_TIMEOUT_S})."
        ),
    )
    p_fwd.add_argument(
        "--accept-window",
        type=float,
        default=120.0,
        help="Observation window seconds passed to accept_recorder.py (default: 120).",
    )
    p_fwd.add_argument(
        "--abort-after",
        type=float,
        default=DEFAULT_ABORT_AFTER_S,
        help=(
            "Abort and run 'back' if no native recordings row appears "
            f"(default: {DEFAULT_ABORT_AFTER_S}s)."
        ),
    )
    p_fwd.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_BACK_WAIT_TIMEOUT_S,
        help=(
            "Seconds to wait for container Recorder if abort triggers back "
            f"(default: {DEFAULT_BACK_WAIT_TIMEOUT_S})."
        ),
    )
    p_fwd.set_defaults(func=cmd_forward)

    p_back = sub.add_parser("back", help="Move config aside, stop native unit, restore container.")
    p_back.add_argument("--microphone", required=True, help="Target microphone instance_id.")
    p_back.add_argument(
        "--wait-recording",
        action="store_true",
        help="Wait for the container Recorder after operator re-enabled microphone in the app.",
    )
    p_back.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_BACK_WAIT_TIMEOUT_S,
        help=(
            "Seconds to wait for container Recorder to record "
            f"(default: {DEFAULT_BACK_WAIT_TIMEOUT_S})."
        ),
    )
    p_back.set_defaults(func=cmd_back)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint printing one JSON object to stdout."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _verify_root_only_writable(Path(__file__), label="handover.py")
        _verify_root_only_writable(args.install_script, label="--install-script")
        cfg_arg = getattr(args, "config", None)
        if cfg_arg is not None:
            _verify_root_only_writable(cfg_arg, label="--config")
        code, payload = args.func(args)
    except HandoverError as exc:
        err_payload: dict[str, Any] = {
            "ok": False,
            "command": args.command,
            "exit_code": exc.code,
            "error_type": type(exc).__name__,
            "error": str(exc),
            **({"failed_step": exc.failed_step} if exc.failed_step else {}),
            **exc.extra,
        }
        print(json.dumps(err_payload, indent=2))
        return exc.code
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        unexpected_payload: dict[str, Any] = {
            "ok": False,
            "command": getattr(args, "command", None),
            "exit_code": EXIT_ERROR,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        print(json.dumps(unexpected_payload, indent=2))
        return EXIT_ERROR
    print(json.dumps(payload, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
