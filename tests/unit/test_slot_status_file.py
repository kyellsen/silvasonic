"""Unit tests for /run/silvasonic-slot/status.json writer (ADR-0057 §2.6, ND6 R4)."""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_ROOT = ROOT / "deploy" / "slot"
SLOT_LIB = SLOT_ROOT / "usr" / "local" / "libexec"
SLOT_UNITS_DIR = SLOT_ROOT / "etc" / "systemd" / "system"
STATION_APPLICATION_ID = 0x5356534E

if str(SLOT_LIB) not in sys.path:
    sys.path.insert(0, str(SLOT_LIB))


def _seed_slot_root_units(slot_root: Path) -> None:
    units_dst = slot_root / "etc" / "systemd" / "system"
    units_dst.mkdir(parents=True, exist_ok=True)
    for unit_file in SLOT_UNITS_DIR.glob("silvasonic-slot-*"):
        if unit_file.is_file():
            shutil.copy2(unit_file, units_dst / unit_file.name)
    for target_dir, units in (
        (
            "multi-user.target.wants",
            (
                "silvasonic-slot-guard.service",
                "silvasonic-slot-confirm.service",
                "silvasonic-slot-first-boot.service",
            ),
        ),
        ("timers.target.wants", ("silvasonic-slot-deadline.timer",)),
        ("sysinit.target.wants", ("silvasonic-slot-outer-deadline.timer",)),
    ):
        wants = units_dst / target_dir
        wants.mkdir(parents=True, exist_ok=True)
        for unit in units:
            link = wants / unit
            if not link.exists() and not link.is_symlink():
                link.symlink_to(f"/etc/systemd/system/{unit}")


