"""Red-first unit tests reproducing Review 2 findings (M1, L1-L3, L5-L8) for ab3c."""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from silvasonic.test_utils.station_vm import (
    BootPlan,
    GuestExitRecord,
    PreparedSlotRehearsal,
    SlotImageMeta,
    render_slot_kill_hook_script,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FAULTS_TEST = _REPO_ROOT / "tests" / "vm" / "test_slot_rehearsal_faults.py"
_VM_CONFTEST = _REPO_ROOT / "tests" / "vm" / "conftest.py"


def _load_vm_conftest() -> Any:
    spec = importlib.util.spec_from_file_location("_ab3c_vm_conftest_under_test", _VM_CONFTEST)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_fake_prepared(tmp_path: Path, *, disk_payload: bytes) -> PreparedSlotRehearsal:
    rdir = tmp_path / "rehearsal"
    rdir.mkdir(parents=True, exist_ok=True)
    base_disk = rdir / "base.raw"
    base_disk.write_bytes(disk_payload)
    bundle_same = rdir / "b-same.slot"
    bundle_same.write_bytes(b"bundle-same-v1")
    bundle_schema = rdir / "b-schema.slot"
    bundle_schema.write_bytes(b"bundle-schema-v1")
    dummy = rdir / "dummy"
    dummy.write_bytes(b"x")
    meta = SlotImageMeta(
        boot_img=dummy,
        root_img=dummy,
        release="0" * 40,
        platform="amd64-vm",
        schema_head=9,
        built_at="2026-12-24T00:00:00Z",
        boot_size_bytes=1,
        boot_sha256="a" * 64,
        root_size_bytes=1,
        root_sha256="b" * 64,
    )
    return PreparedSlotRehearsal(
        arch="amd64",
        platform="amd64-vm",
        rehearsal_dir=rdir,
        base_disk=base_disk,
        ssh_private_key=dummy,
        ssh_public_key=dummy,
        host_keys_dir=rdir,
        signing_cert=dummy,
        signing_key=dummy,
        foreign_cert=dummy,
        foreign_key=dummy,
        image_a=meta,
        image_b_same=meta,
        image_b_schema=meta,
        bundle_b_same=bundle_same,
        bundle_b_schema=bundle_schema,
        bundle_unsigned=dummy,
        bundle_foreign=dummy,
        bundle_tampered=dummy,
        machine_id="0123456789abcdef0123456789abcdef",
        hostname="silvasonic-test",
    )


class _FakeTmpPathFactory:
    def __init__(self, base: Path) -> None:
        self._base = base
        self._base.mkdir(parents=True, exist_ok=True)

    def getbasetemp(self) -> Path:
        return self._base


class _FakeInnerVm:
    def copy_in(self, src: Path, dst: str, *, durable: bool = False) -> None:
        del src, dst, durable


class _FakeRehearsalVm:
    build_count = 0

    def __init__(self, disk_path: Path, **kwargs: Any) -> None:
        del disk_path, kwargs
        self.vm = _FakeInnerVm()
        type(self).build_count += 1

    def start(self, **kwargs: Any) -> None:
        del kwargs

    def wait_for_recorder_segment_after_boot(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {}

    def exec(self, cmd: list[str], **kwargs: Any) -> Any:
        del cmd, kwargs
        return None

    def slot_cmd(self, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        return None

    def shutdown(self, **kwargs: Any) -> None:
        del kwargs

    def close(self) -> None:
        pass


def _parse_timeout_decorators(source: str) -> dict[str, int]:
    tree = ast.parse(source)
    out: dict[str, int] = {}
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_case_"):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "timeout"
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, int)
            ):
                out[node.name] = dec.args[0].value
    return out


def _get_func_node(source: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"{func_name} not found in {_FAULTS_TEST}")


def _extract_tuple_literal(source: str, name: str) -> tuple[str, ...]:
    tree = ast.parse(source)
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            val = ast.literal_eval(node.value)
            assert isinstance(val, tuple)
            return tuple(str(x) for x in val)
    raise AssertionError(f"{name} not found in {_FAULTS_TEST}")


@pytest.mark.unit
class TestReview2Findings:
    """Reproduces every code finding from Review 2 before fixing."""

    def test_m1_shared_checkpoint_isolated_without_xdist_and_keyed_by_content(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """M1: non-xdist runs keep checkpoints inside getbasetemp; content change rebuilds."""
        conftest = _load_vm_conftest()
        _FakeRehearsalVm.build_count = 0
        monkeypatch.setattr(conftest, "SlotRehearsalVm", _FakeRehearsalVm)
        monkeypatch.setattr(
            conftest,
            "create_case_disk",
            lambda src, dst, **kw: dst.write_bytes(Path(src).read_bytes()) or dst,
        )
        monkeypatch.setattr(conftest, "inject_root_files", lambda *a, **kw: None)

        # 1. Non-xdist runs (PYTEST_XDIST_WORKER unset) share a persistent parent directory
        # (like $TMPDIR/pytest-of-<user>/pytest-N). Must NEVER write into parent or reuse stale!
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        shared_user_dir = tmp_path / "pytest-of-user"
        prep_v1 = _make_fake_prepared(tmp_path / "v1", disk_payload=b"image-version-1")
        f_run1 = _FakeTmpPathFactory(shared_user_dir / "pytest-0")
        d1 = conftest._ensure_shared_slot_checkpoint(
            slot_rehearsal=prep_v1,
            tmp_path_factory=f_run1,
            name="slot-b-same",
            bundle_path=prep_v1.bundle_b_same,
            install_slot_b=True,
            seed_set_asides=True,
            continuity_tag=None,
        )
        assert d1.is_relative_to(f_run1.getbasetemp()), (
            f"non-xdist checkpoint leaked outside run basetemp: {d1}"
        )
        assert _FakeRehearsalVm.build_count == 1

        prep_v2 = _make_fake_prepared(tmp_path / "v2", disk_payload=b"image-version-2-changed")
        f_run2 = _FakeTmpPathFactory(shared_user_dir / "pytest-1")
        d2 = conftest._ensure_shared_slot_checkpoint(
            slot_rehearsal=prep_v2,
            tmp_path_factory=f_run2,
            name="slot-b-same",
            bundle_path=prep_v2.bundle_b_same,
            install_slot_b=True,
            seed_set_asides=True,
            continuity_tag=None,
        )
        assert d2.is_relative_to(f_run2.getbasetemp())
        assert _FakeRehearsalVm.build_count == 2, "second non-xdist run reused stale checkpoint!"

        # 2. xdist workers share getbasetemp().parent within a run and invalidate on change.
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
        xdist_run = tmp_path / "pytest-xdist-run"
        f_gw0 = _FakeTmpPathFactory(xdist_run / "popen-gw0")
        f_gw1 = _FakeTmpPathFactory(xdist_run / "popen-gw1")
        dx0 = conftest._ensure_shared_slot_checkpoint(
            slot_rehearsal=prep_v1,
            tmp_path_factory=f_gw0,
            name="slot-b-same",
            bundle_path=prep_v1.bundle_b_same,
            install_slot_b=True,
            seed_set_asides=True,
            continuity_tag=None,
        )
        assert dx0.is_relative_to(xdist_run)
        assert _FakeRehearsalVm.build_count == 3

        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
        dx1 = conftest._ensure_shared_slot_checkpoint(
            slot_rehearsal=prep_v1,
            tmp_path_factory=f_gw1,
            name="slot-b-same",
            bundle_path=prep_v1.bundle_b_same,
            install_slot_b=True,
            seed_set_asides=True,
            continuity_tag=None,
        )
        assert dx1 == dx0
        assert _FakeRehearsalVm.build_count == 3, "sibling xdist worker failed to reuse checkpoint"

        # Changed base_disk in same shared root must invalidate the ready marker and rebuild!
        conftest._ensure_shared_slot_checkpoint(
            slot_rehearsal=prep_v2,
            tmp_path_factory=f_gw1,
            name="slot-b-same",
            bundle_path=prep_v2.bundle_b_same,
            install_slot_b=True,
            seed_set_asides=True,
            continuity_tag=None,
        )
        assert _FakeRehearsalVm.build_count == 4, "changed base_disk did not invalidate checkpoint"

    def test_l1_checkpoint_keeps_root_b_pristine_and_control_checks_hash_before_cut(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """L1: checkpoint keeps root-b pristine; Case 4 control checks match=True before cut."""
        conftest = _load_vm_conftest()
        injected_partitions: list[str] = []
        monkeypatch.setattr(conftest, "SlotRehearsalVm", _FakeRehearsalVm)
        monkeypatch.setattr(
            conftest,
            "create_case_disk",
            lambda src, dst, **kw: dst.write_bytes(Path(src).read_bytes()) or dst,
        )
        monkeypatch.setattr(
            conftest,
            "inject_root_files",
            lambda disk, partition, **kw: injected_partitions.append(str(partition)),
        )
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        prep = _make_fake_prepared(tmp_path / "l1", disk_payload=b"img")
        conftest._ensure_shared_slot_checkpoint(
            slot_rehearsal=prep,
            tmp_path_factory=_FakeTmpPathFactory(tmp_path / "run"),
            name="slot-b-same",
            bundle_path=prep.bundle_b_same,
            install_slot_b=True,
            seed_set_asides=True,
            continuity_tag=None,
        )
        assert "root-b" not in injected_partitions, (
            f"checkpoint mutated root-b after install, breaking root_sha256: {injected_partitions}"
        )

        # Case 4a control checks clean post-Step-4 slot B (boot_match & fsck_ok True before cut)
        # and compares post-cut root-b SHA-256 against pre-cut SHA-256 (Step 4 writes machine-id
        # r/w into root-b so post-Step-4 root-b intentionally differs from manifest.root_sha256).
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "test_case_04a_power_cut_step2_and_control")
        checked_true_keys: set[str] = set()
        has_sha_ne = False
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], ast.Is)
                and isinstance(node.comparators[0], ast.Constant)
                and node.comparators[0].value is True
                and isinstance(node.left, ast.Subscript)
                and isinstance(node.left.slice, ast.Constant)
                and isinstance(node.left.slice.value, str)
            ):
                checked_true_keys.add(node.left.slice.value)
            if (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], ast.NotEq)
                and isinstance(node.left, ast.Subscript)
                and isinstance(node.left.slice, ast.Constant)
                and node.left.slice.value == "sha256"
            ):
                has_sha_ne = True
        assert {"boot_match", "fsck_ok"} <= checked_true_keys, checked_true_keys
        assert has_sha_ne, "control must assert post-cut root-b sha256 != pre-cut sha256"

    def test_l2_every_running_station_ending_calls_wait_for_recorder_segment_after_boot(
        self,
    ) -> None:
        """L2/R8: every VM ending on a running station must prove a finished FLAC segment."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        tree = ast.parse(src)
        missing: list[str] = []

        def _walk_block(stmts: list[ast.stmt], running: dict[str, int], fn_name: str) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.For, ast.With)):
                    _walk_block(stmt.body, dict(running), fn_name)
                    continue
                if isinstance(stmt, ast.If):
                    _walk_block(stmt.body, dict(running), fn_name)
                    _walk_block(stmt.orelse, dict(running), fn_name)
                    continue
                for node in ast.walk(stmt):
                    if not isinstance(node, ast.Call):
                        continue
                    if (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "_activate_and_wait_reset"
                        and node.args
                        and isinstance(node.args[0], ast.Name)
                    ):
                        running.pop(node.args[0].id, None)
                    elif isinstance(node.func, ast.Attribute) and isinstance(
                        node.func.value, ast.Name
                    ):
                        var = node.func.value.id
                        attr = node.func.attr
                        if attr == "start":
                            wait_sd = True
                            for kw in node.keywords:
                                if (
                                    kw.arg == "wait_systemd"
                                    and isinstance(kw.value, ast.Constant)
                                    and kw.value.value is False
                                ):
                                    wait_sd = False
                            if wait_sd:
                                running[var] = node.lineno
                            else:
                                running.pop(var, None)
                        elif attr in (
                            "wait_for_recorder_segment_after_boot",
                            "power_cut",
                            "power_cut_on_serial_pattern",
                        ):
                            running.pop(var, None)
                        elif attr in ("shutdown", "close") and var in running:
                            missing.append(
                                f"{fn_name}: {var} (L{running[var]}) -> L{node.lineno} {attr}()"
                            )
                            running.pop(var, None)

        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_case_"):
                _walk_block(node.body, {}, node.name)

        assert missing == [], f"running-station endings without Recorder FLAC proof: {missing}"

    def test_l3_case5_controls_also_cover_mid_migration_after_commit_cut(self) -> None:
        """L3: Case 5 exercises both ADR-0056 controls on migrate.after_commit as well."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "test_case_05b_adr0056_mid_migration_cut_and_controls")
        str_consts = {
            n.value
            for n in ast.walk(fn)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        assert any("after-commit-ctrl-norec" in s for s in str_consts), (
            "missing recover-removed control on migrate.after_commit cut disk"
        )
        assert any("after-commit-ctrl-nojrn" in s for s in str_consts), (
            "missing journal-removed control on migrate.after_commit cut disk"
        )

    def test_l5_step3_split_and_case11_timeout_headroom(self) -> None:
        """L5/L7: AST-parsed timeouts give 06c>=1200, Case 11>=960, and step 3 <=2 cuts/test."""
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        timeouts = _parse_timeout_decorators(src)
        assert timeouts["test_case_06c_real_600s_deadline_timer"] >= 1200
        assert timeouts["test_case_11_ten_boots_recorder_gap_chain_and_control"] >= 960
        boot_pts = _extract_tuple_literal(src, "CASE4_STEP3_BOOT_POINTS")
        root_pts = _extract_tuple_literal(src, "CASE4_STEP3_ROOT_POINTS")
        assert len(boot_pts) <= 2 and len(root_pts) <= 2

    def test_l6_case6_kernel_hang_evaluator_bounds_elapsed_time(self) -> None:
        """L6: evaluate_case6_kernel_hang_exit enforces elapsed_s near kernel_watchdog_timeout."""
        from silvasonic.test_utils.station_vm import evaluate_case6_kernel_hang_exit

        plan_ok = BootPlan(
            partition_index=4,
            partition_label="boot-b",
            tryboot=True,
            selection_source="autoboot",
            kernel_name="vmlinuz",
            kernel_bytes=b"",
            initramfs_name="initrd.img",
            initramfs_bytes=b"",
            cmdline_name="cmdline-b.txt",
            cmdline="ro root=PARTLABEL=root-b",
            kernel_watchdog_timeout_s=15,
            watchdog_open_timeout_s=None,
            panic_timeout_s=None,
        )
        ex_ok = GuestExitRecord(
            exit_kind="watchdog_open_timeout",
            returncode=-9,
            qmp_events=(),
            boot_plan=plan_ok,
            elapsed_s=18.5,
        )
        assert evaluate_case6_kernel_hang_exit(plan_ok, ex_ok) == []

        # Instant exit (2 s) or overly long exit (55 s) must fail!
        ex_fast = GuestExitRecord(
            exit_kind="watchdog_open_timeout",
            returncode=-9,
            qmp_events=(),
            boot_plan=plan_ok,
            elapsed_s=2.0,
        )
        ex_slow = GuestExitRecord(
            exit_kind="watchdog_open_timeout",
            returncode=-9,
            qmp_events=(),
            boot_plan=plan_ok,
            elapsed_s=55.0,
        )
        assert evaluate_case6_kernel_hang_exit(plan_ok, ex_fast)
        assert evaluate_case6_kernel_hang_exit(plan_ok, ex_slow)

        # Case 6a must actually invoke evaluate_case6_kernel_hang_exit.
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(
            src, "test_case_06a_kernel_root_panic_migration_power_hang_and_watchdog_control"
        )
        called = {
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "evaluate_case6_kernel_hang_exit" in called

    def test_l7_rendered_kill_hook_behaviourally_execs_product_binary_when_unarmed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """L7/L5: actually execute rendered kill-hook main() and verify os.execv argv."""
        hook_path = tmp_path / "vm_slot_kill_hook.py"
        hook_path.write_text(render_slot_kill_hook_script(), encoding="utf-8")

        spec = importlib.util.spec_from_file_location("_rendered_kill_hook_test", hook_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _ExecvCalled(BaseException):
            def __init__(self, path: str, argv: list[str]) -> None:
                self.path = path
                self.argv = argv

        def _fake_execv(path: str, argv: list[str]) -> None:
            raise _ExecvCalled(path, list(argv))

        monkeypatch.setattr(mod.os, "execv", _fake_execv)

        # 1. Missing arm file -> execs /usr/local/sbin/silvasonic-slot ... guard
        missing_arm = tmp_path / "no-such-arm"
        monkeypatch.setattr(
            mod.sys,
            "argv",
            ["vm_slot_kill_hook.py", "--command", "guard", "--arm-file", str(missing_arm)],
        )
        with pytest.raises(_ExecvCalled) as exc_info:
            mod.main()
        assert exc_info.value.path == "/usr/local/sbin/silvasonic-slot"
        assert exc_info.value.argv[0] == "/usr/local/sbin/silvasonic-slot"
        assert exc_info.value.argv[-1] == "guard"

        # 2. Empty/whitespace arm file -> execs /usr/local/sbin/silvasonic-slot ... confirm
        empty_arm = tmp_path / "empty-arm"
        empty_arm.write_text("   \n", encoding="utf-8")
        monkeypatch.setattr(
            mod.sys,
            "argv",
            ["vm_slot_kill_hook.py", "--command", "confirm", "--arm-file", str(empty_arm)],
        )
        with pytest.raises(_ExecvCalled) as exc_info2:
            mod.main()
        assert exc_info2.value.path == "/usr/local/sbin/silvasonic-slot"
        assert exc_info2.value.argv[-1] == "confirm"

    def test_l8_case10_late_mount_order_reads_journal_strictly_without_systemctl_fallback(
        self,
    ) -> None:
        """L8/R4: late-mount order reads only journald monotonic times; missing unit fails."""
        from silvasonic.test_utils.station_vm import extract_case10_late_mount_order_from_journal

        req = ("ssh.service", "caddy.service")
        good_journal = "\n".join(
            [
                json.dumps({"_SYSTEMD_UNIT": "ssh.service", "__MONOTONIC_TIMESTAMP": "70000000"}),
                json.dumps({"_SYSTEMD_UNIT": "caddy.service", "__MONOTONIC_TIMESTAMP": "72000000"}),
            ]
        )
        assert (
            extract_case10_late_mount_order_from_journal(
                good_journal, data_mount_ready_s=65.0, required_units=req
            )
            == []
        )

        # Missing caddy.service from journal must produce a finding (no fallback!).
        missing_caddy = json.dumps(
            {"_SYSTEMD_UNIT": "ssh.service", "__MONOTONIC_TIMESTAMP": "70000000"}
        )
        findings = extract_case10_late_mount_order_from_journal(
            missing_caddy, data_mount_ready_s=65.0, required_units=req
        )
        assert any("caddy.service" in f for f in findings), findings

        # Early unit before data_mount_ready_s must produce a finding.
        early_ssh = "\n".join(
            [
                json.dumps({"_SYSTEMD_UNIT": "ssh.service", "__MONOTONIC_TIMESTAMP": "20000000"}),
                json.dumps({"_SYSTEMD_UNIT": "caddy.service", "__MONOTONIC_TIMESTAMP": "72000000"}),
            ]
        )
        early_findings = extract_case10_late_mount_order_from_journal(
            early_ssh, data_mount_ready_s=65.0, required_units=req
        )
        assert any("ssh.service" in f for f in early_findings), early_findings

        # Case 10a must use extract_case10_late_mount_order_from_journal with NO systemctl fallback!
        src = _FAULTS_TEST.read_text(encoding="utf-8")
        fn = _get_func_node(src, "test_case_10a_late_mount_fstab_order_and_f4_measurement")
        str_consts = {
            n.value
            for n in ast.walk(fn)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        assert "ExecMainStartTimestampMonotonic" not in str_consts, (
            "Case 10a must not fall back to ExecMainStartTimestampMonotonic"
        )
        called = {
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "extract_case10_late_mount_order_from_journal" in called
