"""Red-first unit tests reproducing Live Run 2 (post-a886ac20) failures on real images.

Covers all 10 live-run-2 failures and makespan scheduling:
- 04e/04f/04g/04h/04i: ``DeviceAllow=/dev/ttyS0 rw`` in ``render_vm_serial_output_lines()``
  blocked ``silvasonic-slot-guard.service`` and ``silvasonic-slot-confirm.service`` from opening
  ``/dev/vda1`` (``bootsel``).
- 04a: Step-2-skipped control compared post-Step-4 ``root-b`` against pre-Step-4
  ``manifest.root_sha256`` (Step 4 writes ``/etc/machine-id`` to ``root-b`` r/w).
- 05a/05b/05c: ``build_data_partition_image()`` / checkpoints never seeded the ``station_box``
  offline stand-in models declared in ``/opt/silvasonic/current/manifest.json`` into
  ``/data/silvasonic/models/``.
- 10b Control 3: Removing ``x-systemd.before=local-fs.target`` only from ``/data`` left all
  ``/data``-backed bind mounts ordering ``local-fs.target`` after ``data.mount``.
- Stage budget (R7): LPT collection ordering in ``tests/vm/conftest.py`` starts the longest
  fault cases first across xdist workers so 06a + 06c never serialize on one worker.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from silvasonic.test_utils.station_box.bundle import create_standin_models_cache
from silvasonic.test_utils.station_vm import (
    SlotImageMeta,
    build_data_partition_image,
    ensure_fixed_ssh_host_keys,
    ensure_ssh_keypair,
    render_emergency_observer_unit,
    render_no_data_observer_unit,
    render_vm_serial_output_lines,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FAULTS_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"
_VM_CONFTEST = _REPO_ROOT / "tests" / "vm" / "conftest.py"
_SLOT_REHEARSAL = (
    _REPO_ROOT
    / "packages"
    / "test-utils"
    / "src"
    / "silvasonic"
    / "test_utils"
    / "station_vm"
    / "slot_rehearsal.py"
)
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"


def _get_func_node(path: Path, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found in {path}")


def _str_constants(node: ast.AST) -> set[str]:
    return {
        sub.value
        for sub in ast.walk(node)
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
    }


@pytest.mark.unit
class TestLiveRun2Failures:
    """Reproduces every live-run-2 failure red-first without later edits."""

    def test_live2_04e_to_04i_serial_output_omits_device_allow_on_blockdev_units(self) -> None:
        """04e-04i: default serial lines must omit DeviceAllow= so guard/confirm open /dev/vda1."""
        default_lines = render_vm_serial_output_lines()
        assert "StandardOutput=tty" in default_lines
        assert "TTYPath=/dev/ttyS0" in default_lines
        assert "DeviceAllow=" not in default_lines, (
            "DeviceAllow= under default DevicePolicy=auto blocks /dev/vda1 (bootsel)!"
        )

        closed_policy_lines = render_vm_serial_output_lines(device_allow=True)
        assert "StandardOutput=tty" in closed_policy_lines
        assert "TTYPath=/dev/ttyS0" in closed_policy_lines
        assert "DeviceAllow=/dev/ttyS0 rw" in closed_policy_lines

        assert "DeviceAllow=" not in render_no_data_observer_unit()
        assert "DeviceAllow=" not in render_emergency_observer_unit()

        # _inject_kill_hook_dropins (guard/confirm) must NOT pass device_allow=True.
        fn_hook = _get_func_node(_FAULTS_TEST, "_inject_kill_hook_dropins")
        hook_calls = [
            n
            for n in ast.walk(fn_hook)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "render_vm_serial_output_lines"
        ]
        assert hook_calls
        for call in hook_calls:
            for kw in call.keywords:
                if kw.arg == "device_allow":
                    assert isinstance(kw.value, ast.Constant) and kw.value.value is False

        # 05b (silvasonic-database-migrate.service has DevicePolicy=closed) needs device_allow=True.
        fn_05b = _get_func_node(
            _FAULTS_TEST, "test_case_05b_adr0056_mid_migration_cut_and_controls"
        )
        mig_calls = [
            n
            for n in ast.walk(fn_05b)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "render_vm_serial_output_lines"
        ]
        assert mig_calls
        assert any(
            any(
                kw.arg == "device_allow"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
                for kw in call.keywords
            )
            for call in mig_calls
        ), "05b migrate drop-in needs render_vm_serial_output_lines(device_allow=True)"

    def test_live2_04a_control_compares_root_b_against_pre_cut_hash_not_manifest_hash(self) -> None:
        """04a: post-Step-4 root-b differs from manifest.root_sha256; compare pre vs post cut."""
        fn = _get_func_node(_FAULTS_TEST, "test_case_04a_power_cut_step2_and_control")
        consts = _str_constants(fn)
        assert "checkpoint root-b must match root_sha256 before cut" not in consts
        assert any("boot_sha256" in s for s in consts), "04a control should verify boot_sha256"
        assert any("e2fsck" in s for s in consts), "04a control should verify clean ext4 before cut"

    def test_live2_05abc_standin_models_seeded_into_data_image_and_checkpoints(
        self, tmp_path: Path
    ) -> None:
        """05a/05b/05c: stand-in models from station_box are seeded into data.img & checkpoints."""
        from silvasonic.test_utils.station_vm import standin_models_files

        expected_models, _cache = create_standin_models_cache(tmp_path / "expected-cache")
        seeded = standin_models_files()
        assert len(seeded) == len(expected_models) >= 2
        for entry in expected_models:
            rel = str(entry["path"])
            assert rel in seeded, (rel, list(seeded))
            assert hashlib.sha256(seeded[rel]).hexdigest() == entry["sha256"]

        # Build a real ext4 data.img with models_files and read every seeded model back via debugfs.
        ssh_priv, ssh_pub = ensure_ssh_keypair(tmp_path / "ssh")
        _ = ssh_priv
        host_keys = tmp_path / "host-keys"
        ensure_fixed_ssh_host_keys(host_keys)
        dummy_img = tmp_path / "dummy.img"
        dummy_img.write_bytes(b"\x00" * 4096)
        meta_a = SlotImageMeta(
            boot_img=dummy_img,
            root_img=dummy_img,
            release="0.9.6+test",
            platform="vm-amd64",
            schema_head=7,
            built_at="2026-12-24T00:00:00Z",
            boot_size_bytes=4096,
            boot_sha256="0" * 64,
            root_size_bytes=4096,
            root_sha256="1" * 64,
        )
        data_img = build_data_partition_image(
            tmp_path / "data.img",
            size_mib=16,
            persistence_path=_PERSISTENCE_TSV,
            ssh_login_pub=ssh_pub,
            host_keys_dir=host_keys,
            slot_a_meta=meta_a,
            models_files=seeded,
        )
        for rel, expected_bytes in seeded.items():
            proc = subprocess.run(
                ["debugfs", "-R", f"cat /silvasonic/models/{rel}", str(data_img)],
                capture_output=True,
                check=True,
            )
            assert proc.stdout == expected_bytes, f"model {rel} mismatch in built data.img"

        # Verify prepare_slot_rehearsal wires models_files into build_data_partition_image.
        fn_prep = _get_func_node(_SLOT_REHEARSAL, "prepare_slot_rehearsal")
        data_calls = [
            n
            for n in ast.walk(fn_prep)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "build_data_partition_image"
        ]
        assert data_calls
        assert any(any(kw.arg == "models_files" for kw in call.keywords) for call in data_calls), (
            "prepare_slot_rehearsal must pass models_files=standin_models_files()"
        )

        # Verify _ensure_shared_slot_checkpoint also seeds standin models for existing base disks.
        fn_ckpt = _get_func_node(_VM_CONFTEST, "_ensure_shared_slot_checkpoint")
        ckpt_calls = {
            n.func.id
            for n in ast.walk(fn_ckpt)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "standin_models_files" in ckpt_calls

    def test_live2_10b_ctrl3_removes_x_systemd_before_from_data_and_all_binds(self) -> None:
        """10b Control 3: must strip x-systemd.before=local-fs.target from /data AND all binds."""
        fn = _get_func_node(
            _FAULTS_TEST, "test_case_10b_never_ending_check_no_mount_and_four_controls"
        )
        called_names = {
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "load_persistence_rows" in called_names, (
            "10b Control 3 must strip x-systemd.before=local-fs.target from /data and every "
            "bind mount in persistence.tsv so bind mounts do not transitively hold local-fs.target"
        )

    def test_live2_lpt_collection_order_schedules_longest_fault_cases_first(self) -> None:
        """R7: tests/vm/conftest.py orders fault cases LPT-first so 06a and 06c start at t=0."""
        spec = importlib.util.spec_from_file_location("_vm_conftest_under_test", _VM_CONFTEST)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        hook = getattr(mod, "pytest_collection_modifyitems", None)
        assert callable(hook), "tests/vm/conftest.py missing pytest_collection_modifyitems hook"

        names = [
            "test_case_04a_power_cut_step2_and_control",
            "test_case_04b1_power_cut_step3_boot_writes",
            "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
            "test_case_06b_silent_recorder_and_timer_controls",
            "test_case_06c_real_600s_deadline_timer",
            "test_case_10b_never_ending_check_no_mount_and_four_controls",
        ]
        items = [SimpleNamespace(name=n, path=_FAULTS_TEST) for n in names]
        hook(items)
        ordered = [it.name for it in items]
        top3 = set(ordered[:3])
        assert {
            "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control",
            "test_case_06b_silent_recorder_and_timer_controls",
            "test_case_06c_real_600s_deadline_timer",
        } == top3, ordered
