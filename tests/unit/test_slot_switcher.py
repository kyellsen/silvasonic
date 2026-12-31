"""Unit tests for silvasonic-slot switcher, kill hooks, confirmation, and signatures.

Covers ADR-0044 §5.4, §5.5, §5.7 (cases 3, 4, 6, 7, 8, 10, 13) and brief
requirements R2, R3, R6, R8.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_ROOT = ROOT / "deploy" / "slot"
SLOT_LIB = SLOT_ROOT / "usr" / "local" / "libexec"
SLOT_BIN = SLOT_ROOT / "usr" / "local" / "sbin" / "silvasonic-slot"
SCRIPTS_DIR = ROOT / "scripts"
STATION_APPLICATION_ID = 0x5356534E

for _p in (SLOT_LIB, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _generate_cert(
    tmp_path: Path,
    *,
    name: str,
    days: int = 30,
    not_before_offset_days: int | None = None,
    not_after_offset_days: int | None = None,
) -> tuple[Path, Path]:
    """Generate an ephemeral self-signed X.509 key/cert in ``tmp_path`` (never committed)."""
    key_path = tmp_path / f"{name}.key.pem"
    cert_path = tmp_path / f"{name}.cert.pem"

    if not_before_offset_days is None and not_after_offset_days is None:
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
                str(days),
                "-subj",
                f"/CN=silvasonic-test-{name}",
            ],
            check=True,
            capture_output=True,
        )
        return key_path, cert_path

    # Use openssl ca/x509 with explicit start/end dates for expired & future-dated certs.
    csr_path = tmp_path / f"{name}.csr.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(csr_path),
            "-subj",
            f"/CN=silvasonic-test-{name}",
        ],
        check=True,
        capture_output=True,
    )
    now = dt.datetime.now(dt.UTC)
    nb = now + dt.timedelta(days=not_before_offset_days or -10)
    na = now + dt.timedelta(days=not_after_offset_days or 10)
    ca_dir = tmp_path / f"ca-{name}"
    ca_dir.mkdir(exist_ok=True)
    index_txt = ca_dir / "index.txt"
    index_txt.write_text("", encoding="utf-8")
    serial_txt = ca_dir / "serial"
    serial_txt.write_text("01\n", encoding="utf-8")
    cnf = ca_dir / "openssl.cnf"
    cnf.write_text(
        "[ca]\n"
        "default_ca = CA_default\n"
        "[CA_default]\n"
        f"dir = {ca_dir}\n"
        f"database = {index_txt}\n"
        f"serial = {serial_txt}\n"
        f"new_certs_dir = {ca_dir}\n"
        "default_md = sha256\n"
        "policy = policy_any\n"
        "unique_subject = no\n"
        "[policy_any]\n"
        "commonName = supplied\n",
        encoding="utf-8",
    )
    # OpenSSL ca needs a self-signed cert first, or use `openssl ca -selfsign`.
    fmt = "%Y%m%d%H%M%SZ"
    subprocess.run(
        [
            "openssl",
            "ca",
            "-batch",
            "-selfsign",
            "-config",
            str(cnf),
            "-keyfile",
            str(key_path),
            "-in",
            str(csr_path),
            "-out",
            str(cert_path),
            "-startdate",
            nb.strftime(fmt),
            "-enddate",
            na.strftime(fmt),
            "-notext",
        ],
        check=True,
        capture_output=True,
    )
    return key_path, cert_path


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


@dataclass
class _Harness:
    """Self-contained synthetic A/B station on tmp_path for testing silvasonic-slot."""

    tmp_path: Path
    key_path: Path
    cert_path: Path
    bootsel_dir: Path
    data_dir: Path
    identity_dir: Path
    run_dir: Path
    keyring_path: Path
    partitions: dict[str, Path]
    slot_roots: dict[str, Path]
    boot_backend: Any
    mounted_partitions: set[str] = field(default_factory=set)
    data_mounted: bool = True
    identity_mounted: bool = True
    topology_ok: bool = True
    free_space_bytes: int = 100 * 1024 * 1024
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
    def models_dir(self) -> Path:
        return self.data_dir / "silvasonic" / "models"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "update" / "state.json"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "update" / "update-log.jsonl"

    @property
    def machine_id_path(self) -> Path:
        return self.data_dir / "host" / "machine-id"

    @property
    def confirm_marker_path(self) -> Path:
        return self.run_dir / "confirmed"

    def set_recorder(
        self,
        instance_id: str,
        *,
        release: str,
        state: str = "recording",
        reason: str | None = None,
        active: bool = True,
        segments_promoted: int = 3,
        last_segment_at: str | None = None,
        wall_s: float | None = None,
        exe_override: str | None = None,
    ) -> None:
        unit = f"silvasonic-recorder@{instance_id}.service"
        self.recorder_active[unit] = active
        pid = 1000 + len(self.recorder_pids)
        self.recorder_pids[unit] = pid
        self.recorder_exes[pid] = (
            exe_override
            if exe_override is not None
            else f"/opt/silvasonic/releases/{release}/bin/silvasonic-recorder"
        )
        doc = _make_valid_status_doc(
            instance_id=instance_id,
            release=release,
            state=state,
            reason=reason,
            segments_promoted=segments_promoted,
            last_segment_at=last_segment_at,
            wall_s=wall_s,
        )
        self.recorder_docs[instance_id] = doc
        status_file = self.run_dir / "recorders" / instance_id / "status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(json.dumps(doc), encoding="utf-8")

    def build_bundle(
        self,
        *,
        release: str = "0.14.0+22222222",
        platform: str = "rpi5-arm64",
        schema_head: int = 9,
        boot_bytes: bytes = b"BOOT-V2-" * 512,
        root_bytes: bytes = b"ROOT-V2-" * 1024,
        models: list[dict[str, Any]] | None = None,
        key_path: Path | None = None,
        cert_path: Path | None = None,
        name: str = "update.slot.tar",
    ) -> Path:
        import build_slot_bundle

        work = self.tmp_path / f"bundle-src-{name}"
        work.mkdir(exist_ok=True)
        boot_img = work / "boot.img"
        root_img = work / "root.img"
        boot_img.write_bytes(boot_bytes)
        root_img.write_bytes(root_bytes)

        models_file: Path | None = None
        if models is not None:
            models_file = work / "models.json"
            models_file.write_text(json.dumps(models), encoding="utf-8")

        out = self.data_dir / "update" / name
        build_slot_bundle.build_slot_bundle(
            boot_image=boot_img,
            root_image=root_img,
            release=release,
            platform=platform,
            schema_head=schema_head,
            key_path=key_path or self.key_path,
            cert_path=cert_path or self.cert_path,
            output_path=out,
            models_path=models_file,
        )
        return out

    def make_switcher(
        self, *, recording_timeout_s: float = 0.2, confirm_timeout_s: float = 0.2
    ) -> Any:
        from silvasonic_slot.confirm import ConfirmationEnvironment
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
            read_db_schema_version=lambda: _read_db_version(self.db_path),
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

        cfg = SwitcherConfig(
            platform="rpi5-arm64",
            data_dir=self.data_dir,
            identity_dir=self.identity_dir,
            run_dir=self.run_dir,
            keyring_path=self.keyring_path,
            partition_paths=self.partitions,
            slot_root_provider=lambda slot: self.slot_roots[slot],
            is_partition_mounted=lambda label: label in self.mounted_partitions,
            free_space_bytes=lambda _path: self.free_space_bytes,
            is_clock_synced=lambda: self.clock_synced,
            now_utc=lambda: self.now_utc or dt.datetime.now(dt.UTC),
            recording_timeout_s=recording_timeout_s,
            confirm_timeout_s=confirm_timeout_s,
        )
        return SlotSwitcher(
            boot_backend=self.boot_backend,
            config=cfg,
            confirm_env=env,
            kill_hook=kill_hook,
        )


def _read_db_version(db_path: Path) -> int | None:
    from silvasonic_slot.confirm import read_station_db_schema_version

    return read_station_db_schema_version(db_path)


def _make_harness(
    tmp_path: Path,
    *,
    running_release: str = "0.13.0+11111111",
    running_schema_head: int = 9,
    db_version: int = 9,
    slot_a_kind: str = "image",
    slot_b_confirmed: bool = False,
    slot_b_release: str | None = None,
    slot_b_schema_head: int | None = None,
) -> _Harness:
    from silvasonic_slot.boot import FakeBootBackend
    from silvasonic_slot.state import SlotRecord, SlotState, write_state_durable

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
    (data_dir / "silvasonic" / "config" / "recorder").mkdir(parents=True)
    identity_dir.mkdir()
    run_dir.mkdir()
    shutil.copy2(cert_path, keyring_path)
    (data_dir / "host" / "machine-id").write_text("0123456789abcdef0123456789abcdef\n", "utf-8")
    _create_station_db(
        data_dir / "silvasonic" / "database" / "silvasonic.db", user_version=db_version
    )

    # Create pre-sized synthetic partition files (1 MiB each).
    part_dir = tmp_path / "partitions"
    part_dir.mkdir()
    partitions: dict[str, Path] = {}
    for label in ("boot-a", "boot-b", "root-a", "root-b"):
        p = part_dir / label
        p.write_bytes(b"\x00" * (1024 * 1024))
        partitions[label] = p

    # Synthetic mounted slot roots containing the real deploy/slot units.
    slot_roots: dict[str, Path] = {}
    for s in ("a", "b"):
        sr = tmp_path / f"slot-root-{s}"
        shutil.copytree(SLOT_ROOT, sr, symlinks=True)
        (sr / "etc").mkdir(exist_ok=True)
        slot_roots[s] = sr

    backend = FakeBootBackend(bootsel_dir=bootsel_dir, booted_slot="a", is_trial=False)
    backend.seed_autoboot("a")

    boot_a_bytes = b"BOOT-A-INITIAL" * 64
    partitions["boot-a"].write_bytes(boot_a_bytes + b"\x00" * (1024 * 1024 - len(boot_a_bytes)))
    boot_b_bytes = b"BOOT-B-PREV" * 64
    partitions["boot-b"].write_bytes(boot_b_bytes + b"\x00" * (1024 * 1024 - len(boot_b_bytes)))

    slot_a = SlotRecord(
        slot="a",
        status="confirmed",
        kind="legacy" if slot_a_kind == "legacy" else "image",
        confirmed_once=True,
        release=running_release,
        platform="rpi5-arm64",
        schema_head=running_schema_head,
        built_at="2026-12-20T00:00:00Z",
        boot_size_bytes=len(boot_a_bytes),
        boot_sha256=hashlib.sha256(boot_a_bytes).hexdigest(),
    )
    slot_b = SlotRecord(
        slot="b",
        status="confirmed" if slot_b_confirmed else "empty",
        kind="image",
        confirmed_once=slot_b_confirmed,
        release=slot_b_release,
        platform="rpi5-arm64" if slot_b_confirmed else None,
        schema_head=slot_b_schema_head,
        built_at="2026-12-19T00:00:00Z" if slot_b_confirmed else None,
        boot_size_bytes=len(boot_b_bytes) if slot_b_confirmed else None,
        boot_sha256=hashlib.sha256(boot_b_bytes).hexdigest() if slot_b_confirmed else None,
    )
    state = SlotState(
        confirmed_slot="a",
        slots={"a": slot_a, "b": slot_b},
        pending_trial=None,
        last_updated_at="2026-12-20T00:00:00Z",
    )
    write_state_durable(data_dir / "update" / "state.json", state)

    h = _Harness(
        tmp_path=tmp_path,
        key_path=key_path,
        cert_path=cert_path,
        bootsel_dir=bootsel_dir,
        data_dir=data_dir,
        identity_dir=identity_dir,
        run_dir=run_dir,
        keyring_path=keyring_path,
        partitions=partitions,
        slot_roots=slot_roots,
        boot_backend=backend,
    )
    h.set_recorder("mic0", release=running_release, state="recording")
    return h


def _snapshot_station(h: _Harness) -> dict[str, bytes | None]:
    return {
        "state": h.state_path.read_bytes() if h.state_path.exists() else None,
        "autoboot": h.boot_backend.autoboot_path.read_bytes(),
        "boot-b": h.partitions["boot-b"].read_bytes() if h.partitions["boot-b"].exists() else None,
        "root-b": h.partitions["root-b"].read_bytes() if h.partitions["root-b"].exists() else None,
        "log": h.log_path.read_bytes() if h.log_path.exists() else None,
    }


@pytest.fixture(autouse=True)
def _no_station_of_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the tests from reading ``/opt/silvasonic/current`` where a station is installed."""
    import silvasonic_slot.confirm as slot_confirm
    import silvasonic_slot.switcher as slot_switcher

    monkeypatch.setenv(
        "SILVASONIC_RECORDER_CHECK_PATH", str(ROOT / "deploy" / "native" / "recorder_check.py")
    )
    monkeypatch.setattr(slot_confirm, "_RECORDER_CHECK_CACHE", None)
    monkeypatch.setattr(slot_switcher, "_default_running_slot_metadata", lambda: (None, None))
    monkeypatch.setattr(slot_switcher, "_default_running_slot_schema_head", lambda: None)


