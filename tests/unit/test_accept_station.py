"""Unit tests for ``deploy/native/accept_station.py`` (WP-s2-12a).

Exercises the Stage 2 full-stack acceptance check against a fabricated ``--root``
tree with fake ``systemctl``, ``ss``, ``runuser``, a fake ``silvasonic-recorder``
binary, a real SQLite database, and local loopback ``http.server`` instances for
the Station API and Gateway.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import datetime as dt
import grp
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pwd
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_STATION_SCRIPT = _ROOT / "deploy" / "native" / "accept_station.py"
_RECORDER_SCRIPT = _ROOT / "deploy" / "native" / "accept_recorder.py"
_INSTALL_SCRIPT = _ROOT / "deploy" / "native" / "install.py"
_STAGE2_TARGET_SRC = _ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic.target"

# PIDs strictly above Linux's kernel PID_MAX_LIMIT (4_194_304) so fake /proc/<pid>
# entries under --root can never collide with real host processes.
_BASE_FAKE_PID = 5_100_000
_UNIT_PIDS: dict[str, int] = {
    "silvasonic-controller.service": _BASE_FAKE_PID + 1,
    "silvasonic-processor.service": _BASE_FAKE_PID + 2,
    "silvasonic-api.service": _BASE_FAKE_PID + 3,
    "silvasonic-birdnet.service": _BASE_FAKE_PID + 4,
    "silvasonic-bats.service": _BASE_FAKE_PID + 5,
    "silvasonic-fleet-agent.service": _BASE_FAKE_PID + 6,
    "silvasonic-network-helper.service": _BASE_FAKE_PID + 7,
    "caddy.service": _BASE_FAKE_PID + 8,
    "recorder": _BASE_FAKE_PID + 9,
}

_MIB = 1024 * 1024
_DEFAULT_RELEASE_ID = "0.13.0+01234567"
_DEFAULT_INSTANCE_ID = "0869-0389-00000000CAFE"
_DEFAULT_WORKSPACE_NAME = "ultramic-384-evo-cafe"
_DEFAULT_API_START_UTC = dt.datetime(2026, 12, 12, 10, 0, 0, tzinfo=dt.UTC)
_DEFAULT_BCRYPT_HASH = "$2a$14$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234"


def _load_station_module(name: str = "silvasonic_accept_station_test") -> Any:
    """Import ``deploy/native/accept_station.py`` directly by file path."""
    if not _STATION_SCRIPT.is_file():
        raise FileNotFoundError(f"accept_station.py not found at {_STATION_SCRIPT}")
    spec = importlib.util.spec_from_file_location(name, _STATION_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _hash_tree(root: Path) -> dict[str, tuple[str, int, str]]:
    """Snapshot every entry under ``root``: relative path -> (kind_and_digest, mode, target)."""
    snap: dict[str, tuple[str, int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for dname in dirnames:
            p = Path(dirpath) / dname
            rel = dname if rel_dir == "." else f"{rel_dir}/{dname}"
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                snap[rel] = ("symlink", stat.S_IMODE(st.st_mode), os.readlink(p))
            else:
                snap[rel] = ("dir", stat.S_IMODE(st.st_mode), "")
        for fname in filenames:
            p = Path(dirpath) / fname
            rel = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                snap[rel] = ("symlink", stat.S_IMODE(st.st_mode), os.readlink(p))
            else:
                digest = hashlib.sha256(p.read_bytes()).hexdigest()
                snap[rel] = (f"file:{digest}", stat.S_IMODE(st.st_mode), "")
    return snap


def _write_segment(
    workspace: Path,
    *,
    start: dt.datetime,
    seq: int = 0,
    run_id: str = "1a2b3c4d",
    duration_s: int = 10,
    sample_rate_hz: int = 384000,
    processed_enabled: bool = True,
) -> dict[str, Any]:
    """Write one synthetic audio segment and matching journal entry into ``workspace``."""
    ts_slug = start.astimezone(dt.UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    stem = f"{ts_slug}_{duration_s}s_{run_id}_{seq:08d}"
    raw_name = f"{stem}.flac"
    raw_bytes = f"FAKE-RAW-FLAC-{stem}".encode()
    raw_path = workspace / "data" / "raw" / raw_name
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_bytes(raw_bytes)
    files_obj: dict[str, Any] = {
        "raw": {
            "name": raw_name,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "size_bytes": len(raw_bytes),
            "sample_rate_hz": sample_rate_hz,
            "frames": duration_s * sample_rate_hz,
        }
    }
    if processed_enabled:
        proc_bytes = f"FAKE-PROC-FLAC-{stem}".encode()
        proc_path = workspace / "data" / "processed" / raw_name
        proc_path.parent.mkdir(parents=True, exist_ok=True)
        proc_path.write_bytes(proc_bytes)
        files_obj["processed"] = {
            "name": raw_name,
            "sha256": hashlib.sha256(proc_bytes).hexdigest(),
            "size_bytes": len(proc_bytes),
            "sample_rate_hz": 48000,
            "frames": duration_s * 48000,
        }
    entry: dict[str, Any] = {
        "v": 1,
        "segment": stem,
        "run_id": run_id,
        "sequence": seq,
        "started_at": start.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "clock_synced": True,
        "frames_lost_before": 0,
        "files": files_obj,
    }
    day = start.astimezone(dt.UTC).strftime("%Y-%m-%d")
    jfile = workspace / "journal" / f"segments-{day}.jsonl"
    jfile.parent.mkdir(parents=True, exist_ok=True)
    with jfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return entry


def _init_station_db(db_path: Path, *, user_version: int = 5) -> None:
    """Create a real WAL-mode SQLite station database with ``PRAGMA user_version``."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA user_version = {int(user_version)}")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT UNIQUE NOT NULL, deleted_at TEXT)"
        )
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


