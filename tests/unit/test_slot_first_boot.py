"""Unit tests for first-boot acceptance, provisioned.json mark, and slot-B trial (ADR-0057 ND5).

Covers ADR-0057 §2.6 (steps 1 to 4), §2.10 (unit-level N1 and N9 proofs),
ADR-0044 §5.4 and §5.5, and brief requirements R1 to R5.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_ROOT = ROOT / "deploy" / "slot"
SLOT_LIB = SLOT_ROOT / "usr" / "local" / "libexec"
SLOT_BIN = SLOT_ROOT / "usr" / "local" / "sbin" / "silvasonic-slot"
SLOT_UNITS_DIR = SLOT_ROOT / "etc" / "systemd" / "system"
NATIVE_SYSTEMD_DIR = ROOT / "deploy" / "native" / "systemd"
STAGE2_SYSTEMD_DIR = ROOT / "deploy" / "native" / "stage2" / "systemd"
SCRIPTS_DIR = ROOT / "scripts"
STATION_APPLICATION_ID = 0x5356534E

for _p in (SLOT_LIB, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


# ── Helpers ──────────────────────────────────────────────────────────────────


def _parse_unit_text(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1].strip(), {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def _tokens(parsed: dict[str, dict[str, list[str]]], section: str, key: str) -> list[str]:
    out: list[str] = []
    for val in parsed.get(section, {}).get(key, ()):
        out.extend(val.split())
    return out


def _assert_no_switcher_unit_before_recorder(unit_dirs: tuple[Path, ...]) -> None:
    """Prove no switcher unit (including first-boot) is ordered before a Recorder."""
    unit_files: list[tuple[str, Path]] = []
    for directory in unit_dirs:
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir()):
            if entry.is_file() and entry.suffix in (".service", ".timer", ".target", ".slice"):
                unit_files.append((entry.name, entry))
            elif entry.is_dir() and entry.name.endswith(".d"):
                base_name = entry.name[:-2]
                for conf in sorted(entry.glob("*.conf")):
                    unit_files.append((base_name, conf))

    depends_or_after: dict[str, set[str]] = defaultdict(set)
    forward_keys = (
        "After",
        "Requires",
        "Requisite",
        "Wants",
        "BindsTo",
        "PartOf",
        "Upholds",
        "OnFailure",
    )
    for name, path in unit_files:
        parsed = _parse_unit_text(path.read_text(encoding="utf-8"))
        for key in forward_keys:
            for target in _tokens(parsed, "Unit", key):
                depends_or_after[name].add(target)
        for target in _tokens(parsed, "Service", "Slice"):
            depends_or_after[name].add(target)
        for target in _tokens(parsed, "Unit", "Before"):
            depends_or_after[target].add(name)
        for key in ("RequiredBy", "WantedBy", "UpheldBy"):
            for target in _tokens(parsed, "Install", key):
                depends_or_after[target].add(name)

    def _reachable(start: str) -> set[str]:
        seen: set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt in depends_or_after.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    switcher_units = {
        "silvasonic-slot-guard.service",
        "silvasonic-slot-confirm.service",
        "silvasonic-slot-first-boot.service",
        "silvasonic-slot-deadline.timer",
        "silvasonic-slot-deadline.service",
        "silvasonic-slot-outer-deadline.timer",
        "silvasonic-slot-outer-deadline.service",
    }
    loaded_names = {name for name, _ in unit_files}
    missing = sorted(switcher_units - loaded_names)
    assert not missing, f"Switcher units missing from proof inputs: {missing}"

    for rec_root in ("silvasonic-recorder@.service", "silvasonic-capture.slice"):
        chain = _reachable(rec_root)
        overlap = sorted(chain & switcher_units)
        assert not overlap, f"{rec_root} depends on or is ordered after switcher units: {overlap}"


def _create_station_db(db_path: Path, *, user_version: int) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
        conn.execute(f"PRAGMA user_version = {user_version}")
        conn.execute("CREATE TABLE IF NOT EXISTS marker (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT OR REPLACE INTO marker (id, val) VALUES (1, 'initial')")
        conn.commit()
    finally:
        conn.close()


def _make_valid_status_doc(
    *,
    instance_id: str,
    release: str,
    state: str = "recording",
    reason: str | None = None,
    segments_promoted: int = 3,
    last_segment_at: str | None = None,
    wall_s: float | None = None,
) -> dict[str, Any]:
    now = dt.datetime.now(dt.UTC) if wall_s is None else dt.datetime.fromtimestamp(wall_s, dt.UTC)
    seg_ts = (
        last_segment_at
        if last_segment_at is not None
        else now.isoformat(timespec="seconds").replace("+00:00", "Z")
    )
    rec: dict[str, Any] = {
        "state": state,
        "segments_promoted": segments_promoted,
        "last_segment_at": seg_ts,
    }
    if reason is not None:
        rec["reason"] = reason
    return {
        "contract_version": 1,
        "service": "recorder",
        "instance_id": instance_id,
        "version": release,
        "timestamp": now.timestamp(),
        "status": "ok",
        "recorder": rec,
    }


def _generate_cert(tmp_path: Path, *, name: str = "trusted") -> tuple[Path, Path]:
    key_path = tmp_path / f"{name}.key.pem"
    cert_path = tmp_path / f"{name}.cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "30",
            "-subj",
            f"/CN=silvasonic-test-{name}",
        ],
        check=True,
        capture_output=True,
    )
    return key_path, cert_path


@dataclass
class _ProvisionedHarness:
    """Freshly provisioned A/B station harness (both slots written, mark present)."""

    tmp_path: Path
    bootsel_dir: Path
    data_dir: Path
    identity_dir: Path
    run_dir: Path
    keyring_path: Path
    key_path: Path
    cert_path: Path
    partitions: dict[str, Path]
    slot_roots: dict[str, Path]
    boot_backend: Any
    release: str = "0.14.0+11111111"
    schema_head: int = 9
    data_mounted: bool = True
    identity_mounted: bool = True
    topology_ok: bool = True
    clock_synced: bool = True
    now_utc: dt.datetime | None = None
    unit_states: dict[str, tuple[str, str]] = field(default_factory=dict)
    failed_units: list[str] = field(default_factory=list)
    cgroup_memory: bool = True
    api_healthy: bool = True
    gateway_healthy: bool = True
    recorder_docs: dict[str, dict[str, Any]] = field(default_factory=dict)
    recorder_active: dict[str, bool] = field(default_factory=dict)
    recorder_pids: dict[str, int] = field(default_factory=dict)
    recorder_exes: dict[int, str] = field(default_factory=dict)
    pruned_set_aside_calls: int = 0
    kill_points_seen: list[str] = field(default_factory=list)
    active_kill_point: str | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "silvasonic" / "database" / "silvasonic.db"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "update" / "state.json"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "update" / "update-log.jsonl"

    @property
    def provisioned_path(self) -> Path:
        return self.data_dir / "update" / "provisioned.json"

    def set_recorder(
        self,
        instance_id: str,
        *,
        release: str | None = None,
        state: str = "recording",
        reason: str | None = None,
        active: bool = True,
        segments_promoted: int = 3,
        last_segment_at: str | None = None,
        wall_s: float | None = None,
        exe_override: str | None = None,
    ) -> None:
        rel = release or self.release
        unit = f"silvasonic-recorder@{instance_id}.service"
        self.recorder_active[unit] = active
        pid = 2000 + len(self.recorder_pids)
        self.recorder_pids[unit] = pid
        self.recorder_exes[pid] = (
            exe_override
            if exe_override is not None
            else f"/opt/silvasonic/releases/{rel}/bin/silvasonic-recorder"
        )
        eff_wall = (
            wall_s
            if wall_s is not None
            else (self.now_utc.timestamp() if self.now_utc is not None else None)
        )
        doc = _make_valid_status_doc(
            instance_id=instance_id,
            release=rel,
            state=state,
            reason=reason,
            segments_promoted=segments_promoted,
            last_segment_at=last_segment_at,
            wall_s=eff_wall,
        )
        self.recorder_docs[instance_id] = doc
        status_file = self.run_dir / "recorders" / instance_id / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(json.dumps(doc), encoding="utf-8")

    def clear_recorders(self) -> None:
        self.recorder_docs.clear()
        self.recorder_active.clear()
        self.recorder_pids.clear()
        self.recorder_exes.clear()

    def write_mark(
        self,
        *,
        microphones_expected: int = 1,
        state: str = "pending",
        extra: dict[str, Any] | None = None,
    ) -> None:
        doc: dict[str, Any] = {
            "schema_version": 1,
            "microphones_expected": microphones_expected,
            "state": state,
        }
        if extra:
            doc.update(extra)
        self.provisioned_path.parent.mkdir(parents=True, exist_ok=True)
        self.provisioned_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    def make_switcher(
        self, *, recording_timeout_s: float = 0.05, confirm_timeout_s: float = 0.05
    ) -> Any:
        from silvasonic_slot.confirm import (
            ConfirmationEnvironment,
            read_station_db_schema_version,
        )
        from silvasonic_slot.switcher import SlotSwitcher, SwitcherConfig, SwitcherKilledError

        def kill_hook(point: str) -> None:
            self.kill_points_seen.append(point)
            if self.active_kill_point == point:
                raise SwitcherKilledError(point)

        def read_and_validate_status(
            status_path: Path, expected_instance_id: str
        ) -> tuple[dict[str, Any] | None, os.stat_result | None, str | None]:
            if not status_path.is_file():
                return None, None, "status_missing"
            st = status_path.stat()
            doc = json.loads(status_path.read_text(encoding="utf-8"))
            if doc.get("instance_id") != expected_instance_id:
                return None, st, "instance_id_mismatch"
            return doc, st, None

        def prune_set_aside() -> None:
            self.pruned_set_aside_calls += 1

        env = ConfirmationEnvironment(
            is_data_mounted=lambda: self.data_mounted,
            is_identity_mounted=lambda: self.identity_mounted,
            check_topology=lambda: (
                (True, "ok") if self.topology_ok else (False, "duplicate partition label")
            ),
            unit_status=lambda unit: self.unit_states.get(unit, ("active", "success")),
            failed_release_units=lambda: list(self.failed_units),
            read_db_schema_version=lambda: read_station_db_schema_version(self.db_path),
            has_cgroup_memory_controller=lambda: self.cgroup_memory,
            check_api_health=lambda: (True, "ok") if self.api_healthy else (False, "api_unhealthy"),
            check_gateway_health=lambda: (
                (True, "ok") if self.gateway_healthy else (False, "gateway_unreachable")
            ),
            list_recorder_instances=lambda: sorted(self.recorder_docs.keys()),
            is_unit_active=lambda unit: self.recorder_active.get(unit, False),
            unit_main_pid=lambda unit: self.recorder_pids.get(unit, 0),
            read_proc_exe=lambda pid: self.recorder_exes.get(pid),
            exe_in_release=lambda exe, rel: bool(exe and f"/releases/{rel}/" in exe),
            read_and_validate_status=read_and_validate_status,
            recorder_status_path=lambda inst: self.run_dir / "recorders" / inst / "status.json",
            recorder_config_path=lambda inst: (
                self.data_dir / "silvasonic" / "config" / "recorder" / f"{inst}.json"
            ),
            prune_set_aside=prune_set_aside,
            poll_sleep=lambda: None,
        )

        def _default_ok_bench(
            cmd: list[str], _timeout_s: float
        ) -> subprocess.CompletedProcess[str]:
            out_idx = cmd.index("--output") + 1
            out_p = Path(cmd[out_idx])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "checked_at": "2026-12-29T00:00:00Z",
                        "duration_s": 0.1,
                        "overall": "ok",
                        "checks": [
                            {
                                "name": "bootloader",
                                "status": "ok",
                                "summary": "ok",
                                "remedy": None,
                                "details": {},
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        cfg = SwitcherConfig(
            platform="rpi5-arm64",
            data_dir=self.data_dir,
            identity_dir=self.identity_dir,
            run_dir=self.run_dir,
            keyring_path=self.keyring_path,
            partition_paths=self.partitions,
            slot_root_provider=lambda slot: self.slot_roots[slot],
            is_partition_mounted=lambda _label: False,
            free_space_bytes=lambda _path: 100 * 1024 * 1024,
            is_clock_synced=lambda: self.clock_synced,
            now_utc=lambda: self.now_utc or dt.datetime.now(dt.UTC),
            running_slot_metadata=lambda: (self.release, "2026-12-24T00:00:00Z"),
            running_slot_schema_head=lambda: self.schema_head,
            recording_timeout_s=recording_timeout_s,
            confirm_timeout_s=confirm_timeout_s,
            hardware_bench_runner=_default_ok_bench,
        )
        return SlotSwitcher(
            boot_backend=self.boot_backend,
            config=cfg,
            confirm_env=env,
            kill_hook=kill_hook,
        )

    def build_bundle(self, *, release: str = "0.15.0+22222222", name: str = "upd.slot.tar") -> Path:
        import build_slot_bundle

        work = self.tmp_path / f"bundle-src-{name}"
        work.mkdir(exist_ok=True)
        boot_img = work / "boot.img"
        root_img = work / "root.img"
        boot_img.write_bytes(b"BOOT-V2-" * 512)
        root_img.write_bytes(b"ROOT-V2-" * 1024)
        out = self.data_dir / "update" / name
        build_slot_bundle.build_slot_bundle(
            boot_image=boot_img,
            root_image=root_img,
            release=release,
            platform="rpi5-arm64",
            schema_head=self.schema_head,
            key_path=self.key_path,
            cert_path=self.cert_path,
            output_path=out,
        )
        return out


def _make_provisioned_harness(
    tmp_path: Path,
    *,
    microphones_expected: int | None = 1,
    mark_state: str = "pending",
    release: str = "0.14.0+11111111",
    schema_head: int = 9,
    with_recorder: bool = True,
) -> _ProvisionedHarness:
    """Create a freshly provisioned station matching ADR-0057 §2.5 (slot A confirmed, B written)."""
    from silvasonic_slot.boot import FakeBootBackend
    from silvasonic_slot.state import SlotRecord, SlotState, utc_now_iso, write_state_durable

    tmp_path.mkdir(parents=True, exist_ok=True)
    key_path, cert_path = _generate_cert(tmp_path, name="trusted")
    bootsel_dir = tmp_path / "bootsel"
    data_dir = tmp_path / "data"
    identity_dir = tmp_path / "etc-silvasonic"
    run_dir = tmp_path / "run-slot"
    keyring_path = tmp_path / "keyring.pem"

    bootsel_dir.mkdir()
    (data_dir / "update").mkdir(parents=True)
    (data_dir / "host").mkdir(parents=True)
    (data_dir / "silvasonic" / "models").mkdir(parents=True)
    identity_dir.mkdir()
    run_dir.mkdir()
    keyring_path.write_text(cert_path.read_text(encoding="utf-8"), encoding="utf-8")
    (data_dir / "host" / "machine-id").write_text("a" * 32 + "\n", encoding="utf-8")

    boot_bytes = b"BOOT-PROVISIONED-" * 256
    root_bytes = b"ROOT-PROVISIONED-" * 512
    boot_sha = hashlib.sha256(boot_bytes).hexdigest()
    root_sha = hashlib.sha256(root_bytes).hexdigest()

    parts_dir = tmp_path / "partitions"
    parts_dir.mkdir()
    partitions: dict[str, Path] = {}
    for label, payload in (
        ("boot-a", boot_bytes),
        ("boot-b", boot_bytes),
        ("root-a", root_bytes),
        ("root-b", root_bytes),
    ):
        p = parts_dir / f"{label}.img"
        p.write_bytes(payload)
        partitions[label] = p

    slot_roots: dict[str, Path] = {}
    for slot in ("a", "b"):
        sr = tmp_path / f"slot-root-{slot}"
        shutil.copytree(SLOT_ROOT, sr, symlinks=True)
        slot_roots[slot] = sr

    backend = FakeBootBackend(bootsel_dir=bootsel_dir, booted_slot="a", is_trial=False)
    backend.seed_autoboot("a")

    db_path = data_dir / "silvasonic" / "database" / "silvasonic.db"
    _create_station_db(db_path, user_version=schema_head)

    now_iso = utc_now_iso()
    st = SlotState(
        confirmed_slot="a",
        slots={
            "a": SlotRecord(
                slot="a",
                status="confirmed",
                kind="image",
                confirmed_once=True,
                release=release,
                platform="rpi5-arm64",
                schema_head=schema_head,
                built_at="2026-12-24T00:00:00Z",
                boot_size_bytes=len(boot_bytes),
                boot_sha256=boot_sha,
                root_size_bytes=len(root_bytes),
                root_sha256=root_sha,
            ),
            "b": SlotRecord(
                slot="b",
                status="written",
                kind="image",
                confirmed_once=False,
                release=release,
                platform="rpi5-arm64",
                schema_head=schema_head,
                built_at="2026-12-24T00:00:00Z",
                boot_size_bytes=len(boot_bytes),
                boot_sha256=boot_sha,
                root_size_bytes=len(root_bytes),
                root_sha256=root_sha,
            ),
        },
        pending_trial=None,
        last_updated_at=now_iso,
    )
    write_state_durable(data_dir / "update" / "state.json", st)

    h = _ProvisionedHarness(
        tmp_path=tmp_path,
        bootsel_dir=bootsel_dir,
        data_dir=data_dir,
        identity_dir=identity_dir,
        run_dir=run_dir,
        keyring_path=keyring_path,
        key_path=key_path,
        cert_path=cert_path,
        partitions=partitions,
        slot_roots=slot_roots,
        boot_backend=backend,
        release=release,
        schema_head=schema_head,
    )
    if microphones_expected is not None:
        h.write_mark(microphones_expected=microphones_expected, state=mark_state)
    if with_recorder:
        h.set_recorder("mic0", release=release, state="recording")
    return h


def _run_cli_status(
    h: _ProvisionedHarness,
    *,
    as_json: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Invoke ``silvasonic_slot.cli.main(['status'])`` against the harness switcher."""
    import argparse
    import contextlib
    import io
    from unittest import mock

    from silvasonic_slot import cli
    from silvasonic_slot.switcher import SlotSwitcher

    def _build_harness_switcher(args: argparse.Namespace) -> SlotSwitcher:
        _ = args
        sw: SlotSwitcher = h.make_switcher()
        return sw

    argv = ["--json", "status"] if as_json else ["status"]
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with (
        mock.patch.object(cli, "_build_default_switcher", side_effect=_build_harness_switcher),
        contextlib.redirect_stdout(buf_out),
        contextlib.redirect_stderr(buf_err),
    ):
        rc = cli.main(argv)
    return subprocess.CompletedProcess(
        args=["silvasonic-slot", *argv],
        returncode=rc,
        stdout=buf_out.getvalue(),
        stderr=buf_err.getvalue(),
    )


