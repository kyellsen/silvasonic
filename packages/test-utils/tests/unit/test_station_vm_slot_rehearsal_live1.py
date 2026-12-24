"""Red-first unit tests for live run 1 findings (LX1-LX7) and Review 3 (M1, L2-L4, L7)."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    USB_MIC_UNIT,
    VmCommandResult,
    VmError,
    build_ab_gpt_layout,
    evaluate_case10_fstab_units,
    evaluate_recording_after_boot,
    inject_root_files,
    load_persistence_rows,
    parse_f4_measurement_from_journal,
    parse_journal_unit_first_monotonic_s,
    read_ext4_file,
    read_ext4_file_optional,
    render_no_data_observer_unit,
    systemd_mount_unit_name,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SLOT_REHEARSAL_MOD = (
    _REPO_ROOT
    / "packages"
    / "test-utils"
    / "src"
    / "silvasonic"
    / "test_utils"
    / "station_vm"
    / "slot_rehearsal.py"
)
_FAULTS_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"
_FIRST_STAGE_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal.py"
_VM_CONFTEST = _REPO_ROOT / "tests" / "vm" / "conftest.py"
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"


def _make_gpt_with_ext4_data(tmp_path: Path) -> Path:
    """Create a small real GPT disk image with a 4 MiB ext4 'data' partition."""
    disk = tmp_path / "dirty-data.raw"
    part = tmp_path / "data.img"
    part.write_bytes(b"\x00" * (4 * 1024 * 1024))
    subprocess.run(["mke2fs", "-t", "ext4", "-F", "-q", str(part)], check=True)

    # 1 MiB GPT header + 4 MiB data partition + 1 MiB tail = 6 MiB total.
    disk.write_bytes(b"\x00" * (6 * 1024 * 1024))
    sfdisk_script = (
        "label: gpt\n"
        "unit: sectors\n"
        'start=2048, size=8192, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name="data"\n'
    )
    subprocess.run(
        ["sfdisk", "--quiet", str(disk)],
        input=sfdisk_script,
        text=True,
        check=True,
    )
    with disk.open("r+b") as fh:
        fh.seek(2048 * 512)
        fh.write(part.read_bytes())
    return disk


def _mark_data_partition_dirty(disk: Path) -> None:
    """Set needs_recovery + not-clean on partition 1 (offset 2048*512) of ``disk``."""
    spec = f"{disk}?offset={2048 * 512}"
    subprocess.run(["debugfs", "-w", "-R", "feature needs_recovery", spec], check=True)
    subprocess.run(["debugfs", "-w", "-R", "ssv state 0", spec], check=True)


def _get_func_node(source: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found")


@pytest.mark.unit
class TestLive1AndReview3Findings:
    """Red-first reproductions for LX1-LX7 and Review 3 (M1, L2-L4, L7)."""

    def test_lx1_stage_tarball_and_durable_copy_in_sync_and_verify_sha256(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """LX1: stage_tarball and durable copy_in fsync file+dir and verify guest SHA-256."""
        from silvasonic.test_utils.station_vm.firmware_vm import FirmwareStationVm
        from silvasonic.test_utils.station_vm.vm import StationVm

        payload = b"silvasonic-stage2-tarball-bytes" * 128
        expected_sha = hashlib.sha256(payload).hexdigest()
        tarball = tmp_path / "release.tar.zst"
        tarball.write_bytes(payload)

        recorded: list[list[str]] = []

        class _FakeStationVm(StationVm):
            def __init__(self, guest_sha: str) -> None:
                self._guest_sha = guest_sha

            def copy_in(
                self,
                local_path: Path,
                remote_path: str,
                *,
                recursive: bool = False,
                durable: bool = False,
            ) -> None:
                recorded.append(
                    ["copy_in", str(local_path), remote_path, str(recursive), str(durable)]
                )

            def exec(self, cmd: Any, **kwargs: Any) -> VmCommandResult:
                del kwargs
                argv = [str(x) for x in cmd]
                recorded.append(argv)
                joined = " ".join(argv)
                stdout = f"{self._guest_sha}\n" if "sha256" in joined else ""
                return VmCommandResult(args=tuple(argv), returncode=0, stdout=stdout, stderr="")

        vm_ok = _FakeStationVm(expected_sha)
        dest = vm_ok.stage_tarball(tarball, refresh_scripts=False)
        assert dest.endswith("/release.tar.zst")
        joined_all = "\n".join(" ".join(c) for c in recorded)
        assert "fsync" in joined_all, f"stage_tarball did not fsync file+dir: {recorded}"
        assert "sha256" in joined_all, f"stage_tarball did not verify guest SHA-256: {recorded}"

        # Corrupted guest SHA-256 must fail loudly with VmError.
        vm_bad = _FakeStationVm("0" * 64)
        with pytest.raises(VmError, match=r"SHA-256|sha256|checksum"):
            vm_bad.stage_tarball(tarball, refresh_scripts=False)

        # FirmwareStationVm.copy_in must accept durable=True and fsync + verify SHA-256.
        fw_recorded: list[list[str]] = []

        class _FakeFwVm(FirmwareStationVm):
            def __init__(self, guest_sha: str) -> None:
                self._guest_sha = guest_sha
                self.ssh_port = 2222
                self.ssh_key = tmp_path / "k"

            def exec(self, cmd: Any, **kwargs: Any) -> VmCommandResult:
                del kwargs
                argv = [str(x) for x in cmd]
                fw_recorded.append(argv)
                joined = " ".join(argv)
                stdout = f"{self._guest_sha}\n" if "sha256" in joined else ""
                return VmCommandResult(args=tuple(argv), returncode=0, stdout=stdout, stderr="")

        fw = _FakeFwVm(expected_sha)
        import silvasonic.test_utils.station_vm.firmware_vm as fw_mod

        monkeypatch.setattr(
            fw_mod.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess([], 0, "", ""),
        )
        fw.copy_in(tarball, "/data/update/bundles/update.slot", durable=True)
        fw_joined = "\n".join(" ".join(c) for c in fw_recorded)
        assert "fsync" in fw_joined and "sha256" in fw_joined

        # Checkpoints and first-stage slot bundle staging must request durable=True.
        assert "durable=True" in _VM_CONFTEST.read_text(encoding="utf-8")
        assert "durable=True" in _FIRST_STAGE_TEST.read_text(encoding="utf-8")

    def test_lx2_inject_root_files_replays_dirty_ext4_journal_and_verifies_readback(
        self, tmp_path: Path
    ) -> None:
        """LX2: inject_root_files runs e2fsck -fy on dirty ext4 and verifies written bytes."""
        disk = _make_gpt_with_ext4_data(tmp_path)
        inject_root_files(disk, "data", files={"/update/.vm-kill-point": b"old-point\n"})
        assert read_ext4_file(disk, "data", "/update/.vm-kill-point") == b"old-point\n"

        # Simulate unreplayed journal after QEMU SIGKILL power cut.
        _mark_data_partition_dirty(disk)
        stats_dirty = subprocess.run(
            ["debugfs", "-R", "stats", f"{disk}?offset={2048 * 512}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "needs_recovery" in stats_dirty

        # Writing to dirty ext4 must replay journal cleanly and persist exact bytes.
        inject_root_files(disk, "data", files={"/update/.vm-kill-point": b"new-point\n"})
        stats_clean = subprocess.run(
            ["debugfs", "-R", "stats", f"{disk}?offset={2048 * 512}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "needs_recovery" not in stats_clean, "dirty journal was not replayed before write"
        assert read_ext4_file(disk, "data", "/update/.vm-kill-point") == b"new-point\n"

        # Removing from dirty ext4 must replay journal cleanly and confirm file gone.
        _mark_data_partition_dirty(disk)
        inject_root_files(disk, "data", removals=["/update/.vm-kill-point"])
        stats_after_rm = subprocess.run(
            ["debugfs", "-R", "stats", f"{disk}?offset={2048 * 512}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "needs_recovery" not in stats_after_rm
        assert read_ext4_file_optional(disk, "data", "/update/.vm-kill-point") is None

        # Unused import check anchor (build_ab_gpt_layout verified available).
        assert callable(build_ab_gpt_layout)

    def test_lx3_serial_output_uses_ttys0_helper_and_zero_journal_plus_console(self) -> None:
        """LX3: test-only units route stdout to /dev/ttyS0 via one helper; no journal+console."""
        from silvasonic.test_utils.station_vm import (
            render_emergency_observer_unit,
            render_vm_serial_output_lines,
        )

        serial_lines = render_vm_serial_output_lines()
        assert "StandardOutput=tty" in serial_lines
        assert "TTYPath=/dev/ttyS0" in serial_lines
        assert "DeviceAllow=" not in serial_lines
        assert "journal+console" not in serial_lines
        assert "DeviceAllow=/dev/ttyS0 rw" in render_vm_serial_output_lines(device_allow=True)

        no_data = render_no_data_observer_unit()
        assert "StandardOutput=tty" in no_data and "TTYPath=/dev/ttyS0" in no_data
        assert "journal+console" not in no_data

        emerg = render_emergency_observer_unit()
        assert "StandardOutput=tty" in emerg and "TTYPath=/dev/ttyS0" in emerg
        assert "CASE10_EMERGENCY_TARGET_REACHED" in emerg

        assert "journal+console" not in _SLOT_REHEARSAL_MOD.read_text(encoding="utf-8")
        assert "journal+console" not in _FAULTS_TEST.read_text(encoding="utf-8")

    def test_lx4_case4_empty_slot_b_refuses_activate_without_expecting_installed_log(self) -> None:
        """LX4: step2.before_state_writing leaves slot B empty -> activate refused, no log."""
        from silvasonic.test_utils.station_vm import (
            evaluate_case4_install_recovery_state,
            expected_case4_cut_outcome,
        )

        exp_empty = expected_case4_cut_outcome("step2.before_state_writing")
        assert exp_empty.expected_slot_b_status == "empty"
        assert (
            evaluate_case4_install_recovery_state(
                exp_empty,
                activate_rc=3,
                activate_stderr="slot_not_written",
                update_log=(),
            )
            == []
        )
        assert evaluate_case4_install_recovery_state(
            exp_empty,
            activate_rc=0,
            activate_stderr="",
            update_log=(),
        )

        exp_written = expected_case4_cut_outcome("step5.after_state_written")
        assert evaluate_case4_install_recovery_state(
            exp_written,
            activate_rc=None,
            activate_stderr="",
            update_log=(),
        )
        assert (
            evaluate_case4_install_recovery_state(
                exp_written,
                activate_rc=None,
                activate_stderr="",
                update_log=({"result": "installed", "to_slot": "b"},),
            )
            == []
        )

    def test_lx5_set_aside_db_listing_filters_wal_shm_in_python_not_broken_grep(
        self, tmp_path: Path
    ) -> None:
        """LX5: set-aside DB filtering uses Python (no broken grep -vE '-(wal|shm)$')."""
        from silvasonic.test_utils.station_vm import filter_set_aside_db_paths

        candidates = [
            "/var/lib/silvasonic/database/silvasonic.db.rollback-20261224T090000Z",
            "/var/lib/silvasonic/database/silvasonic.db.rollback-20261224T090000Z-wal",
            "/var/lib/silvasonic/database/silvasonic.db.rollback-20261224T090000Z-shm",
            "/var/lib/silvasonic/database/silvasonic.db",
        ]
        assert filter_set_aside_db_paths(candidates) == [
            "/var/lib/silvasonic/database/silvasonic.db.rollback-20261224T090000Z"
        ]
        assert "grep -vE '-(" not in _FAULTS_TEST.read_text(encoding="utf-8")
        assert "grep -vE '-(" not in _FIRST_STAGE_TEST.read_text(encoding="utf-8")
        assert tmp_path.is_dir()

    def test_lx6_evaluate_recording_after_boot_requires_current_run_id_not_prior_run(self) -> None:
        """LX6: shutdown segment from previous boot's run_id with mtime>btime must be rejected."""
        from silvasonic.test_utils.station_vm import extract_segment_run_id

        assert (
            extract_segment_run_id("2026-12-24T09-00-01Z_10s_1a2b3c4d_00000000_unsynced.flac")
            == "1a2b3c4d"
        )
        assert extract_segment_run_id("1a2b3c4d_00000000.part.flac") is None

        # Only a segment from the OLD boot's run_id exists (with mtime > btime): MUST FAIL!
        prior_only = {
            "boot_wall_s": 1000.0,
            "boot_id": "boot-2",
            "mic_unit": USB_MIC_UNIT,
            "mic_unit_active": True,
            "recorder_unit_active": True,
            "current_run_id": "bbbb2222",
            "status_state": "recording",
            "status_segments_promoted": 1,
            "journal_has_current_run": True,
            "segments": [
                {
                    "path": "/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/"
                    "2026-12-24T00-16-41Z_10s_aaaa1111_00000004.flac",
                    "run_id": "aaaa1111",
                    "mtime": 1001.0,
                    "size": 65536,
                    "flac_ok": True,
                }
            ],
        }
        findings = evaluate_recording_after_boot(prior_only)
        assert findings, "prior boot's run_id segment must NOT satisfy current boot proof"

        # Missing current_run_id or status_segments_promoted == 0 must also fail.
        no_run = {**prior_only, "current_run_id": None}
        assert evaluate_recording_after_boot(no_run)
        zero_prom = {
            **prior_only,
            "status_segments_promoted": 0,
            "segments": [
                {**prior_only["segments"][0], "run_id": "bbbb2222"},
            ],
        }
        assert evaluate_recording_after_boot(zero_prom)

        # Current boot's run_id with promoted segment + journal entry passes cleanly.
        good = {
            **prior_only,
            "segments": [
                prior_only["segments"][0],
                {
                    "path": "/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/"
                    "2026-12-24T00-16-55Z_10s_bbbb2222_00000000.flac",
                    "run_id": "bbbb2222",
                    "mtime": 1015.0,
                    "size": 65536,
                    "flac_ok": True,
                },
            ],
        }
        assert evaluate_recording_after_boot(good) == []

    def test_lx7_quoted_systemd_properties_and_init_scope_journal_entries(self) -> None:
        """LX7 + audit: shlex-quoted backslash unit names and PID-1 init.scope journal lines."""
        rows = load_persistence_rows(_PERSISTENCE_TSV)
        binds = [systemd_mount_unit_name(r.target_path) for r in rows if r.kind == "bind"]
        # Real systemctl show quotes unit names containing backslashes and doubles the backslash!
        quoted_units = [
            f'"{u.replace(chr(92), chr(92) * 2)}"' if "\\" in u else u
            for u in ["data.mount", *binds]
        ]
        local_fs_props = {
            "Wants": " ".join(quoted_units),
            "Requires": "sysinit.target",
            "After": " ".join(quoted_units),
        }
        mount_props: dict[str, dict[str, str]] = {
            "data.mount": {"Before": "local-fs.target", "Requires": "", "RequiresMountsFor": ""}
        }
        for b in binds:
            mount_props[b] = {
                "Before": "local-fs.target",
                "Requires": "data.mount",
                "RequiresMountsFor": "/data",
            }
        assert (
            evaluate_case10_fstab_units(
                local_fs_props, mount_props, persistence_path=_PERSISTENCE_TSV
            )
            == []
        )

        # Real journald PID 1 messages set _SYSTEMD_UNIT="init.scope" and UNIT="<unit>".
        pid1_journal = "\n".join(
            [
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "init.scope",
                        "UNIT": "data.mount",
                        "__MONOTONIC_TIMESTAMP": "62000000",
                    }
                ),
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "init.scope",
                        "UNIT": "local-fs.target",
                        "__MONOTONIC_TIMESTAMP": "62500000",
                    }
                ),
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "init.scope",
                        "UNIT": "silvasonic-slot-confirm.service",
                        "__MONOTONIC_TIMESTAMP": "63200000",
                    }
                ),
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "init.scope",
                        "UNIT": "silvasonic-slot-confirm.service",
                        "__MONOTONIC_TIMESTAMP": "184500000",
                    }
                ),
            ]
        )
        assert parse_journal_unit_first_monotonic_s(pid1_journal, "data.mount") == pytest.approx(
            62.0
        )
        m = parse_f4_measurement_from_journal(
            pid1_journal, slow_data_delay_s=60.0, host_elapsed_s=187.0
        )
        assert m.data_mount_ready_s == pytest.approx(62.0)
        assert m.local_fs_ready_s == pytest.approx(62.5)
        assert m.fallback_monotonic_s == pytest.approx(184.5)

    def test_review3_m1_case5_in_every_case_evaluator(self) -> None:
        """Review 3 M1: Case 5 verifies recordings, gaps, login, station_id, and models."""
        from silvasonic.test_utils.station_vm import (
            RecorderSegmentJournalEntry,
            evaluate_case5_in_every_case,
        )

        e_pre = RecorderSegmentJournalEntry(
            run_id="aaaa1111",
            sequence=0,
            started_at="2026-12-24T09:00:00Z",
            started_at_unix_s=1000.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-00-00Z_10s_aaaa1111_00000000.flac",
        )
        e_trial = RecorderSegmentJournalEntry(
            run_id="bbbb2222",
            sequence=0,
            started_at="2026-12-24T09:00:25Z",
            started_at_unix_s=1025.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-00-25Z_10s_bbbb2222_00000000.flac",
        )
        e_post = RecorderSegmentJournalEntry(
            run_id="cccc3333",
            sequence=0,
            started_at="2026-12-24T09:00:50Z",
            started_at_unix_s=1050.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-00-50Z_10s_cccc3333_00000000.flac",
        )
        pre_files = {f"/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/{e_pre.raw_name}"}
        post_files = {
            f"/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/{e_pre.raw_name}",
            f"/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/{e_trial.raw_name}",
            f"/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/{e_post.raw_name}",
        }

        assert (
            evaluate_case5_in_every_case(
                pre_files=pre_files,
                post_files=post_files,
                pre_entries=(e_pre,),
                post_entries=(e_pre, e_trial, e_post),
                max_reboot_gap_s=60.0,
                station_id_before="st-1",
                station_id_after="st-1",
                trial_station_id="st-1",
                login_ok_before=True,
                login_ok_after=True,
                trial_login_ok=True,
                slot_a_models_ok=True,
                slot_b_models_ok=True,
            )
            == []
        )

        # Missing trial file on data must fail!
        assert evaluate_case5_in_every_case(
            pre_files=pre_files,
            post_files={
                f"/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/{e_pre.raw_name}",
                f"/var/lib/silvasonic/recorder/m/data/raw/2026-12-24/{e_post.raw_name}",
            },
            pre_entries=(e_pre,),
            post_entries=(e_pre, e_trial, e_post),
            max_reboot_gap_s=60.0,
            station_id_before="st-1",
            station_id_after="st-1",
            trial_station_id="st-1",
            login_ok_before=True,
            login_ok_after=True,
            trial_login_ok=True,
            slot_a_models_ok=True,
            slot_b_models_ok=True,
        )

        # Gap exceeding max_reboot_gap_s must fail!
        e_late = RecorderSegmentJournalEntry(
            run_id="cccc3333",
            sequence=0,
            started_at="2026-12-24T09:03:20Z",
            started_at_unix_s=1200.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-00-50Z_10s_cccc3333_00000000.flac",
        )
        assert evaluate_case5_in_every_case(
            pre_files=pre_files,
            post_files=post_files,
            pre_entries=(e_pre,),
            post_entries=(e_pre, e_trial, e_late),
            max_reboot_gap_s=60.0,
            station_id_before="st-1",
            station_id_after="st-1",
            trial_station_id="st-1",
            login_ok_before=True,
            login_ok_after=True,
            trial_login_ok=True,
            slot_a_models_ok=True,
            slot_b_models_ok=True,
        )

    def test_review3_l2_l3_l4_l7_hardening(self) -> None:
        """Review 3 L2, L3, L4, L7: 04i iterates constant, 06a row bounds, 10b baseline, 10a B."""
        from silvasonic.test_utils.station_vm import evaluate_case10_outer_control

        # L4 evaluator: control must survive strictly past baseline + margin.
        assert evaluate_case10_outer_control(baseline_elapsed_s=38.0, control_survived_s=65.0) == []
        assert evaluate_case10_outer_control(baseline_elapsed_s=50.0, control_survived_s=55.0)

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        tree = ast.parse(src)

        # L2: every CASE4_*_POINTS constant must be iterated in a for-loop inside a test_case_04*.
        case4_const_names = {
            n.target.id
            for n in tree.body
            if isinstance(n, ast.AnnAssign)
            and isinstance(n.target, ast.Name)
            and n.target.id.startswith("CASE4_")
            and n.target.id.endswith("_POINTS")
        }
        iterated_names: set[str] = set()
        for fn in tree.body:
            if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_case_04"):
                for node in ast.walk(fn):
                    if isinstance(node, ast.For):
                        for sub in ast.walk(node.iter):
                            if isinstance(sub, ast.Name) and sub.id in case4_const_names:
                                iterated_names.add(sub.id)
        assert iterated_names == case4_const_names, (
            f"uniterated CASE4_*_POINTS constants: {sorted(case4_const_names - iterated_names)}"
        )

        # L7: Case 10a collects fstab unit properties on BOTH slot A and confirmed slot B.
        fn_10a = _get_func_node(src, "test_case_10a_late_mount_fstab_order_and_f4_measurement")
        collect_calls = [
            n
            for n in ast.walk(fn_10a)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "_collect_fstab_unit_props"
        ]
        assert len(collect_calls) >= 2, (
            f"expected >=2 fstab checks (A and B), got {len(collect_calls)}"
        )