def _make_switcher(
    tmp_path: Path,
    *,
    booted_slot: Literal["a", "b"] = "a",
    is_trial: bool = False,
    with_mark: bool = False,
    data_mounted: bool = True,
    microphones_expected: int = 0,
    recorders_recording: int = 0,
    api_healthy: bool = True,
    notices: list[str] | None = None,
    run_dir: Path | None = None,
    prune_set_aside: Callable[[], None] | None = None,
) -> tuple[Any, Any, Path, Path]:
    from silvasonic_slot.boot import FakeBootBackend
    from silvasonic_slot.confirm import ConfirmationEnvironment
    from silvasonic_slot.provisioned import ProvisionedMark, write_provisioned_mark_durable
    from silvasonic_slot.state import SlotRecord, SlotState, write_state_durable
    from silvasonic_slot.switcher import SlotSwitcher, SwitcherConfig

    release = "0.14.0+11111111"
    bootsel_dir = tmp_path / "bootsel"
    data_dir = tmp_path / "data"
    identity_dir = tmp_path / "identity"
    effective_run_dir = run_dir if run_dir is not None else tmp_path / "run-slot"
    bootsel_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "update").mkdir(parents=True, exist_ok=True)
    identity_dir.mkdir(parents=True, exist_ok=True)

    # Create minimal station DB at schema_head=9.
    db_path = data_dir / "silvasonic" / "database" / "silvasonic.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
        conn.execute("PRAGMA user_version = 9")
        conn.commit()
    finally:
        conn.close()

    # Boot partitions + slot roots with valid units for arming slot B.
    partitions: dict[str, Path] = {}
    boot_bytes = b"BOOT-IMAGE-BYTES" * 16
    boot_sha = hashlib.sha256(boot_bytes).hexdigest()
    for lbl in ("boot-a", "boot-b", "root-a", "root-b"):
        p = tmp_path / "parts" / lbl
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(boot_bytes)
        partitions[lbl] = p

    slot_roots: dict[str, Path] = {}
    for s in ("a", "b"):
        sr = tmp_path / f"slot-root-{s}"
        _seed_slot_root_units(sr)
        slot_roots[s] = sr

    backend = FakeBootBackend(
        bootsel_dir=bootsel_dir,
        booted_slot=booted_slot,
        is_trial=is_trial,
    )
    default_slot: Literal["a", "b"] = "a" if (is_trial and booted_slot == "b") else booted_slot
    backend.seed_autoboot(default_slot)

    now = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.UTC)
    now_iso = "2026-12-24T12:00:00Z"
    state = SlotState(
        confirmed_slot="a",
        slots={
            "a": SlotRecord(
                slot="a",
                status="confirmed",
                confirmed_once=True,
                release=release,
                schema_head=9,
                boot_size_bytes=len(boot_bytes),
                boot_sha256=boot_sha,
            ),
            "b": SlotRecord(
                slot="b",
                status="written",
                confirmed_once=False,
                release=release,
                schema_head=9,
                boot_size_bytes=len(boot_bytes),
                boot_sha256=boot_sha,
            ),
        },
        pending_trial=None,
        last_updated_at=now_iso,
    )
    write_state_durable(data_dir / "update" / "state.json", state)

    if with_mark:
        write_provisioned_mark_durable(
            data_dir / "update" / "provisioned.json",
            ProvisionedMark(
                microphones_expected=microphones_expected,
                state="pending",
                updated_at=now_iso,
            ),
        )

    rec_docs: dict[str, dict[str, Any]] = {}
    rec_paths: dict[str, Path] = {}
    for idx in range(recorders_recording):
        inst = f"0869-0389-TEST{idx:04d}"
        doc = {
            "contract_version": 1,
            "service": "recorder",
            "instance_id": inst,
            "version": release,
            "timestamp": now.timestamp(),
            "status": "ok",
            "recorder": {
                "state": "recording",
                "segments_promoted": 3,
                "last_segment_at": now_iso,
            },
        }
        rec_docs[inst] = doc
        rp = tmp_path / "rec-status" / inst / "status.json"
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(doc), encoding="utf-8")
        rec_paths[inst] = rp

    env = ConfirmationEnvironment(
        is_data_mounted=lambda: data_mounted,
        is_identity_mounted=lambda: True,
        check_topology=lambda: (True, "ok"),
        unit_status=lambda u: ("active", "success"),
        failed_release_units=lambda: [],
        read_db_schema_version=lambda: 9,
        has_cgroup_memory_controller=lambda: True,
        check_api_health=lambda: (api_healthy, "http_200" if api_healthy else "unreachable"),
        check_gateway_health=lambda: (True, "http_200"),
        list_recorder_instances=lambda: sorted(rec_docs),
        is_unit_active=lambda u: True,
        unit_main_pid=lambda u: 4242,
        read_proc_exe=lambda pid: f"/opt/silvasonic/releases/{release}/bin/silvasonic-recorder",
        exe_in_release=lambda exe, rel: bool(exe and rel in exe),
        read_and_validate_status=lambda path, inst: (
            (rec_docs[inst], os.lstat(path), None) if inst in rec_docs else (None, None, "missing")
        ),
        recorder_status_path=lambda inst: rec_paths.get(inst, tmp_path / "missing" / inst),
        recorder_config_path=lambda inst: tmp_path / "missing-cfg" / f"{inst}.json",
        prune_set_aside=prune_set_aside if prune_set_aside is not None else (lambda: None),
        poll_sleep=lambda: None,
    )

    def _default_ok_bench(cmd: list[str], _timeout_s: float) -> subprocess.CompletedProcess[str]:
        out_idx = cmd.index("--output") + 1
        out_p = Path(cmd[out_idx])
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "checked_at": now_iso,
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

    captured_notices = notices if notices is not None else []
    cfg = SwitcherConfig(
        data_dir=data_dir,
        identity_dir=identity_dir,
        run_dir=effective_run_dir,
        partition_paths=partitions,
        slot_root_provider=lambda s: slot_roots[s],
        is_partition_mounted=lambda lbl: False,
        is_clock_synced=lambda: True,
        now_utc=lambda: now,
        running_slot_metadata=lambda: (release, now_iso),
        running_slot_schema_head=lambda: 9,
        notice_sink=captured_notices.append,
        recording_timeout_s=0.01,
        confirm_timeout_s=0.01,
        hardware_bench_runner=_default_ok_bench,
    )
    switcher = SlotSwitcher(boot_backend=backend, config=cfg, confirm_env=env)
    return (
        switcher,
        backend,
        effective_run_dir / "status.json",
        data_dir / "update" / "provisioned.json",
    )


