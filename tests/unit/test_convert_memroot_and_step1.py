"""Unit tests for /run/nextroot builder, dead-man timer, and Step 1 dry run (R4, R5)."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"


def _import_modules() -> tuple[Any, Any, Any, Any, Any, Any]:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    common = importlib.import_module("_convert.common")
    step0 = importlib.import_module("_convert.step0")
    copies = importlib.import_module("_convert.copies")
    memroot = importlib.import_module("_convert.memroot")
    step1 = importlib.import_module("_convert.step1")
    gpt = importlib.import_module("_convert.gpt")
    return common, step0, copies, memroot, step1, gpt


def _make_fake_bin(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_minimal_root_for_memroot(base: Path) -> Path:
    """Build a fabricated station root with real host ELF binaries to exercise ELF closure."""
    root = base / "root"
    for d in (
        "usr/bin",
        "usr/sbin",
        "usr/lib/systemd",
        "usr/lib/firmware/brcm",
        "usr/lib/firmware",
        "etc/NetworkManager/system-connections",
        "etc/ssh/sshd_config.d",
        "etc/systemd/system",
        "etc/pam.d",
        "var/lib/NetworkManager",
        "var/lib/systemd/rfkill",
        "home/operator/.ssh",
    ):
        (root / d).mkdir(parents=True, exist_ok=True)

    # Copy real host ELF binaries (e2fsck, resize2fs, dumpe2fs) AND their host shared libs
    # into our fabricated root so parse_elf_dependencies & build_memroot exercise real ELF64!
    real_bins = {
        "usr/sbin/e2fsck": shutil.which("e2fsck"),
        "usr/sbin/resize2fs": shutil.which("resize2fs"),
        "usr/sbin/dumpe2fs": shutil.which("dumpe2fs"),
    }
    copied_real_bins: list[Path] = []
    for rel, host_path in real_bins.items():
        assert host_path is not None
        dst = root / rel
        shutil.copy2(host_path, dst)
        copied_real_bins.append(Path(host_path))

    # Populate the fabricated root with the real shared libs needed by those host binaries
    # using host ldd strictly in the test fixture setup.
    seen_libs: set[str] = set()
    for hbin in copied_real_bins:
        out = subprocess.run(["ldd", str(hbin)], capture_output=True, text=True, check=True).stdout
        for line in out.splitlines():
            parts = line.strip().split()
            for tok in parts:
                if tok.startswith("/") and Path(tok).exists() and tok not in seen_libs:
                    seen_libs.add(tok)
                    src = Path(tok)
                    dst = root / tok.lstrip("/")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    real_src = src.resolve()
                    real_dst = root / str(real_src).lstrip("/")
                    real_dst.parent.mkdir(parents=True, exist_ok=True)
                    if not real_dst.exists():
                        shutil.copy2(real_src, real_dst)
                    if src != real_src and not dst.exists() and not dst.is_symlink():
                        os.symlink(os.path.relpath(real_dst, dst.parent), dst)

    # Stub non-ELF shell scripts for services not present in sandbox container
    for rel in (
        "usr/lib/systemd/systemd",
        "usr/bin/systemctl",
        "usr/sbin/NetworkManager",
        "usr/bin/nmcli",
        "usr/sbin/sshd",
        "usr/bin/python3",
        "usr/bin/sh",
        "usr/sbin/swapoff",
    ):
        if not (root / rel).exists():
            _make_fake_bin(root / rel, "exit 0\n")

    # Config, Wi-Fi profile, firmware, regulatory db, SSH host keys, operator authorized_keys
    (root / "etc/NetworkManager/NetworkManager.conf").write_text("[main]\n", encoding="utf-8")
    (root / "etc/NetworkManager/system-connections/station.nmconnection").write_text(
        "[connection]\nid=station\ntype=wifi\n", encoding="utf-8"
    )
    (root / "usr/lib/firmware/brcm/brcmfmac43455-sdio.bin").write_bytes(b"FW_BLOB")
    (root / "usr/lib/firmware/regulatory.db").write_bytes(b"REGDB")
    (root / "usr/lib/firmware/regulatory.db.p7s").write_bytes(b"REGDB_SIG")
    (root / "etc/ssh/sshd_config").write_text("PermitRootLogin no\n", encoding="utf-8")
    (root / "etc/ssh/ssh_host_ed25519_key").write_text("HOST_PRIV\n", encoding="utf-8")
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text(
        "ssh-ed25519 AAAA test\n", encoding="utf-8"
    )
    (root / "home/operator/.ssh/authorized_keys").write_text(
        "ssh-ed25519 AAAABBBB op\n", encoding="utf-8"
    )
    (root / "etc/passwd").write_text(
        "root:x:0:0:root:/root:/bin/sh\noperator:x:1000:1000::/home/operator:/bin/sh\n",
        encoding="utf-8",
    )
    (root / "etc/group").write_text("root:x:0:\noperator:x:1000:\n", encoding="utf-8")
    (root / "etc/nsswitch.conf").write_text("passwd: files\ngroup: files\n", encoding="utf-8")
    (root / "etc/os-release").write_text('NAME="Debian GNU/Linux"\nID=debian\n', encoding="utf-8")
    return root


class TestMemrootBuilderAndDeadmanTimer:
    """R4: Derived & verified ELF library closure, required components, and dead-man timer."""

    def test_elf_parser_and_memroot_builder_derive_and_verify_libraries(
        self, tmp_path: Path
    ) -> None:
        _, _, _, memroot, _, _ = _import_modules()
        root = _make_minimal_root_for_memroot(tmp_path)
        nextroot = tmp_path / "nextroot"

        # Pure-Python ELF parser discovers real DT_NEEDED + PT_INTERP from real e2fsck
        deps = memroot.parse_elf_dependencies(root / "usr/sbin/e2fsck")
        assert deps.interp is not None
        assert any("libc.so" in lib for lib in deps.needed)

        res = memroot.build_memroot(
            root=root,
            nextroot=nextroot,
            convert_src_dir=CONVERT_DIR,
            mode="dry_run",
            apply=True,
        )
        assert res["status"] == "built"
        assert res["total_bytes"] > 0
        assert res["verified_elf_count"] >= 3

        # Derived libraries MUST be present and verified inside nextroot
        memroot.verify_memroot_closure(nextroot)

        # Required components copied from today's files
        assert (nextroot / "etc/NetworkManager/system-connections/station.nmconnection").is_file()
        assert (nextroot / "usr/lib/firmware/brcm/brcmfmac43455-sdio.bin").is_file()
        assert (nextroot / "usr/lib/firmware/regulatory.db").is_file()
        assert (nextroot / "etc/ssh/ssh_host_ed25519_key").is_file()
        assert (nextroot / "home/operator/.ssh/authorized_keys").is_file()
        assert (nextroot / "opt/silvasonic-convert/convert.py").is_file()
        assert (nextroot / "etc/silvasonic-memroot").is_file()

        # Dead-man timer & service: DefaultDependencies=no, OnActiveSec=20min, forced reboot
        timer_unit = nextroot / "etc/systemd/system/silvasonic-convert-deadman.timer"
        svc_unit = nextroot / "etc/systemd/system/silvasonic-convert-deadman.service"
        wants_link = (
            nextroot / "etc/systemd/system/sysinit.target.wants/silvasonic-convert-deadman.timer"
        )
        assert timer_unit.is_file()
        assert svc_unit.is_file()
        assert wants_link.is_symlink()

        timer_txt = timer_unit.read_text(encoding="utf-8")
        svc_txt = svc_unit.read_text(encoding="utf-8")
        assert "DefaultDependencies=no" in timer_txt
        assert "OnActiveSec=20min" in timer_txt
        assert "OnBootSec=" not in timer_txt
        assert "DefaultDependencies=no" in svc_txt
        assert "reboot --force" in svc_txt

        # Seeded fault: deleting a derived shared library makes closure verification FAIL!
        removed_any = False
        for p in list(nextroot.rglob("libc.so.*")):
            if p.is_file() or p.is_symlink():
                p.unlink()
                removed_any = True
        assert removed_any
        with pytest.raises(Exception, match="missing"):
            memroot.verify_memroot_closure(nextroot)


class TestStep1DryRunReadOnlyAndTimerUntouched:
    """R5: Step 1 never stops the dead-man timer and every disk program gets read-only flags."""

    def test_step1_never_stops_timer_and_every_disk_tool_is_read_only(self, tmp_path: Path) -> None:
        common, _, _, _, step1, gpt = _import_modules()

        # Build a real ext4 image and MBR disk image
        ext4_img = tmp_path / "root_part.ext4"
        with ext4_img.open("wb") as fh:
            fh.truncate(32 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", str(ext4_img)], check=True)
        ext4_before = ext4_img.read_bytes()

        disk_img = tmp_path / "disk.img"
        total_sectors = 200_000
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * 512)
        mbr = bytearray(512)
        mbr[440:444] = struct.pack("<I", 0xDEADBEEF)
        mbr[446:462] = struct.pack(
            "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
        )
        mbr[462:478] = struct.pack(
            "<B3sB3sII",
            0x00,
            b"\x00\x00\x00",
            0x83,
            b"\x00\x00\x00",
            22_528,
            total_sectors - 22_528,
        )
        mbr[510:512] = b"\x55\xaa"
        with disk_img.open("r+b") as fh:
            fh.seek(0)
            fh.write(mbr)
        disk_before = disk_img.read_bytes()

        # Seed state with step 0 proven & copies verified
        state_dir = tmp_path / "state"
        table = gpt.parse_disk_table(disk_img)
        layout = gpt.compute_target_layout(
            disk_size_bytes=disk_img.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        ext4_mod = importlib.import_module("_convert.ext4")
        info = ext4_mod.inspect_ext4(ext4_img)
        state = common.new_initial_state(
            disk_fingerprint=common.fingerprint_from_table(
                disk_img,
                table,
                boot_fs_uuid="ABCD-1234",
                root_fs_uuid=info.uuid,
                root_block_size=info.block_size,
                root_block_count=info.block_count,
            ),
            target_layout=layout.to_dict(),
        )
        state["steps"]["0"] = {"status": "proven"}
        state["copies"]["verified"] = True
        common.StateStore(state_dir).save(state)

        # Fake memroot marker + fake systemctl & wrapper e2fsck/dumpe2fs that log every call!
        memroot_dir = tmp_path / "active_memroot"
        (memroot_dir / "etc").mkdir(parents=True)
        (memroot_dir / "etc/silvasonic-memroot").write_text(
            '{"mode":"dry_run"}\n', encoding="utf-8"
        )
        (memroot_dir / "proc").mkdir(parents=True)
        (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")

        log_file = tmp_path / "cmd_log.jsonl"
        fake_bin = tmp_path / "fake_bin"
        real_e2fsck = shutil.which("e2fsck")
        real_dumpe2fs = shutil.which("dumpe2fs")
        assert real_e2fsck and real_dumpe2fs

        log_helper = tmp_path / "log_cmd.py"
        log_helper.write_text(
            "import json, sys\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        _make_fake_bin(
            fake_bin / "systemctl",
            f'{sys.executable} {log_helper} systemctl "$@"\n'
            'if [ "$1" = "is-active" ]; then\n'
            '  echo "active"\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n",
        )
        _make_fake_bin(
            fake_bin / "e2fsck",
            f'{sys.executable} {log_helper} e2fsck "$@"\nexec {real_e2fsck} "$@"\n',
        )
        _make_fake_bin(
            fake_bin / "dumpe2fs",
            f'{sys.executable} {log_helper} dumpe2fs "$@"\nexec {real_dumpe2fs} "$@"\n',
        )

        # Make disk & ext4 files read-only at OS level too so any open(O_RDWR) would raise EACCES!
        disk_img.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        ext4_img.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        try:
            res = step1.run_step1_verify(
                disk_path=disk_img,
                root_part_path=ext4_img,
                state_dir=state_dir,
                memroot_root=memroot_dir,
                systemctl_bin=str(fake_bin / "systemctl"),
                e2fsck_bin=str(fake_bin / "e2fsck"),
                dumpe2fs_bin=str(fake_bin / "dumpe2fs"),
                apply=True,
                trigger_reboot=True,
            )
        finally:
            disk_img.chmod(0o644)
            ext4_img.chmod(0o644)

        assert res["status"] == "proven"
        assert res["e2fsck"]["outcome"] == "clean"
        # Byte-for-byte unchanged
        assert disk_img.read_bytes() == disk_before
        assert ext4_img.read_bytes() == ext4_before

        # Parse every logged invocation
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        # Dead-man timer MUST NEVER be stopped in step 1!
        for call in calls:
            if call[0] == "systemctl":
                assert not (len(call) >= 3 and call[1] == "stop" and "deadman" in call[2]), (
                    f"step 1 must never stop dead-man timer: {call}"
                )

        # Every e2fsck call on the disk MUST carry the read-only flag ``-n``!
        e2fsck_calls = [c for c in calls if c[0] == "e2fsck"]
        assert len(e2fsck_calls) >= 1
        for call in e2fsck_calls:
            assert "-n" in call, f"e2fsck called without read-only -n: {call}"
            assert "-p" not in call and "-y" not in call

        # Plain reboot was requested at the end of step 1
        assert ["systemctl", "reboot"] in calls
        assert common.StateStore(state_dir).load()["steps"]["1"]["status"] == "proven"

    def test_h3_memroot_state_not_under_run_and_step1_and_step3_proofs_survive_reboot(
        self, tmp_path: Path
    ) -> None:
        """H3: Staged state is under /etc/silvasonic-convert (not /run) and survives reboot."""
        common, _, _, _memroot, step1, gpt = _import_modules()
        ext4_mod = importlib.import_module("_convert.ext4")
        step3 = importlib.import_module("_convert.step3")

        root = _make_minimal_root_for_memroot(tmp_path)
        ext4_img = tmp_path / "root_part.ext4"
        with ext4_img.open("wb") as fh:
            fh.truncate(48 * 1024 * 1024)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "4096", str(ext4_img)], check=True)

        disk_img = tmp_path / "disk.img"
        total_sectors = 200_000
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * 512)
        mbr = bytearray(512)
        mbr[440:444] = struct.pack("<I", 0xDEADBEEF)
        mbr[446:462] = struct.pack(
            "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
        )
        mbr[462:478] = struct.pack(
            "<B3sB3sII",
            0x00,
            b"\x00\x00\x00",
            0x83,
            b"\x00\x00\x00",
            22_528,
            total_sectors - 22_528,
        )
        mbr[510:512] = b"\x55\xaa"
        with disk_img.open("r+b") as fh:
            fh.seek(0)
            fh.write(mbr)

        table = gpt.parse_disk_table(disk_img)
        info = ext4_mod.inspect_ext4(ext4_img)
        layout = gpt.compute_target_layout(
            disk_size_bytes=disk_img.stat().st_size,
            sector_size=512,
            p1_start=table.partitions[0].start_lba,
            p1_size=table.partitions[0].size_sectors,
            p2_start=table.partitions[1].start_lba,
            fs_block_size=4096,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        layout_d = layout.to_dict()
        layout_d["new_fs_blocks"] = 8192

        host_state = tmp_path / "host_state"
        state = common.new_initial_state(
            disk_fingerprint=common.fingerprint_from_table(
                disk_img,
                table,
                boot_fs_uuid="ABCD-1234",
                root_fs_uuid=info.uuid,
                root_block_size=info.block_size,
                root_block_count=info.block_count,
            ),
            target_layout=layout_d,
        )
        state["steps"]["0"] = {"status": "proven"}
        state["copies"]["verified"] = True
        common.StateStore(host_state).save(state)

        # Step 1 prepare builds nextroot and stages state under /etc/silvasonic-convert (NOT /run)
        nextroot1 = tmp_path / "nextroot1"
        step1.run_step1_prepare(
            root=root,
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=host_state,
            convert_src_dir=CONVERT_DIR,
            nextroot=nextroot1,
            apply=True,
            trigger_soft_reboot=False,
        )
        assert (nextroot1 / "etc/silvasonic-convert/state.json").is_file()
        assert not (nextroot1 / "run/silvasonic-convert/state.json").exists()

        # Run step 1 verify inside memroot using ONLY memroot's staged state
        (nextroot1 / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")
        timer_st = tmp_path / "timer_st"
        timer_st.write_text("active", encoding="utf-8")
        fake_sc = _make_fake_bin(
            tmp_path / "sc",
            f'if [ "$1" = "stop" ]; then echo inactive > {timer_st}; exit 0; fi\n'
            f'if [ "$1" = "is-active" ]; then cat {timer_st}; '
            f'[ "$(cat {timer_st})" = "active" ] && exit 0 || exit 3; fi\n'
            "exit 0\n",
        )
        v1 = step1.run_step1_verify(
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=nextroot1 / "etc/silvasonic-convert",
            memroot_root=nextroot1,
            systemctl_bin=str(fake_sc),
            apply=True,
            trigger_reboot=False,
        )
        proof_token = v1["proof_token"]
        assert len(proof_token) == 64

        # Simulate kernel reboot wiping RAM completely!
        shutil.rmtree(nextroot1)

        # Back on host: wrong proof refuses; real proof marks Step 1 proven on disk!
        with pytest.raises(common.PreconditionError, match="proof"):
            step1.run_step1_confirm(state_dir=host_state, proof_token="0" * 64, apply=True)
        step1.run_step1_confirm(state_dir=host_state, proof_token=proof_token, apply=True)
        st1_confirmed = common.StateStore(host_state).load()
        assert st1_confirmed["steps"]["1"]["status"] == "proven"
        # Review 3 L5: measured elapsed_s survives reboot into persistent host state!
        assert isinstance(st1_confirmed["steps"]["1"].get("elapsed_s"), float)
        assert st1_confirmed["steps"]["1"]["elapsed_s"] >= 0.0

        # Now mark step 2 proven and test Step 3 across reboot!
        st2 = common.StateStore(host_state).load()
        st2["steps"]["2"] = {"status": "proven"}
        common.StateStore(host_state).save(st2)

        nextroot3 = tmp_path / "nextroot3"
        step3.run_step3_prepare(
            root=root,
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=host_state,
            convert_src_dir=CONVERT_DIR,
            nextroot=nextroot3,
            max_tail_bytes=64 * 1024 * 1024,
            skip_thinning=True,
            apply=True,
            trigger_soft_reboot=False,
        )
        assert (nextroot3 / "etc/silvasonic-convert/state.json").is_file()
        (nextroot3 / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")
        timer_st.write_text("active", encoding="utf-8")
        exec3 = step3.run_step3_execute(
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=nextroot3 / "etc/silvasonic-convert",
            memroot_root=nextroot3,
            confirm_memroot=True,
            apply=True,
            max_tail_bytes=64 * 1024 * 1024,
            systemctl_bin=str(fake_sc),
            trigger_reboot=False,
        )
        step3_proof = exec3["proof_token"]
        # Wipe RAM (reboot) — host state still has old block_count until confirm runs!
        shutil.rmtree(nextroot3)

        c3 = step3.run_step3_confirm(
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=host_state,
            proof_token=step3_proof,
            apply=True,
        )
        assert c3["status"] == "proven"
        st3 = common.StateStore(host_state).load()
        assert st3["steps"]["3"]["status"] == "proven"
        assert st3["disk_fingerprint"]["root_block_count"] == 8192
        # Review 3 L5: measured elapsed_s survives reboot into persistent host state!
        assert isinstance(st3["steps"]["3"].get("elapsed_s"), float)
        assert st3["steps"]["3"]["elapsed_s"] >= 0.0

    def test_h4_memroot_copies_unit_graph_derived_execs_sshd_session_shell_and_sudo(
        self, tmp_path: Path
    ) -> None:
        """H4: Memory root derives unit graph, ExecStart binaries, sshd-session, shell, sudo."""
        _, _, _, memroot, _, _ = _import_modules()
        root = _make_minimal_root_for_memroot(tmp_path)

        # Add realistic Debian 13 systemd unit tree, sshd-session, bash login shell, sudo + sudoers
        sys_units = root / "usr/lib/systemd/system"
        sys_units.mkdir(parents=True, exist_ok=True)
        (sys_units / "default.target").write_text(
            "[Unit]\nRequires=multi-user.target\nAfter=multi-user.target\n", encoding="utf-8"
        )
        (sys_units / "sysinit.target").write_text("[Unit]\nDescription=Sysinit\n", encoding="utf-8")
        (sys_units / "basic.target").write_text(
            "[Unit]\nRequires=sysinit.target\nAfter=sysinit.target\n", encoding="utf-8"
        )
        (sys_units / "multi-user.target").write_text(
            "[Unit]\nRequires=basic.target\nAfter=basic.target\n", encoding="utf-8"
        )
        (sys_units / "network.target").write_text("[Unit]\nDescription=Network\n", encoding="utf-8")
        (sys_units / "dbus.service").write_text(
            "[Unit]\nDescription=D-Bus\n[Service]\nExecStart=/usr/bin/dbus-custom-helper --run\n",
            encoding="utf-8",
        )
        (sys_units / "NetworkManager.service").write_text(
            "[Unit]\nRequires=dbus.service\nAfter=dbus.service\n"
            "[Service]\nExecStart=/usr/sbin/NetworkManager --no-daemon\n",
            encoding="utf-8",
        )
        (sys_units / "ssh.service").write_text(
            "[Unit]\nAfter=network.target\n[Service]\nExecStart=/usr/sbin/sshd -D\n",
            encoding="utf-8",
        )
        # Custom binary referenced ONLY via ExecStart= in dbus.service (must be derived!)
        _make_fake_bin(root / "usr/bin/dbus-custom-helper", "exit 0\n")
        _make_fake_bin(root / "usr/lib/openssh/sshd-session", "exit 0\n")
        _make_fake_bin(root / "usr/bin/bash", "exit 0\n")
        _make_fake_bin(root / "usr/bin/sudo", "exit 0\n")
        (root / "etc/sudoers").write_text("root ALL=(ALL:ALL) ALL\n", encoding="utf-8")
        (root / "etc/sudoers.d").mkdir(parents=True, exist_ok=True)
        (root / "etc/sudoers.d/operator").write_text(
            "operator ALL=(ALL) NOPASSWD: ALL\n", encoding="utf-8"
        )
        (root / "etc/passwd").write_text(
            "root:x:0:0:root:/root:/bin/bash\noperator:x:1000:1000::/home/operator:/bin/bash\n",
            encoding="utf-8",
        )

        nextroot = tmp_path / "nextroot_h4"
        memroot.build_memroot(
            root=root,
            nextroot=nextroot,
            convert_src_dir=CONVERT_DIR,
            mode="dry_run",
            apply=True,
        )

        # Units, targets, wants links, derived ExecStart binary, sshd-session, bash, sudo present!
        for rel in (
            "usr/lib/systemd/system/default.target",
            "usr/lib/systemd/system/sysinit.target",
            "usr/lib/systemd/system/basic.target",
            "usr/lib/systemd/system/multi-user.target",
            "usr/lib/systemd/system/NetworkManager.service",
            "usr/lib/systemd/system/dbus.service",
            "usr/lib/systemd/system/ssh.service",
            "usr/bin/dbus-custom-helper",
            "usr/lib/openssh/sshd-session",
            "usr/bin/bash",
            "usr/bin/sudo",
            "etc/sudoers",
            "etc/sudoers.d/operator",
        ):
            assert (nextroot / rel).is_file(), f"missing in memory system: {rel}"

        wants = nextroot / "etc/systemd/system/multi-user.target.wants"
        assert (wants / "NetworkManager.service").is_symlink()
        assert (wants / "ssh.service").is_symlink()
        assert (wants / "dbus.service").is_symlink()

        # Closure verifier checks unit ExecStart binaries too: deleting derived binary MUST fail!
        (nextroot / "usr/bin/dbus-custom-helper").unlink()
        with pytest.raises(Exception, match="ExecStart"):
            memroot.verify_memroot_closure(nextroot)

    def test_r11_memroot_build_interruptible_at_every_kill_point(self, tmp_path: Path) -> None:
        """R11: Kill-hook sweep across every write point of memroot.build_memroot."""
        common, _, _, memroot, _, _ = _import_modules()
        root = _make_minimal_root_for_memroot(tmp_path)
        points: list[str] = []
        memroot.build_memroot(
            root=root,
            nextroot=tmp_path / "nr_all",
            convert_src_dir=CONVERT_DIR,
            mode="dry_run",
            apply=True,
            hook=points.append,
        )
        assert len(points) >= 6
        for idx, pt in enumerate(points):
            nr = tmp_path / f"nr_k_{idx}"

            def _kill(name: str, target: str = pt) -> None:
                if name == target:
                    raise common.SimulatedKillError(name)

            with pytest.raises(common.SimulatedKillError):
                memroot.build_memroot(
                    root=root,
                    nextroot=nr,
                    convert_src_dir=CONVERT_DIR,
                    mode="dry_run",
                    apply=True,
                    hook=_kill,
                )
            # Clean re-run overwrites partial nextroot and passes full closure check
            res = memroot.build_memroot(
                root=root,
                nextroot=nr,
                convert_src_dir=CONVERT_DIR,
                mode="dry_run",
                apply=True,
            )
            assert res["status"] == "built"

    def test_r2_m1_m2_memroot_carries_openssh10_sshd_auth_and_preserves_authorized_keys_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 2 M1/M2: derive all OpenSSH helpers (sshd-auth) and chown authorized_keys."""
        _, _, _, memroot, _, _ = _import_modules()
        root = _make_minimal_root_for_memroot(tmp_path)

        # M1: Debian 13 OpenSSH 10.0 helper binaries under /usr/lib/openssh/
        for helper in ("sshd-session", "sshd-auth", "ssh-sk-helper"):
            _make_fake_bin(root / "usr/lib/openssh" / helper, "exit 0\n")

        # M2: Operator ~/.ssh/authorized_keys with restrictive 0600/0700 modes
        op_home = root / "home/operator"
        op_ssh = op_home / ".ssh"
        op_auth = op_ssh / "authorized_keys"
        op_ssh.mkdir(parents=True, exist_ok=True)
        op_auth.write_text("ssh-ed25519 AAAATest operator\n", encoding="utf-8")
        op_home.chmod(0o750)
        op_ssh.chmod(0o700)
        op_auth.chmod(0o600)

        # Pretend we are root (euid == 0) and record every os.lchown call!
        chown_log: dict[str, tuple[int, int]] = {}
        nextroot = tmp_path / "nextroot_r2"

        def _fake_lchown(path: Path | str, uid: int, gid: int) -> None:
            p = Path(path)
            if p.is_relative_to(nextroot):
                rel = p.relative_to(nextroot).as_posix()
                chown_log[rel] = (uid, gid)

        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "lchown", _fake_lchown)

        memroot.build_memroot(
            root=root,
            nextroot=nextroot,
            convert_src_dir=CONVERT_DIR,
            mode="dry_run",
            apply=True,
        )

        # M1: ALL OpenSSH helpers derived and copied (including sshd-auth!)
        for helper in ("sshd-session", "sshd-auth", "ssh-sk-helper"):
            assert (nextroot / "usr/lib/openssh" / helper).is_file(), f"missing {helper}"

        # M2: home/operator, .ssh, and authorized_keys all chowned to source uid:gid + modes kept
        src_home_st = op_home.lstat()
        src_ssh_st = op_ssh.lstat()
        src_auth_st = op_auth.lstat()
        assert chown_log.get("home/operator") == (src_home_st.st_uid, src_home_st.st_gid)
        assert chown_log.get("home/operator/.ssh") == (src_ssh_st.st_uid, src_ssh_st.st_gid)
        assert chown_log.get("home/operator/.ssh/authorized_keys") == (
            src_auth_st.st_uid,
            src_auth_st.st_gid,
        )
        assert (nextroot / "home/operator/.ssh").stat().st_mode & 0o777 == 0o700
        assert (nextroot / "home/operator/.ssh/authorized_keys").stat().st_mode & 0o777 == 0o600
