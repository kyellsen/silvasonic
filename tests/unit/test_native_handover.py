"""Unit tests for ``deploy/native/handover.py`` (WP-R2c P-7, R4).

Runs unprivileged against a temporary ``--root`` directory, fake system tools
(``systemctl``, ``udevadm``, ``systemd-tmpfiles``, ``runuser``, ``podman``),
a real local ``http.server`` mimicking the Station API (including ETag /
``If-Match`` precondition checks and HTTP 401 auth-required mode), and real
``deploy/native/install.py`` + ``deploy/native/accept_recorder.py``.
"""

from __future__ import annotations

import ast
import builtins
import datetime as dt
import hashlib
import http.server
import importlib.util
import io
import json
import os
import platform
import pwd
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_HANDOVER_SCRIPT = _ROOT / "deploy" / "native" / "handover.py"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402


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
        write_mask = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        if flags & write_mask:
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


def _forward_argv_for_harness(h: _HandoverHarness) -> list[str]:
    return [
        "--root",
        str(h.root),
        "--api-url",
        h.api.url,
        "--data-root",
        h.data_root_host,
        "--install-script",
        str(_ROOT / "deploy" / "native" / "install.py"),
        "--accept-script",
        str(h.fake_accept),
        "forward",
        str(h.tarball),
        "--microphone",
        h.mic_id,
        "--config",
        str(h.config_src),
        "--accept-window",
        "0",
        "--abort-after",
        "5",
    ]


def _forward_args_for_harness(h: _HandoverHarness) -> Any:
    parser = handover.build_parser()
    return parser.parse_args(_forward_argv_for_harness(h))