@pytest.mark.unit
class TestStep1RefusalsAndSignatures:
    """R2 & R8: every step-1 refusal and signature failure leaves everything unchanged."""

    def test_step1_refuses_missing_signature_foreign_expired_and_tampered_bytes(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path)
        sw = h.make_switcher()
        before = _snapshot_station(h)

        # 1. Missing signature (archive without manifest.json.cms)
        good_bundle = h.build_bundle(name="good.slot.tar")
        no_sig = h.data_dir / "update" / "nosig.slot.tar"
        with tarfile.open(good_bundle, "r:") as src, tarfile.open(no_sig, "w:") as dst:
            for member in src.getmembers():
                if member.name == "manifest.json.cms":
                    continue
                fh = src.extractfile(member)
                assert fh is not None
                dst.addfile(member, fh)
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(no_sig)
        assert exc_info.value.code == "signature_missing"
        assert _snapshot_station(h) == before

        # 2. Foreign signature (signed by untrusted key/cert)
        foreign_key, foreign_cert = _generate_cert(tmp_path, name="foreign")
        foreign_bundle = h.build_bundle(
            key_path=foreign_key, cert_path=foreign_cert, name="foreign.slot.tar"
        )
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(foreign_bundle)
        assert exc_info.value.code in ("certificate_untrusted", "signature_invalid")
        assert _snapshot_station(h) == before

        # 3. Expired certificate (even if trusted in keyring!)
        exp_key, exp_cert = _generate_cert(
            tmp_path, name="expired", not_before_offset_days=-30, not_after_offset_days=-2
        )
        # Trust the expired cert in keyring to prove expiry itself is enforced.
        h.keyring_path.write_text(
            h.cert_path.read_text("utf-8") + "\n" + exp_cert.read_text("utf-8"),
            encoding="utf-8",
        )
        exp_bundle = h.build_bundle(key_path=exp_key, cert_path=exp_cert, name="expired.slot.tar")
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(exp_bundle)
        assert exc_info.value.code == "certificate_expired"
        assert _snapshot_station(h) == before

        # 4. Tampered manifest bytes after signing
        tampered = h.data_dir / "update" / "tampered.slot.tar"
        with tarfile.open(good_bundle, "r:") as src, tarfile.open(tampered, "w:") as dst:
            for member in src.getmembers():
                fh = src.extractfile(member)
                assert fh is not None
                raw = fh.read()
                if member.name == "manifest.json":
                    raw = raw.replace(b"0.14.0+22222222", b"0.14.0+99999999")
                info = tarfile.TarInfo(name=member.name)
                info.size = len(raw)
                import io

                dst.addfile(info, io.BytesIO(raw))
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(tampered)
        assert exc_info.value.code == "signature_invalid"
        assert _snapshot_station(h) == before

    def test_r8_wrong_clock_after_boot_without_network(self, tmp_path: Path) -> None:
        """R8: backward clock cannot resurrect expired cert; unsynced clock fails closed."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path)
        before = _snapshot_station(h)

        # Cert expired yesterday (still after slot A built_at=2026-12-20? Let's set clock_floor
        # via state.last_updated_at after the cert's notAfter and simulate RTC reset to 1970).
        exp_key, exp_cert = _generate_cert(
            tmp_path, name="exp-offline", not_before_offset_days=-20, not_after_offset_days=-2
        )
        h.keyring_path.write_text(exp_cert.read_text("utf-8"), encoding="utf-8")
        exp_bundle = h.build_bundle(
            key_path=exp_key, cert_path=exp_cert, name="exp-offline.slot.tar"
        )

        # Station booted without network with RTC reset to 1970-01-01, while state.json records
        # a known-good timestamp AFTER the cert expired.
        h.clock_synced = False
        h.now_utc = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
        state_doc = json.loads(h.state_path.read_text("utf-8"))
        state_doc["last_updated_at"] = (
            dt.datetime.now(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        h.state_path.write_text(json.dumps(state_doc), encoding="utf-8")
        before = _snapshot_station(h)

        sw = h.make_switcher()
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(exp_bundle)
        assert exc_info.value.code == "certificate_expired"
        assert exc_info.value.details.get("clock_synced") is False
        assert _snapshot_station(h) == before

        # Future-dated cert (simulating newly rotated cert while offline clock is behind notBefore)
        # is also refused fail-closed with diagnostic naming clock_synced=False.
        fut_key, fut_cert = _generate_cert(
            tmp_path, name="future", not_before_offset_days=5, not_after_offset_days=30
        )
        h.keyring_path.write_text(fut_cert.read_text("utf-8"), encoding="utf-8")
        fut_bundle = h.build_bundle(key_path=fut_key, cert_path=fut_cert, name="future.slot.tar")
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(fut_bundle)
        assert exc_info.value.code == "certificate_not_yet_valid"
        assert exc_info.value.details.get("clock_synced") is False
        assert _snapshot_station(h) == before

    def test_all_step1_precondition_refusals_leave_everything_unchanged(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        # 1. Wrong platform
        h = _make_harness(tmp_path / "p1")
        bundle = h.build_bundle(platform="vm-x86_64")
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match="platform") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "platform_mismatch"
        assert _snapshot_station(h) == before

        # 2. Older release (refused by default; allowed with allow_downgrade=True)
        h = _make_harness(tmp_path / "p2", running_release="0.14.0+22222222")
        bundle = h.build_bundle(release="0.13.0+11111111")
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match="older") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "bundle_older_than_running"
        assert _snapshot_station(h) == before

        # 3. Schema head below database version
        h = _make_harness(tmp_path / "p3", db_version=10)
        bundle = h.build_bundle(schema_head=9)
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match="schema") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "schema_head_below_db"
        assert _snapshot_station(h) == before

        # 4. Required model missing or hash mismatch on data
        h = _make_harness(tmp_path / "p4")
        model_ref = {
            "id": "birdnet",
            "path": "birdnet/model.onnx",
            "sha256": hashlib.sha256(b"expected-model").hexdigest(),
            "size_bytes": len(b"expected-model"),
        }
        bundle = h.build_bundle(models=[model_ref])
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match="model") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "model_missing"
        assert _snapshot_station(h) == before

        model_file = h.models_dir / "birdnet" / "model.onnx"
        model_file.parent.mkdir(parents=True, exist_ok=True)
        model_file.write_bytes(b"corrupted-model")
        with pytest.raises(SlotRefusalError, match="model") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "model_hash_mismatch"
        assert _snapshot_station(h) == before

        # 5. Insufficient free space for migration backup
        h = _make_harness(tmp_path / "p5")
        h.free_space_bytes = 100  # below 3 * db_size
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match="space") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "insufficient_space"
        assert _snapshot_station(h) == before

        # 6. Recorders not recording
        h = _make_harness(tmp_path / "p6")
        h.set_recorder("mic0", release="0.13.0+11111111", state="stopped")
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match=r"[Rr]ecorder") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "recorders_not_recording"
        assert _snapshot_station(h) == before

        # 7. Other slot mounted
        h = _make_harness(tmp_path / "p7")
        h.mounted_partitions.add("root-b")
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match="mounted") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "other_slot_mounted"
        assert _snapshot_station(h) == before

        # 8. Currently in an unconfirmed trial boot (not confirmed slot)
        h = _make_harness(tmp_path / "p8")
        h.boot_backend._is_trial = True
        h.boot_backend._booted_slot = "b"
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match=r"trial|confirmed") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "in_unconfirmed_trial"
        assert _snapshot_station(h) == before

        # 9. Topology conflict (duplicate partition label / split medium)
        h = _make_harness(tmp_path / "p9")
        h.topology_ok = False
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError, match=r"topology|label") as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "topology_conflict"
        assert _snapshot_station(h) == before

        # 10. Booted slot does not match confirmed slot in state.json (Review 3 F3)
        h = _make_harness(tmp_path / "p10")
        h.boot_backend._booted_slot = "b"
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "not_confirmed_slot"
        assert _snapshot_station(h) == before

        # 11. autoboot.txt [all] names the other slot (Review 3 F3)
        h = _make_harness(tmp_path / "p11")
        h.boot_backend.seed_autoboot("b")
        bundle = h.build_bundle()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "autoboot_mismatch"
        assert _snapshot_station(h) == before

        # 12. state.json missing (Review 3 F3, Review 4 F2 full snapshot)
        h = _make_harness(tmp_path / "p12")
        bundle = h.build_bundle()
        h.state_path.unlink()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "state_missing"
        assert _snapshot_station(h) == before

        # 13. /data not mounted during install (Review 3 F3)
        h = _make_harness(tmp_path / "p13")
        bundle = h.build_bundle()
        h.data_mounted = False
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "data_not_mounted"
        assert _snapshot_station(h) == before

        # 14. Inactive partition missing (Review 3 F3, Review 4 F2 full snapshot)
        h = _make_harness(tmp_path / "p14")
        bundle = h.build_bundle()
        h.partitions["boot-b"].unlink()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "partition_missing"
        assert _snapshot_station(h) == before

        # 15. Inactive partition smaller than image size (Review 3 F3)
        h = _make_harness(tmp_path / "p15")
        bundle = h.build_bundle()
        h.partitions["boot-b"].write_bytes(b"\x00" * 16)
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "partition_too_small"
        assert _snapshot_station(h) == before

        # 16. host/machine-id missing (Review 3 F3)
        h = _make_harness(tmp_path / "p16")
        bundle = h.build_bundle()
        h.machine_id_path.unlink()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "machine_id_missing"
        assert _snapshot_station(h) == before

    def test_r4_f2_step1_bundle_archive_manifest_keyring_openssl_and_db_refusals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 F2: every remaining Step 1 refusal has a full snapshot case (M1/M2/M3/M5)."""
        import io

        from silvasonic_slot.switcher import SlotRefusalError

        def _sign_manifest_bytes(h: _Harness, manifest_bytes: bytes, tag: str) -> bytes:
            mf = tmp_path / f"sign-{tag}.json"
            sig = tmp_path / f"sign-{tag}.cms"
            mf.write_bytes(manifest_bytes)
            subprocess.run(
                [
                    "openssl",
                    "cms",
                    "-sign",
                    "-binary",
                    "-nosmimecap",
                    "-md",
                    "sha256",
                    "-signer",
                    str(h.cert_path),
                    "-inkey",
                    str(h.key_path),
                    "-in",
                    str(mf),
                    "-out",
                    str(sig),
                    "-outform",
                    "DER",
                ],
                check=True,
                capture_output=True,
            )
            return sig.read_bytes()

        def _read_tar_members(bundle_path: Path) -> list[tuple[str, bytes]]:
            items: list[tuple[str, bytes]] = []
            with tarfile.open(bundle_path, "r:") as src:
                for member in src.getmembers():
                    fh = src.extractfile(member)
                    assert fh is not None
                    items.append((member.name, fh.read()))
            return items

        def _write_tar_members(dst_path: Path, members: list[tuple[str, bytes]]) -> Path:
            with tarfile.open(dst_path, "w:") as dst:
                for name, raw in members:
                    info = tarfile.TarInfo(name)
                    info.size = len(raw)
                    dst.addfile(info, io.BytesIO(raw))
            return dst_path

        # 1. bundle_missing
        h = _make_harness(tmp_path / "f2-missing")
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(h.data_dir / "update" / "does-not-exist.slot.tar")
        assert exc.value.code == "bundle_missing"
        assert _snapshot_station(h) == before

        # 2. bundle_invalid_archive — symlinked bundle (kills M3)
        good = h.build_bundle(name="good.slot.tar")
        sym_bundle = h.data_dir / "update" / "symlink.slot.tar"
        sym_bundle.symlink_to(good)
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(sym_bundle)
        assert exc.value.code == "bundle_invalid_archive"
        assert _snapshot_station(h) == before

        # 3. bundle_invalid_archive — non-regular bundle (directory)
        dir_bundle = h.data_dir / "update" / "dir.slot.tar"
        dir_bundle.mkdir()
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(dir_bundle)
        assert exc.value.code == "bundle_invalid_archive"
        assert _snapshot_station(h) == before

        base_members = _read_tar_members(good)

        # 4. bundle_invalid_archive — duplicate member (kills M5)
        dup_tar = _write_tar_members(
            h.data_dir / "update" / "dup.slot.tar",
            [*base_members, base_members[0]],
        )
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(dup_tar)
        assert exc.value.code == "bundle_invalid_archive"
        assert _snapshot_station(h) == before

        # 5. bundle_invalid_archive — unexpected member (kills M2)
        extra_tar = _write_tar_members(
            h.data_dir / "update" / "extra.slot.tar",
            [*base_members, ("unexpected.txt", b"surprise")],
        )
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(extra_tar)
        assert exc.value.code == "bundle_invalid_archive"
        assert _snapshot_station(h) == before

        # 6. bundle_invalid_archive — missing required member (root.img.zst)
        missing_root_tar = _write_tar_members(
            h.data_dir / "update" / "missing-root.slot.tar",
            [item for item in base_members if item[0] != "root.img.zst"],
        )
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(missing_root_tar)
        assert exc.value.code == "bundle_invalid_archive"
        assert _snapshot_station(h) == before

        # 7. manifest_invalid behind a valid CMS signature
        bad_manifest = json.loads(dict(base_members)["manifest.json"].decode("utf-8"))
        del bad_manifest["platform"]
        bad_mf_bytes = (json.dumps(bad_manifest, indent=2) + "\n").encode("utf-8")
        bad_mf_sig = _sign_manifest_bytes(h, bad_mf_bytes, "bad-mf")
        bad_mf_tar = _write_tar_members(
            h.data_dir / "update" / "bad-mf.slot.tar",
            [
                ("manifest.json", bad_mf_bytes),
                ("manifest.json.cms", bad_mf_sig),
                ("boot.img.zst", dict(base_members)["boot.img.zst"]),
                ("root.img.zst", dict(base_members)["root.img.zst"]),
            ],
        )
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bad_mf_tar)
        assert exc.value.code == "manifest_invalid"
        assert _snapshot_station(h) == before

        # 8. contract_version_unsupported behind a valid CMS signature (kills M1)
        v2_manifest = json.loads(dict(base_members)["manifest.json"].decode("utf-8"))
        v2_manifest["contract_version"] = 2
        v2_mf_bytes = (json.dumps(v2_manifest, indent=2) + "\n").encode("utf-8")
        v2_mf_sig = _sign_manifest_bytes(h, v2_mf_bytes, "v2-mf")
        v2_tar = _write_tar_members(
            h.data_dir / "update" / "v2.slot.tar",
            [
                ("manifest.json", v2_mf_bytes),
                ("manifest.json.cms", v2_mf_sig),
                ("boot.img.zst", dict(base_members)["boot.img.zst"]),
                ("root.img.zst", dict(base_members)["root.img.zst"]),
            ],
        )
        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(v2_tar)
        assert exc.value.code == "contract_version_unsupported"
        assert _snapshot_station(h) == before

        # 9. keyring_missing
        h_kr = _make_harness(tmp_path / "f2-keyring")
        kr_bundle = h_kr.build_bundle()
        h_kr.keyring_path.unlink()
        before = _snapshot_station(h_kr)
        with pytest.raises(SlotRefusalError) as exc:
            h_kr.make_switcher().install(kr_bundle)
        assert exc.value.code == "keyring_missing"
        assert _snapshot_station(h_kr) == before

        # 10. openssl_missing
        h_ssl = _make_harness(tmp_path / "f2-openssl")
        ssl_bundle = h_ssl.build_bundle()
        before = _snapshot_station(h_ssl)
        monkeypatch.setattr("silvasonic_slot.bundle.shutil.which", lambda _name: None)
        with pytest.raises(SlotRefusalError) as exc:
            h_ssl.make_switcher().install(ssl_bundle)
        assert exc.value.code == "openssl_missing"
        assert _snapshot_station(h_ssl) == before
        monkeypatch.undo()

        # 11. database_unreadable from install() (both corrupt DB and foreign DB)
        h_db = _make_harness(tmp_path / "f2-db")
        db_bundle = h_db.build_bundle()
        h_db.db_path.write_bytes(b"corrupt-sqlite-bytes")
        before = _snapshot_station(h_db)
        with pytest.raises(SlotRefusalError) as exc:
            h_db.make_switcher().install(db_bundle)
        assert exc.value.code == "database_unreadable"
        assert _snapshot_station(h_db) == before

        h_db.db_path.unlink()
        conn = sqlite3.connect(h_db.db_path)
        try:
            conn.execute("PRAGMA application_id = 12345")
            conn.execute("PRAGMA user_version = 9")
            conn.commit()
        finally:
            conn.close()
        before = _snapshot_station(h_db)
        with pytest.raises(SlotRefusalError) as exc:
            h_db.make_switcher().install(db_bundle)
        assert exc.value.code == "database_unreadable"
        assert _snapshot_station(h_db) == before