@dataclasses.dataclass
class _ApiServerState:
    health_status: int = 200
    health_body: Any = dataclasses.field(default_factory=lambda: {"status": "ok"})
    status_code: int = 200
    recording_count: int = 1
    expected_count: int = 1
    logs_status: int = 200
    log_items: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    microphones: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    recordings: list[dict[str, Any]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _GatewayServerState:
    root_status: int = 401
    health_status: int = 401


class _LocalHttpServer:
    """Threaded loopback ``http.server`` wrapper cleanly closed on teardown."""

    def __init__(self, handler_cls: type[http.server.BaseHTTPRequestHandler]) -> None:
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.host, self.port = self._server.server_address[:2]
        self.url = f"http://{self.host}:{self.port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _ss_line(local: str, proc: str, pid: int, fd: int = 7, peer: str = "0.0.0.0:*") -> str:
    """Format one ``ss -H -tlnp`` listener line."""
    return f'LISTEN 0 4096 {local} {peer} users:(("{proc}",pid={pid},fd={fd}))'


def _start_api_server(state: _ApiServerState) -> _LocalHttpServer:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/v1/health":
                self._send_json(state.health_status, state.health_body)
            elif path == "/api/v1/station/status":
                body: dict[str, Any] = {
                    "state": "ok",
                    "time": "2026-12-12T10:05:00Z",
                    "clock": {"synced": True},
                    "uptime_s": 300,
                    "resources": {
                        "cpu_percent": 12.0,
                        "cpu_count": 4,
                        "memory_total_bytes": 4 * 1024 * _MIB,
                        "memory_used_bytes": 512 * _MIB,
                    },
                    "storage": {
                        "total_bytes": 64 * 1024 * _MIB,
                        "used_bytes": 10 * 1024 * _MIB,
                        "free_bytes": 54 * 1024 * _MIB,
                        "used_percent": 15.6,
                    },
                    "recording": {
                        "recording_count": state.recording_count,
                        "expected_count": state.expected_count,
                        "last_segment_at": "2026-12-12T10:04:50Z",
                    },
                    "analysis": {"pending_count": 0},
                    "alerts": {"critical_count": 0, "warning_count": 0},
                    "components": [],
                }
                self._send_json(state.status_code, body)
            elif path == "/api/v1/logs":
                if state.logs_status != 200:
                    self._send_json(
                        state.logs_status,
                        {"code": "log_source_unavailable", "detail": "journald unavailable"},
                    )
                else:
                    self._send_json(200, {"items": state.log_items, "next_cursor": None})
            elif path == "/api/v1/microphones":
                self._send_json(200, {"items": state.microphones, "next_cursor": None})
            elif path == "/api/v1/recordings":
                self._send_json(200, {"items": state.recordings, "next_cursor": None})
            else:
                self._send_json(404, {"code": "not_found"})

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return _LocalHttpServer(_Handler)


def _start_gateway_server(state: _GatewayServerState) -> _LocalHttpServer:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/":
                code = state.root_status
            elif path == "/api/v1/health":
                code = state.health_status
            else:
                code = 404
            body = b'{"status":"ok"}' if code == 200 else b"Unauthorized"
            self.send_response(code)
            if code == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="Silvasonic"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return _LocalHttpServer(_Handler)


@dataclasses.dataclass(frozen=True)
class _RunResult:
    returncode: int
    stdout: str
    stderr: str
    data: dict[str, Any]

    def check(self, name: str) -> dict[str, Any]:
        for item in self.data.get("checks", []):
            if item.get("name") == name:
                return dict(item)
        raise KeyError(f"check {name!r} not found in {self.data.get('checks', [])}")


def _assert_only_check_failed(res: _RunResult, failed_name: str) -> None:
    """Assert exit 1, ``failed_name`` failed, and every other check remained ok."""
    assert res.returncode == 1, (
        f"expected exit 1, got {res.returncode}\nstdout={res.stdout}\nstderr={res.stderr}"
    )
    assert res.data["ok"] is False
    checks = {c["name"]: c for c in res.data["checks"]}
    assert failed_name in checks, f"missing check {failed_name!r} in {sorted(checks)}"
    assert checks[failed_name]["ok"] is False, (
        f"{failed_name} unexpectedly passed: {checks[failed_name]}"
    )
    assert checks[failed_name]["issues"], f"{failed_name} failed without any issues"
    other_failures = {
        name: chk for name, chk in checks.items() if name != failed_name and not chk["ok"]
    }
    assert not other_failures, f"other checks unexpectedly failed: {other_failures}"


class _FakeStage2Station:
    """Complete fabricated Stage 2 station under ``tmp_path`` for end-to-end unit tests."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        release_id: str = _DEFAULT_RELEASE_ID,
        stage: int = 2,
        min_schema_version: int = 5,
        db_user_version: int = 5,
        fleet_enabled: bool = False,
        network_helper_enabled: bool = False,
        include_recorder: bool = True,
        verify_exit_code: int = 0,
        worker_rss_mib: int = 85,
        auto_emit_segment: bool = True,
    ) -> None:
        self.tmp_path = tmp_path
        self._status_written: dict[Path, tuple[str, float]] = {}
        self.root = tmp_path / "root"
        self.root.mkdir(parents=True, exist_ok=True)
        self.release_id = release_id
        self.instance_id = _DEFAULT_INSTANCE_ID
        self.workspace_name = _DEFAULT_WORKSPACE_NAME
        self.recorder_unit = f"silvasonic-recorder@{self.instance_id}.service"
        self.fleet_enabled = fleet_enabled
        self.network_helper_enabled = network_helper_enabled
        self.include_recorder = include_recorder

        self.uid = os.geteuid()
        self.gid = os.getegid()
        self.user = pwd.getpwuid(self.uid).pw_name
        self.group = grp.getgrgid(self.gid).gr_name

        # /etc/silvasonic/{station.env,gateway.env,credentials/*}
        self.etc_dir = self.root / "etc" / "silvasonic"
        self.etc_dir.mkdir(parents=True, exist_ok=True)
        self.station_env_path = self.etc_dir / "station.env"
        self.station_env_path.write_text(
            "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\nSILVASONIC_RUNTIME_PATH=/run/silvasonic\n",
            encoding="utf-8",
        )
        self.station_env_path.chmod(0o640)

        self.gateway_env_path = self.etc_dir / "gateway.env"
        self.gateway_env_path.write_text(
            "SILVASONIC_GATEWAY_USER=admin\n"
            f"SILVASONIC_GATEWAY_PASSWORD_HASH={_DEFAULT_BCRYPT_HASH}\n"
            "SILVASONIC_GATEWAY_ADDRESS=:80\n",
            encoding="utf-8",
        )
        self.gateway_env_path.chmod(0o600)

        self.creds_dir = self.etc_dir / "credentials"
        self.creds_dir.mkdir(parents=True, exist_ok=True)
        self.creds_dir.chmod(0o700)
        self.encryption_key_path = self.creds_dir / "encryption-key"
        self.encryption_key_path.write_text(
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n", encoding="utf-8"
        )
        self.encryption_key_path.chmod(0o600)

        self.fleet_env_path = self.etc_dir / "fleet.env"
        self.fleet_token_path = self.creds_dir / "fleet-token"
        if fleet_enabled:
            self.fleet_env_path.write_text(
                "SILVASONIC_FLEET_SERVER_URL=https://fleet.example.invalid\n",
                encoding="utf-8",
            )
            self.fleet_env_path.chmod(0o640)
            self.fleet_token_path.write_text("sft_test_fleet_token_value\n", encoding="utf-8")
            self.fleet_token_path.chmod(0o600)

        self.network_helper_marker_path = self.etc_dir / "network-helper.enabled"
        if network_helper_enabled:
            self.network_helper_marker_path.write_text(
                "# Enabled by silvasonic install.py set-network-helper\n",
                encoding="utf-8",
            )
            self.network_helper_marker_path.chmod(0o644)

        # /opt/silvasonic/releases/<release_id> + current symlink + managed-host-files.json
        self.release_dir = self.root / "opt" / "silvasonic" / "releases" / release_id
        (self.release_dir / "bin").mkdir(parents=True, exist_ok=True)
        (self.release_dir / "venv" / "bin").mkdir(parents=True, exist_ok=True)
        (self.release_dir / "deploy" / "native" / "stage2" / "systemd").mkdir(
            parents=True, exist_ok=True
        )
        target_text = _STAGE2_TARGET_SRC.read_text(encoding="utf-8")
        rel_target = (
            self.release_dir / "deploy" / "native" / "stage2" / "systemd" / "silvasonic.target"
        )
        rel_target.write_text(target_text, encoding="utf-8")
        host_systemd = self.root / "etc" / "systemd" / "system"
        host_systemd.mkdir(parents=True, exist_ok=True)
        (host_systemd / "silvasonic.target").write_text(target_text, encoding="utf-8")

        self.fake_venv_python = self.release_dir / "venv" / "bin" / "python"
        self.fake_venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_venv_python.chmod(0o755)

        self.fake_recorder_bin = self.release_dir / "bin" / "silvasonic-recorder"
        self.set_recorder_verify_exit(verify_exit_code)

        artifacts: list[dict[str, Any]] = [
            {
                "path": "bin/silvasonic-recorder",
                "kind": "binary",
                "size_bytes": self.fake_recorder_bin.stat().st_size,
                "sha256": hashlib.sha256(self.fake_recorder_bin.read_bytes()).hexdigest(),
                "executable": True,
            }
        ]
        if stage == 2:
            artifacts.append(
                {
                    "path": "venv/bin/python",
                    "kind": "python_env",
                    "size_bytes": self.fake_venv_python.stat().st_size,
                    "sha256": hashlib.sha256(self.fake_venv_python.read_bytes()).hexdigest(),
                    "executable": True,
                }
            )
        manifest: dict[str, Any] = {
            "contract_version": 1,
            "version": release_id.split("+")[0],
            "commit": release_id.split("+")[1] + "0" * 32,
            "built_at": "2026-12-12T09:00:00Z",
            "target_arch": "x86_64",
            "contracts": {"release-manifest": "1.1.0"},
            "artifacts": artifacts,
        }
        if stage == 2:
            manifest["min_schema_version"] = min_schema_version
        (self.release_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )
        (self.root / "opt" / "silvasonic" / "current").symlink_to(f"releases/{release_id}")

        # Ship silvasonic-database-recover.service in the release unit tree (ADR-0056 P2).
        recover_unit_src = (
            _ROOT
            / "deploy"
            / "native"
            / "stage2"
            / "systemd"
            / "silvasonic-database-recover.service"
        )
        (
            self.release_dir
            / "deploy"
            / "native"
            / "stage2"
            / "systemd"
            / "silvasonic-database-recover.service"
        ).write_text(recover_unit_src.read_text(encoding="utf-8"), encoding="utf-8")

        install_state_dir = self.root / "var" / "lib" / "silvasonic-install"
        install_state_dir.mkdir(parents=True, exist_ok=True)
        install_state_dir.chmod(0o700)
        self.managed_state_path = install_state_dir / "managed-host-files.json"
        self.set_stage2_start_pending(False)

        # Data root + database + recorder config + workspace
        self.data_root = self.root / "var" / "lib" / "silvasonic"
        (self.data_root / "config" / "modules").mkdir(parents=True, exist_ok=True)
        (self.data_root / "config" / "recorder").mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_root / "database" / "silvasonic.db"
        _init_station_db(self.db_path, user_version=db_user_version)

        self.workspace = self.data_root / "recorder" / self.workspace_name
        (self.workspace / "data" / "raw").mkdir(parents=True, exist_ok=True)
        (self.workspace / "data" / "processed").mkdir(parents=True, exist_ok=True)
        (self.workspace / "journal").mkdir(parents=True, exist_ok=True)

        self.recorder_config_path = (
            self.data_root / "config" / "recorder" / f"{self.instance_id}.json"
        )
        if include_recorder:
            self.recorder_config_path.write_text(
                json.dumps(
                    {
                        "contract_version": 1,
                        "revision": 1,
                        "instance_id": self.instance_id,
                        "profile_slug": "ultramic_384_evo",
                        "workspace_name": self.workspace_name,
                        "device": {"kind": "alsa", "alsa_device": "hw:0,0"},
                        "audio": {
                            "sample_rate_hz": 384000,
                            "channels": 1,
                            "sample_format": "S16LE",
                        },
                        "processing": {"gain_db": 0.0},
                        "stream": {
                            "raw_enabled": True,
                            "processed_enabled": True,
                            "segment_duration_s": 10,
                        },
                        "output_format": "flac",
                        "heartbeat_interval_s": 10.0,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            self.recorder_config_path.chmod(0o644)

        # Runtime status.json files
        self.runtime_dir = self.root / "run" / "silvasonic"
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        for svc_id, activity in (
            ("controller", "running"),
            ("processor", "running"),
            ("api", "running"),
            ("birdnet", "idle"),
            ("bats", "idle"),
        ):
            self.write_service_status(svc_id, version=release_id, activity=activity)
        if fleet_enabled:
            self.write_service_status("fleet-agent", version=release_id, activity="running")
        if include_recorder:
            self.write_recorder_status(version=release_id)

        # Fake /proc/meminfo (4 GB Pi 5 default matching 448M/512M worker limits below)
        # and /proc/<pid>/{exe,status,cgroup}.
        meminfo_path = self.root / "proc" / "meminfo"
        meminfo_path.parent.mkdir(parents=True, exist_ok=True)
        meminfo_path.write_text(
            "MemTotal:        4126720 kB\nMemFree:          512000 kB\n",
            encoding="utf-8",
        )
        for unit, pid in _UNIT_PIDS.items():
            if unit == "caddy.service":
                self.set_proc(pid, exe=Path("/usr/bin/caddy"), rss_mib=24, cgroup_unit=unit)
            elif unit == "recorder":
                self.set_proc(
                    pid,
                    exe=self.fake_recorder_bin,
                    rss_mib=30,
                    cgroup_unit=self.recorder_unit,
                )
            elif unit in ("silvasonic-birdnet.service", "silvasonic-bats.service"):
                self.set_proc(
                    pid,
                    exe=self.fake_venv_python,
                    rss_mib=worker_rss_mib,
                    cgroup_unit=unit,
                )
            else:
                self.set_proc(pid, exe=self.fake_venv_python, rss_mib=60, cgroup_unit=unit)

        # Fake tools directory (systemctl, ss, runuser)
        self.bin_dir = tmp_path / "fake-bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.systemctl_state_path = tmp_path / "systemctl-state.json"
        self.ss_output_path = tmp_path / "ss-output.txt"
        self.runuser_log_path = tmp_path / "runuser-calls.jsonl"
        self.systemctl_counter_path = tmp_path / "systemctl-counters.json"

        api_start_str = _DEFAULT_API_START_UTC.strftime("%a %Y-%m-%d %H:%M:%S UTC")
        self.systemctl_state: dict[str, Any] = {
            "units": {
                "silvasonic.target": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "active",
                },
                "silvasonic-database-recover.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "exited",
                    "Result": "success",
                    "MainPID": 0,
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": "[not set]",
                    "MemoryHigh": 192 * _MIB,
                },
                "silvasonic-database-migrate.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "exited",
                    "Result": "success",
                    "MainPID": 0,
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": "[not set]",
                    "MemoryHigh": 192 * _MIB,
                },
                "silvasonic-controller.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["silvasonic-controller.service"],
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": 50 * _MIB,
                    "MemoryHigh": 128 * _MIB,
                },
                "silvasonic-processor.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["silvasonic-processor.service"],
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": 70 * _MIB,
                    "MemoryHigh": 208 * _MIB,
                },
                "silvasonic-api.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["silvasonic-api.service"],
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": 80 * _MIB,
                    "MemoryHigh": 192 * _MIB,
                    "ExecMainStartTimestamp": api_start_str,
                    "ActiveEnterTimestamp": api_start_str,
                },
                "silvasonic-birdnet.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["silvasonic-birdnet.service"],
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": worker_rss_mib * _MIB,
                    "MemoryHigh": 448 * _MIB,
                    "MemoryMax": 512 * _MIB,
                },
                "silvasonic-bats.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["silvasonic-bats.service"],
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": worker_rss_mib * _MIB,
                    "MemoryHigh": 448 * _MIB,
                    "MemoryMax": 512 * _MIB,
                },
                "silvasonic-fleet-agent.service": {
                    "active": fleet_enabled,
                    "enabled": True,
                    "ActiveState": "active" if fleet_enabled else "inactive",
                    "SubState": "running" if fleet_enabled else "dead",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["silvasonic-fleet-agent.service"] if fleet_enabled else 0,
                    "NRestarts": 0,
                    "User": self.user,
                    "MemoryCurrent": 40 * _MIB if fleet_enabled else "[not set]",
                    "MemoryHigh": 96 * _MIB,
                },
                "silvasonic-network-helper.service": {
                    "active": network_helper_enabled,
                    "enabled": network_helper_enabled,
                    "ActiveState": "active" if network_helper_enabled else "inactive",
                    "SubState": "running" if network_helper_enabled else "dead",
                    "Result": "success",
                    "MainPID": (
                        _UNIT_PIDS["silvasonic-network-helper.service"]
                        if network_helper_enabled
                        else 0
                    ),
                    "NRestarts": 0,
                    "User": "root",
                    "MemoryCurrent": 32 * _MIB if network_helper_enabled else "[not set]",
                    "MemoryHigh": 96 * _MIB,
                },
                "caddy.service": {
                    "active": True,
                    "enabled": True,
                    "ActiveState": "active",
                    "SubState": "running",
                    "Result": "success",
                    "MainPID": _UNIT_PIDS["caddy.service"],
                    "NRestarts": 0,
                    "User": "caddy",
                    "MemoryCurrent": 24 * _MIB,
                    "MemoryHigh": 48 * _MIB,
                },
            },
            "auto_emit_segment": auto_emit_segment and include_recorder,
            "workspace": str(self.workspace),
            "recorder_unit": self.recorder_unit,
            "bump_nrestarts_unit": None,
        }
        if include_recorder:
            self.systemctl_state["units"][self.recorder_unit] = {
                "active": True,
                "enabled": False,
                "ActiveState": "active",
                "SubState": "running",
                "Result": "success",
                "MainPID": _UNIT_PIDS["recorder"],
                "NRestarts": 0,
                "User": self.user,
                "OOMScoreAdjust": -999,
                "Nice": -10,
                "CPUWeight": 1000,
                "IOWeight": 1000,
                "MemoryCurrent": 48 * _MIB,
                "MemoryHigh": 192 * _MIB,
                "RestartUSec": "2s",
            }
        self.save_systemctl_state()

        self.set_ss_lines(
            [
                _ss_line("127.0.0.1:8000", "python", _UNIT_PIDS["silvasonic-api.service"], fd=7),
                _ss_line("*:80", "caddy", _UNIT_PIDS["caddy.service"], fd=8, peer="*:*"),
            ]
        )
        self._install_fake_binaries()

        # Local loopback HTTP servers for API and Gateway
        self.api_state = _ApiServerState(
            recording_count=1 if include_recorder else 0,
            expected_count=1 if include_recorder else 0,
            log_items=[
                {
                    "time": (_DEFAULT_API_START_UTC + dt.timedelta(seconds=30)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "component_id": "api",
                    "level": "info",
                    "message": "api.started",
                }
            ],
            microphones=(
                [{"id": "mic-0001", "hardware_id": self.instance_id}] if include_recorder else []
            ),
            recordings=[],
        )
        self.gateway_state = _GatewayServerState()
        self.api_server = _start_api_server(self.api_state)
        self.gateway_server = _start_gateway_server(self.gateway_state)

    def close(self) -> None:
        self.api_server.close()
        self.gateway_server.close()

    def set_stage2_start_pending(self, pending: bool) -> None:
        self.managed_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.managed_state_path.write_text(
            json.dumps(
                {
                    "release": self.release_id,
                    "files": ["etc/systemd/system/silvasonic.target"],
                    "reloads_pending": False,
                    "stage2_start_pending": pending,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def set_recorder_verify_exit(self, exit_code: int) -> None:
        self.fake_recorder_bin.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if len(sys.argv) >= 2 and sys.argv[1] == 'verify':\n"
            f"    print(json.dumps({{'ok': {exit_code == 0}, 'checked': len(sys.argv) - 2}}))\n"
            f"    sys.exit({exit_code})\n"
            f"print('silvasonic-recorder {self.release_id}')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        self.fake_recorder_bin.chmod(0o755)

    def set_proc(
        self,
        pid: int,
        *,
        exe: Path,
        rss_mib: int = 50,
        cgroup_unit: str | None = None,
    ) -> None:
        proc_dir = self.root / "proc" / str(pid)
        proc_dir.mkdir(parents=True, exist_ok=True)
        exe_link = proc_dir / "exe"
        if exe_link.exists() or exe_link.is_symlink():
            exe_link.unlink()
        exe_link.symlink_to(str(exe))
        rss_kb = rss_mib * 1024
        (proc_dir / "status").write_text(
            f"Name:\tpython\nPid:\t{pid}\nVmRSS:\t{rss_kb} kB\n",
            encoding="utf-8",
        )
        if cgroup_unit is not None:
            (proc_dir / "cgroup").write_text(
                f"0::/system.slice/{cgroup_unit}\n",
                encoding="utf-8",
            )

    def hold_status_ages(self) -> None:
        """Give each status file the age its test asked for, however long the setup took.

        A file the test has removed or rewritten by hand is left as it is. A run does this by
        itself; a test that compares the tree around a run does it before its first hash and
        runs with ``hold_ages=False``.
        """
        for path, (text, age_s) in list(self._status_written.items()):
            if not path.is_file() or path.read_text(encoding="utf-8") != text:
                continue
            now = time.time() - age_s
            doc = json.loads(text)
            doc["timestamp"] = round(now, 3)
            held = json.dumps(doc)
            path.write_text(held, encoding="utf-8")
            os.utime(path, (now, now))
            self._status_written[path] = (held, age_s)

    def write_service_status(
        self,
        service_id: str,
        *,
        version: str,
        activity: str = "running",
        age_s: float = 1.0,
        interval_s: float = 10.0,
    ) -> Path:
        path = self.runtime_dir / service_id / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time() - age_s
        doc = {
            "contract_version": 1,
            "service": service_id,
            "instance_id": service_id,
            "timestamp": round(now, 3),
            "health": {"status": "ok", "live": True, "components": {}},
            "activity": activity,
            "meta": {"resources": {}},
            "interval_s": interval_s,
            "version": version,
        }
        text = json.dumps(doc)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (now, now))
        self._status_written[path] = (text, age_s)
        return path

    def write_recorder_status(
        self,
        *,
        version: str,
        state: str = "recording",
        age_s: float = 1.0,
    ) -> Path:
        path = self.runtime_dir / self.instance_id / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time() - age_s
        doc = {
            "contract_version": 1,
            "service": "recorder",
            "instance_id": self.instance_id,
            "timestamp": round(now, 3),
            "health": {"status": "ok", "live": True, "components": {}},
            "activity": state,
            "meta": {"resources": {}},
            "interval_s": 10.0,
            "version": version,
            "recorder": {
                "state": state,
                "reason": None,
                "start_count": 1,
                "frames_dropped": 0,
                "segments_promoted": 5,
                "config_revision": 1,
                "profile_slug": "ultramic_384_evo",
                "clock_synchronized": True,
            },
        }
        text = json.dumps(doc)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (now, now))
        self._status_written[path] = (text, age_s)
        return path

    def save_systemctl_state(self) -> None:
        self.systemctl_state_path.write_text(
            json.dumps(self.systemctl_state, indent=2), encoding="utf-8"
        )

    def set_ss_lines(self, lines: list[str]) -> None:
        self.ss_output_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    def _install_fake_binaries(self) -> None:
        systemctl_path = self.bin_dir / "systemctl"
        systemctl_path.write_text(
            f"#!{sys.executable}\n"
            "import datetime as dt, fnmatch, hashlib, json, sys\n"
            "from pathlib import Path\n"
            f"state_path = Path({str(self.systemctl_state_path)!r})\n"
            f"counter_path = Path({str(self.systemctl_counter_path)!r})\n"
            "state = json.loads(state_path.read_text(encoding='utf-8'))\n"
            "units = state.get('units', {})\n"
            "args = sys.argv[1:]\n"
            "if not args:\n"
            "    sys.exit(2)\n"
            "cmd = args[0]\n"
            "if cmd == 'is-active':\n"
            "    unit = args[-1]\n"
            "    info = units.get(unit, {})\n"
            "    if info.get('active'):\n"
            "        print('active')\n"
            "        sys.exit(0)\n"
            "    print(info.get('ActiveState', 'inactive'))\n"
            "    sys.exit(3)\n"
            "if cmd == 'is-enabled':\n"
            "    unit = args[-1]\n"
            "    info = units.get(unit, {})\n"
            "    if info.get('enabled'):\n"
            "        print('enabled')\n"
            "        sys.exit(0)\n"
            "    print('disabled')\n"
            "    sys.exit(1)\n"
            "if cmd == 'list-units':\n"
            "    pattern = args[-1] if args and not args[-1].startswith('-') else '*'\n"
            "    only_active = '--state=active' in args\n"
            "    for uname, info in sorted(units.items()):\n"
            "        if not fnmatch.fnmatch(uname, pattern):\n"
            "            continue\n"
            "        if only_active and not info.get('active'):\n"
            "            continue\n"
            "        st = 'active' if info.get('active') else info.get('ActiveState', 'inactive')\n"
            "        sub = info.get('SubState', 'running' if info.get('active') else 'dead')\n"
            "        print(f'{uname} loaded {st} {sub} Fake unit')\n"
            "    sys.exit(0)\n"
            "if cmd == 'show':\n"
            "    props = []\n"
            "    unit = None\n"
            "    i = 1\n"
            "    while i < len(args):\n"
            "        if args[i] == '-p' and i + 1 < len(args):\n"
            "            props.extend(args[i + 1].split(','))\n"
            "            i += 2\n"
            "        elif args[i].startswith('--'):\n"
            "            i += 1\n"
            "        else:\n"
            "            unit = args[i]\n"
            "            i += 1\n"
            "    info = units.get(unit or '', {})\n"
            "    # Emit one live segment right when accept_recorder snapshots before-state.\n"
            "    if (\n"
            "        state.get('auto_emit_segment')\n"
            "        and unit == state.get('recorder_unit')\n"
            "        and set(props) == {'NRestarts', 'ControlGroup'}\n"
            "    ):\n"
            "        ws = Path(state['workspace'])\n"
            "        start = dt.datetime.now(dt.UTC).replace(microsecond=0)\n"
            "        ts_slug = start.strftime('%Y-%m-%dT%H-%M-%SZ')\n"
            "        stem = f'{ts_slug}_10s_1a2b3c4d_00000001'\n"
            "        raw_name = f'{stem}.flac'\n"
            "        raw_b = f'FAKE-RAW-{stem}'.encode()\n"
            "        proc_b = f'FAKE-PROC-{stem}'.encode()\n"
            "        (ws / 'data' / 'raw' / raw_name).write_bytes(raw_b)\n"
            "        (ws / 'data' / 'processed' / raw_name).write_bytes(proc_b)\n"
            "        raw_info = {\n"
            "            'name': raw_name,\n"
            "            'sha256': hashlib.sha256(raw_b).hexdigest(),\n"
            "            'size_bytes': len(raw_b),\n"
            "            'sample_rate_hz': 384000,\n"
            "            'frames': 3840000,\n"
            "        }\n"
            "        proc_info = {\n"
            "            'name': raw_name,\n"
            "            'sha256': hashlib.sha256(proc_b).hexdigest(),\n"
            "            'size_bytes': len(proc_b),\n"
            "            'sample_rate_hz': 48000,\n"
            "            'frames': 480000,\n"
            "        }\n"
            "        entry = {\n"
            "            'v': 1, 'segment': stem, 'run_id': '1a2b3c4d', 'sequence': 1,\n"
            "            'started_at': start.strftime('%Y-%m-%dT%H:%M:%SZ'),\n"
            "            'clock_synced': True, 'frames_lost_before': 0,\n"
            "            'files': {'raw': raw_info, 'processed': proc_info},\n"
            "        }\n"
            "        jf = ws / 'journal' / f\"segments-{start.strftime('%Y-%m-%d')}.jsonl\"\n"
            "        with jf.open('a', encoding='utf-8') as fh:\n"
            "            fh.write(json.dumps(entry) + '\\n')\n"
            "        state['auto_emit_segment'] = False\n"
            "        state_path.write_text(json.dumps(state, indent=2), encoding='utf-8')\n"
            "    # Support deterministic NRestarts bump on second query of a unit.\n"
            "    bump_unit = state.get('bump_nrestarts_unit')\n"
            "    nrestarts_val = info.get('NRestarts', 0)\n"
            "    if bump_unit and unit == bump_unit and 'NRestarts' in props:\n"
            "        counters = (\n"
            "            json.loads(counter_path.read_text(encoding='utf-8'))\n"
            "            if counter_path.exists()\n"
            "            else {}\n"
            "        )\n"
            "        seen = int(counters.get(unit, 0)) + 1\n"
            "        counters[unit] = seen\n"
            "        counter_path.write_text(json.dumps(counters), encoding='utf-8')\n"
            "        if seen >= 2:\n"
            "            nrestarts_val = int(nrestarts_val) + 1\n"
            "    for p in props:\n"
            "        if p == 'NRestarts':\n"
            "            print(f'NRestarts={nrestarts_val}')\n"
            "        elif p in info:\n"
            "            print(f'{p}={info[p]}')\n"
            "        else:\n"
            "            print(f'{p}=')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        systemctl_path.chmod(0o755)

        ss_path = self.bin_dir / "ss"
        ss_path.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"p = Path({str(self.ss_output_path)!r})\n"
            "sys.stdout.write(p.read_text(encoding='utf-8'))\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        ss_path.chmod(0o755)

        runuser_path = self.bin_dir / "runuser"
        runuser_path.write_text(
            f"#!{sys.executable}\n"
            "import json, subprocess, sys\n"
            "from pathlib import Path\n"
            f"log_path = Path({str(self.runuser_log_path)!r})\n"
            "argv = sys.argv[1:]\n"
            "with log_path.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(argv) + '\\n')\n"
            "if '--' not in argv:\n"
            "    sys.stderr.write('missing -- separator\\n')\n"
            "    sys.exit(2)\n"
            "cmd = argv[argv.index('--') + 1:]\n"
            "proc = subprocess.run(cmd, stdin=sys.stdin, check=False)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        runuser_path.chmod(0o755)

    def default_argv(
        self,
        *,
        include_gateway_url: bool = True,
        extra: list[str] | None = None,
    ) -> list[str]:
        argv = [
            "--root",
            str(self.root),
            "--window",
            "0",
            "--index-grace",
            "600",
            "--api-url",
            self.api_server.url,
        ]
        if include_gateway_url:
            argv.extend(["--gateway-url", self.gateway_server.url])
        if extra:
            argv.extend(extra)
        return argv

    def run_cli(
        self,
        argv: list[str] | None = None,
        *,
        isolated: bool = False,
        hold_ages: bool = True,
    ) -> _RunResult:
        cmd_argv = self.default_argv() if argv is None else argv
        if hold_ages:
            self.hold_status_ages()
        env = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        py_flags = ["-I", "-B"] if isolated else ["-B"]
        proc = subprocess.run(
            [sys.executable, *py_flags, str(_STATION_SCRIPT), *cmd_argv],
            capture_output=True,
            text=True,
            env=env,
            timeout=60.0,
            check=False,
        )
        data = json.loads(proc.stdout)
        assert isinstance(data, dict)
        return _RunResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            data=data,
        )

    def run_inprocess(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mod: Any,
        argv: list[str] | None = None,
        *,
        hold_ages: bool = True,
    ) -> _RunResult:
        cmd_argv = self.default_argv() if argv is None else argv
        if hold_ages:
            self.hold_status_ages()
        monkeypatch.setenv("PATH", f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = mod.main(cmd_argv)
        stdout = out_buf.getvalue()
        stderr = err_buf.getvalue()
        data = json.loads(stdout)
        assert isinstance(data, dict)
        return _RunResult(returncode=rc, stdout=stdout, stderr=stderr, data=data)


@pytest.mark.unit
class TestCleanStackR1:
    """R1: Healthy Stage 2 station passes every check with exit 0."""

    def test_clean_stack_default_fleet_absent_helper_disabled_workers_idle_85_mib(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(
            tmp_path,
            fleet_enabled=False,
            network_helper_enabled=False,
            worker_rss_mib=85,
        )
        try:
            res = station.run_cli()
        finally:
            station.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is True
        assert res.data["release_id"] == _DEFAULT_RELEASE_ID
        assert res.data["stage"] == 2
        names = [c["name"] for c in res.data["checks"]]
        assert names == [
            "units",
            "status_files",
            "listeners",
            "resources",
            "host_files",
            "recorder",
            "api",
            "gateway",
            "database",
            "station_id",
        ]
        assert all(c["ok"] is True for c in res.data["checks"])
        assert res.check("recorder")["result"]["ok"] is True
        assert res.data["totals"]["failed"] == 0
        assert res.data["totals"]["skipped"] == 0

    def test_clean_stack_isolated_python_mode_and_optional_services_enabled(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(
            tmp_path,
            fleet_enabled=True,
            network_helper_enabled=True,
            worker_rss_mib=85,
        )
        try:
            res = station.run_cli(isolated=True)
        finally:
            station.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is True
        assert all(c["ok"] is True for c in res.data["checks"])
        assert "fleet-agent" in res.check("status_files")["services"]
        assert "network-helper" not in res.check("status_files")["services"]
        assert res.check("units")["network_helper"]["checked"] is True

    def test_clean_stack_skip_recorder_reported_explicitly(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is True
        rec_chk = res.check("recorder")
        assert rec_chk["ok"] is True
        assert rec_chk["skipped"] is True
        assert res.data["totals"]["skipped"] == 1

    def test_clean_stack_derives_gateway_url_from_gateway_env(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            gw_addr = f"127.0.0.1:{station.gateway_server.port}"
            station.gateway_env_path.write_text(
                "SILVASONIC_GATEWAY_USER=admin\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH={_DEFAULT_BCRYPT_HASH}\n"
                f"SILVASONIC_GATEWAY_ADDRESS={gw_addr}\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)
            station.set_ss_lines(
                [
                    _ss_line("127.0.0.1:8000", "python", _UNIT_PIDS["silvasonic-api.service"], 7),
                    _ss_line(gw_addr, "caddy", _UNIT_PIDS["caddy.service"], 8),
                ]
            )
            res = station.run_cli(station.default_argv(include_gateway_url=False))
        finally:
            station.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is True


@pytest.mark.unit
class TestNamedFailuresR2:
    """R2: One test per required failure mode asserting exit 1, named check false, others ok."""

    def test_unit_inactive_fails_units_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.systemctl_state["units"]["silvasonic-processor.service"]["active"] = False
            station.systemctl_state["units"]["silvasonic-processor.service"]["ActiveState"] = (
                "inactive"
            )
            station.save_systemctl_state()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "units")

    def test_unit_running_from_another_release_fails_units_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            old_py = (
                station.root
                / "opt"
                / "silvasonic"
                / "releases"
                / "0.12.0+deadbeef"
                / "venv"
                / "bin"
                / "python"
            )
            old_py.parent.mkdir(parents=True, exist_ok=True)
            old_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            station.set_proc(
                _UNIT_PIDS["silvasonic-processor.service"],
                exe=old_py,
                rss_mib=60,
                cgroup_unit="silvasonic-processor.service",
            )
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "units")

    def test_nrestarts_rose_during_window_fails_units_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.systemctl_state["bump_nrestarts_unit"] = "silvasonic-processor.service"
            station.save_systemctl_state()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "units")

    def test_stage2_start_pending_true_fails_units_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.set_stage2_start_pending(True)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "units")

    def test_stale_status_json_fails_status_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.write_service_status("processor", version=station.release_id, age_s=120.0)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "status_files")

    def test_wrong_version_status_json_fails_status_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.write_service_status("processor", version="0.12.0+deadbeef", age_s=1.0)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "status_files")

    def test_api_on_wildcard_0_0_0_0_8000_fails_listeners_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.set_ss_lines(
                [
                    _ss_line("0.0.0.0:8000", "python", _UNIT_PIDS["silvasonic-api.service"], 7),
                    _ss_line("*:80", "caddy", _UNIT_PIDS["caddy.service"], 8, peer="*:*"),
                ]
            )
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "listeners")

    def test_listener_on_6379_fails_listeners_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.set_ss_lines(
                [
                    _ss_line("127.0.0.1:8000", "python", _UNIT_PIDS["silvasonic-api.service"], 7),
                    _ss_line("*:80", "caddy", _UNIT_PIDS["caddy.service"], 8, peer="*:*"),
                    _ss_line("127.0.0.1:6379", "redis-server", 5_999_999, 6),
                ]
            )
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "listeners")

    def test_recorder_oom_score_adjust_not_minus_999_fails_resources_only(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.systemctl_state["units"][station.recorder_unit]["OOMScoreAdjust"] = 0
            station.save_systemctl_state()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "resources")

    def test_memory_current_above_memory_high_fails_resources_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.systemctl_state["units"]["silvasonic-processor.service"]["MemoryCurrent"] = (
                220 * _MIB
            )
            station.save_systemctl_state()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "resources")

    def test_idle_worker_at_101_mib_fails_resources_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path, worker_rss_mib=85)
        try:
            station.set_proc(
                _UNIT_PIDS["silvasonic-birdnet.service"],
                exe=station.fake_venv_python,
                rss_mib=101,
                cgroup_unit="silvasonic-birdnet.service",
            )
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "resources")

    def test_redis_url_in_station_env_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.station_env_path.write_text(
                "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
                "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
                "SILVASONIC_REDIS_URL=redis://127.0.0.1:6379/0\n",
                encoding="utf-8",
            )
            station.station_env_path.chmod(0o640)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")

    def test_token_key_in_station_env_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.station_env_path.write_text(
                "SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
                "SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
                "SILVASONIC_FLEET_TOKEN=should_not_be_here\n",
                encoding="utf-8",
            )
            station.station_env_path.chmod(0o640)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")
        assert "should_not_be_here" not in res.stdout
        assert "should_not_be_here" not in res.stderr

    def test_gateway_env_missing_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_env_path.unlink()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")

    def test_gateway_env_hash_empty_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_env_path.write_text(
                "SILVASONIC_GATEWAY_USER=admin\n"
                "SILVASONIC_GATEWAY_PASSWORD_HASH=\n"
                "SILVASONIC_GATEWAY_ADDRESS=:80\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")

    def test_gateway_env_hash_in_single_quotes_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_env_path.write_text(
                "SILVASONIC_GATEWAY_USER=admin\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH='{_DEFAULT_BCRYPT_HASH}'\n"
                "SILVASONIC_GATEWAY_ADDRESS=:80\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")
        assert _DEFAULT_BCRYPT_HASH not in res.stdout

    def test_gateway_env_mode_0644_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_env_path.chmod(0o644)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")

    def test_credentials_dir_mode_0755_fails_host_files_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.creds_dir.chmod(0o755)
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")

    def test_accept_recorder_child_fails_recorder_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path, verify_exit_code=1)
        try:
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "recorder")
        assert res.check("recorder")["result"]["ok"] is False

    def test_accept_recorder_child_prints_no_json_fails_recorder_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_station_module("silvasonic_accept_station_nojson")
        station = _FakeStage2Station(tmp_path)
        broken_child = tmp_path / "broken_accept_recorder.py"
        broken_child.write_text(
            "import sys\n"
            "sys.stderr.write('line one\\nfinal fatal stderr detail\\n')\n"
            "sys.exit(42)\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(mod, "_ACCEPT_RECORDER_SCRIPT", broken_child)
        try:
            res = station.run_inprocess(monkeypatch, mod)
        finally:
            station.close()
        _assert_only_check_failed(res, "recorder")
        rec_chk = res.check("recorder")
        assert rec_chk["exit_code"] == 42
        assert rec_chk["last_stderr_line"] == "final fatal stderr detail"

    def test_station_status_fewer_recording_than_configs_fails_api_only(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.api_state.recording_count = 0
            station.api_state.expected_count = 1
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "api")

    def test_station_status_expected_above_recording_passes_with_warning(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.api_state.recording_count = 1
            station.api_state.expected_count = 2
            res = station.run_cli()
        finally:
            station.close()
        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is True
        api_chk = res.check("api")
        assert api_chk["ok"] is True
        assert api_chk["warnings"], "expected warning when expected_count > recording_count"
        assert any(
            "expected_count (2)" in w and "recording_count (1)" in w for w in api_chk["warnings"]
        ), api_chk["warnings"]
        assert api_chk["station_status"]["expected_count"] == 2
        assert api_chk["station_status"]["recording_count"] == 1
        assert res.data["totals"]["warnings"] == 1

    def test_logs_503_fails_api_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.api_state.logs_status = 503
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "api")

    def test_gateway_200_without_credentials_fails_gateway_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_state.root_status = 200
            station.gateway_state.health_status = 200
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "gateway")

    def test_database_user_version_below_min_schema_version_fails_database_only(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path, min_schema_version=5, db_user_version=4)
        try:
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "database")

    def test_database_owned_by_root_fails_database_only_without_crashing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_station_module("silvasonic_accept_station_rootdb")
        station = _FakeStage2Station(tmp_path)
        real_lstat = os.lstat

        def _fake_lstat(path: Any, *, dir_fd: int | None = None) -> os.stat_result:
            st = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is None and Path(path) == station.db_path:
                fields = list(st)
                fields[4] = 0  # st_uid = 0 (root)
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(os, "lstat", _fake_lstat)
        try:
            res = station.run_inprocess(monkeypatch, mod)
        finally:
            station.close()
        _assert_only_check_failed(res, "database")
        assert "root" in " ".join(res.check("database")["issues"]).lower()


@pytest.mark.unit
class TestReadOnlyAndSecretFreeR3:
    """R3: Zero mutations under --root and zero secret leaks to stdout or stderr."""

    def test_root_tree_hash_identical_for_passing_and_failing_runs(self, tmp_path: Path) -> None:
        # Passing run (--skip-recorder so no fake recorder thread writes segments to --root).
        station_ok = _FakeStage2Station(
            tmp_path / "ok_case",
            include_recorder=False,
            auto_emit_segment=False,
        )
        try:
            station_ok.hold_status_ages()
            before_ok = _hash_tree(station_ok.root)
            res_ok = station_ok.run_cli(
                station_ok.default_argv(extra=["--skip-recorder"]), hold_ages=False
            )
            after_ok = _hash_tree(station_ok.root)
        finally:
            station_ok.close()

        assert res_ok.returncode == 0, f"stdout={res_ok.stdout}\nstderr={res_ok.stderr}"
        assert after_ok == before_ok
        assert not (station_ok.db_path.parent / "silvasonic.db-wal").exists()
        assert not (station_ok.db_path.parent / "silvasonic.db-shm").exists()

        # Failing run (with real accept_recorder.py running and failing on zero live segments,
        # plus multiple host/gateway/database failures — still strictly read-only).
        station_fail = _FakeStage2Station(
            tmp_path / "fail_case",
            include_recorder=True,
            auto_emit_segment=False,
            db_user_version=3,
        )
        try:
            station_fail.gateway_state.root_status = 200
            station_fail.hold_status_ages()
            before_fail = _hash_tree(station_fail.root)
            res_fail = station_fail.run_cli(hold_ages=False)
            after_fail = _hash_tree(station_fail.root)
        finally:
            station_fail.close()

        assert res_fail.returncode == 1
        assert after_fail == before_fail
        assert not (station_fail.db_path.parent / "silvasonic.db-wal").exists()
        assert not (station_fail.db_path.parent / "silvasonic.db-shm").exists()

    def test_secrets_never_appear_in_passing_failing_or_injected_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_station_module("silvasonic_accept_station_secrets")
        gw_user_marker = "MARKER_GW_USER_998877"
        gw_hash_marker = "$2a$14$MARKERHASHVALUE99887766554433221100AABBCCDD"
        enc_key_marker = "MARKER_ENCRYPTION_KEY_99887766554433221100="
        fleet_tok_marker = "sft_MARKER_FLEET_TOKEN_9988776655"
        markers = (gw_user_marker, gw_hash_marker, enc_key_marker, fleet_tok_marker)

        station = _FakeStage2Station(tmp_path, fleet_enabled=True)
        try:
            station.gateway_env_path.write_text(
                f"SILVASONIC_GATEWAY_USER={gw_user_marker}\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH={gw_hash_marker}\n"
                "SILVASONIC_GATEWAY_ADDRESS=:80\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)
            station.encryption_key_path.write_text(enc_key_marker + "\n", encoding="utf-8")
            station.encryption_key_path.chmod(0o600)
            station.fleet_token_path.write_text(fleet_tok_marker + "\n", encoding="utf-8")
            station.fleet_token_path.chmod(0o600)

            # 1. Passing run
            res_pass = station.run_cli()
            assert res_pass.returncode == 0
            for m in markers:
                assert m not in res_pass.stdout
                assert m not in res_pass.stderr

            # 2. Failing run (quoted hash + bad mode + bad gateway)
            station.gateway_env_path.write_text(
                f"SILVASONIC_GATEWAY_USER={gw_user_marker}\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH='{gw_hash_marker}'\n"
                "SILVASONIC_GATEWAY_ADDRESS=:80\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o644)
            station.gateway_state.root_status = 200
            res_fail = station.run_cli()
            assert res_fail.returncode == 1
            for m in markers:
                assert m not in res_fail.stdout
                assert m not in res_fail.stderr

            # 3. Injected exception literally carrying all marker values + Authorization header
            def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                raise RuntimeError(
                    f"unexpected boom user={gw_user_marker} hash={gw_hash_marker} "
                    f"enc={enc_key_marker} fleet={fleet_tok_marker} "
                    "Authorization: Bearer SECRET_BEARER_MARKER_12345"
                )

            monkeypatch.setattr(mod, "_check_gateway", _boom)
            res_exc = station.run_inprocess(monkeypatch, mod)
            assert res_exc.returncode == 1
            assert res_exc.data["ok"] is False
            for m in (*markers, "SECRET_BEARER_MARKER_12345"):
                assert m not in res_exc.stdout
                assert m not in res_exc.stderr
        finally:
            station.close()


@pytest.mark.unit
class TestBoundaryAndExitsR4:
    """R4: Outermost exception boundary, JSON usage exit 2, Stage 1 / no-current exit 3."""

    def test_injected_exception_in_check_returns_json_with_completed_checks_exit_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_station_module("silvasonic_accept_station_boundary")
        station = _FakeStage2Station(tmp_path)

        def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("injected failure inside api check")

        monkeypatch.setattr(mod, "_check_api", _boom)
        try:
            res = station.run_inprocess(monkeypatch, mod)
        finally:
            station.close()

        assert res.returncode == 1
        assert res.data["ok"] is False
        assert res.data["error_type"] == "RuntimeError"
        assert "injected failure inside api check" in res.data["error"]
        completed_names = [c["name"] for c in res.data["checks"]]
        assert completed_names == [
            "units",
            "status_files",
            "listeners",
            "resources",
            "host_files",
            "recorder",
        ]
        assert "Traceback" in res.stderr

    def test_usage_error_emits_one_json_object_and_exits_2(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            res = station.run_cli(["--unknown-flag-xyz"])
        finally:
            station.close()

        assert res.returncode == 2
        assert res.data["ok"] is False
        assert res.data["exit_code"] == 2
        assert res.data["checks"] == []

    def test_negative_window_emits_usage_json_and_exits_2(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            res = station.run_cli(["--root", str(station.root), "--window", "-5"])
        finally:
            station.close()

        assert res.returncode == 2
        assert res.data["ok"] is False
        assert res.data["exit_code"] == 2

    def test_stage1_root_exits_3_and_runs_no_checks(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path, stage=1)
        try:
            res = station.run_cli()
        finally:
            station.close()

        assert res.returncode == 3
        assert res.data["ok"] is False
        assert res.data["stage"] == 1
        assert res.data["checks"] == []

    def test_missing_current_symlink_exits_3_and_runs_no_checks(self, tmp_path: Path) -> None:
        empty_root = tmp_path / "empty-root"
        empty_root.mkdir(parents=True)
        station = _FakeStage2Station(tmp_path / "helper", include_recorder=False)
        try:
            res = station.run_cli(["--root", str(empty_root), "--window", "0"])
        finally:
            station.close()

        assert res.returncode == 3
        assert res.data["ok"] is False
        assert res.data["checks"] == []


@pytest.mark.unit
class TestAdditionalInvariants:
    """Extra edge-case coverage: runuser SQLite delegation, stale logs, fleet/migrate checks."""

    def test_sqlite_read_delegates_via_runuser_when_euid_differs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_station_module("silvasonic_accept_station_runuser")
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        monkeypatch.setattr(os, "geteuid", lambda: 0)

        def _forbid_direct_connect(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("root must never call sqlite3.connect directly")

        monkeypatch.setattr(sqlite3, "connect", _forbid_direct_connect)
        # Under faked euid==0, also simulate root:root ownership on root-owned etc files
        # while keeping data_root and db_path non-root.
        real_lstat = os.lstat
        root_owned_paths = {
            station.station_env_path,
            station.gateway_env_path,
            station.creds_dir,
            station.encryption_key_path,
            station.managed_state_path.parent,
        }

        def _fake_lstat(path: Any, *, dir_fd: int | None = None) -> os.stat_result:
            st = real_lstat(path, dir_fd=dir_fd)
            if dir_fd is None and Path(path) in root_owned_paths:
                fields = list(st)
                fields[4] = 0  # uid=0
                if Path(path) != station.station_env_path:
                    fields[5] = 0  # gid=0 (station.env keeps data_root group)
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(os, "lstat", _fake_lstat)
        try:
            res = station.run_inprocess(
                monkeypatch, mod, station.default_argv(extra=["--skip-recorder"])
            )
        finally:
            station.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.check("database")["ok"] is True
        assert res.check("database")["user_version"] == 5
        assert station.runuser_log_path.is_file()
        calls = [
            json.loads(line)
            for line in station.runuser_log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(call[:2] == ["-u", station.user] for call in calls), calls

    def test_logs_only_older_than_api_unit_start_fails_api_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.api_state.log_items = [
                {
                    "time": (_DEFAULT_API_START_UTC - dt.timedelta(minutes=5)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "component_id": "api",
                    "level": "info",
                    "message": "old line before restart",
                }
            ]
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "api")

    def test_database_migrate_failed_result_fails_units_only(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.systemctl_state["units"]["silvasonic-database-migrate.service"]["Result"] = (
                "exit-code"
            )
            station.save_systemctl_state()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "units")

    def test_fleet_env_present_without_fleet_token_fails_host_files_only(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path, fleet_enabled=True)
        try:
            station.fleet_token_path.unlink()
            res = station.run_cli()
        finally:
            station.close()
        _assert_only_check_failed(res, "host_files")


@pytest.mark.unit
class TestReview1Findings:
    """Reproducers for Review 1 code findings (F1, F2(b), F3, F4, F5, F6, F8)."""

    def test_f1_documented_isolated_invocation_writes_no_pycache_beside_scripts(
        self, tmp_path: Path
    ) -> None:
        # Copy the three scripts into a clean release-like directory and invoke
        # `python3 -I` (no `-B`, no PYTHONDONTWRITEBYTECODE) on Stage 1 and Stage 2 roots.
        script_dir = tmp_path / "opt_release" / "deploy" / "native"
        script_dir.mkdir(parents=True)
        for src in (_STATION_SCRIPT, _RECORDER_SCRIPT, _INSTALL_SCRIPT):
            dst = script_dir / src.name
            shutil.copy2(src, dst)

        stage1 = _FakeStage2Station(tmp_path / "s1", stage=1, include_recorder=False)
        stage2 = _FakeStage2Station(tmp_path / "s2", include_recorder=False)
        try:
            clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
            clean_env["PATH"] = f"{stage2.bin_dir}{os.pathsep}{clean_env.get('PATH', '')}"

            proc_s1 = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(script_dir / "accept_station.py"),
                    "--root",
                    str(stage1.root),
                ],
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=60.0,
                check=False,
            )
            assert proc_s1.returncode == 3
            assert list(script_dir.rglob("__pycache__")) == []
            assert list(script_dir.rglob("*.pyc")) == []

            proc_s2 = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(script_dir / "accept_station.py"),
                    *stage2.default_argv(extra=["--skip-recorder"]),
                ],
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=60.0,
                check=False,
            )
            assert proc_s2.returncode == 0, f"stdout={proc_s2.stdout}\nstderr={proc_s2.stderr}"
            assert list(script_dir.rglob("__pycache__")) == []
            assert list(script_dir.rglob("*.pyc")) == []
        finally:
            stage1.close()
            stage2.close()

    def test_f2b_nonempty_wal_without_shm_reads_committed_version_and_creates_no_shm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Build a WAL database where PRAGMA user_version=5 is committed ONLY in the
        # uncheckpointed -wal file (main DB still has user_version=3), then copy only
        # db + -wal (NO -shm) into the fake station's database directory.
        src_dir = tmp_path / "wal_src"
        src_dir.mkdir()
        src_db = src_dir / "silvasonic.db"
        writer = sqlite3.connect(src_db)
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA user_version = 3")
        writer.execute("CREATE TABLE t (x INTEGER)")
        writer.commit()
        reader = sqlite3.connect(src_db)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM t").fetchall()
        writer.execute("PRAGMA user_version = 5")
        writer.commit()
        db_bytes = src_db.read_bytes()
        wal_bytes = Path(f"{src_db}-wal").read_bytes()
        reader.close()
        writer.close()
        assert len(wal_bytes) > 0

        station = _FakeStage2Station(
            tmp_path / "station",
            min_schema_version=5,
            db_user_version=3,
            include_recorder=False,
        )
        try:
            station.db_path.write_bytes(db_bytes)
            wal_path = Path(f"{station.db_path}-wal")
            shm_path = Path(f"{station.db_path}-shm")
            wal_path.write_bytes(wal_bytes)
            if shm_path.exists():
                shm_path.unlink()

            station.hold_status_ages()
            before = _hash_tree(station.root)
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]), hold_ages=False)
            after = _hash_tree(station.root)
            assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
            assert res.check("database")["user_version"] == 5
            assert not shm_path.exists()
            assert after == before

            # Also verify the delegated runuser branch (euid=0 != db_uid) creates no -shm.
            mod = _load_station_module("silvasonic_accept_station_f2b_runuser")
            monkeypatch.setattr(os, "geteuid", lambda: 0)
            real_lstat = os.lstat
            root_owned = {
                station.station_env_path,
                station.gateway_env_path,
                station.creds_dir,
                station.encryption_key_path,
                station.managed_state_path.parent,
            }

            def _fake_lstat(path: Any, *, dir_fd: int | None = None) -> os.stat_result:
                st = real_lstat(path, dir_fd=dir_fd)
                if dir_fd is None and Path(path) in root_owned:
                    fields = list(st)
                    fields[4] = 0
                    if Path(path) != station.station_env_path:
                        fields[5] = 0
                    return os.stat_result(fields)
                return st

            monkeypatch.setattr(os, "lstat", _fake_lstat)
            res_root = station.run_inprocess(
                monkeypatch, mod, station.default_argv(extra=["--skip-recorder"]), hold_ages=False
            )
            assert res_root.returncode == 0, f"stdout={res_root.stdout}\nstderr={res_root.stderr}"
            assert res_root.check("database")["user_version"] == 5
            assert not shm_path.exists()
            assert _hash_tree(station.root) == before
        finally:
            station.close()

    def test_f3_json_boundary_works_without_sibling_install_module(self, tmp_path: Path) -> None:
        alone_dir = tmp_path / "alone"
        alone_dir.mkdir()
        lone_script = alone_dir / "accept_station.py"
        shutil.copy2(_STATION_SCRIPT, lone_script)
        empty_root = tmp_path / "empty_root"
        empty_root.mkdir()

        # Usage error must still emit one JSON object and exit 2 without install.py.
        p_usage = subprocess.run(
            [sys.executable, "-I", "-B", str(lone_script), "--bogus-unknown-opt"],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        assert p_usage.returncode == 2, f"stdout={p_usage.stdout}\nstderr={p_usage.stderr}"
        usage_doc = json.loads(p_usage.stdout)
        assert usage_doc["ok"] is False
        assert usage_doc["exit_code"] == 2
        assert usage_doc["checks"] == []

        # Missing current symlink must still emit one JSON object and exit 3 without install.py.
        p_empty = subprocess.run(
            [sys.executable, "-I", "-B", str(lone_script), "--root", str(empty_root)],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        assert p_empty.returncode == 3, f"stdout={p_empty.stdout}\nstderr={p_empty.stderr}"
        empty_doc = json.loads(p_empty.stdout)
        assert empty_doc["ok"] is False
        assert empty_doc["exit_code"] == 3
        assert empty_doc["checks"] == []

        # Stage 2 root with missing sibling module must return JSON exit 1 (not raw traceback).
        station = _FakeStage2Station(tmp_path / "s2", include_recorder=False)
        try:
            p_s2 = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(lone_script),
                    *station.default_argv(extra=["--skip-recorder"]),
                ],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            assert p_s2.returncode == 1, f"stdout={p_s2.stdout}\nstderr={p_s2.stderr}"
            s2_doc = json.loads(p_s2.stdout)
            assert s2_doc["ok"] is False
            assert s2_doc["error_type"] == "RuntimeError"
        finally:
            station.close()

    def test_f4_non_utf8_gateway_env_fails_host_files_only_and_runs_all_checks(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_env_path.write_bytes(
                b"SILVASONIC_GATEWAY_USER=admin\nSILVASONIC_GATEWAY_PASSWORD_HASH=\xff\xfeinvalid\n"
            )
            station.gateway_env_path.chmod(0o600)
            res = station.run_cli()
        finally:
            station.close()

        _assert_only_check_failed(res, "host_files")
        assert len(res.data["checks"]) == 10

    def test_f4_non_utf8_station_env_fails_host_files_only_and_runs_all_checks(
        self, tmp_path: Path
    ) -> None:
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            station.station_env_path.write_bytes(
                b"SILVASONIC_DATA_ROOT=/var/lib/silvasonic\n"
                b"SILVASONIC_RUNTIME_PATH=/run/silvasonic\n"
                b"# bad byte \xff\n"
            )
            station.station_env_path.chmod(0o640)
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()

        _assert_only_check_failed(res, "host_files")
        assert len(res.data["checks"]) == 10

    def test_f5_gateway_ip_literal_with_caddy_wildcard_bind_passes_listeners(
        self, tmp_path: Path
    ) -> None:
        # Caddyfile has no `bind` directive, so an IP-literal site address like
        # 127.0.0.1:<port> still listens on the wildcard socket *:<port>.
        station = _FakeStage2Station(tmp_path)
        try:
            gw_port = station.gateway_server.port
            station.gateway_env_path.write_text(
                "SILVASONIC_GATEWAY_USER=admin\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH={_DEFAULT_BCRYPT_HASH}\n"
                f"SILVASONIC_GATEWAY_ADDRESS=127.0.0.1:{gw_port}\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)
            station.set_ss_lines(
                [
                    _ss_line("127.0.0.1:8000", "python", _UNIT_PIDS["silvasonic-api.service"], 7),
                    _ss_line(
                        f"*:{gw_port}",
                        "caddy",
                        _UNIT_PIDS["caddy.service"],
                        8,
                        peer="*:*",
                    ),
                ]
            )
            res = station.run_cli(station.default_argv(include_gateway_url=False))
        finally:
            station.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.check("listeners")["ok"] is True

    def test_f6_non_secret_gateway_user_does_not_mangle_diagnostics(self, tmp_path: Path) -> None:
        station = _FakeStage2Station(tmp_path)
        try:
            station.gateway_env_path.write_text(
                "SILVASONIC_GATEWAY_USER=processor\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH={_DEFAULT_BCRYPT_HASH}\n"
                "SILVASONIC_GATEWAY_ADDRESS=:80\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)
            station.write_service_status("processor", version=station.release_id, age_s=120.0)
            res = station.run_cli()
        finally:
            station.close()

        _assert_only_check_failed(res, "status_files")
        issues_joined = " ".join(res.check("status_files")["issues"])
        assert "processor: status is stale" in issues_joined
        assert "<REDACTED>" not in res.stdout
        assert _DEFAULT_BCRYPT_HASH not in res.stdout

    def test_f8_boundary_retains_completed_recorder_check_on_early_check_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_station_module("silvasonic_accept_station_f8_boundary")
        station = _FakeStage2Station(tmp_path)

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("injected failure inside units check")

        monkeypatch.setattr(mod, "_check_units", _boom)
        try:
            res = station.run_inprocess(monkeypatch, mod)
        finally:
            station.close()

        assert res.returncode == 1
        assert res.data["ok"] is False
        assert res.data["error_type"] == "RuntimeError"
        completed_names = [c["name"] for c in res.data["checks"]]
        assert "recorder" in completed_names
        assert res.check("recorder")["ok"] is True

    def test_f2a_old_journal_line_with_closed_wal_db_creates_no_sidecars_even_when_api_down(
        self, tmp_path: Path
    ) -> None:
        # Proves F2(a): accept_station.py always passes --api-url to accept_recorder.py,
        # so even with a cleanly closed WAL DB and a journal line older than --index-grace
        # (and even when the API is down), neither accept_station nor the A6 child creates
        # -wal or -shm sidecars.
        station = _FakeStage2Station(tmp_path, include_recorder=True, auto_emit_segment=False)
        try:
            old_start = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(hours=2)
            _write_segment(station.workspace, start=old_start, seq=0)
            station.api_state.recordings = [
                {
                    "microphone_id": "mic-0001",
                    "started_at": old_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            ]
            wal_path = Path(f"{station.db_path}-wal")
            shm_path = Path(f"{station.db_path}-shm")
            assert not wal_path.exists()
            assert not shm_path.exists()

            # 1. With API up: child uses source="api", indexed passes, zero sidecars created.
            station.hold_status_ages()
            before_up = _hash_tree(station.root)
            res_up = station.run_cli(hold_ages=False)
            after_up = _hash_tree(station.root)
            assert after_up == before_up
            assert not wal_path.exists()
            assert not shm_path.exists()
            child_checks = {c["name"]: c for c in res_up.check("recorder")["result"]["checks"]}
            assert child_checks["indexed"]["source"] == "api"
            assert child_checks["indexed"]["checked"] == 1
            assert child_checks["indexed"]["ok"] is True

            # 2. With API down (stopped stack): child still uses source="api" (never falls back
            # to SQLite), fails indexed cleanly, and creates zero -wal/-shm sidecars.
            dead_api_url = station.api_server.url
            station.api_server.close()
            station.hold_status_ages()
            before_down = _hash_tree(station.root)
            res_down = station.run_cli(
                [
                    "--root",
                    str(station.root),
                    "--window",
                    "0",
                    "--index-grace",
                    "600",
                    "--api-url",
                    dead_api_url,
                    "--gateway-url",
                    station.gateway_server.url,
                ],
                hold_ages=False,
            )
            after_down = _hash_tree(station.root)
            assert res_down.returncode == 1
            assert after_down == before_down
            assert not wal_path.exists()
            assert not shm_path.exists()
            child_checks_down = {
                c["name"]: c for c in res_down.check("recorder")["result"]["checks"]
            }
            assert child_checks_down["indexed"]["source"] == "api"
            assert child_checks_down["indexed"]["checked"] == 1
            assert child_checks_down["indexed"]["ok"] is False
        finally:
            station.gateway_server.close()
            with contextlib.suppress(Exception):
                station.api_server.close()

    def test_f7_stage1_and_missing_current_invoke_no_tools_or_http(self, tmp_path: Path) -> None:
        # Proves F7 behaviourally: exit 3 runs no check — zero calls to systemctl, ss,
        # runuser, and zero HTTP requests to API or Gateway.
        call_log = tmp_path / "tool-calls.log"
        bin_dir = tmp_path / "spy-bin"
        bin_dir.mkdir()
        for tool in ("systemctl", "ss", "runuser"):
            script = bin_dir / tool
            script.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"with Path({str(call_log)!r}).open('a', encoding='utf-8') as fh:\n"
                f"    fh.write({tool!r} + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            script.chmod(0o755)

        http_hits: list[str] = []

        class _SpyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                http_hits.append(self.path)
                self.send_response(500)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return

        spy_srv = _LocalHttpServer(_SpyHandler)
        stage1 = _FakeStage2Station(tmp_path / "s1", stage=1, include_recorder=False)
        empty_root = tmp_path / "empty_root"
        empty_root.mkdir()
        try:
            env = {
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            for target_root in (stage1.root, empty_root):
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(_STATION_SCRIPT),
                        "--root",
                        str(target_root),
                        "--window",
                        "0",
                        "--api-url",
                        spy_srv.url,
                        "--gateway-url",
                        spy_srv.url,
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30.0,
                    check=False,
                )
                assert proc.returncode == 3, f"stdout={proc.stdout}\nstderr={proc.stderr}"
                doc = json.loads(proc.stdout)
                assert doc["ok"] is False
                assert doc["checks"] == []

            assert not call_log.exists() or call_log.read_text(encoding="utf-8") == ""
            assert http_hits == []
        finally:
            spy_srv.close()
            stage1.close()


@pytest.mark.unit
class TestS11cAcceptReviewFixes:
    """WP-s11c: C5 and A1-A4 regressions for deploy/native/accept_station.py."""

    @pytest.mark.parametrize(
        ("label", "raw_bytes"),
        [
            ("truncated_json", b'{"files": ['),
            ("list_instead_of_object", b'["etc/systemd/system/silvasonic.target"]'),
            ("missing_files_key", b'{"stage2_start_pending": false}'),
            ("wrong_type_pending", b'{"files": [], "stage2_start_pending": "yes"}'),
            ("invalid_utf8", b"\xff\xfe\x00"),
        ],
    )
    def test_c5_l2_corrupt_managed_host_files_fails_units_only_and_keeps_all_9_checks(
        self, tmp_path: Path, label: str, raw_bytes: bytes
    ) -> None:
        """C5 (accept L2): corrupt managed-host-files.json fails units with path, never aborts."""
        station = _FakeStage2Station(tmp_path / label, include_recorder=False)
        try:
            station.managed_state_path.write_bytes(raw_bytes)
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()

        _assert_only_check_failed(res, "units")
        assert len(res.data["checks"]) == 10
        units_issues = " ".join(res.check("units")["issues"])
        assert str(station.managed_state_path) in units_issues, units_issues

    def test_a1_l1_toctou_race_when_sidecars_vanish_creates_zero_wal_or_shm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1 (L1): sidecar TOCTOU race never causes sqlite3 to create -wal or -shm."""
        mod = _load_station_module("accept_station_a1_race")
        db_dir = tmp_path / "database"
        db_dir.mkdir()
        db_path = db_dir / "silvasonic.db"
        _init_station_db(db_path, user_version=5)
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db"]

        # Simulate L1 race: lstat reports both -wal and -shm present right before connect,
        # while the real directory contains only silvasonic.db.
        real_lstat = os.lstat
        db_st = real_lstat(db_path)
        wal_str = f"{db_path}-wal"
        shm_str = f"{db_path}-shm"

        def _racy_lstat(path: os.PathLike[str] | str, *args: Any, **kwargs: Any) -> os.stat_result:
            if os.fspath(path) in (wal_str, shm_str):
                return db_st
            return real_lstat(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", _racy_lstat)
        ver, _, err = mod._read_sqlite_user_version_ro(db_path)
        monkeypatch.undo()

        assert err is None, err
        assert ver == 5
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db"]

        # Same TOCTOU race against the delegated runuser helper script.
        helper_runner = (
            "import os\n"
            f"wal_str = {wal_str!r}\n"
            f"shm_str = {shm_str!r}\n"
            f"db_st = os.lstat({str(db_path)!r})\n"
            "real_lstat = os.lstat\n"
            "def _racy_lstat(p, *a, **kw):\n"
            "    return db_st if os.fspath(p) in (wal_str, shm_str) else real_lstat(p, *a, **kw)\n"
            "os.lstat = _racy_lstat\n"
            f"exec({mod._SQLITE_USER_VERSION_NO_SHM_HELPER!r}, {{}})\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", helper_runner],
            input=json.dumps({"db_path": str(db_path)}),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.strip()) == {"user_version": 5}
        assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db"]

    def test_a1_l1_directory_listing_unchanged_with_and_without_active_writer(
        self, tmp_path: Path
    ) -> None:
        """A1: database directory listing is identical before & after with/without a writer."""
        mod = _load_station_module("accept_station_a1_writer")
        station = _FakeStage2Station(
            tmp_path / "writer_case",
            include_recorder=False,
            min_schema_version=5,
            db_user_version=5,
        )
        db_dir = station.db_path.parent
        try:
            # 1. Closed WAL DB (no writer): listing stays ['silvasonic.db'].
            before_closed = sorted(p.name for p in db_dir.iterdir())
            assert before_closed == ["silvasonic.db"]
            res_closed = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            after_closed = sorted(p.name for p in db_dir.iterdir())
            assert res_closed.returncode == 0, res_closed.stdout
            assert res_closed.check("database")["user_version"] == 5
            assert after_closed == before_closed

            # 2. Active writer holding DB open with uncheckpointed user_version=6 in WAL
            #    plus an open uncommitted write transaction.
            writer = sqlite3.connect(station.db_path, isolation_level=None)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("PRAGMA user_version = 6")
                writer.execute("CREATE TABLE IF NOT EXISTS probe (v INTEGER)")
                writer.execute("INSERT INTO probe VALUES (1)")
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("INSERT INTO probe VALUES (2)")

                before_open = sorted(p.name for p in db_dir.iterdir())
                assert "silvasonic.db-wal" in before_open
                assert "silvasonic.db-shm" in before_open

                ver_open, _, err_open = mod._read_sqlite_user_version_ro(station.db_path)
                after_open = sorted(p.name for p in db_dir.iterdir())
                assert err_open is None, err_open
                assert ver_open == 6
                assert after_open == before_open

                writer.execute("COMMIT")
            finally:
                writer.close()

            # 3. After writer closes cleanly, sidecars are gone and check creates none.
            #    With manifest head still 5, DB user_version=6 fails equality (R5) without sidecars;
            #    once the manifest head matches 6, acceptance passes cleanly without sidecars.
            before_post = sorted(p.name for p in db_dir.iterdir())
            assert before_post == ["silvasonic.db"]
            res_mismatch = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_mismatch, "database")
            assert res_mismatch.check("database")["user_version"] == 6
            assert sorted(p.name for p in db_dir.iterdir()) == before_post

            mf_path = station.release_dir / "manifest.json"
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            mf["min_schema_version"] = 6
            mf_path.write_text(json.dumps(mf, indent=2), encoding="utf-8")

            res_post = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            after_post = sorted(p.name for p in db_dir.iterdir())
            assert res_post.returncode == 0, res_post.stdout
            assert res_post.check("database")["user_version"] == 6
            assert after_post == before_post
        finally:
            station.close()

    def test_a2_l3_hotplugged_recorder_warns_while_disappeared_recorder_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A2 (L3): hot-plugged Recorder warns naming unit; vanished Recorder fails units."""
        mod = _load_station_module("accept_station_a2")

        # Case 1: Recorder plugged in during the observation window -> warning, ok=True.
        st_hot = _FakeStage2Station(tmp_path / "hotplug", include_recorder=True)
        try:
            hot_unit = st_hot.recorder_unit
            call_count = {"n": 0}

            def _list_hotplug() -> tuple[list[str], str | None]:
                call_count["n"] += 1
                if call_count["n"] == 1:
                    return [], None
                return [hot_unit], None

            monkeypatch.setattr(mod, "_systemctl_list_active_recorders", _list_hotplug)
            res_hot = st_hot.run_inprocess(
                monkeypatch, mod, st_hot.default_argv(extra=["--skip-recorder"])
            )
        finally:
            monkeypatch.undo()
            st_hot.close()

        assert res_hot.returncode == 0, f"stdout={res_hot.stdout}\nstderr={res_hot.stderr}"
        assert res_hot.data["ok"] is True
        units_hot = res_hot.check("units")
        assert units_hot["ok"] is True
        assert units_hot["issues"] == []
        assert any(hot_unit in w for w in units_hot.get("warnings", [])), units_hot
        assert res_hot.data["totals"]["warnings"] >= 1

        # Case 2: Recorder active at start and gone at end -> units fails.
        st_gone = _FakeStage2Station(tmp_path / "gone", include_recorder=True)
        try:
            gone_unit = st_gone.recorder_unit
            call_count2 = {"n": 0}

            def _list_vanished() -> tuple[list[str], str | None]:
                call_count2["n"] += 1
                if call_count2["n"] == 1:
                    return [gone_unit], None
                st_gone.systemctl_state["units"][gone_unit]["active"] = False
                st_gone.systemctl_state["units"][gone_unit]["ActiveState"] = "inactive"
                st_gone.save_systemctl_state()
                return [], None

            monkeypatch.setattr(mod, "_systemctl_list_active_recorders", _list_vanished)
            res_gone = st_gone.run_inprocess(
                monkeypatch, mod, st_gone.default_argv(extra=["--skip-recorder"])
            )
        finally:
            monkeypatch.undo()
            st_gone.close()

        assert res_gone.returncode == 1, res_gone.stdout
        assert res_gone.data["ok"] is False
        units_gone = res_gone.check("units")
        assert units_gone["ok"] is False
        assert any(gone_unit in issue for issue in units_gone["issues"]), units_gone

    def test_l3_hotplugged_recorder_without_status_file_warns_instead_of_failing_status_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 1 L3: hot-plugged Recorder without status.json yet warns, does not fail A2."""
        mod = _load_station_module("accept_station_l3")

        # Case 1: hot-plugged seconds before window end, no status.json written yet -> exit 0,
        # warning naming the unit in both units and status_files.
        st_no_status = _FakeStage2Station(tmp_path / "no_status", include_recorder=True)
        try:
            hot_unit = st_no_status.recorder_unit
            status_path = st_no_status.runtime_dir / st_no_status.instance_id / "status.json"
            status_path.unlink()
            calls = {"n": 0}

            def _list_hot() -> tuple[list[str], str | None]:
                calls["n"] += 1
                return ([], None) if calls["n"] == 1 else ([hot_unit], None)

            monkeypatch.setattr(mod, "_systemctl_list_active_recorders", _list_hot)
            res = st_no_status.run_inprocess(
                monkeypatch, mod, st_no_status.default_argv(extra=["--skip-recorder"])
            )
        finally:
            monkeypatch.undo()
            st_no_status.close()

        assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is True
        sf = res.check("status_files")
        assert sf["ok"] is True, sf
        assert sf["issues"] == []
        assert any(hot_unit in w for w in sf.get("warnings", [])), sf
        assert any(hot_unit in w for w in res.check("units").get("warnings", []))

        # Case 2: hot-plugged Recorder that DID write a wrong-version status.json still fails.
        st_bad_ver = _FakeStage2Station(tmp_path / "wrong_ver", include_recorder=True)
        try:
            hot_unit2 = st_bad_ver.recorder_unit
            st_bad_ver.write_recorder_status(version="0.0.0+wrongver", age_s=1.0)
            calls2 = {"n": 0}

            def _list_hot2() -> tuple[list[str], str | None]:
                calls2["n"] += 1
                return ([], None) if calls2["n"] == 1 else ([hot_unit2], None)

            monkeypatch.setattr(mod, "_systemctl_list_active_recorders", _list_hot2)
            res2 = st_bad_ver.run_inprocess(
                monkeypatch, mod, st_bad_ver.default_argv(extra=["--skip-recorder"])
            )
        finally:
            monkeypatch.undo()
            st_bad_ver.close()

        _assert_only_check_failed(res2, "status_files")

    def test_r2_m1_failed_before_recorder_listing_fails_units_and_never_classifies_hotplug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 M1: failed first list-units must fail units and never mask stale Recorders."""
        mod = _load_station_module("accept_station_r2_m1")
        station = _FakeStage2Station(tmp_path, include_recorder=True)
        try:
            rec_unit = station.recorder_unit
            # Make Recorder status stale (hung capture) so false hot-plug would hide it.
            station.write_recorder_status(version=station.release_id, age_s=600.0)
            calls = {"n": 0}

            def _flaky_list() -> tuple[list[str], str | None]:
                calls["n"] += 1
                if calls["n"] == 1:
                    return [], "D-Bus timeout on initial list-units"
                return [rec_unit], None

            monkeypatch.setattr(mod, "_systemctl_list_active_recorders", _flaky_list)
            res = station.run_inprocess(
                monkeypatch, mod, station.default_argv(extra=["--skip-recorder"])
            )
        finally:
            monkeypatch.undo()
            station.close()

        assert res.returncode == 1, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.data["ok"] is False
        units_chk = res.check("units")
        assert units_chk["ok"] is False, units_chk
        assert any("D-Bus timeout on initial list-units" in i for i in units_chk["issues"]), (
            units_chk
        )
        assert not any("plugged in" in w for w in units_chk.get("warnings", [])), units_chk
        sf_chk = res.check("status_files")
        assert sf_chk["ok"] is False, sf_chk
        assert not any("plugged in" in w for w in sf_chk.get("warnings", [])), sf_chk

    def test_a3_l4_skip_recorder_still_checks_active_recorder_status_file(
        self, tmp_path: Path
    ) -> None:
        """A3 (L4): --skip-recorder skips only the recorder check, not active status_files."""
        station = _FakeStage2Station(tmp_path, include_recorder=True)
        try:
            station.write_recorder_status(version=station.release_id, age_s=600.0)
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()

        assert res.check("recorder")["skipped"] is True
        assert res.check("recorder")["ok"] is True
        _assert_only_check_failed(res, "status_files")
        sf = res.check("status_files")
        assert station.instance_id in sf["services"], sf
        assert sf["services"][station.instance_id]["issues"], sf

    def test_a4_l6_json_fallback_redacts_secrets_when_redact_obj_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A4 (L6): JSON boundary fallback never leaks unredacted secrets if _redact_obj raises."""
        mod = _load_station_module("accept_station_a4_l6")
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        secret_marker = "$2a$14$UNIQUEFALLBACKSECRETMARKER9876543210"
        try:
            station.gateway_env_path.write_text(
                f"SILVASONIC_GATEWAY_USER=admin\n"
                f"SILVASONIC_GATEWAY_PASSWORD_HASH={secret_marker}\n"
                "SILVASONIC_GATEWAY_ADDRESS=127.0.0.1:8080\n",
                encoding="utf-8",
            )
            station.gateway_env_path.chmod(0o600)

            payload = {
                "ok": False,
                "exit_code": 1,
                "release_id": station.release_id,
                "stage": 2,
                "checks": [
                    {"name": "host_files", "ok": False, "issues": [f"leaked {secret_marker}"]}
                ],
                "totals": {"total": 1, "passed": 0, "failed": 1, "skipped": 0, "warnings": 0},
            }

            def _boom_redact(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("forced redaction failure")

            # Stage 1 fallback: _redact_obj fails -> text-level scrubbing still strips marker.
            monkeypatch.setattr(mod, "_redact_obj", _boom_redact)
            capsys.readouterr()
            mod._emit_json_boundary(payload, root=station.root)
            out1 = capsys.readouterr().out
            assert secret_marker not in out1, out1
            parsed1 = json.loads(out1)
            assert parsed1["ok"] is False

            # Stage 2 fallback: both _redact_obj and _collect_secret_literals fail -> safe stub.
            monkeypatch.setattr(mod, "_collect_secret_literals", _boom_redact)
            capsys.readouterr()
            mod._emit_json_boundary(payload, root=station.root)
            out2 = capsys.readouterr().out
            assert secret_marker not in out2, out2
            parsed2 = json.loads(out2)
            assert parsed2["ok"] is False
            assert parsed2["checks"] == []
        finally:
            monkeypatch.undo()
            station.close()

    def test_a4_l7_null_min_schema_version_is_accepted_while_invalid_fails(
        self, tmp_path: Path
    ) -> None:
        """A4 (L7): contract-valid min_schema_version null/omitted passes A9; invalid fails."""
        # 1. Explicit null in manifest -> database check passes (DB still read read-only).
        st_null = _FakeStage2Station(tmp_path / "null_case", include_recorder=False)
        try:
            mf_path = st_null.release_dir / "manifest.json"
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            mf["min_schema_version"] = None
            mf_path.write_text(json.dumps(mf, indent=2), encoding="utf-8")
            res_null = st_null.run_cli(st_null.default_argv(extra=["--skip-recorder"]))
        finally:
            st_null.close()
        assert res_null.returncode == 0, res_null.stdout
        db_null = res_null.check("database")
        assert db_null["ok"] is True
        assert db_null["min_schema_version"] is None
        assert db_null["user_version"] == 5

        # 2. Omitted key in manifest -> database check passes.
        st_omit = _FakeStage2Station(tmp_path / "omit_case", include_recorder=False)
        try:
            mf_path = st_omit.release_dir / "manifest.json"
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            mf.pop("min_schema_version", None)
            mf_path.write_text(json.dumps(mf, indent=2), encoding="utf-8")
            res_omit = st_omit.run_cli(st_omit.default_argv(extra=["--skip-recorder"]))
        finally:
            st_omit.close()
        assert res_omit.returncode == 0, res_omit.stdout
        assert res_omit.check("database")["ok"] is True

        # 3. Invalid non-null value (0) -> database check fails.
        st_bad = _FakeStage2Station(tmp_path / "bad_case", include_recorder=False)
        try:
            mf_path = st_bad.release_dir / "manifest.json"
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            mf["min_schema_version"] = 0
            mf_path.write_text(json.dumps(mf, indent=2), encoding="utf-8")
            res_bad = st_bad.run_cli(st_bad.default_argv(extra=["--skip-recorder"]))
        finally:
            st_bad.close()
        _assert_only_check_failed(res_bad, "database")


@pytest.mark.unit
class TestS218R5AcceptStationHealthAndSchema:
    """s2-18 R5 (F16): health requires explicit status=='ok'; schema checks exact equality."""

    @pytest.mark.parametrize(
        "health_body",
        [
            {},
            {"live": True},
            {"status": None},
            {"status": "degraded"},
            {"status": "error"},
        ],
    )
    def test_r5_health_requires_explicit_status_ok(
        self, tmp_path: Path, health_body: dict[str, Any]
    ) -> None:
        """R5: /api/v1/health body without explicit status=='ok' must fail the api check."""
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            station.api_state.health_body = health_body
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()
        _assert_only_check_failed(res, "api")
        assert res.check("api")["health"]["ok"] is False

    def test_r5_database_user_version_above_release_head_fails_database_only(
        self, tmp_path: Path
    ) -> None:
        """R5: database user_version > release head schema version fails A9 (equality check)."""
        station = _FakeStage2Station(
            tmp_path,
            include_recorder=False,
            min_schema_version=5,
            db_user_version=6,
        )
        try:
            res = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()
        _assert_only_check_failed(res, "database")
        db_chk = res.check("database")
        assert db_chk["user_version"] == 6
        assert db_chk["min_schema_version"] == 5


@pytest.mark.unit
class TestAdr0056P2AcceptStation:
    """ADR-0056 P2 (R8): accept_station checks recover unit, boot IDs, and install-record layout."""

    @staticmethod
    def _configure_p2_layout(station: _FakeStage2Station, *, ship_recover: bool = True) -> Path:
        """Move managed-host-files.json to /var/lib/silvasonic-install (0700) and ship recover."""
        if station.managed_state_path.exists():
            station.managed_state_path.unlink()
        state_dir = station.root / "var" / "lib" / "silvasonic-install"
        state_dir.mkdir(parents=True, exist_ok=True)
        state_dir.chmod(0o700)
        station.managed_state_path = state_dir / "managed-host-files.json"
        station.set_stage2_start_pending(False)

        if ship_recover:
            recover_src = (
                _ROOT
                / "deploy"
                / "native"
                / "stage2"
                / "systemd"
                / "silvasonic-database-recover.service"
            )
            rel_systemd = station.release_dir / "deploy" / "native" / "stage2" / "systemd"
            (rel_systemd / "silvasonic-database-recover.service").write_text(
                recover_src.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            station.systemctl_state["units"]["silvasonic-database-recover.service"] = {
                "active": True,
                "enabled": True,
                "ActiveState": "active",
                "SubState": "exited",
                "Result": "success",
                "MainPID": 0,
                "NRestarts": 0,
                "User": station.user,
                "MemoryCurrent": "[not set]",
                "MemoryHigh": 192 * _MIB,
            }
            station.save_systemctl_state()
        else:
            rec_unit_file = (
                station.release_dir
                / "deploy"
                / "native"
                / "stage2"
                / "systemd"
                / "silvasonic-database-recover.service"
            )
            if rec_unit_file.exists():
                rec_unit_file.unlink()
            station.systemctl_state["units"].pop("silvasonic-database-recover.service", None)
            station.save_systemctl_state()
        return state_dir

    def test_p2_recover_unit_checked_when_shipped_and_skipped_when_absent(
        self, tmp_path: Path
    ) -> None:
        """R8: recover unit checked when shipped, exempt from status.json, skipped when absent."""
        # Case 1: release ships silvasonic-database-recover.service and it succeeded -> ok.
        st_ok = _FakeStage2Station(tmp_path / "ok", include_recorder=False)
        try:
            self._configure_p2_layout(st_ok, ship_recover=True)
            res_ok = st_ok.run_cli(st_ok.default_argv(extra=["--skip-recorder"]))
        finally:
            st_ok.close()
        assert res_ok.returncode == 0, res_ok.stdout
        rec_doc = res_ok.check("units").get("database_recover")
        assert isinstance(rec_doc, dict), res_ok.check("units")
        assert rec_doc.get("checked") is True, rec_doc
        assert rec_doc.get("active") is True, rec_doc
        assert rec_doc.get("result") == "success", rec_doc
        assert "database-recover" not in res_ok.check("status_files").get("services", {})

        # Case 2: release ships silvasonic-database-recover.service and it failed -> units fails.
        st_fail = _FakeStage2Station(tmp_path / "fail", include_recorder=False)
        try:
            self._configure_p2_layout(st_fail, ship_recover=True)
            st_fail.systemctl_state["units"]["silvasonic-database-recover.service"].update(
                {
                    "active": False,
                    "ActiveState": "failed",
                    "SubState": "failed",
                    "Result": "exit-code",
                }
            )
            st_fail.save_systemctl_state()
            res_fail = st_fail.run_cli(st_fail.default_argv(extra=["--skip-recorder"]))
        finally:
            st_fail.close()
        _assert_only_check_failed(res_fail, "units")
        assert any(
            "silvasonic-database-recover.service" in issue
            for issue in res_fail.check("units")["issues"]
        ), res_fail.check("units")

        # Case 3: older release without silvasonic-database-recover.service -> skipped cleanly.
        st_old = _FakeStage2Station(tmp_path / "old", include_recorder=False)
        try:
            self._configure_p2_layout(st_old, ship_recover=False)
            res_old = st_old.run_cli(st_old.default_argv(extra=["--skip-recorder"]))
        finally:
            st_old.close()
        assert res_old.returncode == 0, res_old.stdout
        rec_old = res_old.check("units").get("database_recover")
        assert isinstance(rec_old, dict), res_old.check("units")
        assert rec_old.get("checked") is False, rec_old

    def test_p2_stage2_start_pending_uses_var_lib_path_and_respects_boot_id(
        self, tmp_path: Path
    ) -> None:
        """R8/R5: stage2_start_pending names /var/lib/silvasonic-install and expires on reboot."""
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            self._configure_p2_layout(station, ship_recover=True)
            boot_file = station.root / "proc" / "sys" / "kernel" / "random" / "boot_id"
            boot_file.parent.mkdir(parents=True, exist_ok=True)
            boot_file.write_text("boot-current-1111\n", encoding="utf-8")

            # Pending under current boot -> fails units naming /var/lib/silvasonic-install/...
            station.managed_state_path.write_text(
                json.dumps(
                    {
                        "release": station.release_id,
                        "files": ["etc/systemd/system/silvasonic.target"],
                        "reloads_pending": False,
                        "stage2_start_pending": True,
                        "pending_boot_ids": {"stage2_start_pending": "boot-current-1111"},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            res_same = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_same, "units")
            issues_text = " ".join(res_same.check("units")["issues"])
            assert "/var/lib/silvasonic-install/managed-host-files.json" in issues_text, issues_text

            # Pending from an earlier boot -> satisfied after reboot -> passes!
            station.managed_state_path.write_text(
                json.dumps(
                    {
                        "release": station.release_id,
                        "files": ["etc/systemd/system/silvasonic.target"],
                        "reloads_pending": False,
                        "stage2_start_pending": True,
                        "pending_boot_ids": {"stage2_start_pending": "boot-earlier-0000"},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            res_old_boot = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
        finally:
            station.close()

        assert res_old_boot.returncode == 0, res_old_boot.stdout
        assert res_old_boot.check("units")["stage2_start_pending"] is False

    def test_p2_host_files_checks_install_state_dir_mode_and_opt_releases_only(
        self, tmp_path: Path
    ) -> None:
        """R8/R5: host_files checks 0700 /var/lib/silvasonic-install and releases-only /opt."""
        station = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            state_dir = self._configure_p2_layout(station, ship_recover=True)

            # Baseline P2 layout passes.
            res_base = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            assert res_base.returncode == 0, res_base.stdout

            # Loose mode on /var/lib/silvasonic-install fails host_files only.
            state_dir.chmod(0o755)
            res_mode = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_mode, "host_files")
            assert any(
                "0700" in i or "silvasonic-install" in i
                for i in res_mode.check("host_files")["issues"]
            ), res_mode.check("host_files")

            # Restore 0700, then plant a stray record under /opt/silvasonic/ -> fails host_files.
            state_dir.chmod(0o700)
            stray = station.root / "opt" / "silvasonic" / "last-migration.json"
            stray.write_text("{}\n", encoding="utf-8")
            res_stray = station.run_cli(station.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_stray, "host_files")
            assert any(
                "last-migration.json" in i or "/opt/silvasonic" in i
                for i in res_stray.check("host_files")["issues"]
            ), res_stray.check("host_files")
        finally:
            station.close()

    def test_p3_r3_station_env_optional_absent_operator_only_and_both_keys(
        self, tmp_path: Path
    ) -> None:
        """ADR-0056 P3 R3: accept_station passes with no station.env, operator-only, or both."""
        # 1. No station.env at all -> passes on default paths.
        st_none = _FakeStage2Station(tmp_path / "none", include_recorder=False)
        try:
            st_none.station_env_path.unlink()
            res_none = st_none.run_cli(st_none.default_argv(extra=["--skip-recorder"]))
            assert res_none.returncode == 0, res_none.stdout
            hf = res_none.check("host_files")
            assert hf["ok"] is True, hf
            assert hf["station_env"]["exists"] is False
            assert hf["station_env"]["ok"] is True
        finally:
            st_none.close()

        # 2. station.env holding only operator keys -> passes and keeps file intact.
        st_op = _FakeStage2Station(tmp_path / "op", include_recorder=False)
        try:
            op_text = "SILVASONIC_API_WRITES_ENABLED=true\n"
            st_op.station_env_path.write_text(op_text, encoding="utf-8")
            st_op.station_env_path.chmod(0o640)
            res_op = st_op.run_cli(st_op.default_argv(extra=["--skip-recorder"]))
            assert res_op.returncode == 0, res_op.stdout
            assert res_op.check("host_files")["station_env"]["ok"] is True
            assert st_op.station_env_path.read_text(encoding="utf-8") == op_text
        finally:
            st_op.close()

        # 3. station.env with invalid path value when present -> still fails host_files.
        st_bad = _FakeStage2Station(tmp_path / "bad", include_recorder=False)
        try:
            st_bad.station_env_path.write_text(
                "SILVASONIC_DATA_ROOT=relative/not-abs\n", encoding="utf-8"
            )
            st_bad.station_env_path.chmod(0o640)
            res_bad = st_bad.run_cli(st_bad.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_bad, "host_files")
        finally:
            st_bad.close()


@pytest.mark.unit
class TestAdr0056P4NetworkHelperMarkerAndEtcAllowlist:
    """ADR-0056 P4 (R3, R4, R5): accept_station reads network-helper marker & checks /etc layout."""

    def test_p4_marker_absent_passes_when_inactive_and_fails_when_active(
        self, tmp_path: Path
    ) -> None:
        """Without network-helper.enabled marker: inactive passes, unexpected active fails units."""
        st = _FakeStage2Station(
            tmp_path / "off", include_recorder=False, network_helper_enabled=False
        )
        try:
            # Ensure target wants includes silvasonic-network-helper.service (P4 unit layout).
            for target_file in (
                st.release_dir / "deploy" / "native" / "stage2" / "systemd" / "silvasonic.target",
                st.root / "etc" / "systemd" / "system" / "silvasonic.target",
            ):
                txt = target_file.read_text(encoding="utf-8")
                if "silvasonic-network-helper.service" not in txt:
                    target_file.write_text(
                        txt.replace(
                            "silvasonic-fleet-agent.service",
                            "silvasonic-fleet-agent.service silvasonic-network-helper.service",
                        ),
                        encoding="utf-8",
                    )
            # Even if systemctl is-enabled still says enabled, marker absence governs on P4.
            st.systemctl_state["units"]["silvasonic-network-helper.service"]["enabled"] = True
            st.save_systemctl_state()

            res_ok = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res_ok.returncode == 0, res_ok.stdout
            nh = res_ok.check("units")["network_helper"]
            assert nh["enabled"] is False
            assert nh["marker_present"] is False

            # Unexpectedly active without marker fails units (same as fleet-agent).
            st.systemctl_state["units"]["silvasonic-network-helper.service"]["active"] = True
            st.systemctl_state["units"]["silvasonic-network-helper.service"]["ActiveState"] = (
                "active"
            )
            st.save_systemctl_state()
            res_bad = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_bad, "units")
        finally:
            st.close()

    def test_p4_marker_present_checks_active_even_when_unit_is_static(self, tmp_path: Path) -> None:
        """With network-helper.enabled marker: active passes (even static), inactive fails units."""
        st = _FakeStage2Station(
            tmp_path / "on", include_recorder=False, network_helper_enabled=True
        )
        try:
            for target_file in (
                st.release_dir / "deploy" / "native" / "stage2" / "systemd" / "silvasonic.target",
                st.root / "etc" / "systemd" / "system" / "silvasonic.target",
            ):
                txt = target_file.read_text(encoding="utf-8")
                if "silvasonic-network-helper.service" not in txt:
                    target_file.write_text(
                        txt.replace(
                            "silvasonic-fleet-agent.service",
                            "silvasonic-fleet-agent.service silvasonic-network-helper.service",
                        ),
                        encoding="utf-8",
                    )
            # P4 unit has no [Install], so systemctl is-enabled reports static (enabled=False).
            st.systemctl_state["units"]["silvasonic-network-helper.service"]["enabled"] = False
            st.save_systemctl_state()

            res_ok = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res_ok.returncode == 0, res_ok.stdout
            nh = res_ok.check("units")["network_helper"]
            assert nh["enabled"] is True
            assert nh["checked"] is True
            assert nh["marker_present"] is True

            # Inactive while marker is present must fail units.
            st.systemctl_state["units"]["silvasonic-network-helper.service"]["active"] = False
            st.systemctl_state["units"]["silvasonic-network-helper.service"]["ActiveState"] = (
                "inactive"
            )
            st.save_systemctl_state()
            res_bad = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_bad, "units")
        finally:
            st.close()

    def test_p4_etc_silvasonic_allows_identity_and_operator_only_and_checks_station_id(
        self, tmp_path: Path
    ) -> None:
        """ADR-0056 §2.1 rule 2 / R3: /etc/silvasonic rejects stray files & checks station-id."""
        st = _FakeStage2Station(tmp_path / "etc", include_recorder=False)
        try:
            # Valid station-id (0644) passes cleanly.
            sid = st.etc_dir / "station-id"
            sid.write_text("01941234-abcd-7ef0-8000-112233445566\n", encoding="utf-8")
            sid.chmod(0o644)
            res_ok = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res_ok.returncode == 0, res_ok.stdout
            assert res_ok.check("host_files")["station_id"]["ok"] is True

            # Stray file under /etc/silvasonic fails host_files only.
            stray = st.etc_dir / "stray-state.json"
            stray.write_text("{}\n", encoding="utf-8")
            res_stray = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_stray, "host_files")
            extra_etc = res_stray.check("host_files")["etc_layout"]["extra_entries"]
            assert "stray-state.json" in extra_etc
            stray.unlink()

            # Invalid UUID in station-id fails host_files only.
            sid.write_text("not-a-uuid\n", encoding="utf-8")
            res_bad_id = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_bad_id, "host_files")
        finally:
            st.close()

    def test_nd6_etc_silvasonic_allows_station_seed_yml_and_update_env(
        self, tmp_path: Path
    ) -> None:
        """ADR-0057 §2.5 / ND6 R8: station-seed.yml and update.env are allowed."""
        st = _FakeStage2Station(tmp_path / "nd6-etc", include_recorder=False)
        try:
            seed = st.etc_dir / "station-seed.yml"
            seed.write_text(
                "schema_version: 1\nstation:\n  name: Meadow\n",
                encoding="utf-8",
            )
            seed.chmod(0o644)
            upd = st.etc_dir / "update.env"
            upd.write_text("SILVASONIC_UPDATE_CHANNEL=stable\n", encoding="utf-8")
            upd.chmod(0o644)

            res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res.returncode == 0, res.stdout
            etc_layout = res.check("host_files")["etc_layout"]
            assert etc_layout["ok"] is True
            assert etc_layout["extra_entries"] == []
        finally:
            st.close()

    def test_l1_legacy_stage1_recorder_dir_warns_instead_of_failing_host_files(
        self, tmp_path: Path
    ) -> None:
        """Review-1 L1: pre-cutover /etc/silvasonic/recorder/ warns instead of failing."""
        st = _FakeStage2Station(tmp_path / "l1-rec", include_recorder=False)
        try:
            rec_dir = st.etc_dir / "recorder"
            rec_dir.mkdir(mode=0o755)
            (rec_dir / "legacy.conf").write_text("# legacy\n", encoding="utf-8")
            res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res.returncode == 0, res.stdout
            hf = res.check("host_files")
            assert hf["ok"] is True, hf
            warnings = hf.get("warnings", [])
            assert any("/etc/silvasonic/recorder" in w for w in warnings), hf
        finally:
            st.close()


@pytest.mark.unit
class TestAdr0056P6bWorkerMemoryClassAcceptance:
    """ADR-0044 §5.8 row P6b / R7: accept_station checks effective worker memory limits in force."""

    @staticmethod
    def _set_host_mem(
        station: _FakeStage2Station,
        mem_total_kb: int | None,
        *,
        cgroup_max: str | None = None,
    ) -> None:
        meminfo = station.root / "proc" / "meminfo"
        if mem_total_kb is None:
            if meminfo.exists():
                meminfo.unlink()
        else:
            meminfo.parent.mkdir(parents=True, exist_ok=True)
            meminfo.write_text(
                f"MemTotal:       {mem_total_kb:8d} kB\nMemFree:          512000 kB\n",
                encoding="utf-8",
            )
        cg_max = station.root / "sys" / "fs" / "cgroup" / "memory.max"
        if cgroup_max is not None:
            cg_max.parent.mkdir(parents=True, exist_ok=True)
            cg_max.write_text(f"{cgroup_max}\n", encoding="utf-8")
        elif cg_max.exists():
            cg_max.unlink()

    @staticmethod
    def _set_worker_limits(
        station: _FakeStage2Station,
        *,
        birdnet: tuple[int | str, int | str],
        bats: tuple[int | str, int | str],
    ) -> None:
        b_high, b_max = birdnet
        t_high, t_max = bats
        station.systemctl_state["units"]["silvasonic-birdnet.service"]["MemoryHigh"] = b_high
        station.systemctl_state["units"]["silvasonic-birdnet.service"]["MemoryMax"] = b_max
        station.systemctl_state["units"]["silvasonic-bats.service"]["MemoryHigh"] = t_high
        station.systemctl_state["units"]["silvasonic-bats.service"]["MemoryMax"] = t_max
        station.save_systemctl_state()

    def test_r7_4gb_host_accepts_4gb_limits_and_fails_wrong_class_without_dropin_file(
        self, tmp_path: Path
    ) -> None:
        """R7: real 4 GB Pi 5 passes with 448M/512M (no drop-in file) and fails on 8 GB limits."""
        st = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            self._set_host_mem(st, 4_126_720)
            self._set_worker_limits(
                st, birdnet=(448 * _MIB, 512 * _MIB), bats=(448 * _MIB, 512 * _MIB)
            )
            # Confirm no 20-silvasonic-ram.conf file exists anywhere in /etc.
            assert not list((st.root / "etc").rglob("20-silvasonic-ram.conf"))

            ok_res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert ok_res.returncode == 0, ok_res.stdout
            resources = ok_res.check("resources")
            assert resources["memory_class"] == "standard"

            # Wrong BirdNET class (8 GB limits on 4 GB host) -> fails resources only.
            self._set_worker_limits(
                st, birdnet=(1024 * _MIB, 1152 * _MIB), bats=(448 * _MIB, 512 * _MIB)
            )
            bad_b = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(bad_b, "resources")

            # Wrong Bats class (8 GB limits on 4 GB host) -> fails resources only.
            self._set_worker_limits(
                st, birdnet=(448 * _MIB, 512 * _MIB), bats=(512 * _MIB, 640 * _MIB)
            )
            bad_t = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(bad_t, "resources")
        finally:
            st.close()

    def test_r7_8gb_host_accepts_8gb_limits_and_fails_4gb_limits_or_bad_max(
        self, tmp_path: Path
    ) -> None:
        """R7: real 8 GB Pi 5 passes with 1024M/1152M & 512M/640M, fails on 4 GB or bad Max."""
        st = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            self._set_host_mem(st, 8_255_488)
            self._set_worker_limits(
                st, birdnet=(1024 * _MIB, 1152 * _MIB), bats=(512 * _MIB, 640 * _MIB)
            )
            ok_res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert ok_res.returncode == 0, ok_res.stdout
            assert ok_res.check("resources")["memory_class"] == "high"

            # BirdNET stuck on 4 GB class -> fails resources only.
            self._set_worker_limits(
                st, birdnet=(448 * _MIB, 512 * _MIB), bats=(512 * _MIB, 640 * _MIB)
            )
            _assert_only_check_failed(
                st.run_cli(st.default_argv(extra=["--skip-recorder"])), "resources"
            )

            # Bats stuck on 4 GB class -> fails resources only.
            self._set_worker_limits(
                st, birdnet=(1024 * _MIB, 1152 * _MIB), bats=(448 * _MIB, 512 * _MIB)
            )
            _assert_only_check_failed(
                st.run_cli(st.default_argv(extra=["--skip-recorder"])), "resources"
            )

            # BirdNET right MemoryHigh but wrong MemoryMax -> fails resources only.
            self._set_worker_limits(
                st, birdnet=(1024 * _MIB, 512 * _MIB), bats=(512 * _MIB, 640 * _MIB)
            )
            _assert_only_check_failed(
                st.run_cli(st.default_argv(extra=["--skip-recorder"])), "resources"
            )

            # BirdNET unset MemoryMax -> fails resources only.
            self._set_worker_limits(
                st, birdnet=(1024 * _MIB, "infinity"), bats=(512 * _MIB, 640 * _MIB)
            )
            _assert_only_check_failed(
                st.run_cli(st.default_argv(extra=["--skip-recorder"])), "resources"
            )
        finally:
            st.close()

    def test_r7_container_cgroup_memory_max_caps_class_and_missing_meminfo_fails(
        self, tmp_path: Path
    ) -> None:
        """R7: cgroup memory.max <= 4 GiB selects small class; missing proc/meminfo fails."""
        st = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            # 16 GB host capped at exact 4 GiB via cgroup v2 memory.max -> standard class.
            self._set_host_mem(st, 16 * 1024 * 1024, cgroup_max=str(4 * 1024 * 1024 * 1024))
            self._set_worker_limits(
                st, birdnet=(448 * _MIB, 512 * _MIB), bats=(448 * _MIB, 512 * _MIB)
            )
            ok_res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert ok_res.returncode == 0, ok_res.stdout
            assert ok_res.check("resources")["memory_class"] == "standard"

            self._set_worker_limits(
                st, birdnet=(1024 * _MIB, 1152 * _MIB), bats=(512 * _MIB, 640 * _MIB)
            )
            _assert_only_check_failed(
                st.run_cli(st.default_argv(extra=["--skip-recorder"])), "resources"
            )

            # Missing <root>/proc/meminfo fails resources only (never falls back to host).
            self._set_host_mem(st, None)
            _assert_only_check_failed(
                st.run_cli(st.default_argv(extra=["--skip-recorder"])), "resources"
            )
        finally:
            st.close()

    def test_r7_memory_class_unit_skipped_on_4gb_passes_and_failed_fails_units(
        self, tmp_path: Path
    ) -> None:
        """R7: shipped memory-class unit passes when condition-skipped, fails when failed."""
        st = _FakeStage2Station(tmp_path, include_recorder=False)
        try:
            mem_unit_src = (
                _ROOT
                / "deploy"
                / "native"
                / "stage2"
                / "systemd"
                / "silvasonic-memory-class.service"
            )
            (
                st.release_dir
                / "deploy"
                / "native"
                / "stage2"
                / "systemd"
                / "silvasonic-memory-class.service"
            ).write_text(mem_unit_src.read_text(encoding="utf-8"), encoding="utf-8")

            self._set_host_mem(st, 4_126_720)
            self._set_worker_limits(
                st, birdnet=(448 * _MIB, 512 * _MIB), bats=(448 * _MIB, 512 * _MIB)
            )
            st.systemctl_state["units"]["silvasonic-memory-class.service"] = {
                "active": False,
                "enabled": False,
                "ActiveState": "inactive",
                "SubState": "dead",
                "Result": "success",
                "MainPID": 0,
                "NRestarts": 0,
                "User": "root",
            }
            st.save_systemctl_state()
            ok_4gb = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert ok_4gb.returncode == 0, ok_4gb.stdout

            # Failed oneshot -> fails units check.
            st.systemctl_state["units"]["silvasonic-memory-class.service"] = {
                "active": False,
                "enabled": False,
                "ActiveState": "failed",
                "SubState": "failed",
                "Result": "exit-code",
                "MainPID": 0,
                "NRestarts": 0,
                "User": "root",
            }
            st.save_systemctl_state()
            bad = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(bad, "units")
        finally:
            st.close()


@pytest.mark.unit
class TestAbp4bR3StationIdAcceptanceCheck:
    """abp4b R3 (L3): accept_station reports station-id vs DB mismatch as its own check."""

    @staticmethod
    def _seed_station_id_in_db(db_path: Path, station_id: str) -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS settings (section TEXT PRIMARY KEY, value TEXT)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO settings (section, value) VALUES ('station', ?)",
                (json.dumps({"id": station_id, "name": "Test Station"}),),
            )
            conn.commit()
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

    def test_r3_mismatch_is_own_failed_check_naming_both_without_sidecars(
        self, tmp_path: Path
    ) -> None:
        id_file = "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"
        id_db = "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"
        st = _FakeStage2Station(tmp_path / "mismatch", include_recorder=False)
        try:
            sid_path = st.etc_dir / "station-id"
            sid_path.write_text(f"{id_file}\n", encoding="utf-8")
            sid_path.chmod(0o644)
            self._seed_station_id_in_db(st.db_path, id_db)
            db_dir = st.db_path.parent
            assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db"]

            res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res, "station_id")
            chk = res.check("station_id")
            assert chk["ok"] is False
            assert chk["file_station_id"] == id_file
            assert chk["database_station_id"] == id_db
            issues_text = " ".join(chk["issues"])
            assert id_file in issues_text and id_db in issues_text, chk
            assert "fleet" in issues_text.lower() and "medium" in issues_text.lower(), chk
            assert sorted(p.name for p in db_dir.iterdir()) == ["silvasonic.db"]
        finally:
            st.close()

    def test_r3_reads_wal_with_and_without_shm_preserving_db_and_wal(self, tmp_path: Path) -> None:
        id_file = "01941234-abcd-7ef0-8000-bbbbbbbbbbbb"
        id_db = "01941234-abcd-7ef0-8000-aaaaaaaaaaaa"

        # (a) -wal with committed frames and NO -shm: SQLite may create -shm; db & -wal unchanged.
        st = _FakeStage2Station(tmp_path / "wal", include_recorder=False)
        try:
            stage = tmp_path / "wal-stage"
            stage.mkdir()
            src_db = stage / "silvasonic.db"
            _init_station_db(src_db, user_version=5)
            con = sqlite3.connect(src_db)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
            con.commit()
            reader = sqlite3.connect(src_db)
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM settings").fetchall()
            con.execute(
                "INSERT INTO settings (section, value) VALUES ('station', ?)",
                (json.dumps({"id": id_db, "name": "WAL Station"}),),
            )
            con.commit()
            src_wal = stage / "silvasonic.db-wal"
            assert src_wal.is_file() and src_wal.stat().st_size > 0
            st.db_path.write_bytes(src_db.read_bytes())
            wal_path = Path(f"{st.db_path}-wal")
            wal_path.write_bytes(src_wal.read_bytes())
            reader.close()
            con.close()

            db_before = st.db_path.read_bytes()
            wal_before = wal_path.read_bytes()

            sid_path = st.etc_dir / "station-id"
            sid_path.write_text(f"{id_file}\n", encoding="utf-8")
            sid_path.chmod(0o644)
            res_bad = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_bad, "station_id")
            issues_text = " ".join(res_bad.check("station_id")["issues"])
            assert id_file in issues_text and id_db in issues_text
            assert st.db_path.read_bytes() == db_before
            assert wal_path.read_bytes() == wal_before

            sid_path.write_text(f"{id_db}\n", encoding="utf-8")
            sid_path.chmod(0o644)
            res_ok = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res_ok.returncode == 0, res_ok.stdout
            assert res_ok.check("station_id")["ok"] is True
            assert res_ok.check("station_id")["match"] is True
            assert st.db_path.read_bytes() == db_before
            assert wal_path.read_bytes() == wal_before
        finally:
            st.close()

        # (b) -wal WITH its -shm while a writer holds the database open.
        st_live = _FakeStage2Station(tmp_path / "wal-live", include_recorder=False)
        writer = sqlite3.connect(st_live.db_path)
        live_reader = None
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT)")
            writer.commit()
            live_reader = sqlite3.connect(st_live.db_path)
            live_reader.execute("BEGIN")
            live_reader.execute("SELECT count(*) FROM settings").fetchall()
            writer.execute(
                "INSERT INTO settings (section, value) VALUES ('station', ?)",
                (json.dumps({"id": id_db, "name": "Live WAL Station"}),),
            )
            writer.commit()
            assert Path(f"{st_live.db_path}-wal").stat().st_size > 0
            assert Path(f"{st_live.db_path}-shm").is_file()

            sid_live = st_live.etc_dir / "station-id"
            sid_live.write_text(f"{id_file}\n", encoding="utf-8")
            sid_live.chmod(0o644)
            res_lbad = st_live.run_cli(st_live.default_argv(extra=["--skip-recorder"]))
            _assert_only_check_failed(res_lbad, "station_id")
            issues_live = " ".join(res_lbad.check("station_id")["issues"])
            assert id_file in issues_live and id_db in issues_live

            sid_live.write_text(f"{id_db}\n", encoding="utf-8")
            sid_live.chmod(0o644)
            res_lok = st_live.run_cli(st_live.default_argv(extra=["--skip-recorder"]))
            assert res_lok.returncode == 0, res_lok.stdout
            assert res_lok.check("station_id")["ok"] is True
            assert res_lok.check("station_id")["match"] is True
        finally:
            if live_reader is not None:
                live_reader.close()
            writer.close()
            st_live.close()

    def test_r3_damaged_db_fails_station_id_check_cleanly(self, tmp_path: Path) -> None:
        id_file = "01941234-abcd-7ef0-8000-ffffffffffff"
        st = _FakeStage2Station(tmp_path / "damaged", include_recorder=False)
        try:
            sid = st.etc_dir / "station-id"
            sid.write_text(f"{id_file}\n", encoding="utf-8")
            sid.chmod(0o644)
            st.db_path.write_bytes(b"definitely not a sqlite database\n")
            res = st.run_cli(st.default_argv(extra=["--skip-recorder"]))
            assert res.returncode == 1
            assert len(res.data["checks"]) == 10
            assert res.check("station_id")["ok"] is False
            assert res.check("station_id")["issues"]
        finally:
            st.close()

    def test_r3_missing_empty_unmigrated_or_matching_db_is_no_mismatch(
        self, tmp_path: Path
    ) -> None:
        id_file = "01941234-abcd-7ef0-8000-dddddddddddd"

        # 1. Unmigrated DB (default _FakeStage2Station DB has no settings table) -> passes all.
        st_unmig = _FakeStage2Station(tmp_path / "unmig", include_recorder=False)
        try:
            sid = st_unmig.etc_dir / "station-id"
            sid.write_text(f"{id_file}\n", encoding="utf-8")
            sid.chmod(0o644)
            res_unmig = st_unmig.run_cli(st_unmig.default_argv(extra=["--skip-recorder"]))
            assert res_unmig.returncode == 0, res_unmig.stdout
            chk = res_unmig.check("station_id")
            assert chk["ok"] is True
            assert chk["file_station_id"] == id_file
            assert chk["database_station_id"] is None
            assert sorted(p.name for p in st_unmig.db_path.parent.iterdir()) == ["silvasonic.db"]
        finally:
            st_unmig.close()

        # 2. Missing DB -> station_id reports no mismatch (database check fails on missing DB).
        st_missing = _FakeStage2Station(tmp_path / "missing", include_recorder=False)
        try:
            sid = st_missing.etc_dir / "station-id"
            sid.write_text(f"{id_file}\n", encoding="utf-8")
            sid.chmod(0o644)
            st_missing.db_path.unlink()
            res_miss = st_missing.run_cli(st_missing.default_argv(extra=["--skip-recorder"]))
            assert res_miss.check("station_id")["ok"] is True
            assert res_miss.check("station_id")["database_station_id"] is None
            assert list(st_missing.db_path.parent.iterdir()) == []
        finally:
            st_missing.close()

        # 3. Empty 0-byte DB -> station_id reports no mismatch, creates no sidecars.
        st_empty = _FakeStage2Station(tmp_path / "empty", include_recorder=False)
        try:
            sid = st_empty.etc_dir / "station-id"
            sid.write_text(f"{id_file}\n", encoding="utf-8")
            sid.chmod(0o644)
            st_empty.db_path.write_bytes(b"")
            res_empty = st_empty.run_cli(st_empty.default_argv(extra=["--skip-recorder"]))
            assert res_empty.check("station_id")["ok"] is True
            assert res_empty.check("station_id")["database_station_id"] is None
            assert sorted(p.name for p in st_empty.db_path.parent.iterdir()) == ["silvasonic.db"]
        finally:
            st_empty.close()

        # 4. Matching DB -> all checks pass, match is True, no sidecars.
        st_match = _FakeStage2Station(tmp_path / "match", include_recorder=False)
        try:
            sid = st_match.etc_dir / "station-id"
            sid.write_text(f"{id_file}\n", encoding="utf-8")
            sid.chmod(0o644)
            self._seed_station_id_in_db(st_match.db_path, id_file)
            res_match = st_match.run_cli(st_match.default_argv(extra=["--skip-recorder"]))
            assert res_match.returncode == 0, res_match.stdout
            chk = res_match.check("station_id")
            assert chk["ok"] is True
            assert chk["match"] is True
            assert sorted(p.name for p in st_match.db_path.parent.iterdir()) == ["silvasonic.db"]
        finally:
            st_match.close()

    def test_f1_python311_syntax_and_stdlib_only(self) -> None:
        """Review-1 F1: accept_station.py and its child helpers parse on Python 3.11+."""
        source = _STATION_SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(_STATION_SCRIPT), feature_version=(3, 11))
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in stdlib, f"non-stdlib import {top!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                assert top in stdlib, f"non-stdlib import {top!r}"
        mod = _load_station_module("silvasonic_accept_station_py311")
        ast.parse(
            mod._SQLITE_USER_VERSION_NO_SHM_HELPER,
            filename="_SQLITE_USER_VERSION_NO_SHM_HELPER",
            feature_version=(3, 11),
        )
        inst_mod = mod._install_mod()
        ast.parse(
            inst_mod._READ_DB_STATION_ID_HELPER,
            filename="_READ_DB_STATION_ID_HELPER",
            feature_version=(3, 11),
        )
