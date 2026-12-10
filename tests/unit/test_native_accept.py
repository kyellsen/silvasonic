"""Unit tests for ``deploy/native/accept_recorder.py`` (WP-R2c P-6, R3).

Exercises the acceptance check against a fabricated ``--root`` tree with
fabricated workspaces, segment journals, audio files, status files, a real
SQLite database opened read-only, fake ``systemctl``, and a fake
``silvasonic-recorder`` binary implementing ``verify``.
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_ACCEPT_SCRIPT = _ROOT / "deploy" / "native" / "accept_recorder.py"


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
        (raw_dir / fname).write_bytes(raw_payload)
    if processed_enabled and write_proc_file:
        (proc_dir / fname).write_bytes(proc_payload)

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
    """Create a minimal SQLite DB with a ``recordings`` table containing ``raw_paths``."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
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
        self.root.mkdir()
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

        self.workspace = self.data_root / "recorder" / workspace_name
        (self.workspace / "data" / "raw").mkdir(parents=True)
        if processed_enabled:
            (self.workspace / "data" / "processed").mkdir(parents=True)
        (self.workspace / "journal").mkdir(parents=True)

        # Fake /proc/<pid>/exe
        self.pid = 4242
        proc_dir = self.root / "proc" / str(self.pid)
        proc_dir.mkdir(parents=True)
        exe_target = binary if exe_in_release else Path("/usr/local/bin/old-recorder")
        (proc_dir / "exe").symlink_to(exe_target)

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
import json, sys
from pathlib import Path

state = json.loads(Path({str(self.sys_state_file)!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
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

    def _save_sys_state(self) -> None:
        self.sys_state_file.write_text(json.dumps(self.sys_state), encoding="utf-8")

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
        self.status_file.parent.mkdir(parents=True, exist_ok=True)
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
        self.status_file.write_text(json.dumps(doc), encoding="utf-8")
        os.utime(self.status_file, (now, now))

    def run_accept(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        env = {**os.environ, "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [sys.executable, str(_ACCEPT_SCRIPT), "--root", str(self.root), *argv],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        raw = proc.stdout.strip() or proc.stderr.strip()
        return proc.returncode, json.loads(raw)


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

        code, out = env.run_accept(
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

        assert code == 0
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

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["unit_and_status"]["ok"] is False

    def test_main_process_outside_release_dir_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, exe_in_release=False)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["unit_and_status"]["ok"] is False

    def test_stale_status_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, status_age_s=120.0)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["unit_and_status"]["ok"] is False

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

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:50Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["window_segments_and_journal"]["ok"] is False

    def test_journal_line_without_file_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0, write_raw_file=False)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["window_segments_and_journal"]["ok"] is False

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

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:20Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["window_segments_and_journal"]["ok"] is False

    def test_restart_during_window_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, start_count=1, n_restarts=0)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)

        def _trigger_restart_and_segment() -> None:
            time.sleep(0.15)
            entry = _write_segment(env.workspace, start=t0, seq=0)
            _init_recordings_db(
                env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
            )
            env.write_status(version=env.release_id, start_count=2)
            env.sys_state[env.unit]["NRestarts"] = 1
            env._save_sys_state()

        worker = threading.Thread(target=_trigger_restart_and_segment)
        worker.start()
        try:
            code, out = env.run_accept(["--window", "0.4", "--index-grace", "999999999"])
        finally:
            worker.join()

        assert code == 1
        assert _check_map(out)["stability_and_memory"]["ok"] is False

    def test_unindexed_journal_line_past_grace_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        old_start = dt.datetime(2026, 12, 10, 10, 0, 0, tzinfo=dt.UTC)
        _write_segment(env.workspace, start=old_start, seq=0)
        # DB intentionally has NO row for this segment!

        code, out = env.run_accept(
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
        assert code == 1
        assert _check_map(out)["indexed"]["ok"] is False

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

        code, out = env.run_accept(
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
        assert code == 0
        assert out["ok"] is True
        assert _check_map(out)["window_segments_and_journal"]["ok"] is True

    def test_recorder_verify_failure_fails_named_check(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path, verify_exit_code=1)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )

        code, out = env.run_accept(
            [
                "--window",
                "0",
                "--window-start",
                "2026-12-10T12:00:00Z",
                "--window-end",
                "2026-12-10T12:00:10Z",
            ]
        )
        assert code == 1
        assert _check_map(out)["recorder_verify"]["ok"] is False

    def test_fault_config_change_and_remove_restore_config(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        t0 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.UTC)
        entry = _write_segment(env.workspace, start=t0, seq=0)
        _init_recordings_db(
            env.db_path, [f"{env.workspace_name}/data/raw/{entry['files']['raw']['name']}"]
        )
        original_config = env.config_file.read_text(encoding="utf-8")

        stop_watcher = threading.Event()

        def _fake_recorder_config_watcher() -> None:
            while not stop_watcher.is_set():
                if not env.config_file.exists():
                    env.write_status(
                        version=env.release_id,
                        state="standby",
                        reason="no_config",
                        start_count=1,
                        config_revision=None,
                    )
                else:
                    try:
                        cfg = json.loads(env.config_file.read_text(encoding="utf-8"))
                        env.write_status(
                            version=env.release_id,
                            state="recording",
                            start_count=1,
                            config_revision=cfg["revision"],
                        )
                    except (OSError, json.JSONDecodeError) as _exc:
                        pass
                time.sleep(0.05)

        t = threading.Thread(target=_fake_recorder_config_watcher)
        t.start()
        try:
            code, out = env.run_accept(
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
                    "3",
                ]
            )
        finally:
            stop_watcher.set()
            t.join()

        assert code == 0
        assert out["ok"] is True
        checks = _check_map(out)
        assert checks["fault_config_change"]["ok"] is True
        assert checks["fault_config_remove"]["ok"] is True
        # Original config file restored byte-for-byte.
        assert env.config_file.read_text(encoding="utf-8") == original_config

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
        proc_dir = env.root / "proc" / str(victim.pid)
        proc_dir.mkdir(parents=True, exist_ok=True)
        (proc_dir / "exe").symlink_to(env.release_dir / "bin" / "silvasonic-recorder")

        stop_supervisor = threading.Event()

        def _fake_supervisor() -> None:
            victim.wait()
            if stop_supervisor.is_set():
                return
            # Simulate systemd restart with a new PID, rescued segment + gap segment.
            new_pid = victim.pid + 1000
            new_proc = env.root / "proc" / str(new_pid)
            new_proc.mkdir(parents=True, exist_ok=True)
            (new_proc / "exe").symlink_to(env.release_dir / "bin" / "silvasonic-recorder")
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
            code, out = env.run_accept(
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
                    "5",
                ]
            )
        finally:
            stop_supervisor.set()
            if victim.poll() is None:
                victim.kill()
                victim.wait()
            sup.join()

        assert code == 0
        assert out["ok"] is True
        assert _check_map(out)["fault_sigkill"]["ok"] is True

    def test_fault_usb_unbind_refuses_without_root(self, tmp_path: Path) -> None:
        env = _FakeStationEnv(tmp_path)
        code, out = env.run_accept(["--window", "0", "--fault-usb-unbind", "1-1"])
        assert code != 0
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

        code, out = env.run_accept(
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
        assert code == 0
        assert out["ok"] is True
        assert len(out["rounds"]) == 2
        assert "totals" in out
        assert out["totals"]["segments"] >= 2
        assert out["totals"]["frames_lost"] == 0
        assert out["totals"]["restarts"] == 0
