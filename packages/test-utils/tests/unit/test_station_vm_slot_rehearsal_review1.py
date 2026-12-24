"""Red-first regression tests reproducing every code finding from Review 1 (H1, M1-M3, L1-L5)."""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import (
    DB_CLIENT_UNITS,
    SlotDiskLayout,
    SlotImageMeta,
    VmError,
    assemble_ab_slot_disk,
    build_data_partition_image,
    ensure_ssh_keypair,
    evaluate_case5_missing_backup_report,
    mutate_boot_cmdline,
    mutate_boot_config_txt,
    read_ext4_file,
    render_slot_kill_hook_script,
    resolve_boot_plan,
    resolve_open_timeout_s,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_FAULTS_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"


def _make_small_boot_fat(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(4 * 1024 * 1024)
    subprocess.run(["mkfs.vfat", "-F", "12", "-n", "BOOT", str(path)], check=True)
    stage = path.parent / f".{path.stem}-stage"
    stage.mkdir(exist_ok=True)
    (stage / "vmlinuz").write_bytes(b"KERNEL")
    (stage / "initrd.img").write_bytes(b"INITRD")
    (stage / "config.txt").write_text(
        "[all]\n"
        "arm_64bit=1\n"
        "kernel_watchdog_timeout=15\n"
        "[boot_partition=3]\n"
        "cmdline=cmdline-a.txt\n"
        "[boot_partition=4]\n"
        "cmdline=cmdline-b.txt\n",
        encoding="utf-8",
    )
    (stage / "cmdline-a.txt").write_text(
        "root=PARTLABEL=root-a ro rootwait panic=10 watchdog.open_timeout=120 silvasonic.slot=a\n",
        encoding="utf-8",
    )
    (stage / "cmdline-b.txt").write_text(
        "root=PARTLABEL=root-b ro rootwait panic=10 watchdog.open_timeout=120 silvasonic.slot=b\n",
        encoding="utf-8",
    )
    for fname in ("vmlinuz", "initrd.img", "config.txt", "cmdline-a.txt", "cmdline-b.txt"):
        subprocess.run(
            ["mcopy", "-o", "-i", str(path), str(stage / fname), f"::{fname}"],
            check=True,
        )
    return path


def _make_small_root_ext4(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.parent / f".{path.stem}-stage"
    dropin = stage / "etc" / "systemd" / "system" / "caddy.service.d"
    dropin.mkdir(parents=True, exist_ok=True)
    (dropin / "silvasonic.conf").write_text(
        "[Unit]\n"
        "RequiresMountsFor=/etc/silvasonic\n"
        "[Service]\n"
        "ExecStart=\n"
        "ExecStart=/usr/bin/caddy run --config /etc/caddy/Caddyfile\n"
        "ProtectSystem=strict\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "mke2fs",
            "-q",
            "-F",
            "-t",
            "ext4",
            "-E",
            "root_owner=0:0",
            "-d",
            str(stage),
            str(path),
            "12M",
        ],
        check=True,
    )
    return path


def _make_compact_disk(tmp_path: Path) -> Path:
    compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
    _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
    boot_a = _make_small_boot_fat(tmp_path / "boot-a.img")
    root_a = _make_small_root_ext4(tmp_path / "root-a.img")
    meta = SlotImageMeta(
        boot_img=boot_a,
        root_img=root_a,
        release="0.13.0+11111111",
        platform="vm-amd64",
        schema_head=9,
        built_at="2026-12-24T00:00:00Z",
        boot_size_bytes=boot_a.stat().st_size,
        boot_sha256="a" * 64,
        root_size_bytes=root_a.stat().st_size,
        root_sha256="b" * 64,
    )
    data_img = build_data_partition_image(
        tmp_path / "data.img",
        size_mib=compact.data_mib,
        persistence_path=_PERSISTENCE_TSV,
        ssh_login_pub=pub,
        host_keys_dir=tmp_path / "host-keys",
        slot_a_meta=meta,
    )
    return assemble_ab_slot_disk(
        tmp_path / "compact.raw",
        boot_a_img=boot_a,
        root_a_img=root_a,
        boot_b_img=boot_a,
        root_b_img=root_a,
        data_img=data_img,
        layout=compact,
    )


def _extract_literal(source: str, name: str) -> object:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    return ast.literal_eval(node.value)
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {_FAULTS_TEST}")


def _get_func_src(source: str, func_name: str) -> str:
    tree = ast.parse(source)
    lines = source.splitlines()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            start = (
                min(d.lineno for d in node.decorator_list) if node.decorator_list else node.lineno
            )
            assert node.end_lineno is not None
            return "\n".join(lines[start - 1 : node.end_lineno])
    raise AssertionError(f"{func_name} not found in {_FAULTS_TEST}")


class TestReview1Findings:
    """Reproduces every code finding from Review 1 before fixing."""

    def test_h1_shared_checkpoints_parallel_case4_split_and_06c_timeout(self) -> None:
        """H1: shared checkpoint fixtures eliminate duplicate builds; Case 4 split <= 7 cuts."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        assert "_build_staged_checkpoint(" not in _get_func_src(
            src, "test_case_06c_real_600s_deadline_timer"
        ), "06c must reuse shared checkpoint fixture rather than building its own"
        assert "slot_b_same_checkpoint" in src
        assert "slot_a_staged_checkpoint" in src
        assert "slot_b_schema_checkpoint" in src

        # 06c must have >= 1200 s timeout so 600 s deadline + boots never trips LV9.
        fn_06c_src = _get_func_src(src, "test_case_06c_real_600s_deadline_timer")
        assert "@pytest.mark.timeout(1200)" in fn_06c_src

        # Case 4c must not cram 12 cuts into one test (split into 04c/04d/04e).
        tree = ast.parse(src)
        case4_tests = [
            n.name
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name.startswith("test_case_04")
        ]
        assert len(case4_tests) >= 5, f"expected >= 5 parallel Case 4 tests, got {case4_tests}"

    def test_m1_case6_timer_controls_require_scaled_outer_greater_than_deadline(self) -> None:
        """M1: Case 6 timer controls prove D < O separation and reject vacuous timings."""
        from silvasonic.test_utils.station_vm import evaluate_case6_timer_controls

        # Valid triad: D=30 s, O=90 s -> baseline ~35 s, no-deadline ~95 s, both-masked > 115 s.
        assert (
            evaluate_case6_timer_controls(
                baseline_elapsed_s=36.0,
                no_deadline_elapsed_s=96.0,
                both_masked_survived_s=115.0,
                scaled_deadline_s=30.0,
                scaled_outer_s=90.0,
            )
            == []
        )

        # Vacuous config (O <= D) must be rejected.
        assert evaluate_case6_timer_controls(
            baseline_elapsed_s=35.0,
            no_deadline_elapsed_s=50.0,
            both_masked_survived_s=65.0,
            scaled_deadline_s=600.0,
            scaled_outer_s=55.0,
        )

        # If deadline wasn't masked (rebooted at 35 s instead of ~90 s), control MUST fail!
        f_early = evaluate_case6_timer_controls(
            baseline_elapsed_s=36.0,
            no_deadline_elapsed_s=38.0,
            both_masked_survived_s=115.0,
            scaled_deadline_s=30.0,
            scaled_outer_s=90.0,
        )
        assert any("deadline" in m.lower() or "outer" in m.lower() for m in f_early), f_early

        # Waiting less than O for both-masked control MUST fail (vacuous)!
        f_short = evaluate_case6_timer_controls(
            baseline_elapsed_s=36.0,
            no_deadline_elapsed_s=96.0,
            both_masked_survived_s=65.0,
            scaled_deadline_s=30.0,
            scaled_outer_s=90.0,
        )
        assert any("both" in m.lower() or "outer" in m.lower() for m in f_short), f_short

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        assert "evaluate_case6_timer_controls" in _get_func_src(
            src, "test_case_06b_silent_recorder_and_timer_controls"
        )

    def test_m2_watchdog_control_keeps_rig_hardware_watchdog_enabled(self, tmp_path: Path) -> None:
        """M2: watchdog control keeps watchdog_enabled=True and strips ONLY image lines."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn_06a = _get_func_src(
            src, "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control"
        )
        assert "watchdog_enabled=False" not in fn_06a, (
            "watchdog control must keep watchdog_enabled=True so only image lines are removed"
        )

        # Verify on a fabricated disk that stripping the image's lines alone clears open_timeout.
        disk = _make_compact_disk(tmp_path)
        plan_before = resolve_boot_plan(disk, tryboot=True)
        assert resolve_open_timeout_s(plan_before) == 135.0

        mutate_boot_config_txt(disk, "boot-b", remove_keys=("kernel_watchdog_timeout",))
        mutate_boot_cmdline(
            disk, "boot-b", "cmdline-b.txt", remove_tokens=("watchdog.open_timeout=120",)
        )
        plan_after = resolve_boot_plan(disk, tryboot=True)
        assert plan_after.kernel_watchdog_timeout_s is None
        assert plan_after.watchdog_open_timeout_s is None
        assert resolve_open_timeout_s(plan_after) is None

    def test_m3_case4_covers_all_guard_write_kill_points(self) -> None:
        """M3: Case 4 covers every write in GUARD_WRITE_KILL_POINTS as well as steps 2-10."""
        from silvasonic.test_utils.station_vm import (
            expected_case4_cut_outcome,
            load_switcher_guard_write_kill_points,
        )

        guard_points = load_switcher_guard_write_kill_points(_REPO_ROOT)
        assert len(guard_points) == 9
        for pt in guard_points:
            exp = expected_case4_cut_outcome(pt)
            if pt.startswith(("guard.commit.", "guard.finalize.")):
                assert exp.expected_boot_slot == "b", pt
            else:
                assert exp.expected_boot_slot == "a", pt

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        raw_commit = _extract_literal(src, "CASE4_GUARD_COMMIT_POINTS")
        raw_rec = _extract_literal(src, "CASE4_GUARD_RECOVERY_POINTS")
        assert isinstance(raw_commit, (tuple, list))
        assert isinstance(raw_rec, (tuple, list))
        covered = [str(p) for p in (*raw_commit, *raw_rec)]
        missing = [p for p in guard_points if p not in covered]
        assert missing == [], f"Case 4 omits GUARD_WRITE_KILL_POINTS: {missing}"

    def test_l1_requires_mounts_for_control_removes_only_that_directive_and_has_positive(
        self, tmp_path: Path
    ) -> None:
        """L1: positive 10b-2 checks caddy stayed down; ctrl 1 removes ONLY RequiresMountsFor=."""
        from silvasonic.test_utils.station_vm import mutate_root_remove_unit_directive

        disk = _make_compact_disk(tmp_path)
        dropin = "/etc/systemd/system/caddy.service.d/silvasonic.conf"
        mutate_root_remove_unit_directive(disk, "root-a", (dropin,), key="RequiresMountsFor")
        after = read_ext4_file(disk, "root-a", dropin).decode("utf-8")
        assert "RequiresMountsFor" not in after
        assert "ExecStart=/usr/bin/caddy run --config /etc/caddy/Caddyfile" in after
        assert "ProtectSystem=strict" in after

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn_10b = _get_func_src(src, "test_case_10b_never_ending_check_no_mount_and_four_controls")
        assert 'removals=[\n            "/etc/systemd/system/caddy.service.d/' not in fn_10b
        assert "mutate_root_remove_unit_directive" in fn_10b
        assert 'obs_doc["caddy"]' in fn_10b

    def test_l2_x_systemd_before_control_is_single_fault_without_ssh_dropin_removal(self) -> None:
        """L2: Case 10 control 3 strips ONLY x-systemd.before= (no ssh drop-in removal)."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn_10b = _get_func_src(src, "test_case_10b_never_ending_check_no_mount_and_four_controls")
        assert "ssh.service.d/10-silvasonic-mounts.conf" not in fn_10b

    def test_l3_missing_backup_evaluator_rejects_unrelated_backup_word(self) -> None:
        """L3: recover_journal='recover.backup_restored ok' must NOT pass missing-backup check."""
        base = {
            "booted_slot": "a",
            "db_user_version": 10,
            "slot_a_schema_head": 9,
            "recover_active_state": "failed",
            "recover_exec_status": 14,
            "db_client_states": dict.fromkeys(DB_CLIENT_UNITS, "inactive"),
            "recorder_active": True,
        }
        weak = {**base, "recover_journal": "recover.backup_restored ok"}
        findings = evaluate_case5_missing_backup_report(weak)
        assert findings, "unrelated 'backup' mention must NOT satisfy recover.backup_invalid check"

        good = {
            **base,
            "recover_journal": json.dumps(
                {
                    "event": "recover.backup_invalid",
                    "level": "error",
                    "resolution": "restore backup or start newer release",
                }
            ),
        }
        assert evaluate_case5_missing_backup_report(good) == []

    def test_l4_f4_journal_parser_refuses_missing_entries_without_inventing_numbers(self) -> None:
        """L4: parse_f4_measurement_from_journal fails loudly on any missing unit timestamp."""
        from silvasonic.test_utils.station_vm import parse_f4_measurement_from_journal

        complete = "\n".join(
            [
                json.dumps({"_SYSTEMD_UNIT": "data.mount", "__MONOTONIC_TIMESTAMP": "62000000"}),
                json.dumps(
                    {"_SYSTEMD_UNIT": "local-fs.target", "__MONOTONIC_TIMESTAMP": "62500000"}
                ),
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "silvasonic-slot-confirm.service",
                        "__MONOTONIC_TIMESTAMP": "63200000",
                    }
                ),
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "silvasonic-slot-confirm.service",
                        "__MONOTONIC_TIMESTAMP": "184500000",
                    }
                ),
            ]
        )
        m = parse_f4_measurement_from_journal(
            complete, slow_data_delay_s=60.0, host_elapsed_s=187.0
        )
        assert m.data_mount_ready_s == pytest.approx(62.0)
        assert m.local_fs_ready_s == pytest.approx(62.5)
        assert m.confirm_start_s == pytest.approx(63.2)
        assert m.fallback_monotonic_s == pytest.approx(184.5)

        # Missing local-fs.target must raise VmError instead of substituting data.mount's time!
        missing_lfs = "\n".join(ln for ln in complete.splitlines() if "local-fs.target" not in ln)
        with pytest.raises(VmError, match=r"local-fs\.target"):
            parse_f4_measurement_from_journal(
                missing_lfs, slow_data_delay_s=60.0, host_elapsed_s=187.0
            )

        # Missing confirm unit must raise VmError instead of substituting host_elapsed_s!
        missing_conf = "\n".join(
            ln for ln in complete.splitlines() if "silvasonic-slot-confirm" not in ln
        )
        with pytest.raises(VmError, match="silvasonic-slot-confirm"):
            parse_f4_measurement_from_journal(
                missing_conf, slow_data_delay_s=60.0, host_elapsed_s=187.0
            )

    def test_l5_kill_hook_execs_real_product_binary_when_unarmed(self) -> None:
        """L5: unarmed retries must exec /usr/local/sbin/silvasonic-slot (real product CLI)."""
        src = render_slot_kill_hook_script()
        assert "os.execv(" in src
        assert "/usr/local/sbin/silvasonic-slot" in src