# ── R1: Mark schema, versioning, refusals, byte-for-byte unchanged without mark ─


@pytest.mark.unit
class TestR1ProvisionedMarkAndCompatibility:
    """R1: versioned update/provisioned.json, unchanged state.json, refusals while mark exists."""

    def test_mark_schema_roundtrip_defaults_and_validation(self, tmp_path: Path) -> None:
        from silvasonic_slot.provisioned import (
            PROVISIONED_SCHEMA_VERSION,
            ProvisionedMark,
            ProvisionedMarkError,
            provisioned_mark_exists,
            read_provisioned_mark,
            remove_provisioned_mark_durable,
            write_provisioned_mark_durable,
        )

        mark_path = tmp_path / "update" / "provisioned.json"
        assert not provisioned_mark_exists(mark_path)
        assert read_provisioned_mark(mark_path) is None

        # Minimal v1 mark (as written by ND3) defaults state to "pending" and ignores extra fields.
        mark_path.parent.mkdir(parents=True)
        mark_path.write_text(
            json.dumps(
                {
                    "schema_version": PROVISIONED_SCHEMA_VERSION,
                    "microphones_expected": 2,
                    "unknown_future_v1_field": "ignored",
                }
            ),
            encoding="utf-8",
        )
        assert provisioned_mark_exists(mark_path)
        loaded = read_provisioned_mark(mark_path)
        assert loaded is not None
        assert loaded.schema_version == 1
        assert loaded.microphones_expected == 2
        assert loaded.state == "pending"

        # Durable write + roundtrip leaves no temporary files behind.
        updated = ProvisionedMark(
            microphones_expected=2,
            state="slot_a_passed",
            slot_a_passed_at="2026-12-24T12:00:00Z",
            updated_at="2026-12-24T12:00:00Z",
        )
        write_provisioned_mark_durable(mark_path, updated)
        assert sorted(p.name for p in mark_path.parent.iterdir()) == ["provisioned.json"]
        reloaded = read_provisioned_mark(mark_path)
        assert reloaded == updated

        # Durable remove deletes cleanly and is idempotent.
        remove_provisioned_mark_durable(mark_path)
        assert not provisioned_mark_exists(mark_path)
        remove_provisioned_mark_durable(mark_path)

        # Reject future schema_version, bad microphones_expected, bad state, corrupt JSON, symlink.
        bad_payloads: list[str] = [
            json.dumps({"schema_version": 2, "microphones_expected": 1}),
            json.dumps({"schema_version": 0, "microphones_expected": 1}),
            json.dumps({"schema_version": True, "microphones_expected": 1}),
            json.dumps({"schema_version": 1, "microphones_expected": -1}),
            json.dumps({"schema_version": 1, "microphones_expected": True}),
            json.dumps({"schema_version": 1}),
            json.dumps({"schema_version": 1, "microphones_expected": 1, "state": "bogus"}),
            "{not-json",
            "[]",
        ]
        for raw in bad_payloads:
            mark_path.write_text(raw, encoding="utf-8")
            with pytest.raises(ProvisionedMarkError):
                read_provisioned_mark(mark_path)

        mark_path.unlink()
        target = tmp_path / "other.json"
        target.write_text(json.dumps({"schema_version": 1, "microphones_expected": 1}))
        mark_path.symlink_to(target)
        assert provisioned_mark_exists(mark_path)
        with pytest.raises(ProvisionedMarkError):
            read_provisioned_mark(mark_path)

    def test_install_and_rollback_refused_while_mark_exists(self, tmp_path: Path) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        for mark_state in ("pending", "slot_a_passed", "failed", "trial_unconfirmed", "corrupt"):
            h = _make_provisioned_harness(tmp_path / f"refuse-{mark_state}")
            if mark_state == "corrupt":
                h.provisioned_path.write_text("{broken", encoding="utf-8")
            else:
                h.write_mark(microphones_expected=1, state=mark_state)
            bundle = h.build_bundle()
            state_before = h.state_path.read_text(encoding="utf-8")
            boot_b_before = h.partitions["boot-b"].read_bytes()

            sw = h.make_switcher()
            with pytest.raises(SlotRefusalError) as exc_inst:
                sw.install(bundle)
            assert exc_inst.value.code == "provisioning_incomplete"

            with pytest.raises(SlotRefusalError) as exc_rb:
                sw.rollback()
            assert exc_rb.value.code == "provisioning_incomplete"

            assert h.state_path.read_text(encoding="utf-8") == state_before
            assert h.partitions["boot-b"].read_bytes() == boot_b_before
            assert h.boot_backend.tryboot_armed is False

    def test_without_mark_status_and_first_boot_behave_unchanged(self, tmp_path: Path) -> None:
        h = _make_provisioned_harness(tmp_path / "no-mark", microphones_expected=None)
        assert not h.provisioned_path.exists()

        sw = h.make_switcher()
        st = sw.status()
        assert set(st.keys()) == {
            "booted_slot",
            "boot_partition",
            "is_trial",
            "autoboot_state",
            "autoboot_default_slot",
            "confirmed_slot",
            "slots",
            "pending_trial",
        }
        assert "first_boot" not in st
        assert "provisioned" not in st

        fb = sw.first_boot()
        assert fb["result"] == "no_provisioned_mark"
        assert h.boot_backend.tryboot_armed is False
        assert h.boot_backend.reboot_events == []

        # CLI status without mark prints the exact 8 legacy lines (no first_boot line).
        proc = _run_cli_status(h, as_json=False)
        assert proc.returncode == 0, proc.stderr
        assert "first_boot:" not in proc.stdout
        assert "provisioned:" not in proc.stdout


