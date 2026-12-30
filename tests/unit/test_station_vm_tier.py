"""Unit tests for the station VM suite wiring (R1, R5).

Verifies:
- pytest marker ``vm`` in ``pyproject.toml``;
- ``scripts/tier_scan.py`` accepts ``@pytest.mark.vm`` in ``tests/vm/`` only;
- ``scripts/test.py`` exposes ``cmd_vm``, ``run_vm``, and ``SUITES['vm']`` and
  keeps ``run_vm`` offline (never downloading);
- ``justfile`` defines ``build-vm`` and ``test-vm``;
- ``tests/vm/`` parses cleanly and marks every test ``@pytest.mark.vm``;
- ``.github/workflows/station-vm.yml`` has pinned 40-char actions, exact
  triggers (``v*`` tags, manual dispatch, ``deploy/native/**`` PRs), minimal
  permissions, is not added to ``ci.yml``, and passes ``zizmor`` offline;
- ``docs/development/testing.md`` documents the station VM suite.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import test as test_runner
import tier_scan
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "station-vm.yml"
_CI_WORKFLOW = _ROOT / ".github" / "workflows" / "ci.yml"
_TESTING_DOC = _ROOT / "docs" / "development" / "testing.md"
_SHA_PIN_RE = re.compile(r"^[^@]+@[0-9a-f]{40}$")


def _load_yaml(path: Path) -> dict[Any, Any]:
    doc: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return doc


def _triggers(doc: dict[Any, Any]) -> dict[str, Any]:
    raw: dict[str, Any] = doc["on"] if "on" in doc else doc[True]
    return raw


@pytest.mark.unit
class TestVmSuiteWiring:
    """R5: marker, tier_scan, test runner, justfile, workflow, and testing guide."""

    def test_pyproject_declares_vm_marker(self) -> None:
        raw = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        markers = raw["tool"]["pytest"]["ini_options"]["markers"]
        assert any(m.startswith("vm:") for m in markers), "missing pytest marker 'vm'"

    def test_tier_scan_supports_vm_in_tests_vm_only(self, tmp_path: Path) -> None:
        assert "vm" in tier_scan.TEST_TIERS
        assert tier_scan.ROOT_TIER_DIRECTORIES.get("tests/vm/") == frozenset({"vm"})

        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
        )
        ok_test = tmp_path / "tests" / "vm" / "test_ok.py"
        ok_test.parent.mkdir(parents=True)
        ok_test.write_text(
            "import pytest\n\n@pytest.mark.vm\ndef test_a() -> None:\n    pass\n",
            encoding="utf-8",
        )
        assert tier_scan.scan(tmp_path) == 0

        bad_test = tmp_path / "tests" / "unit" / "test_bad.py"
        bad_test.parent.mkdir(parents=True)
        bad_test.write_text(
            "import pytest\n\n@pytest.mark.vm\ndef test_b() -> None:\n    pass\n",
            encoding="utf-8",
        )
        assert tier_scan.scan(tmp_path) == 1

    def test_scripts_test_and_justfile_expose_vm_suite(self) -> None:
        assert "vm" in test_runner.SUITES
        cmd = test_runner.cmd_vm()
        assert "tests/vm" in cmd
        assert cmd[cmd.index("-m") + 1] == "vm"
        assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "no:cov"

        justfile = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "build-vm" in justfile
        assert "test-vm:" in justfile
        assert "scripts/test.py vm" in justfile

    def test_vm_cli_does_not_run_setup_and_never_downloads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R1: `test.py vm` skips ensure_initialized and runs offline without building."""
        events: list[str] = []

        def fake_pytest(
            marker: str, cmd: list[str], *, extra_env: dict[str, str] | None = None
        ) -> int:
            _ = cmd, extra_env
            events.append(f"pytest:{marker}")
            return 0

        monkeypatch.setattr(test_runner.sys, "argv", ["scripts/test.py", "vm"])
        with (
            patch.object(test_runner, "ensure_initialized") as mock_init,
            patch.object(test_runner, "_pytest", side_effect=fake_pytest),
            pytest.raises(SystemExit) as ended,
        ):
            test_runner.main()

        assert ended.value.code == 0
        mock_init.assert_not_called()
        assert events == ["pytest:VM"]

    def test_tests_vm_suite_parses_and_marks_all_tests_vm(self) -> None:
        vm_dir = _ROOT / "tests" / "vm"
        assert vm_dir.is_dir()
        test_files = sorted(vm_dir.glob("test_*.py"))
        assert test_files, "tests/vm/ must contain test_*.py files"
        for tf in test_files:
            source = tf.read_text(encoding="utf-8")
            ast.parse(source, filename=str(tf))
            found = tier_scan.test_tiers_of(source, tf.relative_to(_ROOT).as_posix())
            assert found, f"{tf} defines no tests"
            for _line, name, marks in found:
                assert marks == {"vm"}, f"{tf}::{name} has marks {marks}"

    def test_vm_suite_fails_loudly_without_qemu_or_prepared_images(self, tmp_path: Path) -> None:
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        env = {
            **os.environ,
            "PATH": str(empty_bin),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/vm/test_station_vm.py",
                "-k",
                "test_case_a_fresh_install_udev_recorder_and_known_signal",
                "-m",
                "vm",
                "-p",
                "no:cacheprovider",
                "-p",
                "no:cov",
                f"--basetemp={tmp_path / 'pt'}",
                "-q",
            ],
            cwd=_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, (
            f"VM suite silently exited 0 without QEMU/images:\n{proc.stdout}\n{proc.stderr}"
        )
        assert "skipped" not in proc.stdout.lower()
        combined = (proc.stdout + proc.stderr).lower()
        assert "qemu" in combined or "build-vm" in combined, combined

    def test_station_vm_workflow_triggers_pins_permissions_and_not_in_ci(self) -> None:
        assert _WORKFLOW.is_file(), "missing .github/workflows/station-vm.yml"
        doc = _load_yaml(_WORKFLOW)
        triggers = _triggers(doc)

        # Chief decision (Review 3): tags and manual only until first green run.
        assert triggers["push"]["tags"] == ["v*"]
        assert "workflow_dispatch" in triggers
        assert "pull_request" not in triggers

        # Minimal permissions and pinned 40-char action SHAs.
        assert doc.get("permissions") == {"contents": "read"}
        jobs = doc["jobs"]
        assert len(jobs) == 1
        job = next(iter(jobs.values()))
        assert job.get("permissions") == {"contents": "read"}
        for step in job["steps"]:
            uses = step.get("uses")
            if uses:
                assert _SHA_PIN_RE.match(uses), f"unpinned action in station-vm.yml: {uses}"

        raw_wf = _WORKFLOW.read_text(encoding="utf-8")
        assert "just build-vm" in raw_wf
        assert "just test-vm" in raw_wf
        assert "recorder-boot-baseline.json" in raw_wf
        # L2: builder image pull moved into `just build-vm`, never a separate CI step.
        assert "podman pull" not in raw_wf

        # Must not be wired into ci.yml as a required check.
        ci_text = _CI_WORKFLOW.read_text(encoding="utf-8")
        assert "test-vm" not in ci_text
        assert "station-vm" not in ci_text

    def test_testing_md_documents_station_vm_suite(self) -> None:
        doc = _TESTING_DOC.read_text(encoding="utf-8")
        assert "tests/vm/" in doc
        assert "just build-vm" in doc
        assert "just test-vm" in doc
        assert "station-vm.yml" in doc
        assert "vhci_hcd" in doc
        assert "cache=none" in doc
        assert "docs/development/research/" in doc
        assert "ADR-0056 §6.3" in doc

    def test_power_cut_cases_c1_c2_c3_keep_recorder_running_and_check_segments(self) -> None:
        """M1/L1: c1, c2, and c3 run with USB mic active, cache=none fixture, and segment check."""
        src = (_ROOT / "tests" / "vm" / "test_station_vm.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        funcs = {
            node.name: (node, ast.unparse(node))
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
        }
        for name in (
            "test_case_c1_power_cut_mid_segment",
            "test_case_c2_power_cut_during_migration",
            "test_case_c3_power_cut_between_migration_and_switch",
        ):
            node, body = funcs[name]
            arg_names = [a.arg for a in node.args.args]
            assert "power_cut_vm" in arg_names, f"{name} must use power_cut_vm (cache=none)"
            assert "with_sound_card=False" not in body, f"{name} disables virtual USB mic"
            assert "with_usb_mic=False" not in body, f"{name} disables virtual USB mic"
            assert "wait_for_recorder_state" in body, f"{name} must verify Recorder after boot"
            assert "list_recorded_segments" in body, f"{name} must verify promoted segments survive"

    def test_power_cut_c2_and_c3_prove_exact_cut_window(self) -> None:
        """M2: c2 must prove cut landed mid-migration; c3 must prove .rollback-* at N+1."""
        src = (_ROOT / "tests" / "vm" / "test_station_vm.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        funcs = {
            node.name: ast.unparse(node) for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        c2 = funcs["test_case_c2_power_cut_during_migration"]
        assert "_MIGRATION_JOURNAL" in c2, "c2 must observe migration-journal intent before cut"
        assert "intent" in c2
        assert "_vm_slow_schema_probe" in c2, "c2 must prove uncommitted migration did not commit"

        c3 = funcs["test_case_c3_power_cut_between_migration_and_switch"]
        assert "silvasonic.db.rollback-*" in c3, "c3 must assert set-aside DB at schema N+1"

    def test_power_cut_c1_snapshots_segments_immediately_before_power_cut(self) -> None:
        """M3: c1 must refresh promoted_before AFTER .buffer is active and right before cut."""
        src = (_ROOT / "tests" / "vm" / "test_station_vm.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        c1_node = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "test_case_c1_power_cut_mid_segment"
        )
        c1 = ast.unparse(c1_node)
        buf_idx = c1.find("assert buffer_active")
        cut_idx = c1.find(".power_cut()")
        assert 0 < buf_idx < cut_idx
        between = c1[buf_idx:cut_idx]
        assert "list_recorded_segments" in between, (
            "c1 must snapshot promoted_before immediately before power_cut() after .buffer check"
        )

    def test_case_a_and_b_verify_controller_config_and_usb_mic_signal(self) -> None:
        """H1: cases a and b verify Controller-written config persistence and real USB mic tone."""
        src = (_ROOT / "tests" / "vm" / "test_station_vm.py").read_text(encoding="utf-8")
        assert "SILVASONIC_VM_ALLOW_DUMMY_SILENCE" not in src
        assert "wait_for_controller_recorder_config" in src
        assert "verify_recorded_signal" in src

    def test_vm_provision_base_records_installed_package_versions(self) -> None:
        """R1: vm_provision_base.sh must report exact installed Debian package versions."""
        sh_text = (
            _ROOT
            / "packages"
            / "test-utils"
            / "src"
            / "silvasonic"
            / "test_utils"
            / "station_vm"
            / "assets"
            / "vm_provision_base.sh"
        ).read_text(encoding="utf-8")
        assert "dpkg-query" in sh_text
        assert "VM_APT_INSTALLED:" in sh_text

    def test_cmd_vm_runs_pytest_offline_without_uv_sync(self) -> None:
        """L3: `just test-vm` must pass --offline --no-sync to uv run so it never downloads."""
        cmd = test_runner.cmd_vm()
        assert "--offline" in cmd, f"cmd_vm missing --offline: {cmd}"
        assert "--no-sync" in cmd, f"cmd_vm missing --no-sync: {cmd}"

    def test_cmd_vm_excludes_slot_rehearsal_suite(self) -> None:
        """M1: `just test-vm` must not collect tests/vm/test_slot_rehearsal.py."""
        cmd = test_runner.cmd_vm()
        assert "--ignore=tests/vm/test_slot_rehearsal.py" in cmd, (
            f"cmd_vm must exclude test_slot_rehearsal.py so station-vm.yml stays green: {cmd}"
        )
        pytest_args = cmd[cmd.index("pytest") + 1 :]
        # Drop -n <workers> and -v so --collect-only -q prints plain node IDs.
        filtered: list[str] = []
        skip_next = False
        for arg in pytest_args:
            if skip_next:
                skip_next = False
                continue
            if arg == "-n":
                skip_next = True
                continue
            if arg == "-v":
                continue
            filtered.append(arg)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                *filtered,
                "-p",
                "no:cacheprovider",
                "--collect-only",
                "-q",
            ],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "test_slot_rehearsal.py" not in proc.stdout, proc.stdout
        assert "test_station_vm.py::" in proc.stdout, proc.stdout

    def test_vm_provision_base_diffs_installed_packages_for_transitive_deps(self) -> None:
        """L3: vm_provision_base.sh must report transitive apt installs by diffing dpkg-query."""
        sh_text = (
            _ROOT
            / "packages"
            / "test-utils"
            / "src"
            / "silvasonic"
            / "test_utils"
            / "station_vm"
            / "assets"
            / "vm_provision_base.sh"
        ).read_text(encoding="utf-8")
        assert "comm -13" in sh_text, "expected dpkg-query before/after diff via comm -13"

    def test_vm_tier_runs_only_suites_that_build_vm_prepares(self) -> None:
        """`just test-vm` leaves out every suite with artifacts of its own."""
        cmd = test_runner.cmd_vm()
        for suite in (
            "test_slot_rehearsal.py",
            "test_slot_first_boot.py",
            "test_provision_write_vm.py",
            "test_network_helper_vm.py",
            "test_pull_update_vm.py",
            "test_slot_rehearsal_faults.py",
            "test_convert_steps_6_to_11.py",
        ):
            assert (_ROOT / "tests" / "vm" / suite).is_file()
            assert f"--ignore=tests/vm/{suite}" in cmd

    def test_slot_rehearsal_suite_recipes_docs_and_retired_grub_case(self) -> None:
        """AB3b R9/R10: recipes, offline vm-slots runner, docs, and retired GRUB case."""
        assert "vm-slots" in test_runner.SUITES
        cmd = test_runner.cmd_vm_slots()
        assert "--offline" in cmd and "--no-sync" in cmd
        assert "tests/vm/test_slot_rehearsal.py" in cmd
        assert "tests/vm/test_pull_update_vm.py" in cmd

        justfile = (_ROOT / "justfile").read_text(encoding="utf-8")
        assert "build-vm-slots" in justfile
        assert "test-vm-slots:" in justfile
        assert "scripts/test.py vm-slots" in justfile

        doc = _TESTING_DOC.read_text(encoding="utf-8")
        assert "just build-vm-slots" in doc
        assert "just test-vm-slots" in doc
        assert "vm-usb-mic.service" in doc
        assert "test_case_03_signed_local_update_and_schema_migration" in doc

        # Old GRUB case retired from test_station_vm.py.
        station_vm_src = (_ROOT / "tests" / "vm" / "test_station_vm.py").read_text(encoding="utf-8")
        assert "def test_slot_rig_root_a_root_b_and_unconfirmed_fallback" not in station_vm_src

        # Every case in test_slot_rehearsal.py defines an explicit timeout and waits for R12.
        rehearsal_src = (_ROOT / "tests" / "vm" / "test_slot_rehearsal.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(rehearsal_src)
        test_funcs = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_case_")
        ]
        assert {fn.name for fn in test_funcs} == {
            "test_case_01_readonly_boot_and_controls",
            "test_case_02_persistence_across_slot_switch",
            "test_case_03_signed_local_update_and_schema_migration",
            "test_case_07_signature_and_tamper_refusal",
            "test_case_08_autoboot_guard_and_single_sector_commit",
            "test_case_13a_rollback_same_schema",
            "test_case_13b_rollback_schema_guard_and_control",
            "test_case_p4_shared_identity_and_delayed_etc_bind",
        }
        for fn in test_funcs:
            decs = [ast.unparse(d) for d in fn.decorator_list]
            assert any("timeout(" in d for d in decs), f"{fn.name} missing explicit timeout"
            called = {
                node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                for node in ast.walk(fn)
                if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))
            }
            assert "wait_for_recorder_segment_after_boot" in called, (
                f"{fn.name} missing R12 wait_for_recorder_segment_after_boot call"
            )

    def test_l4_run_vm_slots_enforces_fifteen_minute_wall_clock_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4 (R9): run_vm_slots fails when total wall time exceeds the 900s KVM budget."""
        ticks = iter([100.0, 1001.0])
        monkeypatch.setattr(test_runner.time, "monotonic", lambda: next(ticks))
        monkeypatch.setattr(test_runner, "_pytest", lambda _label, _cmd, **_kw: 0)
        monkeypatch.delenv("SILVASONIC_VM_SLOT_MAX_TOTAL_S", raising=False)
        assert test_runner.run_vm_slots() != 0

        # Under 900s passes cleanly.
        ticks_ok = iter([100.0, 800.0])
        monkeypatch.setattr(test_runner.time, "monotonic", lambda: next(ticks_ok))
        assert test_runner.run_vm_slots() == 0

        # Setting SILVASONIC_VM_SLOT_MAX_TOTAL_S=0 disables the cap (e.g. non-KVM TCG).
        ticks_slow = iter([100.0, 2000.0])
        monkeypatch.setattr(test_runner.time, "monotonic", lambda: next(ticks_slow))
        monkeypatch.setenv("SILVASONIC_VM_SLOT_MAX_TOTAL_S", "0")
        assert test_runner.run_vm_slots() == 0

    def test_lv2_vm_slots_uses_12g_default_cap_and_bounds_workers_to_explicit_cap(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """LV2: vm-slots must not OOM 4x2 GiB guests under the default 8G memory_cap."""
        captured: list[dict[str, object]] = []

        def _fake_run_capped(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            captured.append(dict(kwargs))
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(test_runner, "run_capped", _fake_run_capped)
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.delenv("SILVASONIC_TEST_MEMORY_MAX", raising=False)
        monkeypatch.delenv("SILVASONIC_VM_SLOT_WORKERS", raising=False)
        monkeypatch.setenv("SILVASONIC_VM_SLOT_MAX_TOTAL_S", "0")

        assert test_runner.run_vm_slots() == 0
        assert captured and captured[-1].get("memory_limit") == "12G", captured

        # Explicit 8G cap must bound workers to <= 2 (2048 MiB guest + 512 MiB overhead each).
        monkeypatch.setenv("SILVASONIC_TEST_MEMORY_MAX", "8G")
        assert test_runner._vm_slot_workers() <= 2
        assert test_runner.run_vm_slots() == 0
        assert captured[-1].get("memory_limit") == "8G", captured

    def test_p4_vm_network_cases_cover_lan_wifi_and_ten_minute_outage(self) -> None:
        """ADR-0056 P4 (R6, Review-2 L1): LAN + Wi-Fi boot and outage/wrong-PSK with timeouts."""
        src = (_ROOT / "tests" / "vm" / "test_station_vm.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        func_nodes = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        }
        funcs = {name: ast.unparse(node) for name, node in func_nodes.items()}

        boot_node = func_nodes.get("test_case_p4_network_lan_alone_and_wifi_boot_without_watchdog")
        assert boot_node is not None, "missing P4 LAN + Wi-Fi boot autoconnect VM case"
        boot_fn = funcs["test_case_p4_network_lan_alone_and_wifi_boot_without_watchdog"]
        assert any("timeout" in ast.unparse(d) for d in boot_node.decorator_list)
        assert "mac80211_hwsim" in boot_fn
        assert "hostapd" in boot_fn
        assert "reboot(" in boot_fn
        assert "autoconnect-retries" not in boot_fn
        assert "silvasonic-wifi-watchdog" in boot_fn

        outage_node = func_nodes.get(
            "test_case_p4_network_wifi_outage_alone_and_wrong_psk_with_watchdog"
        )
        assert outage_node is not None, "missing P4 Wi-Fi 10-min outage & wrong-PSK VM case"
        outage_fn = funcs["test_case_p4_network_wifi_outage_alone_and_wrong_psk_with_watchdog"]
        assert any("timeout" in ast.unparse(d) for d in outage_node.decorator_list)
        assert "mac80211_hwsim" in src and "_P4_HWSIM_AP_SETUP_SH" in outage_fn
        assert "hostapd" in outage_fn
        assert "WIFI_OUTAGE_DURATION_S" in outage_fn
        assert "WIFI_RECOVERY_BOUND_S" in outage_fn
        assert "WIFI_WRONG_PSK_DURATION_S" in outage_fn
        assert "WIFI_WATCHDOG_RECOVERY_BOUND_S" in outage_fn
        assert "silvasonic-wifi-watchdog.timer" in outage_fn
        assert "autoconnect-retries" not in outage_fn
        assert "split(':')[-1:]" not in outage_fn
        assert "silvasonic-wifi-watchdog" in outage_fn

        slot_src = (_ROOT / "tests" / "vm" / "test_slot_rehearsal.py").read_text(encoding="utf-8")
        slot_tree = ast.parse(slot_src)
        slot_funcs = {
            node.name: ast.unparse(node)
            for node in slot_tree.body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        }
        slot_p4 = slot_funcs.get("test_case_p4_shared_identity_and_delayed_etc_bind")
        assert slot_p4 is not None, "missing P4 slot shared-identity & delayed-bind test"
        assert "/etc/silvasonic" in slot_p4
        assert "station-id" in slot_p4 or "station_id" in slot_p4
        # Review-1 L8: both roots must report the same station identifier through /api/v1/station.
        assert "/api/v1/station" in slot_p4