def _load_handover_module() -> Any:
    spec = importlib.util.spec_from_file_location("silvasonic_native_handover", _HANDOVER_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


handover = _load_handover_module()


def _host_arch_token() -> str:
    return build_release.MACHINE_TO_ARCH[platform.machine().lower()]


def _tree_digest(root: Path, *, ignore_rel_prefixes: tuple[str, ...] = ()) -> str:
    """Hash every path, symlink, and file under ``root``, optionally skipping prefixes."""
    h = hashlib.sha256()
    if not root.exists():
        return h.hexdigest()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for name in filenames:
            p = Path(dirpath) / name
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            if any(rel.startswith(pref) for pref in ignore_rel_prefixes):
                continue
            if p.is_symlink():
                h.update(f"SL:{rel}->{os.readlink(p)}\n".encode())
            else:
                h.update(f"F:{rel}:".encode())
                h.update(hashlib.sha256(p.read_bytes()).digest())
                h.update(b"\n")
    return h.hexdigest()


def _tree_snapshot_and_owners(
    root: Path,
    *,
    ignore_rel_paths: frozenset[str] = frozenset(),
) -> dict[str, tuple[str, int, int]]:
    """Map relative paths under ``root`` to ``(digest_or_symlink, uid, gid)``."""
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


def _assert_tree_unchanged_except_wal(root: Path, data_root: Path, before: dict[str, Any]) -> None:
    """Assert C-1 invariant: only WAL sidecars under data_root may appear, owned by DB owner."""
    db_path = data_root / "database" / "silvasonic.db"
    db_rel = db_path.relative_to(root).as_posix()
    wal_ignored = frozenset({f"{db_rel}-wal", f"{db_rel}-shm"})
    after = _tree_snapshot_and_owners(root, ignore_rel_paths=wal_ignored)
    assert after == before
    if db_path.is_file():
        db_uid = db_path.stat().st_uid
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.parent / f"{db_path.name}{suffix}"
            if sidecar.exists():
                assert sidecar.stat().st_uid == db_uid


def _write_segment(
    workspace: Path,
    *,
    start: dt.datetime,
    duration_s: int = 10,
    run_id: str = "1a2b3c4d",
    seq: int = 0,
    ext: str = "flac",
    write_journal: bool = True,
    frames_lost_before: int = 0,
) -> dict[str, Any]:
    stem = f"{start.strftime('%Y-%m-%dT%H-%M-%SZ')}_{duration_s}s_{run_id}_{seq:08d}"
    fname = f"{stem}.{ext}"
    raw_bytes = f"raw-{stem}".encode()
    proc_bytes = f"proc-{stem}".encode()
    (workspace / "data" / "raw").mkdir(parents=True, exist_ok=True)
    (workspace / "data" / "processed").mkdir(parents=True, exist_ok=True)
    (workspace / "journal").mkdir(parents=True, exist_ok=True)
    (workspace / "data" / "raw" / fname).write_bytes(raw_bytes)
    (workspace / "data" / "processed" / fname).write_bytes(proc_bytes)
    entry = {
        "v": 1,
        "segment": stem,
        "run_id": run_id,
        "sequence": seq,
        "started_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "clock_synced": True,
        "frames_lost_before": frames_lost_before,
        "files": {
            "raw": {
                "name": fname,
                "sample_rate_hz": 384000,
                "channels": 1,
                "frames": 384000 * duration_s,
                "size_bytes": len(raw_bytes),
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            },
            "processed": {
                "name": fname,
                "sample_rate_hz": 48000,
                "channels": 1,
                "frames": 48000 * duration_s,
                "size_bytes": len(proc_bytes),
                "sha256": hashlib.sha256(proc_bytes).hexdigest(),
            },
        },
    }
    if write_journal:
        jfile = workspace / "journal" / f"segments-{start.strftime('%Y-%m-%d')}.jsonl"
        with jfile.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    return entry


class _FakeStationApi:
    """Local HTTP server mimicking the Silvasonic Station API."""

    def __init__(
        self,
        *,
        microphones: list[dict[str, Any]],
        warning_percent: float = 70.0,
        auth_required: bool = False,
        fail_patch_status: int | None = None,
        on_toggle: Any = None,
    ) -> None:
        self.microphones = {m["id"]: dict(m) for m in microphones}
        self.warning_percent = warning_percent
        self.auth_required = auth_required
        self.fail_patch_status = fail_patch_status
        self.on_toggle = on_toggle
        self.patch_calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(
                self, status: int, body: dict[str, Any], headers: dict[str, str] | None = None
            ) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _etag(self, mic: dict[str, Any]) -> str:
                key = json.dumps(
                    [
                        mic.get("name"),
                        mic.get("enabled"),
                        mic.get("enrollment_state"),
                        mic.get("profile_slug"),
                    ]
                )
                return f'"{hashlib.sha256(key.encode()).hexdigest()[:16]}"'

            def do_GET(self) -> None:
                if api.auth_required:
                    self._send_json(401, {"title": "Unauthorized", "status": 401})
                    return
                with api._lock:
                    if self.path == "/api/v1/microphones":
                        self._send_json(
                            200, {"items": list(api.microphones.values()), "next_cursor": None}
                        )
                        return
                    if self.path.startswith("/api/v1/microphones/"):
                        mid = self.path.split("/")[-1]
                        mic = api.microphones.get(mid)
                        if mic is None:
                            self._send_json(404, {"title": "Not Found"})
                            return
                        self._send_json(200, mic, headers={"ETag": self._etag(mic)})
                        return
                    if self.path == "/api/v1/settings":
                        self._send_json(
                            200,
                            {
                                "storage": {
                                    "warning_percent": api.warning_percent,
                                    "critical_percent": 80.0,
                                    "emergency_percent": 90.0,
                                }
                            },
                        )
                        return
                    if self.path == "/api/v1/modules":
                        self._send_json(
                            200,
                            {
                                "items": [
                                    {"id": "birdnet", "enabled": True},
                                    {"id": "bats", "enabled": False},
                                ]
                            },
                        )
                        return
                    self._send_json(404, {"title": "Not Found"})

            def do_PATCH(self) -> None:
                if api.auth_required:
                    self._send_json(401, {"title": "Unauthorized", "status": 401})
                    return
                if api.fail_patch_status is not None:
                    self._send_json(
                        api.fail_patch_status,
                        {"title": "Injected PATCH error", "status": api.fail_patch_status},
                    )
                    return
                if not self.path.startswith("/api/v1/microphones/"):
                    self._send_json(404, {"title": "Not Found"})
                    return
                mid = self.path.split("/")[-1]
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with api._lock:
                    mic = api.microphones.get(mid)
                    if mic is None:
                        self._send_json(404, {"title": "Not Found"})
                        return
                    if_match = self.headers.get("If-Match")
                    if not if_match:
                        self._send_json(428, {"title": "Precondition Required"})
                        return
                    if if_match != self._etag(mic):
                        self._send_json(412, {"title": "Precondition Failed"})
                        return
                    if "enabled" in payload:
                        mic["enabled"] = bool(payload["enabled"])
                        mic["recording"] = {"state": "recording" if mic["enabled"] else "stopped"}
                    api.patch_calls.append({"microphone_id": mid, "payload": payload})
                    if api.on_toggle is not None:
                        api.on_toggle(mic["hardware_id"], mic["enabled"])
                    self._send_json(200, mic, headers={"ETag": self._etag(mic)})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _HandoverHarness:
    """Complete unprivileged Stage 1 station harness for ``deploy/native/handover.py``."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        flac_support: dict[str, bool] | None = None,
        mic_recording_state: str = "recording",
        warning_percent: float = 95.0,
        sample_rate_hz: int = 48000,
        processed_enabled: bool = False,
        auth_required: bool = False,
        fail_patch_status: int | None = None,
        check_config_ok: bool = True,
        extra_microphones: list[dict[str, Any]] | None = None,
        release_container_on_disable: bool = True,
        alsa_closes_on_disable: bool = True,
        native_reaches_recording: bool = True,
        write_status_on_start: bool = True,
        status_version_on_start: str | None = None,
        unit_active_after_start: bool = True,
        stop_exit_code: int = 0,
        index_native_segment: bool = True,
        accept_ok: bool = True,
        init_station_env: bool = False,
        accept_sleep_s: float = 0.0,
        async_back_segment_delay_s: float = 0.0,
        native_start_time: dt.datetime | None = None,
        back_container_start_time: dt.datetime | None = None,
        final_native_segment_on_stop: dt.datetime | None = None,
        promote_container_seg_on_disable: dt.datetime | None = None,
        accept_script_body: str | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.root = tmp_path / "root"
        self.root.mkdir(parents=True, exist_ok=True)
        self.mic_id = "0869-0389-00000000CAFE"
        self.mic_uuid = "11111111-2222-7333-8444-555555555555"
        self.workspace_name = "ultramic-384-evo-cafe"
        self.data_root_host = "/home/station/silvasonic-data"
        self.data_root = self.root / self.data_root_host.lstrip("/")
        self.workspace = self.data_root / "recorder" / self.workspace_name
        (self.workspace / "data" / "raw").mkdir(parents=True)
        (self.workspace / "data" / "processed").mkdir(parents=True)
        (self.workspace / "journal").mkdir(parents=True)

        # Pre-existing container WAV segment written 15 s ago (to measure switch gap).
        self.base_time = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(seconds=20)
        pre_seg = _write_segment(
            self.workspace,
            start=self.base_time,
            duration_s=10,
            run_id="aaaa0001",
            seq=0,
            ext="wav",
            write_journal=False,
        )

        # WAL-mode SQLite database matching station schema (recordings, settings, modules,
        # microphone_profiles, microphones).
        self.db_path = self.data_root / "database" / "silvasonic.db"
        self.db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT UNIQUE NOT NULL, deleted_at TEXT)"
        )
        conn.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("CREATE TABLE modules (id TEXT PRIMARY KEY, enabled INTEGER NOT NULL)")
        conn.execute(
            "CREATE TABLE microphone_profiles ("
            "slug TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, "
            "config TEXT NOT NULL, built_in INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE microphones ("
            "id TEXT PRIMARY KEY, hardware_id TEXT NOT NULL, name TEXT NOT NULL, "
            "enrollment_state TEXT NOT NULL DEFAULT 'enrolled', "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "profile_slug TEXT REFERENCES microphone_profiles (slug))"
        )
        conn.execute(
            "INSERT INTO recordings (id, raw_path, deleted_at) VALUES (?, ?, NULL)",
            ("pre-0", f"{self.workspace_name}/data/raw/{pre_seg['files']['raw']['name']}"),
        )
        conn.execute(
            "INSERT INTO settings (section, value) VALUES ('storage', ?)",
            (json.dumps({"warning_percent": warning_percent}),),
        )
        conn.execute("INSERT INTO modules (id, enabled) VALUES ('birdnet', 1)")
        conn.execute("INSERT INTO modules (id, enabled) VALUES ('bats', 0)")
        default_profile_cfg = {
            "audio": {
                "sample_rate_hz": sample_rate_hz,
                "channels": 1,
                "sample_format": "S16LE",
            },
            "processing": {"gain_db": 0.0},
            "stream": {
                "raw_enabled": True,
                "processed_enabled": processed_enabled,
                "segment_duration_s": 10,
            },
        }
        conn.execute(
            "INSERT INTO microphone_profiles (slug, name, description, config, built_in) "
            "VALUES (?, ?, ?, ?, 1)",
            ("ultramic_384_evo", "UltraMic 384K EVO", None, json.dumps(default_profile_cfg)),
        )
        conn.execute(
            "INSERT INTO microphones "
            "(id, hardware_id, name, enrollment_state, enabled, profile_slug) "
            "VALUES (?, ?, ?, 'enrolled', 1, 'ultramic_384_evo')",
            (self.mic_uuid, self.mic_id, "UltraMic Desk"),
        )
        for idx, extra_mic in enumerate(extra_microphones or [], start=1):
            prof_slug = str(extra_mic.get("profile_slug", "ultramic_384_evo"))
            if "profile_config" in extra_mic:
                conn.execute(
                    "INSERT OR REPLACE INTO microphone_profiles "
                    "(slug, name, description, config, built_in) VALUES (?, ?, NULL, ?, 0)",
                    (prof_slug, prof_slug, json.dumps(extra_mic["profile_config"])),
                )
            conn.execute(
                "INSERT INTO microphones "
                "(id, hardware_id, name, enrollment_state, enabled, profile_slug) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(extra_mic.get("id", f"extra-mic-{idx}")),
                    str(extra_mic["hardware_id"]),
                    str(extra_mic.get("name", f"Extra Mic {idx}")),
                    str(extra_mic.get("enrollment_state", "enrolled")),
                    1 if extra_mic.get("enabled", True) else 0,
                    prof_slug,
                ),
            )
        conn.commit()
        conn.close()

        if init_station_env:
            env_dir = self.root / "etc" / "silvasonic"
            env_dir.mkdir(parents=True)
            (env_dir / "station.env").write_text(
                f"SILVASONIC_DATA_ROOT={self.data_root_host}\n"
                "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n",
                encoding="utf-8",
            )

        # Fake ALSA substream status (initially busy/RUNNING by container Recorder).
        self.alsa_status_file = (
            self.root / "proc" / "asound" / "card0" / "pcm0c" / "sub0" / "status"
        )
        self.alsa_status_file.parent.mkdir(parents=True)
        self.alsa_status_file.write_text("state: RUNNING\n", encoding="utf-8")

        # Hand-written config file outside <data_root>/config/recorder/
        self.config_src = tmp_path / "mic-config.json"
        self.config_src.write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "revision": 1,
                    "instance_id": self.mic_id,
                    "profile_slug": "ultramic_384_evo",
                    "workspace_name": self.workspace_name,
                    "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                    "audio": {
                        "sample_rate_hz": sample_rate_hz,
                        "channels": 1,
                        "sample_format": "S16LE",
                    },
                    "processing": {"gain_db": 0.0},
                    "stream": {
                        "raw_enabled": True,
                        "processed_enabled": processed_enabled,
                        "segment_duration_s": 10,
                    },
                    "output_format": "flac",
                    "heartbeat_interval_s": 10.0,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # Build a valid release tarball with fake silvasonic-recorder binary.
        self.version = "0.13.0"
        self.commit = "0123456789abcdef0123456789abcdef01234567"
        self.release_id = f"{self.version}+{self.commit[:8]}"
        self.tarball = self._build_tarball(
            check_config_ok=check_config_ok, accept_script_body=accept_script_body
        )

        # Fake accept_recorder.py wrapper so handover tests run fast without 120s sleep.
        self.fake_accept = tmp_path / "fake_accept.py"
        self.accept_calls_file = tmp_path / "accept-calls.jsonl"
        self.fake_accept.write_text(
            f"""#!{sys.executable}
import json, sys, time
from pathlib import Path
with Path({str(self.accept_calls_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if {accept_sleep_s!r} > 0:
    time.sleep({accept_sleep_s!r})
ok = {accept_ok!r}
checks = [{{"name": "unit_and_status", "ok": ok}}, {{"name": "fault_sigkill", "ok": ok}}]
print(json.dumps({{"ok": ok, "checks": checks}}))
sys.exit(0 if ok else 1)
""",
            encoding="utf-8",
        )
        self.fake_accept.chmod(0o755)

        # Podman + systemd state
        self.log_file = tmp_path / "tool-calls.jsonl"
        self.podman_state_file = tmp_path / "podman-state.json"
        self.podman_state: dict[str, Any] = {
            "containers": [
                {"name": "silvasonic-processor", "service": "processor", "device_id": ""},
                {"name": "silvasonic-api", "service": "api", "device_id": ""},
                {"name": "silvasonic-birdnet", "service": "birdnet", "device_id": ""},
                {
                    "name": f"silvasonic-recorder-{self.workspace_name}",
                    "service": "recorder",
                    "device_id": self.mic_id,
                },
            ],
            "flac_support": (
                flac_support
                if flac_support is not None
                else {
                    "silvasonic-processor": True,
                    "silvasonic-api": True,
                    "silvasonic-birdnet": True,
                }
            ),
        }
        self._save_podman_state()

        self.release_container_on_disable = release_container_on_disable
        self.alsa_closes_on_disable = alsa_closes_on_disable
        self.native_reaches_recording = native_reaches_recording
        self.write_status_on_start = write_status_on_start
        self.status_version_on_start = status_version_on_start
        self.unit_active_after_start = unit_active_after_start
        self.stop_exit_code = stop_exit_code
        self.index_native_segment = index_native_segment
        self.async_back_segment_delay_s = async_back_segment_delay_s
        self.native_start_time = native_start_time
        self.back_container_start_time = back_container_start_time
        self.final_native_segment_on_stop = final_native_segment_on_stop
        self.promote_container_seg_on_disable = promote_container_seg_on_disable
        self._bg_threads: list[threading.Thread] = []

        # Start local Station API server
        self.api = _FakeStationApi(
            microphones=[
                {
                    "id": self.mic_uuid,
                    "hardware_id": self.mic_id,
                    "name": "UltraMic Desk",
                    "enabled": True,
                    "enrollment_state": "enrolled",
                    "profile_slug": "ultramic_384_evo",
                    "recording": {"state": mic_recording_state},
                    "capture": {
                        "sample_rate_hz": sample_rate_hz,
                        "channels": 1,
                        "sample_format": "S16LE",
                        "segment_duration_s": 10,
                        "raw_enabled": True,
                        "processed_enabled": processed_enabled,
                    },
                }
            ],
            warning_percent=warning_percent,
            auth_required=auth_required,
            fail_patch_status=fail_patch_status,
            on_toggle=self._on_api_toggle,
        )

        # Install fake tools on fake bin_dir
        self.bin_dir = tmp_path / "fake-bin"
        self.bin_dir.mkdir(exist_ok=True)
        self._install_fake_tools()

    def _save_podman_state(self) -> None:
        self.podman_state_file.write_text(json.dumps(self.podman_state), encoding="utf-8")

    def _on_api_toggle(self, hardware_id: str, enabled: bool) -> None:
        if not enabled:
            if self.promote_container_seg_on_disable is not None:
                _write_segment(
                    self.workspace,
                    start=self.promote_container_seg_on_disable,
                    duration_s=10,
                    run_id="aaaa0001",
                    seq=1,
                    ext="wav",
                    write_journal=False,
                )
            if self.release_container_on_disable:
                self.podman_state["containers"] = [
                    c for c in self.podman_state["containers"] if c.get("device_id") != hardware_id
                ]
                self._save_podman_state()
            if self.alsa_closes_on_disable:
                self.alsa_status_file.write_text("closed\n", encoding="utf-8")
        else:
            # Simulate Controller bringing back the container Recorder and promoting a WAV segment.
            if not any(c.get("device_id") == hardware_id for c in self.podman_state["containers"]):
                self.podman_state["containers"].append(
                    {
                        "name": f"silvasonic-recorder-{self.workspace_name}",
                        "service": "recorder",
                        "device_id": hardware_id,
                    }
                )
                self._save_podman_state()
            self.alsa_status_file.write_text("state: RUNNING\n", encoding="utf-8")

            def _emit_container_wav() -> None:
                if self.async_back_segment_delay_s > 0:
                    time.sleep(self.async_back_segment_delay_s)
                seg_start = (
                    self.back_container_start_time
                    if self.back_container_start_time is not None
                    else dt.datetime.now(dt.UTC).replace(microsecond=0)
                )
                _write_segment(
                    self.workspace,
                    start=seg_start,
                    duration_s=10,
                    run_id="bbbb0002",
                    seq=0,
                    ext="wav",
                    write_journal=False,
                )

            if self.async_back_segment_delay_s > 0:
                t = threading.Thread(target=_emit_container_wav, daemon=True)
                t.start()
                self._bg_threads.append(t)
            else:
                _emit_container_wav()

    def _build_tarball(
        self, *, check_config_ok: bool, accept_script_body: str | None = None
    ) -> Path:
        repo = self.tmp_path / "pkg-src"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "pyproject.toml").write_text(
            f'[project]\nname = "silvasonic"\nversion = "{self.version}"\n',
            encoding="utf-8",
        )
        for name in ("recorder-config", "service-status", "segment-journal", "release-manifest"):
            cdir = repo / "contracts" / name
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "schema.json").write_text(
                json.dumps({"x-contract-name": name, "x-contract-version": "1.0.0"}),
                encoding="utf-8",
            )
        native = repo / "deploy" / "native"
        (native / "systemd").mkdir(parents=True, exist_ok=True)
        (native / "udev").mkdir(parents=True, exist_ok=True)
        (native / "tmpfiles").mkdir(parents=True, exist_ok=True)
        for s in ("install.py", "accept_recorder.py", "handover.py"):
            p = native / s
            if s == "accept_recorder.py" and accept_script_body is not None:
                p.write_text(accept_script_body, encoding="utf-8")
            else:
                p.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            p.chmod(0o755)
        (native / "systemd" / "silvasonic-recorder@.service").write_text(
            "[Unit]\nDescription=Recorder (%i)\n", encoding="utf-8"
        )
        (native / "systemd" / "silvasonic-capture.slice").write_text(
            "[Slice]\nCPUWeight=1000\n", encoding="utf-8"
        )
        (native / "udev" / "90-silvasonic-recorder.rules").write_text("# udev\n", encoding="utf-8")
        (native / "tmpfiles" / "silvasonic.conf").write_text(
            "d /run/silvasonic 0755 silvasonic silvasonic -\n", encoding="utf-8"
        )

        bin_path = repo / "fake-recorder"
        bin_path.write_text(
            f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
if "--version" in args:
    print("silvasonic-recorder {self.release_id}")
    print("libs: alsa=1.2.14 flac=1.5.0 soxr=0.1.3")
    sys.exit(0)
if args and args[0] == "check-config":
    ok = {check_config_ok!r}
    print(json.dumps({{"ok": ok, "error": None if ok else "invalid sample rate"}}))
    sys.exit(0 if ok else 1)
if args and args[0] == "verify":
    print(json.dumps({{"ok": True}}))
    sys.exit(0)
sys.exit(0)
""",
            encoding="utf-8",
        )
        bin_path.chmod(0o755)
        res = build_release.package_release(
            repo_root=repo,
            binary_path=bin_path,
            arch=_host_arch_token(),
            commit=self.commit,
            output_dir=self.tmp_path / "tarballs",
            built_at="2026-12-10T14:00:00Z",
        )
        return res.tarball_path

    def _install_fake_tools(self) -> None:
        def _write(name: str, body: str) -> None:
            p = self.bin_dir / name
            p.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IEXEC)

        native_start_iso = (
            self.native_start_time.strftime("%Y-%m-%dT%H:%M:%SZ")
            if self.native_start_time
            else None
        )
        final_stop_iso = (
            self.final_native_segment_on_stop.strftime("%Y-%m-%dT%H:%M:%SZ")
            if self.final_native_segment_on_stop
            else None
        )

        # Fake systemctl: on `start`, simulates native Recorder starting, writing status.json,
        # promoting a native .flac segment + journal line, and (optionally) indexing it in SQLite.
        _write(
            "systemctl",
            f"""
import datetime as dt
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

log_file = Path({str(self.log_file)!r})
root = Path({str(self.root)!r})
ws = Path({str(self.workspace)!r})
db_path = Path({str(self.db_path)!r})
release_id = {self.release_id!r}
ws_name = {self.workspace_name!r}
reaches_rec = {self.native_reaches_recording!r}
write_status = {self.write_status_on_start!r}
status_ver = {(self.status_version_on_start or self.release_id)!r}
unit_active = {self.unit_active_after_start!r}
stop_exit = {self.stop_exit_code!r}
do_index = {self.index_native_segment!r}
native_start_iso = {native_start_iso!r}
final_stop_iso = {final_stop_iso!r}

args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemctl", "args": args, "ts": time.time()}}) + "\\n")

if args and args[0] == "list-units":
    sys.exit(0)

if args and args[0] == "start":
    unit = args[-1]
    inst = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")
    status_file = root / "run" / "silvasonic" / inst / "status.json"
    status_file.parent.mkdir(parents=True, exist_ok=True)
    state = "recording" if reaches_rec else "standby"
    reason = None if reaches_rec else "device_missing"
    if write_status:
        status_file.write_text(
            json.dumps({{
                "contract_version": 1,
                "service": "recorder",
                "instance_id": inst,
                "timestamp": time.time(),
                "health": {{"status": "ok", "live": reaches_rec, "components": {{}}}},
                "activity": state,
                "meta": {{}},
                "interval_s": 10.0,
                "version": status_ver,
                "recorder": {{
                    "state": state,
                    "reason": reason,
                    "start_count": 1,
                    "frames_dropped": 0,
                    "segments_promoted": 1 if reaches_rec else 0,
                }},
            }}),
            encoding="utf-8",
        )
    if reaches_rec:
        now = (
            dt.datetime.strptime(native_start_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
            if native_start_iso
            else dt.datetime.now(dt.UTC).replace(microsecond=0)
        )
        stem = f"{{now.strftime('%Y-%m-%dT%H-%M-%SZ')}}_10s_c0ffee01_00000000"
        fname = f"{{stem}}.flac"
        raw_b = f"native-raw-{{stem}}".encode()
        proc_b = f"native-proc-{{stem}}".encode()
        (ws / "data" / "raw" / fname).write_bytes(raw_b)
        (ws / "data" / "processed" / fname).write_bytes(proc_b)
        entry = {{
            "v": 1,
            "segment": stem,
            "run_id": "c0ffee01",
            "sequence": 0,
            "started_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "clock_synced": True,
            "frames_lost_before": 0,
            "files": {{
                "raw": {{
                    "name": fname,
                    "sample_rate_hz": 384000,
                    "channels": 1,
                    "frames": 3840000,
                    "size_bytes": len(raw_b),
                    "sha256": hashlib.sha256(raw_b).hexdigest(),
                }},
                "processed": {{
                    "name": fname,
                    "sample_rate_hz": 48000,
                    "channels": 1,
                    "frames": 480000,
                    "size_bytes": len(proc_b),
                    "sha256": hashlib.sha256(proc_b).hexdigest(),
                }},
            }},
        }}
        jfile = ws / "journal" / f"segments-{{now.strftime('%Y-%m-%d')}}.jsonl"
        with jfile.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\\n")
        if do_index:
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT OR IGNORE INTO recordings (id, raw_path, deleted_at) VALUES (?, ?, NULL)",
                ("native-0", f"{{ws_name}}/data/raw/{{fname}}"),
            )
            conn.commit()
            conn.close()
    sys.exit(0)

if args and args[0] == "stop":
    if stop_exit != 0:
        if stop_exit != 5:
            sys.stderr.write("simulated systemctl stop failure\\n")
        sys.exit(stop_exit)
    unit = args[-1]
    inst = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")
    if final_stop_iso:
        fdt = dt.datetime.strptime(final_stop_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
        fstem = f"{{fdt.strftime('%Y-%m-%dT%H-%M-%SZ')}}_10s_c0ffee01_00000001"
        ffname = f"{{fstem}}.flac"
        fraw = f"native-final-raw-{{fstem}}".encode()
        fproc = f"native-final-proc-{{fstem}}".encode()
        (ws / "data" / "raw" / ffname).write_bytes(fraw)
        (ws / "data" / "processed" / ffname).write_bytes(fproc)
        fentry = {{
            "v": 1,
            "segment": fstem,
            "run_id": "c0ffee01",
            "sequence": 1,
            "started_at": fdt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "clock_synced": True,
            "frames_lost_before": 0,
            "files": {{
                "raw": {{
                    "name": ffname,
                    "sample_rate_hz": 384000,
                    "channels": 1,
                    "frames": 3840000,
                    "size_bytes": len(fraw),
                    "sha256": hashlib.sha256(fraw).hexdigest(),
                }},
                "processed": {{
                    "name": ffname,
                    "sample_rate_hz": 48000,
                    "channels": 1,
                    "frames": 480000,
                    "size_bytes": len(fproc),
                    "sha256": hashlib.sha256(fproc).hexdigest(),
                }},
            }},
        }}
        fjfile = ws / "journal" / f"segments-{{fdt.strftime('%Y-%m-%d')}}.jsonl"
        with fjfile.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(fentry, separators=(",", ":")) + "\\n")
    status_file = root / "run" / "silvasonic" / inst / "status.json"
    if status_file.is_file():
        doc = json.loads(status_file.read_text(encoding="utf-8"))
        doc["recorder"]["state"] = "stopped"
        doc["recorder"]["reason"] = "signal"
        status_file.write_text(json.dumps(doc), encoding="utf-8")
    sys.exit(0)

if args and args[0] == "is-active":
    if unit_active:
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)

sys.exit(0)
""",
        )

        for tool in ("udevadm", "systemd-tmpfiles"):
            _write(
                tool,
                f"""
import json, sys
from pathlib import Path
with Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": {tool!r}, "args": sys.argv[1:]}}) + "\\n")
sys.exit(0)
""",
            )

        _write(
            "runuser",
            f"""
import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
with Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "runuser", "args": args}}) + "\\n")
cmd = args[args.index("--") + 1 :]
proc = subprocess.run(cmd, check=False)
sys.exit(proc.returncode)
""",
        )

        _write(
            "podman",
            f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
with Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "podman", "args": args}}) + "\\n")
state = json.loads(Path({str(self.podman_state_file)!r}).read_text(encoding="utf-8"))
if args and args[0] == "ps":
    if "--format" in args and "device_id" in args[args.index("--format") + 1]:
        for c in state["containers"]:
            print(f"{{c['name']}}\\t{{c['service']}}\\t{{c['device_id']}}")
    else:
        for c in state["containers"]:
            print(c["name"])
    sys.exit(0)