@pytest.mark.unit
class TestSlotStatusFileWriter:
    """Direct tests of atomic 0644 status file writing and symlink refusal (R4)."""

    def test_writes_schema_version_slot_accepted_with_mode_0644_under_strict_umask(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_slot.status_file import SLOT_STATUS_SCHEMA_VERSION, write_slot_status

        status_path = tmp_path / "run-slot" / "status.json"
        old_umask = os.umask(0o077)
        try:
            write_slot_status(status_path, slot="b", accepted=True)
        finally:
            os.umask(old_umask)

        st = os.lstat(status_path)
        assert stat.S_ISREG(st.st_mode)
        assert stat.S_IMODE(st.st_mode) == 0o644
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": SLOT_STATUS_SCHEMA_VERSION,
            "slot": "b",
            "accepted": True,
        }
        assert SLOT_STATUS_SCHEMA_VERSION == 1
        assert list(status_path.parent.glob("*.tmp*")) == []

    def test_refuses_symlink_at_status_path_and_never_touches_target(self, tmp_path: Path) -> None:
        from silvasonic_slot.status_file import write_slot_status

        run_dir = tmp_path / "run-slot"
        run_dir.mkdir()
        victim = tmp_path / "victim.txt"
        victim.write_text("UNTOUCHED", encoding="utf-8")
        link = run_dir / "status.json"
        link.symlink_to(victim)

        with pytest.raises(OSError):
            write_slot_status(link, slot="a", accepted=True)

        assert link.is_symlink()
        assert victim.read_text(encoding="utf-8") == "UNTOUCHED"

    def test_refuses_symlink_parent_directory(self, tmp_path: Path) -> None:
        from silvasonic_slot.status_file import write_slot_status

        real_dir = tmp_path / "real"
        real_dir.mkdir()
        link_dir = tmp_path / "run-slot"
        link_dir.symlink_to(real_dir)

        with pytest.raises(OSError):
            write_slot_status(link_dir / "status.json", slot="a", accepted=False)

        assert list(real_dir.iterdir()) == []


