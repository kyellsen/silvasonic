"""Unit tests for ``deploy/native/handover.py`` (WP-R2c P-7, R4).

Runs unprivileged against a temporary ``--root`` directory, fake system tools
(``systemctl``, ``udevadm``, ``systemd-tmpfiles``, ``runuser``, ``podman``),
a real local ``http.server`` mimicking the Station API (including ETag /
``If-Match`` precondition checks and HTTP 401 auth-required mode), and real
``deploy/native/install.py`` + ``deploy/native/accept_recorder.py``.
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import http.server
import json
import os
import platform
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_HANDOVER_SCRIPT = _ROOT / "deploy" / "native" / "handover.py"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402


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
        on_toggle: Any = None,
    ) -> None:
        self.microphones = {m["id"]: dict(m) for m in microphones}
        self.warning_percent = warning_percent
        self.auth_required = auth_required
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
        warning_percent: float = 70.0,
        auth_required: bool = False,
        check_config_ok: bool = True,
        release_container_on_disable: bool = True,
        alsa_closes_on_disable: bool = True,
        native_reaches_recording: bool = True,
        index_native_segment: bool = True,
        accept_ok: bool = True,
        init_station_env: bool = False,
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

        # SQLite database with pre-existing container recording row.
        self.db_path = self.data_root / "database" / "silvasonic.db"
        self.db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT UNIQUE NOT NULL, deleted_at TEXT)"
        )
        conn.execute("CREATE TABLE settings (section TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("CREATE TABLE modules (id TEXT PRIMARY KEY, enabled INTEGER NOT NULL)")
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

        # Build a valid release tarball with fake silvasonic-recorder binary.
        self.version = "0.13.0"
        self.commit = "0123456789abcdef0123456789abcdef01234567"
        self.release_id = f"{self.version}+{self.commit[:8]}"
        self.tarball = self._build_tarball(check_config_ok=check_config_ok)

        # Fake accept_recorder.py wrapper so handover tests run fast without 120s sleep.
        self.fake_accept = tmp_path / "fake_accept.py"
        self.accept_calls_file = tmp_path / "accept-calls.jsonl"
        self.fake_accept.write_text(
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
with Path({str(self.accept_calls_file)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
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
        self.index_native_segment = index_native_segment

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
                        "sample_rate_hz": 384000,
                        "channels": 1,
                        "sample_format": "S16LE",
                        "segment_duration_s": 10,
                        "raw_enabled": True,
                        "processed_enabled": True,
                    },
                }
            ],
            warning_percent=warning_percent,
            auth_required=auth_required,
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
            _write_segment(
                self.workspace,
                start=dt.datetime.now(dt.UTC).replace(microsecond=0),
                duration_s=10,
                run_id="bbbb0002",
                seq=0,
                ext="wav",
                write_journal=False,
            )

    def _build_tarball(self, *, check_config_ok: bool) -> Path:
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
do_index = {self.index_native_segment!r}

args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "systemctl", "args": args}}) + "\\n")

if args and args[0] == "list-units":
    sys.exit(0)

if args and args[0] == "start":
    unit = args[-1]
    inst = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")
    status_file = root / "run" / "silvasonic" / inst / "status.json"
    status_file.parent.mkdir(parents=True, exist_ok=True)
    state = "recording" if reaches_rec else "standby"
    reason = None if reaches_rec else "device_missing"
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
            "version": release_id,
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
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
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
    unit = args[-1]
    inst = unit.removeprefix("silvasonic-recorder@").removesuffix(".service")
    status_file = root / "run" / "silvasonic" / inst / "status.json"
    if status_file.is_file():
        doc = json.loads(status_file.read_text(encoding="utf-8"))
        doc["recorder"]["state"] = "stopped"
        doc["recorder"]["reason"] = "signal"
        status_file.write_text(json.dumps(doc), encoding="utf-8")
    sys.exit(0)

if args and args[0] == "is-active":
    print("active")
    sys.exit(0)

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

        # 4. API requires auth -> check refuses and names manual path without changing anything
        h4 = _HandoverHarness(tmp_path / "auth-req", auth_required=True)
        try:
            before = _tree_digest(h4.root)
            code, out = h4.run(["check", "--microphone", h4.mic_id, "--config", str(h4.config_src)])
            assert code != 0
            assert out["ok"] is False
            assert out.get("api_auth_required") is True
            assert _tree_digest(h4.root) == before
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

            # Snapshot existing recordings and journal before `back`.
            existing_raw_before = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (h.workspace / "data" / "raw").iterdir()
                if p.is_file()
            }
            existing_journal_before = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (h.workspace / "journal").iterdir()
                if p.is_file()
            }

            back_code, back_out = h.run(["back", "--microphone", h.mic_id, "--wait-timeout", "5"])
            assert back_code == 0
            assert back_out["ok"] is True
            assert back_out["switch_gap_s"] is not None
            # Config moved aside under dated name, not deleted.
            cfg_dir = h.data_root / "config" / "recorder"
            assert not (cfg_dir / f"{h.mic_id}.json").exists()
            disabled_files = list(cfg_dir.glob(f"{h.mic_id}.json.disabled-*"))
            assert len(disabled_files) == 1
            # Every existing recording and journal file stayed bit-identical!
            for fname, digest in existing_raw_before.items():
                assert (
                    hashlib.sha256((h.workspace / "data" / "raw" / fname).read_bytes()).hexdigest()
                    == digest
                )
            for fname, digest in existing_journal_before.items():
                assert (
                    hashlib.sha256((h.workspace / "journal" / fname).read_bytes()).hexdigest()
                    == digest
                )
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