@pytest.mark.unit
class TestFullUpdateRollbackAndKillHook:
    """R2, R3, case 3, case 4, case 13: steps 1-10, rollback rules, kill at every write."""

    def test_full_steps_1_to_10_update_and_set_aside_pruning(self, tmp_path: Path) -> None:
        from silvasonic_slot.switcher import ALL_WRITE_KILL_POINTS

        h = _make_harness(tmp_path)
        model_data = b"VALID-MODEL-BYTES"
        model_path = h.models_dir / "birdnet" / "model.onnx"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(model_data)
        bundle = h.build_bundle(
            release="0.14.0+22222222",
            schema_head=9,
            models=[
                {
                    "id": "birdnet",
                    "path": "birdnet/model.onnx",
                    "sha256": hashlib.sha256(model_data).hexdigest(),
                    "size_bytes": len(model_data),
                }
            ],
        )

        sw = h.make_switcher()
        # Steps 1-5: install into inactive slot B
        res_install = sw.install(bundle)
        assert res_install["target_slot"] == "b"
        assert (h.slot_roots["b"] / "etc" / "machine-id").read_text("utf-8") == (
            "0123456789abcdef0123456789abcdef\n"
        )
        assert h.boot_backend.default_slot() == "a"

        # Step 6: activate arms trial without changing [all]
        res_act = sw.activate()
        assert res_act["target_slot"] == "b"
        assert h.boot_backend.default_slot() == "a"
        assert h.boot_backend.tryboot_armed is True

        # Step 7: firmware boots slot B as trial
        booted = h.boot_backend.simulate_boot()
        assert booted.slot == "b" and booted.is_trial is True

        # Step 8: guard marks trial started
        res_guard = sw.guard()
        assert res_guard["action"] == "trial_started"

        # New slot Recorder records on the new release
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording")

        # Steps 8b, 9, 10: confirm commits autoboot.txt, updates state, logs, prunes set-aside
        res_confirm = sw.confirm()
        assert res_confirm["result"] == "confirmed"
        assert h.boot_backend.default_slot() == "b"
        assert h.confirm_marker_path.is_file()
        assert h.pruned_set_aside_calls == 1

        # Next plain boot stays on slot B cleanly.
        booted2 = h.boot_backend.simulate_boot()
        assert booted2.slot == "b" and booted2.is_trial is False
        assert sw.guard()["action"] == "steady"

        # Every single declared write kill point was visited during the full run!
        assert set(ALL_WRITE_KILL_POINTS) <= set(h.kill_points_seen), (
            f"Unvisited kill points: {set(ALL_WRITE_KILL_POINTS) - set(h.kill_points_seen)}"
        )

        # Log records the confirmed update.
        entries = sw.log()
        assert any(e["result"] == "confirmed" and e["to_slot"] == "b" for e in entries)

    def test_rollback_refusals_and_same_schema_head_success_and_failure(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        # 1. Refusal: rollback to slot with lower schema head leaves everything unchanged.
        h1 = _make_harness(
            tmp_path / "rb-lower",
            running_release="0.15.0+33333333",
            running_schema_head=10,
            db_version=10,
            slot_b_confirmed=True,
            slot_b_release="0.14.0+22222222",
            slot_b_schema_head=9,
        )
        before1 = _snapshot_station(h1)
        with pytest.raises(SlotRefusalError) as exc_info:
            h1.make_switcher().rollback()
        assert exc_info.value.code == "rollback_schema_head_below_db"
        assert _snapshot_station(h1) == before1

        # 2. Refusal: rollback to slot holding today's system (legacy) leaves everything unchanged.
        h2 = _make_harness(
            tmp_path / "rb-legacy",
            running_release="0.14.0+22222222",
            running_schema_head=9,
            db_version=9,
            slot_a_kind="legacy",
            slot_b_confirmed=True,
            slot_b_release="0.14.0+22222222",
            slot_b_schema_head=9,
        )
        # Switch harness so slot B (image) is running & confirmed and slot A is legacy!
        state_doc = json.loads(h2.state_path.read_text("utf-8"))
        state_doc["confirmed_slot"] = "b"
        h2.state_path.write_text(json.dumps(state_doc), encoding="utf-8")
        h2.boot_backend.seed_autoboot("b")
        h2.boot_backend._booted_slot = "b"
        before2 = _snapshot_station(h2)
        with pytest.raises(SlotRefusalError) as exc_info:
            h2.make_switcher().rollback()
        assert exc_info.value.code == "rollback_legacy_slot"
        assert _snapshot_station(h2) == before2

        # 3. Same schema head rollback: failed trial returns to newer slot with DB byte-for-byte
        # identical; then a healthy rollback trial confirms cleanly.
        h3 = _make_harness(
            tmp_path / "rb-same",
            running_release="0.14.0+22222222",
            running_schema_head=9,
            db_version=9,
            slot_b_confirmed=True,
            slot_b_release="0.13.0+11111111",
            slot_b_schema_head=9,
        )
        db_before = h3.db_path.read_bytes()
        sw3 = h3.make_switcher()
        sw3.rollback()
        h3.boot_backend.simulate_boot()
        assert h3.boot_backend.booted_slot().slot == "b"
        assert h3.boot_backend.booted_slot().is_trial is True
        sw3.guard()

        # Make rollback trial fail (API unhealthy) -> plain reboot back to slot A.
        h3.set_recorder("mic0", release="0.13.0+11111111", state="recording")
        h3.api_healthy = False
        res_fail = sw3.confirm()
        assert res_fail["result"] == "failed"
        assert h3.boot_backend.reboot_events[-1] == "plain_reboot"
        booted_back = h3.boot_backend.simulate_boot()
        assert booted_back.slot == "a" and booted_back.is_trial is False
        assert sw3.guard()["action"] == "trial_fallback"
        assert h3.db_path.read_bytes() == db_before

        # Retry rollback with healthy trial -> commits slot B!
        h3.api_healthy = True
        h3.set_recorder("mic0", release="0.14.0+22222222", state="recording")
        sw3.rollback()
        h3.boot_backend.simulate_boot()
        sw3.guard()
        h3.set_recorder("mic0", release="0.13.0+11111111", state="recording")
        res_ok = sw3.confirm()
        assert res_ok["result"] == "confirmed"
        assert h3.boot_backend.default_slot() == "b"

    def test_kill_at_every_write_point_steps_2_to_10_recovers_per_table(
        self, tmp_path: Path
    ) -> None:
        """R3: kill at EVERY write of steps 2..10 leaves recoverable state per ADR §5.4."""
        from silvasonic_slot.switcher import (
            ALL_WRITE_KILL_POINTS,
            SlotRefusalError,
            SwitcherKilledError,
        )

        assert len(ALL_WRITE_KILL_POINTS) >= 12
        for point in ALL_WRITE_KILL_POINTS:
            h = _make_harness(tmp_path / point.replace(".", "_"))
            bundle = h.build_bundle(release="0.14.0+22222222", schema_head=9)
            h.active_kill_point = point
            sw = h.make_switcher()

            with pytest.raises(SwitcherKilledError) as exc_info:
                sw.install(bundle)
                sw.activate()
                h.boot_backend.simulate_boot()
                sw.guard()
                h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
                sw.confirm()
            assert exc_info.value.point == point

            # Clear kill hook, simulate power returning (plain reboot / firmware boot).
            h.active_kill_point = None
            booted = h.boot_backend.simulate_boot()
            assert booted.is_trial is False
            guard_res = sw.guard()

            if point.startswith(("step2.", "step3.", "step4.", "step5.before")):
                # Old slot boots; half-written slot must NOT be armable; next install succeeds.
                assert booted.slot == "a"
                assert h.boot_backend.default_slot() == "a"
                if point != "step2.before_state_writing":
                    with pytest.raises(SlotRefusalError):
                        sw.activate()
                sw.install(bundle)
                sw.activate()
                h.boot_backend.simulate_boot()
                sw.guard()
                h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
                assert sw.confirm()["result"] == "confirmed"
                assert h.boot_backend.default_slot() == "b"

            elif point in (
                "step5.after_state_written",
                "step5.after_install_log_append_before_state",
                "step5.after_install_log_append",
                "step6.before_state_armed",
            ):
                # Complete slot written, not armed; old slot boots; activate finishes update.
                assert booted.slot == "a"
                assert h.boot_backend.default_slot() == "a"
                installed_logs = [
                    e for e in sw.log() if e["result"] == "installed" and e["to_slot"] == "b"
                ]
                assert len(installed_logs) == 1
                sw.activate()
                h.boot_backend.simulate_boot()
                sw.guard()
                h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
                assert sw.confirm()["result"] == "confirmed"
                assert h.boot_backend.default_slot() == "b"

            elif point in (
                "step6.after_state_armed",
                "step8.before_trial_started_state",
                "step8.after_trial_started_state",
                "step9.before_autoboot_commit",
            ):
                # Power cut before commit: old slot boots, guard marks trial failed, retry works.
                assert booted.slot == "a"
                assert h.boot_backend.default_slot() == "a"
                assert guard_res["action"] in ("trial_never_started", "trial_fallback")
                h.set_recorder("mic0", release="0.13.0+11111111", state="recording")
                sw.activate()
                h.boot_backend.simulate_boot()
                sw.guard()
                h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
                assert sw.confirm()["result"] == "confirmed"
                assert h.boot_backend.default_slot() == "b"

            else:
                # step9.after_autoboot_commit and step10.*: commit happened!
                # Next boot is plain boot of slot B; guard completes step 10 or sees steady state,
                # and BOTH audit log entry AND set-aside pruning are guaranteed (F13).
                assert booted.slot == "b"
                assert h.boot_backend.default_slot() == "b"
                assert guard_res["action"] in (
                    "commit_completed_by_guard",
                    "step10_finalized_by_guard",
                    "steady",
                )
                status = sw.status()
                assert status["confirmed_slot"] == "b"
                assert status["pending_trial"] is None
                confirmed_logs = [
                    e for e in sw.log() if e["result"] == "confirmed" and e["to_slot"] == "b"
                ]
                assert len(confirmed_logs) == 1, f"point={point}: logs={sw.log()}"
                assert h.pruned_set_aside_calls >= 1, f"point={point}: prune never ran"

    def test_seeded_fault_skipped_step2_allows_arming_half_written_slot(
        self, tmp_path: Path
    ) -> None:
        """Case 4 / F12 control: skipping step 2 lets activate() arm a half-written slot."""
        from silvasonic_slot.switcher import SlotRefusalError, SwitcherKilledError

        h = _make_harness(tmp_path)
        shared_boot = b"SHARED-BOOT-" * 512
        bundle1 = h.build_bundle(
            release="0.14.0+22222222",
            boot_bytes=shared_boot,
            root_bytes=b"ROOT-V1-" * 1024,
            name="b1.slot.tar",
        )
        sw = h.make_switcher()
        # First install completes cleanly -> slot B is "written".
        sw.install(bundle1)

        # Second install keeps same boot_bytes, changes root_bytes, killed right after root write.
        bundle2 = h.build_bundle(
            release="0.15.0+33333333",
            boot_bytes=shared_boot,
            root_bytes=b"ROOT-V2-" * 1024,
            name="b2.slot.tar",
        )
        saved_state = h.state_path.read_bytes()
        h.active_kill_point = "step3.after_root_write"
        with pytest.raises(SwitcherKilledError):
            sw.install(bundle2)

        # Real code wrote step 2 ("writing") -> activate() REFUSES the half-written slot!
        h.active_kill_point = None
        with pytest.raises(SlotRefusalError, match="writing"):
            sw.activate()
        assert h.boot_backend.tryboot_armed is False

        # Seeded fault: restore pre-step-2 "written" state (as if step 2 were skipped) ->
        # activate() actually arms the half-written slot, proving step 2 is load-bearing!
        h.state_path.write_bytes(saved_state)
        sw.activate()
        assert h.boot_backend.tryboot_armed is True


@pytest.mark.unit
class TestConfirmationAndTable2Failures:
    """R6 & case 6: recorder_check.py integration, both limits, §5.5 table 2 failures."""

    def test_confirmation_honors_standby_reason_and_config_derived_timeout(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.confirm import compute_recording_timeout_s

        h = _make_harness(tmp_path)
        cfg_file = h.data_dir / "silvasonic" / "config" / "recorder" / "mic0.json"
        cfg_file.write_text(
            json.dumps({"stream": {"segment_duration_s": 90}, "heartbeat_interval_s": 20}),
            encoding="utf-8",
        )
        # 90 + 20 + 60 = 170 s > 120 s base!
        assert compute_recording_timeout_s(120.0, [cfg_file]) == 170.0
        # Default 10 + 10 + 60 = 80 s < 120 s base -> stays at 120 s.
        assert compute_recording_timeout_s(120.0, [tmp_path / "missing.json"]) == 120.0

        # Mic0 recording, mic1 in standby(device_missing) before reboot -> both pass if mic1
        # keeps reason="device_missing".
        h.set_recorder("mic0", release="0.13.0+11111111", state="recording")
        h.set_recorder(
            "mic1",
            release="0.13.0+11111111",
            state="standby",
            reason="device_missing",
            segments_promoted=0,
        )
        bundle = h.build_bundle(release="0.14.0+22222222")
        sw = h.make_switcher()
        sw.install(bundle)
        sw.activate()
        h.boot_backend.simulate_boot()
        sw.guard()

        h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
        h.set_recorder(
            "mic1",
            release="0.14.0+22222222",
            state="standby",
            reason="device_missing",
            segments_promoted=0,
        )
        assert sw.confirm()["result"] == "confirmed"

    @pytest.mark.parametrize(
        ("failure_kind", "expected_reboot"),
        [
            ("migration_failed", "plain_reboot"),
            ("recover_failed", "plain_reboot"),
            ("recorder_silent", "plain_reboot"),
            ("recorder_wrong_standby_reason", "plain_reboot"),
            ("data_not_mounted", "plain_reboot"),
            ("identity_not_mounted", "plain_reboot"),
            ("topology_conflict", "plain_reboot"),
            ("schema_mismatch", "plain_reboot"),
            ("target_inactive", "plain_reboot"),
            ("release_unit_failed", "plain_reboot"),
            ("cgroup_memory_missing", "plain_reboot"),
            ("api_unhealthy", "plain_reboot"),
            ("gateway_unreachable", "plain_reboot"),
        ],
    )
    def test_table2_confirm_failures_end_in_plain_reboot(
        self, tmp_path: Path, failure_kind: str, expected_reboot: str
    ) -> None:
        h = _make_harness(tmp_path)
        h.set_recorder("mic0", release="0.13.0+11111111", state="recording")
        h.set_recorder(
            "mic1",
            release="0.13.0+11111111",
            state="standby",
            reason="device_missing",
            segments_promoted=0,
        )
        bundle = h.build_bundle(release="0.14.0+22222222", schema_head=9)
        sw = h.make_switcher(recording_timeout_s=0.05, confirm_timeout_s=0.05)
        sw.install(bundle)
        sw.activate()
        h.boot_backend.simulate_boot()
        sw.guard()

        # Default healthy new-slot state, then inject the single failure under test.
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
        h.set_recorder(
            "mic1",
            release="0.14.0+22222222",
            state="standby",
            reason="device_missing",
            segments_promoted=0,
        )

        if failure_kind == "migration_failed":
            h.unit_states["silvasonic-database-migrate.service"] = ("failed", "exit-code")
        elif failure_kind == "recover_failed":
            h.unit_states["silvasonic-database-recover.service"] = ("failed", "exit-code")
        elif failure_kind == "recorder_silent":
            h.set_recorder(
                "mic0", release="0.14.0+22222222", state="recording", segments_promoted=0
            )
        elif failure_kind == "recorder_wrong_standby_reason":
            h.set_recorder(
                "mic1",
                release="0.14.0+22222222",
                state="standby",
                reason="no_config",
                segments_promoted=0,
            )
        elif failure_kind == "data_not_mounted":
            h.data_mounted = False
        elif failure_kind == "identity_not_mounted":
            h.identity_mounted = False
        elif failure_kind == "topology_conflict":
            h.topology_ok = False
        elif failure_kind == "schema_mismatch":
            _create_station_db(h.db_path, user_version=8)
        elif failure_kind == "target_inactive":
            h.unit_states["silvasonic.target"] = ("inactive", "dead")
        elif failure_kind == "release_unit_failed":
            h.failed_units.append("silvasonic-processor.service")
        elif failure_kind == "cgroup_memory_missing":
            h.cgroup_memory = False
        elif failure_kind == "api_unhealthy":
            h.api_healthy = False
        elif failure_kind == "gateway_unreachable":
            h.gateway_healthy = False

        res = sw.confirm()
        assert res["result"] == "failed"
        assert h.boot_backend.default_slot() == "a"
        assert not h.confirm_marker_path.exists()
        assert h.boot_backend.reboot_events[-1] == expected_reboot

    def test_deadline_and_outer_timer_reboots_per_table2(self, tmp_path: Path) -> None:
        """Table 2 rows: confirmation never comes (normal -> plain) & fsck hangs (force)."""
        h = _make_harness(tmp_path)
        bundle = h.build_bundle(release="0.14.0+22222222")
        sw = h.make_switcher()
        sw.install(bundle)
        sw.activate()
        h.boot_backend.simulate_boot()

        # 1. Confirmation never comes -> deadline --mode normal triggers plain_reboot.
        res_normal = sw.deadline(mode="normal")
        assert res_normal["rebooted"] is True
        assert h.boot_backend.reboot_events[-1] == "plain_reboot"

        # 2. Check of data never ends (/data not mounted) -> outer timer triggers force_reboot!
        h.data_mounted = False
        res_force = sw.deadline(mode="force")
        assert res_force["rebooted"] is True
        assert h.boot_backend.reboot_events[-1] == "force_reboot"

        # 3. Once confirmation marker exists, neither timer reboots!
        h.confirm_marker_path.write_text("confirmed\n", encoding="utf-8")
        events_before = list(h.boot_backend.reboot_events)
        assert sw.deadline(mode="normal")["rebooted"] is False
        assert sw.deadline(mode="force")["rebooted"] is False
        assert h.boot_backend.reboot_events == events_before

        # 4. On a plain (non-trial) boot without marker, neither timer reboots!
        h.confirm_marker_path.unlink()
        h.boot_backend.simulate_boot()
        assert h.boot_backend.booted_slot().is_trial is False
        assert sw.deadline(mode="normal")["rebooted"] is False
        assert sw.deadline(mode="force")["rebooted"] is False
        assert h.boot_backend.reboot_events == events_before

    def test_activate_refuses_slot_root_with_missing_unit_or_default_deps(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path)
        bundle = h.build_bundle(release="0.14.0+22222222")
        sw = h.make_switcher()
        sw.install(bundle)

        # Remove DefaultDependencies=no from outer service in target slot B root.
        outer_svc = (
            h.slot_roots["b"]
            / "etc"
            / "systemd"
            / "system"
            / "silvasonic-slot-outer-deadline.service"
        )
        outer_svc.write_text(
            outer_svc.read_text("utf-8").replace("DefaultDependencies=no\n", ""),
            encoding="utf-8",
        )
        with pytest.raises(SlotRefusalError, match="DefaultDependencies=no"):
            sw.activate()
        assert h.boot_backend.tryboot_armed is False

    def test_cli_entrypoint_exists_and_runs_status_and_log(self, tmp_path: Path) -> None:
        import struct

        from silvasonic_slot.autoboot import autoboot_content_for_slot

        assert SLOT_BIN.is_file()
        assert os.access(SLOT_BIN, os.X_OK)
        proc = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        for sub in ("status", "install", "activate", "rollback", "log"):
            assert sub in proc.stdout

        h = _make_harness(tmp_path / "cli-smoke")
        dt_root = tmp_path / "cli-smoke-dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 3))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))
        fat_img = tmp_path / "cli-smoke-bootsel.img"
        with fat_img.open("wb") as fh:
            fh.truncate(33 * 1024 * 1024)
        subprocess.run(
            ["mkfs.vfat", "-F", "32", "-n", "BOOTSEL", str(fat_img)],
            check=True,
            capture_output=True,
        )
        ab_src = tmp_path / "ab-smoke.txt"
        ab_src.write_bytes(autoboot_content_for_slot("a"))
        subprocess.run(
            ["mcopy", "-i", str(fat_img), str(ab_src), "::/autoboot.txt"],
            check=True,
            capture_output=True,
        )
        env = dict(os.environ)
        env["SILVASONIC_SLOT_DT_ROOT"] = str(dt_root)
        env["SILVASONIC_SLOT_BOOTSEL_DEV"] = str(fat_img)
        env["SILVASONIC_SLOT_DATA_DIR"] = str(h.data_dir)
        p_status = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--json", "status"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_status.returncode == 0, p_status.stderr
        assert json.loads(p_status.stdout)["booted_slot"] == "a"
        p_log = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--json", "log"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert p_log.returncode == 0, p_log.stderr
        assert json.loads(p_log.stdout) == []

    def test_deploy_slot_uses_standard_library_only(self) -> None:
        """R2 / F1: every Python file under deploy/slot/ parses on Python 3.11+ and is stdlib."""
        import ast

        stdlib = sys.stdlib_module_names
        py_files = [SLOT_BIN, *sorted((SLOT_LIB / "silvasonic_slot").glob("*.py"))]
        assert len(py_files) >= 8
        for path in py_files:
            tree = ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path),
                feature_version=(3, 11),
            )
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        assert top in stdlib or top == "silvasonic_slot", (
                            f"{path}: non-stdlib import {alias.name!r}"
                        )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    assert top in stdlib or top == "silvasonic_slot", (
                        f"{path}: non-stdlib import from {node.module!r}"
                    )

    def test_f2_load_recorder_check_works_from_installed_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F2: installed path /usr/local/libexec/silvasonic_slot/confirm.py must not IndexError."""
        import silvasonic_slot.confirm as confirm_mod

        fake_rc = tmp_path / "recorder_check.py"
        shutil.copy2(ROOT / "deploy" / "native" / "recorder_check.py", fake_rc)
        monkeypatch.setattr(confirm_mod, "_RECORDER_CHECK_CACHE", None)
        monkeypatch.setattr(
            confirm_mod, "__file__", "/usr/local/libexec/silvasonic_slot/confirm.py"
        )
        monkeypatch.setenv("SILVASONIC_RECORDER_CHECK_PATH", str(fake_rc))

        loaded = confirm_mod.load_recorder_check()
        assert hasattr(loaded, "verify_recorder_after_switch")

    def test_f3_zstd_cli_fallback_streams_with_bounded_memory_and_size_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F3: Python <3.14 zstd CLI fallback streams chunks without buffering full image."""
        import importlib
        import tracemalloc

        import silvasonic_slot.bundle as bundle_mod

        h = _make_harness(tmp_path / "f3")
        # 12 MiB compressible image; streaming peak memory must stay far below 12 MiB.
        big_root = (b"SILVASONIC-SLOT-BLOCK-" + b"X" * 1002) * (12 * 1024)
        assert len(big_root) == 12 * 1024 * 1024
        bundle = h.build_bundle(
            boot_bytes=b"BOOT-" * 512,
            root_bytes=big_root,
            name="big.slot.tar",
        )
        target = tmp_path / "target-root.img"
        target.write_bytes(b"\x00" * len(big_root))

        real_import = importlib.import_module

        def mask_stdlib_zstd(name: str, package: str | None = None) -> Any:
            if name == "compression.zstd":
                raise ImportError("masked for Python <3.14 fallback test")
            return real_import(name, package)

        monkeypatch.setattr(bundle_mod.importlib, "import_module", mask_stdlib_zstd)

        tracemalloc.start()
        try:
            bundle_mod.stream_decompress_member_to_device(
                bundle,
                "root.img.zst",
                target,
                expected_size=len(big_root),
                expected_sha256=hashlib.sha256(big_root).hexdigest(),
            )
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 6 * 1024 * 1024, f"zstd CLI fallback buffered too much memory: {peak} bytes"
        assert target.read_bytes() == big_root

        # Size cap must also reject an image larger than expected_size on the CLI path.
        with pytest.raises(bundle_mod.BundleVerificationError) as exc_info:
            bundle_mod.stream_decompress_member_to_device(
                bundle,
                "root.img.zst",
                target,
                expected_size=1024,
                expected_sha256=hashlib.sha256(big_root[:1024]).hexdigest(),
            )
        assert exc_info.value.code == "image_size_mismatch"

    def test_f4_changed_image_bytes_refused_in_step1_before_any_write(self, tmp_path: Path) -> None:
        """F4 / ADR case 7: tampered boot/root image is refused BEFORE writing inactive slot."""
        import importlib
        import io

        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path / "f4")
        good = h.build_bundle(name="good.slot.tar")
        bad_img_bundle = h.data_dir / "update" / "bad-boot-img.slot.tar"

        # Compress foreign bytes of the same size into boot.img.zst with valid manifest+sig.
        foreign_boot = b"FOREIGN!" * (len(b"BOOT-V2-" * 512) // 8)
        zstd_mod = importlib.import_module("compression.zstd")
        foreign_zst: bytes = zstd_mod.compress(foreign_boot)

        with tarfile.open(good, "r:") as src, tarfile.open(bad_img_bundle, "w:") as dst:
            for member in src.getmembers():
                fh = src.extractfile(member)
                assert fh is not None
                raw = foreign_zst if member.name == "boot.img.zst" else fh.read()
                info = tarfile.TarInfo(name=member.name)
                info.size = len(raw)
                dst.addfile(info, io.BytesIO(raw))

        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc_info:
            h.make_switcher().install(bad_img_bundle)
        assert exc_info.value.code in ("image_hash_mismatch", "image_size_mismatch")
        assert _snapshot_station(h) == before

    def test_f11_read_back_drops_page_cache_with_fadvise_dontneed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F11: step 3 drops page cache via POSIX_FADV_DONTNEED before hashing read-back."""
        import silvasonic_slot.bundle as bundle_mod

        if not hasattr(os, "posix_fadvise"):
            pytest.skip("posix_fadvise unavailable on platform")

        calls: list[tuple[int, int, int]] = []
        real_fadvise = os.posix_fadvise

        def spy_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
            calls.append((offset, length, advice))
            real_fadvise(fd, offset, length, advice)

        monkeypatch.setattr(os, "posix_fadvise", spy_fadvise)
        h = _make_harness(tmp_path / "f11")
        bundle = h.build_bundle(name="f11.slot.tar")
        target = tmp_path / "boot.out"
        boot_bytes = b"BOOT-V2-" * 512
        target.write_bytes(b"\x00" * len(boot_bytes))

        bundle_mod.stream_decompress_member_to_device(
            bundle,
            "boot.img.zst",
            target,
            expected_size=len(boot_bytes),
            expected_sha256=hashlib.sha256(boot_bytes).hexdigest(),
        )
        dontneed = [c for c in calls if c[2] == os.POSIX_FADV_DONTNEED and c[1] == len(boot_bytes)]
        assert len(dontneed) >= 1, f"expected POSIX_FADV_DONTNEED call, got {calls}"

    def test_stdlib_manifest_validator_agrees_with_contract_examples(self) -> None:
        """Stdlib slot-bundle validator matches every valid/invalid contract example."""
        import silvasonic_slot.bundle as bundle_mod

        examples_dir = ROOT / "contracts" / "slot-bundle" / "examples"
        valids = sorted(examples_dir.glob("valid_*.json"))
        invalids = sorted(examples_dir.glob("invalid_*.json"))
        assert len(valids) >= 2 and len(invalids) >= 2

        for path in valids:
            doc = json.loads(path.read_text(encoding="utf-8"))
            parsed = bundle_mod._validate_manifest_doc(
                doc, bundle_name="example.slot.tar", bundle_sha256="a" * 64
            )
            assert parsed.release == doc["release"]

        for path in invalids:
            doc = json.loads(path.read_text(encoding="utf-8"))
            with pytest.raises(bundle_mod.BundleVerificationError):
                bundle_mod._validate_manifest_doc(
                    doc, bundle_name="example.slot.tar", bundle_sha256="a" * 64
                )

    def test_f6_step3_writes_images_via_systemd_run_at_workers_io_weight(
        self, tmp_path: Path
    ) -> None:
        """F6: step 3 runs image writes in a transient systemd-run unit at workers' IOWeight=50."""
        import silvasonic_slot.switcher as switcher_mod

        # Verify IOWeight matches analysis workers (50 = 1/20 of Recorder's 1000).
        recorder_unit = (
            ROOT / "deploy" / "native" / "systemd" / "silvasonic-recorder@.service"
        ).read_text(encoding="utf-8")
        worker_unit = (
            ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic-birdnet.service"
        ).read_text(encoding="utf-8")
        assert "IOWeight=1000" in recorder_unit
        assert "IOWeight=50" in worker_unit
        assert switcher_mod.WORKER_IO_WEIGHT == 50

        h = _make_harness(tmp_path / "f6")
        bundle = h.build_bundle(release="0.14.0+22222222", name="f6.slot.tar")

        recorded_cmds: list[list[str]] = []

        def fake_systemd_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            recorded_cmds.append(list(cmd))
            # Execute the wrapped `stream-image` CLI directly to prove end-to-end streaming.
            sep = cmd.index("--")
            inner = cmd[sep + 1 :]
            # Replace installed path /usr/local/sbin/silvasonic-slot with repo script for test.
            assert inner[0].endswith("silvasonic-slot")
            proc = subprocess.run(
                [sys.executable, str(SLOT_BIN), *inner[1:]],
                capture_output=True,
                text=True,
                check=False,
            )
            return proc

        sw = h.make_switcher()
        sw._cfg.systemd_io_runner = fake_systemd_runner
        sw.install(bundle)

        assert len(recorded_cmds) == 2
        for cmd in recorded_cmds:
            assert cmd[0] == "systemd-run"
            assert "--wait" in cmd
            assert "--service-type=oneshot" in cmd
            assert "IOWeight=50" in cmd
            assert "stream-image" in cmd

    def test_f10_trial_without_state_json_never_marks_trial_slot_confirmed(
        self, tmp_path: Path
    ) -> None:
        """F10 / R4: a trial with missing state.json never names the unpassed slot confirmed."""
        h = _make_harness(tmp_path / "f10")
        h.state_path.unlink()
        h.boot_backend.seed_autoboot("a")
        h.boot_backend._booted_slot = "b"
        h.boot_backend._is_trial = True

        sw = h.make_switcher()
        sw.guard()

        # State created during trial MUST keep confirmed_slot == "a" (NEVER unpassed trial "b"!).
        state_doc = json.loads(h.state_path.read_text(encoding="utf-8"))
        assert state_doc["confirmed_slot"] == "a"
        assert state_doc["slots"]["b"]["confirmed_once"] is False

        # Even if autoboot.txt is subsequently lost and slot a boots plainly, guard repairs to "a".
        h.boot_backend.autoboot_path.unlink()
        h.boot_backend._booted_slot = "a"
        h.boot_backend._is_trial = False
        sw.guard()
        assert h.boot_backend.default_slot() == "a"

    def test_f7_unknown_running_release_never_skips_downgrade_or_recorder_checks(
        self, tmp_path: Path
    ) -> None:
        """F7: release=None in state.json never silently skips downgrade or Recorder checks."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path / "f7")
        state_doc = json.loads(h.state_path.read_text("utf-8"))
        state_doc["slots"]["a"]["release"] = None
        state_doc["slots"]["a"]["built_at"] = None
        h.state_path.write_text(json.dumps(state_doc), encoding="utf-8")
        h.set_recorder("mic0", release="0.13.0+11111111", state="stopped", active=False)

        older = h.build_bundle(release="0.1.0+00000000", name="old.slot.tar")
        before = _snapshot_station(h)

        # Without release metadata, install MUST refuse fail-closed (never skip step-1 checks).
        sw = h.make_switcher()
        with pytest.raises(SlotRefusalError) as exc_f7:
            sw.install(older)
        assert exc_f7.value.code == "running_release_unknown"
        assert _snapshot_station(h) == before

        # When running release metadata exists, guard populates release/built_at on state birth.
        h.state_path.unlink()
        sw_meta = h.make_switcher()
        sw_meta._cfg.running_slot_metadata = lambda: ("0.14.0+22222222", "2026-12-21T00:00:00Z")
        sw_meta.guard()
        reborn = json.loads(h.state_path.read_text("utf-8"))
        assert reborn["slots"]["a"]["release"] == "0.14.0+22222222"
        assert reborn["slots"]["a"]["built_at"] == "2026-12-21T00:00:00Z"

    def test_confirmed_trial_boot_can_roll_back_and_install_without_another_reboot(
        self, tmp_path: Path
    ) -> None:
        """The device tree says "trial" until the next boot, long after the commit."""
        for verb in ("rollback", "install"):
            h = _make_harness(
                tmp_path / verb,
                running_release="0.14.0+22222222",
                running_schema_head=9,
                db_version=9,
                slot_b_confirmed=True,
                slot_b_release="0.14.0+22222222",
                slot_b_schema_head=9,
            )
            state_doc = json.loads(h.state_path.read_text("utf-8"))
            state_doc["confirmed_slot"] = "b"
            h.state_path.write_text(json.dumps(state_doc), encoding="utf-8")
            h.boot_backend.seed_autoboot("b")
            h.boot_backend._booted_slot = "b"
            h.boot_backend._is_trial = True

            if verb == "rollback":
                assert h.make_switcher().rollback()["target_slot"] == "a"
                assert h.boot_backend.tryboot_armed
            else:
                bundle = h.build_bundle(release="0.14.0+22222222")
                assert h.make_switcher().install(bundle)["target_slot"] == "a"

    def test_f8_rollback_and_install_fail_closed_on_corrupt_or_foreign_database(
        self, tmp_path: Path
    ) -> None:
        """F8: corrupt or foreign DB file fails closed on rollback and install."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(
            tmp_path / "f8",
            running_release="0.15.0+33333333",
            running_schema_head=10,
            db_version=10,
            slot_b_confirmed=True,
            slot_b_release="0.14.0+22222222",
            slot_b_schema_head=9,
        )
        # Corrupt the database file so sqlite3 cannot read user_version.
        h.db_path.write_bytes(b"not-a-valid-sqlite-database")
        before = _snapshot_station(h)
        sw = h.make_switcher()
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.rollback()
        assert exc_info.value.code == "database_unreadable"
        assert _snapshot_station(h) == before

        inst_bundle = h.build_bundle(release="0.16.0+44444444", schema_head=10)
        with pytest.raises(SlotRefusalError) as exc_inst:
            sw.install(inst_bundle)
        assert exc_inst.value.code == "database_unreadable"
        assert _snapshot_station(h) == before

        # Foreign SQLite database (wrong application_id) also refuses fail-closed!
        h.db_path.unlink()
        conn = sqlite3.connect(h.db_path)
        try:
            conn.execute("PRAGMA application_id = 12345")
            conn.execute("PRAGMA user_version = 99")
            conn.commit()
        finally:
            conn.close()
        before2 = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc_info2:
            sw.rollback()
        assert exc_info2.value.code == "database_unreadable"
        assert _snapshot_station(h) == before2

        with pytest.raises(SlotRefusalError) as exc_inst2:
            sw.install(inst_bundle)
        assert exc_inst2.value.code == "database_unreadable"
        assert _snapshot_station(h) == before2

    def test_f14_shared_deadline_config_timeout_and_notice_before_arm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F14a/b/c: config timeout in run_confirmation, shared clock, notice before arm."""
        import silvasonic_slot.confirm as confirm_mod

        # F14a: run_confirmation passes config-derived timeout even when base < 1 s.
        h = _make_harness(tmp_path / "f14a")
        cfg_file = h.data_dir / "silvasonic" / "config" / "recorder" / "mic0.json"
        cfg_file.write_text(
            json.dumps({"stream": {"segment_duration_s": 90}, "heartbeat_interval_s": 20}),
            encoding="utf-8",
        )
        seen_timeouts: list[float] = []
        rc = confirm_mod.load_recorder_check()
        real_verify = rc.verify_recorder_after_switch

        def spy_verify(**kwargs: Any) -> Any:
            seen_timeouts.append(float(kwargs["timeout_s"]))
            return real_verify(**kwargs)

        monkeypatch.setattr(confirm_mod.time, "monotonic", lambda: 1000.0)
        monkeypatch.setattr(rc, "verify_recorder_after_switch", spy_verify)
        sw = h.make_switcher(recording_timeout_s=0.05, confirm_timeout_s=0.2)
        confirm_mod.run_confirmation(
            env=sw._env,
            expected_release="0.13.0+11111111",
            expected_schema_head=9,
            boot_wall_s=0.0,
            pre_switch_recorders={"mic0": {"state": "recording", "reason": None}},
            recording_timeout_s=0.05,
            confirm_timeout_s=0.2,
        )
        assert seen_timeouts == [170.0]

        # F14b: Check 1 and Check 2 share ONE start_monotonic clock (no fresh 600 s).
        clock = [1000.0]
        monkeypatch.setattr(confirm_mod.time, "monotonic", lambda: clock[0])

        def slow_verify(**_kwargs: Any) -> tuple[bool, str, float, str]:
            # Check 1 consumes 595 s of the shared 600 s budget.
            clock[0] += 595.0
            return True, "ok", 1.0, "recording"

        monkeypatch.setattr(rc, "verify_recorder_after_switch", slow_verify)
        check2_polls = [0]

        def advance_poll() -> None:
            check2_polls[0] += 1
            clock[0] += 2.0

        h.api_healthy = False
        sw._env.poll_sleep = advance_poll
        outcome = confirm_mod.run_confirmation(
            env=sw._env,
            expected_release="0.13.0+11111111",
            expected_schema_head=9,
            boot_wall_s=0.0,
            pre_switch_recorders={"mic0": {"state": "recording", "reason": None}},
            recording_timeout_s=120.0,
            confirm_timeout_s=600.0,
        )
        assert outcome.ok is False
        # Only ~5 s remained from the shared 600 s clock, so at 2 s/poll it stops in <= 4 polls!
        assert check2_polls[0] <= 4

        # F14c: schema_head raise notice is emitted BEFORE boot_backend.arm() is called.
        h2 = _make_harness(tmp_path / "f14c", running_release="0.14.0+22222222", db_version=9)
        bundle = h2.build_bundle(release="0.15.0+33333333", schema_head=10)
        order: list[str] = []
        sw2 = h2.make_switcher()
        sw2._cfg.notice_sink = lambda msg: order.append(f"notice:{msg}")
        real_arm = h2.boot_backend.arm

        def spy_arm(slot: str) -> None:
            order.append(f"arm:{slot}")
            real_arm(slot)

        h2.boot_backend.arm = spy_arm
        sw2.install(bundle)
        sw2.activate()
        assert len(order) == 2
        assert order[0].startswith("notice:") and "schema_head" in order[0]
        assert order[1] == "arm:b"

    def test_f15_guard_repair_failure_legacy_follow_and_real_cli_status_log(
        self, tmp_path: Path
    ) -> None:
        """F15: guard repair_fails, legacy slot A follow, and real CLI status/log JSON output."""
        import struct

        # 1. Failed repair through SlotSwitcher.guard() -> no reboot, reports failure.
        h1 = _make_harness(tmp_path / "f15-repair")
        h1.boot_backend.autoboot_path.write_bytes(b"corrupt")
        h1.boot_backend.repair_fails = True
        h1.boot_backend.partition_walk_slot = "b"
        h1.boot_backend.simulate_boot()
        res = h1.make_switcher().guard()
        assert res["action"] == "autoboot_repair_failed"
        assert res["reboot"] is False

        # 2. Legacy slot A followed when autoboot.txt points back to slot A.
        h2 = _make_harness(
            tmp_path / "f15-legacy",
            slot_a_kind="legacy",
            slot_b_confirmed=True,
            slot_b_release="0.14.0+22222222",
            slot_b_schema_head=9,
        )
        state_doc = json.loads(h2.state_path.read_text("utf-8"))
        state_doc["confirmed_slot"] = "b"
        h2.state_path.write_text(json.dumps(state_doc), encoding="utf-8")
        h2.boot_backend.seed_autoboot("a")
        h2.boot_backend._booted_slot = "a"
        h2.boot_backend._is_trial = False
        g_leg = h2.make_switcher().guard()
        assert g_leg["action"] == "state_followed_autoboot"
        assert g_leg["reboot"] is False
        after_state = json.loads(h2.state_path.read_text("utf-8"))
        assert after_state["confirmed_slot"] == "a"
        assert after_state["slots"]["a"]["kind"] == "legacy"

        # 3. Real CLI invocation of `silvasonic-slot --json status` and `log` against FAT32 image.
        dt_root = tmp_path / "cli-dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 3))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))

        fat_img = tmp_path / "cli-bootsel.img"
        with fat_img.open("wb") as fh:
            fh.truncate(33 * 1024 * 1024)
        subprocess.run(
            ["mkfs.vfat", "-F", "32", "-n", "BOOTSEL", str(fat_img)],
            check=True,
            capture_output=True,
        )
        ab_src = tmp_path / "ab.txt"
        from silvasonic_slot.autoboot import autoboot_content_for_slot

        ab_src.write_bytes(autoboot_content_for_slot("a"))
        subprocess.run(
            ["mcopy", "-i", str(fat_img), str(ab_src), "::/autoboot.txt"],
            check=True,
            capture_output=True,
        )

        env = dict(os.environ)
        env["SILVASONIC_SLOT_DT_ROOT"] = str(dt_root)
        env["SILVASONIC_SLOT_BOOTSEL_DEV"] = str(fat_img)
        env["SILVASONIC_SLOT_DATA_DIR"] = str(h2.data_dir)
        proc_st = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--json", "status"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_st.returncode == 0, proc_st.stderr
        st_json = json.loads(proc_st.stdout)
        assert st_json["booted_slot"] == "a"
        assert st_json["autoboot_default_slot"] == "a"

        proc_log = subprocess.run(
            [sys.executable, str(SLOT_BIN), "--json", "log"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_log.returncode == 0, proc_log.stderr
        log_json = json.loads(proc_log.stdout)
        assert isinstance(log_json, list) and len(log_json) >= 1

    def test_r3_f2_install_relative_bundle_path_works_when_systemd_run_uses_root_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 3 F2: relative bundle path succeeds when transient unit runs in cwd='/'."""
        h = _make_harness(tmp_path / "r3-f2")
        bundle = h.build_bundle(release="0.14.0+22222222", name="rel.slot.tar")

        def root_cwd_systemd_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            sep = cmd.index("--")
            inner = cmd[sep + 1 :]
            return subprocess.run(
                [sys.executable, str(SLOT_BIN), *inner[1:]],
                cwd="/",
                capture_output=True,
                text=True,
                check=False,
            )

        sw = h.make_switcher()
        sw._cfg.systemd_io_runner = root_cwd_systemd_runner
        monkeypatch.chdir(bundle.parent)
        res = sw.install(Path(bundle.name))
        assert res["target_slot"] == "b"

    def test_r3_f7_stdlib_zstd_streams_highly_compressible_image_with_bounded_memory(
        self, tmp_path: Path
    ) -> None:
        """Review 3 F7: Python 3.14 compression.zstd bounds per-chunk decompression memory."""
        import tracemalloc

        import silvasonic_slot.bundle as bundle_mod

        h = _make_harness(tmp_path / "r3-f7")
        # 64 MiB of zeros compresses to a few kilobytes; unbounded decompress() allocates 64 MiB.
        zero_root = b"\x00" * (64 * 1024 * 1024)
        bundle = h.build_bundle(
            boot_bytes=b"BOOT-" * 512,
            root_bytes=zero_root,
            name="zeros.slot.tar",
        )
        manifest = bundle_mod.verify_and_read_bundle(
            bundle, keyring_path=h.keyring_path, now_utc=dt.datetime.now(dt.UTC)
        )
        tracemalloc.start()
        try:
            bundle_mod.verify_bundle_images(bundle, manifest)
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 12 * 1024 * 1024, (
            f"Python 3.14 stdlib zstd allocated too much memory: {peak} bytes"
        )

    def test_r3_f8_rollback_refuses_slot_without_recorded_boot_hash(self, tmp_path: Path) -> None:
        """Review 3 F8: step 6 refuses arming a slot whose record lacks boot_sha256."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(
            tmp_path / "r3-f8",
            running_release="0.14.0+22222222",
            running_schema_head=9,
            db_version=9,
            slot_b_confirmed=True,
            slot_b_release="0.13.0+11111111",
            slot_b_schema_head=9,
        )
        state_doc = json.loads(h.state_path.read_text("utf-8"))
        state_doc["slots"]["b"]["boot_sha256"] = None
        state_doc["slots"]["b"]["boot_size_bytes"] = None
        h.state_path.write_text(json.dumps(state_doc), encoding="utf-8")
        h.partitions["boot-b"].write_bytes(b"\xff" * 4096)

        before = _snapshot_station(h)
        with pytest.raises(SlotRefusalError) as exc_info:
            h.make_switcher().rollback()
        assert exc_info.value.code == "boot_hash_missing"
        assert h.boot_backend.tryboot_armed is False
        assert _snapshot_station(h) == before

    def test_r3_f4_step6_boot_hash_mismatch_rollback_confirmed_once_and_activate_empty(
        self, tmp_path: Path
    ) -> None:
        """Review 3 F4: step 6 boot re-hash, rollback confirmed_once, activate empty/confirmed."""
        from silvasonic_slot.switcher import SlotRefusalError

        # (a) Corrupt boot-b between install and activate -> refused before arming.
        h1 = _make_harness(tmp_path / "r3-f4a")
        bundle = h1.build_bundle(release="0.14.0+22222222")
        sw1 = h1.make_switcher()
        sw1.install(bundle)
        raw_boot = bytearray(h1.partitions["boot-b"].read_bytes())
        raw_boot[0] ^= 0xFF
        h1.partitions["boot-b"].write_bytes(bytes(raw_boot))
        before1 = _snapshot_station(h1)
        with pytest.raises(SlotRefusalError) as exc1:
            sw1.activate()
        assert exc1.value.code == "boot_partition_hash_mismatch"
        assert h1.boot_backend.tryboot_armed is False
        assert _snapshot_station(h1) == before1

        # (b) Rollback refused for empty, writing, and written (never confirmed) slots.
        for bad_status in ("empty", "writing", "written"):
            h2 = _make_harness(tmp_path / f"r3-f4b-{bad_status}")
            st_doc = json.loads(h2.state_path.read_text("utf-8"))
            st_doc["slots"]["b"]["status"] = bad_status
            st_doc["slots"]["b"]["confirmed_once"] = False
            h2.state_path.write_text(json.dumps(st_doc), encoding="utf-8")
            before2 = _snapshot_station(h2)
            with pytest.raises(SlotRefusalError) as exc2:
                h2.make_switcher().rollback()
            assert exc2.value.code == "rollback_target_unconfirmed"
            assert h2.boot_backend.tryboot_armed is False
            assert _snapshot_station(h2) == before2

        # (c) activate refused for empty and confirmed slots.
        for non_written in ("empty", "confirmed"):
            h3 = _make_harness(
                tmp_path / f"r3-f4c-{non_written}",
                slot_b_confirmed=(non_written == "confirmed"),
                slot_b_release="0.13.0+11111111" if non_written == "confirmed" else None,
                slot_b_schema_head=9 if non_written == "confirmed" else None,
            )
            before3 = _snapshot_station(h3)
            with pytest.raises(SlotRefusalError) as exc3:
                h3.make_switcher().activate()
            assert exc3.value.code == "slot_not_written"
            assert h3.boot_backend.tryboot_armed is False
            assert _snapshot_station(h3) == before3

    def test_r3_f5_guard_and_confirm_report_mismatch_fallbacks_and_failures_in_log(
        self, tmp_path: Path
    ) -> None:
        """Review 3 F5: guard mismatch/fallback/never-started and confirm failure are logged."""
        # 1. Valid autoboot.txt naming the other slot outside a trial: unchanged + reported in log.
        h1 = _make_harness(tmp_path / "r3-f5-mm")
        h1.boot_backend.seed_autoboot("a")
        h1.boot_backend._booted_slot = "b"
        h1.boot_backend._is_trial = False
        state_before = h1.state_path.read_bytes()
        ab_before = h1.boot_backend.autoboot_path.read_bytes()
        sw1 = h1.make_switcher()
        g1 = sw1.guard()
        assert g1["action"] == "autoboot_mismatch_no_change"
        assert g1["reboot"] is False
        assert h1.state_path.read_bytes() == state_before
        assert h1.boot_backend.autoboot_path.read_bytes() == ab_before
        assert any(e["result"] == "autoboot_mismatch_no_change" for e in sw1.log())

        # 2. Armed trial that never started -> guard logs trial_never_started.
        h2 = _make_harness(tmp_path / "r3-f5-ns")
        bundle = h2.build_bundle(release="0.14.0+22222222")
        sw2 = h2.make_switcher()
        sw2.install(bundle)
        sw2.activate()
        h2.boot_backend.tryboot_armed = False  # power cut before firmware set flag
        h2.boot_backend.simulate_boot()
        g2 = sw2.guard()
        assert g2["action"] == "trial_never_started"
        assert any(e["result"] == "trial_never_started" for e in sw2.log())

        # 3. Failed confirm logs confirm_failed, then fallback guard logs trial_fallback.
        sw2.activate()
        h2.boot_backend.simulate_boot()
        sw2.guard()
        h2.set_recorder("mic0", release="0.14.0+22222222", state="recording")
        h2.api_healthy = False
        c_res = sw2.confirm()
        assert c_res["result"] == "failed"
        assert any(
            e["result"] == "confirm_failed" and "api_unhealthy" in e["reason"] for e in sw2.log()
        )
        h2.boot_backend.simulate_boot()
        g3 = sw2.guard()
        assert g3["action"] == "trial_fallback"
        assert any(e["result"] == "trial_fallback" for e in sw2.log())

    def test_r3_f6_kill_between_step10_log_append_and_state_write_never_duplicates_log(
        self, tmp_path: Path
    ) -> None:
        """Review 3 F6: kill between step 10 log append and state update leaves 1 confirmed log."""
        from silvasonic_slot.switcher import ALL_WRITE_KILL_POINTS, SwitcherKilledError

        assert "step10.after_log_append_before_state" in ALL_WRITE_KILL_POINTS
        h = _make_harness(tmp_path / "r3-f6")
        bundle = h.build_bundle(release="0.14.0+22222222")
        h.active_kill_point = "step10.after_log_append_before_state"
        sw = h.make_switcher()

        with pytest.raises(SwitcherKilledError) as exc_info:
            sw.install(bundle)
            sw.activate()
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
            sw.confirm()
        assert exc_info.value.point == "step10.after_log_append_before_state"

        h.active_kill_point = None
        booted = h.boot_backend.simulate_boot()
        assert booted.slot == "b" and booted.is_trial is False
        sw.guard()
        confirmed_logs = [e for e in sw.log() if e["result"] == "confirmed" and e["to_slot"] == "b"]
        assert len(confirmed_logs) == 1, f"expected 1 confirmed log, got {confirmed_logs}"
        assert h.pruned_set_aside_calls >= 1

    def test_r3_f9_install_logs_installed_and_step3_failure_outcomes(self, tmp_path: Path) -> None:
        """Review 3 F9: install appends outcome to update-log.jsonl on success and step-3 fail."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path / "r3-f9")
        bundle = h.build_bundle(release="0.14.0+22222222")
        sw = h.make_switcher()
        sw.install(bundle)
        installed_entries = [
            e
            for e in sw.log()
            if e["result"] == "installed"
            and e["to_slot"] == "b"
            and e["to_release"] == "0.14.0+22222222"
        ]
        assert len(installed_entries) == 1

        # Step 3 failure (transient runner fails) appends install_failed to update-log.jsonl.
        h2 = _make_harness(tmp_path / "r3-f9-fail")
        bundle2 = h2.build_bundle(release="0.14.0+22222222")
        sw2 = h2.make_switcher()
        sw2._cfg.systemd_io_runner = lambda cmd: subprocess.CompletedProcess(
            cmd, 1, "", "simulated I/O write error"
        )
        with pytest.raises(SlotRefusalError):
            sw2.install(bundle2)
        assert any(e["result"] == "install_failed" and e["to_slot"] == "b" for e in sw2.log())

    def test_allow_downgrade_and_schema_head_raise_notice(self, tmp_path: Path) -> None:
        h = _make_harness(tmp_path / "dg", running_release="0.14.0+22222222", db_version=9)
        older = h.build_bundle(release="0.13.0+11111111", schema_head=10)
        sw = h.make_switcher()

        sw.install(older, allow_downgrade=True)
        act = sw.activate()
        assert any("schema_head" in note for note in act["notices"])

    def test_guard_end_to_end_partition_walk_repairs_and_reboots_once(self, tmp_path: Path) -> None:
        h = _make_harness(tmp_path / "pwalk")
        # Corrupt autoboot.txt and simulate firmware partition walk booting slot B instead of A.
        h.boot_backend.autoboot_path.write_bytes(b"corrupted-garbage")
        h.boot_backend.partition_walk_slot = "b"
        booted1 = h.boot_backend.simulate_boot()
        assert booted1.slot == "b" and booted1.is_trial is False

        sw = h.make_switcher()
        g1 = sw.guard()
        assert g1["action"] == "autoboot_repaired_partition_walk_reboot"
        assert g1["repair_autoboot"] == "a"
        assert g1["reboot"] is True
        assert h.boot_backend.default_slot() == "a"
        assert h.boot_backend.reboot_events[-1] == "plain_reboot"

        # Next boot follows repaired autoboot.txt to slot A and guard never reboots again.
        booted2 = h.boot_backend.simulate_boot()
        assert booted2.slot == "a" and booted2.is_trial is False
        g2 = sw.guard()
        assert g2["action"] == "steady"
        assert g2["reboot"] is False

    def test_r4_f1_check1_shares_one_limit_across_recorders_and_honors_longer_wait(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 F1: Check 1 counts one shared limit from start across all Recorders."""
        import silvasonic_slot.confirm as confirm_mod

        # Drive Check 1 with a synthetic monotonic clock advanced by poll_sleep so the
        # test checks timeout-sharing logic without depending on wall-clock scheduling.
        fake_now = 0.0

        def _fake_monotonic() -> float:
            return fake_now

        def _advance_clock() -> None:
            nonlocal fake_now
            fake_now += 0.01

        monkeypatch.setattr(time, "monotonic", _fake_monotonic)

        # Sub-case A (inverted demo d1): 0.4 s shared limit, mic0 at 0.25 s, mic1 at 0.55 s -> fail!
        h = _make_harness(tmp_path / "r4-f1-a")
        rel = "0.14.0+22222222"
        h.set_recorder("mic0", release=rel)
        h.set_recorder("mic1", release=rel)
        sw = h.make_switcher()
        t0 = time.monotonic()
        ready_at = {"mic0": 0.25, "mic1": 0.55}

        def status_a(path: Path, inst: str) -> tuple[dict[str, Any] | None, Any, str | None]:
            st = path.stat()
            segs = 3 if time.monotonic() - t0 >= ready_at[inst] else 0
            doc = _make_valid_status_doc(instance_id=inst, release=rel, segments_promoted=segs)
            return doc, st, None

        sw._env.read_and_validate_status = status_a
        sw._env.poll_sleep = _advance_clock
        out = confirm_mod.run_confirmation(
            env=sw._env,
            expected_release=rel,
            expected_schema_head=9,
            boot_wall_s=time.time() - 5.0,
            pre_switch_recorders={
                "mic0": {"state": "recording", "reason": None},
                "mic1": {"state": "recording", "reason": None},
            },
            recording_timeout_s=0.4,
            confirm_timeout_s=5.0,
        )
        elapsed = time.monotonic() - t0
        assert out.ok is False
        assert out.failed_check == "check1_recorder"
        assert elapsed < 0.55

        # Sub-case B: mic1 with its own longer wait (0.6 s from start) keeps that longer end,
        # counted from start_monotonic (passes at 0.45 s, fails at 0.8 s before 0.72 s).
        monkeypatch.setattr(
            confirm_mod,
            "compute_recording_timeout_s",
            lambda base, cfgs, **_kw: 0.6 if any("mic1" in str(p) for p in cfgs) else float(base),
        )
        t1 = time.monotonic()
        ready_b_ok = {"mic0": 0.2, "mic1": 0.45}

        def status_b_ok(path: Path, inst: str) -> tuple[dict[str, Any] | None, Any, str | None]:
            st = path.stat()
            segs = 3 if time.monotonic() - t1 >= ready_b_ok[inst] else 0
            doc = _make_valid_status_doc(instance_id=inst, release=rel, segments_promoted=segs)
            return doc, st, None

        sw._env.read_and_validate_status = status_b_ok
        out_ok = confirm_mod.run_confirmation(
            env=sw._env,
            expected_release=rel,
            expected_schema_head=9,
            boot_wall_s=time.time() - 5.0,
            pre_switch_recorders={
                "mic0": {"state": "recording", "reason": None},
                "mic1": {"state": "recording", "reason": None},
            },
            recording_timeout_s=0.3,
            confirm_timeout_s=5.0,
        )
        assert out_ok.ok is True

        t2 = time.monotonic()
        ready_b_late = {"mic0": 0.2, "mic1": 0.8}

        def status_b_late(path: Path, inst: str) -> tuple[dict[str, Any] | None, Any, str | None]:
            st = path.stat()
            segs = 3 if time.monotonic() - t2 >= ready_b_late[inst] else 0
            doc = _make_valid_status_doc(instance_id=inst, release=rel, segments_promoted=segs)
            return doc, st, None

        sw._env.read_and_validate_status = status_b_late
        out_late = confirm_mod.run_confirmation(
            env=sw._env,
            expected_release=rel,
            expected_schema_head=9,
            boot_wall_s=time.time() - 5.0,
            pre_switch_recorders={
                "mic0": {"state": "recording", "reason": None},
                "mic1": {"state": "recording", "reason": None},
            },
            recording_timeout_s=0.3,
            confirm_timeout_s=5.0,
        )
        elapsed_late = time.monotonic() - t2
        assert out_late.ok is False
        assert out_late.failed_check == "check1_recorder"
        assert elapsed_late < 0.72

    def test_r4_f3_synced_clock_ignores_future_state_floor_while_unsynced_keeps_floor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 F3: synced clock counts as it is; unsynced/unreadable keeps the floor."""
        import silvasonic_slot.switcher as switcher_mod
        from silvasonic_slot.switcher import SlotRefusalError

        # Inverted demo d2: future last_updated_at + synced clock -> valid bundle installs!
        h = _make_harness(tmp_path / "r4-f3-synced")
        doc = json.loads(h.state_path.read_text("utf-8"))
        doc["last_updated_at"] = (dt.datetime.now(dt.UTC) + dt.timedelta(days=400)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        h.state_path.write_text(json.dumps(doc), "utf-8")
        h.clock_synced = True
        bundle = h.build_bundle()
        res = h.make_switcher().install(bundle)
        assert res["target_slot"] == "b"

        # Control: when clock is NOT synced, the floor still holds and refuses as expired.
        h2 = _make_harness(tmp_path / "r4-f3-unsynced")
        doc2 = json.loads(h2.state_path.read_text("utf-8"))
        doc2["last_updated_at"] = (dt.datetime.now(dt.UTC) + dt.timedelta(days=400)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        h2.state_path.write_text(json.dumps(doc2), "utf-8")
        h2.clock_synced = False
        bundle2 = h2.build_bundle()
        with pytest.raises(SlotRefusalError) as exc:
            h2.make_switcher().install(bundle2)
        assert exc.value.code == "certificate_expired"

        # If timedatectl cannot be read (OSError), _default_is_clock_synced returns False.
        def _missing_timedatectl(*_args: Any, **_kwargs: Any) -> Any:
            raise FileNotFoundError("timedatectl not found")

        monkeypatch.setattr(switcher_mod.subprocess, "run", _missing_timedatectl)
        assert switcher_mod._default_is_clock_synced() is False

    def test_r4_f4_unknown_schema_head_refuses_commit_unless_resolved_from_release(
        self, tmp_path: Path
    ) -> None:
        """Review 4 F4: trial with unknown schema_head is not committed; release head is used."""
        # Inverted demo d3: state.json corrupt, running release yields no schema_head -> fail!
        h = _make_harness(tmp_path / "r4-f4-unknown")
        sw = h.make_switcher()
        sw.install(h.build_bundle(schema_head=9))
        sw.activate()
        h.boot_backend.simulate_boot()
        h.state_path.write_text("{", "utf-8")
        sw._cfg.running_slot_metadata = lambda: ("0.14.0+22222222", None)
        sw._cfg.running_slot_schema_head = lambda: None
        sw.guard()
        _create_station_db(h.db_path, user_version=8)
        h.set_recorder("mic0", release="0.14.0+22222222")
        res = sw.confirm()
        assert res["result"] == "failed"
        assert res["failed_check"] == "schema_version"
        assert h.boot_backend.reboot_events[-1] == "plain_reboot"

        # When release exposes schema_head=9, DB at 8 fails schema_version and DB at 9 commits.
        h2 = _make_harness(tmp_path / "r4-f4-resolved")
        sw2 = h2.make_switcher()
        sw2.install(h2.build_bundle(schema_head=9))
        sw2.activate()
        h2.boot_backend.simulate_boot()
        h2.state_path.write_text("{", "utf-8")
        sw2._cfg.running_slot_metadata = lambda: ("0.14.0+22222222", None)
        sw2._cfg.running_slot_schema_head = lambda: 9
        sw2.guard()
        h2.set_recorder("mic0", release="0.14.0+22222222")
        _create_station_db(h2.db_path, user_version=8)
        res_bad = sw2.confirm()
        assert res_bad["result"] == "failed"
        assert res_bad["failed_check"] == "schema_version"

        _create_station_db(h2.db_path, user_version=9)
        res_ok = sw2.confirm()
        assert res_ok["result"] == "confirmed"

    def test_r4_f6_set_aside_prune_uses_db_owner_isolated_python_and_logs_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 F6: prune runs as DB owner with -I; failure is logged and non-fatal."""
        import grp
        import pwd

        import silvasonic_slot.confirm as confirm_mod

        data_dir = tmp_path / "data"
        db_path = data_dir / "silvasonic" / "database" / "silvasonic.db"
        _create_station_db(db_path, user_version=9)
        rel_dir = tmp_path / "release"
        venv_py = rel_dir / "venv" / "bin" / "python"
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

        st = os.lstat(db_path)
        expected_user = pwd.getpwuid(st.st_uid).pw_name
        expected_group = grp.getgrgid(st.st_gid).gr_name

        cmd = confirm_mod.build_set_aside_prune_cmd(
            release_dir=rel_dir,
            data_root=data_dir / "silvasonic",
            db_path=db_path,
        )
        assert cmd[0] == "systemd-run"
        assert f"User={expected_user}" in cmd
        assert f"Group={expected_group}" in cmd
        assert f"ReadWritePaths={db_path.parent}" in cmd
        sep = cmd.index("--")
        py_cmd = cmd[sep + 1 :]
        assert py_cmd[:4] == [str(venv_py), "-I", "-B", "-m"]
        assert "silvasonic.core.database.migrate" in py_cmd
        assert "--prune-set-aside" in py_cmd
        assert str(db_path) in py_cmd

        # Root-owned database must be refused (never execute release python as root).
        fake_root_stat = os.stat_result(
            (
                st.st_mode,
                st.st_ino,
                st.st_dev,
                st.st_nlink,
                0,
                0,
                st.st_size,
                st.st_atime,
                st.st_mtime,
                st.st_ctime,
            )
        )
        monkeypatch.setattr(confirm_mod.os, "lstat", lambda _p: fake_root_stat)
        with pytest.raises(RuntimeError, match="root"):
            confirm_mod.build_set_aside_prune_cmd(
                release_dir=rel_dir,
                data_root=data_dir / "silvasonic",
                db_path=db_path,
            )
        monkeypatch.undo()

        # A failing prune is logged to update-log.jsonl and does NOT fail confirmation.
        h = _make_harness(tmp_path / "r4-f6-fail")
        sw = h.make_switcher()
        sw.install(h.build_bundle(release="0.14.0+22222222"))
        sw.activate()
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222")

        def _failing_prune() -> None:
            raise RuntimeError("transient prune unit exited 1: disk busy")

        sw._env.prune_set_aside = _failing_prune
        out = sw.confirm()
        assert out["result"] == "confirmed"
        assert sw._cfg.confirm_marker_path.is_file()
        prune_logs = [e for e in sw.log() if e["result"] == "prune_set_aside_failed"]
        assert len(prune_logs) == 1
        assert "disk busy" in prune_logs[0]["reason"]

    def test_r4_f8_activate_skips_stopped_recorders_and_refuses_when_none_records(
        self, tmp_path: Path
    ) -> None:
        """Review 4 F8: stopped Recorders are not demanded; 0 recording with mic on refuses."""
        from silvasonic_slot.switcher import SlotRefusalError

        # Sub-case A: mic0 recording, mic1 stopped at activate() -> mic1 not demanded in trial.
        h = _make_harness(tmp_path / "r4-f8-partial")
        sw = h.make_switcher()
        sw.install(h.build_bundle(release="0.14.0+22222222"))
        h.set_recorder("mic1", release="0.13.0+11111111", state="stopped", active=True)
        sw.activate()

        st_doc = json.loads(h.state_path.read_text("utf-8"))
        assert "mic0" in st_doc["pending_trial"]["recorders"]
        assert "mic1" not in st_doc["pending_trial"]["recorders"]

        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        h.set_recorder("mic1", release="0.14.0+22222222", state="stopped", active=False)
        assert sw.confirm()["result"] == "confirmed"

        # Sub-case B: mic0 switched on (unit active) but stopped, 0 recording -> activate refuses!
        h2 = _make_harness(tmp_path / "r4-f8-none")
        sw2 = h2.make_switcher()
        sw2.install(h2.build_bundle(release="0.14.0+22222222"))
        h2.set_recorder("mic0", release="0.13.0+11111111", state="stopped", active=True)
        before = _snapshot_station(h2)
        with pytest.raises(SlotRefusalError) as exc:
            sw2.activate()
        assert exc.value.code == "recorders_not_recording"
        assert _snapshot_station(h2) == before

    def test_r4_f9_guard_kill_points_prevent_duplicate_fallback_and_complete_commit(
        self, tmp_path: Path
    ) -> None:
        """Review 4 F9: guard kill points prevent duplicate fallback logs and complete commits."""
        from silvasonic_slot.switcher import GUARD_WRITE_KILL_POINTS, SwitcherKilledError

        assert "guard.after_recovery_log_before_state" in GUARD_WRITE_KILL_POINTS
        assert "guard.after_recovery_state" in GUARD_WRITE_KILL_POINTS
        assert "guard.commit.before_state_confirmed" in GUARD_WRITE_KILL_POINTS
        assert "guard.commit.after_state_confirmed" in GUARD_WRITE_KILL_POINTS
        assert "guard.finalize.after_log_append_before_state" in GUARD_WRITE_KILL_POINTS
        assert "guard.finalize.after_log_append" in GUARD_WRITE_KILL_POINTS
        assert "guard.finalize.after_prune_set_aside" in GUARD_WRITE_KILL_POINTS

        # 1. Trial fallback killed between log append and state write -> exactly 1 fallback log!
        for point in ("guard.after_recovery_log_before_state", "guard.after_recovery_state"):
            h = _make_harness(tmp_path / f"r4-f9-fb-{point}")
            sw = h.make_switcher()
            sw.install(h.build_bundle(release="0.14.0+22222222"))
            sw.activate()
            h.boot_backend.simulate_boot()
            sw.guard()
            # Trial fails and falls back to slot A.
            h.boot_backend.simulate_boot()
            h.active_kill_point = point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.guard()
            assert exc.value.point == point

            # Next boot recovers cleanly without duplicating trial_fallback in update-log.jsonl.
            h.active_kill_point = None
            sw.guard()
            fb_logs = [e for e in sw.log() if e["result"] == "trial_fallback"]
            assert len(fb_logs) == 1, f"{point}: expected 1 trial_fallback log, got {fb_logs}"
            st = json.loads(h.state_path.read_text("utf-8"))
            assert st["pending_trial"] is None

        # 2. commit_completed_by_guard killed at every commit/finalize write point -> recovers!
        for point in (
            "guard.commit.before_state_confirmed",
            "guard.commit.after_state_confirmed",
            "guard.finalize.after_log_append_before_state",
            "guard.finalize.after_log_append",
            "guard.finalize.after_prune_set_aside",
        ):
            h = _make_harness(tmp_path / f"r4-f9-cm-{point}")
            sw = h.make_switcher()
            sw.install(h.build_bundle(release="0.14.0+22222222"))
            sw.activate()
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.14.0+22222222")
            # Kill right after autoboot commit (Step 9) so guard must complete the commit.
            h.active_kill_point = "step9.after_autoboot_commit"
            with pytest.raises(SwitcherKilledError):
                sw.confirm()

            # Next boot runs guard, which is killed at `point`.
            h.boot_backend.simulate_boot()
            h.active_kill_point = point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.guard()
            assert exc.value.point == point

            # Subsequent boot finishes recovery cleanly: confirmed once, pruned >= 1, no pending.
            h.active_kill_point = None
            sw.guard()
            st = json.loads(h.state_path.read_text("utf-8"))
            assert st["confirmed_slot"] == "b"
            assert st["pending_finalize"] is None
            conf_logs = [e for e in sw.log() if e["result"] == "confirmed" and e["to_slot"] == "b"]
            assert len(conf_logs) == 1, f"{point}: expected 1 confirmed log, got {conf_logs}"
            assert h.pruned_set_aside_calls >= 1

    def test_r4_ab1_no_exec_under_run_and_no_writes_outside_data_and_run(
        self, tmp_path: Path
    ) -> None:
        """AB1 image contract: no exec under /run, no writes outside /data and /run, 0444 id."""
        units_dir = ROOT / "deploy" / "slot" / "etc" / "systemd" / "system"
        for unit_file in sorted(units_dir.glob("silvasonic-slot-*")):
            if not unit_file.is_file():
                continue
            text = unit_file.read_text(encoding="utf-8")
            for raw in text.splitlines():
                line = raw.strip()
                if line.startswith(("ExecStart=", "ExecCondition=", "ExecStartPre=", "ExecStop=")):
                    cmd_str = line.split("=", 1)[1].strip().lstrip("-+@!:")
                    first_tok = cmd_str.split()[0]
                    assert not first_tok.startswith("/run"), (
                        f"{unit_file.name} executes under /run (noexec on Debian 13): {line}"
                    )
                if line.startswith(("ReadWritePaths=", "WorkingDirectory=")):
                    val = line.split("=", 1)[1].strip()
                    assert val.startswith(("/data", "/run")), (
                        f"{unit_file.name} writes outside /data and /run: {line}"
                    )
            if unit_file.suffix == ".service":
                assert "Environment=PYTHONDONTWRITEBYTECODE=1" in text, (
                    f"{unit_file.name} should disable bytecode writes on read-only root"
                )

        # Bundle placed in a read-only (0555) directory outside /data and /run + pre-existing
        # empty 0444 /etc/machine-id in target slot root (matching AB1's seed_slot_machine_id).
        h = _make_harness(tmp_path / "r4-ab1")
        bundle_src = h.build_bundle(release="0.14.0+22222222")
        ro_dir = tmp_path / "ro-usb-mount"
        ro_dir.mkdir()
        ro_bundle = ro_dir / "release.slot.tar"
        shutil.copy2(bundle_src, ro_bundle)
        os.chmod(ro_dir, 0o555)
        try:
            mid_dst = h.slot_roots["b"] / "etc" / "machine-id"
            mid_dst.parent.mkdir(parents=True, exist_ok=True)
            mid_dst.write_bytes(b"")
            os.chmod(mid_dst, 0o444)

            sw = h.make_switcher()
            res = sw.install(ro_bundle)
            assert res["target_slot"] == "b"
            assert list(ro_dir.iterdir()) == [ro_bundle]
            assert mid_dst.read_bytes() == h.machine_id_path.read_bytes()
            assert stat.S_IMODE(os.lstat(mid_dst).st_mode) == 0o444
        finally:
            os.chmod(ro_dir, 0o755)

    def test_confirm_station_application_id_matches_core_schema(self) -> None:
        """Confirm switcher STATION_APPLICATION_ID matches silvasonic.core.database.schema."""
        import silvasonic.core.database.schema as core_schema
        import silvasonic_slot.confirm as confirm_mod

        assert confirm_mod.STATION_APPLICATION_ID == core_schema.STATION_APPLICATION_ID

    def test_r4_f5_step3_readback_catches_medium_corruption(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 4 F5: medium returning altered bytes after Step 3 write is caught (kills M4)."""
        import silvasonic_slot.bundle as bundle_mod
        from silvasonic_slot.bundle import (
            BundleVerificationError,
            stream_decompress_member_to_device,
        )
        from silvasonic_slot.switcher import SlotRefusalError

        def _make_corrupting_runner(corrupt_member: str) -> Any:
            def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                sep = cmd.index("--")
                inner = cmd[sep + 1 :]
                member = inner[inner.index("--member") + 1]
                target = Path(inner[inner.index("--target") + 1])
                proc = subprocess.run(
                    [sys.executable, *inner], capture_output=True, text=True, check=False
                )
                assert proc.returncode == 0, proc.stderr
                if member == corrupt_member:
                    # Simulate a storage medium that silently flips bytes on read-back!
                    raw = bytearray(target.read_bytes())
                    raw[0] ^= 0xFF
                    target.write_bytes(bytes(raw))
                return proc

            return _runner

        # Case 1: boot-b read-back returns corrupted bytes -> image_hash_mismatch, status=writing.
        h_boot = _make_harness(tmp_path / "r4-f5-boot")
        b_boot = h_boot.build_bundle(release="0.14.0+22222222")
        sw_boot = h_boot.make_switcher()
        sw_boot._cfg.slot_bin_path = SLOT_BIN
        sw_boot._cfg.systemd_io_runner = _make_corrupting_runner("boot.img.zst")
        with pytest.raises(SlotRefusalError) as exc_b:
            sw_boot.install(b_boot)
        assert exc_b.value.code == "image_hash_mismatch"
        st_b = json.loads(h_boot.state_path.read_text("utf-8"))
        assert st_b["slots"]["b"]["status"] == "writing"
        assert any(e["result"] == "install_failed" for e in sw_boot.log())

        # Case 2: root-b read-back returns corrupted bytes -> image_hash_mismatch, status=writing.
        h_root = _make_harness(tmp_path / "r4-f5-root")
        b_root = h_root.build_bundle(release="0.14.0+22222222")
        sw_root = h_root.make_switcher()
        sw_root._cfg.slot_bin_path = SLOT_BIN
        sw_root._cfg.systemd_io_runner = _make_corrupting_runner("root.img.zst")
        with pytest.raises(SlotRefusalError) as exc_r:
            sw_root.install(b_root)
        assert exc_r.value.code == "image_hash_mismatch"
        st_r = json.loads(h_root.state_path.read_text("utf-8"))
        assert st_r["slots"]["b"]["status"] == "writing"
        assert any(e["result"] == "install_failed" for e in sw_root.log())

        # Case 3: direct stream_decompress_member_to_device read-back mismatch (bundle.py:737).
        target_file = tmp_path / "direct-target.img"
        target_file.write_bytes(b"\x00" * (2 * 1024 * 1024))
        manifest = bundle_mod.verify_and_read_bundle(
            b_root,
            keyring_path=h_root.keyring_path,
            work_dir=tmp_path,
        )
        monkeypatch.setattr(
            bundle_mod,
            "hash_partition_prefix",
            lambda _p, _n: "0" * 64,
        )
        with pytest.raises(BundleVerificationError) as exc_d:
            stream_decompress_member_to_device(
                b_root,
                "boot.img.zst",
                target_file,
                expected_size=manifest.boot_size_bytes,
                expected_sha256=manifest.boot_sha256,
            )
        assert exc_d.value.code == "image_hash_mismatch"

    def test_r5_g1_empty_recorder_snapshot_distinguishes_none_recorded_vs_not_known(
        self, tmp_path: Path
    ) -> None:
        """Review 5 G1: none recorded vs guard-rebuilt not known vs older state.json."""
        # 1. None recorded: operator stopped the only mic before activate() -> Check 1 passes
        #    without demanding mic0, and the confirmed log entry records that none recorded.
        h1 = _make_harness(tmp_path / "r5-g1-none")
        sw1 = h1.make_switcher()
        sw1.install(h1.build_bundle(release="0.14.0+22222222"))
        h1.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=False)
        sw1.activate()
        st1 = json.loads(h1.state_path.read_text("utf-8"))
        assert st1["pending_trial"]["recorders"] == {}
        assert st1["pending_trial"]["recorders_known"] is True
        h1.boot_backend.simulate_boot()
        sw1.guard()
        h1.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=False)
        res1 = sw1.confirm()
        assert res1["result"] == "confirmed", res1
        conf_logs = [e for e in sw1.log() if e["result"] == "confirmed"]
        assert len(conf_logs) == 1
        assert "no recorder" in conf_logs[0]["reason"].lower()

        # 2. Not known (guard rebuilt corrupt state.json): every configured Recorder whose unit
        #    is switched on is demanded; a switched-off Recorder is not demanded.
        h2 = _make_harness(tmp_path / "r5-g1-rebuilt")
        sw2 = h2.make_switcher()
        sw2.install(h2.build_bundle(release="0.14.0+22222222", schema_head=9))
        sw2.activate()
        h2.boot_backend.simulate_boot()
        h2.state_path.write_text("{", "utf-8")
        sw2._cfg.running_slot_metadata = lambda: ("0.14.0+22222222", None)
        sw2._cfg.running_slot_schema_head = lambda: 9
        sw2.guard()
        st2 = json.loads(h2.state_path.read_text("utf-8"))
        assert st2["pending_trial"]["recorders_known"] is False
        # mic0 switched on but not recording -> must fail Check 1!
        h2.set_recorder("mic0", release="0.14.0+22222222", state="stopped", active=True)
        h2.set_recorder("mic1", release="0.14.0+22222222", state="stopped", active=False)
        res2_fail = sw2.confirm()
        assert res2_fail["result"] == "failed"
        assert res2_fail["failed_check"] == "check1_recorder"
        # Once mic0 records (mic1 stays switched off) -> confirms!
        h2.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        assert sw2.confirm()["result"] == "confirmed"

        # 3. Older state.json lacking recorders_known reads as not known -> demands switched-on.
        h3 = _make_harness(tmp_path / "r5-g1-legacy-state")
        sw3 = h3.make_switcher()
        sw3.install(h3.build_bundle(release="0.14.0+22222222", schema_head=9))
        h3.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=False)
        sw3.activate()
        h3.boot_backend.simulate_boot()
        sw3.guard()
        raw_st3 = json.loads(h3.state_path.read_text("utf-8"))
        raw_st3["pending_trial"].pop("recorders_known", None)
        raw_st3["pending_trial"]["recorders"] = {}
        h3.state_path.write_text(json.dumps(raw_st3), "utf-8")
        # Switched-on mic0 is stopped -> must be demanded and fail Check 1!
        h3.set_recorder("mic0", release="0.14.0+22222222", state="stopped", active=True)
        h3.set_recorder("mic1", release="0.14.0+22222222", state="stopped", active=False)
        res3_fail = sw3.confirm()
        assert res3_fail["result"] == "failed"
        assert res3_fail["failed_check"] == "check1_recorder"
        # Switched-on mic0 recording (mic1 off) -> confirms!
        h3.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        assert sw3.confirm()["result"] == "confirmed"

    def test_r5_g2_exclusive_lock_blocks_concurrent_commands_and_releases_on_kill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 5 G2: exclusive flock under run_dir, immediate refusal, bounded wait, kill."""
        from silvasonic_slot.switcher import SlotRefusalError

        # 1. Interleaving install() while activate() holds lock refuses install immediately!
        h_int = _make_harness(tmp_path / "r5-g2-interleave")
        b1 = h_int.build_bundle(release="0.14.0+22222222", name="b1.slot.tar")
        b2 = h_int.build_bundle(
            release="0.15.0+33333333", boot_bytes=b"BOOT-V3-" * 512, name="b2.slot.tar"
        )
        sw_first = h_int.make_switcher()
        sw_first.install(b1)

        sw_inst = h_int.make_switcher()
        sw_act = h_int.make_switcher()
        real_capture = sw_act._capture_recorders_for_trial

        def _capture_with_concurrent_install(expected_release: str | None) -> dict[str, Any]:
            with pytest.raises(SlotRefusalError) as exc:
                sw_inst.install(b2)
            assert exc.value.code == "slot_lock_busy"
            return real_capture(expected_release)

        monkeypatch.setattr(
            sw_act, "_capture_recorders_for_trial", _capture_with_concurrent_install
        )
        sw_act.activate()
        boot_b = h_int.partitions["boot-b"].read_bytes()[: len(b"BOOT-V3-") * 512]
        assert boot_b != b"BOOT-V3-" * 512

        # 2. Second process holds flock on slot.lock:
        #    - install, activate, rollback refuse immediately with slot_lock_busy (snapshot intact)
        #    - guard & confirm wait bounded and end via their failure paths
        #    - killing the holder (SIGKILL) releases the lock immediately so install succeeds!
        h = _make_harness(
            tmp_path / "r5-g2-proc",
            slot_b_confirmed=True,
            slot_b_release="0.12.0+00000000",
            slot_b_schema_head=9,
        )
        bundle = h.build_bundle(release="0.14.0+22222222")
        lock_file = h.run_dir / "slot.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        holder_code = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(lock_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline().strip() == "LOCKED"
            before = _snapshot_station(h)
            sw = h.make_switcher()
            sw._cfg.lock_wait_timeout_s = 0.15

            for op_name, fn in (
                ("install", lambda: sw.install(bundle)),
                ("activate", lambda: sw.activate()),
                ("rollback", lambda: sw.rollback()),
            ):
                with pytest.raises(SlotRefusalError, match="lock") as exc:
                    fn()
                assert exc.value.code == "slot_lock_busy", op_name
            assert _snapshot_station(h) == before

            # Guard on plain boot waits bounded and ends without rebooting.
            t0 = time.monotonic()
            g_plain = sw.guard()
            assert time.monotonic() - t0 >= 0.12
            assert g_plain["action"] == "slot_lock_timeout"
            assert g_plain["reboot"] is False

            # Guard and confirm on trial boot wait bounded and end with plain reboot.
            h.boot_backend._is_trial = True
            h.boot_backend._booted_slot = "b"
            g_trial = sw.guard()
            assert g_trial["action"] == "slot_lock_timeout"
            assert g_trial["reboot"] is True
            assert h.boot_backend.reboot_events[-1] == "plain_reboot"

            c_trial = sw.confirm()
            assert c_trial["result"] == "failed"
            assert c_trial["failed_check"] == "slot_lock_timeout"
            assert h.boot_backend.reboot_events[-1] == "plain_reboot"

            # Kill holder with SIGKILL -> kernel releases flock immediately -> install succeeds!
            h.boot_backend._is_trial = False
            h.boot_backend._booted_slot = "a"
            proc.kill()
            proc.wait(timeout=5.0)
            res = sw.install(bundle)
            assert res["target_slot"] == "b"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

    def test_r5_g3_kill_after_step5_recovers_installed_log_without_duplicates(
        self, tmp_path: Path
    ) -> None:
        """Review 5 G3: kill after Step 5 state or log append recovers exact-once installed log."""
        from silvasonic_slot.switcher import ALL_WRITE_KILL_POINTS, SwitcherKilledError

        assert "step5.after_install_log_append_before_state" in ALL_WRITE_KILL_POINTS
        assert "step5.after_install_log_append" in ALL_WRITE_KILL_POINTS

        for point in (
            "step5.after_state_written",
            "step5.after_install_log_append_before_state",
            "step5.after_install_log_append",
        ):
            h = _make_harness(tmp_path / f"r5-g3-{point}")
            bundle = h.build_bundle(release="0.14.0+22222222")
            h.active_kill_point = point
            sw = h.make_switcher()
            with pytest.raises(SwitcherKilledError) as exc:
                sw.install(bundle)
            assert exc.value.point == point

            h.active_kill_point = None
            h.boot_backend.simulate_boot()
            sw.guard()
            sw.activate()
            h.boot_backend.simulate_boot()
            sw.guard()
            h.set_recorder("mic0", release="0.14.0+22222222", state="recording")
            assert sw.confirm()["result"] == "confirmed"
            installed_logs = [
                e for e in sw.log() if e["result"] == "installed" and e["to_slot"] == "b"
            ]
            assert len(installed_logs) == 1, (
                f"{point}: expected 1 installed log, got {installed_logs}"
            )

    def test_r6_guard_writes_the_installed_entry_once_at_every_kill_point(
        self, tmp_path: Path
    ) -> None:
        """The guard owes the entry of an install that was cut off; it is cut off here too."""
        from silvasonic_slot.switcher import GUARD_WRITE_KILL_POINTS, SwitcherKilledError

        points = [p for p in GUARD_WRITE_KILL_POINTS if p.startswith("guard.install_log.")]
        assert len(points) == 2
        for point in points:
            h = _make_harness(tmp_path / point)
            sw = h.make_switcher()
            h.active_kill_point = "step5.after_state_written"
            with pytest.raises(SwitcherKilledError):
                sw.install(h.build_bundle(release="0.14.0+22222222"))
            h.boot_backend.simulate_boot()
            h.active_kill_point = point
            with pytest.raises(SwitcherKilledError) as exc:
                sw.guard()
            assert exc.value.point == point
            h.active_kill_point = None
            h.boot_backend.simulate_boot()
            sw.guard()
            assert [e["result"] for e in sw.log()].count("installed") == 1, point
            assert json.loads(h.state_path.read_text("utf-8"))["pending_install_log"] is None

    def test_r6_second_install_in_the_same_boot_keeps_the_first_entry(self, tmp_path: Path) -> None:
        """No guard runs between the two, so the second install writes what the first one owes."""
        from silvasonic_slot.switcher import SwitcherKilledError

        h = _make_harness(tmp_path)
        first = h.build_bundle(release="0.14.0+22222222", name="b1.slot.tar")
        second = h.build_bundle(
            release="0.15.0+33333333", root_bytes=b"ROOT-V3-" * 1024, name="b2.slot.tar"
        )
        sw = h.make_switcher()
        h.active_kill_point = "step5.after_state_written"
        with pytest.raises(SwitcherKilledError):
            sw.install(first)
        h.active_kill_point = None
        sw.install(second)
        names = [e["bundle_name"] for e in sw.log() if e["result"] == "installed"]
        assert names == ["b1.slot.tar", "b2.slot.tar"]

    def test_r6_deadline_during_the_prune_leaves_a_committed_slot_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The prune may take a minute; the slot is committed by then."""
        h = _make_harness(tmp_path)
        sw = h.make_switcher()
        sw.install(h.build_bundle(release="0.14.0+22222222"))
        sw.activate()
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222")
        during: list[dict[str, Any]] = []
        finalize = sw._finalize_step10

        def slow_finalize(*args: Any, **kwargs: Any) -> None:
            during.append(sw.deadline(mode="normal"))
            finalize(*args, **kwargs)

        monkeypatch.setattr(sw, "_finalize_step10", slow_finalize)
        assert sw.confirm()["result"] == "confirmed"
        assert [(d["rebooted"], d["reason"]) for d in during] == [(False, "already_confirmed")]

    def test_r6_install_without_a_zstd_program_changes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Before Python 3.14 the standard library cannot unpack an image by itself."""
        import silvasonic_slot.bundle as slot_bundle
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path)
        bundle = h.build_bundle(release="0.14.0+22222222")
        before = _snapshot_station(h)
        real_import = importlib.import_module
        real_which = shutil.which

        def no_zstd_module(name: str, package: str | None = None) -> Any:
            if name == "compression.zstd":
                raise ImportError(name)
            return real_import(name, package)

        monkeypatch.setattr(slot_bundle.importlib, "import_module", no_zstd_module)
        monkeypatch.setattr(
            slot_bundle.shutil,
            "which",
            lambda name, *a, **k: None if name == "zstd" else real_which(name, *a, **k),
        )
        with pytest.raises(SlotRefusalError) as exc:
            h.make_switcher().install(bundle)
        assert exc.value.code == "zstd_missing"
        assert _snapshot_station(h) == before

    def test_r5_build_release_min_schema_version_equals_schema_head(self) -> None:
        """Verify build_release.read_min_schema_version matches core schema.SCHEMA_VERSION."""
        import build_release
        import silvasonic.core.database.schema as core_schema

        assert build_release.read_min_schema_version(ROOT) == core_schema.SCHEMA_VERSION

    def test_r13_f5_guard_silent_readonly_repair_logs_and_does_not_reboot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R13 (F5): a silent no-op repair (read-only card) must not reboot in a loop."""
        # Case A: partition walk booted slot B while slot A is confirmed and autoboot is garbage.
        h = _make_harness(tmp_path / "f5-walk")
        h.boot_backend.autoboot_path.write_bytes(b"corrupted-garbage")
        h.boot_backend.partition_walk_slot = "b"
        booted = h.boot_backend.simulate_boot()
        assert booted.slot == "b" and booted.is_trial is False

        # Fake backend whose repair_autoboot succeeds silently without changing autoboot.txt.
        monkeypatch.setattr(h.boot_backend, "repair_autoboot", lambda _slot: None)
        sw = h.make_switcher()
        res = sw.guard()

        assert res["action"] == "autoboot_repair_failed"
        assert res["reboot"] is False
        assert h.boot_backend.reboot_events == []
        entries = sw.log()
        assert any(
            e["result"] == "autoboot_repair_failed" and "read-back" in e["reason"] for e in entries
        ), entries

        # Case B: missing autoboot.txt on confirmed slot A with silent no-op repair.
        h2 = _make_harness(tmp_path / "f5-same")
        h2.boot_backend.autoboot_path.unlink()
        h2.boot_backend.partition_walk_slot = "a"
        booted2 = h2.boot_backend.simulate_boot()
        assert booted2.slot == "a" and booted2.is_trial is False

        monkeypatch.setattr(h2.boot_backend, "repair_autoboot", lambda _slot: None)
        sw2 = h2.make_switcher()
        res2 = sw2.guard()

        assert res2["action"] == "autoboot_repair_failed"
        assert res2["reboot"] is False
        assert h2.boot_backend.reboot_events == []
        assert any(
            e["result"] == "autoboot_repair_failed" and "read-back" in e["reason"]
            for e in sw2.log()
        )

    def test_r13_l2_eio_during_guard_uncached_readback_logs_and_does_not_reboot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: EIO during Pi5FirmwareBootBackend uncached read-back must not crash guard()."""
        import errno
        import struct

        import silvasonic_slot.autoboot as ab_mod
        import silvasonic_slot.boot as boot_mod

        h = _make_harness(tmp_path / "f5-eio")
        # Build a real FAT32 bootsel image with corrupted autoboot.txt.
        fat_img = tmp_path / "bootsel.fat32"
        fat_img.write_bytes(b"\x00" * (40 * 1024 * 1024))
        subprocess.run(
            ["mkfs.vfat", "-F", "32", "-n", "BOOTSEL", str(fat_img)],
            check=True,
            capture_output=True,
        )
        bad_txt = tmp_path / "bad.txt"
        bad_txt.write_bytes(b"corrupted-garbage")
        subprocess.run(
            ["mcopy", "-o", "-i", str(fat_img), str(bad_txt), "::/autoboot.txt"],
            check=True,
            capture_output=True,
        )

        # Device-tree says partition 4 (slot B), not trial (walk landed on B while A is confirmed).
        dt_root = tmp_path / "dt"
        dt_boot = dt_root / "chosen" / "bootloader"
        dt_boot.mkdir(parents=True)
        (dt_boot / "partition").write_bytes(struct.pack(">I", 4))
        (dt_boot / "tryboot").write_bytes(struct.pack(">I", 0))

        reboots: list[list[str]] = []

        def _fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            reboots.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        backend = boot_mod.Pi5FirmwareBootBackend(
            device_tree_root=dt_root,
            bootsel_device=fat_img,
            mountpoint=tmp_path / "mnt-bootsel",
            runner=_fake_runner,
            manage_mounts=True,
        )

        orig_pread_direct = ab_mod._pread_direct
        orig_pread = ab_mod.os.pread
        fail_eio = {"active": False}

        def _maybe_eio_direct(fd: int, length: int, offset: int) -> bytes:
            if fail_eio["active"]:
                raise OSError(errno.EIO, "Input/output error")
            return orig_pread_direct(fd, length, offset)

        def _maybe_eio_pread(fd: int, length: int, offset: int) -> bytes:
            if fail_eio["active"]:
                raise OSError(errno.EIO, "Input/output error")
            return orig_pread(fd, length, offset)

        def _arm_eio_on_repair(_slot: str) -> None:
            fail_eio["active"] = True

        monkeypatch.setattr(backend, "repair_autoboot", _arm_eio_on_repair)
        monkeypatch.setattr(ab_mod, "_pread_direct", _maybe_eio_direct)
        monkeypatch.setattr(ab_mod.os, "pread", _maybe_eio_pread)

        monkeypatch.setattr(h, "boot_backend", backend)
        sw = h.make_switcher()
        res = sw.guard()
        assert res["action"] == "autoboot_repair_failed"
        assert res["reboot"] is False
        assert reboots == []
        assert any(e["result"] == "autoboot_repair_failed" for e in sw.log())


@pytest.mark.unit
class TestBundleDocumentKindAndRepair:
    """up2 R8 (bundle kind validation) and R6a (switcher --repair option)."""

    def test_r8_bundle_reader_refuses_wrong_kind_and_accepts_missing_or_matching_kind(
        self, tmp_path: Path
    ) -> None:
        """up2 R8: manifest with wrong kind is refused; missing or matching kind stays valid."""
        from silvasonic_slot import bundle as slot_bundle

        base_doc = {
            "contract_version": 1,
            "release": "0.14.0+a1b2c3d4",
            "platform": "rpi5-arm64",
            "built_at": "2026-12-29T12:00:00Z",
            "schema_head": 9,
            "boot": {"size_bytes": 4096, "sha256": "a" * 64},
            "root": {"size_bytes": 8192, "sha256": "b" * 64},
            "models": [],
        }

        # Absent kind stays valid (pre-1.1.0 slot bundles).
        parsed_absent = slot_bundle._validate_manifest_doc(
            dict(base_doc), bundle_name="b.slot.tar", bundle_sha256="c" * 64
        )
        assert parsed_absent.release == "0.14.0+a1b2c3d4"

        # Matching kind stays valid (1.1.0 slot bundles).
        parsed_ok = slot_bundle._validate_manifest_doc(
            {**base_doc, "kind": "silvasonic-slot-bundle"},
            bundle_name="b.slot.tar",
            bundle_sha256="c" * 64,
        )
        assert parsed_ok.release == "0.14.0+a1b2c3d4"

        # Wrong kind (e.g. a signed update-channel payload or unknown kind) is refused.
        for bad_kind in ("silvasonic-update-channel", "other-kind", "", 123):
            with pytest.raises(slot_bundle.BundleVerificationError) as exc_info:
                slot_bundle._validate_manifest_doc(
                    {**base_doc, "kind": bad_kind},
                    bundle_name="b.slot.tar",
                    bundle_sha256="c" * 64,
                )
            assert exc_info.value.code == "manifest_invalid"
            assert "kind" in str(exc_info.value).lower()

    def test_r6a_silent_recorder_repaired_with_repair_flag_and_logged(self, tmp_path: Path) -> None:
        """up2 R6a: silent Recorder refused without --repair; repair release goes through."""
        from silvasonic_slot.switcher import SlotRefusalError

        h = _make_harness(tmp_path / "silent-repair")
        bundle = h.build_bundle(release="0.14.0+22222222")
        # Recorder mic0 is active but silent (error state).
        h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=True)
        sw = h.make_switcher()

        # Without --repair: install refuses unchanged.
        with pytest.raises(SlotRefusalError) as exc_info:
            sw.install(bundle)
        assert exc_info.value.code == "recorders_not_recording"

        # With --repair: install succeeds and names repair in audit log.
        inst_res = sw.install(bundle, repair=True)
        assert inst_res["repair"] is True
        assert any(
            e["result"] == "installed" and e.get("repair") is True and "repair" in e["reason"]
            for e in sw.log()
        )

        # Without --repair: activate refuses unchanged.
        with pytest.raises(SlotRefusalError) as act_exc:
            sw.activate()
        assert act_exc.value.code == "recorders_not_recording"

        # With --repair: activate arms trial with repair=True.
        act_res = sw.activate(repair=True)
        assert act_res["repair"] is True

        # Boot trial slot B where the new release repairs recording.
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        conf_res = sw.confirm()
        assert conf_res["result"] == "confirmed"
        assert any(
            e["result"] == "confirmed" and e.get("repair") is True and "repair" in e["reason"]
            for e in sw.log()
        )

    def test_r6a_one_of_two_mics_dead_goes_through_and_demands_healthy_mic(
        self, tmp_path: Path
    ) -> None:
        """up2 R6a: 1 dead mic + 1 healthy mic updates with --repair and demands the healthy one."""
        h = _make_harness(tmp_path / "two-mics")
        bundle = h.build_bundle(release="0.14.0+22222222")
        h.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)
        h.set_recorder("mic2", release="0.13.0+11111111", state="error", active=False)
        h.unit_states["silvasonic-recorder@mic2.service"] = ("failed", "exit-code")
        h.failed_units = ["silvasonic-recorder@mic2.service"]

        sw = h.make_switcher()
        sw.install(bundle, repair=True)
        sw.activate(repair=True)

        # Trial where mic0 keeps recording and mic2 stays dead/failed -> passes!
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        h.set_recorder("mic2", release="0.14.0+22222222", state="error", active=False)
        h.unit_states["silvasonic-recorder@mic2.service"] = ("failed", "exit-code")
        h.failed_units = ["silvasonic-recorder@mic2.service"]
        res = sw.confirm()
        assert res["result"] == "confirmed"

        # Control: if the new release breaks the healthy mic0 (even if mic2 stays dead), it fails!
        h2 = _make_harness(tmp_path / "two-mics-regress")
        b2 = h2.build_bundle(release="0.14.0+22222222")
        h2.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)
        h2.set_recorder("mic2", release="0.13.0+11111111", state="error", active=False)
        h2.unit_states["silvasonic-recorder@mic2.service"] = ("failed", "exit-code")
        sw2 = h2.make_switcher(recording_timeout_s=0.05, confirm_timeout_s=0.05)
        sw2.install(b2, repair=True)
        sw2.activate(repair=True)
        h2.boot_backend.simulate_boot()
        sw2.guard()
        # mic0 stops recording, mic2 magically starts -> mic0 was demanded, so trial MUST fail!
        h2.set_recorder("mic0", release="0.14.0+22222222", state="error", active=True)
        h2.set_recorder("mic2", release="0.14.0+22222222", state="recording", active=True)
        res2 = sw2.confirm()
        assert res2["result"] == "failed"
        assert res2["failed_check"] == "check1_recorder"

    def test_r6a_only_mic_dead_fails_repair_trial_with_no_recorder_marker(
        self, tmp_path: Path
    ) -> None:
        """up2 R6a: when the only mic stays dead, repair trial fails and falls back."""
        h = _make_harness(tmp_path / "only-mic-dead")
        bundle = h.build_bundle(release="0.14.0+22222222")
        h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=True)
        sw = h.make_switcher(recording_timeout_s=0.05, confirm_timeout_s=0.05)
        sw.install(bundle, repair=True)
        sw.activate(repair=True)

        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="error", active=True)
        res = sw.confirm()
        assert res["result"] == "failed"
        assert res["failed_check"] == "check1_no_recorder_recording"
        assert any(
            e["result"] == "confirm_failed"
            and e.get("repair") is True
            and e.get("failed_check") == "check1_no_recorder_recording"
            for e in sw.log()
        )

    def test_r6a_no_instances_before_repaired_controller_and_no_instances_after(
        self, tmp_path: Path
    ) -> None:
        """up2 R6a: no Recorder instance before -> repair goes through if Controller repairs."""
        # Case 1: Controller was broken (0 instances before); new release starts mic0 recording.
        h1 = _make_harness(tmp_path / "no-inst-repaired")
        b1 = h1.build_bundle(release="0.14.0+22222222")
        h1.recorder_docs.clear()
        h1.recorder_active.clear()
        sw1 = h1.make_switcher()
        sw1.install(b1, repair=True)
        sw1.activate(repair=True)
        h1.boot_backend.simulate_boot()
        sw1.guard()
        h1.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        assert sw1.confirm()["result"] == "confirmed"

        # Case 2: 0 instances before AND 0 instances after -> other checks alone decide.
        h2 = _make_harness(tmp_path / "no-inst-both")
        b2 = h2.build_bundle(release="0.14.0+22222222")
        h2.recorder_docs.clear()
        h2.recorder_active.clear()
        sw2 = h2.make_switcher()
        sw2.install(b2, repair=True)
        sw2.activate(repair=True)
        h2.boot_backend.simulate_boot()
        sw2.guard()
        assert sw2.confirm()["result"] == "confirmed"

    def test_r6a_failed_unit_counts_as_switched_on_and_repairs(self, tmp_path: Path) -> None:
        """up2 R6a: a failed Recorder unit counts as switched on; repair release confirms."""
        # Repaired on new release -> confirmed.
        h = _make_harness(tmp_path / "failed-unit-ok")
        b = h.build_bundle(release="0.14.0+22222222")
        h.set_recorder("mic0", release="0.13.0+11111111", state="error", active=False)
        h.unit_states["silvasonic-recorder@mic0.service"] = ("failed", "exit-code")
        sw = h.make_switcher()
        sw.install(b, repair=True)
        sw.activate(repair=True)
        h.boot_backend.simulate_boot()
        sw.guard()
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        h.unit_states["silvasonic-recorder@mic0.service"] = ("active", "running")
        assert sw.confirm()["result"] == "confirmed"

        # Still failed (or absent) on new release -> MUST NOT confirm!
        h2 = _make_harness(tmp_path / "failed-unit-still-bad")
        b2 = h2.build_bundle(release="0.14.0+22222222")
        h2.set_recorder("mic0", release="0.13.0+11111111", state="error", active=False)
        h2.unit_states["silvasonic-recorder@mic0.service"] = ("failed", "exit-code")
        sw2 = h2.make_switcher(recording_timeout_s=0.05, confirm_timeout_s=0.05)
        sw2.install(b2, repair=True)
        sw2.activate(repair=True)
        h2.boot_backend.simulate_boot()
        sw2.guard()
        # Even if recorder is missing after boot, it was switched-on (failed) before!
        h2.recorder_docs.clear()
        h2.recorder_active.clear()
        res2 = sw2.confirm()
        assert res2["result"] == "failed"
        assert res2["failed_check"] == "check1_no_recorder_recording"

    def test_r6a_cli_accepts_repair_flag(self) -> None:
        """up2 R6a: silvasonic-slot install/activate accept --repair."""
        from silvasonic_slot import cli

        parser = cli._build_parser()
        ns_inst = parser.parse_args(["install", "--repair", "/tmp/b.slot.tar"])
        assert ns_inst.repair is True
        ns_act = parser.parse_args(["activate", "--repair"])
        assert ns_act.repair is True
        ns_default = parser.parse_args(["activate"])
        assert ns_default.repair is False

    def test_m1_repair_trial_fails_check2_when_pre_switch_recording_recorder_crashes(
        self, tmp_path: Path
    ) -> None:
        """M1: repair trial must fail Check 2 if a pre-switch recording Recorder enters failed."""
        # Two mics: mic0 recorded before switch, mic1 was dead before switch.
        # On the new slot, mic0 passes Check 1 and then crashes into `failed` during Check 2.
        h = _make_harness(tmp_path / "m1-pre-switch-crash")
        b = h.build_bundle(release="0.14.0+22222222")
        h.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)
        h.set_recorder("mic1", release="0.13.0+11111111", state="error", active=True)
        sw = h.make_switcher(recording_timeout_s=0.1, confirm_timeout_s=0.1)
        sw.install(b, repair=True)
        sw.activate(repair=True)

        h.boot_backend.simulate_boot()
        sw.guard()
        # mic0 passes Check 1, while both mic0 (pre-switch) and mic1 (already dead) show failed
        # in Check 2's failed_release_units: mic0 MUST fail Check 2 with release_units!
        h.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        h.set_recorder("mic1", release="0.14.0+22222222", state="error", active=False)
        h.failed_units.append("silvasonic-recorder@mic0.service")
        h.failed_units.append("silvasonic-recorder@mic1.service")
        res = sw.confirm()
        assert res["result"] == "failed", res
        assert res["failed_check"] == "release_units", res

        # Control: if ONLY the already-dead mic1 (absent from pre-switch snapshot) is failed
        # while pre-switch mic0 stays healthy, repair trial still confirms.
        h2 = _make_harness(tmp_path / "m1-dead-mic-exempt")
        b2 = h2.build_bundle(release="0.14.0+22222222")
        h2.set_recorder("mic0", release="0.13.0+11111111", state="recording", active=True)
        h2.set_recorder("mic1", release="0.13.0+11111111", state="error", active=True)
        sw2 = h2.make_switcher(recording_timeout_s=0.1, confirm_timeout_s=0.1)
        sw2.install(b2, repair=True)
        sw2.activate(repair=True)
        h2.boot_backend.simulate_boot()
        sw2.guard()
        h2.set_recorder("mic0", release="0.14.0+22222222", state="recording", active=True)
        h2.set_recorder("mic1", release="0.14.0+22222222", state="error", active=False)
        h2.failed_units.append("silvasonic-recorder@mic1.service")
        assert sw2.confirm()["result"] == "confirmed"