@pytest.mark.unit
class TestSlotStatusLifecycle:
    """Guard, first-boot, and confirm update /run/silvasonic-slot/status.json (R4)."""

    def test_guard_writes_accepted_true_on_plain_boot_without_mark(self, tmp_path: Path) -> None:
        switcher, _, status_path, _ = _make_switcher(
            tmp_path, booted_slot="a", is_trial=False, with_mark=False
        )
        res = switcher.guard()
        assert res["action"] == "steady"
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "a",
            "accepted": True,
        }
        assert stat.S_IMODE(os.lstat(status_path).st_mode) == 0o644

    def test_guard_writes_accepted_false_when_provisioned_mark_exists(self, tmp_path: Path) -> None:
        switcher, _, status_path, _ = _make_switcher(
            tmp_path, booted_slot="a", is_trial=False, with_mark=True
        )
        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "a",
            "accepted": False,
        }

    def test_guard_writes_accepted_false_on_trial_boot(self, tmp_path: Path) -> None:
        switcher, _, status_path, _ = _make_switcher(
            tmp_path, booted_slot="b", is_trial=True, with_mark=False
        )
        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": False,
        }

    def test_first_boot_writes_status_on_pass_and_on_failure(self, tmp_path: Path) -> None:
        # Failure path: API unhealthy -> first_boot fails and writes accepted=false.
        switcher_fail, _, status_fail, _ = _make_switcher(
            tmp_path / "fail",
            booted_slot="a",
            is_trial=False,
            with_mark=True,
            microphones_expected=0,
            api_healthy=False,
        )
        res_fail = switcher_fail.first_boot()
        assert res_fail["result"] == "failed"
        assert json.loads(status_fail.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "a",
            "accepted": False,
        }

        # Pass path: first_boot passes slot A and arms slot B; mark still exists -> accepted=false.
        switcher_ok, backend_ok, status_ok, mark_ok = _make_switcher(
            tmp_path / "ok",
            booted_slot="a",
            is_trial=False,
            with_mark=True,
            microphones_expected=1,
            recorders_recording=1,
            api_healthy=True,
        )
        res_ok = switcher_ok.first_boot()
        assert res_ok["result"] == "trial_armed"
        assert backend_ok.tryboot_armed is True
        assert mark_ok.exists()
        assert json.loads(status_ok.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "a",
            "accepted": False,
        }

    def test_confirm_commit_flips_accepted_to_true_and_removes_mark(self, tmp_path: Path) -> None:
        switcher, backend, status_path, mark_path = _make_switcher(
            tmp_path,
            booted_slot="b",
            is_trial=True,
            with_mark=True,
            microphones_expected=0,
            api_healthy=True,
        )
        # Guard at boot writes accepted=false while trial is running.
        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": False,
        }

        # Confirm commits slot B, removes provisioned.json, and flips accepted=true at once.
        res = switcher.confirm()
        assert res["result"] == "confirmed"
        assert backend.default_slot() == "b"
        assert not mark_path.exists()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": True,
        }

    def test_status_write_failure_is_logged_and_never_fails_guard_first_boot_or_confirm(
        self, tmp_path: Path
    ) -> None:
        # Plant a symlink at status.json so every status write fails cleanly.
        victim = tmp_path / "victim.txt"
        victim.write_text("KEEP", encoding="utf-8")

        # 1. guard
        notices_g: list[str] = []
        run_g = tmp_path / "run-g"
        run_g.mkdir()
        (run_g / "status.json").symlink_to(victim)
        sw_g, _, _, _ = _make_switcher(
            tmp_path / "g", booted_slot="a", is_trial=False, notices=notices_g, run_dir=run_g
        )
        assert sw_g.guard()["action"] == "steady"
        assert any("status.json" in msg for msg in notices_g)

        # 2. first_boot (passed)
        notices_fb: list[str] = []
        run_fb = tmp_path / "run-fb"
        run_fb.mkdir()
        (run_fb / "status.json").symlink_to(victim)
        sw_fb, _, _, _ = _make_switcher(
            tmp_path / "fb",
            booted_slot="a",
            is_trial=False,
            with_mark=True,
            microphones_expected=0,
            notices=notices_fb,
            run_dir=run_fb,
        )
        assert sw_fb.first_boot()["result"] == "trial_armed"
        assert any("status.json" in msg for msg in notices_fb)

        # 3. confirm (commit)
        notices_c: list[str] = []
        run_c = tmp_path / "run-c"
        run_c.mkdir()
        (run_c / "status.json").symlink_to(victim)
        sw_c, backend_c, _, mark_c = _make_switcher(
            tmp_path / "c",
            booted_slot="b",
            is_trial=True,
            with_mark=True,
            notices=notices_c,
            run_dir=run_c,
        )
        assert sw_c.confirm()["result"] == "confirmed"
        assert backend_c.default_slot() == "b"
        assert not mark_c.exists()
        assert any("status.json" in msg for msg in notices_c)
        assert victim.read_text(encoding="utf-8") == "KEEP"

    def test_guard_writes_accepted_false_when_data_not_mounted(self, tmp_path: Path) -> None:
        """L1: unmounted /data leaves mark unknown, so accepted must be false."""
        switcher, _, status_path, _ = _make_switcher(
            tmp_path,
            booted_slot="a",
            is_trial=False,
            with_mark=True,
            data_mounted=False,
        )
        res = switcher.guard()
        assert res["action"] == "no_data_plain"
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "a",
            "accepted": False,
        }

    def test_guard_writes_accepted_false_when_provisioned_mark_stat_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: non-ENOENT error inspecting provisioned.json must not report accepted=true."""
        switcher, _, status_path, mark_path = _make_switcher(
            tmp_path, booted_slot="a", is_trial=False, with_mark=False
        )
        real_lstat = os.lstat

        def _failing_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if Path(path) == mark_path:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_lstat(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", _failing_lstat)
        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "a",
            "accepted": False,
        }

    def test_guard_writes_status_file_even_when_state_write_raises_enospc(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: a failing write_state_durable inside guard still leaves status.json written."""
        import silvasonic_slot.switcher as switcher_mod

        switcher, _, status_path, _ = _make_switcher(
            tmp_path, booted_slot="b", is_trial=True, with_mark=False
        )

        def _enospc(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(switcher_mod, "write_state_durable", _enospc)
        with pytest.raises(OSError) as exc_info:
            switcher.guard()
        assert exc_info.value.errno == errno.ENOSPC
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": False,
        }

    def test_confirm_without_mark_writes_accepted_true_before_prune_runs(
        self, tmp_path: Path
    ) -> None:
        """L3: ordinary update trial flips accepted=true at commit before slow DB prune."""
        observed_during_prune: list[dict[str, Any] | None] = []
        status_holder: list[Path] = []

        def _observe_prune() -> None:
            sp = status_holder[0]
            observed_during_prune.append(
                json.loads(sp.read_text(encoding="utf-8")) if sp.is_file() else None
            )

        switcher, _, status_path, _ = _make_switcher(
            tmp_path,
            booted_slot="b",
            is_trial=True,
            with_mark=False,
            prune_set_aside=_observe_prune,
        )
        status_holder.append(status_path)
        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8"))["accepted"] is False

        res = switcher.confirm()
        assert res["result"] == "confirmed"
        assert observed_during_prune == [{"schema_version": 1, "slot": "b", "accepted": True}]

    def test_manual_guard_or_first_boot_after_commit_keeps_accepted_true(
        self, tmp_path: Path
    ) -> None:
        """L3: rerunning guard or first_boot in the same boot after commit stays accepted=true."""
        switcher, _, status_path, _ = _make_switcher(
            tmp_path,
            booted_slot="b",
            is_trial=True,
            with_mark=True,
            microphones_expected=0,
            api_healthy=True,
        )
        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8"))["accepted"] is False

        assert switcher.confirm()["result"] == "confirmed"
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": True,
        }

        switcher.guard()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": True,
        }

        switcher.first_boot()
        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": True,
        }

    @pytest.mark.parametrize("op", ["guard", "first_boot"])
    def test_garbage_confirm_marker_never_fails_guard_or_first_boot(
        self, tmp_path: Path, op: str
    ) -> None:
        """F2: non-UTF-8 /run/silvasonic-slot/confirmed must never fail guard or first_boot."""
        switcher, _, status_path, _ = _make_switcher(
            tmp_path, booted_slot="b", is_trial=True, with_mark=False
        )
        marker = status_path.parent / "confirmed"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"\xff\xfe\xfd")

        if op == "guard":
            res = switcher.guard()
            assert res["booted_slot"] == "b"
        else:
            res = switcher.first_boot()
            assert res["result"] == "not_a_plain_boot"

        assert json.loads(status_path.read_text(encoding="utf-8")) == {
            "schema_version": 1,
            "slot": "b",
            "accepted": False,
        }

    def test_error_computing_accepted_is_caught_inside_status_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F2: any exception while computing accepted is logged and never fails guard."""
        notices: list[str] = []
        switcher, _, _, _ = _make_switcher(
            tmp_path, booted_slot="a", is_trial=False, notices=notices
        )
        monkeypatch.setattr(
            switcher,
            "_compute_slot_accepted",
            lambda _booted: (_ for _ in ()).throw(RuntimeError("probe boom")),
        )
        res = switcher.guard()
        assert res["action"] == "steady"
        assert any("status.json" in msg for msg in notices)


@pytest.mark.unit
class TestSystemdUnitsReadVisibility:
    """R9: Controller unit reads station-seed.yml and API unit reads slot status.json as-is."""

    @staticmethod
    def _parse_unit(path: Path) -> dict[str, dict[str, list[str]]]:
        sections: dict[str, dict[str, list[str]]] = {}
        current: dict[str, list[str]] | None = None
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                current = sections.setdefault(line[1:-1].strip(), {})
                continue
            if current is not None and "=" in line:
                k, v = line.split("=", 1)
                current.setdefault(k.strip(), []).append(v.strip())
        return sections

    @staticmethod
    def _tokens(parsed: dict[str, dict[str, list[str]]], section: str, key: str) -> list[str]:
        out: list[str] = []
        for val in parsed.get(section, {}).get(key, ()):
            out.extend(val.split())
        return out

    def test_controller_unit_can_read_station_seed_with_existing_sandboxing(self) -> None:
        unit = self._parse_unit(
            ROOT / "deploy" / "native" / "stage2" / "systemd" / "silvasonic-controller.service"
        )
        assert "/etc/silvasonic" in self._tokens(unit, "Unit", "RequiresMountsFor")
        assert self._tokens(unit, "Service", "ProtectSystem") == ["strict"]
        blocked = set(self._tokens(unit, "Service", "InaccessiblePaths")) | set(
            self._tokens(unit, "Service", "TemporaryFileSystem")
        )
        for prefix in ("/etc", "/etc/silvasonic", "/etc/silvasonic/station-seed.yml"):
            assert prefix not in blocked

    def test_api_unit_can_read_slot_status_and_starts_after_guard(self) -> None:
        stage2 = ROOT / "deploy" / "native" / "stage2" / "systemd"
        api = self._parse_unit(stage2 / "silvasonic-api.service")
        migrate = self._parse_unit(stage2 / "silvasonic-database-migrate.service")
        recover = self._parse_unit(stage2 / "silvasonic-database-recover.service")
        guard = self._parse_unit(SLOT_UNITS_DIR / "silvasonic-slot-guard.service")

        assert self._tokens(api, "Service", "ProtectSystem") == ["strict"]
        blocked = set(self._tokens(api, "Service", "InaccessiblePaths")) | set(
            self._tokens(api, "Service", "TemporaryFileSystem")
        )
        for prefix in (
            "/run",
            "/run/silvasonic-slot",
            "/run/silvasonic-slot/status.json",
            "/proc/device-tree",
        ):
            assert prefix not in blocked

        # Ordering chain: guard -> recover -> migrate -> api.
        assert "silvasonic-database-recover.service" in self._tokens(guard, "Unit", "Before")
        assert "silvasonic-database-migrate.service" in self._tokens(recover, "Unit", "Before")
        assert "silvasonic-database-recover.service" in self._tokens(migrate, "Unit", "After")
        assert "silvasonic-database-migrate.service" in self._tokens(api, "Unit", "After")
