"""Unit tests for ``deploy/native/accept_recorder.py`` (WP-R2c P-6, R3).

Exercises the acceptance check against a fabricated ``--root`` tree with
fabricated workspaces, segment journals, audio files, status files, a real
SQLite database opened read-only, fake ``systemctl``, and a fake
``silvasonic-recorder`` binary implementing ``verify``.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import contextlib
import dataclasses
import datetime as dt
import errno
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pwd
import secrets
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_ACCEPT_SCRIPT = _ROOT / "deploy" / "native" / "accept_recorder.py"
_PYPROJECT_DEFAULT_TIMEOUT_S = float(
    tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"][
        "ini_options"
    ]["timeout"]
)
_DEFAULT_CONFIG_FAULT_TIMEOUT_S = 5.0
_DEFAULT_SIGKILL_RESTART_DELAY_S = 5.0
_FAULT_BUDGET_HEADROOM_S = 10.0
# Strictly above Linux's kernel PID_MAX_LIMIT (4_194_304) and any victim.pid + 1000
# respawn PID, so no real child process can ever collide with the fixture's default PID.
_FAKE_DEFAULT_PID = 5_000_000

_MUTATION_HOOK_BOOTSTRAP = """
import importlib.util, os, sys, time
from pathlib import Path

script_path = Path(sys.argv[1])
hook_op = os.environ["SILVASONIC_TEST_HOOK_OP"]
marker_path = Path(os.environ["SILVASONIC_TEST_HOOK_MARKER"])
release_raw = os.environ.get("SILVASONIC_TEST_HOOK_RELEASE", "")
release_path = Path(release_raw) if release_raw else None
wait_limit_s = float(os.environ.get("SILVASONIC_TEST_HOOK_WAIT_S", "30.0"))
hook_phase = os.environ.get("SILVASONIC_TEST_HOOK_PHASE", "after_mutation")

spec = importlib.util.spec_from_file_location("silvasonic_accept_hooked", script_path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)


def _rendezvous(label):
    tmp = marker_path.with_suffix(".tmp")
    tmp.write_text(label, encoding="utf-8")
    os.replace(tmp, marker_path)
    deadline = time.monotonic() + wait_limit_s
    while time.monotonic() < deadline:
        if release_path is not None and release_path.exists():
            break
        time.sleep(0.01)


orig_fs_op = mod._data_root_fs_op
mutated = False
rendezvous_done = False


def _hooked_fs_op(data_root_dir, op, **kwargs):
    global mutated, rendezvous_done
    res = orig_fs_op(data_root_dir, op, **kwargs)
    if not mutated and op.get("op") == hook_op:
        mutated = True
        if hook_phase == "after_mutation" and not rendezvous_done:
            rendezvous_done = True
            _rendezvous(hook_op)
    return res


mod._data_root_fs_op = _hooked_fs_op

if hook_phase == "wait_loop":
    orig_load_journal = mod._load_journal_entries

    def _hooked_load_journal(workspace_dir):
        global rendezvous_done
        res = orig_load_journal(workspace_dir)
        if mutated and not rendezvous_done:
            rendezvous_done = True
            _rendezvous("wait_loop")
        return res

    mod._load_journal_entries = _hooked_load_journal

sys.exit(mod.main(sys.argv[2:]))
""".strip()


def _parse_systemd_duration_s(
    raw: str, *, default: float = _DEFAULT_SIGKILL_RESTART_DELAY_S
) -> float:
    """Parse systemd duration strings (``2s``, ``500ms``, ``1min``) matching accept_recorder.py."""
    text = raw.strip().lower()
    if not text:
        return default
    for suffix, scale in (("ms", 0.001), ("us", 1e-6), ("min", 60.0), ("s", 1.0)):
        if text.endswith(suffix):
            num = text[: -len(suffix)].strip()
            try:
                return float(num) * scale
            except ValueError:
                return default
    try:
        return float(text)
    except ValueError:
        return default


def _read_max_restart_delay_s(root: Path) -> float:
    """Return the max ``RestartUSec`` in ``root.parent/systemctl-state.json`` (default 5.0 s)."""
    state_file = root.parent / "systemctl-state.json"
    delays: list[float] = []
    if state_file.is_file():
        try:
            doc = json.loads(state_file.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            doc = None
        if isinstance(doc, dict):
            for unit_info in doc.values():
                if isinstance(unit_info, dict) and isinstance(unit_info.get("RestartUSec"), str):
                    delays.append(_parse_systemd_duration_s(unit_info["RestartUSec"]))
    return max(delays) if delays else _DEFAULT_SIGKILL_RESTART_DELAY_S


def _release_rendezvous(release_marker: Path) -> None:
    """Atomically write the 'go' marker releasing a child parked in the mutation rendezvous."""
    tmp = release_marker.with_suffix(".tmp")
    tmp.write_text("go", encoding="utf-8")
    os.replace(tmp, release_marker)


def _spawn_accept_with_mutation_hook(
    env: _FakeStationEnv,
    argv: list[str],
    *,
    hook_op: str,
    ready_marker: Path,
    release_marker: Path | None = None,
    wait_limit_s: float = 30.0,
    hook_phase: str = "after_mutation",
) -> subprocess.Popen[str]:
    """Spawn ``accept_recorder.py`` with a bounded rendezvous after ``hook_op`` completes."""
    proc_env = {
        **os.environ,
        "PATH": f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "TMPDIR": str(env.tmp_dir),
        "TEMP": str(env.tmp_dir),
        "TMP": str(env.tmp_dir),
        "SILVASONIC_TEST_HOOK_OP": hook_op,
        "SILVASONIC_TEST_HOOK_MARKER": str(ready_marker),
        "SILVASONIC_TEST_HOOK_RELEASE": str(release_marker) if release_marker is not None else "",
        "SILVASONIC_TEST_HOOK_WAIT_S": str(wait_limit_s),
        "SILVASONIC_TEST_HOOK_PHASE": hook_phase,
    }
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            _MUTATION_HOOK_BOOTSTRAP,
            str(_ACCEPT_SCRIPT),
            "--root",
            str(env.root),
            *argv,
        ],
        env=proc_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _read_max_segment_duration_s(root: Path) -> float:
    """Return the max ``segment_duration_s`` in ``root``'s recorder configs (default 10.0 s)."""
    cfg_dir = root / "var" / "lib" / "silvasonic" / "config" / "recorder"
    durations: list[float] = []
    if cfg_dir.is_dir():
        for cfg_path in cfg_dir.glob("*.json"):
            if cfg_path.name.startswith(".") or cfg_path.is_symlink():
                continue
            try:
                doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            except OSError, json.JSONDecodeError:
                continue
            stream = doc.get("stream") if isinstance(doc, dict) else None
            if isinstance(stream, dict):
                dur = stream.get("segment_duration_s")
                if isinstance(dur, int | float) and not isinstance(dur, bool) and dur > 0:
                    durations.append(float(dur))
    return max(durations) if durations else 10.0


class _FaultTimeoutBudgetTracker:
    """Accumulates worst-case ``accept_recorder.py`` fault wait seconds observed at runtime."""

    def __init__(self, effective_timeout_s: float) -> None:
        self.effective_timeout_s = effective_timeout_s
        self.worst_case_wait_s = 0.0
        self.recorded_calls: list[tuple[list[str], float]] = []

    def record_argv(self, argv: list[str]) -> float:
        """Compute and accumulate the worst-case fault wait for one invocation."""
        if "--soak" in argv:
            return 0.0
        fault_timeout_override: float | None = None
        root_path: Path | None = None
        faults: list[str] = []
        has_usb_unbind = False

        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok == "--fault-timeout" and i + 1 < len(argv):
                with contextlib.suppress(ValueError):
                    fault_timeout_override = float(argv[i + 1])
                i += 2
            elif tok.startswith("--fault-timeout="):
                with contextlib.suppress(ValueError):
                    fault_timeout_override = float(tok.split("=", 1)[1])
                i += 1
            elif tok == "--root" and i + 1 < len(argv):
                root_path = Path(argv[i + 1])
                i += 2
            elif tok.startswith("--root="):
                root_path = Path(tok.split("=", 1)[1])
                i += 1
            elif tok == "--fault" and i + 1 < len(argv):
                faults.append(argv[i + 1])
                i += 2
            elif tok.startswith("--fault="):
                faults.append(tok.split("=", 1)[1])
                i += 1
            elif tok == "--fault-usb-unbind" or tok.startswith("--fault-usb-unbind="):
                has_usb_unbind = True
                i += 2 if tok == "--fault-usb-unbind" else 1
            else:
                i += 1

        if not faults and not has_usb_unbind:
            return 0.0

        seg_dur = _read_max_segment_duration_s(root_path) if root_path is not None else 10.0
        config_wait = (
            fault_timeout_override
            if fault_timeout_override is not None
            else _DEFAULT_CONFIG_FAULT_TIMEOUT_S
        )
        restart_delay = (
            _read_max_restart_delay_s(root_path)
            if root_path is not None
            else _DEFAULT_SIGKILL_RESTART_DELAY_S
        )
        sigkill_restart_wait = (
            fault_timeout_override if fault_timeout_override is not None else restart_delay + 10.0
        )
        call_wait = 0.0
        for kind in faults:
            if kind in ("config-change", "config-remove"):
                call_wait += 2.0 * config_wait
            elif kind == "sigkill":
                call_wait += sigkill_restart_wait + seg_dur + 10.0
        if has_usb_unbind:
            call_wait += 2.0 * config_wait

        self.worst_case_wait_s += call_wait
        self.recorded_calls.append((list(argv), call_wait))
        return call_wait

    def assert_within_budget(self, node_id: str) -> None:
        """Fail if pytest-timeout could kill this test before worst-case fault waits finish."""
        if self.worst_case_wait_s <= 0.0:
            return
        needed = self.worst_case_wait_s + _FAULT_BUDGET_HEADROOM_S
        assert self.effective_timeout_s >= needed, (
            f"{node_id}: pytest timeout={self.effective_timeout_s:.1f}s < "
            f"worst-case runtime fault waits {self.worst_case_wait_s:.1f}s "
            f"+ {_FAULT_BUDGET_HEADROOM_S:.0f}s headroom "
            f"({len(self.recorded_calls)} fault call(s))"
        )