# ── R2: First-boot unit contract, seeded fault FailureAction=reboot, Check 1 ──


@pytest.mark.unit
class TestR2FirstBootUnitAndCheck1:
    """R2: separate unit without FailureAction=, unchanged confirm unit, count-based Check 1."""

    def test_first_boot_unit_file_enablement_exec_condition_and_recorder_isolation(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot import units

        fb_path = SLOT_UNITS_DIR / "silvasonic-slot-first-boot.service"
        assert fb_path.is_file(), "silvasonic-slot-first-boot.service must exist under deploy/slot"
        wants_link = (
            SLOT_UNITS_DIR / "multi-user.target.wants" / "silvasonic-slot-first-boot.service"
        )
        assert wants_link.is_symlink()
        assert os.readlink(wants_link) == "../silvasonic-slot-first-boot.service"

        parsed = _parse_unit_text(fb_path.read_text(encoding="utf-8"))
        unit_sec = parsed.get("Unit", {})
        svc_sec = parsed.get("Service", {})

        # No FailureAction=, no RequiresMountsFor=, ordered after local-fs + guard.
        assert "FailureAction" not in unit_sec
        assert "RequiresMountsFor" not in unit_sec
        after_tokens = _tokens(parsed, "Unit", "After")
        assert "local-fs.target" in after_tokens
        assert "silvasonic-slot-guard.service" in after_tokens
        assert "/data/update/provisioned.json" in unit_sec.get("ConditionPathExists", [])

        # Runs silvasonic-slot first-boot with the two existing timeout env vars + ADR-0020 QoS.
        assert any("silvasonic-slot first-boot" in cmd for cmd in svc_sec.get("ExecStart", []))
        assert svc_sec.get("TimeoutStartSec", ["infinity"])[-1] == "infinity"
        envs = svc_sec.get("Environment", [])
        assert any("SILVASONIC_SLOT_RECORDING_TIMEOUT_S=120" in e for e in envs)
        assert any("SILVASONIC_SLOT_CONFIRM_TIMEOUT_S=600" in e for e in envs)
        for qos_key in ("MemoryHigh", "MemoryMax", "CPUQuota", "IOWeight", "OOMScoreAdjust"):
            assert qos_key in svc_sec, f"missing ADR-0020 QoS directive {qos_key}"

        # ExecCondition gates strictly to plain boots (tryboot != 1).
        exec_conds = svc_sec.get("ExecCondition", [])
        assert exec_conds, "first-boot unit must gate out trial boots via ExecCondition="
        cond_cmd = exec_conds[0]
        assert "chosen/bootloader/tryboot" in cond_cmd

        dt_file = tmp_path / "tryboot"
        sh_script = cond_cmd.replace("/proc/device-tree/chosen/bootloader/tryboot", str(dt_file))

        # Missing file -> plain boot -> exit 0 (runs).
        assert subprocess.run(sh_script, shell=True, check=False).returncode == 0
        # 0x00000000 -> plain boot -> exit 0 (runs).
        dt_file.write_bytes(struct.pack(">I", 0))
        assert subprocess.run(sh_script, shell=True, check=False).returncode == 0
        # 0x00000001 -> trial boot -> exit 1..254 (skipped cleanly).
        dt_file.write_bytes(struct.pack(">I", 1))
        r_trial = subprocess.run(sh_script, shell=True, check=False)
        assert 1 <= r_trial.returncode <= 254

        # Required unit list stays unchanged (pre-ND5 slot root without first-boot still validates).
        assert "silvasonic-slot-first-boot.service" not in units.REQUIRED_SLOT_UNITS
        assert "silvasonic-slot-first-boot.service" not in units.REQUIRED_ENABLED_UNITS
        pre_nd5_root = tmp_path / "pre-nd5-root"
        shutil.copytree(SLOT_ROOT, pre_nd5_root, symlinks=True)
        (pre_nd5_root / "etc/systemd/system/silvasonic-slot-first-boot.service").unlink()
        (
            pre_nd5_root
            / "etc/systemd/system/multi-user.target.wants/silvasonic-slot-first-boot.service"
        ).unlink()
        assert units.validate_slot_root_units(pre_nd5_root) == []

        # Full ND5 slot root validates cleanly and never orders before any Recorder.
        assert units.validate_slot_root_units(SLOT_ROOT) == []
        _assert_no_switcher_unit_before_recorder(
            (NATIVE_SYSTEMD_DIR, STAGE2_SYSTEMD_DIR, SLOT_UNITS_DIR)
        )

    def test_seeded_fault_first_boot_unit_with_failure_action_reboot_is_caught(
        self, tmp_path: Path
    ) -> None:
        """R2 seeded fault: giving silvasonic-slot-first-boot.service FailureAction=reboot fails."""
        from silvasonic_slot import units
        from silvasonic_slot.switcher import SlotRefusalError

        # 1. Direct FailureAction=reboot in unit file is caught by validate_slot_root_units.
        root_direct = tmp_path / "root-direct"
        shutil.copytree(SLOT_ROOT, root_direct, symlinks=True)
        fb_unit = root_direct / "etc/systemd/system/silvasonic-slot-first-boot.service"
        fb_unit.write_text(
            fb_unit.read_text(encoding="utf-8").replace(
                "[Unit]\n", "[Unit]\nFailureAction=reboot\n", 1
            ),
            encoding="utf-8",
        )
        issues_direct = units.validate_slot_root_units(root_direct)
        assert any(
            "silvasonic-slot-first-boot.service" in i and "FailureAction" in i
            for i in issues_direct
        ), issues_direct

        # 2. FailureAction=reboot added via drop-in is also caught!
        root_dropin = tmp_path / "root-dropin"
        shutil.copytree(SLOT_ROOT, root_dropin, symlinks=True)
        dropin_dir = root_dropin / "etc/systemd/system/silvasonic-slot-first-boot.service.d"
        dropin_dir.mkdir(parents=True)
        (dropin_dir / "99-fault.conf").write_text(
            "[Unit]\nFailureAction=reboot\n", encoding="utf-8"
        )
        issues_dropin = units.validate_slot_root_units(root_dropin)
        assert any(
            "silvasonic-slot-first-boot.service" in i and "FailureAction" in i
            for i in issues_dropin
        ), issues_dropin

        # 3. Ordering first-boot Before= a Recorder is also caught!
        root_before = tmp_path / "root-before"
        shutil.copytree(SLOT_ROOT, root_before, symlinks=True)
        fb_before = root_before / "etc/systemd/system/silvasonic-slot-first-boot.service"
        fb_before.write_text(
            fb_before.read_text(encoding="utf-8").replace(
                "[Unit]\n", "[Unit]\nBefore=silvasonic-recorder@.service\n", 1
            ),
            encoding="utf-8",
        )
        issues_before = units.validate_slot_root_units(root_before)
        assert any(
            "silvasonic-slot-first-boot.service" in i and "Before=" in i for i in issues_before
        ), issues_before

        # 4. activate() refuses to arm a slot whose first-boot unit has FailureAction=reboot.
        h = _make_provisioned_harness(tmp_path / "activate-fault", mark_state="slot_a_passed")
        bad_fb = h.slot_roots["b"] / "etc/systemd/system/silvasonic-slot-first-boot.service"
        bad_fb.write_text(
            bad_fb.read_text(encoding="utf-8").replace(
                "[Unit]\n", "[Unit]\nFailureAction=reboot\n", 1
            ),
            encoding="utf-8",
        )
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().activate()
        assert exc.value.code == "target_units_invalid"
        assert h.boot_backend.tryboot_armed is False

    def test_first_boot_check1_honors_config_derived_timeout_and_shared_check2_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R2: first-boot Check 1 respects config-derived timeout + shared Check 2 deadline."""
        from silvasonic_slot import confirm as confirm_mod

        h = _make_provisioned_harness(tmp_path / "timeouts", with_recorder=False)
        cfg_dir = h.data_dir / "silvasonic" / "config" / "recorder"
        cfg_dir.mkdir(parents=True)
        # segment_duration_s (90) + heartbeat_interval_s (20) + margin (60) = 170 s > 120 s base.
        (cfg_dir / "mic0.json").write_text(
            json.dumps({"stream": {"segment_duration_s": 90}, "heartbeat_interval_s": 20}),
            encoding="utf-8",
        )
        # Register mic0 as starting (not yet recording), then transition to recording at t=150 s
        # (past 120 s base but inside 170 s config-derived limit).
        h.set_recorder("mic0", state="starting", segments_promoted=0)

        fake_now = [1000.0]
        monkeypatch.setattr(confirm_mod.time, "monotonic", lambda: fake_now[0])
        sw = h.make_switcher(recording_timeout_s=120.0, confirm_timeout_s=600.0)

        def advance_poll() -> None:
            fake_now[0] += 50.0
            if fake_now[0] >= 1150.0:
                h.set_recorder("mic0", state="recording", segments_promoted=1)

        sw._env.poll_sleep = advance_poll
        outcome = confirm_mod.run_confirmation(
            env=sw._env,
            expected_release=h.release,
            expected_schema_head=h.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            expected_recording_count=1,
            recording_timeout_s=120.0,
            confirm_timeout_s=600.0,
        )
        assert outcome.ok is True
        assert fake_now[0] == 1150.0

        # Now prove Check 2 shares start_monotonic with Check 1: if Check 1 takes 150 s,
        # Check 2 times out at t=1600 (600 s from start), NOT 1750!
        h2 = _make_provisioned_harness(tmp_path / "shared-budget", with_recorder=False)
        h2.set_recorder("mic0", state="starting", segments_promoted=0)
        h2.api_healthy = False
        cfg_dir2 = h2.data_dir / "silvasonic" / "config" / "recorder"
        cfg_dir2.mkdir(parents=True)
        (cfg_dir2 / "mic0.json").write_text(
            json.dumps({"stream": {"segment_duration_s": 90}, "heartbeat_interval_s": 20}),
            encoding="utf-8",
        )
        fake_now2 = [2000.0]
        monkeypatch.setattr(confirm_mod.time, "monotonic", lambda: fake_now2[0])
        sw2 = h2.make_switcher(recording_timeout_s=120.0, confirm_timeout_s=600.0)

        def advance_poll2() -> None:
            fake_now2[0] += 50.0
            if fake_now2[0] >= 2150.0:
                h2.set_recorder("mic0", state="recording", segments_promoted=1)

        sw2._env.poll_sleep = advance_poll2
        out2 = confirm_mod.run_confirmation(
            env=sw2._env,
            expected_release=h2.release,
            expected_schema_head=h2.schema_head,
            boot_wall_s=0.0,
            pre_switch_recorders={},
            expected_recording_count=1,
            recording_timeout_s=120.0,
            confirm_timeout_s=600.0,
        )
        assert out2.ok is False
        assert out2.failed_check == "api_health"
        assert fake_now2[0] == 2600.0


# ── R3: Happy path + power cut at EVERY write point ──────────────────────────


_POWER_CUT_ROWS: tuple[tuple[str, str, str], ...] = (
    # (kill_point, phase, expected_next_boot_outcome)
    # phase: "first_boot" | "trial_guard" | "trial_confirm" | "failure_write"
    #      | "guard_fallback" | "guard_commit"
    ("first_boot.before_mark_slot_a_passed", "first_boot", "auto_completes_both_slots"),
    ("first_boot.after_mark_slot_a_passed", "first_boot", "auto_completes_both_slots"),
    ("step6.before_state_armed", "first_boot", "auto_completes_both_slots"),
    ("step6.after_state_armed", "first_boot", "stops_trial_unconfirmed_then_activate"),
    ("first_boot.before_mark_trial_armed", "first_boot", "stops_trial_unconfirmed_then_activate"),
    ("first_boot.after_mark_trial_armed", "first_boot", "stops_trial_unconfirmed_then_activate"),
    ("step8.before_trial_started_state", "trial_guard", "stops_trial_unconfirmed_then_activate"),
    ("step8.after_trial_started_state", "trial_guard", "stops_trial_unconfirmed_then_activate"),
    ("step9.before_autoboot_commit", "trial_confirm", "stops_trial_unconfirmed_then_activate"),
    ("step9.after_autoboot_commit", "trial_confirm", "guard_completes_commit_removes_mark"),
    ("step10.before_state_confirmed", "trial_confirm", "guard_completes_commit_removes_mark"),
    ("step10.after_state_confirmed", "trial_confirm", "guard_completes_commit_removes_mark"),
    (
        "step10.after_log_append_before_state",
        "trial_confirm",
        "guard_completes_commit_removes_mark",
    ),
    ("step10.after_log_append", "trial_confirm", "guard_completes_commit_removes_mark"),
    ("step10.before_provisioned_remove", "trial_confirm", "guard_completes_commit_removes_mark"),
    ("step10.after_provisioned_remove", "trial_confirm", "guard_completes_commit_removes_mark"),
    ("step10.after_prune_set_aside", "trial_confirm", "steady_committed_mark_gone"),
    ("first_boot.after_failed_log_before_mark", "failure_write", "failure_re_evaluates_no_reboot"),
    ("first_boot.before_mark_failed", "failure_write", "failure_re_evaluates_no_reboot"),
    ("first_boot.after_mark_failed", "failure_write", "failure_stays_stopped_no_reboot"),
    ("guard.after_recovery_log_before_state", "guard_fallback", "guard_fallback_idempotent"),
    ("guard.before_mark_trial_unconfirmed", "guard_fallback", "guard_fallback_idempotent"),
    ("guard.after_mark_trial_unconfirmed", "guard_fallback", "guard_fallback_idempotent"),
    ("guard.after_recovery_state", "guard_fallback", "guard_fallback_idempotent"),
    ("guard.commit.before_state_confirmed", "guard_commit", "guard_commit_idempotent"),
    ("guard.commit.after_state_confirmed", "guard_commit", "guard_commit_idempotent"),
    (
        "guard.finalize.after_log_append_before_state",
        "guard_commit",
        "guard_commit_idempotent",
    ),
    ("guard.finalize.after_log_append", "guard_commit", "guard_commit_idempotent"),
    (
        "guard.finalize.before_provisioned_remove",
        "guard_commit",
        "guard_commit_idempotent",
    ),
    (
        "guard.finalize.after_provisioned_remove",
        "guard_commit",
        "guard_commit_idempotent",
    ),
    ("guard.finalize.after_prune_set_aside", "guard_commit", "guard_commit_idempotent"),
)


@pytest.mark.unit
class TestR3FirstBootLifecycleAndPowerCuts:
    """R3: full first-boot -> slot-B trial -> commit -> mark removed + power cut at every write."""

    def test_first_boot_happy_path_confirms_both_slots_and_removes_mark(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.state import read_state

        h = _make_provisioned_harness(tmp_path / "happy")
        sw = h.make_switcher()

        # Boot 1: plain boot on slot A.
        g1 = sw.guard()
        assert g1["action"] == "steady"
        assert g1["reboot"] is False
        assert h.provisioned_path.is_file()

        # First-boot acceptance passes on slot A and arms slot B via the normal update path.
        fb1 = sw.first_boot()
        assert fb1["result"] == "trial_armed"
        assert fb1["from_slot"] == "a"
        assert fb1["target_slot"] == "b"
        assert h.boot_backend.tryboot_armed is True
        assert h.boot_backend.default_slot() == "a"

        # state.json has pending_trial (same schema as update) and mark records trial_armed.
        st_armed = read_state(h.state_path)
        assert st_armed is not None
        assert st_armed.confirmed_slot == "a"
        assert st_armed.pending_trial is not None
        assert st_armed.pending_trial.kind == "update"
        assert st_armed.pending_trial.from_slot == "a"
        assert st_armed.pending_trial.to_slot == "b"
        assert st_armed.pending_trial.status == "armed"
        assert "mic0" in st_armed.pending_trial.recorders
        mark_armed = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark_armed["state"] == "trial_armed"
        assert mark_armed["slot_a_passed_at"] is not None

        # Boot 2: firmware boots slot B as a one-shot trial.
        booted_b = h.boot_backend.simulate_boot()
        assert booted_b.slot == "b"
        assert booted_b.is_trial is True
        assert h.boot_backend.tryboot_armed is False

        g2 = sw.guard()
        assert g2["action"] == "trial_started"
        assert g2["reboot"] is False

        # first-boot is a no-op on a trial boot.
        assert sw.first_boot()["result"] == "not_a_plain_boot"

        # Confirm runs the unchanged update confirmation path on slot B.
        h.set_recorder("mic0", release=h.release, state="recording")
        conf = sw.confirm()
        assert conf["result"] == "confirmed"
        assert conf["slot"] == "b"

        # After commit: mark is gone, autoboot.txt is slot B, BOTH slots confirmed!
        assert not h.provisioned_path.exists()
        assert h.boot_backend.default_slot() == "b"
        st_final = read_state(h.state_path)
        assert st_final is not None
        assert st_final.confirmed_slot == "b"
        assert st_final.pending_trial is None
        assert st_final.pending_finalize is None
        assert st_final.slots["a"].status == "confirmed"
        assert st_final.slots["a"].confirmed_once is True
        assert st_final.slots["b"].status == "confirmed"
        assert st_final.slots["b"].confirmed_once is True

        # Subsequent plain boot stays on slot B cleanly; rollback & install are now allowed.
        booted_plain_b = h.boot_backend.simulate_boot()
        assert booted_plain_b.slot == "b"
        assert booted_plain_b.is_trial is False
        assert sw.guard()["action"] == "steady"
        assert sw.first_boot()["result"] == "no_provisioned_mark"
        assert "first_boot" not in sw.status()

        rb = sw.rollback()
        assert rb["kind"] == "rollback"
        assert rb["target_slot"] == "a"

    def test_first_boot_kill_registry_covers_every_row_in_table(self) -> None:
        from silvasonic_slot.switcher import (
            FIRST_BOOT_WRITE_KILL_POINTS,
            GUARD_WRITE_KILL_POINTS,
        )

        tested_points = {row[0] for row in _POWER_CUT_ROWS}
        # guard.install_log.* is unreachable while install is refused under a provisioned mark.
        reachable_guard_points = tuple(
            pt for pt in GUARD_WRITE_KILL_POINTS if not pt.startswith("guard.install_log.")
        )
        expected_points = (*FIRST_BOOT_WRITE_KILL_POINTS, *reachable_guard_points)
        missing = [pt for pt in expected_points if pt not in tested_points]
        assert not missing, f"reachable write kill points missing from test table: {missing}"

    @pytest.mark.parametrize(
        ("kill_point", "phase", "expected"),
        _POWER_CUT_ROWS,
        ids=[row[0] for row in _POWER_CUT_ROWS],
    )
    def test_power_cut_at_write_point_recovers_safely(
        self, tmp_path: Path, kill_point: str, phase: str, expected: str
    ) -> None:
        """One test per row of the ready.md power-cut write-order table (R3)."""
        from silvasonic_slot.state import read_state
        from silvasonic_slot.switcher import SwitcherKilledError

        h = _make_provisioned_harness(tmp_path / f"cut-{kill_point.replace('.', '_')}")
        sw = h.make_switcher()

        # Run up to the target phase, arming the kill hook only for that phase.
        if phase == "first_boot":
            assert sw.guard()["action"] == "steady"
            h.active_kill_point = kill_point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.first_boot()
            assert exc.value.point == kill_point

        elif phase == "trial_guard":
            assert sw.guard()["action"] == "steady"
            assert sw.first_boot()["result"] == "trial_armed"
            booted_b = h.boot_backend.simulate_boot()
            assert booted_b.slot == "b" and booted_b.is_trial is True
            h.active_kill_point = kill_point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.guard()
            assert exc.value.point == kill_point

        elif phase == "trial_confirm":
            assert sw.guard()["action"] == "steady"
            assert sw.first_boot()["result"] == "trial_armed"
            booted_b = h.boot_backend.simulate_boot()
            assert booted_b.slot == "b" and booted_b.is_trial is True
            assert sw.guard()["action"] == "trial_started"
            h.set_recorder("mic0", release=h.release, state="recording")
            h.active_kill_point = kill_point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.confirm()
            assert exc.value.point == kill_point

        elif phase == "failure_write":
            # Use a non-retryable Check 2 failure so after_mark_failed stays stopped (mic1 R6).
            h.api_healthy = False
            assert sw.guard()["action"] == "steady"
            h.active_kill_point = kill_point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.first_boot()
            assert exc.value.point == kill_point

        elif phase == "guard_fallback":
            assert sw.guard()["action"] == "steady"
            assert sw.first_boot()["result"] == "trial_armed"
            booted_b = h.boot_backend.simulate_boot()
            assert booted_b.slot == "b" and booted_b.is_trial is True
            assert sw.guard()["action"] == "trial_started"
            # Power cut during slot B trial -> firmware boots slot A (plain).
            booted_a = h.boot_backend.simulate_boot()
            assert booted_a.slot == "a" and booted_a.is_trial is False
            h.active_kill_point = kill_point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.guard()
            assert exc.value.point == kill_point

        elif phase == "guard_commit":
            assert sw.guard()["action"] == "steady"
            assert sw.first_boot()["result"] == "trial_armed"
            booted_b = h.boot_backend.simulate_boot()
            assert booted_b.slot == "b" and booted_b.is_trial is True
            assert sw.guard()["action"] == "trial_started"
            h.set_recorder("mic0", release=h.release, state="recording")
            # First cut right after autoboot commit so guard on slot B must complete step 10.
            h.active_kill_point = "step9.after_autoboot_commit"
            with pytest.raises(SwitcherKilledError):
                sw.confirm()
            booted_plain_b = h.boot_backend.simulate_boot()
            assert booted_plain_b.slot == "b" and booted_plain_b.is_trial is False
            h.active_kill_point = kill_point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.guard()
            assert exc.value.point == kill_point

        else:
            pytest.fail(f"unknown phase {phase!r}")

        # Power returns: clear kill hook, clear /run tmpfs (volatile), simulate next firmware boot.
        h.active_kill_point = None
        if h.run_dir.exists():
            shutil.rmtree(h.run_dir)
        h.run_dir.mkdir(parents=True)
        h.boot_backend.tryboot_armed = False  # Hardware power cut clears volatile tryboot flag.
        next_boot = h.boot_backend.simulate_boot()
        assert next_boot.is_trial is False

        if expected == "auto_completes_both_slots":
            assert next_boot.slot == "a"
            h.set_recorder("mic0", release=h.release, state="recording")
            assert sw.guard()["action"] == "steady"
            fb = sw.first_boot()
            assert fb["result"] == "trial_armed"
            assert h.boot_backend.tryboot_armed is True
            b_trial = h.boot_backend.simulate_boot()
            assert b_trial.slot == "b" and b_trial.is_trial is True
            assert sw.guard()["action"] == "trial_started"
            h.set_recorder("mic0", release=h.release, state="recording")
            assert sw.confirm()["result"] == "confirmed"
            assert not h.provisioned_path.exists()
            st = read_state(h.state_path)
            assert st is not None and st.confirmed_slot == "b"
            assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once

        elif expected == "stops_trial_unconfirmed_then_activate":
            assert next_boot.slot == "a"
            h.set_recorder("mic0", release=h.release, state="recording")
            g = sw.guard()
            assert g["action"] in ("trial_never_started", "trial_fallback")
            assert g["reboot"] is False
            mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
            assert mark["state"] == "trial_unconfirmed"

            # first-boot MUST NOT re-arm automatically.
            fb = sw.first_boot()
            assert fb["result"] == "already_stopped"
            assert h.boot_backend.tryboot_armed is False

            # Operator activate completes it.
            act = sw.activate()
            assert act["target_slot"] == "b"
            b_trial = h.boot_backend.simulate_boot()
            assert b_trial.slot == "b" and b_trial.is_trial is True
            assert sw.guard()["action"] == "trial_started"
            h.set_recorder("mic0", release=h.release, state="recording")
            assert sw.confirm()["result"] == "confirmed"
            assert not h.provisioned_path.exists()
            st = read_state(h.state_path)
            assert st is not None and st.confirmed_slot == "b"
            assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once

        elif expected == "guard_completes_commit_removes_mark":
            assert next_boot.slot == "b"
            g = sw.guard()
            assert g["action"] in ("commit_completed_by_guard", "step10_finalized_by_guard")
            assert g["reboot"] is False
            assert not h.provisioned_path.exists()
            st = read_state(h.state_path)
            assert st is not None and st.confirmed_slot == "b"
            assert st.pending_trial is None and st.pending_finalize is None
            assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once
            confirmed_entries = [
                e for e in sw.log() if e["result"] == "confirmed" and e["to_slot"] == "b"
            ]
            assert len(confirmed_entries) == 1
            assert sw.first_boot()["result"] == "no_provisioned_mark"

        elif expected == "steady_committed_mark_gone":
            assert next_boot.slot == "b"
            assert not h.provisioned_path.exists()
            assert sw.guard()["action"] == "steady"
            st = read_state(h.state_path)
            assert st is not None and st.confirmed_slot == "b"
            assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once

        elif expected == "failure_re_evaluates_no_reboot":
            assert next_boot.slot == "a"
            h.set_recorder("mic0", release=h.release, state="recording")
            assert sw.guard()["action"] == "steady"
            fb = sw.first_boot()
            assert fb["result"] == "failed"
            assert h.boot_backend.tryboot_armed is False
            assert h.boot_backend.reboot_events == []
            mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
            assert mark["state"] == "failed"
            assert mark["failed_check"] == "api_health"

        elif expected == "failure_stays_stopped_no_reboot":
            assert next_boot.slot == "a"
            assert sw.guard()["action"] == "steady"
            fb = sw.first_boot()
            assert fb["result"] == "already_stopped"
            assert h.boot_backend.tryboot_armed is False
            assert h.boot_backend.reboot_events == []
            assert any(e["result"] == "first_boot_failed" for e in sw.log())

        elif expected == "guard_fallback_idempotent":
            assert next_boot.slot == "a"
            g = sw.guard()
            assert g["action"] in ("trial_fallback", "steady")
            assert g["reboot"] is False
            mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
            assert mark["state"] == "trial_unconfirmed"
            fb_logs = [e for e in sw.log() if e["result"] == "trial_fallback"]
            assert len(fb_logs) == 1
            assert sw.first_boot()["result"] == "already_stopped"
            assert h.boot_backend.tryboot_armed is False

        elif expected == "guard_commit_idempotent":
            assert next_boot.slot == "b"
            g = sw.guard()
            assert g["action"] in (
                "commit_completed_by_guard",
                "step10_finalized_by_guard",
                "steady",
            )
            assert g["reboot"] is False
            assert not h.provisioned_path.exists()
            st = read_state(h.state_path)
            assert st is not None and st.confirmed_slot == "b"
            assert st.pending_trial is None and st.pending_finalize is None
            assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once
            confirmed_entries = [
                e for e in sw.log() if e["result"] == "confirmed" and e["to_slot"] == "b"
            ]
            assert len(confirmed_entries) == 1

        else:
            pytest.fail(f"unknown expected outcome {expected!r}")


# ── R4: Failed or trial unconfirmed — no reboot loop, status line, activate ────


@pytest.mark.unit
class TestR4FailureAndUnconfirmedTrialRecovery:
    """R4: no reboot loop, mark + log record check, one-line status, activate completes."""

    def test_failed_acceptance_records_mark_and_log_no_reboot_and_activate_completes(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.state import read_state
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_provisioned_harness(tmp_path / "fail-slot-a")
        h.api_healthy = False
        sw = h.make_switcher()

        assert sw.guard()["action"] == "steady"
        res = sw.first_boot()
        assert res["result"] == "failed"
        assert res["failed_check"] == "api_health"
        assert h.boot_backend.tryboot_armed is False
        assert h.boot_backend.reboot_events == []

        # Mark records failure, audit log names the failed check.
        mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark["state"] == "failed"
        assert mark["failed_check"] == "api_health"
        assert "api_health" in mark["failure_reason"] or "api" in mark["failure_reason"]
        fail_logs = [e for e in sw.log() if e["result"] == "first_boot_failed"]
        assert len(fail_logs) == 1
        assert "api_health" in fail_logs[0]["reason"]

        # Rebooting plainly does NOT re-arm or loop.
        booted_again = h.boot_backend.simulate_boot()
        assert booted_again.slot == "a" and booted_again.is_trial is False
        assert sw.guard()["action"] == "steady"
        assert sw.first_boot()["result"] == "already_stopped"
        assert h.boot_backend.tryboot_armed is False
        assert h.boot_backend.reboot_events == []

        # silvasonic-slot status says it in one line (plain + JSON).
        p_plain = _run_cli_status(h, as_json=False)
        assert p_plain.returncode == 0, p_plain.stderr
        fb_lines = [ln for ln in p_plain.stdout.splitlines() if ln.startswith("first_boot:")]
        assert len(fb_lines) == 1, p_plain.stdout
        assert "failed" in fb_lines[0]
        assert "api_health" in fb_lines[0]
        assert "activate" in fb_lines[0]

        p_json = _run_cli_status(h, as_json=True)
        assert p_json.returncode == 0, p_json.stderr
        st_json = json.loads(p_json.stdout)
        assert st_json["confirmed_slot"] == "a"
        assert st_json["provisioned"]["state"] == "failed"
        assert "api_health" in st_json["first_boot"]

        # CLI --help exposes first-boot and CLI first-boot exits 1 on failure, 0 when stopped.
        help_proc = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert help_proc.returncode == 0
        assert "first-boot" in help_proc.stdout

        # activate() while still broken refuses without arming.
        with pytest.raises(SlotRefusalError) as exc_still_bad:
            sw.activate()
        assert exc_still_bad.value.code == "first_boot_acceptance_failed"
        assert h.boot_backend.tryboot_armed is False

        # Fix the fault -> activate() runs acceptance on slot A, arms slot B, trial completes!
        h.api_healthy = True
        # A running Recorder keeps its status fresh; the test above may have taken seconds.
        h.set_recorder("mic0", release=h.release, state="recording")
        act = sw.activate()
        assert act["target_slot"] == "b"
        assert h.boot_backend.tryboot_armed is True

        b_trial = h.boot_backend.simulate_boot()
        assert b_trial.slot == "b" and b_trial.is_trial is True
        assert sw.guard()["action"] == "trial_started"
        h.set_recorder("mic0", release=h.release, state="recording")
        assert sw.confirm()["result"] == "confirmed"
        assert not h.provisioned_path.exists()
        st = read_state(h.state_path)
        assert st is not None and st.confirmed_slot == "b"
        assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once

    def test_unconfirmed_slot_b_trial_stays_on_a_no_loop_status_and_activate_completes(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.state import read_state

        h = _make_provisioned_harness(tmp_path / "unconfirmed-b")
        sw = h.make_switcher()

        # Boot 1 (slot A): passes and arms slot B once.
        assert sw.guard()["action"] == "steady"
        assert sw.first_boot()["result"] == "trial_armed"

        # Boot 2 (slot B trial): Gateway fails -> confirm logs confirm_failed and reboots to A.
        b1 = h.boot_backend.simulate_boot()
        assert b1.slot == "b" and b1.is_trial is True
        assert sw.guard()["action"] == "trial_started"
        h.gateway_healthy = False
        h.set_recorder("mic0", release=h.release, state="recording")
        c1 = sw.confirm()
        assert c1["result"] == "failed"
        assert c1["failed_check"] == "gateway_health"
        assert h.boot_backend.reboot_events[-1] == "plain_reboot"

        # Boot 3 (slot A plain): guard records trial_unconfirmed; first-boot does NOT re-arm!
        a2 = h.boot_backend.simulate_boot()
        assert a2.slot == "a" and a2.is_trial is False
        g_back = sw.guard()
        assert g_back["action"] == "trial_fallback"
        assert g_back["reboot"] is False
        assert sw.first_boot()["result"] == "already_stopped"
        assert h.boot_backend.tryboot_armed is False

        mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark["state"] == "trial_unconfirmed"
        assert any(e["result"] == "confirm_failed" and "gateway" in e["reason"] for e in sw.log())
        assert any(e["result"] == "trial_fallback" for e in sw.log())

        # status says it in one line.
        p_plain = _run_cli_status(h, as_json=False)
        assert p_plain.returncode == 0, p_plain.stderr
        fb_lines = [ln for ln in p_plain.stdout.splitlines() if ln.startswith("first_boot:")]
        assert len(fb_lines) == 1, p_plain.stdout
        assert "trial_unconfirmed" in fb_lines[0]
        assert "activate" in fb_lines[0]

        # Fix Gateway -> operator runs activate -> trial on slot B succeeds and removes mark.
        h.gateway_healthy = True
        h.set_recorder("mic0", release=h.release, state="recording")
        act = sw.activate()
        assert act["target_slot"] == "b"
        b2 = h.boot_backend.simulate_boot()
        assert b2.slot == "b" and b2.is_trial is True
        assert sw.guard()["action"] == "trial_started"
        h.set_recorder("mic0", release=h.release, state="recording")
        assert sw.confirm()["result"] == "confirmed"
        assert not h.provisioned_path.exists()
        st = read_state(h.state_path)
        assert st is not None and st.confirmed_slot == "b"
        assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once


# ── R5: Not enough microphones, no network, no clock ─────────────────────────


@pytest.mark.unit
class TestR5NotEnoughMicsNoNetworkNoClock:
    """R5: dedicated tests for not enough microphones, no network, and no clock."""

    def test_not_enough_microphones_fails_cleanly_and_standby_does_not_count(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.state import read_state
        from silvasonic_slot.switcher import SlotRefusalError

        # Expect 2 microphones, only 1 recording + 1 in standby -> MUST FAIL Check 1!
        h = _make_provisioned_harness(
            tmp_path / "mics-short", microphones_expected=2, with_recorder=False
        )
        h.set_recorder("mic0", state="recording")
        h.set_recorder("mic1", state="standby", reason="device_missing")
        sw = h.make_switcher()

        res = sw.first_boot()
        assert res["result"] == "failed"
        assert res["failed_check"] == "check1_recorder"
        assert "2" in res["reason"] and "1" in res["reason"]
        assert h.boot_backend.tryboot_armed is False
        assert h.boot_backend.reboot_events == []
        mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark["state"] == "failed"
        assert mark["failed_check"] == "check1_recorder"

        # Standby alone with microphones_expected=1 also fails Check 1 (no "before" to preserve).
        h_sby = _make_provisioned_harness(
            tmp_path / "mics-standby", microphones_expected=1, with_recorder=False
        )
        h_sby.set_recorder("mic0", state="standby", reason="device_missing")
        res_sby = h_sby.make_switcher().first_boot()
        assert res_sby["result"] == "failed"
        assert res_sby["failed_check"] == "check1_recorder"
        assert h_sby.boot_backend.tryboot_armed is False

        # Once the 2nd microphone starts recording, activate completes both slots.
        h.set_recorder("mic1", state="recording")
        act = sw.activate()
        assert act["target_slot"] == "b"
        st_armed = read_state(h.state_path)
        assert st_armed is not None and st_armed.pending_trial is not None
        assert set(st_armed.pending_trial.recorders.keys()) == {"mic0", "mic1"}

        # If activate is called in trial_unconfirmed with < microphones_expected recording, refuse!
        h_unconf = _make_provisioned_harness(
            tmp_path / "mics-unconf",
            microphones_expected=2,
            mark_state="trial_unconfirmed",
            with_recorder=False,
        )
        h_unconf.set_recorder("mic0", state="recording")
        with pytest.raises(SlotRefusalError) as exc_short:
            h_unconf.make_switcher().activate()
        assert exc_short.value.code == "recorders_not_recording"

        # microphones_expected=0 passes Check 1 with zero Recorders (Check 2 still runs).
        h_zero = _make_provisioned_harness(
            tmp_path / "mics-zero", microphones_expected=0, with_recorder=False
        )
        fb_zero = h_zero.make_switcher().first_boot()
        assert fb_zero["result"] == "trial_armed"

    def test_no_network_is_no_reason_to_fail_acceptance_is_local(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5: with all external network blocked, local acceptance + slot B trial succeed."""
        import socket

        from silvasonic_slot.state import read_state

        real_create_connection = socket.create_connection

        def _block_non_loopback(address: tuple[str, int], *args: Any, **kwargs: Any) -> Any:
            host = address[0]
            if host not in ("127.0.0.1", "::1", "localhost"):
                raise OSError(f"network unreachable in offline bench test: {host}")
            return real_create_connection(address, *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", _block_non_loopback)

        h = _make_provisioned_harness(tmp_path / "no-network")
        h.clock_synced = False
        # Verify no fleet config exists either.
        assert not (h.identity_dir / "fleet.env").exists()
        sw = h.make_switcher()

        assert sw.guard()["action"] == "steady"
        assert sw.first_boot()["result"] == "trial_armed"

        b_trial = h.boot_backend.simulate_boot()
        assert b_trial.slot == "b" and b_trial.is_trial is True
        assert sw.guard()["action"] == "trial_started"
        h.set_recorder("mic0", release=h.release, state="recording")
        assert sw.confirm()["result"] == "confirmed"
        assert not h.provisioned_path.exists()
        st = read_state(h.state_path)
        assert st is not None and st.confirmed_slot == "b"
        assert st.slots["a"].confirmed_once and st.slots["b"].confirmed_once

    def test_no_clock_epoch_and_backwards_jump_across_reboot_still_accept(
        self, tmp_path: Path
    ) -> None:
        """R5: unsynced clock (1970 epoch and backwards jump across reboot) completes cleanly."""
        from silvasonic_slot.state import read_state

        # Subcase A: unsynced clock at 1970-01-01T00:00:30Z -> 1970-01-01T00:00:55Z.
        h1 = _make_provisioned_harness(tmp_path / "no-clock-epoch", with_recorder=False)
        h1.clock_synced = False
        h1.now_utc = dt.datetime(1970, 1, 1, 0, 0, 30, tzinfo=dt.UTC)
        h1.set_recorder("mic0", wall_s=20.0, segments_promoted=1)
        sw1 = h1.make_switcher()

        assert sw1.guard()["action"] == "steady"
        assert sw1.first_boot()["result"] == "trial_armed"

        b1 = h1.boot_backend.simulate_boot()
        assert b1.slot == "b" and b1.is_trial is True
        h1.now_utc = dt.datetime(1970, 1, 1, 0, 0, 55, tzinfo=dt.UTC)
        assert sw1.guard()["action"] == "trial_started"
        h1.set_recorder("mic0", wall_s=55.0, segments_promoted=1)
        assert sw1.confirm()["result"] == "confirmed"
        assert not h1.provisioned_path.exists()
        st1 = read_state(h1.state_path)
        assert st1 is not None and st1.confirmed_slot == "b"
        assert st1.slots["a"].confirmed_once and st1.slots["b"].confirmed_once

        # Subcase B: unsynced clock resets backwards across reboot (2026 -> 1970, dead RTC).
        h2 = _make_provisioned_harness(tmp_path / "no-clock-backwards", with_recorder=False)
        h2.clock_synced = False
        h2.now_utc = dt.datetime(2026, 12, 24, 12, 0, 30, tzinfo=dt.UTC)
        h2.set_recorder("mic0", wall_s=h2.now_utc.timestamp(), segments_promoted=1)
        sw2 = h2.make_switcher()

        assert sw2.guard()["action"] == "steady"
        assert sw2.first_boot()["result"] == "trial_armed"

        b2 = h2.boot_backend.simulate_boot()
        assert b2.slot == "b" and b2.is_trial is True
        h2.now_utc = dt.datetime(1970, 1, 1, 0, 0, 15, tzinfo=dt.UTC)
        assert sw2.guard()["action"] == "trial_started"
        h2.set_recorder("mic0", wall_s=15.0, segments_promoted=1)
        assert sw2.confirm()["result"] == "confirmed"
        assert not h2.provisioned_path.exists()

        # Control: when clock IS synced, a segment older than boot_wall_s is STILL rejected!
        h3 = _make_provisioned_harness(tmp_path / "synced-rejects-stale", with_recorder=False)
        h3.clock_synced = True
        now_s = time.time()
        h3.now_utc = dt.datetime.fromtimestamp(now_s, dt.UTC)
        h3.set_recorder("mic0", wall_s=now_s, segments_promoted=1)
        sw3 = h3.make_switcher()
        assert sw3.first_boot()["result"] == "trial_armed"
        b3 = h3.boot_backend.simulate_boot()
        assert b3.slot == "b" and b3.is_trial is True
        assert sw3.guard()["action"] == "trial_started"
        # Stale segment 60 s older than boot_wall_s while clock is synced -> rejected!
        h3.set_recorder("mic0", wall_s=now_s - 60.0, segments_promoted=1)
        c3 = sw3.confirm()
        assert c3["result"] == "failed"
        assert c3["failed_check"] == "check1_recorder"

    def test_m1_without_mark_unsynced_backwards_clock_keeps_base_behavior(
        self, tmp_path: Path
    ) -> None:
        """M1: without provisioned.json, an unsynced backwards clock still fails Check 1."""
        h = _make_provisioned_harness(
            tmp_path / "no-mark-backwards-clock",
            microphones_expected=None,
            with_recorder=False,
        )
        assert not h.provisioned_path.exists()
        h.clock_synced = False
        arm_time = dt.datetime(2026, 12, 24, 12, 0, 30, tzinfo=dt.UTC)
        h.now_utc = arm_time
        h.set_recorder("mic0", wall_s=arm_time.timestamp(), segments_promoted=1)
        sw = h.make_switcher()

        assert sw.activate()["target_slot"] == "b"
        booted_b = h.boot_backend.simulate_boot()
        assert booted_b.slot == "b" and booted_b.is_trial is True
        assert sw.guard()["action"] == "trial_started"

        # Clock returns one hour earlier on an ordinary (no-mark) update: must fail Check 1.
        earlier = arm_time - dt.timedelta(hours=1)
        h.now_utc = earlier
        h.set_recorder("mic0", wall_s=earlier.timestamp(), segments_promoted=1)
        conf = sw.confirm()
        assert conf["result"] == "failed"
        assert conf["failed_check"] == "check1_recorder"
        assert "recorder_segment_older_than_switch" in conf["reason"]


@pytest.mark.unit
class TestReview1DefectRegressions:
    """Regression tests for review_1 findings M2, M3, M4, and L1."""

    @pytest.mark.parametrize(
        "mark_state",
        ["pending", "slot_a_passed", "trial_armed", "failed", "trial_unconfirmed"],
    )
    def test_m2_guard_and_first_boot_never_delete_mark_on_manual_autoboot_switch(
        self, tmp_path: Path, mark_state: str
    ) -> None:
        """M2: manual autoboot.txt switch to slot B (state_followed_autoboot) must keep mark."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_provisioned_harness(
            tmp_path / f"m2-manual-{mark_state}",
            mark_state=mark_state,
        )
        h.boot_backend.seed_autoboot("b")
        booted = h.boot_backend.simulate_boot()
        assert booted.slot == "b" and booted.is_trial is False

        sw = h.make_switcher()
        g = sw.guard()
        assert g["action"] == "state_followed_autoboot"
        assert h.provisioned_path.is_file(), f"guard deleted mark for state={mark_state!r}"

        # Running first-boot afterwards must ALSO not delete the mark without a real commit.
        fb = sw.first_boot()
        assert fb["result"] != "already_completed"
        assert h.provisioned_path.is_file(), f"first_boot deleted mark for state={mark_state!r}"

        # install, rollback, and activate must all refuse while the mark exists on slot B.
        bundle = h.build_bundle()
        with pytest.raises(SlotRefusalError) as exc_inst:
            sw.install(bundle)
        assert exc_inst.value.code == "provisioning_incomplete"
        with pytest.raises(SlotRefusalError) as exc_rb:
            sw.rollback()
        assert exc_rb.value.code == "provisioning_incomplete"
        with pytest.raises(SlotRefusalError) as exc_act:
            sw.activate()
        assert exc_act.value.code == "slot_not_written"

        # L4: status must NOT recommend `activate` when inactive slot is not `written`,
        # and must instead name the ADR-0057 §2.6 remedy (write the medium again).
        p_status = _run_cli_status(h, as_json=False)
        assert p_status.returncode == 0, p_status.stderr
        fb_lines = [ln for ln in p_status.stdout.splitlines() if ln.startswith("first_boot:")]
        assert len(fb_lines) == 1, p_status.stdout
        assert "activate" not in fb_lines[0], fb_lines[0]
        assert "write the medium again" in fb_lines[0], fb_lines[0]

    def test_m3_io_error_while_arming_records_failure_in_mark_and_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: missing boot-b or EIO while arming records failed mark + audit log, no loop."""
        import errno

        from silvasonic_slot import switcher as switcher_mod

        # Subcase 1: boot-b partition file missing when arming.
        h1 = _make_provisioned_harness(tmp_path / "m3-missing-boot-b")
        h1.partitions["boot-b"].unlink()
        sw1 = h1.make_switcher()

        assert sw1.guard()["action"] == "steady"
        res1 = sw1.first_boot()
        assert res1["result"] == "failed"
        assert res1["failed_check"] == "boot_partition_read_error"
        assert h1.boot_backend.tryboot_armed is False
        assert h1.boot_backend.reboot_events == []
        mark1 = json.loads(h1.provisioned_path.read_text(encoding="utf-8"))
        assert mark1["state"] == "failed"
        assert mark1["failed_check"] == "boot_partition_read_error"
        fail_logs1 = [e for e in sw1.log() if e["result"] == "first_boot_failed"]
        assert len(fail_logs1) == 1
        assert "boot_partition_read_error" in fail_logs1[0]["reason"]
        # Next plain boot must NOT repeat acceptance or arm by itself.
        assert sw1.first_boot()["result"] == "already_stopped"

        # Subcase 2: EIO while reading boot-b during hash_partition_prefix.
        h2 = _make_provisioned_harness(tmp_path / "m3-eio-boot-b")

        def _raise_eio(_path: Path, _size: int) -> str:
            raise OSError(errno.EIO, "simulated media read error")

        monkeypatch.setattr(switcher_mod, "hash_partition_prefix", _raise_eio)
        sw2 = h2.make_switcher()
        res2 = sw2.first_boot()
        assert res2["result"] == "failed"
        assert res2["failed_check"] == "boot_partition_read_error"
        mark2 = json.loads(h2.provisioned_path.read_text(encoding="utf-8"))
        assert mark2["state"] == "failed"
        assert mark2["failed_check"] == "boot_partition_read_error"
        assert any(
            e["result"] == "first_boot_failed" and "boot_partition_read_error" in e["reason"]
            for e in sw2.log()
        )

    def test_m4_refused_activate_preserves_failure_and_next_boot_does_not_auto_arm(
        self, tmp_path: Path
    ) -> None:
        """M4: refused activate records failure so the next plain boot never arms by itself."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_provisioned_harness(tmp_path / "m4-refused-activate")
        h.api_healthy = False
        sw = h.make_switcher()

        # First boot fails on API health.
        assert sw.first_boot()["result"] == "failed"
        h.api_healthy = True

        # Corrupt boot-b so _arm_trial refuses after slot-A acceptance passes inside activate().
        good_boot_b = h.partitions["boot-b"].read_bytes()
        bad_boot_b = bytearray(good_boot_b)
        bad_boot_b[0] ^= 0xFF
        h.partitions["boot-b"].write_bytes(bytes(bad_boot_b))

        with pytest.raises(SlotRefusalError) as exc:
            sw.activate()
        assert exc.value.code == "boot_partition_hash_mismatch"
        assert h.boot_backend.tryboot_armed is False

        # Mark must record failed with the refusal code (NOT slot_a_passed!) and log it.
        mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark["state"] == "failed"
        assert mark["failed_check"] == "boot_partition_hash_mismatch"
        assert any(
            e["result"] == "first_boot_failed" and "boot_partition_hash_mismatch" in e["reason"]
            for e in sw.log()
        )
        p_status = _run_cli_status(h, as_json=False)
        assert "failed" in p_status.stdout and "boot_partition_hash_mismatch" in p_status.stdout

        # Repair boot-b and simulate next plain boot: first-boot MUST NOT arm by itself!
        h.partitions["boot-b"].write_bytes(good_boot_b)
        booted_a = h.boot_backend.simulate_boot()
        assert booted_a.slot == "a" and booted_a.is_trial is False
        assert sw.guard()["action"] == "steady"
        fb = sw.first_boot()
        assert fb["result"] == "already_stopped"
        assert h.boot_backend.tryboot_armed is False

    def test_l1_cli_first_boot_exit_codes_and_real_binary_wiring(self, tmp_path: Path) -> None:
        """L1: cli.main(['first-boot']) exits 1 on failure, 0 when stopped/no-mark; real binary."""
        import argparse
        import contextlib
        import io
        from unittest import mock

        from silvasonic_slot import cli
        from silvasonic_slot.switcher import SlotSwitcher

        def _run_cli_first_boot(harness: _ProvisionedHarness) -> tuple[int, str]:
            def _builder(args: argparse.Namespace) -> SlotSwitcher:
                _ = args
                sw: SlotSwitcher = harness.make_switcher()
                return sw

            buf = io.StringIO()
            with (
                mock.patch.object(cli, "_build_default_switcher", side_effect=_builder),
                contextlib.redirect_stdout(buf),
            ):
                rc = cli.main(["--json", "first-boot"])
            return rc, buf.getvalue()

        # 1. Failing acceptance -> EXIT_ERROR (1) so systemd marks the unit failed.
        h_fail = _make_provisioned_harness(tmp_path / "l1-fail")
        h_fail.api_healthy = False
        rc_fail, out_fail = _run_cli_first_boot(h_fail)
        assert rc_fail == cli.EXIT_ERROR
        assert json.loads(out_fail)["result"] == "failed"

        # 2. Already stopped (failed mark on subsequent boot) -> EXIT_OK (0).
        rc_stopped, out_stopped = _run_cli_first_boot(h_fail)
        assert rc_stopped == cli.EXIT_OK
        assert json.loads(out_stopped)["result"] == "already_stopped"

        # 3. No mark -> EXIT_OK (0).
        h_none = _make_provisioned_harness(tmp_path / "l1-none", microphones_expected=None)
        rc_none, out_none = _run_cli_first_boot(h_none)
        assert rc_none == cli.EXIT_OK
        assert json.loads(out_none)["result"] == "no_provisioned_mark"

        # 4. Real silvasonic-slot binary wiring on a trial device tree -> EXIT_OK, not_a_plain_boot.
        dt_root = tmp_path / "l1-dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 4))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 1))
        env = dict(os.environ)
        env["SILVASONIC_SLOT_DT_ROOT"] = str(dt_root)
        proc = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--json", "first-boot"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {"result": "not_a_plain_boot", "slot": "b"}

    def test_m5_vm_n9_mask_and_unmask_restores_recorder_unit_file(self, tmp_path: Path) -> None:
        """M5: masking and unmasking silvasonic-recorder@.service preserves the real unit file."""
        import importlib.util

        from silvasonic.test_utils.station_vm import read_ext4_file_optional

        vm_mod_path = ROOT / "tests" / "vm" / "test_slot_first_boot.py"
        spec = importlib.util.spec_from_file_location("_vm_test_slot_first_boot", vm_mod_path)
        assert spec is not None and spec.loader is not None
        vm_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vm_mod)

        # Build a tiny sparse GPT disk image with one 4 MiB ext4 `root-a` partition.
        stage = tmp_path / "root-a-stage"
        unit_rel = Path("etc/systemd/system/silvasonic-recorder@.service")
        unit_content = b"[Unit]\nDescription=Test Recorder\n[Service]\nExecStart=/bin/true\n"
        (stage / unit_rel).parent.mkdir(parents=True)
        (stage / unit_rel).write_bytes(unit_content)

        part_img = tmp_path / "root-a.ext4"
        with part_img.open("wb") as fh:
            fh.truncate(4 * 1024 * 1024)
        subprocess.run(
            ["mke2fs", "-q", "-t", "ext4", "-d", str(stage), str(part_img)],
            check=True,
            capture_output=True,
        )

        disk = tmp_path / "m5-disk.raw"
        with disk.open("wb") as fh:
            fh.truncate(8 * 1024 * 1024)
        sfdisk_script = (
            "label: gpt\n"
            "unit: sectors\n"
            "start=2048, size=8192, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name=root-a\n"
        )
        subprocess.run(
            ["sfdisk", "--quiet", str(disk)],
            input=sfdisk_script.encode("ascii"),
            check=True,
            capture_output=True,
        )
        with disk.open("r+b") as dst, part_img.open("rb") as src:
            dst.seek(2048 * 512)
            dst.write(src.read())

        saved = vm_mod.mask_recorder_unit_on_disk(disk, "root-a")
        assert saved == unit_content
        # Masked symlink points to /dev/null (no longer readable as a regular unit file).
        stat_masked = subprocess.run(
            [
                "debugfs",
                "-R",
                "stat /etc/systemd/system/silvasonic-recorder@.service",
                f"{disk}?offset={2048 * 512}",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "Type: symlink" in stat_masked
        assert "/dev/null" in stat_masked

        # Unmasking restores the exact original unit file bytes as a regular file!
        vm_mod.unmask_recorder_unit_on_disk(disk, "root-a", saved)
        restored = read_ext4_file_optional(
            disk, "root-a", "/etc/systemd/system/silvasonic-recorder@.service"
        )
        assert restored == unit_content


@pytest.mark.unit
class TestReviewRun1LowFindings:
    """Tests for review_run1.md findings L1, L3, L4, L5, and L6 (per chief_1.md)."""

    def test_l1_activate_io_error_records_failure_and_next_boot_does_not_arm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: OSError inside activate() leaves mark failed, logs once, next boot arms nothing."""
        import errno

        from silvasonic_slot import switcher as switcher_mod

        h = _make_provisioned_harness(tmp_path / "l1-activate-enospc")
        h.api_healthy = False
        sw = h.make_switcher()

        assert sw.first_boot()["result"] == "failed"
        logs_after_first = len([e for e in sw.log() if e["result"] == "first_boot_failed"])
        assert logs_after_first == 1
        h.api_healthy = True

        # Simulate ENOSPC when step 6 writes state.json inside _arm_trial().
        real_write_state = switcher_mod.write_state_durable

        def _fail_enospc(*args: Any, **kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(switcher_mod, "write_state_durable", _fail_enospc)
        with pytest.raises(OSError, match="No space left on device"):
            sw.activate()

        mark = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert mark["state"] == "failed"
        assert mark["failed_check"] == "arm_io_error"
        fail_logs = [e for e in sw.log() if e["result"] == "first_boot_failed"]
        assert len(fail_logs) == logs_after_first + 1
        assert "arm_io_error" in fail_logs[-1]["reason"]

        # Restore writes and simulate next plain boot: first-boot MUST NOT arm by itself.
        monkeypatch.setattr(switcher_mod, "write_state_durable", real_write_state)
        booted_a = h.boot_backend.simulate_boot()
        assert booted_a.slot == "a" and booted_a.is_trial is False
        assert sw.guard()["action"] == "steady"
        assert sw.first_boot()["result"] == "already_stopped"
        assert h.boot_backend.tryboot_armed is False

    def test_l3_multiline_reason_flattened_to_one_line_in_mark_and_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: multi-line tool output is flattened to one line in mark and `status`."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_provisioned_harness(tmp_path / "l3-multiline")
        sw = h.make_switcher()

        multiline_msg = (
            "failed to mount root-b (ro): mount: /run/silvasonic-slot/mnt-root-b: wrong fs type.\n"
            "       dmesg(1) may have more information after failed mount system call.\r\n"
        )

        def _fail_mount(*_args: Any, **_kwargs: Any) -> Any:
            raise SlotRefusalError("slot_mount_failed", multiline_msg)

        monkeypatch.setattr(sw, "_mount_slot_root", _fail_mount)
        res = sw.first_boot()
        assert res["result"] == "failed"

        # Stored mark must contain a single-line failure_reason with no CR or LF.
        mark_doc = json.loads(h.provisioned_path.read_text(encoding="utf-8"))
        assert "\n" not in mark_doc["failure_reason"]
        assert "\r" not in mark_doc["failure_reason"]
        assert "wrong fs type." in mark_doc["failure_reason"]
        assert "dmesg(1)" in mark_doc["failure_reason"]

        # Plain `silvasonic-slot status` must emit the entire first_boot entry on ONE line.
        p_plain = _run_cli_status(h, as_json=False)
        assert p_plain.returncode == 0, p_plain.stderr
        lines = p_plain.stdout.splitlines()
        fb_lines = [ln for ln in lines if ln.startswith("first_boot:")]
        assert len(fb_lines) == 1, p_plain.stdout
        assert "dmesg(1)" in fb_lines[0]
        assert "activate" in fb_lines[0]
        assert len(lines) == 9, f"expected 8 slot lines + 1 first_boot line, got {lines!r}"

        # Even if an existing mark on disk already contains embedded newlines, status stays 1 line.
        mark_doc["failure_reason"] = "line one\nline two\r\nline three"
        h.provisioned_path.write_text(json.dumps(mark_doc), encoding="utf-8")
        p_existing = _run_cli_status(h, as_json=False)
        assert p_existing.returncode == 0, p_existing.stderr
        existing_lines = p_existing.stdout.splitlines()
        assert len(existing_lines) == 9, existing_lines
        fb_existing = next(ln for ln in existing_lines if ln.startswith("first_boot:"))
        assert "line one line two line three" in fb_existing
        assert "activate" in fb_existing

    def test_l4_unreadable_mark_status_names_write_medium_again_not_activate(
        self, tmp_path: Path
    ) -> None:
        """L4: an unreadable mark refuses activate and status recommends writing the medium."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_provisioned_harness(tmp_path / "l4-corrupt-mark")
        h.provisioned_path.write_text("{corrupt\njson", encoding="utf-8")
        sw = h.make_switcher()

        with pytest.raises(SlotRefusalError) as exc:
            sw.activate()
        assert exc.value.code == "provisioned_mark_invalid"

        p_plain = _run_cli_status(h, as_json=False)
        assert p_plain.returncode == 0, p_plain.stderr
        lines = p_plain.stdout.splitlines()
        assert len(lines) == 9, lines
        fb_line = next(ln for ln in lines if ln.startswith("first_boot:"))
        assert "invalid" in fb_line
        assert "activate" not in fb_line
        assert "write the medium again" in fb_line

    def test_l5_synced_clock_checks_recorder_status_age_while_unsynced_unchanged(
        self, tmp_path: Path
    ) -> None:
        """L5: synced clock rejects stale Recorder status/segments on first-boot and activate."""
        from silvasonic_slot.switcher import SlotRefusalError

        now = dt.datetime(2026, 12, 24, 15, 0, 0, tzinfo=dt.UTC)
        two_hours_ago = (now - dt.timedelta(hours=2)).timestamp()

        # 1. Synced clock + stale status.json (both mtime and timestamp/last_segment_at 2 h old).
        h_stale = _make_provisioned_harness(tmp_path / "l5-synced-stale", with_recorder=False)
        h_stale.clock_synced = True
        h_stale.now_utc = now
        h_stale.set_recorder("mic0", wall_s=two_hours_ago, segments_promoted=3)
        status_file = h_stale.run_dir / "recorders" / "mic0" / "status.json"
        os.utime(status_file, (two_hours_ago, two_hours_ago))

        sw_stale = h_stale.make_switcher()
        res_fb = sw_stale.first_boot()
        assert res_fb["result"] == "failed"
        assert res_fb["failed_check"] == "check1_recorder"
        assert "status_stale" in res_fb["reason"]
        assert h_stale.boot_backend.tryboot_armed is False

        # activate() with synced clock and stale status (even fresh mtime, 2 h old segment) fails!
        h_stale.set_recorder("mic0", wall_s=two_hours_ago, segments_promoted=3)
        with pytest.raises(SlotRefusalError) as exc_act:
            sw_stale.activate()
        assert exc_act.value.code == "first_boot_acceptance_failed"
        assert "check1_recorder" in str(exc_act.value)
        assert h_stale.boot_backend.tryboot_armed is False

        # 2. Unsynchronized clock: old timestamp still passes (unchanged without synced clock).
        h_unsync = _make_provisioned_harness(tmp_path / "l5-unsynced-ok", with_recorder=False)
        h_unsync.clock_synced = False
        h_unsync.now_utc = now
        h_unsync.set_recorder("mic0", wall_s=two_hours_ago, segments_promoted=3)
        os.utime(
            h_unsync.run_dir / "recorders" / "mic0" / "status.json",
            (two_hours_ago, two_hours_ago),
        )
        res_unsync = h_unsync.make_switcher().first_boot()
        assert res_unsync["result"] == "trial_armed"

    def test_l6_synced_clock_stepped_backwards_with_mark_still_rejects_old_segment(
        self, tmp_path: Path
    ) -> None:
        """L6: with mark present and synced clock stepped backwards, old segment is rejected."""
        h = _make_provisioned_harness(tmp_path / "l6-synced-backwards", with_recorder=False)
        h.clock_synced = True
        arm_time = dt.datetime(2026, 12, 24, 12, 0, 30, tzinfo=dt.UTC)
        h.now_utc = arm_time
        h.set_recorder("mic0", wall_s=arm_time.timestamp(), segments_promoted=1)
        sw = h.make_switcher()

        assert sw.first_boot()["result"] == "trial_armed"
        assert h.provisioned_path.is_file()

        booted_b = h.boot_backend.simulate_boot()
        assert booted_b.slot == "b" and booted_b.is_trial is True
        assert sw.guard()["action"] == "trial_started"

        # Synchronized clock is behind arm_time (now_utc < boot_wall_s) with an old segment:
        # must NOT clamp boot_wall_s to 0.0 when clock_synced is True!
        earlier = arm_time - dt.timedelta(hours=1)
        h.now_utc = earlier
        h.set_recorder("mic0", wall_s=earlier.timestamp(), segments_promoted=1)
        conf = sw.confirm()
        assert conf["result"] == "failed"
        assert conf["failed_check"] == "check1_recorder"
        assert "recorder_segment_older_than_switch" in conf["reason"]
