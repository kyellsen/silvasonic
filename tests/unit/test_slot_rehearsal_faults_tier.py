"""Static contract tests for the AB3c ``vm-slots-faults`` stage (R1, R3, R7, R8, R9).

Verifies without running QEMU that:
- Case 6's test table names the exact count and titles of every row in
  ADR-0044 §5.5's second table, and every mapped test function exists (R3).
- Case 4 covers every write point in ``silvasonic_slot.switcher.ALL_WRITE_KILL_POINTS`` (R1).
- Stage ``vm-slots-faults`` exists in ``scripts/test.py`` with a 30-minute
  wall-clock budget, 12 GiB default memory cap, offline ``--no-sync`` flags,
  parallel worker bounding, and ``cmd_vm()`` ignores ``test_slot_rehearsal_faults.py`` (R7).
- ``justfile`` defines ``test-vm-slots-faults`` (R7).
- Every test in ``tests/vm/test_slot_rehearsal_faults.py`` has an explicit
  ``@pytest.mark.timeout(...)`` and checks R8 (``wait_for_recorder_segment_after_boot``).
- ``docs/development/testing.md`` documents ``just test-vm-slots-faults`` and
  every case (4, 5, 6, 10, 11) (R9).
- ``snapshot_sqlite_files`` has been removed everywhere (R9).
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import (
    load_switcher_guard_write_kill_points,
    load_switcher_write_kill_points,
    parse_adr_0044_section_5_5_fallback_table,
)

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_ADR_0044 = _ROOT / "docs" / "adr" / "0044-rollout-and-updates.md"
_FAULTS_TEST = _ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"
_TESTING_DOC = _ROOT / "docs" / "development" / "testing.md"

if str(_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_ROOT / "scripts"))
import test as test_runner  # noqa: E402


def _extract_dict_or_tuple_literal(source: str, target_name: str) -> object:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == target_name:
                    return ast.literal_eval(node.value)
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == target_name
            and node.value is not None
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{target_name} not found as a top-level literal in {_FAULTS_TEST}")


def _test_functions_in(path: Path) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    }


class TestAb3cStaticContracts:
    """Static verification of AB3c table sync, stage wiring, timeouts, R8, and R9."""

    def test_r3_case6_table_matches_adr_0044_section_5_5_second_table(self) -> None:
        """R3: Case 6 row table matches ADR-0044 §5.5's second table in count and exact names."""
        adr_rows = parse_adr_0044_section_5_5_fallback_table(_ADR_0044)
        assert len(adr_rows) >= 10

        src = _FAULTS_TEST.read_text(encoding="utf-8")
        raw_table = _extract_dict_or_tuple_literal(src, "CASE6_FALLBACK_ROWS")
        assert isinstance(raw_table, (tuple, list))
        entries = [(str(row), str(fn_name)) for row, fn_name in raw_table]

        assert len(entries) == len(adr_rows), (
            f"Case 6 table row count ({len(entries)}) != ADR-0044 §5.5 second table "
            f"({len(adr_rows)})"
        )
        assert [row for row, _ in entries] == list(adr_rows), (
            f"Case 6 table row names differ from ADR-0044 §5.5:\n"
            f"  test: {[row for row, _ in entries]}\n"
            f"  adr:  {list(adr_rows)}"
        )

        test_funcs = _test_functions_in(_FAULTS_TEST)
        for row_name, fn_name in entries:
            assert fn_name in test_funcs, (
                f"Case 6 row {row_name!r} maps to missing test function {fn_name!r}"
            )

    def test_r1_case4_covers_all_switcher_write_kill_points(self) -> None:
        """R1/M3: Case 4 covers every ALL_WRITE_KILL_POINTS and GUARD_WRITE_KILL_POINTS entry."""
        switcher_points = load_switcher_write_kill_points(_ROOT)
        guard_points = load_switcher_guard_write_kill_points(_ROOT)
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        const_names = (
            "CASE4_STEP2_POINTS",
            "CASE4_STEP3_BOOT_POINTS",
            "CASE4_STEP3_ROOT_POINTS",
            "CASE4_STEP4_AND_EARLY_STEP5_POINTS",
            "CASE4_LATE_STEP5_POINTS",
            "CASE4_STEPS_6_7_POINTS",
            "CASE4_STEPS_8_9_POINTS",
            "CASE4_STEP10_POINTS",
            "CASE4_GUARD_COMMIT_POINTS",
            "CASE4_GUARD_RECOVERY_POINTS",
        )
        covered: list[str] = []
        for const_name in const_names:
            raw_list = _extract_dict_or_tuple_literal(src, const_name)
            assert isinstance(raw_list, (tuple, list))
            assert len(raw_list) <= 5, f"H1: Case 4 group too large ({len(raw_list)} > 5)"
            covered.extend(str(p) for p in raw_list)

        # Review 3 L2: every CASE4_*_POINTS constant must be iterated in a for-loop in a 04* test.
        tree = ast.parse(src)
        iterated: set[str] = set()
        for fn in tree.body:
            if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_case_04"):
                for node in ast.walk(fn):
                    if isinstance(node, ast.For):
                        for sub in ast.walk(node.iter):
                            if isinstance(sub, ast.Name) and sub.id in const_names:
                                iterated.add(sub.id)
        assert iterated == set(const_names), (
            f"L2: Case 4 constants never iterated in test_case_04*: "
            f"{sorted(set(const_names) - iterated)}"
        )

        missing_sw = [p for p in switcher_points if p not in covered]
        assert missing_sw == [], f"Case 4 omits switcher write kill points: {missing_sw}"
        missing_gd = [p for p in guard_points if p not in covered]
        assert missing_gd == [], f"Case 4 omits guard write kill points: {missing_gd}"
        assert "step7.trial_boot_before_guard" in covered

    def test_r7_r8_vm_slots_faults_stage_recipe_timeouts_and_recording_proof(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """R7/R8: vm-slots-faults stage, 30-min budget, memory cap, timeouts, and R8 checks."""
        assert "vm-slots-faults" in test_runner.SUITES

        cmd_faults = test_runner.cmd_vm_slots_faults()
        assert "--offline" in cmd_faults and "--no-sync" in cmd_faults
        assert "tests/vm/test_slot_rehearsal_faults.py" in cmd_faults

        # Plain `just test-vm` must ignore the slot-faults suite just like test_slot_rehearsal.py.
        cmd_plain_vm = test_runner.cmd_vm()
        assert "--ignore=tests/vm/test_slot_rehearsal_faults.py" in cmd_plain_vm

        justfile = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "test-vm-slots-faults:" in justfile
        assert "scripts/test.py vm-slots-faults" in justfile

        # Budget enforcement: 1800 s (30 min) default, overridable via env var.
        captured: list[dict[str, object]] = []

        def _fake_run_capped(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            captured.append(dict(kwargs))
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(test_runner, "run_capped", _fake_run_capped)
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.delenv("SILVASONIC_TEST_MEMORY_MAX", raising=False)
        monkeypatch.delenv("SILVASONIC_VM_SLOT_FAULTS_MAX_TOTAL_S", raising=False)

        ticks_over = iter([100.0, 1901.0])
        monkeypatch.setattr(test_runner.time, "monotonic", lambda: next(ticks_over))
        assert test_runner.run_vm_slots_faults() != 0
        assert captured[-1].get("memory_limit") == test_runner.VM_SLOTS_DEFAULT_MEMORY_MAX

        ticks_ok = iter([100.0, 1200.0])
        monkeypatch.setattr(test_runner.time, "monotonic", lambda: next(ticks_ok))
        assert test_runner.run_vm_slots_faults() == 0

        # Every test in test_slot_rehearsal_faults.py has an explicit timeout and R8 proof.
        test_funcs = _test_functions_in(_FAULTS_TEST)
        assert len(test_funcs) >= 8
        for name, fn in sorted(test_funcs.items()):
            decs = [ast.unparse(d) for d in fn.decorator_list]
            assert any("timeout(" in d for d in decs), f"{name} missing @pytest.mark.timeout(...)"
            called = {
                node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                for node in ast.walk(fn)
                if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))
            }
            assert "wait_for_recorder_segment_after_boot" in called, (
                f"{name} missing R8 wait_for_recorder_segment_after_boot proof"
            )

    def test_r9_testing_doc_and_snapshot_sqlite_files_removed(self) -> None:
        """R9: testing.md documents vm-slots-faults and snapshot_sqlite_files is gone."""
        doc = _TESTING_DOC.read_text(encoding="utf-8")
        assert "just test-vm-slots-faults" in doc
        assert "test_slot_rehearsal_faults.py" in doc
        for case_label in ("Case 4", "Case 5", "Case 6", "Case 10", "Case 11"):
            assert case_label in doc, f"docs/development/testing.md missing {case_label}"

        import silvasonic.test_utils.station_vm as svm
        import silvasonic.test_utils.station_vm.slot_rehearsal as sr

        assert not hasattr(sr, "snapshot_sqlite_files")
        assert not hasattr(svm, "snapshot_sqlite_files")
        assert "snapshot_sqlite_files" not in sr.__all__
        assert "snapshot_sqlite_files" not in svm.__all__