@pytest.fixture(autouse=True)
def _enforce_fault_timeout_budget(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Verify at runtime that every fault test's pytest timeout covers its worst-case waits."""
    effective_timeout = _PYPROJECT_DEFAULT_TIMEOUT_S
    mark = request.node.get_closest_marker("timeout")
    if mark is not None:
        if mark.args:
            effective_timeout = float(mark.args[0])
        elif "timeout" in mark.kwargs:
            effective_timeout = float(mark.kwargs["timeout"])

    tracker = _FaultTimeoutBudgetTracker(effective_timeout)
    accept_str = str(_ACCEPT_SCRIPT)
    real_popen_init = subprocess.Popen.__init__
    real_parse_args = argparse.ArgumentParser.parse_args

    def _extract_accept_argv(cmd: Any) -> list[str] | None:
        if not isinstance(cmd, list | tuple):
            return None
        str_cmd = [os.fspath(item) if isinstance(item, Path) else str(item) for item in cmd]
        for idx, tok in enumerate(str_cmd):
            if tok == accept_str:
                return str_cmd[idx + 1 :]
        return None

    def _wrapped_popen_init(self_p: Any, args: Any, *rest: Any, **kwargs: Any) -> None:
        argv = _extract_accept_argv(args)
        if argv is not None:
            tracker.record_argv(argv)
        real_popen_init(self_p, args, *rest, **kwargs)

    def _wrapped_parse_args(
        self_parser: argparse.ArgumentParser,
        args: Any = None,
        namespace: Any = None,
    ) -> argparse.Namespace:
        if self_parser.prog == "accept_recorder.py" and isinstance(args, list | tuple):
            tracker.record_argv([str(a) for a in args])
        return real_parse_args(self_parser, args, namespace)

    monkeypatch.setattr(subprocess.Popen, "__init__", _wrapped_popen_init)
    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", _wrapped_parse_args)
    yield
    tracker.assert_within_budget(request.node.nodeid)


def _forbid_root_writes_below(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> None:
    """Fail immediately if the root process (main thread) mutates any path below ``data_root``."""
    main_thread = threading.current_thread()
    data_str = os.path.normpath(str(data_root))
    try:
        data_real = os.path.realpath(data_root)
    except OSError:
        data_real = data_str

    def _is_below(path: Any) -> bool:
        if isinstance(path, int):
            return False
        try:
            raw = os.fspath(path)
        except TypeError:
            return False
        p_str = os.path.normpath(
            raw.decode("utf-8", "surrogateescape") if isinstance(raw, bytes) else raw
        )
        if p_str == data_str or p_str.startswith(data_str + os.sep):
            return True
        try:
            p_real = os.path.realpath(p_str)
            if p_real == data_real or p_real.startswith(data_real + os.sep):
                return True
        except OSError:
            pass
        return False

    def _guard(op: str, *paths: Any) -> None:
        if threading.current_thread() is not main_thread:
            return
        for p in paths:
            if _is_below(p):
                raise AssertionError(f"root process performed {op} below data_root: {p}")

    real_open = builtins.open
    real_io_open = io.open
    real_os_open = os.open
    real_mkdir = os.mkdir
    real_makedirs = os.makedirs
    real_path_mkdir = Path.mkdir
    real_chmod = os.chmod
    real_path_chmod = Path.chmod
    real_chown = os.chown
    real_replace = os.replace
    real_rename = os.rename
    real_path_replace = Path.replace
    real_path_rename = Path.rename
    real_unlink = os.unlink
    real_remove = os.remove
    real_path_unlink = Path.unlink
    real_path_open = Path.open

    def _w_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            _guard(f"open({mode!r})", file)
        return real_open(file, mode, *args, **kwargs)

    def _w_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            _guard(f"io.open({mode!r})", file)
        return real_io_open(file, mode, *args, **kwargs)

    def _w_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            _guard("os.open(write)", path)
        return real_os_open(path, flags, *args, **kwargs)

    def _w_mkdir(path: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.mkdir", path)
        real_mkdir(path, *args, **kwargs)

    def _w_makedirs(name: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.makedirs", name)
        real_makedirs(name, *args, **kwargs)

    def _w_path_mkdir(self_p: Path, *args: Any, **kwargs: Any) -> None:
        _guard("Path.mkdir", self_p)
        real_path_mkdir(self_p, *args, **kwargs)

    def _w_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        _guard("os.chmod", path)
        real_chmod(path, mode, *args, **kwargs)

    def _w_path_chmod(self_p: Path, mode: int, *args: Any, **kwargs: Any) -> None:
        _guard("Path.chmod", self_p)
        real_path_chmod(self_p, mode, *args, **kwargs)

    def _w_chown(path: Any, uid: int, gid: int, *args: Any, **kwargs: Any) -> None:
        _guard("os.chown", path)
        real_chown(path, uid, gid, *args, **kwargs)

    def _w_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.replace", src, dst)
        real_replace(src, dst, *args, **kwargs)

    def _w_rename(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.rename", src, dst)
        real_rename(src, dst, *args, **kwargs)

    def _w_path_replace(self_p: Path, target: Any) -> Path:
        _guard("Path.replace", self_p, target)
        return real_path_replace(self_p, target)

    def _w_path_rename(self_p: Path, target: Any) -> Path:
        _guard("Path.rename", self_p, target)
        return real_path_rename(self_p, target)

    def _w_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.unlink", path)
        real_unlink(path, *args, **kwargs)

    def _w_remove(path: Any, *args: Any, **kwargs: Any) -> None:
        _guard("os.remove", path)
        real_remove(path, *args, **kwargs)

    def _w_path_unlink(self_p: Path, *args: Any, **kwargs: Any) -> None:
        _guard("Path.unlink", self_p)
        real_path_unlink(self_p, *args, **kwargs)

    def _w_path_open(self_p: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            _guard(f"Path.open({mode!r})", self_p)
        return real_path_open(self_p, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _w_open)
    monkeypatch.setattr(io, "open", _w_io_open)
    monkeypatch.setattr(os, "open", _w_os_open)
    monkeypatch.setattr(os, "mkdir", _w_mkdir)
    monkeypatch.setattr(os, "makedirs", _w_makedirs)
    monkeypatch.setattr(Path, "mkdir", _w_path_mkdir)
    monkeypatch.setattr(os, "chmod", _w_chmod)
    monkeypatch.setattr(Path, "chmod", _w_path_chmod)
    monkeypatch.setattr(os, "chown", _w_chown)
    monkeypatch.setattr(os, "replace", _w_replace)
    monkeypatch.setattr(os, "rename", _w_rename)
    monkeypatch.setattr(Path, "replace", _w_path_replace)
    monkeypatch.setattr(Path, "rename", _w_path_rename)
    monkeypatch.setattr(os, "unlink", _w_unlink)
    monkeypatch.setattr(os, "remove", _w_remove)
    monkeypatch.setattr(Path, "unlink", _w_path_unlink)
    monkeypatch.setattr(Path, "open", _w_path_open)


def _atomic_write_bytes(path: Path, data: bytes, *, mtime: float | None = None) -> None:
    """Atomically write ``data`` to ``path`` via a sibling temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    try:
        tmp_path.write_bytes(data)
        if mtime is not None:
            os.utime(tmp_path, (mtime, mtime))
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _seg_stem(start: dt.datetime, duration_s: int, run_id: str, seq: int) -> str:
    return f"{start.strftime('%Y-%m-%dT%H-%M-%SZ')}_{duration_s}s_{run_id}_{seq:08d}"


def _write_segment(
    workspace: Path,
    *,
    start: dt.datetime,
    duration_s: int = 10,
    run_id: str = "1a2b3c4d",
    seq: int = 0,
    raw_rate: int = 384000,
    proc_rate: int = 48000,
    processed_enabled: bool = True,
    frames_lost_before: int = 0,
    write_raw_file: bool = True,
    write_proc_file: bool = True,
    write_journal: bool = True,
    raw_frames: int | None = None,
    proc_frames: int | None = None,
    ext: str = "flac",
) -> dict[str, Any]:
    """Create segment files and append one matching ``segment-journal`` line."""
    stem = _seg_stem(start, duration_s, run_id, seq)
    fname = f"{stem}.{ext}"
    raw_payload = f"raw-{stem}".encode()
    proc_payload = f"proc-{stem}".encode()

    raw_dir = workspace / "data" / "raw"
    proc_dir = workspace / "data" / "processed"
    journal_dir = workspace / "journal"
    raw_dir.mkdir(parents=True, exist_ok=True)
    if processed_enabled:
        proc_dir.mkdir(parents=True, exist_ok=True)
    journal_dir.mkdir(parents=True, exist_ok=True)

    if write_raw_file:
        _atomic_write_bytes(raw_dir / fname, raw_payload)
    if processed_enabled and write_proc_file:
        _atomic_write_bytes(proc_dir / fname, proc_payload)

    files_entry: dict[str, Any] = {
        "raw": {
            "name": fname,
            "sample_rate_hz": raw_rate,
            "channels": 1,
            "frames": raw_frames if raw_frames is not None else raw_rate * duration_s,
            "size_bytes": len(raw_payload),
            "sha256": hashlib.sha256(raw_payload).hexdigest(),
        }
    }
    if processed_enabled:
        files_entry["processed"] = {
            "name": fname,
            "sample_rate_hz": proc_rate,
            "channels": 1,
            "frames": proc_frames if proc_frames is not None else proc_rate * duration_s,
            "size_bytes": len(proc_payload),
            "sha256": hashlib.sha256(proc_payload).hexdigest(),
        }

    entry: dict[str, Any] = {
        "v": 1,
        "segment": stem,
        "run_id": run_id,
        "sequence": seq,
        "started_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "clock_synced": True,
        "frames_lost_before": frames_lost_before,
        "files": files_entry,
    }
    if write_journal:
        jfile = journal_dir / f"segments-{start.strftime('%Y-%m-%d')}.jsonl"
        with jfile.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    return entry


def _init_recordings_db(db_path: Path, raw_paths: list[str]) -> None:
    """Create a minimal WAL-mode SQLite DB with a ``recordings`` table containing ``raw_paths``."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT UNIQUE NOT NULL, deleted_at TEXT)"
        )
        for idx, rel in enumerate(raw_paths):
            conn.execute(
                "INSERT OR IGNORE INTO recordings (id, raw_path, deleted_at) VALUES (?, ?, NULL)",
                (f"rec-{idx}", rel),
            )
        conn.commit()
    finally:
        conn.close()


def _tree_snapshot(
    root: Path,
    *,
    ignore_rel_paths: frozenset[str] = frozenset(),
) -> dict[str, tuple[str, int, int]]:
    """Map relative paths under ``root`` to ``(sha256_or_symlink, uid, gid)``."""
    snap: dict[str, tuple[str, int, int]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for name in filenames:
            p = Path(dirpath) / name
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if rel in ignore_rel_paths:
                continue
            st = os.lstat(p)
            if p.is_symlink():
                snap[rel] = (f"SL:{os.readlink(p)}", st.st_uid, st.st_gid)
            else:
                snap[rel] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_uid, st.st_gid)
    return snap


class _FakeStationEnv:
    """Helper building a complete fabricated station tree under ``tmp_path``."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        release_id: str = "0.13.0+01234567",
        instance_id: str = "0869-0389-00000000CAFE",
        workspace_name: str = "ultramic-384-evo-cafe",
        status_version: str | None = None,
        exe_in_release: bool = True,
        verify_exit_code: int = 0,
        memory_current: int = 64 * 1024 * 1024,
        memory_high: int = 192 * 1024 * 1024,
        n_restarts: int = 0,
        start_count: int = 1,
        status_age_s: float = 1.0,
        processed_enabled: bool = True,
    ) -> None:
        self.tmp_path = tmp_path
        self.root = tmp_path / "root"
        self.root.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = self.root / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.release_id = release_id
        self.instance_id = instance_id
        self.workspace_name = workspace_name
        self.unit = f"silvasonic-recorder@{instance_id}.service"

        # station.env
        env_dir = self.root / "etc" / "silvasonic"
        env_dir.mkdir(parents=True)
        (env_dir / "station.env").write_text(
            "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\nSILVASONIC_RUNTIME_PATH=/run/silvasonic\n",
            encoding="utf-8",
        )

        # Release directory + current symlink + fake silvasonic-recorder binary
        self.release_dir = self.root / "opt" / "silvasonic" / "releases" / release_id
        (self.release_dir / "bin").mkdir(parents=True)
        (self.release_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "version": release_id.split("+")[0],
                    "commit": release_id.split("+")[1] + "0" * 32,
                    "built_at": "2026-12-10T14:00:00Z",
                    "target_arch": "x86_64",
                    "contracts": {"release-manifest": "1.0.0"},
                    "artifacts": [],
                }
            ),
            encoding="utf-8",
        )
        binary = self.release_dir / "bin" / "silvasonic-recorder"
        binary.write_text(
            f"""#!{sys.executable}
import json, sys
if len(sys.argv) >= 2 and sys.argv[1] == "verify":
    ok = ({verify_exit_code} == 0)
    print(json.dumps({{"ok": ok, "checked": len(sys.argv) - 2}}))
    sys.exit({verify_exit_code})
print("silvasonic-recorder {release_id}")
sys.exit(0)
""",
            encoding="utf-8",
        )
        binary.chmod(0o755)
        (self.root / "opt" / "silvasonic" / "current").symlink_to(f"releases/{release_id}")

        # Recorder config file
        self.data_root = self.root / "var" / "lib" / "silvasonic"
        cfg_dir = self.data_root / "config" / "recorder"
        cfg_dir.mkdir(parents=True)
        self.config_file = cfg_dir / f"{instance_id}.json"
        self.config_data: dict[str, Any] = {
            "contract_version": 1,
            "revision": 1,
            "instance_id": instance_id,
            "profile_slug": "ultramic_384_evo",
            "workspace_name": workspace_name,
            "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
            "audio": {"sample_rate_hz": 384000, "channels": 1, "sample_format": "S16LE"},
            "processing": {"gain_db": 0.0},
            "stream": {
                "raw_enabled": True,
                "processed_enabled": processed_enabled,
                "segment_duration_s": 10,
            },
            "output_format": "flac",
            "heartbeat_interval_s": 10.0,
        }
        self.config_file.write_text(json.dumps(self.config_data, indent=2), encoding="utf-8")
        self.config_file.chmod(0o644)

        self.workspace = self.data_root / "recorder" / workspace_name
        (self.workspace / "data" / "raw").mkdir(parents=True)
        if processed_enabled:
            (self.workspace / "data" / "processed").mkdir(parents=True)
        (self.workspace / "journal").mkdir(parents=True)

        # Fake /proc/<pid>/exe
        self.pid = _FAKE_DEFAULT_PID
        exe_target = binary if exe_in_release else Path("/usr/local/bin/old-recorder")
        self.set_proc_exe(self.pid, exe_target)

        # Status file
        self.status_file = self.root / "run" / "silvasonic" / instance_id / "status.json"
        self.write_status(
            version=release_id if status_version is None else status_version,
            state="recording",
            start_count=start_count,
            config_revision=1,
            age_s=status_age_s,
        )

        # Fake systemctl state
        self.bin_dir = tmp_path / "fake-bin"
        self.bin_dir.mkdir(exist_ok=True)
        self.sys_state_file = tmp_path / "systemctl-state.json"
        self.sys_log_file = tmp_path / "systemctl-calls.jsonl"
        self.sys_barrier_file = tmp_path / "systemctl-barrier.json"
        self.sys_state: dict[str, Any] = {
            self.unit: {
                "active": True,
                "MainPID": self.pid,
                "NRestarts": n_restarts,
                "MemoryCurrent": memory_current,
                "MemoryHigh": memory_high,
                "Result": "success",
                "RestartUSec": "2s",
            }
        }
        self._save_sys_state()

        systemctl = self.bin_dir / "systemctl"
        systemctl.write_text(
            f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

state = json.loads(Path({str(self.sys_state_file)!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
log_path = Path({str(self.sys_log_file)!r})
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
barrier_path = Path({str(self.sys_barrier_file)!r})
if barrier_path.is_file() and args:
    barrier = json.loads(barrier_path.read_text(encoding="utf-8"))
    if args[0] == barrier.get("on_cmd"):
        calls = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        seen = sum(1 for call in calls if call and call[0] == args[0])
        if seen >= int(barrier.get("after_call", 1)):
            wait_for = Path(barrier["wait_for"])
            deadline = time.monotonic() + float(barrier.get("timeout_s", 20.0))
            while not wait_for.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            state = json.loads(Path({str(self.sys_state_file)!r}).read_text(encoding="utf-8"))
if args and args[0] == "is-active":
    unit = args[-1]
    if state.get(unit, {{}}).get("active"):
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)
if args and args[0] == "show":
    unit = args[-1]
    u = state.get(unit, {{}})
    props = []
    value_only = "--value" in args
    i = 1
    while i < len(args):
        if args[i] == "-p" and i + 1 < len(args):
            props.extend(args[i + 1].split(","))
            i += 2
        else:
            i += 1
    for prop in props:
        val = u.get(prop, "")
        print(str(val) if value_only else f"{{prop}}={{val}}")
    sys.exit(0)
sys.exit(0)
""",
            encoding="utf-8",
        )
        systemctl.chmod(systemctl.stat().st_mode | stat.S_IEXEC)

        # Initialize empty DB
        self.db_path = self.data_root / "database" / "silvasonic.db"
        _init_recordings_db(self.db_path, [])

    def set_systemctl_barrier(
        self,
        *,
        on_cmd: str,
        after_call: int,
        wait_for: Path,
        timeout_s: float = 20.0,
    ) -> None:
        """Pause fake ``systemctl <on_cmd>`` from call ``after_call`` until ``wait_for`` exists."""
        _atomic_write_bytes(
            self.sys_barrier_file,
            json.dumps(
                {
                    "on_cmd": on_cmd,
                    "after_call": after_call,
                    "wait_for": str(wait_for),
                    "timeout_s": timeout_s,
                }
            ).encode("utf-8"),
        )

    def _save_sys_state(self) -> None:
        _atomic_write_bytes(
            self.sys_state_file,
            json.dumps(self.sys_state).encode("utf-8"),
        )

    def set_proc_exe(self, pid: int, target: Path | None = None) -> Path:
        """Create or atomically replace fake ``/proc/<pid>/exe`` pointing to ``target``."""
        proc_dir = self.root / "proc" / str(pid)
        proc_dir.mkdir(parents=True, exist_ok=True)
        exe_link = proc_dir / "exe"
        link_target = (
            target if target is not None else self.release_dir / "bin" / "silvasonic-recorder"
        )
        tmp_link = proc_dir / f".exe.{secrets.token_hex(6)}.tmp"
        tmp_link.symlink_to(link_target)
        try:
            os.replace(tmp_link, exe_link)
        except BaseException:
            tmp_link.unlink(missing_ok=True)
            raise
        return exe_link

    def write_status(
        self,
        *,
        version: str,
        state: str = "recording",
        reason: str | None = None,
        start_count: int = 1,
        config_revision: int | None = 1,
        age_s: float = 0.0,
    ) -> None:
        now = time.time() - age_s
        doc = {
            "contract_version": 1,
            "service": "recorder",
            "instance_id": self.instance_id,
            "timestamp": now,
            "health": {"status": "ok", "live": state == "recording", "components": {}},
            "activity": state,
            "meta": {},
            "interval_s": 10.0,
            "version": version,
            "recorder": {
                "state": state,
                "reason": reason,
                "start_count": start_count,
                "frames_dropped": 0,
                "segments_promoted": 12,
                "config_revision": config_revision,
                "profile_slug": "ultramic_384_evo",
                "clock_synchronized": True,
            },
        }
        _atomic_write_bytes(
            self.status_file,
            json.dumps(doc).encode("utf-8"),
            mtime=now,
        )

    def run_accept(self, argv: list[str], extra_env: dict[str, str] | None = None) -> AcceptResult:
        env = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "TMPDIR": str(self.tmp_dir),
            "TEMP": str(self.tmp_dir),
            "TMP": str(self.tmp_dir),
            **(extra_env or {}),
        }
        proc = subprocess.run(
            [sys.executable, str(_ACCEPT_SCRIPT), "--root", str(self.root), *argv],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return _parse_accept_result(proc.returncode, proc.stdout, proc.stderr)


@dataclasses.dataclass(frozen=True)
class AcceptResult:
    """Captured exit code, parsed JSON answer (if any), stdout, and stderr from accept_recorder."""

    returncode: int
    payload: dict[str, Any] | None
    stdout: str = ""
    stderr: str = ""

    @property
    def json(self) -> dict[str, Any]:
        """Return the parsed JSON payload or fail with the formatted diagnostic message."""
        if self.payload is None:
            raise AssertionError(format_accept_failure("valid JSON object on stdout", self))
        return self.payload


def _parse_accept_result(returncode: int, stdout: str, stderr: str) -> AcceptResult:
    """Build an ``AcceptResult`` from captured stdout/stderr without discarding diagnostics."""
    payload: dict[str, Any] | None = None
    raw = stdout.strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            payload = parsed
    return AcceptResult(returncode=returncode, payload=payload, stdout=stdout, stderr=stderr)


def _extract_not_ok_checks(payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Collect ``(label, check)`` for every check whose ``ok`` field is not ``True``."""
    not_ok: list[tuple[str, dict[str, Any]]] = []
    top_checks = payload.get("checks")
    if isinstance(top_checks, list):
        for chk in top_checks:
            if isinstance(chk, dict) and chk.get("ok") is not True:
                not_ok.append((str(chk.get("name", "<unnamed>")), chk))
    rounds = payload.get("rounds")
    if isinstance(rounds, list):
        for rnd in rounds:
            if not isinstance(rnd, dict):
                continue
            round_no = rnd.get("round", "?")
            rnd_checks = rnd.get("checks")
            if isinstance(rnd_checks, list):
                for chk in rnd_checks:
                    if isinstance(chk, dict) and chk.get("ok") is not True:
                        label = f"round {round_no} / {chk.get('name', '<unnamed>')}"
                        not_ok.append((label, chk))
    return not_ok


def format_accept_failure(expected: str, result: AcceptResult) -> str:
    """Format an actionable failure message showing failing checks, errors, and stderr."""
    lines: list[str] = [
        f"accept_recorder.py exited with {result.returncode} (expected {expected})",
    ]
    payload = result.payload
    if payload is not None:
        lines.append(f"ok: {payload.get('ok')!r}")
        if "error" in payload or "error_type" in payload:
            err_type = payload.get("error_type")
            err_msg = payload.get("error")
            if err_type:
                lines.append(f"error: {err_type}: {err_msg}")
            else:
                lines.append(f"error: {err_msg}")
        not_ok = _extract_not_ok_checks(payload)
        if not_ok:
            lines.append("checks not ok:")
            for label, chk in not_ok:
                details = {k: v for k, v in chk.items() if k != "name"}
                lines.append(f"  - {label}: {json.dumps(details, sort_keys=True)}")
        else:
            lines.append("checks not ok: (none)")
    elif result.stdout.strip():
        lines.append(f"stdout: {result.stdout.strip()}")
    else:
        lines.append("stdout: <empty>")

    stderr_text = result.stderr.strip()
    lines.append(f"stderr: {stderr_text if stderr_text else '<empty>'}")
    return "\n".join(lines)


def assert_accept_exit(
    result: AcceptResult,
    expected_code: int | None = None,
    *,
    nonzero: bool = False,
) -> None:
    """Assert on ``result.returncode`` and include failing checks and stderr on failure."""
    __tracebackhide__ = True
    if nonzero:
        if expected_code is not None:
            raise ValueError("specify either expected_code or nonzero=True, not both")
        if result.returncode == 0:
            raise AssertionError(format_accept_failure("exit code != 0", result))
        return
    if expected_code is None:
        raise ValueError("expected_code is required when nonzero is False")
    if result.returncode != expected_code:
        raise AssertionError(format_accept_failure(f"exit code == {expected_code}", result))


def _check_map(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in payload["checks"]}


@pytest.mark.unit
class TestNativeAcceptRecorder:
    """Unit tests for ``deploy/native/accept_recorder.py`` (P-6, R3)."""

    def test_python311_syntax_and_stdlib_only(self) -> None:
        source = _ACCEPT_SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(_ACCEPT_SCRIPT), feature_version=(3, 11))
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".", 1)[0] in stdlib
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".", 1)[0] in stdlib

    def test_clean_window_passes(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        indexed: list[str] = []
        for i in range(6):
            entry = _write_segment(env.workspace, start=t0 + dt.timedelta(seconds=i * 10), seq=i)
            indexed.append(f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}")
        _init_recordings_db(env.db_path, indexed)

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:01:00Z",
                "--index-grace",
                "60",
            ]
        )

        assert_accept_exit(res, 0)
        out = res.json
        assert out["ok"] is True
        checks = _check_map(out)
        for name in (
            "unit_and_status",
            "window_segments_and_journal",
            "recorder_verify",
            "stability_and_memory",
            "indexed",
        ):
            assert checks[name]["ok"] is True

    def test_previous_release_status_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, status_version="0.12.9+deadbeef")
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["unit_and_status"]["ok"] is False

    def test_main_process_outside_release_dir_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, exe_in_release=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["unit_and_status"]["ok"] is False

    def test_stale_status_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, status_age_s=120.0)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["unit_and_status"]["ok"] is False

    def test_missing_segment_without_recorded_gap_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        # Write segments at 0s, 10s, 30s, 40s (missing 20s segment with frames_lost_before=0).
        indexed: list[str] = []
        for seq, offset_s in ((0, 0), (1, 10), (3, 30), (4, 40)):
            entry = _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=offset_s),
                seq=seq,
                frames_lost_before=0,
            )
            indexed.append(f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}")
        _init_recordings_db(env.db_path, indexed)

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:50Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["window_segments_and_journal"]["ok"] is False

    def test_journal_line_without_file_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, write_raw_file=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["window_segments_and_journal"]["ok"] is False

    def test_file_without_journal_line_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0, write_journal=True)
        _write_segment(
            env.workspace, start=t0 + dt.timedelta(seconds=10), seq=1, write_journal=False
        )
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:20Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["window_segments_and_journal"]["ok"] is False

    def test_restart_during_window_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, start_count=1, n_restarts=0)
        t0 = dt.datetime.now(dt.UTC).replace(microsecond=0)
        stop_worker = threading.Event()
        worker_done = tmp_path / "restart-worker.done"
        worker_errors: list[BaseException] = []
        # Hold post-window Check 1 (`systemctl is-active`) until the worker finishes publishing,
        # eliminating any wall-clock race with `--window`.
        env.set_systemctl_barrier(on_cmd="is-active", after_call=1, wait_for=worker_done)

        def _trigger_restart_and_segment() -> None:
            try:
                # Wait deterministically until pre-window `systemctl show ... NRestarts` completes.
                deadline = time.monotonic() + 20.0
                while not stop_worker.is_set() and time.monotonic() < deadline:
                    if env.sys_log_file.is_file():
                        lines = env.sys_log_file.read_text(encoding="utf-8").splitlines()
                        if any("NRestarts" in line for line in lines):
                            break
                    stop_worker.wait(0.01)
                if stop_worker.is_set():
                    return
                env.write_status(version=env.release_id, start_count=2)
                env.sys_state[env.unit]["NRestarts"] = 1
                env._save_sys_state()
                entry = _write_segment(env.workspace, start=t0, seq=0)
                _init_recordings_db(
                    env.db_path,
                    [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"],
                )
            except BaseException as exc:
                worker_errors.append(exc)
            finally:
                worker_done.write_text("done", encoding="utf-8")

        worker = threading.Thread(target=_trigger_restart_and_segment)
        worker.start()
        try:
            res = env.run_accept(["--window", "0.1", "--index-grace", "999999999"])
        finally:
            stop_worker.set()
            worker.join()
        if worker_errors:
            raise worker_errors[0]

        assert_accept_exit(res, 1)
        assert _check_map(res.json)["stability_and_memory"]["ok"] is False

    def test_unindexed_journal_line_past_grace_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        old_start = dt.datetime(2026, 12, 10, 10, 0, 0, tzinfo=dt.UTC)
        _write_segment(env.workspace, start=old_start, seq=0)
        # DB intentionally has NO row for this segment!

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T10:00:00Z",
                "--window-end",
                "2026-12-10T10:00:10Z",
                "--index-grace",
                "60",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["indexed"]["ok"] is False

    def test_frame_arithmetic_passes_across_utc_day_change_and_recorded_gap(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        # Span UTC midnight: 23:59:40Z (10s), 23:59:50Z (10s), 5s recorded gap,
        # 00:00:05Z (10s), 00:00:15Z (10s). Total wall = 45s = 40s audio + 5s gap.
        base = dt.datetime(2026, 12, 10, 23, 59, 40, tzinfo=dt.UTC)
        indexed: list[str] = []
        plan = [
            (0, 0, 0),
            (1, 10, 0),
            (2, 25, 5 * 384000),  # 5 s gap recorded in frames_lost_before across midnight!
            (3, 35, 0),
        ]
        for seq, offset_s, lost in plan:
            entry = _write_segment(
                env.workspace,
                start=base + dt.timedelta(seconds=offset_s),
                seq=seq,
                frames_lost_before=lost,
            )
            indexed.append(f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}")
        _init_recordings_db(env.db_path, indexed)

        # Verify both daily journal files exist.
        assert (env.workspace / "journal" / "segments-2026-12-10.jsonl").is_file()
        assert (env.workspace / "journal" / "segments-2026-12-11.jsonl").is_file()

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T23:59:40Z",
                "--window-end",
                "2026-12-11T00:00:25Z",
                "--index-grace",
                "60",
            ]
        )
        assert_accept_exit(res, 0)
        out = res.json
        assert out["ok"] is True
        assert _check_map(out)["window_segments_and_journal"]["ok"] is True

    def test_recorder_verify_failure_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, verify_exit_code=1)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["recorder_verify"]["ok"] is False

    @pytest.mark.timeout(120)
    def test_fault_config_change_and_remove_restore_config(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        original_config = env.config_file.read_text(encoding="utf-8")

        stop_watcher = threading.Event()
        finalised_once = False

        def _fake_recorder_config_watcher() -> None:
            nonlocal finalised_once
            # Initial status already reports ("present", 1); only rewrite on actual transitions.
            last_state: tuple[str, int | None] = ("present", 1)
            while not stop_watcher.is_set():
                if not env.config_file.exists():
                    if last_state != ("absent", None):
                        if not finalised_once:
                            _write_segment(
                                env.workspace,
                                start=t0 + dt.timedelta(seconds=10),
                                seq=1,
                                raw_frames=384000 * 3,
                                proc_frames=48000 * 3,
                            )
                            finalised_once = True
                        env.write_status(
                            version=env.release_id,
                            state="standby",
                            reason="no_config",
                            start_count=1,
                            config_revision=None,
                        )
                        last_state = ("absent", None)
                else:
                    try:
                        cfg = json.loads(env.config_file.read_text(encoding="utf-8"))
                    except OSError, json.JSONDecodeError:
                        pass
                    else:
                        rev = int(cfg["revision"])
                        cur_state: tuple[str, int | None] = ("present", rev)
                        if cur_state != last_state:
                            env.write_status(
                                version=env.release_id,
                                state="recording",
                                start_count=1,
                                config_revision=rev,
                            )
                            last_state = cur_state
                stop_watcher.wait(0.01)

        t = threading.Thread(target=_fake_recorder_config_watcher)
        t.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "config-change",
                    "--fault",
                    "config-remove",
                    "--fault-timeout",
                    "20",
                ]
            )
        finally:
            stop_watcher.set()
            t.join()

        assert_accept_exit(res, 0)
        out = res.json
        assert out["ok"] is True
        checks = _check_map(out)
        assert checks["fault_config_change"]["ok"] is True
        assert checks["fault_config_remove"]["ok"] is True
        # Original config file restored byte-for-byte.
        assert env.config_file.read_text(encoding="utf-8") == original_config

    @pytest.mark.timeout(90)
    def test_fault_sigkill_verifies_restart_rescue_and_gap(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        # Spawn a real expendable child process so os.kill(pid, SIGKILL) really kills it.
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        env.pid = victim.pid
        env.sys_state[env.unit]["MainPID"] = victim.pid
        env._save_sys_state()
        env.set_proc_exe(victim.pid)

        stop_supervisor = threading.Event()

        def _fake_supervisor() -> None:
            victim.wait()
            if stop_supervisor.is_set():
                return
            # Simulate systemd restart with a new PID, rescued segment + gap segment.
            new_pid = victim.pid + 1000
            env.set_proc_exe(new_pid)
            _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=10),
                seq=1,
                run_id="1a2b3c4d",
                raw_frames=384000 * 4,
                proc_frames=48000 * 4,
            )
            _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=17),
                seq=0,
                run_id="9f8e7d6c",
                frames_lost_before=3 * 384000,
            )
            env.sys_state[env.unit]["MainPID"] = new_pid
            env.sys_state[env.unit]["NRestarts"] = 1
            env._save_sys_state()
            env.write_status(version=env.release_id, state="recording", start_count=2)

        sup = threading.Thread(target=_fake_supervisor)
        sup.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "sigkill",
                    "--fault-timeout",
                    "20",
                ]
            )
        finally:
            stop_supervisor.set()
            if victim.poll() is None:
                victim.kill()
                victim.wait()
            sup.join()

        assert_accept_exit(res, 0)
        out = res.json
        assert out["ok"] is True
        assert _check_map(out)["fault_sigkill"]["ok"] is True

    def test_fault_usb_unbind_refuses_without_root(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        res = env.run_accept(["--window", "0", "--fault-usb-unbind", "1-1"])
        assert_accept_exit(res, nonzero=True)
        out = res.json
        assert out["ok"] is False
        assert "root" in out["error"].lower()

    def test_soak_reports_rounds_and_totals(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        indexed: list[str] = []
        for i in range(2):
            e = _write_segment(env.workspace, start=t0 + dt.timedelta(seconds=i * 10), seq=i)
            indexed.append(f"{env.workspace_name}/data/raw/{e['files']['raw']['name']}")
        _init_recordings_db(env.db_path, indexed)

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:20Z",
                "--soak",
                "0.0001",
                "--soak-interval",
                "0.05",
                "--soak-rounds",
                "2",
            ]
        )
        assert_accept_exit(res, 0)
        out = res.json
        assert out["ok"] is True
        assert len(out["rounds"]) == 2
        assert "totals" in out
        assert out["totals"]["segments"] >= 2
        assert out["totals"]["frames_lost"] == 0
        assert out["totals"]["restarts"] == 0

    @pytest.mark.timeout(60)
    def test_fault_sigkill_fails_when_open_segment_deleted_not_rescued(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, run_id="1a2b3c4d")
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        env.pid = victim.pid
        env.sys_state[env.unit]["MainPID"] = victim.pid
        env._save_sys_state()
        env.set_proc_exe(victim.pid)

        stop_supervisor = threading.Event()

        def _fake_supervisor_drops_open_segment() -> None:
            victim.wait()
            if stop_supervisor.is_set():
                return
            new_pid = victim.pid + 1000
            env.set_proc_exe(new_pid)
            # Deliberately DO NOT rescue run_id "1a2b3c4d"; write ONLY a brand-new run_id segment!
            _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=20),
                seq=0,
                run_id="9f8e7d6c",
                frames_lost_before=10 * 384000,
            )
            env.sys_state[env.unit]["MainPID"] = new_pid
            env.sys_state[env.unit]["NRestarts"] = 1
            env._save_sys_state()
            env.write_status(version=env.release_id, state="recording", start_count=2)

        sup = threading.Thread(target=_fake_supervisor_drops_open_segment)
        sup.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "sigkill",
                    "--fault-timeout",
                    "0.6",
                ]
            )
        finally:
            stop_supervisor.set()
            if victim.poll() is None:
                victim.kill()
                victim.wait()
            sup.join()

        assert_accept_exit(res, 1)
        sig_chk = _check_map(res.json)["fault_sigkill"]
        assert sig_chk["ok"] is False
        assert sig_chk["rescued"] is False

    @pytest.mark.timeout(90)
    def test_fault_sigkill_allows_segment_duration_for_post_restart_gap_line(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        # 30 s segment microphone (e.g., 48 kHz RODE NT-USB) with 1 s restart delay.
        env.config_data["stream"]["segment_duration_s"] = 30
        env.config_file.write_text(json.dumps(env.config_data, indent=2), encoding="utf-8")
        env.sys_state[env.unit]["RestartUSec"] = "1s"

        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, duration_s=30, seq=0, run_id="1a2b3c4d")
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        env.pid = victim.pid
        env.sys_state[env.unit]["MainPID"] = victim.pid
        env._save_sys_state()
        env.set_proc_exe(victim.pid)

        stop_supervisor = threading.Event()
        phase1_done = threading.Event()
        phase2_go = threading.Event()
        phase2_done = threading.Event()
        sup_errors: list[BaseException] = []

        def _fake_supervisor_two_phase() -> None:
            try:
                victim.wait()
                if stop_supervisor.is_set():
                    return
                # Phase 1 (before virtual restart_deadline): reactivate and rescue open segment.
                new_pid = victim.pid + 1000
                env.set_proc_exe(new_pid)
                _write_segment(
                    env.workspace,
                    start=t0 + dt.timedelta(seconds=30),
                    duration_s=30,
                    seq=1,
                    run_id="1a2b3c4d",
                    raw_frames=384000 * 12,
                    proc_frames=48000 * 12,
                )
                env.sys_state[env.unit]["MainPID"] = new_pid
                env.sys_state[env.unit]["NRestarts"] = 1
                env._save_sys_state()
                env.write_status(version=env.release_id, state="recording", start_count=2)
                phase1_done.set()

                # Phase 2 (strictly after virtual restart_deadline, within gap_deadline): first
                # post-restart segment completes with frames_lost_before > 0.
                while not phase2_go.is_set() and not stop_supervisor.is_set():
                    phase2_go.wait(0.01)
                if stop_supervisor.is_set():
                    return
                _write_segment(
                    env.workspace,
                    start=t0 + dt.timedelta(seconds=45),
                    duration_s=30,
                    seq=0,
                    run_id="9f8e7d6c",
                    frames_lost_before=3 * 384000,
                )
            except BaseException as exc:
                sup_errors.append(exc)
            finally:
                phase1_done.set()
                phase2_done.set()

        spec = importlib.util.spec_from_file_location(
            "silvasonic_accept_sigkill_gap", _ACCEPT_SCRIPT
        )
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        # Deterministic virtual clock: eliminates wall-clock sensitivity on restart_deadline while
        # proving accept_recorder.py survives a poll past restart_deadline inside gap_deadline.
        fake_now = [1000.0]
        sleep_calls = [0]

        def _fake_monotonic() -> float:
            return fake_now[0]

        def _fake_sleep(secs: float) -> None:
            sleep_calls[0] += 1
            if sleep_calls[0] == 1:
                assert phase1_done.wait(timeout=20.0), "Phase 1 supervisor did not finish"
                fake_now[0] += secs
            elif sleep_calls[0] == 2:
                # Jump strictly past restart_deadline (1005.0) before releasing Phase 2.
                fake_now[0] += 6.0
            elif sleep_calls[0] == 3:
                phase2_go.set()
                assert phase2_done.wait(timeout=20.0), "Phase 2 supervisor did not finish"
                fake_now[0] += secs
            else:
                fake_now[0] += secs

        accept_mod.__dict__["time"] = types.SimpleNamespace(
            monotonic=_fake_monotonic,
            sleep=_fake_sleep,
            time=time.time,
        )

        sup = threading.Thread(target=_fake_supervisor_two_phase)
        sup.start()
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{env.bin_dir}{os.pathsep}{old_path}"
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                code = accept_mod.main(
                    [
                        "--root",
                        str(env.root),
                        "--window",
                        "0",
                        "--window-start",
                        "2026-12-10T12:00:00Z",
                        "--window-end",
                        "2026-12-10T12:00:30Z",
                        "--fault",
                        "sigkill",
                        "--fault-timeout",
                        "5",
                    ]
                )
        finally:
            os.environ["PATH"] = old_path
            stop_supervisor.set()
            phase2_go.set()
            if victim.poll() is None:
                victim.kill()
                victim.wait()
            sup.join()
        if sup_errors:
            raise sup_errors[0]

        res = _parse_accept_result(code, out_buf.getvalue(), err_buf.getvalue())
        assert_accept_exit(res, 0)
        sig_chk = _check_map(res.json)["fault_sigkill"]
        assert sig_chk["ok"] is True
        assert sig_chk["rescued"] is True
        assert sig_chk["gap_recorded"] is True
        assert fake_now[0] > 1005.0, "Phase 2 must arrive strictly after restart_deadline"

    @pytest.mark.parametrize("missing_what", ["n_restarts", "status_file"])
    def test_stability_and_memory_fails_when_counters_missing(
        self, tmp_path: Path, missing_what: str
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        if missing_what == "n_restarts":
            env.sys_state[env.unit]["NRestarts"] = ""
            env._save_sys_state()
        else:
            env.status_file.unlink()

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        assert _check_map(res.json)["stability_and_memory"]["ok"] is False

    @pytest.mark.parametrize(
        ("offset_s", "row_offsets_s", "missing"),
        [
            (0.112, (0.112, 0.112, 0.0), 0),  # 07.95 s became 08.062 s: another second
            (5400.0, (5400.0, 5400.0, 0.0), 0),  # a clock that was 90 min behind
            (5400.0, (0.0, 0.0, 0.0), 0),  # not corrected yet
            (0.112, (0.112, None, 0.0), 1),  # really missing: the neighbours do not hide it
            (0.112, (0.112, 0.112, 3.0), 1),  # after the correction no offset counts
        ],
    )
    def test_api_indexed_follows_the_clock_correction_of_a_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        offset_s: float,
        row_offsets_s: tuple[float | None, ...],
        missing: int,
    ) -> None:
        t0 = dt.datetime(2026, 12, 10, 14, 30, 7, 950_000, tzinfo=dt.UTC)
        starts = [t0 + dt.timedelta(seconds=10 * n) for n in range(3)]
        journal = tmp_path / "mic" / "journal"
        journal.mkdir(parents=True)
        lines: list[dict[str, Any]] = [
            {
                "run_id": "8a333061",
                "sequence": n,
                "started_at": start.isoformat(),
                "frames_lost_before": 0,
                "files": {
                    "raw": {
                        "name": f"{start:%Y-%m-%dT%H-%M-%SZ}_10s_8a333061_{n:08d}_unsynced.flac",
                        "size_bytes": 1,
                        "sha256": "0" * 64,
                        "sample_rate_hz": 384000,
                        "frames": 3840000,
                    }
                },
            }
            for n, start in enumerate(starts)
        ]
        lines[2]["clock_reanchor"] = {"run_id": "8a333061", "at_sequence": 2, "offset_s": offset_s}
        (journal / "segments-2026-12-10.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines)
        )
        rows = [
            (start + dt.timedelta(seconds=off)).replace(microsecond=0)
            for start, off in zip(starts, row_offsets_s, strict=True)
            if off is not None
        ]
        spec = importlib.util.spec_from_file_location(
            "silvasonic_accept_sigkill_gap", _ACCEPT_SCRIPT
        )
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)
        monkeypatch.setattr(accept_mod, "_lookup_indexed_api", lambda *_: {"MIC": rows})
        target = SimpleNamespace(
            workspace_dir=tmp_path / "mic", workspace_name="mic", instance_id="MIC"
        )
        verdict = accept_mod._check_indexed(
            tmp_path,
            [target],
            index_grace_s=60.0,
            db_path=None,
            api_url="http://127.0.0.1",
            reference_now=starts[-1] + dt.timedelta(hours=1),
        )
        assert verdict["checked"] == 3, verdict
        assert len(verdict["missing"]) == missing, verdict

    def test_api_indexed_enforces_microphone_identity_and_bypasses_proxy(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 10, 0, 0, tzinfo=dt.UTC)
        _write_segment(env.workspace, start=t0, seq=0)
        our_uuid = "11111111-1111-1111-1111-111111111111"
        other_uuid = "22222222-2222-2222-2222-222222222222"
        api_recordings: list[dict[str, Any]] = [
            {"id": "rec-other", "microphone_id": other_uuid, "started_at": "2026-12-10T10:00:00Z"}
        ]

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/api/v1/microphones":
                    body = {
                        "items": [
                            {"id": our_uuid, "hardware_id": env.instance_id},
                            {"id": other_uuid, "hardware_id": "OTHER-MIC"},
                        ]
                    }
                elif parsed.path == "/api/v1/recordings":
                    qs = parse_qs(parsed.query)
                    want_mic = qs.get("microphone_id", [None])[0]
                    items = [
                        r
                        for r in api_recordings
                        if want_mic is None or r["microphone_id"] == want_mic
                    ]
                    body = {"items": items, "next_cursor": None}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        try:
            api_url = f"http://127.0.0.1:{port}"
            proxy_env = {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}

            # Recording belongs to OTHER microphone -> indexed MUST fail!
            res1 = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T10:00:00Z",
                    "--window-end",
                    "2026-12-10T10:00:10Z",
                    "--index-grace",
                    "60",
                    "--api-url",
                    api_url,
                ],
                extra_env=proxy_env,
            )
            assert_accept_exit(res1, 1)
            assert _check_map(res1.json)["indexed"]["ok"] is False

            # Now add recording for OUR microphone -> indexed MUST pass even with HTTP_PROXY set!
            api_recordings.append(
                {"id": "rec-ours", "microphone_id": our_uuid, "started_at": "2026-12-10T10:00:00Z"}
            )
            res2 = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T10:00:00Z",
                    "--window-end",
                    "2026-12-10T10:00:10Z",
                    "--index-grace",
                    "60",
                    "--api-url",
                    api_url,
                ],
                extra_env=proxy_env,
            )
            assert_accept_exit(res2, 0)
            assert _check_map(res2.json)["indexed"]["ok"] is True
        finally:
            server.shutdown()
            server.server_close()

    def test_live_window_excludes_pre_window_boundary_frames_lost_before(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        # Anchor pre_start 5 s before run_accept so the segment always starts before window_start
        # (exercising the max(0.0, delta_s) pre-window clamping even if the worker thread stalls).
        pre_start = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(seconds=5)
        stop_worker = threading.Event()
        worker_done = tmp_path / "prewindow-worker.done"
        worker_errors: list[BaseException] = []
        # Hold post-window Check 1 (`systemctl is-active`) until the segment is promoted,
        # eliminating any wall-clock race with `--window`.
        env.set_systemctl_barrier(on_cmd="is-active", after_call=1, wait_for=worker_done)

        def _promote_segment_with_prewindow_gap() -> None:
            try:
                deadline = time.monotonic() + 20.0
                while not stop_worker.is_set() and time.monotonic() < deadline:
                    if env.sys_log_file.is_file() and any(
                        "NRestarts" in line
                        for line in env.sys_log_file.read_text(encoding="utf-8").splitlines()
                    ):
                        break
                    stop_worker.wait(0.01)
                if stop_worker.is_set():
                    return
                # Segment started 5 s BEFORE live window after a 30 s pre-window crash gap,
                # then got promoted during the live window.
                _write_segment(
                    env.workspace,
                    start=pre_start,
                    duration_s=10,
                    seq=0,
                    frames_lost_before=30 * 384000,
                )
            except BaseException as exc:
                worker_errors.append(exc)
            finally:
                worker_done.write_text("done", encoding="utf-8")

        t = threading.Thread(target=_promote_segment_with_prewindow_gap)
        t.start()
        try:
            res = env.run_accept(["--window", "0.1", "--index-grace", "999999999"])
        finally:
            stop_worker.set()
            t.join()
        if worker_errors:
            raise worker_errors[0]

        assert_accept_exit(res, 0)
        assert _check_map(res.json)["window_segments_and_journal"]["ok"] is True

    def test_soak_detects_inter_round_restart_and_subtracts_window_from_interval(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = _FakeStationEnv(tmp_path, start_count=1, n_restarts=0)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        # Wait until round 1's end-of-round `NRestarts` check runs, then simulate a crash/restart
        # before round 2's checks evaluate stability.
        stop_worker = threading.Event()
        worker_done = tmp_path / "soak-worker.done"
        worker_errors: list[BaseException] = []
        # Hold round 2's Check 1 (`systemctl is-active`, call #2) until the inter-round restart
        # counters have been written, removing any wall-clock race with `--soak-interval`.
        env.set_systemctl_barrier(on_cmd="is-active", after_call=2, wait_for=worker_done)

        def _restart_between_rounds() -> None:
            try:
                deadline = time.monotonic() + 20.0
                while not stop_worker.is_set() and time.monotonic() < deadline:
                    if env.sys_log_file.is_file():
                        lines = env.sys_log_file.read_text(encoding="utf-8").splitlines()
                        # Round 1 calls `show ... NRestarts` twice (before + after); trigger right
                        # after the second NRestarts query!
                        if sum(1 for line in lines if "NRestarts" in line) >= 2:
                            break
                    stop_worker.wait(0.01)
                if stop_worker.is_set():
                    return
                env.write_status(version=env.release_id, start_count=2)
                env.sys_state[env.unit]["NRestarts"] = 1
                env._save_sys_state()
            except BaseException as exc:
                worker_errors.append(exc)
            finally:
                worker_done.write_text("done", encoding="utf-8")

        worker = threading.Thread(target=_restart_between_rounds)
        worker.start()
        started = time.monotonic()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--soak",
                    "0.001",
                    "--soak-interval",
                    "0.1",
                    "--soak-rounds",
                    "2",
                ]
            )
        finally:
            stop_worker.set()
            worker.join()
        if worker_errors:
            raise worker_errors[0]
        _ = time.monotonic() - started

        assert_accept_exit(res, 1)
        out = res.json
        assert out["ok"] is False
        assert out["totals"]["restarts"] >= 1
        assert _check_map(out["rounds"][1])["stability_and_memory"]["ok"] is False

        # Verify soak cadence subtracts round window duration from --soak-interval using the
        # real production defaults (--window 120, --soak-interval 300 -> 180 s inter-round sleep,
        # never 300 s) with a deterministic fake clock (zero wall-clock flake).
        env2 = _FakeStationEnv(tmp_path / "cadence", start_count=1, n_restarts=0)
        spec = importlib.util.spec_from_file_location("silvasonic_native_accept", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        fake_now = [1000.0]
        sleeps: list[float] = []

        def _fake_monotonic() -> float:
            return fake_now[0]

        def _fake_sleep(secs: float) -> None:
            sleeps.append(secs)
            fake_now[0] += secs

        monkeypatch.setattr(
            accept_mod,
            "time",
            types.SimpleNamespace(
                monotonic=_fake_monotonic,
                sleep=_fake_sleep,
                time=time.time,
            ),
        )
        monkeypatch.setenv("PATH", f"{env2.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("TMPDIR", str(env2.tmp_dir))
        monkeypatch.setenv("TEMP", str(env2.tmp_dir))
        monkeypatch.setenv("TMP", str(env2.tmp_dir))
        monkeypatch.setattr(tempfile, "tempdir", str(env2.tmp_dir))

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            accept_mod.main(
                [
                    "--root",
                    str(env2.root),
                    "--window",
                    "120",
                    "--soak",
                    "1",
                    "--soak-interval",
                    "300",
                    "--soak-rounds",
                    "2",
                    "--index-grace",
                    "999999999",
                ]
            )
        assert err_buf.getvalue() == "", err_buf.getvalue()
        assert out_buf.getvalue().strip()
        # Round 1 sleeps 120s window, then sleeps 180s (300 - 120) so round 2 starts at +300s (5m),
        # then round 2 sleeps 120s window — NEVER sleeping a full 300s after a 120s window!
        assert sleeps == [120.0, 180.0, 120.0], sleeps

    def test_fault_config_remove_requires_finalised_segment_and_5s_default_timeout(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        # Fake watcher transitions to standby(no_config) WITHOUT finalising an open segment.
        stop_watcher = threading.Event()

        def _watcher_without_finalise() -> None:
            last_present = True
            while not stop_watcher.is_set():
                present = env.config_file.exists()
                if present != last_present:
                    if not present:
                        env.write_status(
                            version=env.release_id,
                            state="standby",
                            reason="no_config",
                            start_count=1,
                            config_revision=None,
                        )
                    else:
                        env.write_status(
                            version=env.release_id,
                            state="recording",
                            start_count=1,
                            config_revision=1,
                        )
                    last_present = present
                stop_watcher.wait(0.01)

        t = threading.Thread(target=_watcher_without_finalise)
        t.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "config-remove",
                    "--fault-timeout",
                    "0.5",
                ]
            )
        finally:
            stop_watcher.set()
            t.join()

        assert_accept_exit(res, 1)
        rem_chk = _check_map(res.json)["fault_config_remove"]
        assert rem_chk["ok"] is False
        assert rem_chk["finalised"] is False
        assert any("not finalised" in issue for issue in rem_chk["issues"]), rem_chk["issues"]

    def test_config_fault_default_timeout_is_5s_at_runtime(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        spec = importlib.util.spec_from_file_location("silvasonic_accept_timeout", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        seen_timeouts: dict[str, float] = {}

        def _spy_change(_runtime_dir: Path, _target: Any, timeout_s: float) -> dict[str, Any]:
            seen_timeouts["config-change"] = timeout_s
            return {"name": "fault_config_change", "ok": True, "issues": []}

        def _spy_remove(_runtime_dir: Path, _target: Any, timeout_s: float) -> dict[str, Any]:
            seen_timeouts["config-remove"] = timeout_s
            return {"name": "fault_config_remove", "ok": True, "issues": []}

        monkeypatch.setattr(accept_mod, "_run_fault_config_change", _spy_change)
        monkeypatch.setattr(accept_mod, "_run_fault_config_remove", _spy_remove)
        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        code = accept_mod.main(
            [
                "--root",
                str(env.root),
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--fault",
                "config-change",
                "--fault",
                "config-remove",
            ]
        )
        captured = capsys.readouterr()
        res = _parse_accept_result(code, captured.out, captured.err)
        assert_accept_exit(res, 0)
        _ = res.json
        assert seen_timeouts == {"config-change": 5.0, "config-remove": 5.0}

    @pytest.mark.parametrize("boundary", ["start", "end"])
    def test_live_window_boundary_promotion_between_reads_does_not_false_fail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
    ) -> None:
        env = _FakeStationEnv(tmp_path / boundary)
        spec = importlib.util.spec_from_file_location("silvasonic_native_accept_b", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        targets = accept_mod._load_targets(env.data_root, None)

        in_post_phase = [False]
        promoted_boundary = [False]
        real_list_audio = accept_mod._list_audio_files
        real_load_journal = accept_mod._load_journal_entries

        def _maybe_promote_on_first_read(phase: str) -> None:
            if promoted_boundary[0]:
                return
            if boundary == "start" and phase == "pre":
                promoted_boundary[0] = True
                # Healthy segment promoted atomically (files + journal) mid-pre-window snapshot.
                _write_segment(env.workspace, start=now - dt.timedelta(seconds=2), seq=0)
            elif boundary == "end" and phase == "post":
                promoted_boundary[0] = True
                # Healthy segment promoted atomically (files + journal) mid-post-window snapshot.
                _write_segment(env.workspace, start=now + dt.timedelta(seconds=10), seq=1)

        def _hook_list_audio(ws: Path, stream: str) -> set[str]:
            res = real_list_audio(ws, stream)
            _maybe_promote_on_first_read("post" if in_post_phase[0] else "pre")
            return res

        def _hook_load_journal(ws: Path) -> tuple[list[dict[str, Any]], list[str]]:
            res = real_load_journal(ws)
            _maybe_promote_on_first_read("post" if in_post_phase[0] else "pre")
            return res

        def _fake_sleep(_secs: float) -> None:
            # Normal segment promoted during the observation window itself.
            _write_segment(
                env.workspace,
                start=now if boundary == "end" else now + dt.timedelta(seconds=8),
                seq=1 if boundary == "start" else 0,
            )
            in_post_phase[0] = True

        monkeypatch.setattr(accept_mod, "_list_audio_files", _hook_list_audio)
        monkeypatch.setattr(accept_mod, "_load_journal_entries", _hook_load_journal)
        monkeypatch.setattr(
            accept_mod,
            "time",
            types.SimpleNamespace(
                monotonic=lambda: 1010.0 if in_post_phase[0] else 1000.0,
                sleep=_fake_sleep,
                time=time.time,
            ),
        )

        checks, _, _ = accept_mod._run_core_round(
            root=env.root,
            data_root_dir=env.data_root,
            runtime_dir=env.root / "run" / "silvasonic",
            release_id=env.release_id,
            release_dir=env.release_dir,
            targets=targets,
            window_s=10.0,
            window_start=None,
            window_end=None,
            index_grace_s=999999999.0,
            db_path=env.db_path,
            api_url=None,
        )
        assert promoted_boundary[0] is True
        c2 = next(c for c in checks if c["name"] == "window_segments_and_journal")
        assert c2["ok"] is True, c2["issues"]

    def test_sqlite_read_wal_tree_digest_and_root_delegates_to_db_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        rel_path = f"{env.workspace_name}/data/raw/2026-12-10T12-00-00Z_10s_1a2b3c4d_00000000.flac"
        _init_recordings_db(env.db_path, [rel_path])

        spec = importlib.util.spec_from_file_location("silvasonic_accept_wal", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        wal_sidecars = frozenset({"database/silvasonic.db-wal", "database/silvasonic.db-shm"})
        before = _tree_snapshot(env.data_root, ignore_rel_paths=wal_sidecars)
        db_uid = env.db_path.stat().st_uid
        db_user = pwd.getpwuid(db_uid).pw_name

        # 1. Owner read on WAL DB leaves tree digest & owners unchanged apart from WAL sidecars.
        found = accept_mod._lookup_indexed_sqlite(env.db_path, [rel_path])
        assert found == {rel_path}
        after = _tree_snapshot(env.data_root, ignore_rel_paths=wal_sidecars)
        assert after == before
        for sidecar_name in ("silvasonic.db-wal", "silvasonic.db-shm"):
            sidecar = env.db_path.parent / sidecar_name
            if sidecar.exists():
                assert sidecar.stat().st_uid == db_uid

        # 2. With effective user faked to root, query_sqlite_ro delegates to injected runner as
        # DB owner and NEVER calls sqlite3.connect in the root process.
        runner_calls: list[tuple[int, str, list[str]]] = []

        def _fake_owner_runner(
            uid: int,
            user: str,
            cmd: list[str],
            stdin_data: str,
        ) -> subprocess.CompletedProcess[str]:
            runner_calls.append((uid, user, cmd))
            return subprocess.run(
                cmd,
                input=stdin_data,
                capture_output=True,
                text=True,
                check=False,
            )

        def _forbid_root_connect(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("root process must never call sqlite3.connect")

        monkeypatch.setattr(accept_mod.os, "geteuid", lambda: 0)
        monkeypatch.setattr(accept_mod.sqlite3, "connect", _forbid_root_connect)

        rows = accept_mod.query_sqlite_ro(
            env.db_path,
            [{"sql": "SELECT raw_path FROM recordings WHERE raw_path = ?", "params": [rel_path]}],
            runner=_fake_owner_runner,
        )
        assert rows == [[[rel_path]]]
        assert len(runner_calls) == 1
        assert runner_calls[0][0] == db_uid
        assert runner_calls[0][1] == db_user

        # Also prove _lookup_indexed_sqlite goes through the same seam via _sqlite_owner_runner.
        monkeypatch.setattr(accept_mod, "_sqlite_owner_runner", _fake_owner_runner)
        found_via_root = accept_mod._lookup_indexed_sqlite(env.db_path, [rel_path])
        assert found_via_root == {rel_path}
        assert len(runner_calls) == 2

    @pytest.mark.parametrize(
        ("label", "mutator"),
        [
            ("non_numeric_interval", lambda d: {**d, "interval_s": "not-a-number"}),
            ("bool_interval", lambda d: {**d, "interval_s": True}),
            ("zero_interval", lambda d: {**d, "interval_s": 0}),
            ("bool_contract_version", lambda d: {**d, "contract_version": True}),
            ("zero_contract_version", lambda d: {**d, "contract_version": 0}),
            ("wrong_instance_id", lambda d: {**d, "instance_id": "COMPLETELY-WRONG-INSTANCE"}),
            ("string_timestamp", lambda d: {**d, "timestamp": "2026-12-10T12:00:00Z"}),
            ("non_dict_array", lambda _d: []),
        ],
    )
    def test_unit_and_status_validates_status_json_without_crashing(
        self, tmp_path: Path, label: str, mutator: Any
    ) -> None:
        _ = label
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        _write_segment(env.workspace, start=t0, seq=0)
        doc = json.loads(env.status_file.read_text(encoding="utf-8"))
        env.status_file.write_text(json.dumps(mutator(doc)), encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable,
                str(_ACCEPT_SCRIPT),
                "--root",
                str(env.root),
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--index-grace",
                "999999999",
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
            check=False,
        )
        res = _parse_accept_result(proc.returncode, proc.stdout, proc.stderr)
        assert_accept_exit(res, 1)
        assert proc.stdout.strip(), f"expected JSON on stdout, stderr={proc.stderr!r}"
        out = res.json
        assert out["ok"] is False
        assert _check_map(out)["unit_and_status"]["ok"] is False

    def test_main_outermost_json_error_boundary_on_unhandled_exception(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        spec = importlib.util.spec_from_file_location("silvasonic_accept_err", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        def _boom(**_kwargs: Any) -> Any:
            raise RuntimeError("synthetic accept crash")

        monkeypatch.setattr(accept_mod, "_run_core_round", _boom)
        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        code = accept_mod.main(["--root", str(env.root), "--window", "0"])
        captured = capsys.readouterr()
        res = _parse_accept_result(code, captured.out, captured.err)

        assert_accept_exit(res, accept_mod.EXIT_FAIL)
        assert "RuntimeError: synthetic accept crash" in captured.err
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["error_type"] == "RuntimeError"
        assert "synthetic accept crash" in payload["error"]
        assert "exit codes" in accept_mod.build_parser().format_help().lower()

    @pytest.mark.timeout(60)
    def test_fault_sigkill_passes_with_zero_frames_lost_at_new_run_start(
        self, tmp_path: Path
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        env.config_data["stream"]["segment_duration_s"] = 1
        env.config_file.write_text(json.dumps(env.config_data, indent=2), encoding="utf-8")
        env.sys_state[env.unit]["RestartUSec"] = "2s"
        env._save_sys_state()

        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, duration_s=10, seq=0, run_id="11111111")
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        env.pid = victim.pid
        env.sys_state[env.unit]["MainPID"] = victim.pid
        env._save_sys_state()
        env.set_proc_exe(victim.pid)

        stop_sup = threading.Event()

        def _respawn_contract_compliant() -> None:
            victim.wait()
            if stop_sup.is_set():
                return
            new_pid = victim.pid + 1000
            env.set_proc_exe(new_pid)
            # Rescued segment: 12:00:10..12:00:14 (4 s captured before SIGKILL).
            _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=10),
                duration_s=10,
                seq=1,
                run_id="11111111",
                raw_frames=384000 * 4,
                proc_frames=48000 * 4,
            )
            # First segment of new run: frames_lost_before == 0 (per segment-journal v1.0.0!),
            # starting at 12:00:17 -> cross_run_gap_s == 3.0 s (< 2s + 10s).
            _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=17),
                duration_s=10,
                seq=0,
                run_id="22222222",
                frames_lost_before=0,
            )
            env.sys_state[env.unit]["MainPID"] = new_pid
            env.sys_state[env.unit]["NRestarts"] = 1
            env._save_sys_state()
            env.write_status(version=env.release_id, state="recording", start_count=2)

        sup = threading.Thread(target=_respawn_contract_compliant)
        sup.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--index-grace",
                    "999999999",
                    "--fault",
                    "sigkill",
                    "--fault-timeout",
                    "20",
                ]
            )
        finally:
            stop_sup.set()
            if victim.poll() is None:
                victim.kill()
                victim.wait()
            sup.join()

        assert_accept_exit(res, 0)
        sig_chk = _check_map(res.json)["fault_sigkill"]
        assert sig_chk["ok"] is True
        assert sig_chk["rescued"] is True
        assert sig_chk["cross_run_gap_s"] == pytest.approx(3.0, abs=0.01)

    @pytest.mark.timeout(60)
    @pytest.mark.parametrize(
        "defect",
        ["nonpositive_gap", "oversized_gap", "nonzero_seq", "corrupt_rescue"],
    )
    def test_fault_sigkill_rejects_bad_cross_run_gap_seq_or_rescue_checksum(
        self, tmp_path: Path, defect: str
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        env.config_data["stream"]["segment_duration_s"] = 1
        env.config_file.write_text(json.dumps(env.config_data, indent=2), encoding="utf-8")
        env.sys_state[env.unit]["RestartUSec"] = "1s"
        env._save_sys_state()

        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, duration_s=10, seq=0, run_id="11111111")
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        env.pid = victim.pid
        env.sys_state[env.unit]["MainPID"] = victim.pid
        env._save_sys_state()
        env.set_proc_exe(victim.pid)

        stop_sup = threading.Event()

        def _respawn_defective() -> None:
            victim.wait()
            if stop_sup.is_set():
                return
            new_pid = victim.pid + 1000
            env.set_proc_exe(new_pid)

            rescued = _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=10),
                duration_s=10,
                seq=1,
                run_id="11111111",
                raw_frames=384000 * 4,
                proc_frames=48000 * 4,
            )
            if defect == "corrupt_rescue":
                raw_file = env.workspace / "data" / "raw" / rescued["files"]["raw"]["name"]
                raw_file.write_bytes(b"corrupted-bytes-wrong-sha256")

            next_offset = 17
            next_seq = 0
            if defect == "nonpositive_gap":
                next_offset = 14  # gap == 0.0 s (must be > 0)
            elif defect == "oversized_gap":
                next_offset = 26  # gap == 12.0 s (>= RestartUSec 1s + 10s = 11s)
            elif defect == "nonzero_seq":
                next_seq = 1

            _write_segment(
                env.workspace,
                start=t0 + dt.timedelta(seconds=next_offset),
                duration_s=10,
                seq=next_seq,
                run_id="22222222",
                frames_lost_before=3 * 384000,
            )
            env.sys_state[env.unit]["MainPID"] = new_pid
            env.sys_state[env.unit]["NRestarts"] = 1
            env._save_sys_state()
            env.write_status(version=env.release_id, state="recording", start_count=2)

        sup = threading.Thread(target=_respawn_defective)
        sup.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--index-grace",
                    "999999999",
                    "--fault",
                    "sigkill",
                    "--fault-timeout",
                    "20",
                ]
            )
        finally:
            stop_sup.set()
            if victim.poll() is None:
                victim.kill()
                victim.wait()
            sup.join()

        assert_accept_exit(res, 1)
        sig_chk = _check_map(res.json)["fault_sigkill"]
        assert sig_chk["ok"] is False, sig_chk
        if defect == "corrupt_rescue":
            assert sig_chk["rescued"] is False

    def test_post_window_journal_retry_closes_promotion_micro_race(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Part 1: promotion lands between after_processed and journal append -> 1 retry succeeds.
        env = _FakeStationEnv(tmp_path / "race")
        spec = importlib.util.spec_from_file_location("silvasonic_accept_race", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        targets = accept_mod._load_targets(env.data_root, None)

        in_post_phase = [False]
        post_journal_reads = [0]
        retry_sleeps: list[float] = []
        delayed_entry: list[dict[str, Any]] = []
        real_load_journal = accept_mod._load_journal_entries

        def _fake_sleep(secs: float) -> None:
            if in_post_phase[0]:
                retry_sleeps.append(secs)
                return
            # Segment 0 promoted completely during window.
            _write_segment(env.workspace, start=now, duration_s=10, seq=0)
            # Segment 1 has files promoted BEFORE post-window snapshot, journal line delayed!
            pending = _write_segment(
                env.workspace,
                start=now + dt.timedelta(seconds=10),
                duration_s=10,
                seq=1,
                write_journal=False,
            )
            delayed_entry.append(pending)
            in_post_phase[0] = True

        def _hook_load_journal(ws: Path) -> tuple[list[dict[str, Any]], list[str]]:
            res = real_load_journal(ws)
            if in_post_phase[0]:
                post_journal_reads[0] += 1
                if post_journal_reads[0] == 1 and delayed_entry:
                    # Recorder finishes appending segment 1's journal line right after first read!
                    entry = delayed_entry.pop()
                    jfile = ws / "journal" / f"segments-{entry['started_at'][:10]}.jsonl"
                    with jfile.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
            return res

        monkeypatch.setattr(accept_mod, "_load_journal_entries", _hook_load_journal)
        monkeypatch.setattr(
            accept_mod,
            "time",
            types.SimpleNamespace(
                monotonic=lambda: 1020.0 if in_post_phase[0] else 1000.0,
                sleep=_fake_sleep,
                time=time.time,
            ),
        )

        checks, _, _ = accept_mod._run_core_round(
            root=env.root,
            data_root_dir=env.data_root,
            runtime_dir=env.root / "run" / "silvasonic",
            release_id=env.release_id,
            release_dir=env.release_dir,
            targets=targets,
            window_s=20.0,
            window_start=None,
            window_end=None,
            index_grace_s=999999999.0,
            db_path=env.db_path,
            api_url=None,
        )
        c2 = next(c for c in checks if c["name"] == "window_segments_and_journal")
        assert c2["ok"] is True, c2["issues"]
        assert post_journal_reads[0] >= 2
        assert any(0.0 < s <= 0.2 for s in retry_sleeps), retry_sleeps

        # Part 2: a genuinely unjournaled file still fails even after the one retry!
        env2 = _FakeStationEnv(tmp_path / "orphan")
        targets2 = accept_mod._load_targets(env2.data_root, None)
        monkeypatch.setattr(accept_mod, "_load_journal_entries", real_load_journal)
        in_post2 = [False]

        def _fake_sleep_orphan(_secs: float) -> None:
            if in_post2[0]:
                return
            _write_segment(env2.workspace, start=now, duration_s=10, seq=0)
            _write_segment(
                env2.workspace,
                start=now + dt.timedelta(seconds=10),
                duration_s=10,
                seq=1,
                write_journal=False,
            )
            in_post2[0] = True

        monkeypatch.setattr(
            accept_mod,
            "time",
            types.SimpleNamespace(
                monotonic=lambda: 1020.0 if in_post2[0] else 1000.0,
                sleep=_fake_sleep_orphan,
                time=time.time,
            ),
        )
        monkeypatch.setenv("PATH", f"{env2.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        checks2, _, _ = accept_mod._run_core_round(
            root=env2.root,
            data_root_dir=env2.data_root,
            runtime_dir=env2.root / "run" / "silvasonic",
            release_id=env2.release_id,
            release_dir=env2.release_dir,
            targets=targets2,
            window_s=20.0,
            window_start=None,
            window_end=None,
            index_grace_s=999999999.0,
            db_path=env2.db_path,
            api_url=None,
        )
        c2_orphan = next(c for c in checks2 if c["name"] == "window_segments_and_journal")
        assert c2_orphan["ok"] is False
        assert any("has no journal line" in iss for iss in c2_orphan["issues"])

    @pytest.mark.parametrize(
        ("seg_dur_s", "healthy_count", "missing_count"),
        [(10, 11, 10), (30, 3, 2)],
    )
    def test_live_window_120s_allows_sleep_overshoot_and_rejects_missing_segment(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        seg_dur_s: int,
        healthy_count: int,
        missing_count: int,
    ) -> None:
        spec = importlib.util.spec_from_file_location("silvasonic_accept_f1", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        def _run_case(label: str, count: int) -> dict[str, Any]:
            env = _FakeStationEnv(tmp_path / f"{seg_dur_s}-{label}")
            env.config_data["stream"]["segment_duration_s"] = seg_dur_s
            env.config_file.write_text(json.dumps(env.config_data, indent=2), encoding="utf-8")
            targets = accept_mod._load_targets(env.data_root, None)
            monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            now = dt.datetime.now(dt.UTC).replace(microsecond=0)
            clock = [1000.0]

            def _fake_monotonic() -> float:
                return clock[0]

            def _fake_sleep(secs: float) -> None:
                # Realistic Linux sleep overshoot (+5 ms) during --window 120.
                clock[0] += secs + 0.005
                for i in range(count):
                    _write_segment(
                        env.workspace,
                        start=now + dt.timedelta(seconds=i * seg_dur_s),
                        duration_s=seg_dur_s,
                        seq=i,
                    )

            monkeypatch.setattr(
                accept_mod,
                "time",
                types.SimpleNamespace(
                    monotonic=_fake_monotonic,
                    sleep=_fake_sleep,
                    time=time.time,
                ),
            )
            checks, _, _ = accept_mod._run_core_round(
                root=env.root,
                data_root_dir=env.data_root,
                runtime_dir=env.root / "run" / "silvasonic",
                release_id=env.release_id,
                release_dir=env.release_dir,
                targets=targets,
                window_s=120.0,
                window_start=None,
                window_end=None,
                index_grace_s=999999999.0,
                db_path=env.db_path,
                api_url=None,
            )
            return next(c for c in checks if c["name"] == "window_segments_and_journal")

        c2_healthy = _run_case("healthy", healthy_count)
        assert c2_healthy["ok"] is True, c2_healthy["issues"]

        c2_missing = _run_case("missing", missing_count)
        assert c2_missing["ok"] is False, c2_missing

    @pytest.mark.parametrize(
        ("label", "bad_entry"),
        [
            (
                "bad_started_at",
                {
                    "v": 1,
                    "segment": "2026-12-10T12-00-10Z_10s_1a2b3c4d_00000001",
                    "run_id": "1a2b3c4d",
                    "sequence": 1,
                    "started_at": "not-a-valid-timestamp",
                    "clock_synced": True,
                    "frames_lost_before": 0,
                    "files": {},
                },
            ),
            (
                "null_sequence",
                {
                    "v": 1,
                    "segment": "2026-12-10T12-00-10Z_10s_1a2b3c4d_00000001",
                    "run_id": "1a2b3c4d",
                    "sequence": None,
                    "started_at": "2026-12-10T12:00:10Z",
                    "clock_synced": True,
                    "frames_lost_before": 0,
                    "files": {},
                },
            ),
        ],
    )
    def test_malformed_journal_timestamp_or_sequence_fails_named_check_not_crash(
        self, tmp_path: Path, label: str, bad_entry: dict[str, Any]
    ) -> None:
        _ = label
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )
        jfile = env.workspace / "journal" / "segments-2026-12-10.jsonl"
        with jfile.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(bad_entry) + "\n")

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        out = res.json
        assert out["ok"] is False
        assert "error_type" not in out
        checks = _check_map(out)
        assert len(checks) == 5
        assert checks["window_segments_and_journal"]["ok"] is False
        assert checks["unit_and_status"]["ok"] is True

    @pytest.mark.timeout(60)
    @pytest.mark.parametrize(
        ("fault_arg", "check_name"),
        [("sigkill", "fault_sigkill"), ("config-change", "fault_config_change")],
    )
    def test_missing_start_count_in_status_fails_fault_check_cleanly(
        self, tmp_path: Path, fault_arg: str, check_name: str
    ) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )
        doc = json.loads(env.status_file.read_text(encoding="utf-8"))
        del doc["recorder"]["start_count"]
        env.status_file.write_text(json.dumps(doc), encoding="utf-8")
        orig_cfg = env.config_file.read_text(encoding="utf-8")

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--fault",
                fault_arg,
                "--fault-timeout",
                "0.3",
            ]
        )
        assert_accept_exit(res, 1)
        out = res.json
        assert out["ok"] is False
        assert "error_type" not in out
        checks = _check_map(out)
        assert check_name in checks
        assert checks[check_name]["ok"] is False
        assert env.config_file.read_text(encoding="utf-8") == orig_cfg

    def test_sqlite_owner_runner_overrides_foreign_dbus_session_bus_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = importlib.util.spec_from_file_location("silvasonic_accept_dbus", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        fake_runuser = bin_dir / "runuser"
        fake_runuser.write_text(
            f"#!{sys.executable}\n"
            "import json, os\n"
            "print(json.dumps({\n"
            "    'XDG_RUNTIME_DIR': os.environ.get('XDG_RUNTIME_DIR'),\n"
            "    'DBUS_SESSION_BUS_ADDRESS': os.environ.get('DBUS_SESSION_BUS_ADDRESS'),\n"
            "}))\n",
            encoding="utf-8",
        )
        fake_runuser.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/0/bus")

        proc = accept_mod._sqlite_owner_runner(1000, "station", ["true"], "")
        assert proc.returncode == 0
        seen = json.loads(proc.stdout)
        assert seen["XDG_RUNTIME_DIR"] == "/run/user/1000"
        assert seen["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"

    @pytest.mark.timeout(90)
    def test_fault_usb_unbind_scoped_under_root_and_handles_oserror(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        spec = importlib.util.spec_from_file_location("silvasonic_accept_usb", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        # 1. Happy path under fake --root sysfs with faked root euid.
        env = _FakeStationEnv(tmp_path / "happy")
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )
        usb_dir = env.root / "sys" / "bus" / "usb" / "drivers" / "usb"
        usb_dir.mkdir(parents=True)
        unbind_f = usb_dir / "unbind"
        bind_f = usb_dir / "bind"
        unbind_f.write_text("", encoding="utf-8")
        bind_f.write_text("", encoding="utf-8")

        stop_watcher = threading.Event()

        def _usb_watcher() -> None:
            last_state = "init"
            while not stop_watcher.is_set():
                if bind_f.read_text(encoding="utf-8").strip() == "1-1":
                    desired = "bound"
                elif unbind_f.read_text(encoding="utf-8").strip() == "1-1":
                    desired = "unbound"
                else:
                    desired = last_state
                if desired != last_state:
                    if desired == "bound":
                        env.write_status(version=env.release_id, state="recording", start_count=1)
                    else:
                        env.write_status(
                            version=env.release_id,
                            state="standby",
                            reason="device_missing",
                            start_count=1,
                        )
                    last_state = desired
                stop_watcher.wait(0.01)

        monkeypatch.setattr(accept_mod.os, "geteuid", lambda: 0)
        monkeypatch.setattr(accept_mod, "_verify_root_only_writable", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            accept_mod,
            "_sqlite_owner_runner",
            lambda _u, _n, cmd, inp: subprocess.run(
                cmd, input=inp, capture_output=True, text=True, check=False
            ),
        )
        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        watcher = threading.Thread(target=_usb_watcher)
        watcher.start()
        try:
            code = accept_mod.main(
                [
                    "--root",
                    str(env.root),
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault-usb-unbind",
                    "1-1",
                    "--fault-timeout",
                    "20",
                ]
            )
        finally:
            stop_watcher.set()
            watcher.join()
        captured = capsys.readouterr()
        res = _parse_accept_result(code, captured.out, captured.err)
        assert_accept_exit(res, 0)
        out = res.json
        assert _check_map(out)["fault_usb_unbind"]["ok"] is True
        assert unbind_f.read_text(encoding="utf-8").strip() == "1-1"
        assert bind_f.read_text(encoding="utf-8").strip() == "1-1"

        # 2. Missing sysfs unbind path fails fault_usb_unbind cleanly without crashing out.
        env2 = _FakeStationEnv(tmp_path / "missing-sysfs")
        e1 = _write_segment(env2.workspace, start=t0, seq=0)
        _init_recordings_db(
            env2.db_path, [f"{env2.workspace_name}/data/raw/{e1['files']['raw']['name']}"]
        )
        monkeypatch.setenv("PATH", f"{env2.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        code2 = accept_mod.main(
            [
                "--root",
                str(env2.root),
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--fault-usb-unbind",
                "1-1",
                "--fault-timeout",
                "0.3",
            ]
        )
        captured2 = capsys.readouterr()
        res2 = _parse_accept_result(code2, captured2.out, captured2.err)
        assert_accept_exit(res2, 1)
        out2 = res2.json
        assert "error_type" not in out2
        assert _check_map(out2)["fault_usb_unbind"]["ok"] is False

    def test_o1_root_delegates_config_writes_below_data_root_and_refuses_symlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """O-1: Root never writes/unlinks/chmods below data_root; symlinks and tmp refused."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_o1", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)
        env = _FakeStationEnv(tmp_path / "root-write")
        runuser_log = tmp_path / "runuser.log"
        fake_runuser = env.bin_dir / "runuser"
        fake_runuser.write_text(
            f"#!{sys.executable}\n"
            "import json, subprocess, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            f"with Path({str(runuser_log)!r}).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "cmd = args[args.index('--') + 1:]\n"
            "proc = subprocess.run(cmd, check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        fake_runuser.chmod(0o755)
        owner_user = pwd.getpwuid(env.data_root.stat().st_uid).pw_name

        # 1. Under faked geteuid()==0 + root-write guard, _atomic_write_text delegates to owner.
        monkeypatch.setattr(accept_mod.os, "geteuid", lambda: 0)
        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        _forbid_root_writes_below(monkeypatch, env.data_root)

        victim_pid = tmp_path / "victim-pid-tmp"
        victim_pid.write_text("SECRET-PID\n", encoding="utf-8")
        os.chmod(victim_pid, 0o600)
        before_pid = victim_pid.stat()
        (env.config_file.parent / f".{env.config_file.name}.tmp.{os.getpid()}").symlink_to(
            victim_pid
        )

        orig_text = env.config_file.read_text(encoding="utf-8")
        updated_text = orig_text.replace('"revision": 1', '"revision": 2')
        accept_mod._atomic_write_text(env.config_file, updated_text)
        assert '"revision": 2' in env.config_file.read_text(encoding="utf-8")
        assert victim_pid.read_text(encoding="utf-8") == "SECRET-PID\n"
        assert (victim_pid.stat().st_mode & 0o777) == 0o600
        assert victim_pid.stat().st_uid == before_pid.st_uid
        logged = [json.loads(line) for line in runuser_log.read_text(encoding="utf-8").splitlines()]
        assert any(args[:2] == ["-u", owner_user] and "-c" in args for args in logged)

        # 2. Symlink at exact temp name is refused by O_CREAT|O_EXCL|O_NOFOLLOW.
        victim_tmp = tmp_path / "victim-exact-tmp"
        victim_tmp.write_text("SECRET-EXACT\n", encoding="utf-8")
        os.chmod(victim_tmp, 0o600)
        planted = f".{env.config_file.name}.tmp.planted"
        (env.config_file.parent / planted).symlink_to(victim_tmp)
        with monkeypatch.context() as mp:
            mp.setattr(
                accept_mod, "_generate_tmp_name", lambda _n, fixed=planted: fixed, raising=False
            )
            with pytest.raises(RuntimeError, match="symlink"):
                accept_mod._atomic_write_text(env.config_file, orig_text)
        assert victim_tmp.read_text(encoding="utf-8") == "SECRET-EXACT\n"
        assert (victim_tmp.stat().st_mode & 0o777) == 0o600

        # 3. Symlink at config target is refused without touching target outside data_root.
        env2 = _FakeStationEnv(tmp_path / "symlink-config")
        victim_cfg = tmp_path / "victim-cfg-target"
        victim_cfg.write_text("SECRET-CFG\n", encoding="utf-8")
        os.chmod(victim_cfg, 0o600)
        # Swap config_file to a symlink before installing root-write guard on env2.data_root.
        cfg_sym = env2.config_file
        cfg_sym.unlink()
        cfg_sym.symlink_to(victim_cfg)
        _forbid_root_writes_below(monkeypatch, env2.data_root)
        with pytest.raises(RuntimeError, match="symlink"):
            accept_mod._atomic_write_text(cfg_sym, orig_text)
        assert victim_cfg.read_text(encoding="utf-8") == "SECRET-CFG\n"
        assert (victim_cfg.stat().st_mode & 0o777) == 0o600

        # 4. Symlink at <data-root>/config is refused when data_root_dir is traversed.
        env3 = _FakeStationEnv(tmp_path / "symlink-parent")
        victim_dir = tmp_path / "victim-cfg-dir"
        victim_dir.mkdir()
        os.chmod(victim_dir, 0o700)
        (victim_dir / "recorder").mkdir()
        # Replace <data-root>/config with symlink to victim_dir.
        import shutil as _shutil

        _shutil.rmtree(env3.data_root / "config")
        (env3.data_root / "config").symlink_to(victim_dir)
        _forbid_root_writes_below(monkeypatch, env3.data_root)
        with pytest.raises(RuntimeError, match="symlink"):
            accept_mod._atomic_write_text(
                env3.data_root / "config" / "recorder" / f"{env3.instance_id}.json",
                orig_text,
                data_root_dir=env3.data_root,
            )
        assert (victim_dir.stat().st_mode & 0o777) == 0o700
        assert list((victim_dir / "recorder").iterdir()) == []

        # 5. _run_fault_config_remove also never unlinks/writes below data_root as root.
        env4 = _FakeStationEnv(tmp_path / "root-remove")
        target4 = accept_mod._load_targets(env4.data_root, None)[0]
        _forbid_root_writes_below(monkeypatch, env4.data_root)
        res_rm = accept_mod._run_fault_config_remove(
            env4.root / "run" / "silvasonic", target4, timeout_s=0.1
        )
        assert res_rm["name"] == "fault_config_remove"
        assert target4.config_path.is_file()

    @pytest.mark.timeout(90)
    def test_o2_root_refuses_non_root_writable_script_or_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-2: accept_recorder.py run as root refuses unsafe script, dir, or --config."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_o2", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        env = _FakeStationEnv(tmp_path)
        assert accept_mod.__file__ is not None
        script_path = os.path.normpath(str(Path(accept_mod.__file__).resolve()))
        script_dir = os.path.normpath(str(Path(accept_mod.__file__).resolve().parent))
        cfg_path = os.path.normpath(str(env.config_file.resolve()))
        cfg_dir = os.path.normpath(str(env.config_file.resolve().parent))
        real_stat = os.stat
        real_lstat = os.lstat

        def _fake_stat_with(base_fn: Any, overrides: dict[str, tuple[int, int]]) -> Any:
            def _inner(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                res = base_fn(p, *args, **kwargs)
                if not isinstance(p, int):
                    key = os.path.normpath(os.fspath(p))
                    if key in overrides:
                        uid, mode = overrides[key]
                        lst = list(res)
                        lst[stat.ST_UID] = uid
                        lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                        return os.stat_result(lst)
                return res

            return _inner

        def _fake_stat(overrides: dict[str, tuple[int, int]]) -> Any:
            return _fake_stat_with(real_stat, overrides)

        def _fake_lstat(overrides: dict[str, tuple[int, int]]) -> Any:
            return _fake_stat_with(real_lstat, overrides)

        # 1. Script owned by non-root while running as root -> refused before any checks.
        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            code1 = accept_mod.main(["--root", str(env.root), "--window", "0"])
        cap1 = capsys.readouterr()
        res1 = _parse_accept_result(code1, cap1.out, cap1.err)
        assert_accept_exit(res1, 1)
        out1 = res1.json
        assert out1["ok"] is False
        assert "sudo install -d -m 0700" in out1["error"]

        script_ancestors = {
            os.path.normpath(str(anc)): (0, 0o755)
            for candidate in (
                Path(accept_mod.__file__).absolute(),
                Path(accept_mod.__file__).resolve(),
            )
            for anc in candidate.parents
        }

        # 2. Script root-owned in 0700 dir, non-root --config OUTSIDE <data-root>/config/recorder/
        #    -> refused.
        ext_cfg = tmp_path / "external-untrusted.json"
        ext_cfg.write_text(env.config_file.read_text(encoding="utf-8"), encoding="utf-8")
        ext_cfg_path = os.path.normpath(str(ext_cfg.resolve()))
        ext_cfg_dir = os.path.normpath(str(ext_cfg.resolve().parent))
        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            ov2 = {
                **script_ancestors,
                script_path: (0, 0o644),
                script_dir: (0, 0o700),
                ext_cfg_path: (1000, 0o644),
                ext_cfg_dir: (0, 0o700),
            }
            mp.setattr(accept_mod.os, "stat", _fake_stat(ov2))
            mp.setattr(accept_mod.os, "lstat", _fake_lstat(ov2))
            code2 = accept_mod.main(
                ["--root", str(env.root), "--window", "0", "--config", str(ext_cfg)]
            )
        cap2 = capsys.readouterr()
        res2 = _parse_accept_result(code2, cap2.out, cap2.err)
        assert_accept_exit(res2, 1)
        out2 = res2.json
        assert out2["ok"] is False
        assert "--config" in out2["error"]

        # 3. Symlinked --config inside <data-root>/config/recorder/ -> refused.
        sym_cfg = env.data_root / "config" / "recorder" / "symlinked.json"
        sym_cfg.symlink_to(ext_cfg)
        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            ov3 = {**script_ancestors, script_path: (0, 0o644), script_dir: (0, 0o700)}
            mp.setattr(accept_mod.os, "stat", _fake_stat(ov3))
            mp.setattr(accept_mod.os, "lstat", _fake_lstat(ov3))
            code3 = accept_mod.main(
                ["--root", str(env.root), "--window", "0", "--config", str(sym_cfg)]
            )
        cap3 = capsys.readouterr()
        res3 = _parse_accept_result(code3, cap3.out, cap3.err)
        assert_accept_exit(res3, 1)
        out3 = res3.json
        assert out3["ok"] is False
        assert "symlink" in out3["error"].lower()
        sym_cfg.unlink()

        # 4. Review F-2: Root-staged accept_recorder.py with --fault-usb-unbind and a live
        #    station-user-owned --config <data-root>/config/recorder/<mic2>.json succeeds and
        #    targets <mic2> (not <mic1>).
        env2 = _FakeStationEnv(tmp_path / "two-mic-usb", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        # Add second microphone config + workspace + status + systemd unit.
        mic2_id = "0869-0389-00000002"
        mic2_ws_name = "ultramic-384-evo-0002"
        mic2_ws = env2.data_root / "recorder" / mic2_ws_name
        (mic2_ws / "data" / "raw").mkdir(parents=True)
        (mic2_ws / "journal").mkdir(parents=True)
        mic2_cfg = env2.data_root / "config" / "recorder" / f"{mic2_id}.json"
        cfg2_doc = json.loads(env2.config_file.read_text(encoding="utf-8"))
        cfg2_doc["instance_id"] = mic2_id
        cfg2_doc["workspace_name"] = mic2_ws_name
        mic2_cfg.write_text(json.dumps(cfg2_doc, indent=2), encoding="utf-8")
        mic2_cfg.chmod(0o644)
        mic2_unit = f"silvasonic-recorder@{mic2_id}.service"
        env2.sys_state[mic2_unit] = dict(env2.sys_state[env2.unit])
        env2._save_sys_state()

        def _write_mic2_status(state: str, reason: str | None = None) -> None:
            st_dir = env2.root / "run" / "silvasonic" / mic2_id
            now = time.time()
            rec: dict[str, Any] = {
                "state": state,
                "config_revision": 1,
                "start_count": 1,
            }
            if reason is not None:
                rec["reason"] = reason
            doc = {
                "contract_version": 1,
                "instance_id": mic2_id,
                "service": "recorder",
                "version": env2.release_id,
                "timestamp": now,
                "interval_s": 10.0,
                "recorder": rec,
            }
            _atomic_write_bytes(
                st_dir / "status.json",
                json.dumps(doc).encode("utf-8"),
                mtime=now,
            )

        _write_mic2_status("recording")
        e2 = _write_segment(mic2_ws, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(env2.db_path, [f"{mic2_ws_name}/data/raw/{e2['files']['raw']['name']}"])

        usb_dir = env2.root / "sys" / "bus" / "usb" / "drivers" / "usb"
        usb_dir.mkdir(parents=True)
        unbind_f = usb_dir / "unbind"
        bind_f = usb_dir / "bind"
        unbind_f.write_text("", encoding="utf-8")
        bind_f.write_text("", encoding="utf-8")
        stop_watcher = threading.Event()

        def _usb_watcher() -> None:
            last_state = "init"
            while not stop_watcher.is_set():
                if bind_f.read_text(encoding="utf-8").strip() == "1-2":
                    desired = "bound"
                elif unbind_f.read_text(encoding="utf-8").strip() == "1-2":
                    desired = "unbound"
                else:
                    desired = last_state
                if desired != last_state:
                    if desired == "bound":
                        _write_mic2_status("recording")
                    else:
                        _write_mic2_status("standby", reason="device_missing")
                    last_state = desired
                stop_watcher.wait(0.01)

        watcher = threading.Thread(target=_usb_watcher)
        watcher.start()
        try:
            with monkeypatch.context() as mp:
                mp.setattr(accept_mod.os, "geteuid", lambda: 0)
                ov4 = {**script_ancestors, script_path: (0, 0o644), script_dir: (0, 0o700)}
                mp.setattr(accept_mod.os, "stat", _fake_stat(ov4))
                mp.setattr(accept_mod.os, "lstat", _fake_lstat(ov4))
                mp.setattr(
                    accept_mod,
                    "_sqlite_owner_runner",
                    lambda _u, _n, cmd, inp: subprocess.run(
                        cmd, input=inp, capture_output=True, text=True, check=False
                    ),
                )
                mp.setenv("PATH", f"{env2.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
                code4 = accept_mod.main(
                    [
                        "--root",
                        str(env2.root),
                        "--window",
                        "0",
                        "--window-start",
                        "2026-12-10T12:00:00Z",
                        "--window-end",
                        "2026-12-10T12:00:10Z",
                        "--config",
                        str(mic2_cfg),
                        "--fault-usb-unbind",
                        "1-2",
                        "--fault-timeout",
                        "20",
                    ]
                )
        finally:
            stop_watcher.set()
            watcher.join()
        cap4 = capsys.readouterr()
        res4 = _parse_accept_result(code4, cap4.out, cap4.err)
        assert_accept_exit(res4, 0)
        out4 = res4.json
        assert out4["ok"] is True
        checks4 = _check_map(out4)
        assert checks4["fault_usb_unbind"]["ok"] is True
        assert list(checks4["unit_and_status"]["instances"].keys()) == [mic2_id]
        assert unbind_f.read_text(encoding="utf-8") == "1-2"
        assert bind_f.read_text(encoding="utf-8") == "1-2"
        assert cfg_path and cfg_dir

    @pytest.mark.parametrize(
        ("case_name", "expected_field", "expected_line"),
        [
            ("files_list", "files", ":2:"),
            ("sample_rate_null", "sample_rate_hz", ":2:"),
            ("sample_rate_bool", "sample_rate_hz", ":2:"),
            ("frames_str", "frames", ":2:"),
            ("frames_negative", "frames", ":2:"),
            ("missing_prev_frames", "frames", ":1:"),
            ("frames_lost_str", "frames_lost_before", ":2:"),
            ("frames_lost_bool", "frames_lost_before", ":2:"),
            ("frames_lost_negative", "frames_lost_before", ":2:"),
            ("frames_lost_missing", "frames_lost_before", ":2:"),
        ],
    )
    def test_f3_malformed_or_negative_journal_fields_fail_named_check_with_line_and_field(
        self, tmp_path: Path, case_name: str, expected_field: str, expected_line: str
    ) -> None:
        """F-3: Bad/missing/bool/negative journal fields fail Check 2 cleanly with line & field."""
        env = _FakeStationEnv(tmp_path / case_name, processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e1 = _write_segment(
            env.workspace,
            start=t0,
            duration_s=10,
            seq=0,
            processed_enabled=False,
            write_journal=False,
        )
        e2 = _write_segment(
            env.workspace,
            start=t0 + dt.timedelta(seconds=10),
            duration_s=10,
            seq=1,
            processed_enabled=False,
            write_journal=False,
        )
        _init_recordings_db(
            env.db_path,
            [
                f"{env.workspace_name}/data/raw/{e1['files']['raw']['name']}",
                f"{env.workspace_name}/data/raw/{e2['files']['raw']['name']}",
            ],
        )

        # Mutate the journal entry for this case before writing the JSONL file.
        if case_name == "files_list":
            e2["files"] = ["unexpected"]
        elif case_name == "sample_rate_null":
            e2["files"]["raw"]["sample_rate_hz"] = None
        elif case_name == "sample_rate_bool":
            e2["files"]["raw"]["sample_rate_hz"] = True
        elif case_name == "frames_str":
            e2["files"]["raw"]["frames"] = "bad"
        elif case_name == "frames_negative":
            e2["files"]["raw"]["frames"] = -100
        elif case_name == "missing_prev_frames":
            del e1["files"]["raw"]["frames"]
        elif case_name == "frames_lost_str":
            e2["frames_lost_before"] = "bad"
        elif case_name == "frames_lost_bool":
            e2["frames_lost_before"] = True
        elif case_name == "frames_lost_negative":
            e2["frames_lost_before"] = -3840000
        elif case_name == "frames_lost_missing":
            del e2["frames_lost_before"]

        jfile = env.workspace / "journal" / "segments-2026-12-10.jsonl"
        jfile.write_text(
            json.dumps(e1, separators=(",", ":"))
            + "\n"
            + json.dumps(e2, separators=(",", ":"))
            + "\n",
            encoding="utf-8",
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:20Z",
            ]
        )
        assert_accept_exit(res, 1)
        out = res.json
        assert "error_type" not in out, out
        assert len(out["checks"]) == 5, out
        checks = _check_map(out)
        assert checks["unit_and_status"]["ok"] is True
        win = checks["window_segments_and_journal"]
        assert win["ok"] is False
        joined_issues = "\n".join(win["issues"])
        assert expected_field in joined_issues, joined_issues
        assert expected_line in joined_issues, joined_issues

    @pytest.mark.timeout(150)
    def test_o7_fault_config_remove_moves_aside_on_disk_and_restores_on_signal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """O-7: --fault config-remove moves config aside on disk (as owner) and restores on exit."""
        # 1. SIGKILL mid-fault leaves the aside copy on disk instead of losing it in memory.
        env_kill = _FakeStationEnv(tmp_path / "sigkill", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e1 = _write_segment(
            env_kill.workspace, start=t0, duration_s=10, seq=0, processed_enabled=False
        )
        _init_recordings_db(
            env_kill.db_path, [f"{env_kill.workspace_name}/data/raw/{e1['files']['raw']['name']}"]
        )
        orig_text = env_kill.config_file.read_text(encoding="utf-8")
        kill_marker = tmp_path / "sigkill" / "mutation-ready.marker"
        proc_kill = _spawn_accept_with_mutation_hook(
            env_kill,
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--fault",
                "config-remove",
                "--fault-timeout",
                "20",
            ],
            hook_op="rename_file",
            ready_marker=kill_marker,
        )
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline and not kill_marker.exists():
                time.sleep(0.01)
            assert kill_marker.exists(), "mutation rendezvous did not fire for SIGKILL test"
            assert not env_kill.config_file.exists(), "config was not moved aside during fault"
            aside_files = [
                p
                for p in env_kill.config_file.parent.iterdir()
                if p.name.startswith(f"{env_kill.config_file.name}.accept-fault.")
            ]
            assert len(aside_files) == 1, f"expected aside backup on disk, got {aside_files}"
            assert aside_files[0].read_text(encoding="utf-8") == orig_text
            proc_kill.send_signal(signal.SIGKILL)
            proc_kill.wait(timeout=30)
        finally:
            if proc_kill.poll() is None:
                proc_kill.kill()
                proc_kill.wait(timeout=5)
        assert aside_files[0].is_file()
        assert aside_files[0].read_text(encoding="utf-8") == orig_text

        # 2. SIGTERM and SIGHUP mid-fault restore the original config atomically before exiting.
        for sig in (signal.SIGTERM, signal.SIGHUP):
            env_sig = _FakeStationEnv(tmp_path / f"sig-{sig.name}", processed_enabled=False)
            es = _write_segment(
                env_sig.workspace, start=t0, duration_s=10, seq=0, processed_enabled=False
            )
            _init_recordings_db(
                env_sig.db_path,
                [f"{env_sig.workspace_name}/data/raw/{es['files']['raw']['name']}"],
            )
            orig_sig_text = env_sig.config_file.read_text(encoding="utf-8")
            ready_marker = tmp_path / f"sig-{sig.name}" / "mutation-ready.marker"
            release_marker = tmp_path / f"sig-{sig.name}" / "mutation-go.marker"
            proc_sig = _spawn_accept_with_mutation_hook(
                env_sig,
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "config-remove",
                    "--fault-timeout",
                    "20",
                ],
                hook_op="rename_file",
                ready_marker=ready_marker,
                release_marker=release_marker,
            )
            sig_out = ""
            sig_err = ""
            try:
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline and not ready_marker.exists():
                    time.sleep(0.01)
                assert ready_marker.exists(), "mutation hook did not fire for config-remove"
                assert not env_sig.config_file.exists()
                proc_sig.send_signal(sig)
                _release_rendezvous(release_marker)
                sig_out, sig_err = proc_sig.communicate(timeout=30)
            finally:
                if proc_sig.poll() is None:
                    proc_sig.kill()
                    proc_sig.wait(timeout=5)
            assert proc_sig.returncode is not None
            assert_accept_exit(
                _parse_accept_result(proc_sig.returncode, sig_out, sig_err), nonzero=True
            )
            sig_diag = f"rc={proc_sig.returncode} stdout={sig_out!r} stderr={sig_err!r}"
            assert proc_sig.returncode == 128 + int(sig), f"wrong rc on {sig.name} ({sig_diag})"
            assert sig_err == "", f"unexpected stderr on {sig.name} ({sig_diag})"
            assert env_sig.config_file.is_file(), f"config not restored on {sig.name} ({sig_diag})"
            assert env_sig.config_file.read_text(encoding="utf-8") == orig_sig_text, (
                f"config content mismatch after {sig.name} ({sig_diag})"
            )
            leftovers = [
                p for p in env_sig.config_file.parent.iterdir() if ".accept-fault." in p.name
            ]
            assert leftovers == [], (
                f"leftover aside file after {sig.name}: {leftovers} ({sig_diag})"
            )

        # 3. Running as root delegates rename_file (never unlink_file) to data-root owner.
        spec = importlib.util.spec_from_file_location("silvasonic_accept_o7", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        env_root = _FakeStationEnv(tmp_path / "root-owner")
        target = accept_mod._load_targets(env_root.data_root, None)[0]
        seen_ops: list[str] = []
        orig_fs_op = accept_mod._data_root_fs_op

        def _spy_fs_op(data_root_dir: Path, op: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            seen_ops.append(str(op.get("op")))
            return orig_fs_op(data_root_dir, op, **kwargs)

        _forbid_root_writes_below(monkeypatch, env_root.data_root)
        monkeypatch.setattr(accept_mod, "_data_root_fs_op", _spy_fs_op)
        monkeypatch.setenv("PATH", f"{env_root.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        res = accept_mod._run_fault_config_remove(
            env_root.root / "run" / "silvasonic", target, timeout_s=0.1
        )
        assert res["name"] == "fault_config_remove"
        assert target.config_path.is_file()
        assert seen_ops == ["rename_file", "rename_file"], seen_ops

    @pytest.mark.parametrize(
        "extra_args",
        [
            ["--window-start", "2026-12-10T12:00:00Z"],
            ["--window-end", "2026-12-10T12:00:10Z"],
            ["--window-start", "2026-12-10T12:00:10Z", "--window-end", "2026-12-10T12:00:10Z"],
            ["--window-start", "2026-12-10T12:00:20Z", "--window-end", "2026-12-10T12:00:10Z"],
            ["--window-start", "not-a-timestamp", "--window-end", "2026-12-10T12:00:10Z"],
            ["--window-start", "2026-12-10T12:00:00Z", "--window-end", "not-a-timestamp"],
        ],
    )
    def test_f6_window_bounds_validated_as_cli_usage_error_before_any_check(
        self, tmp_path: Path, extra_args: list[str]
    ) -> None:
        """F-6: Partial, inverted, equal, or unparseable window bounds exit 2 before any check."""
        started = time.monotonic()
        proc = subprocess.run(
            [
                sys.executable,
                str(_ACCEPT_SCRIPT),
                "--root",
                str(tmp_path / "missing-root"),
                "--window",
                "60",
                *extra_args,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        elapsed = time.monotonic() - started
        assert_accept_exit(_parse_accept_result(proc.returncode, proc.stdout, proc.stderr), 2)
        assert elapsed < 3.0
        assert "--window-start" in proc.stderr or "--window-end" in proc.stderr, proc.stderr

    def test_r2a_unjournaled_files_outside_window_pass_while_inside_window_fails(
        self, tmp_path: Path
    ) -> None:
        """R2a round-4: verify exit 0 + unjournaled_files passes; window files must be journaled."""
        # 1. Pre-existing legacy .wav files outside the acceptance window + verify reporting
        #    unjournaled_files > 0 with exit 0 -> acceptance passes.
        env1 = _FakeStationEnv(tmp_path / "outside", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e1 = _write_segment(env1.workspace, start=t0, duration_s=10, seq=0, processed_enabled=False)
        # Plant legacy Python Recorder .wav files from before the acceptance window.
        (
            env1.workspace / "data" / "raw" / "2026-12-10T11-00-00Z_10s_legacy00_00000000.wav"
        ).write_bytes(b"RIFFlegacy")
        (
            env1.workspace / "data" / "raw" / "2026-12-10T11-00-10Z_10s_legacy00_00000001.wav"
        ).write_bytes(b"RIFFlegacy2")
        _init_recordings_db(
            env1.db_path, [f"{env1.workspace_name}/data/raw/{e1['files']['raw']['name']}"]
        )
        # Fake binary `verify` reports unjournaled_files=2 and exits 0 (R2a contract).
        bin_path = env1.release_dir / "bin" / "silvasonic-recorder"
        bin_path.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "print(json.dumps({'ok': True, 'checked': 1, 'unjournaled_files': 2}))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        bin_path.chmod(0o755)

        res1 = env1.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res1, 0)
        out1 = res1.json
        assert out1["ok"] is True
        checks1 = _check_map(out1)
        assert checks1["recorder_verify"]["ok"] is True
        assert (
            checks1["recorder_verify"]["instances"][env1.instance_id]["output"]["unjournaled_files"]
            == 2
        )
        assert checks1["window_segments_and_journal"]["ok"] is True

        # 2. Unjournaled file INSIDE the acceptance window still fails window_segments_and_journal.
        (
            env1.workspace / "data" / "raw" / "2026-12-10T12-00-05Z_10s_deadbeef_00000099.flac"
        ).write_bytes(b"fLaCunjournaled-in-window")
        res2 = env1.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res2, 1)
        out2 = res2.json
        assert out2["ok"] is False
        checks2 = _check_map(out2)
        assert checks2["recorder_verify"]["ok"] is True
        assert checks2["window_segments_and_journal"]["ok"] is False
        assert any(
            "2026-12-10T12-00-05Z_10s_deadbeef_00000099.flac" in msg
            for msg in checks2["window_segments_and_journal"]["issues"]
        ), checks2["window_segments_and_journal"]["issues"]

    def test_f1_segment_journal_contract_processed_null_unknown_nested_and_min_size(
        self, tmp_path: Path
    ) -> None:
        """Review F-1: accept processed=null & unknown files.*, reject size_bytes=0 or no raw."""
        # 1. Raw-only mic with explicit "processed": null in journal passes end-to-end.
        env1 = _FakeStationEnv(tmp_path / "processed-null", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e1 = _write_segment(
            env1.workspace,
            start=t0,
            duration_s=10,
            seq=0,
            processed_enabled=False,
            write_journal=False,
        )
        e1["files"]["processed"] = None
        jfile1 = env1.workspace / "journal" / "segments-2026-12-10.jsonl"
        jfile1.write_text(json.dumps(e1, separators=(",", ":")) + "\n", encoding="utf-8")
        _init_recordings_db(
            env1.db_path, [f"{env1.workspace_name}/data/raw/{e1['files']['raw']['name']}"]
        )
        res1 = env1.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res1, 0)
        out1 = res1.json
        assert out1["ok"] is True
        assert _check_map(out1)["window_segments_and_journal"]["ok"] is True

        # 2. Every official contracts/segment-journal/examples/valid_*.json loads with 0 errors.
        spec = importlib.util.spec_from_file_location("silvasonic_accept_f1", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        examples_dir = _ROOT / "contracts" / "segment-journal" / "examples"
        valid_examples = sorted(examples_dir.glob("valid_*.json"))
        assert valid_examples, f"no valid_*.json fixtures in {examples_dir}"
        for ex_path in valid_examples:
            ws = tmp_path / f"ex-{ex_path.stem}"
            (ws / "journal").mkdir(parents=True)
            doc = json.loads(ex_path.read_text(encoding="utf-8"))
            (ws / "journal" / "segments-2027-01-01.jsonl").write_text(
                json.dumps(doc, separators=(",", ":")) + "\n", encoding="utf-8"
            )
            entries, errors = accept_mod._load_journal_entries(ws)
            assert errors == [], f"{ex_path.name} produced errors: {errors}"
            assert len(entries) == 1, f"{ex_path.name} dropped valid entry"

        # 3. size_bytes == 0 and missing files.raw both fail Check 2 naming the offending field.
        for bad_case, expected_field in (
            ("size_bytes_zero", "size_bytes"),
            ("missing_raw", "files.raw"),
        ):
            env_b = _FakeStationEnv(tmp_path / bad_case, processed_enabled=False)
            eb = _write_segment(
                env_b.workspace,
                start=t0,
                duration_s=10,
                seq=0,
                processed_enabled=False,
                write_journal=False,
            )
            _init_recordings_db(
                env_b.db_path, [f"{env_b.workspace_name}/data/raw/{eb['files']['raw']['name']}"]
            )
            if bad_case == "size_bytes_zero":
                eb["files"]["raw"]["size_bytes"] = 0
            else:
                raw_copy = eb["files"].pop("raw")
                eb["files"]["processed"] = raw_copy
            (env_b.workspace / "journal" / "segments-2026-12-10.jsonl").write_text(
                json.dumps(eb, separators=(",", ":")) + "\n", encoding="utf-8"
            )
            resb = env_b.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                ]
            )
            assert_accept_exit(resb, 1)
            outb = resb.json
            assert "error_type" not in outb, outb
            win_b = _check_map(outb)["window_segments_and_journal"]
            assert win_b["ok"] is False
            joined = "\n".join(win_b["issues"])
            assert expected_field in joined, joined

    @pytest.mark.timeout(120)
    def test_review_f6_fault_config_change_restores_original_config_on_signal(
        self, tmp_path: Path
    ) -> None:
        """Review F-6: --fault config-change restores the original config on SIGTERM/SIGHUP."""
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            env_sig = _FakeStationEnv(tmp_path / f"cfg-change-{sig.name}", processed_enabled=False)
            es = _write_segment(
                env_sig.workspace, start=t0, duration_s=10, seq=0, processed_enabled=False
            )
            _init_recordings_db(
                env_sig.db_path,
                [f"{env_sig.workspace_name}/data/raw/{es['files']['raw']['name']}"],
            )
            orig_sig_text = env_sig.config_file.read_text(encoding="utf-8")
            ready_marker = tmp_path / f"cfg-change-{sig.name}" / "mutation-ready.marker"
            release_marker = tmp_path / f"cfg-change-{sig.name}" / "mutation-go.marker"
            proc_sig = _spawn_accept_with_mutation_hook(
                env_sig,
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "config-change",
                    "--fault-timeout",
                    "20",
                ],
                hook_op="write_file",
                ready_marker=ready_marker,
                release_marker=release_marker,
            )
            sig_out = ""
            sig_err = ""
            try:
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline and not ready_marker.exists():
                    time.sleep(0.01)
                assert ready_marker.exists(), "mutation hook did not fire for config-change"
                cur_doc = json.loads(env_sig.config_file.read_text(encoding="utf-8"))
                assert cur_doc.get("revision") == 2, (
                    f"config revision was not bumped to 2 during fault: {cur_doc}"
                )
                proc_sig.send_signal(sig)
                _release_rendezvous(release_marker)
                sig_out, sig_err = proc_sig.communicate(timeout=30)
            finally:
                if proc_sig.poll() is None:
                    proc_sig.kill()
                    proc_sig.wait(timeout=5)
            assert proc_sig.returncode is not None
            assert_accept_exit(
                _parse_accept_result(proc_sig.returncode, sig_out, sig_err), nonzero=True
            )
            sig_diag = f"rc={proc_sig.returncode} stdout={sig_out!r} stderr={sig_err!r}"
            assert proc_sig.returncode == 128 + int(sig), f"wrong rc on {sig.name} ({sig_diag})"
            assert sig_err == "", f"unexpected stderr on {sig.name} ({sig_diag})"
            assert env_sig.config_file.read_text(encoding="utf-8") == orig_sig_text, (
                f"config not restored byte-for-byte after {sig.name} ({sig_diag})"
            )

    def test_r6_f6_accept_hardening_sqlite_isolated_safe_name_sha_case_and_soak_fault(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review-6 F-6: -I on SQLite helper, safe journal names, hex case, --soak/--fault mutex."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_r6f6", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        # 1. query_sqlite_ro invokes Python with -I when delegating to db_user.
        env1 = _FakeStationEnv(tmp_path / "iso-sqlite", processed_enabled=False)
        _init_recordings_db(env1.db_path, [])
        captured_cmds: list[list[str]] = []

        def _spy_runner(
            _uid: int, _user: str, cmd: list[str], stdin_data: str
        ) -> subprocess.CompletedProcess[str]:
            captured_cmds.append(list(cmd))
            return subprocess.run(
                cmd, input=stdin_data, capture_output=True, text=True, check=False
            )

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            accept_mod.query_sqlite_ro(env1.db_path, [{"sql": "SELECT 1"}], runner=_spy_runner)
        assert captured_cmds and "-I" in captured_cmds[0], captured_cmds

        # 2. Journal filenames containing '/' or '..' are rejected in _load_journal_entries.
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        for bad_name in ("../outside.flac", "sub/seg.flac", ".."):
            env_bad = _FakeStationEnv(
                tmp_path / f"bad-{bad_name.replace('/', '_').replace('.', 'd')}",
                processed_enabled=False,
            )
            eb = _write_segment(
                env_bad.workspace,
                start=t0,
                duration_s=10,
                seq=0,
                processed_enabled=False,
                write_journal=False,
            )
            eb["files"]["raw"]["name"] = bad_name
            (env_bad.workspace / "journal" / "segments-2026-12-10.jsonl").write_text(
                json.dumps(eb, separators=(",", ":")) + "\n", encoding="utf-8"
            )
            entries, errors = accept_mod._load_journal_entries(env_bad.workspace)
            assert entries == [], f"unsafe filename {bad_name!r} was accepted"
            assert any("files.raw.name" in err for err in errors), errors

        # 3. _evaluate_window_for_target matches sha256 case-insensitively like _entry_files_verify.
        env_sha = _FakeStationEnv(tmp_path / "upper-sha", processed_enabled=False)
        e_sha = _write_segment(
            env_sha.workspace,
            start=t0,
            duration_s=10,
            seq=0,
            processed_enabled=False,
            write_journal=False,
        )
        e_sha["files"]["raw"]["sha256"] = e_sha["files"]["raw"]["sha256"].upper()
        (env_sha.workspace / "journal" / "segments-2026-12-10.jsonl").write_text(
            json.dumps(e_sha, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        _init_recordings_db(
            env_sha.db_path,
            [f"{env_sha.workspace_name}/data/raw/{e_sha['files']['raw']['name']}"],
        )
        res_sha = env_sha.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res_sha, 0)
        assert _check_map(res_sha.json)["window_segments_and_journal"]["ok"] is True

        # 4. --soak combined with --fault or --fault-usb-unbind exits 2 (CLI usage error).
        for bad_cli in (
            ["--soak", "1", "--fault", "sigkill"],
            ["--soak", "1", "--fault-usb-unbind", "1-2"],
        ):
            proc = subprocess.run(
                [sys.executable, str(_ACCEPT_SCRIPT), "--root", str(tmp_path / "none"), *bad_cli],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert_accept_exit(_parse_accept_result(proc.returncode, proc.stdout, proc.stderr), 2)
            assert "--soak" in proc.stderr, proc.stderr

    def test_fake_station_env_proc_exe_does_not_collide_with_real_pids(
        self, tmp_path: Path
    ) -> None:
        """Fixture default PID is above Linux PID_MAX_LIMIT and set_proc_exe replaces links."""
        env = _FakeStationEnv(tmp_path)

        # Registering the fixture's historical default PID (4242) via the same code path
        # used by SIGKILL victim tests must not fail with FileExistsError.
        expected_binary = env.release_dir / "bin" / "silvasonic-recorder"
        link_4242 = env.set_proc_exe(4242)
        assert Path(os.readlink(link_4242)) == expected_binary

        # The fixture's default PID must be strictly above Linux's kernel PID_MAX_LIMIT.
        assert env.pid == _FAKE_DEFAULT_PID
        assert env.pid > 4_194_304

        # Replacing an existing live symlink, then replacing a dangling symlink, must succeed.
        dangling_target = Path("/usr/local/bin/other-recorder")
        env.set_proc_exe(4242, dangling_target)
        assert Path(os.readlink(link_4242)) == dangling_target
        env.set_proc_exe(4242, expected_binary)
        assert Path(os.readlink(link_4242)) == expected_binary

        # Replacing the fixture's own default PID symlink must also succeed.
        default_link = env.set_proc_exe(env.pid, expected_binary)
        assert Path(os.readlink(default_link)) == expected_binary

        # accept_recorder.py must accept the large fake default PID in unit_and_status.
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 0)
        unit_chk = _check_map(res.json)["unit_and_status"]
        assert unit_chk["ok"] is True
        assert unit_chk["instances"][env.instance_id]["main_pid"] == env.pid


@pytest.mark.unit
class TestR2cReviewFixes:
    """Regression tests for R2c review findings on accept_recorder.py."""

    def test_f1_root_only_writable_walks_every_ancestor_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 1: _verify_root_only_writable refuses a 0700 root dir under a user parent."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("silvasonic_accept_f1", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        grandparent = tmp_path / "user-parent"
        stage_dir = grandparent / "root-0700"
        stage_dir.mkdir(parents=True)
        staged_file = stage_dir / "accept_recorder.py"
        staged_file.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

        real_stat = os.stat
        real_lstat = os.lstat

        def _make_stat(orig: Any, overrides: dict[str, tuple[int, int]]) -> Any:
            def _inner(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                res = orig(p, *args, **kwargs)
                if not isinstance(p, int):
                    key = os.path.normpath(os.fspath(p))
                    if key in overrides:
                        uid, mode = overrides[key]
                        lst = list(res)
                        lst[stat.ST_UID] = uid
                        lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                        return os.stat_result(lst)
                return res

            return _inner

        ov: dict[str, tuple[int, int]] = {}
        for candidate in (staged_file.absolute(), staged_file.resolve()):
            ov[os.path.normpath(str(candidate))] = (0, 0o644)
            for anc in candidate.parents:
                ov[os.path.normpath(str(anc))] = (0, 0o755)
        ov[os.path.normpath(str(stage_dir.resolve()))] = (0, 0o700)
        ov[os.path.normpath(str(stage_dir.absolute()))] = (0, 0o700)
        ov[os.path.normpath(str(grandparent.resolve()))] = (1000, 0o755)
        ov[os.path.normpath(str(grandparent.absolute()))] = (1000, 0o755)

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod.os, "stat", _make_stat(real_stat, ov))
            mp.setattr(accept_mod.os, "lstat", _make_stat(real_lstat, ov))
            with pytest.raises(RuntimeError, match="writable by non-root"):
                accept_mod._verify_root_only_writable(staged_file, label="accept_recorder.py")

    @pytest.mark.parametrize("case", ["symlink_file", "symlink_dir", "oversized", "fifo"])
    def test_f2_read_and_validate_status_enforces_service_status_contract_limits(
        self, tmp_path: Path, case: str
    ) -> None:
        """Finding 2: read_and_validate_status rejects symlinks, >64 KiB files, and FIFOs."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("silvasonic_accept_f2", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        valid_doc = {
            "contract_version": 1,
            "instance_id": "0869-0389-00000001",
            "service": "recorder",
            "version": "0.13.0+11111111",
            "timestamp": time.time(),
            "interval_s": 10.0,
            "recorder": {"state": "recording", "start_count": 1},
        }
        runtime = tmp_path / "run" / "silvasonic"
        inst_dir = runtime / "0869-0389-00000001"
        status_path = inst_dir / "status.json"

        if case == "symlink_file":
            inst_dir.mkdir(parents=True)
            outside = tmp_path / "forged.json"
            outside.write_text(json.dumps(valid_doc), encoding="utf-8")
            status_path.symlink_to(outside)
        elif case == "symlink_dir":
            runtime.mkdir(parents=True)
            outside_dir = tmp_path / "forged-dir"
            outside_dir.mkdir()
            (outside_dir / "status.json").write_text(json.dumps(valid_doc), encoding="utf-8")
            inst_dir.symlink_to(outside_dir)
        elif case == "oversized":
            inst_dir.mkdir(parents=True)
            payload = dict(valid_doc)
            payload["pad"] = "a" * (65537 - len(json.dumps(valid_doc)))
            raw = json.dumps(payload).encode("utf-8")
            assert len(raw) > 65536
            status_path.write_bytes(raw)
        else:
            inst_dir.mkdir(parents=True)
            os.mkfifo(status_path)

        doc, age_s, err = accept_mod.read_and_validate_status(
            status_path, expected_instance_id="0869-0389-00000001"
        )
        assert doc is None, f"case={case} unexpectedly accepted doc"
        assert age_s is None
        assert err is not None
        if case == "fifo":
            assert err == "status_not_regular_file"

    def test_f4_root_without_config_refuses_symlinks_traversal_and_verify_as_root(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Finding 4: root no-config refuses symlinks, bad names, and delegates verify."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("silvasonic_accept_f4", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        real_stat = os.stat
        real_lstat = os.lstat

        def _make_stat(orig: Any, overrides: dict[str, tuple[int, int]]) -> Any:
            def _inner(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                res = orig(p, *args, **kwargs)
                if not isinstance(p, int):
                    key = os.path.normpath(os.fspath(p))
                    if key in overrides:
                        uid, mode = overrides[key]
                        lst = list(res)
                        lst[stat.ST_UID] = uid
                        lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                        return os.stat_result(lst)
                return res

            return _inner

        script_ov: dict[str, tuple[int, int]] = {}
        assert accept_mod.__file__ is not None
        for candidate in (
            Path(accept_mod.__file__).absolute(),
            Path(accept_mod.__file__).resolve(),
        ):
            script_ov[os.path.normpath(str(candidate))] = (0, 0o644)
            for anc in candidate.parents:
                script_ov[os.path.normpath(str(anc))] = (0, 0o755)

        # (a1) Root mode without --config refuses a symlinked .json in config/recorder/.
        env_sym = _FakeStationEnv(tmp_path / "sym-file", processed_enabled=False)
        outside = tmp_path / "outside-secret.json"
        outside.write_text(env_sym.config_file.read_text(encoding="utf-8"), encoding="utf-8")
        env_sym.config_file.unlink()
        env_sym.config_file.symlink_to(outside)

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod.os, "stat", _make_stat(real_stat, script_ov))
            mp.setattr(accept_mod.os, "lstat", _make_stat(real_lstat, script_ov))
            code_a1 = accept_mod.main(["--root", str(env_sym.root), "--window", "0"])
        cap_a1 = capsys.readouterr()
        res_a1 = _parse_accept_result(code_a1, cap_a1.out, cap_a1.err)
        assert_accept_exit(res_a1, 1)
        out_a1 = res_a1.json
        assert "symlink" in out_a1["error"].lower(), out_a1

        # (a2) Root mode without --config refuses a symlinked config/recorder directory.
        env_symdir = _FakeStationEnv(tmp_path / "sym-dir", processed_enabled=False)
        real_cfg_dir = tmp_path / "real-cfg-dir"
        real_cfg_dir.mkdir()
        (real_cfg_dir / env_symdir.config_file.name).write_text(
            env_symdir.config_file.read_text(encoding="utf-8"), encoding="utf-8"
        )
        env_symdir.config_file.unlink()
        (env_symdir.data_root / "config" / "recorder").rmdir()
        (env_symdir.data_root / "config" / "recorder").symlink_to(real_cfg_dir)

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod.os, "stat", _make_stat(real_stat, script_ov))
            mp.setattr(accept_mod.os, "lstat", _make_stat(real_lstat, script_ov))
            code_a2 = accept_mod.main(["--root", str(env_symdir.root), "--window", "0"])
        cap_a2 = capsys.readouterr()
        res_a2 = _parse_accept_result(code_a2, cap_a2.out, cap_a2.err)
        assert_accept_exit(res_a2, 1)
        out_a2 = res_a2.json
        assert "symlink" in out_a2["error"].lower(), out_a2

        # (b) _load_targets rejects traversal / separators in workspace_name and instance_id.
        for idx, (field, bad_val) in enumerate(
            (
                ("workspace_name", "../../escaped"),
                ("workspace_name", "nested/ws"),
                ("workspace_name", r"nested\ws"),
                ("instance_id", "../escape"),
                ("instance_id", "a/b"),
            )
        ):
            env_bad = _FakeStationEnv(
                tmp_path / f"bad-{idx}-{field}",
                processed_enabled=False,
            )
            doc = json.loads(env_bad.config_file.read_text(encoding="utf-8"))
            doc[field] = bad_val
            env_bad.config_file.write_text(json.dumps(doc), encoding="utf-8")
            with pytest.raises(ValueError, match=field):
                accept_mod._load_targets(env_bad.data_root, None)

        # (c) Under geteuid()==0, _check_recorder_verify delegates via runuser -u <owner>.
        env_v = _FakeStationEnv(tmp_path / "verify-root", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env_v.workspace, start=t0, seq=0, processed_enabled=False)
        seg_path = env_v.workspace / "data" / "raw" / entry["files"]["raw"]["name"]
        targets = accept_mod._load_targets(env_v.data_root, None)

        runuser_log = tmp_path / "verify-runuser.log"
        fake_runuser = env_v.bin_dir / "runuser"
        fake_runuser.write_text(
            f"#!{sys.executable}\n"
            "import json, subprocess, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            f"with Path({str(runuser_log)!r}).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "sep = args.index('--')\n"
            "proc = subprocess.run(args[sep + 1:], check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        fake_runuser.chmod(0o755)
        expected_user = pwd.getpwuid(env_v.data_root.stat().st_uid).pw_name

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setenv("PATH", f"{env_v.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            res = accept_mod._check_recorder_verify(
                env_v.release_dir, targets, {targets[0].instance_id: [seg_path]}
            )
        assert res["ok"] is True, res
        assert runuser_log.is_file(), "expected runuser to be invoked for recorder verify as root"
        logged = [json.loads(line) for line in runuser_log.read_text(encoding="utf-8").splitlines()]
        assert any(
            args[:3] == ["-u", expected_user, "--"] and "verify" in args for args in logged
        ), logged

    @pytest.mark.parametrize(
        ("prop_name", "raw_value"),
        [
            ("MemoryCurrent", "[not set]"),
            ("MemoryCurrent", ""),
            ("MemoryHigh", "infinity"),
            ("MemoryHigh", ""),
        ],
    )
    def test_f5_stability_and_memory_fails_when_memory_props_unavailable(
        self, tmp_path: Path, prop_name: str, raw_value: str
    ) -> None:
        """Finding 5: Check 4 fails when MemoryCurrent or MemoryHigh is unset/infinity."""
        env = _FakeStationEnv(tmp_path, processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        env.sys_state[env.unit][prop_name] = raw_value
        env._save_sys_state()

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is False, stab
        assert any(prop_name in issue for issue in stab["issues"]), stab

    def test_rc1_f5_root_verify_timeout_is_caught_and_preserves_other_checks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Review F5a: verify as root has no 15 s cap and catches TimeoutExpired cleanly."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_f5a", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        env = _FakeStationEnv(tmp_path / "timeout-root", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        # Provide a fake runuser so PATH resolution succeeds for both SQLite and verify.
        fake_runuser = env.bin_dir / "runuser"
        fake_runuser.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "sep = sys.argv.index('--')\n"
            "proc = subprocess.run(sys.argv[sep + 1:], check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        fake_runuser.chmod(0o755)

        real_run = subprocess.run

        def _timeout_on_verify(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and "verify" in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 15.0))
            return real_run(cmd, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod, "_verify_root_only_writable", lambda *_a, **_kw: None)
            mp.setattr(accept_mod.subprocess, "run", _timeout_on_verify)
            mp.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            code = accept_mod.main(
                [
                    "--root",
                    str(env.root),
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                ]
            )
        captured = capsys.readouterr()
        res = _parse_accept_result(code, captured.out, captured.err)
        assert_accept_exit(res, 1)
        out = res.json
        checks = _check_map(out)
        assert set(checks) == {
            "unit_and_status",
            "window_segments_and_journal",
            "recorder_verify",
            "stability_and_memory",
            "indexed",
        }, out
        assert checks["unit_and_status"]["ok"] is True, out
        assert checks["indexed"]["ok"] is True, out
        assert checks["recorder_verify"]["ok"] is False, out
        assert any("timed out" in issue.lower() for issue in checks["recorder_verify"]["issues"]), (
            checks["recorder_verify"]
        )
        # verify must not inherit SQLite's 15 s timeout cap.
        verify_timeout = getattr(accept_mod, "VERIFY_TIMEOUT_S", 15.0)
        assert verify_timeout is None or verify_timeout > 15.0

    def test_rc1_f5_root_verify_stages_readable_config_for_0700_staged_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review F5b: root verify stages a readable copy when --config sits in a 0700 dir."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_f5b", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        env = _FakeStationEnv(tmp_path / "staged-cfg", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        seg_path = env.workspace / "data" / "raw" / entry["files"]["raw"]["name"]

        staged_dir = tmp_path / "root-only-0700"
        staged_dir.mkdir(mode=0o700)
        staged_dir.chmod(0o700)
        staged_cfg = staged_dir / env.config_file.name
        staged_cfg.write_text(env.config_file.read_text(encoding="utf-8"), encoding="utf-8")
        staged_cfg.chmod(0o644)

        targets = accept_mod._load_targets(env.data_root, [staged_cfg])

        observed_cfg_path: list[Path] = []
        observed_cfg_text: list[str] = []
        chown_calls: list[tuple[Path, int, int]] = []
        chmod_calls: list[tuple[Path, int]] = []
        real_chmod = os.chmod

        def _fake_chown(path: Any, uid: int, gid: int) -> None:
            chown_calls.append((Path(path), uid, gid))

        def _spy_chmod(path: Any, mode: int) -> None:
            chmod_calls.append((Path(path), mode))
            real_chmod(path, mode)

        fake_runuser = env.bin_dir / "runuser"
        capture_log = tmp_path / "verify-cfg-capture.json"
        fake_runuser.write_text(
            f"#!{sys.executable}\n"
            "import json, subprocess, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "sep = args.index('--')\n"
            "inner = args[sep + 1:]\n"
            "cfg_idx = inner.index('--config') + 1\n"
            "cfg_p = Path(inner[cfg_idx])\n"
            f"Path({str(capture_log)!r}).write_text(json.dumps({{\n"
            "    'config_path': str(cfg_p),\n"
            "    'config_text': cfg_p.read_text(encoding='utf-8'),\n"
            "}), encoding='utf-8')\n"
            "proc = subprocess.run(inner, check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        fake_runuser.chmod(0o755)

        expected_gid = pwd.getpwuid(env.data_root.stat().st_uid).pw_gid
        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod.os, "chown", _fake_chown)
            mp.setattr(accept_mod.os, "chmod", _spy_chmod)
            mp.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            res = accept_mod._check_recorder_verify(
                env.release_dir, targets, {targets[0].instance_id: [seg_path]}
            )

        assert res["ok"] is True, res
        captured = json.loads(capture_log.read_text(encoding="utf-8"))
        observed_cfg_path.append(Path(captured["config_path"]))
        observed_cfg_text.append(captured["config_text"])

        passed_cfg = observed_cfg_path[0]
        assert passed_cfg != staged_cfg, "verify must not be given the unreadable 0700 path"
        assert staged_dir not in passed_cfg.parents
        assert json.loads(observed_cfg_text[0]) == json.loads(
            staged_cfg.read_text(encoding="utf-8")
        )
        assert not passed_cfg.exists(), "temporary staged verify config must be cleaned up"
        assert not passed_cfg.parent.exists(), "temporary staged verify dir must be cleaned up"
        assert any(
            p == passed_cfg and uid == 0 and gid == expected_gid for p, uid, gid in chown_calls
        )
        assert any(
            p == passed_cfg.parent and uid == 0 and gid == expected_gid
            for p, uid, gid in chown_calls
        )
        assert any(p == passed_cfg and (m & 0o777) == 0o440 for p, m in chmod_calls)
        assert any(p == passed_cfg.parent and (m & 0o777) == 0o710 for p, m in chmod_calls)

    def test_rc1_f5_stage_hints_match_readme_release_dir(self) -> None:
        """Review F5c: _STAGE_HINT in install.py and accept_recorder.py matches README."""
        for name, script_path in (
            ("silvasonic_accept_hint", _ACCEPT_SCRIPT),
            ("silvasonic_install_hint", _ACCEPT_SCRIPT.parent / "install.py"),
        ):
            spec = importlib.util.spec_from_file_location(name, script_path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
            assert "/root/silvasonic-release" in mod._STAGE_HINT, script_path
            assert "/root/silvasonic-stage1" not in mod._STAGE_HINT, script_path

    def test_r2_f3_verify_passes_no_timeout_for_root_and_station_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 F3: verify passes timeout=None to subprocess.run for both root and user."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_r2f3", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        env = _FakeStationEnv(tmp_path / "verify-timeout-arg", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        seg_path = env.workspace / "data" / "raw" / entry["files"]["raw"]["name"]
        targets = accept_mod._load_targets(env.data_root, None)

        fake_runuser = env.bin_dir / "runuser"
        fake_runuser.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "sep = sys.argv.index('--')\n"
            "proc = subprocess.run(sys.argv[sep + 1:], check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        fake_runuser.chmod(0o755)

        real_run = subprocess.run

        # 1. Root path (via runuser): subprocess.run must receive timeout=None (not 15s or 300s).
        root_timeouts: list[Any] = []

        def _spy_root_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and "verify" in cmd:
                root_timeouts.append(kwargs.get("timeout"))
            return real_run(cmd, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod.subprocess, "run", _spy_root_run)
            mp.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            res_root = accept_mod._check_recorder_verify(
                env.release_dir, targets, {targets[0].instance_id: [seg_path]}
            )
        assert res_root["ok"] is True, res_root
        assert root_timeouts == [None], f"root verify received timeout={root_timeouts!r}"

        # 2. Station-user path: subprocess.run must also receive timeout=None.
        user_timeouts: list[Any] = []

        def _spy_user_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and "verify" in cmd:
                user_timeouts.append(kwargs.get("timeout"))
            return real_run(cmd, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 1000)
            mp.setattr(accept_mod.subprocess, "run", _spy_user_run)
            res_user = accept_mod._check_recorder_verify(
                env.release_dir, targets, {targets[0].instance_id: [seg_path]}
            )
        assert res_user["ok"] is True, res_user
        assert user_timeouts == [None], f"station-user verify received timeout={user_timeouts!r}"

    def test_r2_f6_verify_refuses_root_owned_data_root_and_read_config_nofollow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 F6: root verify refuses uid-0 data root; _read_config_text uses O_NOFOLLOW."""
        import errno

        spec = importlib.util.spec_from_file_location("silvasonic_accept_r2f6", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        # 1. _check_recorder_verify refuses a data root owned by uid 0 without calling runuser.
        env = _FakeStationEnv(tmp_path / "uid0-root", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        seg_path = env.workspace / "data" / "raw" / entry["files"]["raw"]["name"]
        targets = accept_mod._load_targets(env.data_root, None)

        real_stat = os.stat
        dr_norm = os.path.normpath(str(env.data_root))

        def _stat_uid0(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            res = real_stat(path, *args, **kwargs)
            if not isinstance(path, int) and os.path.normpath(os.fspath(path)) == dr_norm:
                lst = list(res)
                lst[stat.ST_UID] = 0
                return os.stat_result(lst)
            return res

        invoked: list[Any] = []

        def _forbid_run(*args: Any, **kwargs: Any) -> Any:
            invoked.append((args, kwargs))
            raise AssertionError("verify must not spawn subprocess when data root is uid 0")

        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            mp.setattr(accept_mod.os, "stat", _stat_uid0)
            mp.setattr(accept_mod.subprocess, "run", _forbid_run)
            res = accept_mod._check_recorder_verify(
                env.release_dir, targets, {targets[0].instance_id: [seg_path]}
            )
        assert res["ok"] is False, res
        assert any("uid 0" in issue for issue in res["issues"]), res
        assert invoked == []

        # 2. _read_config_text enforces O_NOFOLLOW when running as root.
        cfg_link = tmp_path / "cfg-symlink.json"
        cfg_link.symlink_to(env.config_file)
        with monkeypatch.context() as mp:
            mp.setattr(accept_mod.os, "geteuid", lambda: 0)
            with pytest.raises(RuntimeError) as exc_info:
                accept_mod._read_config_text(cfg_link)
        cause = exc_info.value.__cause__
        assert isinstance(cause, OSError) and cause.errno == errno.ELOOP


@pytest.mark.unit
class TestAcceptExitHelper:
    """Unit tests for the shared ``assert_accept_exit`` failure-formatting helper."""

    def test_passing_exit_codes_do_not_raise(self) -> None:
        ok_res = _parse_accept_result(0, json.dumps({"ok": True, "checks": []}), "")
        fail_res = _parse_accept_result(1, json.dumps({"ok": False, "checks": []}), "")
        sig_res = _parse_accept_result(-15, "", "")

        assert_accept_exit(ok_res, 0)
        assert_accept_exit(fail_res, 1)
        assert_accept_exit(fail_res, nonzero=True)
        assert_accept_exit(sig_res, nonzero=True)

    def test_failure_message_shows_not_ok_checks_and_stderr_and_omits_ok_checks(self) -> None:
        payload = {
            "ok": False,
            "checks": [
                {"name": "unit_and_status", "ok": True, "issues": []},
                {
                    "name": "fault_config_change",
                    "ok": False,
                    "instance_id": "mic-01",
                    "issues": ["config revision 2 not applied within 3.0s"],
                },
                {
                    "name": "fault_config_remove",
                    "ok": False,
                    "instance_id": "mic-01",
                    "finalised": False,
                    "issues": ["recorder did not enter standby(no_config) within 3.0s"],
                },
            ],
        }
        res = _parse_accept_result(1, json.dumps(payload), "warning: fake stderr detail\n")

        with pytest.raises(AssertionError) as exc_info:
            assert_accept_exit(res, 0)

        msg = str(exc_info.value)
        assert "exited with 1 (expected exit code == 0)" in msg
        assert "fault_config_change" in msg
        assert "config revision 2 not applied within 3.0s" in msg
        assert "fault_config_remove" in msg
        assert '"finalised": false' in msg
        assert "recorder did not enter standby(no_config) within 3.0s" in msg
        assert "unit_and_status" not in msg
        assert "warning: fake stderr detail" in msg

    def test_failure_message_formats_soak_rounds_and_top_level_errors(self) -> None:
        soak_payload = {
            "ok": False,
            "rounds": [
                {"round": 1, "ok": True, "checks": [{"name": "unit_and_status", "ok": True}]},
                {
                    "round": 2,
                    "ok": False,
                    "checks": [
                        {
                            "name": "stability_and_memory",
                            "ok": False,
                            "issues": ["start_count changed during window (1 -> 2)"],
                        }
                    ],
                },
            ],
        }
        soak_res = _parse_accept_result(1, json.dumps(soak_payload), "")
        with pytest.raises(AssertionError) as soak_exc:
            assert_accept_exit(soak_res, 0)
        soak_msg = str(soak_exc.value)
        assert "round 2 / stability_and_memory" in soak_msg
        assert "start_count changed during window (1 -> 2)" in soak_msg
        assert "unit_and_status" not in soak_msg
        assert "stderr: <empty>" in soak_msg

        err_payload = {
            "ok": False,
            "error_type": "RuntimeError",
            "error": "boom during preflight",
            "checks": [],
        }
        err_res = _parse_accept_result(1, json.dumps(err_payload), "Traceback: boom\n")
        with pytest.raises(AssertionError) as err_exc:
            assert_accept_exit(err_res, 0)
        err_msg = str(err_exc.value)
        assert "error: RuntimeError: boom during preflight" in err_msg
        assert "checks not ok: (none)" in err_msg
        assert "Traceback: boom" in err_msg

    def test_failure_message_handles_non_json_output_and_nonzero_expectation(self) -> None:
        cli_res = _parse_accept_result(2, "", "accept_recorder.py: error: bad arg\n")
        with pytest.raises(AssertionError) as cli_exc:
            assert_accept_exit(cli_res, 0)
        cli_msg = str(cli_exc.value)
        assert "exited with 2 (expected exit code == 0)" in cli_msg
        assert "stdout: <empty>" in cli_msg
        assert "accept_recorder.py: error: bad arg" in cli_msg

        with pytest.raises(AssertionError) as json_exc:
            _ = cli_res.json
        assert "valid JSON object on stdout" in str(json_exc.value)
        assert "accept_recorder.py: error: bad arg" in str(json_exc.value)

        raw_res = _parse_accept_result(1, "not-json-stdout\n", "raw stderr\n")
        with pytest.raises(AssertionError) as raw_exc:
            assert_accept_exit(raw_res, 0)
        raw_msg = str(raw_exc.value)
        assert "stdout: not-json-stdout" in raw_msg
        assert "stderr: raw stderr" in raw_msg

        ok_res = _parse_accept_result(
            0, json.dumps({"ok": True, "checks": [{"name": "indexed", "ok": True}]}), ""
        )
        with pytest.raises(AssertionError) as nz_exc:
            assert_accept_exit(ok_res, nonzero=True)
        nz_msg = str(nz_exc.value)
        assert "exited with 0 (expected exit code != 0)" in nz_msg
        assert "checks not ok: (none)" in nz_msg
        assert "stderr: <empty>" in nz_msg

    def test_dead_fake_config_faults_report_both_not_ok_checks(self, tmp_path: Path) -> None:
        """Review-1 M1: when no watcher answers, R1 reports both missed config faults cleanly."""
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--fault",
                "config-change",
                "--fault",
                "config-remove",
                "--fault-timeout",
                "0.1",
            ]
        )
        with pytest.raises(AssertionError) as exc_info:
            assert_accept_exit(res, 0)
        msg = str(exc_info.value)
        assert "fault_config_change" in msg
        assert "fault_config_remove" in msg
        assert "stderr:" in msg

    @pytest.mark.parametrize(
        "case", ["pre_window_gap", "restart_during_window", "soak_inter_round"]
    )
    def test_live_window_tests_survive_worker_stall_past_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        """Review-1 L2: live-window and soak worker tests must not race a 2.0 s worker stall."""
        main_thread = threading.current_thread()
        stalled = [False]

        def _stall_once_in_worker() -> None:
            if threading.current_thread() is not main_thread and not stalled[0]:
                stalled[0] = True
                time.sleep(2.0)

        suite = TestNativeAcceptRecorder()
        if case == "pre_window_gap":
            real_write_seg = _write_segment

            def _slow_write_seg(*args: Any, **kwargs: Any) -> dict[str, Any]:
                _stall_once_in_worker()
                return real_write_seg(*args, **kwargs)

            monkeypatch.setattr(sys.modules[__name__], "_write_segment", _slow_write_seg)
            suite.test_live_window_excludes_pre_window_boundary_frames_lost_before(tmp_path)
        elif case == "restart_during_window":
            real_write_status = _FakeStationEnv.write_status

            def _slow_write_status(self_env: _FakeStationEnv, *args: Any, **kwargs: Any) -> None:
                _stall_once_in_worker()
                real_write_status(self_env, *args, **kwargs)

            monkeypatch.setattr(_FakeStationEnv, "write_status", _slow_write_status)
            suite.test_restart_during_window_fails_named_check(tmp_path)
        else:
            real_write_status = _FakeStationEnv.write_status

            def _slow_write_status(self_env: _FakeStationEnv, *args: Any, **kwargs: Any) -> None:
                _stall_once_in_worker()
                real_write_status(self_env, *args, **kwargs)

            monkeypatch.setattr(_FakeStationEnv, "write_status", _slow_write_status)
            suite.test_soak_detects_inter_round_restart_and_subtracts_window_from_interval(
                tmp_path, monkeypatch
            )

        assert stalled[0] is True, "expected the background worker thread to be stalled"

    def test_soak_cadence_does_not_write_to_outer_stdio_or_global_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """T3 regression: soak cadence test must not touch outer stdio (EDQUOT) or global TMPDIR."""

        class _EdquotStream:
            def write(self, _text: str) -> int:
                raise OSError(errno.EDQUOT, "Disk quota exceeded")

            def flush(self) -> None:
                return None

        forbidden_tmp = tmp_path / "forbidden-global-tmp"
        forbidden_tmp.mkdir()
        case_dir = tmp_path / "case"
        case_dir.mkdir()

        monkeypatch.setattr(sys, "stdout", _EdquotStream())
        monkeypatch.setattr(sys, "stderr", _EdquotStream())
        monkeypatch.setenv("TMPDIR", str(forbidden_tmp))
        monkeypatch.setenv("TEMP", str(forbidden_tmp))
        monkeypatch.setenv("TMP", str(forbidden_tmp))
        monkeypatch.setattr(tempfile, "tempdir", str(forbidden_tmp))

        suite = TestNativeAcceptRecorder()
        suite.test_soak_detects_inter_round_restart_and_subtracts_window_from_interval(
            case_dir, monkeypatch
        )

        assert Path(tempfile.gettempdir()).is_relative_to(case_dir), (
            f"tempfile.gettempdir() escaped tmp_path: {tempfile.gettempdir()}"
        )
        assert list(forbidden_tmp.iterdir()) == []

    @pytest.mark.timeout(240)
    def test_signal_restore_tests_use_deterministic_hook_without_sleep(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R9 (L1): f6 and o7 signal via the deterministic post-mutation hook, never a sleep."""
        real_spawn = _spawn_accept_with_mutation_hook
        real_sleep = time.sleep
        hook_ops: list[str] = []
        long_sleeps: list[float] = []

        def _spy_spawn(
            env: _FakeStationEnv,
            argv: list[str],
            *,
            hook_op: str,
            ready_marker: Path,
            release_marker: Path | None = None,
            wait_limit_s: float = 30.0,
            hook_phase: str = "after_mutation",
        ) -> subprocess.Popen[str]:
            hook_ops.append(hook_op)
            return real_spawn(
                env,
                argv,
                hook_op=hook_op,
                ready_marker=ready_marker,
                release_marker=release_marker,
                wait_limit_s=wait_limit_s,
                hook_phase=hook_phase,
            )

        def _spy_sleep(seconds: float) -> None:
            if seconds >= 0.1:
                long_sleeps.append(seconds)
            real_sleep(seconds)

        monkeypatch.setattr(sys.modules[__name__], "_spawn_accept_with_mutation_hook", _spy_spawn)
        monkeypatch.setattr(time, "sleep", _spy_sleep)
        suite = TestNativeAcceptRecorder()
        suite.test_review_f6_fault_config_change_restores_original_config_on_signal(tmp_path / "f6")
        suite.test_o7_fault_config_remove_moves_aside_on_disk_and_restores_on_signal(
            tmp_path / "o7", monkeypatch
        )

        assert hook_ops == [
            "write_file",
            "write_file",
            "rename_file",
            "rename_file",
            "rename_file",
        ], hook_ops
        assert long_sleeps == [], f"unexpected wall-clock settle sleep(s) in f6/o7: {long_sleeps}"

    @pytest.mark.timeout(150)
    def test_l2_torn_status_write_injection_cannot_break_config_fault_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R9 (L2): holding a 30 ms write window never exposes torn status.json or races faults."""
        main_thread = threading.current_thread()
        real_write_bytes = Path.write_bytes
        real_write_text = Path.write_text
        real_write_status = _FakeStationEnv.write_status
        worker_status_writes = 0

        def _slow_write_bytes(self_path: Path, data: bytes) -> int:
            if threading.current_thread() is not main_thread:
                with self_path.open("wb") as fh:
                    time.sleep(0.03)
                    return fh.write(data)
            return real_write_bytes(self_path, data)

        def _slow_write_text(
            self_path: Path,
            data: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            if threading.current_thread() is not main_thread:
                encoded = data.encode(encoding or "utf-8", errors or "strict")
                with self_path.open("wb") as fh:
                    time.sleep(0.03)
                    fh.write(encoded)
                return len(data)
            return real_write_text(
                self_path, data, encoding=encoding, errors=errors, newline=newline
            )

        def _counting_write_status(self_env: _FakeStationEnv, *args: Any, **kwargs: Any) -> None:
            nonlocal worker_status_writes
            if threading.current_thread() is not main_thread:
                worker_status_writes += 1
            real_write_status(self_env, *args, **kwargs)

        monkeypatch.setattr(Path, "write_bytes", _slow_write_bytes)
        monkeypatch.setattr(Path, "write_text", _slow_write_text)
        monkeypatch.setattr(_FakeStationEnv, "write_status", _counting_write_status)

        # 1. Direct concurrent-reader probe: a worker holding write_status open for 30 ms must
        #    never let a reader observe an empty/truncated status.json (fails immediately if
        #    write_status regresses to non-atomic Path.write_text/write_bytes).
        probe_env = _FakeStationEnv(tmp_path / "probe", processed_enabled=False)
        stop_reader = threading.Event()
        torn_reads: list[str] = []
        reads_seen = 0

        def _reader() -> None:
            nonlocal reads_seen
            while not stop_reader.is_set():
                try:
                    raw = probe_env.status_file.read_bytes()
                    json.loads(raw.decode("utf-8"))
                    reads_seen += 1
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    torn_reads.append(f"{type(exc).__name__}: {exc}")

        def _writer() -> None:
            for rev in (2, 3, 4):
                probe_env.write_status(
                    version=probe_env.release_id,
                    state="recording",
                    start_count=1,
                    config_revision=rev,
                )

        reader_thread = threading.Thread(target=_reader)
        writer_thread = threading.Thread(target=_writer)
        reader_thread.start()
        writer_thread.start()
        writer_thread.join(timeout=10.0)
        stop_reader.set()
        reader_thread.join(timeout=10.0)
        assert not writer_thread.is_alive()
        assert reads_seen > 0
        assert torn_reads == [], f"observed torn status.json reads: {torn_reads[:5]}"

        # 2. Full config-change + config-remove test under the same 30 ms write-window injection:
        #    passes cleanly and only rewrites status.json on actual transitions.
        worker_status_writes = 0
        TestNativeAcceptRecorder().test_fault_config_change_and_remove_restore_config(
            tmp_path / "e2e"
        )
        assert 1 <= worker_status_writes <= 6, (
            f"watcher wrote status.json {worker_status_writes} times "
            "(expected transition-only <= 6)"
        )

    @pytest.mark.timeout(90)
    def test_sigkill_gap_test_survives_phase1_stall_past_restart_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review-2 L1: two-phase sigkill gap test must not fail if Phase 1 stalls 2.6 s."""
        main_thread = threading.current_thread()
        stalled = [False]
        real_write_status = _FakeStationEnv.write_status

        def _slow_write_status(self_env: _FakeStationEnv, *args: Any, **kwargs: Any) -> None:
            if threading.current_thread() is not main_thread and not stalled[0]:
                stalled[0] = True
                time.sleep(2.6)
            real_write_status(self_env, *args, **kwargs)

        monkeypatch.setattr(_FakeStationEnv, "write_status", _slow_write_status)
        TestNativeAcceptRecorder().test_fault_sigkill_allows_segment_duration_for_post_restart_gap_line(
            tmp_path
        )
        assert stalled[0] is True, "expected Phase 1 supervisor write_status to be stalled"

    def test_runtime_fault_timeout_budget_guard_catches_variables_loops_and_defaults(
        self, tmp_path: Path
    ) -> None:
        """Review-2 L2: runtime budget tracker sees variable args, loops, and default timeouts."""
        tracker_cls = getattr(sys.modules[__name__], "_FaultTimeoutBudgetTracker", None)
        assert tracker_cls is not None, "runtime _FaultTimeoutBudgetTracker guard is missing"

        env = _FakeStationEnv(tmp_path)
        # 1. Variable-built argv (`fault_arg = "sigkill"`) with short timeout still counts gap_wait.
        fault_arg = "sigkill"
        t_var = tracker_cls(effective_timeout_s=30.0)
        t_var.record_argv(["--root", str(env.root), "--fault", fault_arg, "--fault-timeout", "0.3"])
        with pytest.raises(AssertionError, match=r"30\.0s"):
            t_var.assert_within_budget("var_case")

        # 2. Repeated invocations inside a loop accumulate across iterations (3 * 40s = 120s).
        t_loop = tracker_cls(effective_timeout_s=90.0)
        for _ in range(3):
            t_loop.record_argv(
                ["--root", str(env.root), "--fault", "config-change", "--fault-timeout", "20"]
            )
        with pytest.raises(AssertionError, match=r"120\.0s"):
            t_loop.assert_within_budget("loop_case")

        # 3. Omitted --fault-timeout uses the 5.0 s default (config-change + config-remove = 20 s).
        t_def = tracker_cls(effective_timeout_s=25.0)
        t_def.record_argv(
            ["--root", str(env.root), "--fault", "config-change", "--fault", "config-remove"]
        )
        with pytest.raises(AssertionError, match=r"20\.0s"):
            t_def.assert_within_budget("default_case")

        # 4. Reads custom segment_duration_s (30 s -> gap_wait_s = 40 s) from --root config.
        env.config_data["stream"]["segment_duration_s"] = 30
        env.config_file.write_text(json.dumps(env.config_data, indent=2), encoding="utf-8")
        t_seg = tracker_cls(effective_timeout_s=50.0)
        t_seg.record_argv(["--root", str(env.root), "--fault", "sigkill", "--fault-timeout", "5"])
        with pytest.raises(AssertionError, match=r"45\.0s"):
            t_seg.assert_within_budget("seg_dur_case")

        # 5. Sufficient budget passes cleanly.
        t_ok = tracker_cls(effective_timeout_s=90.0)
        t_ok.record_argv(["--root", str(env.root), "--fault", "sigkill", "--fault-timeout", "5"])
        t_ok.assert_within_budget("ok_case")

        # 6. L4: --fault sigkill without --fault-timeout uses RestartUSec + 10 s (12 s for "2s"),
        #    not the 5 s config-fault default (12 + 30 + 10 = 52 s wait + 10 s headroom = 62 s).
        t_sigkill_def = tracker_cls(effective_timeout_s=55.0)
        sigkill_wait = t_sigkill_def.record_argv(["--root", str(env.root), "--fault", "sigkill"])
        assert sigkill_wait >= 12.0 + 30.0 + 10.0, sigkill_wait
        with pytest.raises(AssertionError, match=r"55\.0s"):
            t_sigkill_def.assert_within_budget("sigkill_default_case")

    @pytest.mark.parametrize(
        ("fault_kind", "expected_op"),
        [
            ("config-remove", "rename_file"),
            ("config-change", "write_file"),
        ],
    )
    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
    def test_r9_signal_right_after_config_mutation_restores_config(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fault_kind: str,
        expected_op: str,
        sig: signal.Signals,
    ) -> None:
        """R9/F1: a real signal delivered right after _data_root_fs_op must still restore."""
        spec = importlib.util.spec_from_file_location("silvasonic_accept_r9_red", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        env = _FakeStationEnv(tmp_path / f"{fault_kind}-{sig.name}", processed_enabled=False)
        target = accept_mod._load_targets(env.data_root, None)[0]
        orig_text = target.config_path.read_text(encoding="utf-8")

        orig_fs_op = accept_mod._data_root_fs_op
        injected = False

        def _interrupt_after_mutation(
            data_root_dir: Path, op: dict[str, Any], **kwargs: Any
        ) -> dict[str, Any]:
            nonlocal injected
            result = orig_fs_op(data_root_dir, op, **kwargs)
            if not injected and op.get("op") == expected_op:
                injected = True
                # Queues the real OS signal while pthread_sigmask(SIG_BLOCK) is active;
                # delivered immediately upon SIG_UNBLOCK to the non-raising _on_signal handler.
                os.kill(os.getpid(), int(sig))
            return result

        monkeypatch.setattr(accept_mod, "_data_root_fs_op", _interrupt_after_mutation)
        monkeypatch.setenv("PATH", f"{env.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        runtime_dir = env.root / "run" / "silvasonic"
        with pytest.raises(SystemExit) as exc_info:
            if fault_kind == "config-remove":
                accept_mod._run_fault_config_remove(runtime_dir, target, timeout_s=5.0)
            else:
                accept_mod._run_fault_config_change(runtime_dir, target, timeout_s=5.0)

        assert injected is True
        assert exc_info.value.code == 128 + int(sig)
        assert target.config_path.is_file(), f"config missing after {sig.name} on {fault_kind}"
        assert target.config_path.read_text(encoding="utf-8") == orig_text, (
            f"config not restored byte-for-byte after {sig.name} on {fault_kind}"
        )
        leftovers = [p for p in target.config_path.parent.iterdir() if ".accept-fault." in p.name]
        assert leftovers == [], f"leftover aside files after {sig.name}: {leftovers}"

    @pytest.mark.timeout(90)
    def test_r10_fault_config_remove_fails_fast_when_controller_rewrites_file(
        self, tmp_path: Path
    ) -> None:
        """R10: config reappearing before standby(no_config) fails fast naming the Controller."""
        env = _FakeStationEnv(tmp_path, processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        original_text = env.config_file.read_text(encoding="utf-8")
        rewritten_doc = json.loads(original_text)
        rewritten_doc["revision"] = int(rewritten_doc["revision"]) + 1
        rewritten_bytes = (json.dumps(rewritten_doc, indent=2) + "\n").encode("utf-8")

        stop_controller = threading.Event()
        rewrote = threading.Event()

        def _fake_controller() -> None:
            while not stop_controller.is_set():
                if not env.config_file.exists():
                    _atomic_write_bytes(env.config_file, rewritten_bytes)
                    rewrote.set()
                    return
                stop_controller.wait(0.01)

        ctl_thread = threading.Thread(target=_fake_controller)
        ctl_thread.start()
        started = time.monotonic()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                    "--fault",
                    "config-remove",
                    "--fault-timeout",
                    "20",
                ]
            )
            elapsed = time.monotonic() - started
        finally:
            stop_controller.set()
            ctl_thread.join(timeout=5.0)

        assert rewrote.is_set(), "fake Controller never observed the removed config"
        assert_accept_exit(res, 1)
        assert elapsed < 10.0, f"expected fast failure, not 20 s timeout (took {elapsed:.2f}s)"
        chk = _check_map(res.json)["fault_config_remove"]
        assert chk["ok"] is False
        assert chk["config_reappeared"] is True
        joined = "\n".join(chk["issues"])
        assert "reappeared" in joined
        assert "Controller" in joined
        assert "stop the Controller" in joined
        assert "within 20.0s" not in joined
        # L3: keep the Controller's newer revision instead of overwriting it with older revision N.
        assert json.loads(env.config_file.read_text(encoding="utf-8")) == rewritten_doc
        leftovers = [p for p in env.config_file.parent.iterdir() if ".accept-fault." in p.name]
        assert leftovers == [], leftovers

    def test_config_remove_no_finalise_test_rejects_failure_without_not_finalised_issue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review-2 L4: no-finalise test must reject failures lacking not-finalised."""
        fake_payload = {
            "ok": False,
            "checks": [
                {
                    "name": "fault_config_remove",
                    "ok": False,
                    "finalised": True,
                    "issues": [
                        "recorder did not enter standby(no_config) within 0.5s after removal"
                    ],
                }
            ],
        }
        fake_res = _parse_accept_result(1, json.dumps(fake_payload), "")
        monkeypatch.setattr(_FakeStationEnv, "run_accept", lambda _self, *_a, **_kw: fake_res)

        with pytest.raises(AssertionError):
            TestNativeAcceptRecorder().test_fault_config_remove_requires_finalised_segment_and_5s_default_timeout(
                tmp_path
            )

    def test_f1_signal_handlers_in_deploy_native_never_raise(self) -> None:
        """F1: no function passed to signal.signal in deploy/native/*.py may contain a raise."""
        native_dir = _ROOT / "deploy" / "native"
        scripts = sorted(native_dir.glob("*.py"))
        assert scripts, f"expected scripts under {native_dir}"

        checked: list[str] = []
        offenders: list[str] = []
        seen_calls: set[int] = set()

        def _walk_scope(
            rel: Path,
            stmts: list[ast.stmt],
            enclosing: dict[str, tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]],
            prefix: str,
        ) -> None:
            local_funcs = dict(enclosing)
            for stmt in stmts:
                if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                    qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                    local_funcs[stmt.name] = (qual, stmt)

            for stmt in stmts:
                if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                    qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                    _walk_scope(rel, stmt.body, local_funcs, qual)
                    continue
                if isinstance(stmt, ast.ClassDef):
                    qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                    _walk_scope(rel, stmt.body, local_funcs, qual)
                    continue
                for child_block in (
                    getattr(stmt, "body", None),
                    getattr(stmt, "orelse", None),
                    getattr(stmt, "finalbody", None),
                ):
                    if isinstance(child_block, list):
                        _walk_scope(rel, child_block, local_funcs, prefix)
                for handler_block in getattr(stmt, "handlers", []):
                    _walk_scope(rel, handler_block.body, local_funcs, prefix)

                for node in ast.walk(stmt):
                    if not isinstance(node, ast.Call) or id(node) in seen_calls:
                        continue
                    func = node.func
                    is_signal_call = (
                        isinstance(func, ast.Attribute)
                        and func.attr == "signal"
                        and isinstance(func.value, ast.Name)
                        and func.value.id == "signal"
                    )
                    if not is_signal_call or len(node.args) < 2:
                        continue
                    seen_calls.add(id(node))
                    handler_arg = node.args[1]
                    if isinstance(handler_arg, ast.Name) and handler_arg.id in local_funcs:
                        qual, fn_node = local_funcs[handler_arg.id]
                        checked.append(f"{rel}:{fn_node.lineno} ({qual})")
                        raises = [n.lineno for n in ast.walk(fn_node) if isinstance(n, ast.Raise)]
                        if raises:
                            offenders.append(
                                f"{rel}:{fn_node.lineno} ({qual}) raises at line(s) {raises}"
                            )

        for script in scripts:
            tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
            _walk_scope(script.relative_to(_ROOT), tree.body, {}, "")

        assert checked, "expected at least one custom signal.signal handler in deploy/native/*.py"
        assert offenders == [], (
            "Signal handlers in deploy/native/*.py must record the signal and return, "
            f"never raise: {offenders}"
        )

    @pytest.mark.timeout(90)
    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
    def test_f1_signal_during_large_journal_wait_loop_restores_without_traceback(
        self, tmp_path: Path, sig: signal.Signals
    ) -> None:
        """F1: signal during config-remove wait loop over many journal entries restores cleanly."""
        env = _FakeStationEnv(tmp_path / f"large-journal-{sig.name}", processed_enabled=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e0 = _write_segment(env.workspace, start=t0, duration_s=10, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{e0['files']['raw']['name']}"]
        )

        # Populate a large prior-day journal (2,000 entries) so the config-remove wait loop
        # iterates many times across the inlined generator expression while waiting.
        prev_day_journal = env.workspace / "journal" / "segments-2026-12-09.jsonl"
        prev_day_journal.parent.mkdir(parents=True, exist_ok=True)
        prev_lines = [
            json.dumps(
                {
                    "v": 1,
                    "segment": f"2026-12-09T00-00-00Z_10s_r1_{idx:05d}",
                    "run_id": "r1",
                    "sequence": idx,
                    "started_at": "2026-12-09T00:00:00Z",
                    "clock_synced": True,
                    "frames_lost_before": 0,
                    "files": {
                        "raw": {
                            "name": f"2026-12-09T00-00-00Z_10s_r1_{idx:05d}.flac",
                            "sample_rate_hz": 384000,
                            "channels": 1,
                            "frames": 3840000,
                            "size_bytes": 16,
                            "sha256": "0" * 64,
                        }
                    },
                },
                separators=(",", ":"),
            )
            + "\n"
            for idx in range(2000)
        ]
        prev_day_journal.write_text("".join(prev_lines), encoding="utf-8")

        orig_text = env.config_file.read_text(encoding="utf-8")
        ready_marker = tmp_path / f"large-journal-{sig.name}" / "wait-loop-ready.marker"
        release_marker = tmp_path / f"large-journal-{sig.name}" / "wait-loop-go.marker"
        proc = _spawn_accept_with_mutation_hook(
            env,
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
                "--fault",
                "config-remove",
                "--fault-timeout",
                "20",
            ],
            hook_op="rename_file",
            ready_marker=ready_marker,
            release_marker=release_marker,
            hook_phase="wait_loop",
        )
        out = ""
        err = ""
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline and not ready_marker.exists():
                time.sleep(0.01)
            assert ready_marker.exists(), "wait-loop hook did not fire for config-remove"
            assert not env.config_file.exists(), "config was not moved aside in wait loop"
            _release_rendezvous(release_marker)
            proc.send_signal(sig)
            out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        diag = f"rc={proc.returncode} stdout={out!r} stderr={err!r}"
        assert proc.returncode == 128 + int(sig), f"unexpected exit code on {sig.name} ({diag})"
        assert err == "", f"unexpected stderr/traceback on {sig.name} ({diag})"
        assert env.config_file.is_file(), f"config not restored on {sig.name} ({diag})"
        assert env.config_file.read_text(encoding="utf-8") == orig_text, (
            f"config content mismatch on {sig.name} ({diag})"
        )
        leftovers = [p for p in env.config_file.parent.iterdir() if ".accept-fault." in p.name]
        assert leftovers == [], f"leftover aside file after {sig.name}: {leftovers} ({diag})"


def _load_accept_module(module_name: str = "silvasonic_accept_r4_unit") -> types.ModuleType:
    """Import ``deploy/native/accept_recorder.py`` as a module for pure-function unit tests."""
    spec = importlib.util.spec_from_file_location(module_name, _ACCEPT_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


_DEFAULT_FAKE_CGROUP = (
    "/silvasonic.slice/silvasonic-capture.slice/silvasonic-recorder@0869-0389-00000000CAFE.service"
)


_FULL_CLEAN_CACHE_STAT = (
    "anon 22544384\n"
    "file 172000000\n"
    "active_file 12000000\n"
    "inactive_file 160000000\n"
    "file_dirty 0\n"
    "file_writeback 0\n"
    "shmem 0\n"
)


def _write_fake_cgroup(
    env: _FakeStationEnv,
    *,
    control_group: str = _DEFAULT_FAKE_CGROUP,
    memory_current_text: str | None = "202000000\n",
    memory_stat_text: str | None = _FULL_CLEAN_CACHE_STAT,
    memory_events_text: str | None = "low 0\nhigh 3427\nmax 0\noom 0\noom_kill 0\n",
) -> Path:
    """Configure ``ControlGroup`` in fake systemctl and write cgroup v2 files under ``env.root``."""
    env.sys_state[env.unit]["ControlGroup"] = control_group
    env._save_sys_state()
    cg_dir = env.root / "sys" / "fs" / "cgroup" / control_group.lstrip("/")
    cg_dir.mkdir(parents=True, exist_ok=True)
    for fname, content in (
        ("memory.current", memory_current_text),
        ("memory.stat", memory_stat_text),
        ("memory.events", memory_events_text),
    ):
        target = cg_dir / fname
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.write_text(content, encoding="utf-8")
    return cg_dir


@pytest.mark.unit
class TestCgroupStabilityAndMemory:
    """R4 tests for cgroup v2 parsing, process-vs-cache memory verdict, and fallback."""

    def test_pure_parse_and_verdict_cache_dominated_passes(self) -> None:
        """Clean-cache-dominated unit pinned at MemoryHigh passes and reports cgroup stats."""
        mod = _load_accept_module()
        sample = mod.parse_cgroup_memory(
            "202000000\n",
            (
                "anon 22544384\n"
                "file 172000000\n"
                "active_file 12000000\n"
                "inactive_file 160000000\n"
                "file_dirty 0\n"
                "file_writeback 0\n"
                "shmem 0\n"
                "kernel 4194304\n"
            ),
            "low 0\nhigh 3427\nmax 0\noom 0\noom_kill 0\n",
        )
        assert sample.memory_current == 202_000_000
        assert sample.anon == 22_544_384
        assert sample.file == 172_000_000
        assert sample.active_file == 12_000_000
        assert sample.inactive_file == 160_000_000
        assert sample.file_dirty == 0
        assert sample.file_writeback == 0
        assert sample.shmem == 0
        assert sample.events_high == 3427
        assert sample.events_oom_kill == 0

        verdict = mod.evaluate_memory_verdict(
            sample=sample,
            cgroup_error=None,
            before_events_high=949,
            before_events_oom_kill=0,
            systemd_mem_current=202_000_000,
            systemd_mem_current_raw="202000000",
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert verdict.issues == ()
        assert verdict.mode == "cgroup"
        assert verdict.fallback_reason is None
        assert verdict.memory_current == 202_000_000
        assert verdict.non_file == 30_000_000
        assert verdict.anon == 22_544_384
        assert verdict.file == 172_000_000
        assert verdict.active_file == 12_000_000
        assert verdict.inactive_file == 160_000_000
        assert verdict.file_dirty == 0
        assert verdict.file_writeback == 0
        assert verdict.shmem == 0
        assert verdict.high_delta == 2478
        assert verdict.oom_kill_delta == 0

    def test_pure_verdict_process_dominated_fails_at_80_percent_boundary(self) -> None:
        """Process-dominated memory fails once non-clean-cache memory reaches 80% of MemoryHigh."""
        mod = _load_accept_module()
        mem_high = 200_000_000  # exact 80% = 160_000_000

        just_below = mod.parse_cgroup_memory(
            "169999999\n",
            (
                "anon 155000000\nfile 10000000\nactive_file 0\n"
                "inactive_file 10000000\nfile_dirty 0\nfile_writeback 0\nshmem 0\n"
            ),
            "high 0\noom_kill 0\n",
        )
        v_ok = mod.evaluate_memory_verdict(
            sample=just_below,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=0,
            systemd_mem_current=169_999_999,
            systemd_mem_current_raw="169999999",
            systemd_mem_high=mem_high,
            systemd_mem_high_raw=str(mem_high),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_ok.issues == ()
        assert v_ok.non_file == 159_999_999

        at_limit = mod.parse_cgroup_memory(
            "170000000\n",
            (
                "anon 155000000\nfile 10000000\nactive_file 0\n"
                "inactive_file 10000000\nfile_dirty 0\nfile_writeback 0\nshmem 0\n"
            ),
            "high 0\noom_kill 0\n",
        )
        v_fail = mod.evaluate_memory_verdict(
            sample=at_limit,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=0,
            systemd_mem_current=170_000_000,
            systemd_mem_current_raw="170000000",
            systemd_mem_high=mem_high,
            systemd_mem_high_raw=str(mem_high),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_fail.mode == "cgroup"
        assert v_fail.non_file == 160_000_000
        assert len(v_fail.issues) == 1
        assert "80%" in v_fail.issues[0]

    def test_pure_verdict_oom_kill_rise_fails_and_unchanged_passes(self) -> None:
        """A rise in cgroup memory.events oom_kill during the window fails; flat count passes."""
        mod = _load_accept_module()
        sample = mod.parse_cgroup_memory(
            "30000000\n",
            (
                "anon 20000000\nfile 5000000\nactive_file 0\n"
                "inactive_file 5000000\nfile_dirty 0\nfile_writeback 0\nshmem 0\n"
            ),
            "high 0\noom_kill 2\n",
        )
        v_flat = mod.evaluate_memory_verdict(
            sample=sample,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=2,
            systemd_mem_current=30_000_000,
            systemd_mem_current_raw="30000000",
            systemd_mem_high=200_000_000,
            systemd_mem_high_raw="200000000",
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_flat.issues == ()
        assert v_flat.oom_kill_delta == 0

        v_rose = mod.evaluate_memory_verdict(
            sample=sample,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=1,
            systemd_mem_current=30_000_000,
            systemd_mem_current_raw="30000000",
            systemd_mem_high=200_000_000,
            systemd_mem_high_raw="200000000",
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_rose.oom_kill_delta == 1
        assert any("oom_kill" in issue for issue in v_rose.issues)

    def test_pure_verdict_unreadable_files_falls_back_to_systemd_rule(self) -> None:
        """Unreadable cgroup files fall back to MemoryCurrent < MemoryHigh with reason."""
        mod = _load_accept_module()
        v_ok = mod.evaluate_memory_verdict(
            sample=None,
            cgroup_error="cannot read cgroup memory files: PermissionError",
            before_events_high=None,
            before_events_oom_kill=None,
            systemd_mem_current=64 * 1024 * 1024,
            systemd_mem_current_raw=str(64 * 1024 * 1024),
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_ok.issues == ()
        assert v_ok.mode == "fallback"
        assert v_ok.fallback_reason is not None
        assert "PermissionError" in v_ok.fallback_reason

        v_fail = mod.evaluate_memory_verdict(
            sample=None,
            cgroup_error="cannot read cgroup memory files: FileNotFoundError",
            before_events_high=None,
            before_events_oom_kill=None,
            systemd_mem_current=200 * 1024 * 1024,
            systemd_mem_current_raw=str(200 * 1024 * 1024),
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_fail.mode == "fallback"
        assert v_fail.fallback_reason is not None
        assert any("MemoryCurrent" in issue for issue in v_fail.issues)

    def test_pure_verdict_missing_keys_required_fall_back_and_optional_tolerate(self) -> None:
        """Missing required cgroup keys fall back; missing optional keys stay in cgroup mode."""
        mod = _load_accept_module()

        # Missing `file` in memory.stat -> fallback naming missing key
        no_file = mod.parse_cgroup_memory(
            "100000000\n",
            "anon 25000000\n",
            "high 5\noom_kill 0\n",
        )
        v_no_file = mod.evaluate_memory_verdict(
            sample=no_file,
            cgroup_error=None,
            before_events_high=1,
            before_events_oom_kill=0,
            systemd_mem_current=100_000_000,
            systemd_mem_current_raw="100000000",
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_no_file.mode == "fallback"
        assert v_no_file.fallback_reason is not None
        assert "file" in v_no_file.fallback_reason
        assert v_no_file.issues == ()

        # Missing `oom_kill` in memory.events -> fallback naming missing key
        no_oom = mod.parse_cgroup_memory(
            "100000000\n",
            "anon 25000000\nfile 70000000\n",
            "high 5\n",
        )
        v_no_oom = mod.evaluate_memory_verdict(
            sample=no_oom,
            cgroup_error=None,
            before_events_high=1,
            before_events_oom_kill=None,
            systemd_mem_current=100_000_000,
            systemd_mem_current_raw="100000000",
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_no_oom.mode == "fallback"
        assert v_no_oom.fallback_reason is not None
        assert "oom_kill" in v_no_oom.fallback_reason

        # Malformed `memory.current` -> fallback naming memory.current
        bad_cur = mod.parse_cgroup_memory(
            "not-a-number\n",
            "anon 25000000\nfile 70000000\n",
            "high 5\noom_kill 0\n",
        )
        v_bad_cur = mod.evaluate_memory_verdict(
            sample=bad_cur,
            cgroup_error=None,
            before_events_high=1,
            before_events_oom_kill=0,
            systemd_mem_current=100_000_000,
            systemd_mem_current_raw="100000000",
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_bad_cur.mode == "fallback"
        assert v_bad_cur.fallback_reason is not None
        assert "memory.current" in v_bad_cur.fallback_reason

        # Missing optional keys (`anon`, `high`) -> stays in cgroup mode
        minimal = mod.parse_cgroup_memory(
            "202000000\n",
            (
                "file 172000000\n"
                "active_file 12000000\n"
                "inactive_file 160000000\n"
                "file_dirty 0\n"
                "file_writeback 0\n"
                "shmem 0\n"
            ),
            "oom_kill 0\n",
        )
        v_min = mod.evaluate_memory_verdict(
            sample=minimal,
            cgroup_error=None,
            before_events_high=None,
            before_events_oom_kill=0,
            systemd_mem_current=202_000_000,
            systemd_mem_current_raw="202000000",
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_min.mode == "cgroup"
        assert v_min.fallback_reason is None
        assert v_min.issues == ()
        assert v_min.non_file == 30_000_000
        assert v_min.anon is None
        assert v_min.high_delta is None

    @pytest.mark.parametrize(
        "dropped_key",
        [
            "file",
            "inactive_file",
            "active_file",
            "file_dirty",
            "file_writeback",
            "shmem",
        ],
    )
    def test_c2_missing_any_required_stat_key_falls_back(self, dropped_key: str) -> None:
        """C2: omitting any of the clean-cache / shmem stat keys triggers fallback."""
        mod = _load_accept_module()
        stat_lines = [
            f"{k} {v}"
            for k, v in (
                ("anon", 22_000_000),
                ("file", 172_000_000),
                ("active_file", 12_000_000),
                ("inactive_file", 160_000_000),
                ("file_dirty", 0),
                ("file_writeback", 0),
                ("shmem", 0),
            )
            if k != dropped_key
        ]
        sample = mod.parse_cgroup_memory(
            "100000000\n",
            "\n".join(stat_lines) + "\n",
            "high 0\noom_kill 0\n",
        )
        verdict = mod.evaluate_memory_verdict(
            sample=sample,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=0,
            systemd_mem_current=100_000_000,
            systemd_mem_current_raw="100000000",
            systemd_mem_high=192 * 1024 * 1024,
            systemd_mem_high_raw=str(192 * 1024 * 1024),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert verdict.mode == "fallback"
        assert verdict.fallback_reason is not None
        assert dropped_key in verdict.fallback_reason

    def test_c2_file_dirty_near_file_and_writeback_fail(self, tmp_path: Path) -> None:
        """C2: dirty or writeback segment pages cannot be dropped and fail at 80% of MemoryHigh."""
        mod = _load_accept_module()
        mem_high = 192 * 1024 * 1024  # 201_326_592; 80% = 161_061_273.6

        # Pure: 150 MB dirty out of 155 MB file -> clean cache = 5 MB, judged = 180 MB >= 80%.
        dirty_sample = mod.parse_cgroup_memory(
            "185000000\n",
            (
                "anon 22000000\nfile 155000000\nactive_file 0\n"
                "inactive_file 155000000\nfile_dirty 150000000\nfile_writeback 0\nshmem 0\n"
            ),
            "high 0\noom_kill 0\n",
        )
        v_dirty = mod.evaluate_memory_verdict(
            sample=dirty_sample,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=0,
            systemd_mem_current=185_000_000,
            systemd_mem_current_raw="185000000",
            systemd_mem_high=mem_high,
            systemd_mem_high_raw=str(mem_high),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_dirty.mode == "cgroup"
        assert v_dirty.non_file == 180_000_000
        assert v_dirty.file_dirty == 150_000_000
        assert any("80%" in issue for issue in v_dirty.issues)

        # Pure: writeback also counts against the budget (dirty 70 MB + writeback 80 MB).
        wb_sample = mod.parse_cgroup_memory(
            "185000000\n",
            (
                "anon 22000000\nfile 155000000\nactive_file 5000000\n"
                "inactive_file 150000000\nfile_dirty 70000000\nfile_writeback 80000000\nshmem 0\n"
            ),
            "high 0\noom_kill 0\n",
        )
        v_wb = mod.evaluate_memory_verdict(
            sample=wb_sample,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=0,
            systemd_mem_current=185_000_000,
            systemd_mem_current_raw="185000000",
            systemd_mem_high=mem_high,
            systemd_mem_high_raw=str(mem_high),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert v_wb.non_file == 180_000_000
        assert v_wb.file_writeback == 80_000_000
        assert any("80%" in issue for issue in v_wb.issues)

        # CLI end-to-end: stalled SD card with 150 MB dirty pages fails Check 4.
        env = _FakeStationEnv(
            tmp_path,
            processed_enabled=False,
            memory_current=185_000_000,
            memory_high=mem_high,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        _write_fake_cgroup(
            env,
            memory_current_text="185000000\n",
            memory_stat_text=(
                "anon 22000000\nfile 155000000\nactive_file 0\n"
                "inactive_file 155000000\nfile_dirty 150000000\nfile_writeback 0\nshmem 0\n"
            ),
            memory_events_text="low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n",
        )
        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is False, stab
        inst = stab["instances"][env.instance_id]
        assert inst["memory_non_file"] == 180_000_000
        assert inst["file_dirty"] == 150_000_000
        assert inst["file_writeback"] == 0
        assert inst["active_file"] == 0
        assert inst["shmem"] == 0

    def test_c2_shmem_dominated_fails(self, tmp_path: Path) -> None:
        """C2: shmem counted in cgroup `file` is not clean file cache and fails at 80%."""
        mod = _load_accept_module()
        mem_high = 192 * 1024 * 1024  # 201_326_592; 80% = 161_061_273.6

        # In cgroup v2 `file` includes `shmem`, while `active_file`/`inactive_file` do not.
        shmem_stat = (
            "anon 22000000\n"
            "file 160000000\n"
            "active_file 0\n"
            "inactive_file 5000000\n"
            "file_dirty 0\n"
            "file_writeback 0\n"
            "shmem 155000000\n"
        )
        sample = mod.parse_cgroup_memory("185000000\n", shmem_stat, "high 0\noom_kill 0\n")
        verdict = mod.evaluate_memory_verdict(
            sample=sample,
            cgroup_error=None,
            before_events_high=0,
            before_events_oom_kill=0,
            systemd_mem_current=185_000_000,
            systemd_mem_current_raw="185000000",
            systemd_mem_high=mem_high,
            systemd_mem_high_raw=str(mem_high),
            systemd_result="success",
            systemd_oom_kills=0,
        )
        assert verdict.mode == "cgroup"
        assert verdict.non_file == 180_000_000
        assert verdict.shmem == 155_000_000
        assert any("80%" in issue for issue in verdict.issues)

        env = _FakeStationEnv(
            tmp_path,
            processed_enabled=False,
            memory_current=185_000_000,
            memory_high=mem_high,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        _write_fake_cgroup(
            env,
            memory_current_text="185000000\n",
            memory_stat_text=shmem_stat,
            memory_events_text="low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n",
        )
        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is False, stab
        inst = stab["instances"][env.instance_id]
        assert inst["memory_non_file"] == 180_000_000
        assert inst["shmem"] == 155_000_000

    def test_accept_cli_cache_dominated_unit_passes_and_reports_cgroup_fields(
        self, tmp_path: Path
    ) -> None:
        """Check 4 passes when MemoryCurrent is pinned by page cache and reports cgroup fields."""
        mem_high = 192 * 1024 * 1024
        env = _FakeStationEnv(
            tmp_path,
            processed_enabled=False,
            memory_current=mem_high + 1_000_000,
            memory_high=mem_high,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        _write_fake_cgroup(
            env,
            memory_current_text=f"{mem_high + 1_000_000}\n",
            memory_stat_text=_FULL_CLEAN_CACHE_STAT,
            memory_events_text="low 0\nhigh 3427\nmax 0\noom 0\noom_kill 0\n",
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 0)
        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is True, stab
        inst = stab["instances"][env.instance_id]
        assert inst["memory_check_mode"] == "cgroup", inst
        assert inst["memory_fallback_reason"] is None, inst
        assert inst["memory_current"] == mem_high + 1_000_000
        assert inst["anon"] == 22_544_384
        assert inst["file"] == 172_000_000
        assert inst["active_file"] == 12_000_000
        assert inst["inactive_file"] == 160_000_000
        assert inst["file_dirty"] == 0
        assert inst["file_writeback"] == 0
        assert inst["shmem"] == 0
        assert inst["memory_events_high_delta"] == 0

    def test_accept_cli_process_dominated_unit_fails_below_memory_high(
        self, tmp_path: Path
    ) -> None:
        """End-to-end Check 4 fails when non-file memory reaches 80% of MemoryHigh."""
        mem_high = 192 * 1024 * 1024  # 201_326_592; 80% = 161_061_273.6
        env = _FakeStationEnv(
            tmp_path,
            processed_enabled=False,
            memory_current=175_000_000,
            memory_high=mem_high,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        _write_fake_cgroup(
            env,
            memory_current_text="175000000\n",
            memory_stat_text=(
                "anon 162000000\nfile 10000000\nactive_file 0\n"
                "inactive_file 10000000\nfile_dirty 0\nfile_writeback 0\nshmem 0\n"
            ),
            memory_events_text="low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n",
        )

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 1)
        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is False, stab
        inst = stab["instances"][env.instance_id]
        assert inst["memory_check_mode"] == "cgroup", inst
        assert inst["memory_non_file"] == 165_000_000
        assert any("80%" in issue for issue in stab["issues"]), stab

    def test_accept_cli_unreadable_cgroup_falls_back_and_explains_detail(
        self, tmp_path: Path
    ) -> None:
        """Check 4 falls back to MemoryCurrent < MemoryHigh when cgroup files are absent."""
        env = _FakeStationEnv(
            tmp_path,
            processed_enabled=False,
            memory_current=64 * 1024 * 1024,
            memory_high=192 * 1024 * 1024,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        # Set ControlGroup to a path whose files do not exist under env.root.
        env.sys_state[env.unit]["ControlGroup"] = "/silvasonic.slice/missing.service"
        env._save_sys_state()

        res = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res, 0)
        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is True, stab
        inst = stab["instances"][env.instance_id]
        assert inst["memory_check_mode"] == "fallback", inst
        assert isinstance(inst["memory_fallback_reason"], str) and inst["memory_fallback_reason"]

    def test_accept_cli_cgroup_high_delta_reported_and_oom_kill_rise_fails_across_window(
        self, tmp_path: Path
    ) -> None:
        """Check 4 tracks memory.events deltas over the window (high reported, oom_kill judged)."""
        env = _FakeStationEnv(
            tmp_path,
            processed_enabled=False,
            memory_current=200_000_000,
            memory_high=192 * 1024 * 1024,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        cg_dir = _write_fake_cgroup(
            env,
            memory_current_text="200000000\n",
            memory_stat_text=(
                "anon 22000000\nfile 170000000\nactive_file 0\n"
                "inactive_file 170000000\nfile_dirty 0\nfile_writeback 0\nshmem 0\n"
            ),
            memory_events_text="low 0\nhigh 100\nmax 0\noom 0\noom_kill 0\n",
        )

        # Deterministically pause Check 4's `systemctl show` (3rd `show` call:
        # 1=pre-window, 2=Check 1 MainPID, 3=Check 4) so pre-window `memory.events`
        # has already been read before we update it for the post-window read.
        updated_marker = tmp_path / "events-updated.marker"
        env.set_systemctl_barrier(
            on_cmd="show",
            after_call=3,
            wait_for=updated_marker,
            timeout_s=15.0,
        )

        def _bump_events() -> None:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if env.sys_log_file.is_file():
                    calls = [
                        json.loads(line)
                        for line in env.sys_log_file.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    if sum(1 for call in calls if call and call[0] == "show") >= 3:
                        _atomic_write_bytes(
                            cg_dir / "memory.events",
                            b"low 0\nhigh 350\nmax 0\noom 1\noom_kill 1\n",
                        )
                        _release_rendezvous(updated_marker)
                        return
                time.sleep(0.01)

        bumper = threading.Thread(target=_bump_events, daemon=True)
        bumper.start()
        try:
            res = env.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                ]
            )
        finally:
            _release_rendezvous(updated_marker)
            bumper.join(timeout=5.0)

        stab = _check_map(res.json)["stability_and_memory"]
        assert stab["ok"] is False, stab
        inst = stab["instances"][env.instance_id]
        assert inst["memory_check_mode"] == "cgroup", inst
        assert inst["memory_events_high_delta"] == 250, inst
        assert inst["memory_events_oom_kill_delta"] == 1, inst
        assert any("oom_kill" in issue for issue in stab["issues"]), stab

    def test_accept_cli_missing_file_key_falls_back_and_high_rise_alone_passes(
        self, tmp_path: Path
    ) -> None:
        """Missing required cgroup key triggers fallback; rising `high` without OOM passes."""
        # Case 1: memory.stat missing `file` key -> falls back to MemoryCurrent < MemoryHigh.
        env1 = _FakeStationEnv(
            tmp_path / "missing-key",
            processed_enabled=False,
            memory_current=64 * 1024 * 1024,
            memory_high=192 * 1024 * 1024,
        )
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        e1 = _write_segment(env1.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env1.db_path, [f"{env1.workspace_name}/data/raw/{e1['files']['raw']['name']}"]
        )
        _write_fake_cgroup(
            env1,
            memory_current_text="67108864\n",
            memory_stat_text="anon 22000000\n",
            memory_events_text="high 10\noom_kill 0\n",
        )
        res1 = env1.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert_accept_exit(res1, 0)
        inst1 = _check_map(res1.json)["stability_and_memory"]["instances"][env1.instance_id]
        assert inst1["memory_check_mode"] == "fallback", inst1
        assert "file" in (inst1["memory_fallback_reason"] or ""), inst1

        # Case 2: high rises by +2500 over window, oom_kill stays 0, cache-dominated -> passes!
        env2 = _FakeStationEnv(
            tmp_path / "high-rise-ok",
            processed_enabled=False,
            memory_current=202_000_000,
            memory_high=192 * 1024 * 1024,
        )
        e2 = _write_segment(env2.workspace, start=t0, seq=0, processed_enabled=False)
        _init_recordings_db(
            env2.db_path, [f"{env2.workspace_name}/data/raw/{e2['files']['raw']['name']}"]
        )
        cg_dir2 = _write_fake_cgroup(
            env2,
            memory_current_text="202000000\n",
            memory_stat_text=_FULL_CLEAN_CACHE_STAT,
            memory_events_text="low 0\nhigh 949\nmax 0\noom 0\noom_kill 0\n",
        )
        updated_marker2 = tmp_path / "high-rise-ok" / "events-updated.marker"
        env2.set_systemctl_barrier(
            on_cmd="show",
            after_call=3,
            wait_for=updated_marker2,
            timeout_s=15.0,
        )

        def _bump_high_only() -> None:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if env2.sys_log_file.is_file():
                    calls = [
                        json.loads(line)
                        for line in env2.sys_log_file.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    if sum(1 for call in calls if call and call[0] == "show") >= 3:
                        _atomic_write_bytes(
                            cg_dir2 / "memory.events",
                            b"low 0\nhigh 3449\nmax 0\noom 0\noom_kill 0\n",
                        )
                        _release_rendezvous(updated_marker2)
                        return
                time.sleep(0.01)

        bumper = threading.Thread(target=_bump_high_only, daemon=True)
        bumper.start()
        try:
            res2 = env2.run_accept(
                [
                    "--window",
                    "0",
                    "--window-start",
                    "2026-12-10T12:00:00Z",
                    "--window-end",
                    "2026-12-10T12:00:10Z",
                ]
            )
        finally:
            _release_rendezvous(updated_marker2)
            bumper.join(timeout=5.0)
        assert_accept_exit(res2, 0)
        stab2 = _check_map(res2.json)["stability_and_memory"]
        assert stab2["ok"] is True, stab2
        inst2 = stab2["instances"][env2.instance_id]
        assert inst2["memory_check_mode"] == "cgroup", inst2
        assert inst2["inactive_file"] == 160_000_000
        assert inst2["memory_events_high_delta"] == 2500
        assert inst2["memory_events_oom_kill_delta"] == 0


@pytest.mark.unit
class TestAdr0056P3OptionalStationEnv:
    """ADR-0056 P3 R3: accept_recorder.py accepts absent, operator-only, and full station.env."""

    def test_r3_read_station_env_absent_operator_only_and_both_keys(self, tmp_path: Path) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("silvasonic_accept_p3_r3", _ACCEPT_SCRIPT)
        assert spec is not None and spec.loader is not None
        accept_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = accept_mod
        spec.loader.exec_module(accept_mod)

        # 1. Absent default station.env -> defaults.
        r_none = tmp_path / "none"
        r_none.mkdir()
        assert accept_mod._read_station_env(r_none, None) == (
            "/var/lib/silvasonic",
            "/run/silvasonic",
        )

        # 2. Operator-only station.env -> defaults.
        r_op = tmp_path / "op"
        op_file = r_op / "etc" / "silvasonic" / "station.env"
        op_file.parent.mkdir(parents=True)
        op_file.write_text("SILVASONIC_API_WRITES_ENABLED=true\n", encoding="utf-8")
        assert accept_mod._read_station_env(r_op, None) == (
            "/var/lib/silvasonic",
            "/run/silvasonic",
        )

        # 3. Both path keys -> custom paths.
        r_both = tmp_path / "both"
        both_file = r_both / "etc" / "silvasonic" / "station.env"
        both_file.parent.mkdir(parents=True)
        both_file.write_text(
            "SILVASONIC_DATA_ROOT=/srv/silvasonic-alt\n"
            "SILVASONIC_RUNTIME_PATH=/run/silvasonic-alt\n"
            "SILVASONIC_API_WRITES_ENABLED=true\n",
            encoding="utf-8",
        )
        assert accept_mod._read_station_env(r_both, None) == (
            "/srv/silvasonic-alt",
            "/run/silvasonic-alt",
        )

        # 4. Explicit missing --env-file still raises.
        with pytest.raises(RuntimeError, match=r"missing station\.env"):
            accept_mod._read_station_env(r_none, Path("/etc/silvasonic/does-not-exist.env"))

        # 5. Present invalid path value still raises.
        r_bad = tmp_path / "bad"
        bad_file = r_bad / "etc" / "silvasonic" / "station.env"
        bad_file.parent.mkdir(parents=True)
        bad_file.write_text("SILVASONIC_DATA_ROOT=not/absolute\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="SILVASONIC_DATA_ROOT"):
            accept_mod._read_station_env(r_bad, None)