if args and args[0] == "exec":
    container = args[1]
    if state["flac_support"].get(container, False):
        print("flac_ok")
        sys.exit(0)
    print(f"{{container}} lacks flac support", file=sys.stderr)
    sys.exit(1)
print(f"forbidden podman subcommand: {{args}}", file=sys.stderr)
sys.exit(99)
""",
        )

    def read_calls(self) -> list[dict[str, Any]]:
        if not self.log_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_file.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def run(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        env = {**os.environ, "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        base = [
            sys.executable,
            str(_HANDOVER_SCRIPT),
            "--root",
            str(self.root),
            "--api-url",
            self.api.url,
            "--data-root",
            self.data_root_host,
            "--accept-script",
            str(self.fake_accept),
        ]
        proc = subprocess.run([*base, *argv], capture_output=True, text=True, env=env, check=False)
        raw = proc.stdout.strip() or proc.stderr.strip()
        return proc.returncode, json.loads(raw)

    def close(self) -> None:
        self.api.close()


@pytest.mark.unit
class TestNativeHandover:
    """Comprehensive tests for ``deploy/native/handover.py`` (P-7, R4)."""

    def test_python311_syntax_and_stdlib_only(self) -> None:
        source = _HANDOVER_SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(_HANDOVER_SCRIPT), feature_version=(3, 11))
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".", 1)[0] in stdlib
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".", 1)[0] in stdlib

    def test_each_precondition_refuses_on_its_own_and_changes_nothing(self, tmp_path: Path) -> None:
        # 1. Missing .flac support in processor refused
        h1 = _HandoverHarness(
            tmp_path / "no-flac",
            flac_support={
                "silvasonic-processor": False,
                "silvasonic-api": True,
                "silvasonic-birdnet": True,
            },
        )
        try:
            before = _tree_digest(h1.root)
            code, out = h1.run(["check", "--microphone", h1.mic_id, "--config", str(h1.config_src)])
            assert code != 0
            assert out["ok"] is False
            assert _tree_digest(h1.root) == before
        finally:
            h1.close()

        # 2. Enabled microphone not recording refused
        h2 = _HandoverHarness(tmp_path / "not-rec", mic_recording_state="failed")
        try:
            before = _tree_digest(h2.root)
            code, out = h2.run(["check", "--microphone", h2.mic_id, "--config", str(h2.config_src)])
            assert code != 0
            assert out["ok"] is False
            assert _tree_digest(h2.root) == before
        finally:
            h2.close()

        # 3. Insufficient free space (warning_percent=1.0 -> headroom negative) refused
        h3 = _HandoverHarness(tmp_path / "no-space", warning_percent=1.0)
        try:
            before = _tree_digest(h3.root)
            code, out = h3.run(["check", "--microphone", h3.mic_id, "--config", str(h3.config_src)])
            assert code != 0
            assert out["ok"] is False
            assert _tree_digest(h3.root) == before
        finally:
            h3.close()

        # 4. API requires auth -> check exits 6 and still reports decidable checks without mutating
        h4 = _HandoverHarness(tmp_path / "auth-req", auth_required=True)
        try:
            db_rel = h4.db_path.relative_to(h4.root).as_posix()
            wal_ignored = frozenset({f"{db_rel}-wal", f"{db_rel}-shm"})
            before_snap = _tree_snapshot_and_owners(h4.root, ignore_rel_paths=wal_ignored)
            code, out = h4.run(["check", "--microphone", h4.mic_id, "--config", str(h4.config_src)])
            assert code == 6
            assert out["ok"] is False
            assert out.get("api_auth_required") is True
            _assert_tree_unchanged_except_wal(h4.root, h4.data_root, before_snap)
        finally:
            h4.close()

    def test_forward_runs_all_steps_in_order_and_back_preserves_every_file(
        self, tmp_path: Path
    ) -> None:
        h = _HandoverHarness(tmp_path)
        try:
            chk_code, chk_out = h.run(
                ["check", "--microphone", h.mic_id, "--config", str(h.config_src)]
            )
            assert chk_code == 0
            assert chk_out["ok"] is True

            code, out = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ]
            )
            assert code == 0
            assert out["ok"] is True
            assert out["steps_completed"] == [
                "preconditions",
                "install",
                "check_config",
                "disable_microphone",
                "wait_device_free",
                "place_config",
                "start_native_unit",
                "acceptance",
                "verify_indexed",
            ]
            assert out["switch_gap_s"] is not None
            assert (h.data_root / "config" / "recorder" / f"{h.mic_id}.json").is_file()

            # Podman must only ever be called read-only (ps / exec), never start/stop/rm.
            podman_calls = [c["args"] for c in h.read_calls() if c["tool"] == "podman"]
            assert podman_calls
            assert all(args[0] in ("ps", "exec") for args in podman_calls)

            # Snapshot EVERY pre-existing file under data_root before `back`
            # (data/raw, data/processed, journal, database/silvasonic.db, etc.; config aside).
            pre_back_files: dict[str, str] = {}
            for dirpath, _dirnames, filenames in os.walk(h.data_root, followlinks=False):
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    rel = fpath.relative_to(h.data_root).as_posix()
                    if rel.startswith("config/recorder/"):
                        continue
                    pre_back_files[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
            assert any(rel.startswith("database/") for rel in pre_back_files)
            assert any("/data/processed/" in rel for rel in pre_back_files)
            assert any("/data/raw/" in rel for rel in pre_back_files)
            assert any("/journal/" in rel for rel in pre_back_files)

            back_code, back_out = h.run(["back", "--microphone", h.mic_id, "--wait-timeout", "5"])
            assert back_code == 0
            assert back_out["ok"] is True
            assert back_out["switch_gap_s"] is not None
            # Config moved aside under dated name, not deleted.
            cfg_dir = h.data_root / "config" / "recorder"
            assert not (cfg_dir / f"{h.mic_id}.json").exists()
            disabled_files = list(cfg_dir.glob(f"{h.mic_id}.json.disabled-*"))
            assert len(disabled_files) == 1
            # Every pre-existing file across the entire data_root stayed bit-identical!
            for rel, digest in pre_back_files.items():
                target = h.data_root / rel
                assert target.is_file(), f"pre-existing file disappeared during back: {rel}"
                assert hashlib.sha256(target.read_bytes()).hexdigest() == digest, rel
        finally:
            h.close()

    def test_forward_stops_at_failing_step_without_running_later_steps(
        self, tmp_path: Path
    ) -> None:
        # Step 3 fails (check-config rejects file) -> step 4 (API PATCH) never runs!
        h_cfg = _HandoverHarness(tmp_path / "fail-cfg", check_config_ok=False)
        try:
            code, out = h_cfg.run(
                [
                    "forward",
                    str(h_cfg.tarball),
                    "--microphone",
                    h_cfg.mic_id,
                    "--config",
                    str(h_cfg.config_src),
                ]
            )
            assert code != 0
            assert out["ok"] is False
            assert out["failed_step"] == "check_config"
            assert "install" in out["steps_completed"]
            assert h_cfg.api.patch_calls == []
            assert not (h_cfg.data_root / "config" / "recorder" / f"{h_cfg.mic_id}.json").exists()
        finally:
            h_cfg.close()

        # Step 5 fails (ALSA substream never closes) -> step 6 (place_config) never runs!
        h_alsa = _HandoverHarness(tmp_path / "fail-alsa", alsa_closes_on_disable=False)
        try:
            code, out = h_alsa.run(
                [
                    "forward",
                    str(h_alsa.tarball),
                    "--microphone",
                    h_alsa.mic_id,
                    "--config",
                    str(h_alsa.config_src),
                    "--device-free-timeout",
                    "0.4",
                ]
            )
            assert code != 0
            assert out["ok"] is False
            assert out["failed_step"] == "wait_device_free"
            assert not (h_alsa.data_root / "config" / "recorder" / f"{h_alsa.mic_id}.json").exists()
        finally:
            h_alsa.close()

        # Step 7 fails (native unit stays in standby) -> step 8 (acceptance) never runs!
        h_start = _HandoverHarness(tmp_path / "fail-start", native_reaches_recording=False)
        try:
            code, out = h_start.run(
                [
                    "forward",
                    str(h_start.tarball),
                    "--microphone",
                    h_start.mic_id,
                    "--config",
                    str(h_start.config_src),
                    "--start-timeout",
                    "0.4",
                ]
            )
            assert code != 0
            assert out["ok"] is False
            assert out["failed_step"] == "start_native_unit"
            assert not h_start.accept_calls_file.exists()
        finally:
            h_start.close()

    def test_abort_criterion_runs_back_when_no_recordings_row_appears(self, tmp_path: Path) -> None:
        h = _HandoverHarness(tmp_path, index_native_segment=False)
        try:
            code, out = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "0.4",
                ]
            )
            assert code != 0
            assert out["ok"] is False
            assert out["failed_step"] == "verify_indexed"
            assert out["aborted_to_back"] is True
            assert out["back_result"]["ok"] is True
            # Config was moved aside and microphone switched back on!
            cfg_dir = h.data_root / "config" / "recorder"
            assert not (cfg_dir / f"{h.mic_id}.json").exists()
            assert list(cfg_dir.glob(f"{h.mic_id}.json.disabled-*"))
            assert h.api.microphones[h.mic_uuid]["enabled"] is True
        finally:
            h.close()

    def test_auth_required_manual_forward_and_back_flow(self, tmp_path: Path) -> None:
        h = _HandoverHarness(tmp_path, auth_required=True)
        try:
            # Operator switched mic off in the web app: container gone and ALSA closed.
            h.podman_state["containers"] = [
                c for c in h.podman_state["containers"] if c.get("device_id") != h.mic_id
            ]
            h._save_podman_state()
            h.alsa_status_file.write_text("closed\n", encoding="utf-8")

            code, out = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--microphone-is-off",
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ]
            )
            assert code == 0
            assert out["ok"] is True
            assert h.api.patch_calls == []
            assert "disable_microphone" not in out["steps_completed"]
            assert "disable_microphone" in out.get("steps_skipped", [])

            # Back tells operator to switch mic back on in the app.
            b_code, b_out = h.run(["back", "--microphone", h.mic_id])
            assert b_code == 0
            assert b_out["ok"] is True
            assert b_out["manual_action_required"] is True

            # Operator switches mic back on in app -> container returns and writes WAV.
            h._on_api_toggle(h.mic_id, True)
            w_code, w_out = h.run(
                ["back", "--microphone", h.mic_id, "--wait-recording", "--wait-timeout", "5"]
            )
            assert w_code == 0
            assert w_out["ok"] is True
        finally:
            h.close()

    def test_dry_run_changes_nothing(self, tmp_path: Path) -> None:
        h = _HandoverHarness(tmp_path)
        try:
            before = _tree_digest(h.root)
            code, out = h.run(
                [
                    "--dry-run",
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                ]
            )
            assert code == 0
            assert out["ok"] is True
            assert out["dry_run"] is True
            assert out["actions"]
            assert _tree_digest(h.root) == before
            assert h.api.patch_calls == []
        finally:
            h.close()

    def test_forward_measures_true_switch_gap_ignoring_pre_stop_container_segments(
        self, tmp_path: Path
    ) -> None:
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        # Initial container segment (`base_time`) runs now-20s..now-10s; while Steps 2-4 run,
        # container promotes another 10 s segment (now-10s..now); then native Recorder starts
        # at now+25s (true gap = 25.0 s, whereas Step-1 snapshot yields 0.0 s!).
        pre_stop_seg_start = now - dt.timedelta(seconds=10)
        h = _HandoverHarness(
            tmp_path,
            promote_container_seg_on_disable=pre_stop_seg_start,
            native_start_time=now + dt.timedelta(seconds=25),
        )
        try:
            code, out = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ]
            )
            assert code == 0
            assert out["ok"] is True
            assert out["switch_gap_s"] is not None
            assert abs(out["switch_gap_s"] - 25.0) < 1.0, out
        finally:
            h.close()

    def test_back_waits_for_first_container_segment_and_ignores_final_native_segment(
        self, tmp_path: Path
    ) -> None:
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        # Initial container segment ends at now-10s; native runs now..now+10s and finalises
        # now+10s..now+20s on stop; container resumes at now+35s (true gap = 15.0 s).
        native_first = now
        native_final = now + dt.timedelta(seconds=10)  # ends at now + 20s
        container_first = now + dt.timedelta(seconds=35)  # 15 s gap after native_final ends!
        h = _HandoverHarness(
            tmp_path,
            native_start_time=native_first,
            final_native_segment_on_stop=native_final,
            back_container_start_time=container_first,
            async_back_segment_delay_s=0.35,
        )
        try:
            fwd_code, _ = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ]
            )
            assert fwd_code == 0

            b_code, b_out = h.run(["back", "--microphone", h.mic_id, "--wait-timeout", "5"])
            for t in h._bg_threads:
                t.join(timeout=2.0)
            assert b_code == 0
            assert b_out["ok"] is True
            assert b_out["switch_gap_s"] is not None
            assert abs(b_out["switch_gap_s"] - 15.0) < 1.0, b_out
        finally:
            h.close()

    def test_abort_ignores_stale_prior_native_journal_and_anchors_deadline_to_first_segment(
        self, tmp_path: Path
    ) -> None:
        # 1. Stale indexed native journal entry from an earlier soak must NOT satisfy Step 9.
        h = _HandoverHarness(tmp_path / "stale", index_native_segment=False)
        try:
            old_dt = dt.datetime(2026, 12, 9, 10, 0, 0, tzinfo=dt.UTC)
            old_entry = _write_segment(
                h.workspace, start=old_dt, duration_s=10, run_id="dead0001", seq=0, ext="flac"
            )
            conn = sqlite3.connect(h.db_path)
            old_raw_rel = f"{h.workspace_name}/data/raw/{old_entry['files']['raw']['name']}"
            conn.execute(
                "INSERT INTO recordings (id, raw_path, deleted_at) VALUES (?, ?, NULL)",
                ("old-native-0", old_raw_rel),
            )
            conn.commit()
            conn.close()

            code, out = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "0.4",
                ]
            )
            assert code == 4
            assert out["ok"] is False
            assert out["aborted_to_back"] is True
        finally:
            h.close()

        # 2. Deadline anchors to first native segment (not restarting clock after Step 8).
        h2 = _HandoverHarness(tmp_path / "anchor", index_native_segment=False, accept_sleep_s=1.0)
        try:
            code2, out2 = h2.run(
                [
                    "forward",
                    str(h2.tarball),
                    "--microphone",
                    h2.mic_id,
                    "--config",
                    str(h2.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "1.05",
                ]
            )
            assert code2 == 4
            assert out2["aborted_to_back"] is True
            sys_calls = [c for c in h2.read_calls() if c["tool"] == "systemctl"]
            start_ts = next(c["ts"] for c in sys_calls if c["args"][0] == "start")
            disabled_files = list((h2.data_root / "config" / "recorder").glob("*.disabled-*"))
            assert len(disabled_files) == 1
            abort_ts = disabled_files[0].stat().st_ctime
            step7_to_abort_s = abort_ts - start_ts
            # Step 8 took 1.0s after Step 7 wrote the native segment; anchored Step 9 aborts
            # shortly after Step 8 (~1.1-1.4s), whereas restarting a fresh 1.05s timer after
            # Step 8 would exceed 2.1s.
            assert 0.95 <= step7_to_abort_s < 1.85, (
                f"Step 9 abort timing off (expected 0.95..1.85s): {step7_to_abort_s:.2f}s"
            )
        finally:
            h2.close()

    def test_any_row_indexed_sqlite_batches_over_32766_paths(self, tmp_path: Path) -> None:
        db_path = tmp_path / "big.db"
        target_path = "ws/data/raw/seg_35000.flac"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT UNIQUE NOT NULL, deleted_at TEXT)"
        )
        conn.execute(
            "INSERT INTO recordings (id, raw_path, deleted_at) VALUES ('r-last', ?, NULL)",
            (target_path,),
        )
        conn.commit()
        conn.close()

        paths = [f"ws/data/raw/seg_{i:05d}.flac" for i in range(35000)]
        paths.append(target_path)
        found = handover._any_row_indexed_sqlite(db_path, paths)
        assert found == target_path

    def test_usb_alsa_status_resolves_non_zero_pcm_capture_device(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        usb_dev = root / "sys" / "devices" / "usb1" / "1-1"
        usb_if = usb_dev / "1-1:1.0"
        usb_if.mkdir(parents=True)
        (usb_dev / "idVendor").write_text("0869\n", encoding="utf-8")
        (usb_dev / "idProduct").write_text("0389\n", encoding="utf-8")
        (usb_dev / "serial").write_text("00000000CAFE\n", encoding="utf-8")

        card_dir = root / "sys" / "class" / "sound" / "card2"
        card_dir.mkdir(parents=True)
        (card_dir / "device").symlink_to(usb_if)

        # Capture PCM device is pcm1c (no pcm0c exists on this USB sound card!).
        status_file = root / "proc" / "asound" / "card2" / "pcm1c" / "sub0" / "status"
        status_file.parent.mkdir(parents=True)
        status_file.write_text("state: RUNNING\n", encoding="utf-8")

        dev_cfg = {
            "kind": "usb_serial",
            "usb_vendor_id": "0869",
            "usb_product_id": "0389",
            "usb_serial": "00000000CAFE",
            "alsa_subdevice": 0,
        }
        closed_busy, _ = handover._alsa_device_is_closed(root, dev_cfg)
        assert closed_busy is False

        status_file.write_text("closed\n", encoding="utf-8")
        closed_ok, msg = handover._alsa_device_is_closed(root, dev_cfg)
        assert closed_ok is True, msg

    def test_switch_gap_uses_actual_wav_journal_and_flac_durations_for_cut_short_segments(
        self, tmp_path: Path
    ) -> None:
        # (a) Cut-short 2.0 s real PCM WAV named _10s_ before forward, native starts 7 s later.
        ws_wav = tmp_path / "ws-wav"
        raw_wav = ws_wav / "data" / "raw"
        raw_wav.mkdir(parents=True)
        wav_file = raw_wav / "2026-12-10T10-00-00Z_10s_aaaa0001_00000000.wav"
        with wave.open(str(wav_file), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(b"\x00\x00" * (48000 * 2))  # exact 2.0 s audio
        before_wav = handover._segment_bounds(ws_wav)
        (raw_wav / "2026-12-10T10-00-07Z_10s_c0ffee01_00000000.flac").write_bytes(b"placeholder")
        after_wav = handover._segment_bounds(ws_wav)
        assert handover._measure_switch_gap_s(before_wav, after_wav) == pytest.approx(5.0, abs=0.1)

        # (b) Cut-short 2.0 s native .flac recorded in segment-journal before back,
        # container resumes 8 s after segment start -> true gap = 6.0 s (not 0.0 s).
        ws_journal = tmp_path / "ws-journal"
        raw_j = ws_journal / "data" / "raw"
        journal_j = ws_journal / "journal"
        raw_j.mkdir(parents=True)
        journal_j.mkdir(parents=True)
        flac_name = "2026-12-10T10-05-00Z_10s_c0ffee01_00000000.flac"
        (raw_j / flac_name).write_bytes(b"dummy-flac-body")
        j_entry = {
            "v": 1,
            "segment": flac_name.removesuffix(".flac"),
            "run_id": "c0ffee01",
            "sequence": 0,
            "started_at": "2026-12-10T10:05:00Z",
            "clock_synced": True,
            "frames_lost_before": 0,
            "files": {
                "raw": {
                    "name": flac_name,
                    "sample_rate_hz": 384000,
                    "channels": 1,
                    "frames": 384000 * 2,  # exact 2.0 s finalised early
                    "size_bytes": 15,
                    "sha256": "0" * 64,
                }
            },
        }
        (journal_j / "segments-2026-12-10.jsonl").write_text(
            json.dumps(j_entry) + "\n", encoding="utf-8"
        )
        before_j = handover._segment_bounds(ws_journal)
        (raw_j / "2026-12-10T10-05-08Z_10s_bbbb0002_00000000.wav").write_bytes(b"placeholder")
        after_j = handover._segment_bounds(ws_journal)
        assert handover._measure_switch_gap_s(before_j, after_j) == pytest.approx(6.0, abs=0.1)

        # (c) Cut-short 2.0 s .flac without journal, parsed from 42-byte fLaC + STREAMINFO header
        # (named _30s_, container resumes 12 s after start -> true gap = 10.0 s, not 0.0 s).
        ws_flac = tmp_path / "ws-flac"
        raw_f = ws_flac / "data" / "raw"
        raw_f.mkdir(parents=True)
        rate = 384000
        total_samples = rate * 2  # 2.0 s
        packed = (rate << 44) | ((1 - 1) << 41) | ((16 - 1) << 36) | total_samples
        streaminfo = (
            b"fLaC"
            + bytes([0x80, 0x00, 0x00, 34])  # last-metadata-block + type 0 (STREAMINFO), len 34
            + (4096).to_bytes(2, "big")
            + (4096).to_bytes(2, "big")
            + (0).to_bytes(3, "big")
            + (0).to_bytes(3, "big")
            + packed.to_bytes(8, "big")
            + (b"\x00" * 16)
        )
        assert len(streaminfo) == 42
        (raw_f / "2026-12-10T10-10-00Z_30s_c0ffee02_00000000.flac").write_bytes(streaminfo)
        before_f = handover._segment_bounds(ws_flac)
        (raw_f / "2026-12-10T10-10-12Z_30s_bbbb0003_00000000.wav").write_bytes(b"placeholder")
        after_f = handover._segment_bounds(ws_flac)
        assert handover._measure_switch_gap_s(before_f, after_f) == pytest.approx(10.0, abs=0.1)

    def test_o1_step6_and_back_delegate_below_data_root_without_root_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """O-1: Running as root never writes, mkdirs, chmods, chowns, or renames below data_root."""
        h = _HandoverHarness(tmp_path)
        try:
            assert not (h.data_root / "config").exists()
            monkeypatch.setattr(handover.os, "geteuid", lambda: 0)
            monkeypatch.setenv("PATH", f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            _forbid_root_writes_below(monkeypatch, h.data_root)

            code, out = handover.cmd_forward(_forward_args_for_harness(h))
            assert code == 0, out

            config_parent = h.data_root / "config"
            recorder_dir = config_parent / "recorder"
            placed = recorder_dir / f"{h.mic_id}.json"
            assert config_parent.is_dir() and not config_parent.is_symlink()
            assert recorder_dir.is_dir() and not recorder_dir.is_symlink()
            assert placed.is_file() and not placed.is_symlink()
            assert (config_parent.stat().st_mode & 0o777) == 0o755
            assert (recorder_dir.stat().st_mode & 0o777) == 0o755
            assert (placed.stat().st_mode & 0o777) == 0o644
            assert json.loads(placed.read_text(encoding="utf-8"))["instance_id"] == h.mic_id

            # Verify runuser was invoked for placing the config file as the data root owner.
            owner_user = pwd.getpwuid(h.data_root.stat().st_uid).pw_name
            runuser_calls = [c for c in h.read_calls() if c["tool"] == "runuser"]
            assert any(
                c["args"][:2] == ["-u", owner_user] and "-c" in c["args"] for c in runuser_calls
            )

            # Back also delegates the rename below data_root to the owner (no root os.replace).
            back_res = handover._do_back(
                root=h.root,
                api_url=h.api.url,
                data_root_arg=h.data_root_host,
                runtime_path_arg="/run/silvasonic",
                mic_id=h.mic_id,
                wait_recording=False,
                wait_timeout_s=5.0,
                dry_run=False,
            )
            assert back_res["ok"] is True
            assert not placed.exists()
            disabled_copies = list(recorder_dir.glob(f"{h.mic_id}.json.disabled-*"))
            assert len(disabled_copies) == 1
            assert json.loads(disabled_copies[0].read_text(encoding="utf-8"))["instance_id"] == (
                h.mic_id
            )
        finally:
            h.close()

    def test_o1_step6_refuses_symlink_on_config_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-1 (repro r1a): symlink at <data-root>/config is refused; target outside untouched."""
        h = _HandoverHarness(tmp_path)
        try:
            victim = tmp_path / "victim-root-owned-dir"
            victim.mkdir()
            os.chmod(victim, 0o700)
            before_stat = victim.stat()
            (h.data_root / "config").symlink_to(victim)

            chowned: list[str] = []
            monkeypatch.setattr(handover.os, "geteuid", lambda: 0)
            monkeypatch.setattr(handover, "_verify_root_only_writable", lambda *_a, **_kw: None)
            monkeypatch.setattr(
                handover.os, "chown", lambda p, _u, _g: chowned.append(os.path.realpath(p))
            )
            monkeypatch.setenv("PATH", f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            code = handover.main(_forward_argv_for_harness(h))
            out = json.loads(capsys.readouterr().out)
            assert code != 0, out
            assert out["ok"] is False
            assert out["failed_step"] == "check_config"
            assert "symlink" in out["error"].lower()
            assert "config" in out["error"]
            assert chowned == []
            after_stat = victim.stat()
            assert (after_stat.st_mode & 0o777) == 0o700
            assert after_stat.st_uid == before_stat.st_uid
            assert list(victim.iterdir()) == []
        finally:
            h.close()

    def test_o1_step6_refuses_symlink_on_config_recorder_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-1: symlink at <data-root>/config/recorder is refused; target outside untouched."""
        h = _HandoverHarness(tmp_path)
        try:
            victim = tmp_path / "victim-recorder-dir"
            victim.mkdir()
            os.chmod(victim, 0o700)
            before_stat = victim.stat()
            (h.data_root / "config").mkdir()
            (h.data_root / "config" / "recorder").symlink_to(victim)

            chowned: list[str] = []
            monkeypatch.setattr(handover.os, "geteuid", lambda: 0)
            monkeypatch.setattr(handover, "_verify_root_only_writable", lambda *_a, **_kw: None)
            monkeypatch.setattr(
                handover.os, "chown", lambda p, _u, _g: chowned.append(os.path.realpath(p))
            )
            monkeypatch.setenv("PATH", f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            code = handover.main(_forward_argv_for_harness(h))
            out = json.loads(capsys.readouterr().out)
            assert code != 0, out
            assert out["ok"] is False
            assert out["failed_step"] == "check_config"
            assert "symlink" in out["error"].lower()
            assert "recorder" in out["error"]
            assert chowned == []
            after_stat = victim.stat()
            assert (after_stat.st_mode & 0o777) == 0o700
            assert after_stat.st_uid == before_stat.st_uid
            assert list(victim.iterdir()) == []
        finally:
            h.close()

    def test_o1_step6_refuses_symlink_at_temp_name_and_ignores_predictable_pid_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-1 (repro r1b + exact tmp symlink + target symlink): unpredictable exclusive tmp."""
        # 1. Repro r1b turned around: predictable .<id>.json.tmp.<pid> symlink is never followed.
        h1 = _HandoverHarness(tmp_path / "pid-symlink")
        try:
            victim1 = tmp_path / "victim-shadow-1"
            victim1.write_text("root:SECRET-HASH:1\n", encoding="utf-8")
            os.chmod(victim1, 0o600)
            before1 = victim1.stat()
            cfg_dir1 = h1.data_root / "config" / "recorder"
            cfg_dir1.mkdir(parents=True)
            (cfg_dir1 / f".{h1.mic_id}.json.tmp.{os.getpid()}").symlink_to(victim1)

            chowned1: list[str] = []
            monkeypatch.setattr(handover.os, "geteuid", lambda: 0)
            monkeypatch.setattr(handover, "_verify_root_only_writable", lambda *_a, **_kw: None)
            monkeypatch.setattr(
                handover.os, "chown", lambda p, _u, _g: chowned1.append(os.path.realpath(p))
            )
            monkeypatch.setenv("PATH", f"{h1.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            code1 = handover.main(_forward_argv_for_harness(h1))
            out1 = json.loads(capsys.readouterr().out)
            assert code1 == 0, out1
            assert chowned1 == []
            assert victim1.read_text(encoding="utf-8") == "root:SECRET-HASH:1\n"
            assert (victim1.stat().st_mode & 0o777) == 0o600
            assert victim1.stat().st_uid == before1.st_uid
            assert (cfg_dir1 / f"{h1.mic_id}.json").is_file()
        finally:
            h1.close()

        # 2. Symlink planted at the exact temporary name -> O_CREAT|O_EXCL|O_NOFOLLOW refuses.
        h2 = _HandoverHarness(tmp_path / "exact-tmp-symlink")
        try:
            victim2 = tmp_path / "victim-shadow-2"
            victim2.write_text("root:SECRET-HASH:2\n", encoding="utf-8")
            os.chmod(victim2, 0o600)
            before2 = victim2.stat()
            cfg_dir2 = h2.data_root / "config" / "recorder"
            cfg_dir2.mkdir(parents=True)
            planted_tmp = f".{h2.mic_id}.json.tmp.planted"
            (cfg_dir2 / planted_tmp).symlink_to(victim2)
            (cfg_dir2 / f".{h2.mic_id}.json.tmp.{os.getpid()}").symlink_to(victim2)

            chowned2: list[str] = []
            with monkeypatch.context() as mp:
                mp.setattr(handover.os, "geteuid", lambda: 0)
                mp.setattr(
                    handover.os, "chown", lambda p, _u, _g: chowned2.append(os.path.realpath(p))
                )
                mp.setattr(
                    handover,
                    "_generate_tmp_name",
                    lambda _name, fixed=planted_tmp: fixed,
                    raising=False,
                )
                mp.setenv("PATH", f"{h2.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

                code2 = handover.main(_forward_argv_for_harness(h2))
                out2 = json.loads(capsys.readouterr().out)
            assert code2 != 0, out2
            assert out2["ok"] is False
            assert out2["failed_step"] == "check_config"
            assert "symlink" in out2["error"].lower()
            assert chowned2 == []
            assert victim2.read_text(encoding="utf-8") == "root:SECRET-HASH:2\n"
            assert (victim2.stat().st_mode & 0o777) == 0o600
            assert victim2.stat().st_uid == before2.st_uid
        finally:
            h2.close()

        # 3. Symlink planted at the final config file target -> refused, victim untouched.
        h3 = _HandoverHarness(tmp_path / "target-symlink")
        try:
            victim3 = tmp_path / "victim-shadow-3"
            victim3.write_text("root:SECRET-HASH:3\n", encoding="utf-8")
            os.chmod(victim3, 0o600)
            before3 = victim3.stat()
            cfg_dir3 = h3.data_root / "config" / "recorder"
            cfg_dir3.mkdir(parents=True)
            (cfg_dir3 / f"{h3.mic_id}.json").symlink_to(victim3)

            chowned3: list[str] = []
            with monkeypatch.context() as mp:
                mp.setattr(handover.os, "geteuid", lambda: 0)
                mp.setattr(
                    handover.os, "chown", lambda p, _u, _g: chowned3.append(os.path.realpath(p))
                )
                mp.setenv("PATH", f"{h3.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

                code3 = handover.main(_forward_argv_for_harness(h3))
                out3 = json.loads(capsys.readouterr().out)
            assert code3 != 0, out3
            assert out3["ok"] is False
            assert out3["failed_step"] == "place_config"
            assert "symlink" in out3["error"].lower()
            assert chowned3 == []
            assert victim3.read_text(encoding="utf-8") == "root:SECRET-HASH:3\n"
            assert (victim3.stat().st_mode & 0o777) == 0o600
            assert victim3.stat().st_uid == before3.st_uid
        finally:
            h3.close()

    def test_wal_check_and_dry_run_preserve_tree_and_root_delegates_db_reads_to_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. check (401 fallback) and --dry-run forward --microphone-is-off on a WAL DB leave
        # tree digest and owners unchanged apart from WAL sidecars owned by DB owner.
        h = _HandoverHarness(tmp_path / "wal-tree", auth_required=True)
        try:
            db_rel = h.db_path.relative_to(h.root).as_posix()
            wal_ignored = frozenset({f"{db_rel}-wal", f"{db_rel}-shm"})
            before = _tree_snapshot_and_owners(h.root, ignore_rel_paths=wal_ignored)

            code_chk, out_chk = h.run(
                ["check", "--microphone", h.mic_id, "--config", str(h.config_src)]
            )
            assert code_chk == 6
            assert out_chk.get("api_auth_required") is True
            _assert_tree_unchanged_except_wal(h.root, h.data_root, before)

            code_dry, out_dry = h.run(
                [
                    "--dry-run",
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--microphone-is-off",
                ]
            )
            assert code_dry == 0, out_dry
            assert out_dry["dry_run"] is True
            _assert_tree_unchanged_except_wal(h.root, h.data_root, before)
        finally:
            h.close()

        # 2. With effective user faked to root, EVERY DB read goes through query_sqlite_ro's
        # injected runner as the DB file's owner and NEVER calls sqlite3.connect in root!
        h_root = _HandoverHarness(tmp_path / "wal-root", auth_required=True)
        try:
            db_uid = h_root.db_path.stat().st_uid
            db_user = pwd.getpwuid(db_uid).pw_name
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

            monkeypatch.setattr(handover.os, "geteuid", lambda: 0)
            monkeypatch.setattr(handover.sqlite3, "connect", _forbid_root_connect)
            monkeypatch.setattr(handover, "_sqlite_owner_runner", _fake_owner_runner)
            monkeypatch.setenv("PATH", f"{h_root.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            # Direct query_sqlite_ro seam check
            res_direct = handover.query_sqlite_ro(
                h_root.db_path,
                [{"sql": "SELECT id FROM modules WHERE enabled != 0"}],
                runner=_fake_owner_runner,
            )
            assert res_direct == [[["birdnet"]]]

            # Full cmd_check (auth-required -> reads modules, settings, microphones from DB!)
            parser = handover.build_parser()
            chk_args = parser.parse_args(
                [
                    "--root",
                    str(h_root.root),
                    "--api-url",
                    h_root.api.url,
                    "--data-root",
                    h_root.data_root_host,
                    "check",
                    "--microphone",
                    h_root.mic_id,
                    "--config",
                    str(h_root.config_src),
                ]
            )
            chk_code, chk_payload = handover.cmd_check(chk_args)
            assert chk_code == handover.EXIT_AUTH_REQUIRED
            assert chk_payload["api_auth_required"] is True

            # Full --dry-run forward --microphone-is-off
            dry_args = parser.parse_args(
                [
                    "--root",
                    str(h_root.root),
                    "--dry-run",
                    "--api-url",
                    h_root.api.url,
                    "--data-root",
                    h_root.data_root_host,
                    "forward",
                    str(h_root.tarball),
                    "--microphone",
                    h_root.mic_id,
                    "--config",
                    str(h_root.config_src),
                    "--microphone-is-off",
                ]
            )
            dry_code, dry_payload = handover.cmd_forward(dry_args)
            assert dry_code == 0, dry_payload

            # Indexed lookup under root also goes through the owner runner
            found = handover._any_row_indexed_sqlite(h_root.db_path, ["nonexistent/a.flac"])
            assert found is None

            assert len(runner_calls) >= 5
            assert all(uid == db_uid and user == db_user for uid, user, _ in runner_calls)
        finally:
            h_root.close()

    @pytest.mark.parametrize("db_defect", ["missing", "corrupt"])
    def test_unreadable_or_missing_db_refuses_flac_free_space_and_indexed_reads(
        self, tmp_path: Path, db_defect: str
    ) -> None:
        h = _HandoverHarness(tmp_path / db_defect, auth_required=True)
        try:
            # Remove silvasonic-birdnet so silently defaulting to set() would pass falsely!
            h.podman_state["containers"] = [
                c for c in h.podman_state["containers"] if c["name"] != "silvasonic-birdnet"
            ]
            h._save_podman_state()

            if db_defect == "missing":
                h.db_path.unlink()
            else:
                h.db_path.write_bytes(b"not-a-valid-sqlite-database")

            code, out = h.run(
                [
                    "--dry-run",
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--microphone-is-off",
                ]
            )
            assert code == handover.EXIT_PRECONDITION
            assert out["ok"] is False
            checks = {c["name"]: c for c in out["preconditions"]}
            assert checks["flac_support"]["ok"] is False
            assert checks["flac_support"]["issues"]
            assert checks["free_space"]["ok"] is False
            assert checks["free_space"]["issues"]

            # Direct helper contracts: a failed DB read raises instead of fabricating a fallback.
            with pytest.raises(RuntimeError):
                handover._read_warning_percent(h.data_root, None, allow_api=False)
            with pytest.raises(RuntimeError):
                handover._any_row_indexed_sqlite(h.db_path, ["ws/data/raw/seg.flac"])
        finally:
            h.close()

    def test_free_space_under_microphone_is_off_counts_all_enabled_enrolled_mics_from_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = _HandoverHarness(
            tmp_path / "two-mics",
            warning_percent=70.0,
            sample_rate_hz=384000,
            processed_enabled=True,
            auth_required=True,
            extra_microphones=[
                {
                    "id": "22222222-2222-7222-8222-222222222222",
                    "hardware_id": "0869-0389-00000000BEEF",
                    "name": "UltraMic Roof",
                    "enrollment_state": "enrolled",
                    "enabled": True,
                    "profile_slug": "ultramic_384_evo",
                }
            ],
        )
        try:
            one_mic_day = handover._wav_bytes_per_day(
                sample_rate_hz=384000,
                channels=1,
                sample_format="S16LE",
                processed_enabled=True,
                segment_duration_s=10,
            )
            # Disk headroom below 70% threshold = 1.5x one mic's 1-day WAV (passes 1 mic, fails 2).
            # writable = 10 * one_mic_day; 70% = 7.0 * one_mic_day; used = 5.5 * one_mic_day
            # => headroom = 1.5 * one_mic_day!
            writable = 10 * one_mic_day
            used = int(5.5 * one_mic_day)
            free = writable - used
            monkeypatch.setattr(
                handover.shutil,
                "disk_usage",
                lambda _p: shutil._ntuple_diskusage(writable, used, free),
            )
            monkeypatch.setenv("PATH", f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

            config_doc = json.loads(h.config_src.read_text(encoding="utf-8"))
            all_ok, pre_data, _, _, _, _ = handover._run_preconditions(
                root=h.root,
                api_url=h.api.url,
                data_root_arg=h.data_root_host,
                runtime_path_arg="/run/silvasonic",
                mic_id=h.mic_id,
                config_doc=config_doc,
                skip_api_mic_check=True,
            )
            checks = {c["name"]: c for c in pre_data["checks"]}
            assert checks["free_space"]["one_day_wav_bytes"] == 2 * one_mic_day
            assert checks["free_space"]["ok"] is False
            assert all_ok is False

            # If microphones table cannot be read under --microphone-is-off, free_space refuses.
            conn = sqlite3.connect(h.db_path)
            conn.execute("DROP TABLE microphones")
            conn.commit()
            conn.close()
            all_ok2, pre_data2, _, _, _, _ = handover._run_preconditions(
                root=h.root,
                api_url=h.api.url,
                data_root_arg=h.data_root_host,
                runtime_path_arg="/run/silvasonic",
                mic_id=h.mic_id,
                config_doc=config_doc,
                skip_api_mic_check=True,
            )
            checks2 = {c["name"]: c for c in pre_data2["checks"]}
            assert checks2["free_space"]["ok"] is False
            assert checks2["free_space"]["issues"]
            assert all_ok2 is False
        finally:
            h.close()

    def test_check_with_auth_required_exits_6_and_reports_decidable_checks(
        self, tmp_path: Path
    ) -> None:
        h = _HandoverHarness(tmp_path, auth_required=True)
        try:
            code, out = h.run(["check", "--microphone", h.mic_id, "--config", str(h.config_src)])
            assert code == handover.EXIT_AUTH_REQUIRED
            assert out["ok"] is False
            assert out.get("api_auth_required") is True
            checks = {c["name"]: c for c in out.get("checks", [])}
            assert "flac_support" in checks
            assert checks["flac_support"]["ok"] is True
            assert "free_space" in checks
            assert "station_env" in checks
            assert "microphones_recording" in checks
            assert checks["microphones_recording"]["ok"] is False
            assert checks["microphones_recording"]["undecided"] is True
            assert checks["microphones_recording"].get("reason")
        finally:
            h.close()

    def test_handover_status_validator_and_outermost_json_error_boundary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        runtime_dir = tmp_path / "run"
        inst_dir = runtime_dir / "mic-a"
        inst_dir.mkdir(parents=True)
        status_file = inst_dir / "status.json"

        bad_payloads: list[Any] = [
            [],
            {"contract_version": True, "instance_id": "mic-a", "timestamp": time.time()},
            {"contract_version": 0, "instance_id": "mic-a", "timestamp": time.time()},
            {
                "contract_version": 1,
                "instance_id": "mic-a",
                "timestamp": time.time(),
                "interval_s": "bad",
            },
            {"contract_version": 1, "instance_id": "mic-a", "timestamp": "2026-12-10T10:00:00Z"},
            {"contract_version": 1, "instance_id": "OTHER-MIC", "timestamp": time.time()},
        ]
        for bad in bad_payloads:
            status_file.write_text(json.dumps(bad), encoding="utf-8")
            doc, err = handover.read_and_validate_status(status_file, expected_instance_id="mic-a")
            assert doc is None, f"expected rejection for {bad}"
            assert err
            assert handover._read_recorder_status(runtime_dir, "mic-a") is None

        def _boom(_args: Any) -> tuple[int, dict[str, Any]]:
            raise RuntimeError("synthetic handover crash")

        monkeypatch.setattr(handover, "cmd_check", _boom)
        code = handover.main(["--root", str(tmp_path), "check"])
        captured = capsys.readouterr()

        assert code == handover.EXIT_ERROR
        assert "RuntimeError: synthetic handover crash" in captured.err
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["error_type"] == "RuntimeError"
        assert "synthetic handover crash" in payload["error"]
        assert payload["exit_code"] == handover.EXIT_ERROR
        assert "exit codes" in handover.build_parser().format_help().lower()

    def test_forward_stops_at_failing_steps_2_4_6_and_8_without_running_later_steps(
        self, tmp_path: Path
    ) -> None:
        # Step 2 fails (install fails on missing tarball) -> check_config and API PATCH never run.
        h2 = _HandoverHarness(tmp_path / "fail-step2")
        try:
            code, out = h2.run(
                [
                    "forward",
                    str(tmp_path / "does-not-exist.tar.zst"),
                    "--microphone",
                    h2.mic_id,
                    "--config",
                    str(h2.config_src),
                ]
            )
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "install"
            assert out["steps_completed"] == ["preconditions"]
            assert h2.api.patch_calls == []
            assert not (h2.data_root / "config" / "recorder" / f"{h2.mic_id}.json").exists()
        finally:
            h2.close()

        # Step 4 fails (API PATCH HTTP 500) -> config never placed, native unit never starts.
        h4 = _HandoverHarness(tmp_path / "fail-step4", fail_patch_status=500)
        try:
            code, out = h4.run(
                [
                    "forward",
                    str(h4.tarball),
                    "--microphone",
                    h4.mic_id,
                    "--config",
                    str(h4.config_src),
                ]
            )
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "disable_microphone"
            assert out["steps_completed"] == ["preconditions", "install", "check_config"]
            assert not (h4.data_root / "config" / "recorder" / f"{h4.mic_id}.json").exists()
            sys_starts = [
                c
                for c in h4.read_calls()
                if c["tool"] == "systemctl" and c["args"][:1] == ["start"]
            ]
            assert sys_starts == []
        finally:
            h4.close()

        # Step 5 fails (podman ps keeps failing after Step 4 disabled the mic) -> never exits 3.
        h5 = _HandoverHarness(tmp_path / "fail-step5")
        try:
            marker5 = tmp_path / "fail-step5" / "mic-disabled"
            orig_toggle5 = h5.api.on_toggle

            def _toggle5(hw: str, enabled: bool) -> None:
                if not enabled:
                    marker5.write_text("x", encoding="utf-8")
                orig_toggle5(hw, enabled)

            h5.api.on_toggle = _toggle5
            real_p5 = h5.bin_dir / "podman"
            real_p5_copy = h5.bin_dir / "podman.real"
            real_p5.rename(real_p5_copy)
            real_p5.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                f"m = Path({str(marker5)!r})\n"
                "if len(sys.argv) > 1 and sys.argv[1] == 'ps' and m.exists():\n"
                "    sys.stderr.write('Error: database is locked\\n')\n"
                "    sys.exit(125)\n"
                f"os.execv({str(real_p5_copy)!r}, [{str(real_p5_copy)!r}, *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            real_p5.chmod(0o755)
            code, out = h5.run(
                [
                    "forward",
                    str(h5.tarball),
                    "--microphone",
                    h5.mic_id,
                    "--config",
                    str(h5.config_src),
                    "--device-free-timeout",
                    "0.5",
                ]
            )
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "wait_device_free"
            assert out["steps_completed"] == [
                "preconditions",
                "install",
                "check_config",
                "disable_microphone",
            ]
            assert any(h5.mic_id in item and "disabled" in item for item in out["changed_so_far"])
            assert "off" in out["error"].lower()
            assert h5.mic_id in out["error"]
            assert not (h5.data_root / "config" / "recorder" / f"{h5.mic_id}.json").exists()
        finally:
            h5.close()

        # Step 6 fails (final config target blocked by a directory) -> native unit never starts.
        h6 = _HandoverHarness(tmp_path / "fail-step6")
        try:
            (h6.data_root / "config" / "recorder" / f"{h6.mic_id}.json").mkdir(parents=True)
            code, out = h6.run(
                [
                    "forward",
                    str(h6.tarball),
                    "--microphone",
                    h6.mic_id,
                    "--config",
                    str(h6.config_src),
                ]
            )
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "place_config"
            assert out["steps_completed"] == [
                "preconditions",
                "install",
                "check_config",
                "disable_microphone",
                "wait_device_free",
            ]
            sys_starts = [
                c
                for c in h6.read_calls()
                if c["tool"] == "systemctl" and c["args"][:1] == ["start"]
            ]
            assert sys_starts == []
        finally:
            h6.close()

        # Step 8 fails (acceptance check fails) -> Step 9 (verify_indexed / abort) never runs.
        h8 = _HandoverHarness(tmp_path / "fail-step8", accept_ok=False)
        try:
            code, out = h8.run(
                [
                    "forward",
                    str(h8.tarball),
                    "--microphone",
                    h8.mic_id,
                    "--config",
                    str(h8.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ]
            )
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "acceptance"
            assert out["steps_completed"] == [
                "preconditions",
                "install",
                "check_config",
                "disable_microphone",
                "wait_device_free",
                "place_config",
                "start_native_unit",
            ]
            assert out.get("aborted_to_back") is not True
            assert (h8.data_root / "config" / "recorder" / f"{h8.mic_id}.json").is_file()
        finally:
            h8.close()

    @pytest.mark.parametrize("defect", ["stale", "wrong_version", "inactive_unit"])
    def test_step7_rejects_stale_wrong_version_or_inactive_status_json(
        self, tmp_path: Path, defect: str
    ) -> None:
        h = _HandoverHarness(
            tmp_path / defect,
            write_status_on_start=(defect != "stale"),
            status_version_on_start=("0.1.0+staleold" if defect == "wrong_version" else None),
            unit_active_after_start=(defect != "inactive_unit"),
        )
        try:
            if defect == "stale":
                status_file = h.root / "run" / "silvasonic" / h.mic_id / "status.json"
                status_file.parent.mkdir(parents=True, exist_ok=True)
                old_ts = time.time() - 7200.0
                status_file.write_text(
                    json.dumps(
                        {
                            "contract_version": 1,
                            "service": "recorder",
                            "instance_id": h.mic_id,
                            "timestamp": old_ts,
                            "health": {"status": "ok", "live": True, "components": {}},
                            "activity": "recording",
                            "meta": {},
                            "interval_s": 10.0,
                            "version": h.release_id,
                            "recorder": {
                                "state": "recording",
                                "reason": None,
                                "start_count": 1,
                                "frames_dropped": 0,
                                "segments_promoted": 1,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                os.utime(status_file, (old_ts, old_ts))

            code, out = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--start-timeout",
                    "0.4",
                ]
            )
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "start_native_unit"
            assert not h.accept_calls_file.exists()
        finally:
            h.close()

    def test_back_fails_when_systemctl_stop_fails_without_reenabling_mic(
        self, tmp_path: Path
    ) -> None:
        # 1. Non-zero stop error (exit 1) must fail back and NOT re-enable the microphone.
        h_fail = _HandoverHarness(tmp_path / "stop-fail", stop_exit_code=1)
        try:
            code, out = h_fail.run(["back", "--microphone", h_fail.mic_id, "--wait-timeout", "2"])
            assert code == handover.EXIT_ERROR
            assert out["ok"] is False
            assert out["failed_step"] == "stop_native_unit"
            assert f"stopped silvasonic-recorder@{h_fail.mic_id}.service" not in out.get(
                "changed_so_far", []
            )
            assert h_fail.api.patch_calls == []
        finally:
            h_fail.close()

        # 2. Exit 5 (unit not loaded) remains idempotent and succeeds.
        h_not_loaded = _HandoverHarness(tmp_path / "stop-not-loaded", stop_exit_code=5)
        try:
            code5, out5 = h_not_loaded.run(
                ["back", "--microphone", h_not_loaded.mic_id, "--wait-timeout", "2"]
            )
            assert code5 == 0, out5
            assert out5["ok"] is True
        finally:
            h_not_loaded.close()

    def test_run_as_station_user_overrides_foreign_dbus_session_bus_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

        owner = handover.OwnerInfo(uid=1000, gid=1000, user="station", group="station")
        proc = handover._run_as_station_user(owner, ["podman", "ps"])
        assert proc.returncode == 0
        seen = json.loads(proc.stdout)
        assert seen["XDG_RUNTIME_DIR"] == "/run/user/1000"
        assert seen["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"

    def test_o2_root_refuses_untrusted_script_or_config_and_readme_stages_in_root_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-2 (repro r4): README stages in root-owned dir with -I; root refuses unsafe paths."""
        # 1. README holds no `sudo python3 /tmp/` (or `-I /tmp/`), stages via `sudo install`
        #    (`-d -m 0700` and `-m 0644`), and runs `sudo python3 -I`.
        readme = (_ROOT / "deploy" / "native" / "README.md").read_text(encoding="utf-8")
        assert "sudo python3 /tmp/" not in readme
        assert "sudo python3 -I /tmp/" not in readme
        assert "sudo install -d -m 0700" in readme
        assert "sudo install -m 0644" in readme
        assert "sudo python3 -I " in readme

        # 2. Repro r4 turned around: running with `python3 -I` ignores a planted /tmp/argparse.py.
        fake_tmp = tmp_path / "fake-tmp"
        fake_tmp.mkdir()
        (fake_tmp / "handover.py").write_bytes(_HANDOVER_SCRIPT.read_bytes())
        marker = tmp_path / "pwned"
        (fake_tmp / "argparse.py").write_text(
            f"open({str(marker)!r}, 'w').write('pwned')\nraise SystemExit(0)\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-I", str(fake_tmp / "handover.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
            env={k: v for k, v in os.environ.items() if not k.startswith("PYTHON")},
        )
        assert proc.returncode == 0
        assert not marker.exists()

        # 3. Running as root refuses non-root-writable handover.py, --install-script, --config.
        h = _HandoverHarness(tmp_path / "root-check")
        try:
            real_stat = os.stat
            real_lstat = os.lstat

            def _make_fake_stat(
                overrides: dict[str, tuple[int, int]],
            ) -> Any:
                def _stat(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                    res = real_stat(p, *args, **kwargs)
                    if not isinstance(p, int):
                        key = os.path.normpath(os.fspath(p))
                        if key in overrides:
                            uid, mode = overrides[key]
                            lst = list(res)
                            lst[stat.ST_UID] = uid
                            lst[stat.ST_MODE] = (res.st_mode & ~0o7777) | mode
                            return os.stat_result(lst)
                    return res

                return _stat

            script_path = os.path.normpath(str(Path(handover.__file__).resolve()))
            script_dir = os.path.normpath(str(Path(handover.__file__).resolve().parent))
            inst_path = os.path.normpath(
                str((_ROOT / "deploy" / "native" / "install.py").resolve())
            )
            inst_dir = os.path.normpath(
                str((_ROOT / "deploy" / "native" / "install.py").resolve().parent)
            )
            cfg_path = os.path.normpath(str(h.config_src.resolve()))
            cfg_dir = os.path.normpath(str(h.config_src.resolve().parent))

            # Case A: handover.py owned by non-root (uid 1000) -> refused.
            with monkeypatch.context() as mp:
                mp.setattr(handover.os, "geteuid", lambda: 0)
                code_a = handover.main(
                    [
                        "--root",
                        str(h.root),
                        "--api-url",
                        h.api.url,
                        "--data-root",
                        h.data_root_host,
                        "--install-script",
                        inst_path,
                        "check",
                        "--microphone",
                        h.mic_id,
                        "--config",
                        cfg_path,
                    ]
                )
            out_a = json.loads(capsys.readouterr().out)
            assert code_a == handover.EXIT_PRECONDITION
            assert out_a["ok"] is False
            assert out_a["failed_step"] == "preconditions"
            assert "sudo install -d -m 0700" in out_a["error"]

            # Case B: handover.py root-owned in 0700 dir, --install-script in 01777 -> refused.
            with monkeypatch.context() as mp:
                mp.setattr(handover.os, "geteuid", lambda: 0)
                fake_inst_dir = tmp_path / "world-tmp"
                fake_inst_dir.mkdir()
                fake_inst = fake_inst_dir / "install.py"
                fake_inst.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
                overrides_b = {
                    script_path: (0, 0o644),
                    script_dir: (0, 0o700),
                    os.path.normpath(str(fake_inst)): (0, 0o644),
                    os.path.normpath(str(fake_inst_dir)): (0, 0o1777),
                    cfg_path: (0, 0o644),
                    cfg_dir: (0, 0o700),
                }
                mp.setattr(handover.os, "stat", _make_fake_stat(overrides_b))
                mp.setattr(handover.os, "lstat", _make_fake_stat(overrides_b))
                code_b = handover.main(
                    [
                        "--root",
                        str(h.root),
                        "--api-url",
                        h.api.url,
                        "--data-root",
                        h.data_root_host,
                        "--install-script",
                        str(fake_inst),
                        "check",
                        "--microphone",
                        h.mic_id,
                        "--config",
                        cfg_path,
                    ]
                )
            out_b = json.loads(capsys.readouterr().out)
            assert code_b == handover.EXIT_PRECONDITION
            assert out_b["ok"] is False
            assert "--install-script" in out_b["error"]

            # Case C: scripts root-owned in 0700 dir, --config owned by uid 1000 -> refused.
            with monkeypatch.context() as mp:
                mp.setattr(handover.os, "geteuid", lambda: 0)
                overrides_c = {
                    script_path: (0, 0o644),
                    script_dir: (0, 0o700),
                    inst_path: (0, 0o644),
                    inst_dir: (0, 0o700),
                    cfg_path: (1000, 0o644),
                    cfg_dir: (0, 0o700),
                }
                mp.setattr(handover.os, "stat", _make_fake_stat(overrides_c))
                mp.setattr(handover.os, "lstat", _make_fake_stat(overrides_c))
                code_c = handover.main(
                    [
                        "--root",
                        str(h.root),
                        "--api-url",
                        h.api.url,
                        "--data-root",
                        h.data_root_host,
                        "--install-script",
                        inst_path,
                        "check",
                        "--microphone",
                        h.mic_id,
                        "--config",
                        cfg_path,
                    ]
                )
            out_c = json.loads(capsys.readouterr().out)
            assert code_c == handover.EXIT_PRECONDITION
            assert out_c["ok"] is False
            assert "--config" in out_c["error"]

            # Sanity: real_lstat untouched, and omitted --accept-script resolves installed release.
            assert real_lstat(h.config_src).st_size > 0
            assert (
                handover.build_parser()
                .parse_args(["check", "--microphone", h.mic_id])
                .accept_script
                is None
            )
        finally:
            h.close()

    def test_o3_transient_helper_failures_retried_and_post_change_never_exits_precondition(
        self, tmp_path: Path
    ) -> None:
        """O-3 (repro r5): transient podman/API errors retry; post-change failures never exit 3."""
        # 1. Transient podman ps failure twice in Step 5 -> retried inside timeout -> passes.
        h1 = _HandoverHarness(tmp_path / "transient-step5")
        try:
            marker1 = tmp_path / "transient-step5" / "mic-disabled"
            counter1 = tmp_path / "transient-step5" / "podman-fail-count"
            orig_toggle1 = h1.api.on_toggle

            def _toggle1(hw: str, enabled: bool) -> None:
                if not enabled:
                    marker1.write_text("x", encoding="utf-8")
                orig_toggle1(hw, enabled)

            h1.api.on_toggle = _toggle1
            real_p1 = h1.bin_dir / "podman"
            real_p1_copy = h1.bin_dir / "podman.real"
            real_p1.rename(real_p1_copy)
            real_p1.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                f"marker = Path({str(marker1)!r})\n"
                f"cnt_f = Path({str(counter1)!r})\n"
                "if len(sys.argv) > 1 and sys.argv[1] == 'ps' and marker.exists():\n"
                "    n = int(cnt_f.read_text()) if cnt_f.exists() else 0\n"
                "    if n < 2:\n"
                "        cnt_f.write_text(str(n + 1))\n"
                "        sys.stderr.write('Error: database is locked\\n')\n"
                "        sys.exit(125)\n"
                f"os.execv({str(real_p1_copy)!r}, [{str(real_p1_copy)!r}, *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            real_p1.chmod(0o755)
            code1, out1 = h1.run(
                [
                    "forward",
                    str(h1.tarball),
                    "--microphone",
                    h1.mic_id,
                    "--config",
                    str(h1.config_src),
                    "--device-free-timeout",
                    "3",
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ]
            )
            assert code1 == 0, out1
            assert out1["ok"] is True
            assert int(counter1.read_text()) == 2
        finally:
            h1.close()

        # 2. Persistent podman ps failure in `back` -> exits 1 with failed_step + changed_so_far.
        h2 = _HandoverHarness(tmp_path / "persistent-back-podman")
        try:
            cfg_dir2 = h2.data_root / "config" / "recorder"
            cfg_dir2.mkdir(parents=True, exist_ok=True)
            (cfg_dir2 / f"{h2.mic_id}.json").write_text(
                h2.config_src.read_text(encoding="utf-8"), encoding="utf-8"
            )
            real_p2 = h2.bin_dir / "podman"
            real_p2.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "sys.stderr.write('Error: database is locked\\n')\n"
                "sys.exit(125)\n",
                encoding="utf-8",
            )
            real_p2.chmod(0o755)
            code2, out2 = h2.run(["back", "--microphone", h2.mic_id, "--wait-timeout", "0.5"])
            assert code2 == handover.EXIT_ERROR
            assert out2["ok"] is False
            assert out2["failed_step"] == "wait_container_recording"
            assert any("stopped" in item for item in out2.get("changed_so_far", []))
        finally:
            h2.close()

        # 3. Unreachable Station API during `back` after stopping native unit -> exits 1, never 3.
        h3 = _HandoverHarness(tmp_path / "back-api-down")
        try:
            cfg_dir3 = h3.data_root / "config" / "recorder"
            cfg_dir3.mkdir(parents=True, exist_ok=True)
            (cfg_dir3 / f"{h3.mic_id}.json").write_text(
                h3.config_src.read_text(encoding="utf-8"), encoding="utf-8"
            )
            # Shut down fake API before running `back` so PATCH fails after config move + stop.
            h3.api.close()
            code3, out3 = h3.run(["back", "--microphone", h3.mic_id, "--wait-timeout", "0.4"])
            assert code3 == handover.EXIT_ERROR
            assert out3["ok"] is False
            assert out3["failed_step"] == "enable_microphone"
            assert any("stopped" in item for item in out3.get("changed_so_far", []))
            assert "off" in out3["error"].lower()
            assert h3.mic_id in out3["error"]
        finally:
            h3.close()

    def test_o11_step3_stages_as_owner_validates_staged_file_and_step6_renames_without_reread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """O-11: Step 3 stages & validates as owner; Step 6 renames same inode without re-read."""
        # 1. Happy path: check-config validates staged file under <data-root>/config/recorder/,
        #    operator's file is mutated mid-flight, Step 6 renames the exact staged inode in place.
        h = _HandoverHarness(tmp_path / "happy")
        try:
            orig_bytes = h.config_src.read_bytes()
            orig_run_as_user = handover._run_as_station_user
            seen_validated: dict[str, Any] = {}

            def _spy_run_as_user(
                owner: Any, cmd: list[str], *args: Any, **kwargs: Any
            ) -> subprocess.CompletedProcess[str]:
                if len(cmd) >= 2 and cmd[1] == "check-config":
                    cfg_arg = Path(cmd[-1])
                    seen_validated["path"] = cfg_arg
                    seen_validated["bytes"] = cfg_arg.read_bytes()
                    seen_validated["inode"] = cfg_arg.stat().st_ino
                    # Mutate operator's source file right during Step 3 to prove zero re-read.
                    h.config_src.write_text('{"tampered": true}\n', encoding="utf-8")
                return orig_run_as_user(owner, cmd, *args, **kwargs)

            with monkeypatch.context() as mp:
                mp.setattr(handover, "_run_as_station_user", _spy_run_as_user)
                mp.setenv("PATH", f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
                code = handover.main(_forward_argv_for_harness(h))
                out = json.loads(capsys.readouterr().out)

            assert code == 0, out
            assert out["ok"] is True
            assert "path" in seen_validated
            staged_path: Path = seen_validated["path"]
            cfg_dir = h.data_root / "config" / "recorder"
            assert staged_path != h.config_src
            assert staged_path.parent == cfg_dir
            assert seen_validated["bytes"] == orig_bytes
            placed = cfg_dir / f"{h.mic_id}.json"
            assert placed.is_file()
            assert placed.read_bytes() == orig_bytes
            assert placed.stat().st_ino == seen_validated["inode"]
            assert not staged_path.exists()
            assert [p.name for p in cfg_dir.iterdir()] == [f"{h.mic_id}.json"]
        finally:
            h.close()

        # 2. Failure at Step 3 or Step 4 cleans up the staged file (zero leftovers).
        h_fail3 = _HandoverHarness(tmp_path / "fail-step3", check_config_ok=False)
        try:
            c3, out3 = h_fail3.run(
                [
                    "forward",
                    str(h_fail3.tarball),
                    "--microphone",
                    h_fail3.mic_id,
                    "--config",
                    str(h_fail3.config_src),
                ]
            )
            assert c3 == handover.EXIT_ERROR
            assert out3["failed_step"] == "check_config"
            cfg_dir3 = h_fail3.data_root / "config" / "recorder"
            leftovers3 = list(cfg_dir3.iterdir()) if cfg_dir3.is_dir() else []
            assert leftovers3 == [], f"staged file leaked after Step 3 failure: {leftovers3}"
        finally:
            h_fail3.close()

        h_fail4 = _HandoverHarness(tmp_path / "fail-step4", fail_patch_status=500)
        try:
            c4, out4 = h_fail4.run(
                [
                    "forward",
                    str(h_fail4.tarball),
                    "--microphone",
                    h_fail4.mic_id,
                    "--config",
                    str(h_fail4.config_src),
                ]
            )
            assert c4 == handover.EXIT_ERROR
            assert out4["failed_step"] == "disable_microphone"
            cfg_dir4 = h_fail4.data_root / "config" / "recorder"
            leftovers4 = list(cfg_dir4.iterdir()) if cfg_dir4.is_dir() else []
            assert leftovers4 == [], f"staged file leaked after Step 4 failure: {leftovers4}"
        finally:
            h_fail4.close()

    @pytest.mark.parametrize(
        ("label", "raw_text"),
        [
            ("invalid_json", "{not-json"),
            ("json_array", "[]"),
            ("json_string", '"hello"'),
            ("json_null", "null"),
            ("json_number", "42"),
            (
                "non_dict_audio",
                json.dumps(
                    {
                        "workspace_name": "ws",
                        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                        "audio": "bad",
                    }
                ),
            ),
            (
                "bad_sample_rate",
                json.dumps(
                    {
                        "workspace_name": "ws",
                        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                        "audio": {"sample_rate_hz": "384k"},
                    }
                ),
            ),
            (
                "null_channels",
                json.dumps(
                    {
                        "workspace_name": "ws",
                        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                        "audio": {"channels": None},
                    }
                ),
            ),
            (
                "negative_sample_rate",
                json.dumps(
                    {
                        "workspace_name": "ws",
                        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                        "audio": {"sample_rate_hz": -1000000},
                    }
                ),
            ),
            (
                "non_dict_stream",
                json.dumps(
                    {
                        "workspace_name": "ws",
                        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                        "stream": "bad",
                    }
                ),
            ),
        ],
    )
    def test_f5_invalid_or_non_object_config_exits_precondition_for_check_and_forward(
        self, tmp_path: Path, label: str, raw_text: str
    ) -> None:
        """F-5 / Review F-4: Bad JSON, non-object, or bad audio/stream exits 3 without traceback."""
        h = _HandoverHarness(tmp_path / label)
        try:
            bad_cfg = tmp_path / f"bad-{label}.json"
            bad_cfg.write_text(raw_text, encoding="utf-8")
            env = {**os.environ, "PATH": f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            base = [
                sys.executable,
                str(_HANDOVER_SCRIPT),
                "--root",
                str(h.root),
                "--api-url",
                h.api.url,
                "--data-root",
                h.data_root_host,
                "--install-script",
                str(_ROOT / "deploy" / "native" / "install.py"),
                "--accept-script",
                str(h.fake_accept),
            ]

            proc_chk = subprocess.run(
                [*base, "check", "--microphone", h.mic_id, "--config", str(bad_cfg)],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            out_chk = json.loads(proc_chk.stdout)
            assert proc_chk.returncode == handover.EXIT_PRECONDITION, (out_chk, proc_chk.stderr)
            assert proc_chk.stderr == "", proc_chk.stderr
            assert out_chk["ok"] is False
            assert out_chk["failed_step"] == "preconditions"

            proc_fwd = subprocess.run(
                [
                    *base,
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(bad_cfg),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            out_fwd = json.loads(proc_fwd.stdout)
            assert proc_fwd.returncode == handover.EXIT_PRECONDITION, (out_fwd, proc_fwd.stderr)
            assert proc_fwd.stderr == "", proc_fwd.stderr
            assert out_fwd["ok"] is False
            assert out_fwd["failed_step"] == "preconditions"
        finally:
            h.close()

    def test_review_f7_forward_without_accept_script_runs_installed_release_copy(
        self, tmp_path: Path
    ) -> None:
        """Review F-7: omitting --accept-script runs the installed release accept_recorder.py."""
        marker_file = tmp_path / "accept-invoked.json"
        embedded_accept = (
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"Path({str(marker_file)!r}).write_text(\n"
            "    json.dumps({'script': str(Path(__file__).resolve()), 'argv': sys.argv[1:]}),\n"
            "    encoding='utf-8',\n"
            ")\n"
            "print(json.dumps({'ok': True, 'checks': []}))\n"
            "sys.exit(0)\n"
        )
        h = _HandoverHarness(tmp_path / "run", accept_script_body=embedded_accept)
        try:
            # Stage handover.py and install.py in a separate 0700 directory (like /root/stage1)
            # with a poison decoy accept_recorder.py that must NEVER be executed.
            stage_dir = tmp_path / "stage1"
            stage_dir.mkdir(mode=0o700)
            staged_handover = stage_dir / "handover.py"
            staged_install = stage_dir / "install.py"
            staged_handover.write_text(
                _HANDOVER_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8"
            )
            staged_install.write_text(
                (_ROOT / "deploy" / "native" / "install.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            decoy_accept = stage_dir / "accept_recorder.py"
            decoy_accept.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "sys.stderr.write('decoy ran\\n')\n"
                "sys.exit(99)\n",
                encoding="utf-8",
            )

            env = {**os.environ, "PATH": f"{h.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            proc = subprocess.run(
                [
                    sys.executable,
                    str(staged_handover),
                    "--root",
                    str(h.root),
                    "--api-url",
                    h.api.url,
                    "--data-root",
                    h.data_root_host,
                    "--install-script",
                    str(staged_install),
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                    "--accept-window",
                    "0",
                    "--abort-after",
                    "5",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
            out = json.loads(proc.stdout)
            assert out["ok"] is True, out
            assert "acceptance" in out["steps_completed"]

            expected_accept = (
                h.root
                / "opt"
                / "silvasonic"
                / "releases"
                / h.release_id
                / "deploy"
                / "native"
                / "accept_recorder.py"
            ).resolve()
            assert marker_file.is_file(), "installed release accept_recorder.py did not run"
            invoked = json.loads(marker_file.read_text(encoding="utf-8"))
            assert invoked["script"] == str(expected_accept)
            assert invoked["script"] != str(decoy_accept.resolve())
            assert "--fault" in invoked["argv"] and "sigkill" in invoked["argv"]

            runuser_accept_calls = [
                c["args"]
                for c in h.read_calls()
                if c["tool"] == "runuser" and str(expected_accept) in c["args"]
            ]
            assert runuser_accept_calls, (
                f"expected runuser to invoke {expected_accept}, calls={h.read_calls()}"
            )
        finally:
            h.close()

    @pytest.mark.parametrize("failing_check", ["flac_support", "free_space"])
    def test_r6_f3_auth_required_does_not_mask_failed_decidable_preconditions(
        self, tmp_path: Path, failing_check: str
    ) -> None:
        """Review-6 F-3: 401/403 must not mask failed flac_support or free_space with exit 6."""
        kwargs: dict[str, Any] = {"auth_required": True}
        if failing_check == "flac_support":
            kwargs["flac_support"] = {"silvasonic-processor": False, "silvasonic-api": True}
        else:
            kwargs["warning_percent"] = 1.0
        h = _HandoverHarness(tmp_path / failing_check, **kwargs)
        try:
            c_chk, out_chk = h.run(
                ["check", "--microphone", h.mic_id, "--config", str(h.config_src)]
            )
            assert c_chk == handover.EXIT_PRECONDITION, out_chk
            assert out_chk["ok"] is False
            assert out_chk.get("api_auth_required") is True
            assert "--microphone-is-off" not in str(out_chk.get("error", ""))
            by_name_chk = {c["name"]: c for c in out_chk["checks"]}
            assert by_name_chk[failing_check]["ok"] is False
            assert by_name_chk["microphones_recording"].get("undecided") is True

            c_fwd, out_fwd = h.run(
                [
                    "forward",
                    str(h.tarball),
                    "--microphone",
                    h.mic_id,
                    "--config",
                    str(h.config_src),
                ]
            )
            assert c_fwd == handover.EXIT_PRECONDITION, out_fwd
            assert out_fwd["ok"] is False
            assert out_fwd["failed_step"] == "preconditions"
            assert out_fwd.get("api_auth_required") is True
            assert "--microphone-is-off" not in str(out_fwd.get("error", ""))
            by_name_fwd = {c["name"]: c for c in out_fwd["preconditions"]}
            assert by_name_fwd[failing_check]["ok"] is False
        finally:
            h.close()

    def test_r6_f6_handover_sqlite_isolated_and_named_alsa_card_resolution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review-6 F-6: handover query_sqlite_ro uses -I and resolves named ALSA CARD= strings."""
        # 1. query_sqlite_ro passes -I to isolated Python when delegating as db_user.
        db_path = tmp_path / "station.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE t (x INT)")
        conn.commit()
        conn.close()
        captured_cmds: list[list[str]] = []

        def _spy_runner(
            _uid: int, _user: str, cmd: list[str], stdin_data: str
        ) -> subprocess.CompletedProcess[str]:
            captured_cmds.append(list(cmd))
            return subprocess.run(
                cmd, input=stdin_data, capture_output=True, text=True, check=False
            )

        with monkeypatch.context() as mp:
            mp.setattr(handover.os, "geteuid", lambda: 0)
            handover.query_sqlite_ro(db_path, [{"sql": "SELECT 1"}], runner=_spy_runner)
        assert captured_cmds and "-I" in captured_cmds[0], captured_cmds

        # 2. Named ALSA devices (CARD=<id>,DEV=<n> and positional) resolve /proc/asound/<id>/...
        root = tmp_path / "root"
        status_named = root / "proc" / "asound" / "UltraMic384K" / "pcm0c" / "sub0" / "status"
        status_named.parent.mkdir(parents=True)
        status_named.write_text("closed\n", encoding="utf-8")

        status_sub = root / "proc" / "asound" / "UltraMic384K" / "pcm1c" / "sub2" / "status"
        status_sub.parent.mkdir(parents=True)
        status_sub.write_text("closed\n", encoding="utf-8")

        status_num = root / "proc" / "asound" / "card2" / "pcm0c" / "sub0" / "status"
        status_num.parent.mkdir(parents=True)
        status_num.write_text("closed\n", encoding="utf-8")

        for dev_str, expected in (
            ("hw:CARD=UltraMic384K,DEV=0", status_named),
            ("plughw:CARD=UltraMic384K,DEV=1,SUBDEV=2", status_sub),
            ("hw:CARD=2,DEV=0", status_num),
            ("hw:UltraMic384K,0", status_named),
            ("sysdefault:CARD=UltraMic384K", status_named),
        ):
            cfg = {"kind": "alsa", "alsa_device": dev_str}
            paths = handover._resolve_alsa_status_paths(root, cfg)
            assert paths == [expected], f"{dev_str} -> {paths}"
            closed, msg = handover._alsa_device_is_closed(root, cfg)
            assert closed is True, f"{dev_str}: {msg}"

        # Traversal attempts in CARD= must never resolve.
        assert (
            handover._resolve_alsa_status_paths(
                root, {"kind": "alsa", "alsa_device": "hw:CARD=../etc,DEV=0"}
            )
            == []
        )
