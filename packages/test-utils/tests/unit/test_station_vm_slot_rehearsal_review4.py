"""Red-first unit tests reproducing Review 1 (post-348fcc32) findings M1, L2-L5, L8, L9."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import (
    RecorderSegmentJournalEntry,
    evaluate_case5_in_every_case,
    render_slow_data_check_unit,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FAULTS_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"


def _get_func_node(source: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found in {_FAULTS_TEST}")


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            if isinstance(sub.func, ast.Name):
                names.add(sub.func.id)
            elif isinstance(sub.func, ast.Attribute):
                names.add(sub.func.attr)
    return names


def _str_constants(node: ast.AST) -> set[str]:
    return {
        sub.value
        for sub in ast.walk(node)
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
    }


@pytest.mark.unit
class TestPost348fcc32ReviewFindings:
    """Reproduces M1, L2, L3, L4, L5, L8, and L9 red-first without later edits."""

    def test_m1_case5_rejects_silent_trial_with_no_trial_run_id(self) -> None:
        """M1: a trial where Recorder never ran/promoted must fail Case 5 'in every case'."""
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
            started_at="2026-12-24T09:00:30Z",
            started_at_unix_s=1030.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-00-30Z_10s_bbbb2222_00000000.flac",
        )
        e_post_short = RecorderSegmentJournalEntry(
            run_id="cccc3333",
            sequence=0,
            started_at="2026-12-24T09:00:45Z",
            started_at_unix_s=1045.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-00-45Z_10s_cccc3333_00000000.flac",
        )
        e_post_long = RecorderSegmentJournalEntry(
            run_id="dddd4444",
            sequence=0,
            started_at="2026-12-24T09:04:00Z",
            started_at_unix_s=1240.0,
            frames=3840000,
            sample_rate_hz=384000,
            raw_name="2026-12-24T09-04-00Z_10s_dddd4444_00000000.flac",
        )
        raw_dir = "/var/lib/silvasonic/recorder/m/data/raw/2026-12-24"
        pre_files = {f"{raw_dir}/{e_pre.raw_name}"}

        # Short silent trial (35 s gap <= 60 s, but NO trial run_id) MUST still fail!
        short_findings = evaluate_case5_in_every_case(
            pre_files=pre_files,
            post_files={f"{raw_dir}/{e_pre.raw_name}", f"{raw_dir}/{e_post_short.raw_name}"},
            pre_entries=(e_pre,),
            post_entries=(e_pre, e_post_short),
            max_reboot_gap_s=60.0,
            require_trial_run=True,
            station_id_before="st-1",
            station_id_after="st-1",
            trial_station_id="st-1",
            login_ok_before=True,
            login_ok_after=True,
            trial_login_ok=True,
            slot_a_models_ok=True,
            slot_b_models_ok=True,
        )
        assert short_findings, "short silent trial without trial run_id must fail"

        # Long silent trial (230 s gap, no trial run_id) MUST fail!
        long_findings = evaluate_case5_in_every_case(
            pre_files=pre_files,
            post_files={f"{raw_dir}/{e_pre.raw_name}", f"{raw_dir}/{e_post_long.raw_name}"},
            pre_entries=(e_pre,),
            post_entries=(e_pre, e_post_long),
            max_reboot_gap_s=60.0,
            require_trial_run=True,
            station_id_before="st-1",
            station_id_after="st-1",
            trial_station_id="st-1",
            login_ok_before=True,
            login_ok_after=True,
            trial_login_ok=True,
            slot_a_models_ok=True,
            slot_b_models_ok=True,
        )
        assert long_findings, "long silent trial without trial run_id must fail"

        # Healthy 3-run trial (pre -> trial -> post, each reboot gap <= 60 s) MUST pass!
        ok_findings = evaluate_case5_in_every_case(
            pre_files=pre_files,
            post_files={
                f"{raw_dir}/{e_pre.raw_name}",
                f"{raw_dir}/{e_trial.raw_name}",
                f"{raw_dir}/{e_post_short.raw_name}",
            },
            pre_entries=(e_pre,),
            post_entries=(e_pre, e_trial, e_post_short),
            max_reboot_gap_s=60.0,
            require_trial_run=True,
            station_id_before="st-1",
            station_id_after="st-1",
            trial_station_id="st-1",
            login_ok_before=True,
            login_ok_after=True,
            trial_login_ok=True,
            slot_a_models_ok=True,
            slot_b_models_ok=True,
        )
        assert ok_findings == [], ok_findings

        # Case 5a and 5c must enforce require_trial_run=True and never pass elapsed_s+45 allowance.
        # Case 5b cuts mid-migration (~3 s into boot, before a 10 s segment can rotate), so
        # require_trial_run=False is expected there, still with a strict reboot-only cap <= 60 s.
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        for fn_name, expect_trial in (
            ("test_case_05a_adr0056_target_and_failed_migration", True),
            ("test_case_05b_adr0056_mid_migration_cut_and_controls", False),
            ("test_case_05c_adr0056_missing_backup_and_acceptance_controls", True),
        ):
            fn = _get_func_node(src, fn_name)
            eval_calls = [
                n
                for n in ast.walk(fn)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "evaluate_case5_in_every_case"
            ]
            assert eval_calls, f"{fn_name} must call evaluate_case5_in_every_case"
            for call in eval_calls:
                kw_map = {kw.arg: kw.value for kw in call.keywords}
                if expect_trial:
                    assert "require_trial_run" in kw_map, (
                        f"{fn_name} missing require_trial_run=True"
                    )
                    req_val = kw_map["require_trial_run"]
                    assert isinstance(req_val, ast.Constant) and req_val.value is True
                gap_val = kw_map["max_reboot_gap_s"]
                assert isinstance(gap_val, ast.Constant) and isinstance(
                    gap_val.value, (int, float)
                ), f"{fn_name} max_reboot_gap_s must be a constant reboot cap, not elapsed_s+45"
                assert float(gap_val.value) <= 60.0, (
                    f"{fn_name} max_reboot_gap_s too generous: {gap_val.value}"
                )

    def test_l2_watchdog_control_waits_strictly_past_row7_upper_bound(self) -> None:
        """L2: watchdog-lines control must survive past row 7's 95 s upper bound + margin."""
        from silvasonic.test_utils.station_vm import evaluate_case6_watchdog_control

        assert evaluate_case6_watchdog_control(row7_max_s=95.0, control_survived_s=110.0) == []
        assert evaluate_case6_watchdog_control(row7_max_s=95.0, control_survived_s=75.0)

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(
            src, "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control"
        )
        assert "evaluate_case6_watchdog_control" in _called_names(fn)

    def test_l3_slow_data_check_does_not_modify_data_mount_requires(self) -> None:
        """L3: slow data check uses WantedBy=sysinit.target, never data.mount.requires/."""
        unit_text = render_slow_data_check_unit(65)
        assert "RequiredBy=data.mount" not in unit_text
        assert "WantedBy=sysinit.target" in unit_text
        assert "Before=systemd-fsck@dev-disk-by\\x2dpartlabel-data.service data.mount" in unit_text

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "_inject_slow_data_check")
        consts = _str_constants(fn)
        assert not any("data.mount.requires" in s for s in consts), consts
        assert any("sysinit.target.wants" in s for s in consts), consts

    def test_l4_case5_missing_backup_has_journal_removed_control(self) -> None:
        """L4: Case 5c runs a journal-removed control on the missing-backup disk (exit 10 != 14)."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "test_case_05c_adr0056_missing_backup_and_acceptance_controls")
        consts = _str_constants(fn)
        assert any("missing-backup-ctrl-nojrn" in s for s in consts), (
            "missing journal-removed control on missing-backup disk"
        )

    def test_l5_case10a_reads_data_mount_ready_time_from_journal_not_systemctl(self) -> None:
        """L5: Case 10a reads data.mount's ready monotonic timestamp from journald, not show."""
        from silvasonic.test_utils.station_vm import parse_journal_unit_last_monotonic_s

        journal = "\n".join(
            [
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "init.scope",
                        "UNIT": "data.mount",
                        "__MONOTONIC_TIMESTAMP": "2000000",
                    }
                ),
                json.dumps(
                    {
                        "_SYSTEMD_UNIT": "init.scope",
                        "UNIT": "data.mount",
                        "__MONOTONIC_TIMESTAMP": "62500000",
                    }
                ),
            ]
        )
        assert parse_journal_unit_last_monotonic_s(journal, "data.mount") == pytest.approx(62.5)
        assert parse_journal_unit_last_monotonic_s(journal, "missing.mount") is None

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "test_case_10a_late_mount_fstab_order_and_f4_measurement")
        assert "ActiveEnterTimestampMonotonic" not in _str_constants(fn)
        assert "parse_journal_unit_last_monotonic_s" in _called_names(fn)

    def test_l8_case5a1_never_reaches_target_ends_by_deadline_not_check2_fail(self) -> None:
        """L8: 5a-1 hangs before silvasonic.target and ends via scaled deadline, not /bin/false."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "test_case_05a_adr0056_target_and_failed_migration")
        assert "_scale_deadline_and_confirm" in _called_names(fn)
        consts = _str_constants(fn)
        assert any("99-hang.conf" in s for s in consts), (
            "5a-1 should hang migrate before silvasonic.target so deadline ends trial"
        )
        assert "deadline_timeout" in consts, "5a-1 should assert deadline_timeout in update log"

    def test_l9_case4_04g_04h_04i_never_run_host_inject_on_data_partition(self) -> None:
        """L9: 04g/04h/04i arm/disarm on read-only root so guest replays its own data journal."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        for fn_name in (
            "test_case_04g_power_cut_step10_writes",
            "test_case_04h_power_cut_guard_commit_writes",
            "test_case_04i_power_cut_guard_recovery_and_install_log_writes",
        ):
            fn = _get_func_node(src, fn_name)
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "inject_root_files"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                ):
                    assert node.args[1].value != "data", (
                        f"{fn_name} L{node.lineno} calls inject_root_files on 'data', "
                        "preventing guest-side ext4 journal replay"
                    )
