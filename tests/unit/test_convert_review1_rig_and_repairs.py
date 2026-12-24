"""Red-first unit tests for Review 1 rig/VM/runbook findings (M3, M4, L1)."""

from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from silvasonic.test_utils.station_vm.disk_io import (
    list_fat_dir,
    read_fat_file,
    read_partition_table,
)
from silvasonic.test_utils.station_vm.firmware import resolve_boot_plan

from tests.unit.test_convert_repairs_and_runbook import _build_gpt_disk_with_fat_partitions

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
RUNBOOK_PATH = REPO_ROOT / "docs" / "deployment" / "ab-conversion-runbook.md"


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _extract_row_bash(row_num: int) -> str:
    text = RUNBOOK_PATH.read_text(encoding="utf-8")
    marker = f"#### Row {row_num} —"
    idx = text.index(marker)
    next_idx = text.find("#### Row ", idx + len(marker))
    section = text[idx:] if next_idx == -1 else text[idx:next_idx]
    m = re.search(r"```bash\n(.*?)```", section, flags=re.DOTALL)
    assert m is not None, f"missing bash block for Row {row_num}"
    return m.group(1)


class TestReview1FindingsM3M4AndL1:
    """M3 (R2 disk diff + real faults), M4 (R7 p1 fallback in rig), L1 (R10 runbook execution)."""

    def test_m3_step6_vm_case_and_rig_assert_p1_unchanged_during_format(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm_cases = _import_convert("_convert.vm_cases")
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal
        from silvasonic.test_utils.station_vm.disk_io import DiskSectorDiff, SectorDiff, SectorOwner

        # 1. vm_cases step 6 MUST fail if partition 1 bytes change during format!
        class _MutatingP1Harness:
            def __init__(self) -> None:
                self.reads = 0

            def exec_guest(
                self, cmd: list[str], *, timeout_s: float = 60.0
            ) -> tuple[int, str, str]:
                _ = (cmd, timeout_s)
                return 0, "ok", ""

            def wait_for_ssh(self, *, timeout_s: float = 60.0) -> bool:
                _ = timeout_s
                return True

            def wait_for_reboot_to_host(self, *, timeout_s: float = 120.0) -> bool:
                _ = timeout_s
                return True

            def read_disk_region(self, offset: int, length: int) -> bytes:
                _ = offset
                self.reads += 1
                # Return different bytes on second read (after format!)
                return (b"\x00" if self.reads == 1 else b"\xff") * length

            def inject_fault(self, name: str) -> None:
                _ = name

            def measure_elapsed_s(self, label: str) -> float:
                _ = label
                return 1.0

        s6_case = next(c for c in vm_cases.list_vm_cases() if c.step == 6)
        res_mut = s6_case.run(_MutatingP1Harness())
        assert res_mut.passed is False, "vm_cases step 6 must fail when p1 changes during format"

        # 2. convert_rehearsal.rehearse_step6 MUST fail if diff_disk_sectors shows p1 changed!
        class _Step6Vm:
            ssh_port = 22222

            def shutdown(self) -> None:
                pass

            def wait_for_exit(self, *, timeout: float = 120.0) -> None:
                _ = timeout

            def start(self, **kwargs: Any) -> Any:
                _ = kwargs
                return type("_P", (), {"partition_index": 3, "tryboot": False})()

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                if "find" in joined and "*.flac" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "FLAC 450:450 4096 2026-12-23T10-00-00Z_00000001.flac\n",
                            "stderr": "",
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

        disk_img = tmp_path / "d.raw"
        disk_img.write_bytes(b"\x00" * 4096)
        bad_diff = DiskSectorDiff(
            sector_size=512,
            disk_size_bytes=4096,
            sectors=(
                SectorDiff(
                    lba=2050,
                    before_owner=SectorOwner(
                        kind="partition", partition_index=1, partition_lba=2, label="p1"
                    ),
                    after_owner=SectorOwner(
                        kind="partition", partition_index=1, partition_lba=2, label="p1"
                    ),
                ),
            ),
        )
        monkeypatch.setattr(convert_rehearsal, "copy_sparse_file", lambda s, d: d.write_bytes(b""))
        monkeypatch.setattr(convert_rehearsal, "diff_disk_sectors", lambda _a, _b: bad_diff)

        ctx = RehearsalContext(
            vm=cast(Any, _Step6Vm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=disk_img,
        )
        res6 = convert_rehearsal.rehearse_step6(ctx)
        assert res6.passed is False, "rehearse_step6 must fail when p1 sectors changed in format"

    def test_m3_rig_faults_steps_9_10_11_exercise_real_step_protections_not_empty_state(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        seen_cmds: list[str] = []

        class _RecordVm:
            ssh_port = 22222

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                seen_cmds.append(joined)
                if "step9" in joined and "confirm" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 3,
                            "stdout": "",
                            "stderr": "ERROR: step 9 confirm expects partition 4 (slot B)",
                        },
                    )()
                return type("_R", (), {"returncode": 3, "stdout": "", "stderr": "unrelated"})()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = (user, timeout)
                seen_cmds.append(command)
                if "step10" in command and "--phase post" in command:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 3,
                            "stdout": "",
                            "stderr": "ERROR: step 10 post-check expects confirmed image slot A "
                            "(partition 3), found partition 4",
                        },
                    )()
                if "step11" in command and "--keep" in command:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 3,
                            "stdout": "",
                            "stderr": "ERROR: --keep path does not match any file",
                        },
                    )()
                return type("_R", (), {"returncode": 3, "stdout": "", "stderr": "unrelated"})()

        ctx = RehearsalContext(
            vm=cast(Any, _RecordVm()),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        r9 = convert_rehearsal.fault_step9(ctx)
        r10 = convert_rehearsal.fault_step10(ctx)
        r11 = convert_rehearsal.fault_step11(ctx)
        assert r9.passed is True, r9.detail
        assert r10.passed is True, r10.detail
        assert r11.passed is True, r11.detail
        # None of steps 9, 10, 11 faults may use /var/tmp/empty-state or nonexistent-bundle!
        for c in seen_cmds:
            assert "/var/tmp/empty-state" not in c, f"still using empty-state fake fault: {c}"
            assert "nonexistent-bundle" not in c, f"still using missing-bundle fake fault: {c}"

    def test_m4_rehearse_step10_proves_step10_rollback_boots_p1_and_restores_slot_a(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        class _Step10RollbackVm:
            ssh_port = 22222

            def __init__(self) -> None:
                self.cmds: list[str] = []
                self.boot_plans = [
                    (3, False),  # After silvasonic-slot activate -> slot A (p3)
                    (1, False),  # After step10-rollback + reboot -> today's system (p1)!
                    (3, False),  # After restoring autoboot.txt + reboot -> slot A (p3) again
                ]
                self.boot_idx = 0

            def copy_in(self, src: Path, dst: str, recursive: bool = False) -> None:
                _ = (src, dst, recursive)

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 60.0) -> Any:
                _ = (check, timeout)
                joined = " ".join(cmd)
                self.cmds.append(joined)
                if "state.json" in joined:
                    out = json.dumps({"confirmed_slot": "a", "pending_trial": None})
                    return type("_R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
                if "find" in joined and "*.flac" in joined:
                    return type(
                        "_R",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "FLAC 450:450 4096 2026-12-23T10-00-00Z_00000001.flac\n",
                            "stderr": "",
                        },
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def exec_as_user(self, user: str, command: str, *, timeout: float = 120.0) -> Any:
                _ = timeout
                self.cmds.append(f"{user}:{command}")
                if "whoami" in command:
                    uid = 450 if user == "silvasonic" else 1000
                    return type(
                        "_R",
                        (),
                        {"returncode": 0, "stdout": f"{user}\n{uid}\nSUDO_OK\n", "stderr": ""},
                    )()
                return type("_R", (), {"returncode": 0, "stdout": "ok\n", "stderr": ""})()

            def wait_for_exit(self, *, timeout: float = 120.0) -> None:
                _ = timeout

            def start(self, **kwargs: Any) -> Any:
                _ = kwargs
                part, tb = self.boot_plans[self.boot_idx]
                self.boot_idx += 1
                return type("_P", (), {"partition_index": part, "tryboot": tb})()

        vm10 = _Step10RollbackVm()
        ctx10 = RehearsalContext(
            vm=cast(Any, vm10),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res = convert_rehearsal.rehearse_step10(ctx10)
        assert res.passed is True, res.detail
        # M4: MUST have called step10-rollback, booted p1 (silvasonic), and restored slot A!
        assert any("step10-rollback" in c for c in vm10.cmds)
        assert any(c.startswith("silvasonic:") for c in vm10.cmds)
        assert vm10.boot_idx == 3

    def test_l1_runbook_rows_2_4_5_exact_extracted_commands_repair_real_disk_images(
        self, tmp_path: Path
    ) -> None:
        """L1: Execute the exact non-mount commands extracted from runbook rows 2, 4, and 5."""
        slot_bridge = _import_convert("_convert.slot_bridge")
        autoboot_mod = slot_bridge.load_slot_module("autoboot")

        def _extract_file_ops(row_num: int, replacements: dict[str, str]) -> str:
            block = _extract_row_bash(row_num)
            joined = re.sub(r"\\\n\s*", " ", block)
            kept: list[str] = []
            for raw in joined.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if any(tok in line for tok in ("mount ", "umount ", "mkdir -p /mnt/")):
                    continue
                line = re.sub(r"\bsudo\s+", "", line)
                for old, new in replacements.items():
                    line = line.replace(old, new)
                kept.append(line)
            assert kept, f"no repair command lines extracted for Row {row_num}"
            return "\n".join(kept) + "\n"

        def _sync_dir_to_fat_p1(disk_img: Path, p1_offset: int, mnt_dir: Path) -> None:
            # Mirror mnt_dir cleanly onto partition 1 FAT image using mtools
            existing = {e.name for e in list_fat_dir(disk_img, 1)}
            present = {p.name for p in mnt_dir.iterdir() if p.is_file()}
            for removed in sorted(existing - present):
                subprocess.run(
                    ["mdel", "-i", f"{disk_img}@@{p1_offset}", f"::{removed}"], check=True
                )
            for name in sorted(present):
                subprocess.run(
                    [
                        "mcopy",
                        "-o",
                        "-i",
                        f"{disk_img}@@{p1_offset}",
                        str(mnt_dir / name),
                        f"::{name}",
                    ],
                    check=True,
                )

        # Row 2: extracted cp command restores cmdline.txt from verified copies
        r2_dir = tmp_path / "row2"
        saved_cmdline = b"console=tty1 root=PARTUUID=12345678-02 rootwait\n"
        copies_dir = r2_dir / "copies"
        (copies_dir / "boot").mkdir(parents=True)
        (copies_dir / "boot/cmdline.txt").write_bytes(saved_cmdline)
        disk2, layout2 = _build_gpt_disk_with_fat_partitions(
            r2_dir,
            p1_files={
                "config.txt": b"[all]\narm_64bit=1\nkernel=vmlinuz\ncmdline=cmdline.txt\n",
                "cmdline.txt": b"console=tty1 root=UUID=00000000-0000-0000-0000-000000000000\n",
                "vmlinuz": b"K" * 64,
            },
        )
        mnt2 = r2_dir / "mnt_boot"
        mnt2.mkdir()
        for entry in list_fat_dir(disk2, 1):
            (mnt2 / entry.name).write_bytes(read_fat_file(disk2, 1, entry.name))
        script2 = _extract_file_ops(2, {"/mnt/boot": str(mnt2), "<copies-dir>": str(copies_dir)})
        subprocess.run(["bash", "-euo", "pipefail", "-c", script2], check=True)
        _sync_dir_to_fat_p1(disk2, layout2.partitions[0].start_lba * 512, mnt2)
        assert "root=PARTUUID=12345678-02" in resolve_boot_plan(disk2).cmdline

        # Row 4: extracted rm -f command removes bad autoboot.txt so p1 boots
        r4_dir = tmp_path / "row4"
        r4_dir.mkdir()
        disk4, layout4 = _build_gpt_disk_with_fat_partitions(
            r4_dir,
            p1_files={
                "autoboot.txt": autoboot_mod.autoboot_content_for_slot("b"),
                "config.txt": b"[all]\narm_64bit=1\nkernel=vmlinuz\ncmdline=cmdline.txt\n",
                "cmdline.txt": b"console=tty1 root=UUID=11111111-2222-3333-4444-555555555555\n",
                "vmlinuz": b"K" * 64,
            },
        )
        assert resolve_boot_plan(disk4).outcome == "halt"
        mnt4 = r4_dir / "mnt_bootsel"
        mnt4.mkdir()
        for entry in list_fat_dir(disk4, 1):
            (mnt4 / entry.name).write_bytes(read_fat_file(disk4, 1, entry.name))
        script4 = _extract_file_ops(4, {"/mnt/bootsel": str(mnt4)})
        subprocess.run(["bash", "-euo", "pipefail", "-c", script4], check=True)
        _sync_dir_to_fat_p1(disk4, layout4.partitions[0].start_lba * 512, mnt4)
        assert resolve_boot_plan(disk4).partition_index == 1

        # Row 5: extracted printf | dd command rewrites autoboot.txt to exact 64-byte slot A
        r5_dir = tmp_path / "row5"
        r5_dir.mkdir()
        disk5, layout5 = _build_gpt_disk_with_fat_partitions(
            r5_dir,
            p1_files={"autoboot.txt": autoboot_mod.autoboot_content_for_slot("b")},
            p3_files={
                "config.txt": b"[all]\narm_64bit=1\nkernel=vmlinuz-a\ncmdline=cmdline-a.txt\n",
                "cmdline-a.txt": b"root=PARTLABEL=root-a silvasonic.slot=a\n",
                "vmlinuz-a": b"KA" * 64,
            },
            p4_files={
                "config.txt": b"[all]\narm_64bit=1\nkernel=vmlinuz-b\ncmdline=cmdline-b.txt\n",
                "cmdline-b.txt": b"root=PARTLABEL=root-b silvasonic.slot=b\n",
                "vmlinuz-b": b"KB" * 64,
            },
        )
        assert resolve_boot_plan(disk5).partition_index == 4
        mnt5 = r5_dir / "mnt_bootsel"
        mnt5.mkdir()
        for entry in list_fat_dir(disk5, 1):
            (mnt5 / entry.name).write_bytes(read_fat_file(disk5, 1, entry.name))
        script5 = _extract_file_ops(5, {"/mnt/bootsel": str(mnt5)})
        subprocess.run(["bash", "-euo", "pipefail", "-c", script5], check=True)
        assert (mnt5 / "autoboot.txt").read_bytes() == autoboot_mod.autoboot_content_for_slot("a")
        _sync_dir_to_fat_p1(disk5, layout5.partitions[0].start_lba * 512, mnt5)
        assert resolve_boot_plan(disk5).partition_index == 3
        assert read_partition_table(disk5).scheme == "gpt"
