"""Unit tests for Step 3 thinning, ext4 shrink, timer order, exit codes, and SIGKILL."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import time
import uuid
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
    ext4 = importlib.import_module("_convert.ext4")
    gpt = importlib.import_module("_convert.gpt")
    thinning = importlib.import_module("_convert.thinning")
    step3 = importlib.import_module("_convert.step3")
    memroot = importlib.import_module("_convert.memroot")
    return common, ext4, gpt, thinning, step3, memroot


def _make_fake_bin(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_populated_ext4_image(
    base: Path,
    *,
    size_mib: int = 48,
    files: dict[str, bytes] | None = None,
) -> Path:
    """Create a real ext4 image populated from a directory via ``mkfs.ext4 -d``."""
    src_dir = base / "ext4_src"
    src_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in (files or {}).items():
        p = src_dir / rel.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    img = base / "root_part.ext4"
    with img.open("wb") as fh:
        fh.truncate(size_mib * 1024 * 1024)
    subprocess.run(
        ["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(src_dir), str(img)],
        check=True,
    )
    return img


def _make_mbr_disk_and_state(
    base: Path,
    ext4_img: Path,
    common: Any,
    gpt: Any,
    ext4: Any,
    *,
    new_fs_blocks_override: int | None = None,
) -> tuple[Path, Path, Any]:
    disk_img = base / "disk.img"
    total_sectors = 200_000
    with disk_img.open("wb") as fh:
        fh.truncate(total_sectors * 512)
    mbr = bytearray(512)
    mbr[440:444] = struct.pack("<I", 0xDEADBEEF)
    mbr[446:462] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x0C, b"\x00\x00\x00", 2048, 20_480
    )
    mbr[462:478] = struct.pack(
        "<B3sB3sII", 0x00, b"\x00\x00\x00", 0x83, b"\x00\x00\x00", 22_528, total_sectors - 22_528
    )
    mbr[510:512] = b"\x55\xaa"
    with disk_img.open("r+b") as fh:
        fh.seek(0)
        fh.write(mbr)

    table = gpt.parse_disk_table(disk_img)
    info = ext4.inspect_ext4(ext4_img)
    layout = gpt.compute_target_layout(
        disk_size_bytes=disk_img.stat().st_size,
        sector_size=512,
        p1_start=table.partitions[0].start_lba,
        p1_size=table.partitions[0].size_sectors,
        p2_start=table.partitions[1].start_lba,
        fs_block_size=info.block_size,
        boot_slot_bytes=4 * 1024 * 1024,
        root_slot_bytes=16 * 1024 * 1024,
        safety_margin_bytes=256 * 1024,
    )
    layout_dict = layout.to_dict()
    if new_fs_blocks_override is not None:
        layout_dict["new_fs_blocks"] = new_fs_blocks_override

    state_dir = base / "state"
    state = common.new_initial_state(
        disk_fingerprint=common.fingerprint_from_table(
            disk_img,
            table,
            boot_fs_uuid="ABCD-1234",
            root_fs_uuid=info.uuid,
            root_block_size=info.block_size,
            root_block_count=info.block_count,
        ),
        target_layout=layout_dict,
    )
    state["copies"]["verified"] = True
    for s in (0, 1, 2):
        state["steps"][str(s)] = {"status": "proven"}
    common.StateStore(state_dir).save(state)
    return disk_img, state_dir, info


class TestExitCodeDecodingAndPreShrinkAbort:
    """R8: Every exit code of e2fsck and resize2fs has a named meaning; non-0/1 aborts shrink."""

    @pytest.mark.parametrize(
        ("code", "expected_outcome", "ok_before"),
        [
            (0, "clean", True),
            (1, "corrected", True),
            (2, "corrected_reboot_needed", False),
            (3, "corrected_reboot_needed", False),
            (4, "errors_uncorrected", False),
            (5, "errors_uncorrected", False),
            (8, "operational_error", False),
            (16, "usage_error", False),
            (32, "canceled", False),
            (128, "shared_lib_error", False),
            (-signal.SIGKILL, "killed_by_signal", False),
        ],
    )
    def test_e2fsck_exit_codes_all_named(
        self, code: int, expected_outcome: str, ok_before: bool
    ) -> None:
        _, ext4, _, _, _, _ = _import_modules()
        outcome, flags, _sig = ext4.decode_e2fsck_exit(code)
        assert outcome.value == expected_outcome
        assert len(flags) >= 1
        res = ext4.E2fsckResult(code, outcome, flags, _sig, 0.01, "", "")
        assert res.ok_before_shrink is ok_before

    @pytest.mark.parametrize(
        ("code", "expected_outcome"),
        [
            (0, "ok"),
            (1, "failed"),
            (2, "usage_error"),
            (-signal.SIGKILL, "killed_by_signal"),
            (99, "unknown"),
        ],
    )
    def test_resize2fs_exit_codes_all_named(self, code: int, expected_outcome: str) -> None:
        _, ext4, _, _, _, _ = _import_modules()
        outcome, _sig = ext4.decode_resize2fs_exit(code)
        assert outcome.value == expected_outcome

    @pytest.mark.parametrize("bad_fsck_rc", [2, 4, 8, 16, 32, 128])
    def test_pre_shrink_e2fsck_other_than_clean_or_corrected_ends_without_shrink(
        self, tmp_path: Path, bad_fsck_rc: int
    ) -> None:
        common, ext4, gpt, _, step3, _ = _import_modules()
        ext4_img = _make_populated_ext4_image(tmp_path, size_mib=32)
        disk_img, state_dir, info = _make_mbr_disk_and_state(
            tmp_path, ext4_img, common, gpt, ext4, new_fs_blocks_override=6144
        )
        memroot_dir = tmp_path / "memroot"
        (memroot_dir / "etc").mkdir(parents=True)
        (memroot_dir / "etc/silvasonic-memroot").write_text('{"mode":"shrink"}\n', encoding="utf-8")
        (memroot_dir / "proc").mkdir(parents=True)
        (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")

        resize_called = tmp_path / "resize_called.marker"
        timer_state = tmp_path / "timer_state"
        timer_state.write_text("active", encoding="utf-8")
        fake_bin = tmp_path / "bin"
        _make_fake_bin(
            fake_bin / "systemctl",
            f'if [ "$1" = "stop" ]; then echo inactive > {timer_state}; exit 0; fi\n'
            f'if [ "$1" = "is-active" ]; then cat {timer_state}; '
            f'[ "$(cat {timer_state})" = "active" ] && exit 0 || exit 3; fi\n'
            "exit 0\n",
        )
        _make_fake_bin(fake_bin / "e2fsck", f"exit {bad_fsck_rc}\n")
        _make_fake_bin(fake_bin / "resize2fs", f"touch {resize_called}\nexit 0\n")

        with pytest.raises(common.ConvertError, match="pre-shrink e2fsck"):
            step3.run_step3_execute(
                disk_path=disk_img,
                root_part_path=ext4_img,
                state_dir=state_dir,
                memroot_root=memroot_dir,
                confirm_memroot=True,
                apply=True,
                max_tail_bytes=64 * 1024 * 1024,
                systemctl_bin=str(fake_bin / "systemctl"),
                e2fsck_bin=str(fake_bin / "e2fsck"),
                resize2fs_bin=str(fake_bin / "resize2fs"),
            )
        # resize2fs MUST NOT have been invoked!
        assert not resize_called.exists()
        assert ext4.inspect_ext4(ext4_img).block_count == info.block_count


class TestThinningViaJanitorAnd2GiBGate:
    """R7: Tail files found via FS, recordings removed via Janitor only, 2 GiB refusal gate."""

    def test_thinning_finds_tail_extents_calls_janitor_and_enforces_limit(
        self, tmp_path: Path
    ) -> None:
        from datetime import UTC, datetime

        from silvasonic.core.database.schema import ensure_schema

        common, ext4, _, thinning, _, _ = _import_modules()

        # Build a real ext4 image with a big filler so later recordings land in the tail!
        data_root = tmp_path / "data"
        rec_dir = data_root / "recorder"
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)

        raw_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            ensure_schema(raw_conn)
        finally:
            raw_conn.close()

        eligible_rel = "mic1/data/raw/2026-12-10T10-00-00Z_10s.flac"
        kept_rel = "mic1/data/raw/2026-12-05T10-00-00Z_10s.flac"
        buffer_rel = "mic1/.buffer/raw/2026-12-10T10-01-00Z_10s.flac"
        for rel, payload in (
            (eligible_rel, b"E" * (2 * 1024 * 1024)),
            (kept_rel, b"K" * (512 * 1024)),
            (buffer_rel, b"B" * (256 * 1024)),
        ):
            p = rec_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(payload)

        # Populate DB rows for eligible and kept recordings
        conn = sqlite3.connect(str(db_path))
        mic_id = uuid.uuid4().hex
        now_us = int(datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp() * 1_000_000)
        conn.execute(
            "INSERT INTO microphones (id, hardware_id, name, serial_number, model, "
            "connection_state, enrollment_state, enabled, hardware) "
            "VALUES (?, 'hw1', 'Mic1', 'sn1', 'M1', 'connected', 'enrolled', 1, '{}')",
            (mic_id,),
        )
        for rel, sz in ((eligible_rel, 2 * 1024 * 1024), (kept_rel, 512 * 1024)):
            conn.execute(
                "INSERT INTO recordings (id, started_at, microphone_id, raw_path, processed_path, "
                "duration_s, sample_rate_hz, channels, raw_size_bytes, processed_size_bytes, "
                "analysis_state, clock_synced, time_quality) "
                "VALUES (?, ?, ?, ?, NULL, 10.0, 48000, 1, ?, 0, '{}', 1, 'synced')",
                (uuid.uuid4().hex, now_us, mic_id, rel, sz),
            )
        conn.commit()
        conn.close()

        # Make a real ext4 image mirroring data_root so debugfs finds real tail blocks
        img = tmp_path / "tail.ext4"
        with img.open("wb") as fh:
            fh.truncate(32 * 1024 * 1024)
        subprocess.run(
            ["mkfs.ext4", "-q", "-F", "-b", "4096", "-d", str(data_root), str(img)],
            check=True,
        )
        # Pick a target block count below where the big files were allocated
        low_cutoff = 1600
        tail_in_img = ext4.find_tail_files_in_image(img, low_cutoff, prefix="/recorder")
        assert len(tail_in_img) >= 2

        # Run thinning invoking the real Janitor CLI (sys.executable = project venv python!)
        res = thinning.run_thinning(
            root_part_path=img,
            recordings_dir=rec_dir,
            db_path=db_path,
            new_block_count=low_cutoff,
            keep_paths=[rec_dir / kept_rel],
            janitor_python=sys.executable,
            max_tail_bytes=64 * 1024 * 1024,
            image_recordings_prefix="/recorder",
            apply=True,
        )
        assert res["janitor"]["recordings_deleted"] >= 1
        assert not (rec_dir / eligible_rel).exists()
        assert (rec_dir / kept_rel).exists()
        assert (rec_dir / buffer_rel).exists()

        # Verify DB row for eligible recording is soft-deleted (no row points at a missing file!)
        chk = sqlite3.connect(str(db_path))
        try:
            row = chk.execute(
                "SELECT deleted_at, deletion_reason FROM recordings WHERE raw_path = ?",
                (eligible_rel,),
            ).fetchone()
            assert row is not None and row[0] is not None and row[1] == "retention"
            kept_row = chk.execute(
                "SELECT deleted_at FROM recordings WHERE raw_path = ?", (kept_rel,)
            ).fetchone()
            assert kept_row is not None and kept_row[0] is None
        finally:
            chk.close()

        # Refusal gate: when bitmap tail bytes exceed max_tail_bytes -> refuses!
        tail_info = ext4.inspect_ext4(img, new_block_count=low_cutoff)
        assert tail_info.used_blocks_behind_target > 0
        with pytest.raises(common.PreconditionError, match="tail"):
            thinning.assert_tail_within_limit(
                img,
                new_block_count=low_cutoff,
                max_tail_bytes=1024,  # tiny limit -> must refuse!
            )


class TestStep3TimerOrderRealShrinkAndSigkill:
    """R4, R8, R11: Timer stopped last before first write, real ext4 shrink, and real SIGKILL."""

    def test_step3_stops_timer_before_first_write_refuses_if_still_active_and_reboots(
        self, tmp_path: Path
    ) -> None:
        common, ext4, gpt, _, step3, _ = _import_modules()
        ext4_img = _make_populated_ext4_image(
            tmp_path,
            size_mib=48,
            files={"var/lib/silvasonic/hello.txt": b"HELLO" * 4096},
        )
        disk_img, state_dir, _ = _make_mbr_disk_and_state(
            tmp_path, ext4_img, common, gpt, ext4, new_fs_blocks_override=8192
        )
        memroot_dir = tmp_path / "memroot"
        (memroot_dir / "etc").mkdir(parents=True)
        (memroot_dir / "etc/silvasonic-memroot").write_text('{"mode":"shrink"}\n', encoding="utf-8")
        (memroot_dir / "proc").mkdir(parents=True)
        (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")

        log_file = tmp_path / "order_log.jsonl"
        log_helper = tmp_path / "log_cmd.py"
        log_helper.write_text(
            "import json, sys\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        timer_state = tmp_path / "timer_state"
        timer_state.write_text("active", encoding="utf-8")
        fake_bin = tmp_path / "bin"
        real_e2fsck = shutil.which("e2fsck")
        real_resize2fs = shutil.which("resize2fs")
        assert real_e2fsck and real_resize2fs

        # Case A: fake systemctl refuses to stop timer -> tool MUST refuse to write!
        _make_fake_bin(
            fake_bin / "systemctl_stuck",
            f'{sys.executable} {log_helper} systemctl "$@"\n'
            'if [ "$1" = "is-active" ]; then echo active; exit 0; fi\n'
            "exit 0\n",
        )
        _make_fake_bin(
            fake_bin / "e2fsck",
            f'{sys.executable} {log_helper} e2fsck "$@"\nexec {real_e2fsck} "$@"\n',
        )
        _make_fake_bin(
            fake_bin / "resize2fs",
            f'{sys.executable} {log_helper} resize2fs "$@"\nexec {real_resize2fs} "$@"\n',
        )

        with pytest.raises(common.PreconditionError, match="still active"):
            step3.run_step3_execute(
                disk_path=disk_img,
                root_part_path=ext4_img,
                state_dir=state_dir,
                memroot_root=memroot_dir,
                confirm_memroot=True,
                apply=True,
                max_tail_bytes=64 * 1024 * 1024,
                systemctl_bin=str(fake_bin / "systemctl_stuck"),
                e2fsck_bin=str(fake_bin / "e2fsck"),
                resize2fs_bin=str(fake_bin / "resize2fs"),
            )
        stuck_calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        assert not any(c[0] in ("e2fsck", "resize2fs") for c in stuck_calls)

        # Case B: working fake systemctl -> proves exact order:
        # stop timer -> verify inactive -> pre e2fsck -> resize2fs -> post e2fsck -> reboot!
        log_file.unlink()
        _make_fake_bin(
            fake_bin / "systemctl",
            f'{sys.executable} {log_helper} systemctl "$@"\n'
            f'if [ "$1" = "stop" ]; then echo inactive > {timer_state}; exit 0; fi\n'
            f'if [ "$1" = "is-active" ]; then cat {timer_state}; '
            f'[ "$(cat {timer_state})" = "active" ] && exit 0 || exit 3; fi\n'
            "exit 0\n",
        )

        res = step3.run_step3_execute(
            disk_path=disk_img,
            root_part_path=ext4_img,
            state_dir=state_dir,
            memroot_root=memroot_dir,
            confirm_memroot=True,
            apply=True,
            max_tail_bytes=64 * 1024 * 1024,
            systemctl_bin=str(fake_bin / "systemctl"),
            e2fsck_bin=str(fake_bin / "e2fsck"),
            resize2fs_bin=str(fake_bin / "resize2fs"),
        )
        assert res["status"] == "proven"
        assert ext4.inspect_ext4(ext4_img).block_count == 8192

        calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        stop_idx = next(
            i for i, c in enumerate(calls) if c[:2] == ["systemctl", "stop"] and "deadman" in c[2]
        )
        first_write_idx = next(i for i, c in enumerate(calls) if c[0] in ("e2fsck", "resize2fs"))
        resize_idx = next(i for i, c in enumerate(calls) if c[0] == "resize2fs")
        reboot_idx = next(i for i, c in enumerate(calls) if c[:2] == ["systemctl", "reboot"])
        assert stop_idx < first_write_idx < resize_idx < reboot_idx

    def test_real_sigkill_of_resize2fs_at_several_moments_reports_fsck_findings(
        self, tmp_path: Path
    ) -> None:
        """R11 / M5: Real SIGKILL of resize2fs mid-move with real tail blocks; report e2fsck."""
        _, ext4, _, _, _, _ = _import_modules()
        # Allocate 30 MiB of front files + 45 MiB of tail files inside a 96 MiB ext4 image,
        # then remove the front files via debugfs so >20 MiB of real file blocks sit past 56 MiB!
        files: dict[str, bytes] = {}
        for i in range(30):
            files[f"front_{i:02d}.bin"] = os.urandom(1024 * 1024)
        for i in range(45):
            files[f"tail_{i:02d}.bin"] = os.urandom(1024 * 1024)
        master_img = _make_populated_ext4_image(tmp_path / "master", size_mib=96, files=files)
        rm_cmds = "\n".join(f"rm /front_{i:02d}.bin" for i in range(30)) + "\n"
        subprocess.run(
            ["debugfs", "-w", str(master_img)],
            input=rm_cmds,
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        target_blocks = 14_336  # 56 MiB
        before_info = ext4.inspect_ext4(master_img, new_block_count=target_blocks)
        assert before_info.used_blocks_behind_target >= 5000, (
            f"expected >= 5000 tail blocks to relocate, got {before_info.used_blocks_behind_target}"
        )
        master_bytes = master_img.read_bytes()

        # Measure real baseline shrink duration so kill fractions land inside relocation
        timing_img = tmp_path / "timing.ext4"
        timing_img.write_bytes(master_bytes)
        assert ext4.run_e2fsck(timing_img, read_only=False, force=True, preen=True).ok_before_shrink
        t0 = time.monotonic()
        base_res = ext4.run_resize2fs(timing_img, new_blocks=target_blocks)
        baseline_s = max(0.01, time.monotonic() - t0)
        assert base_res.returncode == 0

        fractions = (0.15, 0.4, 0.7, 0.85)
        observed_reports: list[dict[str, Any]] = []
        for idx, frac in enumerate(fractions):
            img = tmp_path / f"sigkill_{idx}.ext4"
            # The baseline is one measurement on a machine that does other work: a run that
            # was faster is over before the signal. Halve the delay until the signal hits.
            delay_s = max(0.004, baseline_s * frac)
            for _attempt in range(8):
                img.write_bytes(master_bytes)
                assert ext4.run_e2fsck(
                    img, read_only=False, force=True, preen=True
                ).ok_before_shrink

                proc = subprocess.Popen(
                    ["resize2fs", str(img), str(target_blocks)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                time.sleep(delay_s)
                if proc.poll() is None:
                    os.kill(proc.pid, signal.SIGKILL)
                stdout, stderr = proc.communicate(timeout=15)
                if proc.returncode == -signal.SIGKILL:
                    break
                delay_s /= 2
            outcome, sig = ext4.decode_resize2fs_exit(proc.returncode)

            # Inspect the resulting image read-only with e2fsck -n -f and report findings openly
            check_res = ext4.run_e2fsck(img, read_only=True, force=True)
            try:
                after_blocks: int | str = ext4.inspect_ext4(img).block_count
            except Exception as exc:  # pragma: no cover - corrupted superblock path
                after_blocks = f"unreadable:{exc}"
            report = {
                "fraction": frac,
                "delay_s": round(delay_s, 4),
                "resize2fs_rc": proc.returncode,
                "resize2fs_outcome": outcome.value,
                "signal": sig,
                "after_block_count": after_blocks,
                "post_kill_e2fsck": ext4.summarize_e2fsck_result(check_res),
                "e2fsck_stdout_tail": check_res.stdout.splitlines()[-5:],
                "stdout_len": len(stdout),
                "stderr_len": len(stderr),
            }
            observed_reports.append(report)
            assert report["resize2fs_outcome"] in ("killed_by_signal", "ok")
            assert report["post_kill_e2fsck"]["outcome"] in {o.value for o in ext4.E2fsckOutcome}

        print("REAL_SIGKILL_RESIZE2FS_REPORT=" + json.dumps(observed_reports, sort_keys=True))
        # At least one moment MUST have actually killed resize2fs with SIGKILL!
        assert any(r["signal"] == "SIGKILL" for r in observed_reports), (
            f"expected at least one real SIGKILL across {fractions}: {observed_reports}"
        )

    def test_m2_step3_detaches_resize2fs_from_sigint_and_arms_fallback_reboot_guard(
        self, tmp_path: Path
    ) -> None:
        """M2: Ctrl-C (SIGINT to group) cannot kill resize2fs; fallback reboot timer armed."""
        common, ext4, gpt, _, _, _ = _import_modules()
        ext4_img = _make_populated_ext4_image(
            tmp_path,
            size_mib=48,
            files={"var/lib/silvasonic/hello.txt": b"HELLO" * 2048},
        )
        disk_img, state_dir, _ = _make_mbr_disk_and_state(
            tmp_path, ext4_img, common, gpt, ext4, new_fs_blocks_override=8192
        )
        memroot_dir = tmp_path / "memroot"
        (memroot_dir / "etc").mkdir(parents=True)
        (memroot_dir / "etc/silvasonic-memroot").write_text('{"mode":"shrink"}\n', encoding="utf-8")
        (memroot_dir / "proc").mkdir(parents=True)
        (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")

        log_file = tmp_path / "m2_order.jsonl"
        log_helper = tmp_path / "log_cmd.py"
        log_helper.write_text(
            "import json, sys\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        timer_state = tmp_path / "timer_state"
        timer_state.write_text("active", encoding="utf-8")
        r2fs_started = tmp_path / "r2fs_started.txt"
        r2fs_done = tmp_path / "r2fs_done.txt"
        fake_bin = tmp_path / "bin"
        real_e2fsck = shutil.which("e2fsck")
        real_resize2fs = shutil.which("resize2fs")
        assert real_e2fsck and real_resize2fs

        _make_fake_bin(
            fake_bin / "systemctl",
            f'{sys.executable} {log_helper} systemctl "$@"\n'
            f'if [ "$1" = "stop" ]; then echo inactive > {timer_state}; exit 0; fi\n'
            f'if [ "$1" = "is-active" ]; then cat {timer_state}; '
            f'[ "$(cat {timer_state})" = "active" ] && exit 0 || exit 3; fi\n'
            "exit 0\n",
        )
        _make_fake_bin(
            fake_bin / "systemd-run",
            f'{sys.executable} {log_helper} systemd-run "$@"\nexit 0\n',
        )
        _make_fake_bin(
            fake_bin / "e2fsck",
            f'{sys.executable} {log_helper} e2fsck "$@"\nexec {real_e2fsck} "$@"\n',
        )
        # Fake resize2fs records its PID/PGID, sleeps 0.35s so parent receives SIGINT, then runs.
        # The record is renamed into place: a reader that sees the file sees its content.
        record_pgid = (
            f"import os, pathlib; "
            f"part = pathlib.Path({str(r2fs_started) + '.part'!r}); "
            f"part.write_text(f'{{os.getpid()}} {{os.getpgrp()}}'); "
            f"part.replace({str(r2fs_started)!r})"
        )
        _make_fake_bin(
            fake_bin / "resize2fs",
            f'{sys.executable} {log_helper} resize2fs "$@"\n'
            f'{sys.executable} -c "{record_pgid}"\n'
            "sleep 0.35\n"
            f'{real_resize2fs} "$@"\n'
            "rc=$?\n"
            f'echo "$rc" > {r2fs_done}\n'
            "exit $rc\n",
        )

        driver = tmp_path / "run_step3_driver.py"
        driver.write_text(
            "import json, sys\n"
            f"sys.path.insert(0, {str(CONVERT_DIR)!r})\n"
            "from pathlib import Path\n"
            "from _convert import step3\n"
            "res = step3.run_step3_execute(\n"
            f"    disk_path=Path({str(disk_img)!r}),\n"
            f"    root_part_path=Path({str(ext4_img)!r}),\n"
            f"    state_dir=Path({str(state_dir)!r}),\n"
            f"    memroot_root=Path({str(memroot_dir)!r}),\n"
            "    confirm_memroot=True,\n"
            "    apply=True,\n"
            f"    max_tail_bytes={64 * 1024 * 1024},\n"
            f"    systemctl_bin={str(fake_bin / 'systemctl')!r},\n"
            f"    systemd_run_bin={str(fake_bin / 'systemd-run')!r},\n"
            f"    e2fsck_bin={str(fake_bin / 'e2fsck')!r},\n"
            f"    resize2fs_bin={str(fake_bin / 'resize2fs')!r},\n"
            ")\n"
            "print(json.dumps(res))\n",
            encoding="utf-8",
        )

        # Spawn driver in its own process group so sending SIGINT simulates operator Ctrl-C!
        proc = subprocess.Popen(
            [sys.executable, str(driver)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + 10.0
        while not r2fs_started.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        assert r2fs_started.exists(), f"resize2fs never started: {proc.communicate()}"
        _rpid, rpgid = map(int, r2fs_started.read_text(encoding="utf-8").split())
        # resize2fs MUST be in its own detached session/process group!
        assert rpgid != proc.pid

        # Send SIGINT to the operator's foreground process group (driver's group)
        os.killpg(proc.pid, signal.SIGINT)
        _stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"driver died on SIGINT: rc={proc.returncode} stderr={stderr}"
        assert r2fs_done.exists() and r2fs_done.read_text(encoding="utf-8").strip() == "0"
        assert ext4.inspect_ext4(ext4_img).block_count == 8192

        # Fallback reboot timer MUST have been armed via systemd-run BEFORE stopping dead-man timer
        calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
        guard_idx = next(
            (i for i, c in enumerate(calls) if c[0] == "systemd-run" and "reboot" in " ".join(c)),
            None,
        )
        stop_idx = next(
            i for i, c in enumerate(calls) if c[:2] == ["systemctl", "stop"] and "deadman" in c[2]
        )
        assert guard_idx is not None and guard_idx < stop_idx

    def test_m5_fiemap_mounted_thinning_branch_works_on_real_files(self, tmp_path: Path) -> None:
        """M5: Exercise the real FIEMAP mounted code path (the one the CLI actually takes)."""
        from datetime import UTC, datetime

        from silvasonic.core.database.schema import ensure_schema

        _, ext4, _, thinning, _, _ = _import_modules()

        data_root = tmp_path / "data"
        rec_dir = data_root / "recorder"
        db_path = data_root / "database" / "silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        raw_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            ensure_schema(raw_conn)
        finally:
            raw_conn.close()

        eligible_rel = "mic1/data/raw/2026-12-10T10-00-00Z_10s.flac"
        kept_rel = "mic1/data/raw/2026-12-05T10-00-00Z_10s.flac"
        buffer_rel = "mic1/.buffer/raw/2026-12-10T10-01-00Z_10s.flac"
        for rel, payload in (
            (eligible_rel, os.urandom(64 * 1024)),
            (kept_rel, os.urandom(32 * 1024)),
            (buffer_rel, os.urandom(32 * 1024)),
        ):
            p = rec_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(payload)

        # 1. Direct FIEMAP ioctl on a real file
        exts = ext4.file_extents_fiemap(rec_dir / eligible_rel)
        assert len(exts) >= 1
        assert sum(length for _phys, length in exts) >= 64 * 1024

        # 2. find_tail_files_mounted with cutoff below and above real physical extents
        max_phys_end = max(phys + length for phys, length in exts)
        found_low = ext4.find_tail_files_mounted(rec_dir, new_end_bytes=0)
        assert (rec_dir / eligible_rel) in found_low
        found_high = ext4.find_tail_files_mounted(
            rec_dir, new_end_bytes=max_phys_end + 1024 * 1024 * 1024
        )
        assert (rec_dir / eligible_rel) not in found_high

        # 3. Full thinning.run_thinning via mounted FIEMAP branch (image_recordings_prefix=None)
        conn = sqlite3.connect(str(db_path))
        mic_id = uuid.uuid4().hex
        now_us = int(datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp() * 1_000_000)
        conn.execute(
            "INSERT INTO microphones (id, hardware_id, name, serial_number, model, "
            "connection_state, enrollment_state, enabled, hardware) "
            "VALUES (?, 'hw1', 'Mic1', 'sn1', 'M1', 'connected', 'enrolled', 1, '{}')",
            (mic_id,),
        )
        for rel, sz in ((eligible_rel, 64 * 1024), (kept_rel, 32 * 1024)):
            conn.execute(
                "INSERT INTO recordings (id, started_at, microphone_id, raw_path, processed_path, "
                "duration_s, sample_rate_hz, channels, raw_size_bytes, processed_size_bytes, "
                "analysis_state, clock_synced, time_quality) "
                "VALUES (?, ?, ?, ?, NULL, 10.0, 48000, 1, ?, 0, '{}', 1, 'synced')",
                (uuid.uuid4().hex, now_us, mic_id, rel, sz),
            )
        conn.commit()
        conn.close()

        dummy_img = _make_populated_ext4_image(tmp_path / "img", size_mib=32)
        res = thinning.run_thinning(
            root_part_path=dummy_img,
            recordings_dir=rec_dir,
            db_path=db_path,
            new_block_count=1,  # 4096 B < real physical extent offset -> FIEMAP selects files!
            keep_paths=[rec_dir / kept_rel],
            janitor_python=sys.executable,
            max_tail_bytes=64 * 1024 * 1024,
            image_recordings_prefix=None,
            apply=True,
        )
        assert res["tail_files_found"] >= 2
        assert res["janitor"]["recordings_deleted"] == 1
        assert not (rec_dir / eligible_rel).exists()
        assert (rec_dir / kept_rel).exists()
        assert (rec_dir / buffer_rel).exists()

    def test_r11_thinning_and_step3_rollback_kill_hook_sweeps(self, tmp_path: Path) -> None:
        """R11: Kill-hook sweeps for thinning and step3-rollback."""
        from datetime import UTC, datetime

        from silvasonic.core.database.schema import ensure_schema

        common, ext4, gpt, thinning, step3, _ = _import_modules()

        # Part 1: thinning kill-hook sweep
        def _prep_thin(base: Path) -> tuple[Path, Path, Path]:
            rec_dir = base / "recorder"
            db_path = base / "database" / "silvasonic.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            raw_conn = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                ensure_schema(raw_conn)
            finally:
                raw_conn.close()
            rel = "mic1/data/raw/2026-12-10T10-00-00Z_10s.flac"
            p = rec_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(os.urandom(32 * 1024))
            conn = sqlite3.connect(str(db_path))
            mic_id = uuid.uuid4().hex
            now_us = int(datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp() * 1_000_000)
            conn.execute(
                "INSERT INTO microphones (id, hardware_id, name, serial_number, model, "
                "connection_state, enrollment_state, enabled, hardware) "
                "VALUES (?, 'hw1', 'Mic1', 'sn1', 'M1', 'connected', 'enrolled', 1, '{}')",
                (mic_id,),
            )
            conn.execute(
                "INSERT INTO recordings (id, started_at, microphone_id, raw_path, processed_path, "
                "duration_s, sample_rate_hz, channels, raw_size_bytes, processed_size_bytes, "
                "analysis_state, clock_synced, time_quality) "
                "VALUES (?, ?, ?, ?, NULL, 10.0, 48000, 1, ?, 0, '{}', 1, 'synced')",
                (uuid.uuid4().hex, now_us, mic_id, rel, 32 * 1024),
            )
            conn.commit()
            conn.close()
            img = _make_populated_ext4_image(base / "img", size_mib=32)
            return img, rec_dir, db_path

        img0, rec0, db0 = _prep_thin(tmp_path / "thin_all")
        thin_pts: list[str] = []
        thinning.run_thinning(
            root_part_path=img0,
            recordings_dir=rec0,
            db_path=db0,
            new_block_count=1,
            janitor_python=sys.executable,
            max_tail_bytes=64 * 1024 * 1024,
            apply=True,
            hook=thin_pts.append,
        )
        assert len(thin_pts) >= 2
        for idx, pt in enumerate(thin_pts):
            img_k, rec_k, db_k = _prep_thin(tmp_path / f"thin_k_{idx}")

            def _kill_t(name: str, target: str = pt) -> None:
                if name == target:
                    raise common.SimulatedKillError(name)

            with pytest.raises(common.SimulatedKillError):
                thinning.run_thinning(
                    root_part_path=img_k,
                    recordings_dir=rec_k,
                    db_path=db_k,
                    new_block_count=1,
                    janitor_python=sys.executable,
                    max_tail_bytes=64 * 1024 * 1024,
                    apply=True,
                    hook=_kill_t,
                )
            # Re-run cleanly succeeds
            res = thinning.run_thinning(
                root_part_path=img_k,
                recordings_dir=rec_k,
                db_path=db_k,
                new_block_count=1,
                janitor_python=sys.executable,
                max_tail_bytes=64 * 1024 * 1024,
                apply=True,
            )
            assert res["status"] == "thinned"

        # Part 2: step3-rollback kill-hook sweep
        master_img = _make_populated_ext4_image(tmp_path / "rb_master", size_mib=48)
        assert ext4.run_e2fsck(master_img, read_only=False, force=True, preen=True).ok_before_shrink
        assert ext4.run_resize2fs(master_img, new_blocks=8192).returncode == 0
        shrunk_bytes = master_img.read_bytes()

        def _prep_rb(base: Path) -> tuple[Path, Path]:
            base.mkdir(parents=True, exist_ok=True)
            img = base / "root_part.ext4"
            img.write_bytes(shrunk_bytes)
            # A real partition stays 48 MiB after shrinking ext4 to 32 MiB inside it
            os.truncate(img, 48 * 1024 * 1024)
            _d, sd, _i = _make_mbr_disk_and_state(
                base, img, common, gpt, ext4, new_fs_blocks_override=8192
            )
            st = common.StateStore(sd).load()
            st["steps"]["3"] = {"status": "proven"}
            common.StateStore(sd).save(st)
            return img, sd

        img_a, sd_a = _prep_rb(tmp_path / "rb_all")
        rb_pts: list[str] = []
        rb_res = step3.run_step3_rollback(
            root_part_path=img_a, state_dir=sd_a, apply=True, hook=rb_pts.append
        )
        assert rb_res["status"] == "rolled_back"
        assert rb_res["blocks_after"] == 12_288
        assert len(rb_pts) >= 4
        for idx, pt in enumerate(rb_pts):
            img_k, sd_k = _prep_rb(tmp_path / f"rb_k_{idx}")

            def _kill_rb(name: str, target: str = pt) -> None:
                if name == target:
                    raise common.SimulatedKillError(name)

            with pytest.raises(common.SimulatedKillError):
                step3.run_step3_rollback(
                    root_part_path=img_k, state_dir=sd_k, apply=True, hook=_kill_rb
                )
            res = step3.run_step3_rollback(root_part_path=img_k, state_dir=sd_k, apply=True)
            assert res["status"] == "rolled_back"
            assert res["blocks_after"] == 12_288

    def test_r2_m3_step3_rollback_refuses_live_gpt_even_when_step5_not_recorded(
        self, tmp_path: Path
    ) -> None:
        """Review 2 M3: step3-rollback checks live disk table and refuses while GPT is on disk."""
        common, ext4, gpt, _, step3, _ = _import_modules()
        ext4_img = _make_populated_ext4_image(tmp_path / "e", size_mib=32, files={"a": b"x"})
        disk_img, state_dir, _ = _make_mbr_disk_and_state(
            tmp_path, ext4_img, common, gpt, ext4, new_fs_blocks_override=6144
        )
        # Simulate step 5 killed right after protective MBR write (before state.save()):
        # disk holds GPT, while state["steps"] has no step 5 entry!
        layout = gpt.TargetLayout.from_dict(common.StateStore(state_dir).load()["target_layout"])
        gpt.write_gpt_in_order(disk_img, layout, gpt.generate_gpt_identifiers(6))
        assert gpt.parse_disk_table(disk_img).table_type == "gpt"

        with pytest.raises(common.PreconditionError, match="gpt"):
            step3.run_step3_rollback(root_part_path=ext4_img, state_dir=state_dir, apply=False)

    def test_r2_l2_step3_prepare_preview_succeeds_before_thinning_above_2gib(
        self, tmp_path: Path
    ) -> None:
        """Review 2 L2: step3 --phase prepare dry-run prints plan even when tail > max_tail."""
        common, ext4, gpt, _, step3, _ = _import_modules()
        img = _make_populated_ext4_image(
            tmp_path, size_mib=48, files={f"f{i}.bin": b"\x55" * 1024 * 1024 for i in range(30)}
        )
        disk, state_dir, _ = _make_mbr_disk_and_state(
            tmp_path, img, common, gpt, ext4, new_fs_blocks_override=2048
        )
        root = tmp_path / "root"
        (root / "var/lib/silvasonic/recorder").mkdir(parents=True)
        # Provide minimal programs under root so memroot dry-run preview succeeds
        for rel in (
            "usr/lib/systemd/systemd",
            "usr/bin/systemctl",
            "usr/sbin/NetworkManager",
            "usr/sbin/sshd",
            "usr/sbin/e2fsck",
            "usr/sbin/resize2fs",
            "usr/sbin/dumpe2fs",
            "usr/bin/python3",
            "usr/bin/sh",
        ):
            _make_fake_bin(root / rel, "exit 0\n")

        res = step3.run_step3_prepare(
            root=root,
            disk_path=disk,
            root_part_path=img,
            state_dir=state_dir,
            convert_src_dir=CONVERT_DIR,
            nextroot=tmp_path / "nr",
            max_tail_bytes=4096,
            apply=False,
            trigger_soft_reboot=False,
        )
        assert res["status"] == "dry_run"
        assert res["tail_check"]["exceeds_limit"] is True

        # With --apply and --skip-thinning, the 2 GiB gate MUST still refuse!
        with pytest.raises(common.PreconditionError, match="tail"):
            step3.run_step3_prepare(
                root=root,
                disk_path=disk,
                root_part_path=img,
                state_dir=state_dir,
                convert_src_dir=CONVERT_DIR,
                nextroot=tmp_path / "nr",
                max_tail_bytes=4096,
                skip_thinning=True,
                apply=True,
                trigger_soft_reboot=False,
            )

    def test_r3_m1_l1_thinning_validates_keep_paths_and_uses_runuser_as_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 3 M1/L1: validate --keep (typo & root-relative) and invoke Janitor via runuser."""
        from datetime import UTC, datetime

        from silvasonic.core.database.schema import ensure_schema

        common, _ext4, _, thinning, _, _ = _import_modules()
        root = tmp_path / "root"
        data_root = root / "var/lib/silvasonic"
        rec_dir = data_root / "recorder"
        db_path = data_root / "database/silvasonic.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        raw_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            ensure_schema(raw_conn)
        finally:
            raw_conn.close()

        eligible_rel = "mic1/data/raw/2026-12-10T10-00-00Z_10s.flac"
        kept_rel = "mic1/data/raw/2026-12-05T10-00-00Z_10s.flac"
        for rel, sz in ((eligible_rel, 64 * 1024), (kept_rel, 32 * 1024)):
            p = rec_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(os.urandom(sz))
        conn = sqlite3.connect(str(db_path))
        mic_id = uuid.uuid4().hex
        now_us = int(datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp() * 1_000_000)
        conn.execute(
            "INSERT INTO microphones (id, hardware_id, name, serial_number, model, "
            "connection_state, enrollment_state, enabled, hardware) "
            "VALUES (?, 'hw1', 'Mic1', 'sn1', 'M1', 'connected', 'enrolled', 1, '{}')",
            (mic_id,),
        )
        for rel, sz in ((eligible_rel, 64 * 1024), (kept_rel, 32 * 1024)):
            conn.execute(
                "INSERT INTO recordings (id, started_at, microphone_id, raw_path, processed_path, "
                "duration_s, sample_rate_hz, channels, raw_size_bytes, processed_size_bytes, "
                "analysis_state, clock_synced, time_quality) "
                "VALUES (?, ?, ?, ?, NULL, 10.0, 48000, 1, ?, 0, '{}', 1, 'synced')",
                (uuid.uuid4().hex, now_us, mic_id, rel, sz),
            )
        conn.commit()
        conn.close()
        dummy_img = _make_populated_ext4_image(tmp_path / "img", size_mib=32)

        # M1a: typo absolute --keep MUST raise PreconditionError BEFORE deleting anything
        with pytest.raises(common.PreconditionError, match="--keep"):
            thinning.run_thinning(
                root_part_path=dummy_img,
                recordings_dir=rec_dir,
                db_path=db_path,
                new_block_count=1,
                keep_paths=[rec_dir / "mic1/data/raw/2026-12-5"],
                janitor_python=sys.executable,
                max_tail_bytes=64 * 1024 * 1024,
                root=root,
                apply=True,
            )
        assert (rec_dir / kept_rel).exists()
        assert (rec_dir / eligible_rel).exists()

        # M1b: root-relative --keep (exact form `copies` accepts) resolves against root and
        # preserves the 5 December recording!
        # L1: when running as root (geteuid() == 0), Janitor is invoked via `runuser -u <db_owner>`
        runuser_log = tmp_path / "runuser.jsonl"
        fake_runuser = _make_fake_bin(
            tmp_path / "bin/runuser",
            f'{sys.executable} -c "import json, sys; '
            f"open({str(runuser_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\" \"$@\"\n"
            # Strip `-u <user> --` and exec the real command in this unprivileged test
            'shift 3\nexec "$@"\n',
        )
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        res = thinning.run_thinning(
            root_part_path=dummy_img,
            recordings_dir=rec_dir,
            db_path=db_path,
            new_block_count=1,
            keep_paths=[Path(f"var/lib/silvasonic/recorder/{kept_rel}")],
            janitor_python=sys.executable,
            max_tail_bytes=64 * 1024 * 1024,
            root=root,
            runuser_bin=str(fake_runuser),
            apply=True,
        )
        assert res["janitor"]["recordings_deleted"] == 1
        assert not (rec_dir / eligible_rel).exists()
        assert (rec_dir / kept_rel).exists()
        logged = [json.loads(ln) for ln in runuser_log.read_text(encoding="utf-8").splitlines()]
        assert len(logged) == 1
        assert logged[0][0] == "-u" and logged[0][2] == "--"
        assert logged[0][3] == sys.executable

    def test_r3_m2_l2_l5_step3_confirm_requires_clean_proof_scales_guard_and_persists_elapsed(
        self, tmp_path: Path
    ) -> None:
        """Review 3 M2/L2/L5: failed post-e2fsck blocks confirm, stdout reported, guard scales."""
        common, ext4, gpt, _, step3, _ = _import_modules()
        ext4_img = _make_populated_ext4_image(
            tmp_path, size_mib=48, files={"var/lib/silvasonic/hello.txt": b"HELLO" * 4096}
        )
        disk_img, state_dir, _ = _make_mbr_disk_and_state(
            tmp_path, ext4_img, common, gpt, ext4, new_fs_blocks_override=8192
        )
        # Seed step 0 fsck_ro_elapsed_s = 600s (10 min) -> derived guard > 120 min (L2)!
        st = common.StateStore(state_dir).load()
        st["steps"]["0"]["fsck_ro_elapsed_s"] = 600.0
        st["step3_pending"] = {"nonce": "a" * 64, "target_blocks": 8192}
        common.StateStore(state_dir).save(st)

        # L2: verify guard minutes scales from fsck_ro_elapsed_s
        derived_min = step3.compute_fallback_reboot_minutes(st)
        assert derived_min > 120

        memroot_dir = tmp_path / "memroot"
        (memroot_dir / "etc").mkdir(parents=True)
        (memroot_dir / "etc/silvasonic-memroot").write_text('{"mode":"shrink"}\n', encoding="utf-8")
        (memroot_dir / "proc").mkdir(parents=True)
        (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")
        timer_state = tmp_path / "timer_state"
        timer_state.write_text("active", encoding="utf-8")
        counter = tmp_path / "fsck_count"
        fake_bin = tmp_path / "bin"
        real_e2fsck = shutil.which("e2fsck")
        assert real_e2fsck is not None

        _make_fake_bin(
            fake_bin / "systemctl",
            f'if [ "$1" = "stop" ]; then echo inactive > {timer_state}; exit 0; fi\n'
            f'if [ "$1" = "is-active" ]; then cat {timer_state}; '
            f'[ "$(cat {timer_state})" = "active" ] && exit 0 || exit 3; fi\n'
            "exit 0\n",
        )
        # First call (pre-shrink) runs real e2fsck; second call (post-shrink) fails with rc=4
        _make_fake_bin(
            fake_bin / "e2fsck",
            f"n=$(cat {counter} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {counter}\n"
            'if [ "$n" -ge 2 ]; then echo "Inode 12 has corrupt extent tree"; exit 4; fi\n'
            f'exec {real_e2fsck} "$@"\n',
        )

        # M2a: failure surfaces post-e2fsck stdout openly in the error message
        with pytest.raises(common.ConvertError, match="Inode 12 has corrupt extent tree"):
            step3.run_step3_execute(
                disk_path=disk_img,
                root_part_path=ext4_img,
                state_dir=state_dir,
                memroot_root=memroot_dir,
                confirm_memroot=True,
                apply=True,
                max_tail_bytes=64 * 1024 * 1024,
                systemctl_bin=str(fake_bin / "systemctl"),
                e2fsck_bin=str(fake_bin / "e2fsck"),
                trigger_reboot=False,
            )

        # M2b: host confirm WITHOUT a clean proof token MUST refuse (never mark proven!)
        with pytest.raises(common.PreconditionError, match="proof"):
            step3.run_step3_confirm(
                disk_path=disk_img,
                root_part_path=ext4_img,
                state_dir=state_dir,
                apply=True,
            )
        assert common.StateStore(state_dir).load()["steps"].get("3", {}).get("status") != "proven"

        # M2c: host confirm with a wrong proof token MUST also refuse
        with pytest.raises(common.PreconditionError, match="proof"):
            step3.run_step3_confirm(
                disk_path=disk_img,
                root_part_path=ext4_img,
                state_dir=state_dir,
                proof_token="0" * 64,
                apply=True,
            )

    def test_a_finished_size_is_accepted_only_from_a_prepared_shrink(self) -> None:
        """Without step 3 behind it a different size is a different disk."""
        common, _, _, _, step3, _ = _import_modules()
        state = {"disk_fingerprint": {"root_fs_uuid": "u", "root_block_count": 9000}}
        shrunk = {"root_fs_uuid": "u", "root_block_count": 8192}
        with pytest.raises(common.FingerprintMismatchError, match="root_block_count"):
            step3.verify_disk_for_shrink(state, shrunk, 8192)
        prepared = {**state, "step3_pending": {"nonce": "n"}}
        step3.verify_disk_for_shrink(prepared, shrunk, 8192)
        for other in ({**shrunk, "root_block_count": 8000}, {**shrunk, "root_fs_uuid": "v"}):
            with pytest.raises(common.FingerprintMismatchError):
                step3.verify_disk_for_shrink(prepared, other, 8192)

    def test_step3_kill_hook_every_write_point(self, tmp_path: Path) -> None:
        """R11: Kill at EVERY visited kill point of step 3 execute (100% coverage)."""
        common, ext4, gpt, _, step3, _ = _import_modules()
        master_img = _make_populated_ext4_image(
            tmp_path / "master",
            size_mib=48,
            files={"var/lib/silvasonic/sample.txt": b"SAMPLE" * 1024},
        )
        master_bytes = master_img.read_bytes()

        def _prep_run(run_dir: Path) -> tuple[Path, Path, Path, Path, Path]:
            run_dir.mkdir(parents=True, exist_ok=True)
            img = run_dir / "root_part.ext4"
            img.write_bytes(master_bytes)
            disk_img, state_dir, _ = _make_mbr_disk_and_state(
                run_dir, img, common, gpt, ext4, new_fs_blocks_override=8192
            )
            memroot_dir = run_dir / "memroot"
            (memroot_dir / "etc").mkdir(parents=True)
            (memroot_dir / "etc/silvasonic-memroot").write_text(
                '{"mode":"shrink"}\n', encoding="utf-8"
            )
            (memroot_dir / "proc").mkdir(parents=True)
            (memroot_dir / "proc/mounts").write_text("tmpfs / tmpfs rw 0 0\n", encoding="utf-8")
            timer_st = run_dir / "timer_state"
            timer_st.write_text("active", encoding="utf-8")
            sc = _make_fake_bin(
                run_dir / "bin/systemctl",
                f'if [ "$1" = "stop" ]; then echo inactive > {timer_st}; exit 0; fi\n'
                f'if [ "$1" = "is-active" ]; then cat {timer_st}; '
                f'[ "$(cat {timer_st})" = "active" ] && exit 0 || exit 3; fi\n'
                "exit 0\n",
            )
            return disk_img, img, state_dir, memroot_dir, sc

        # Collect ALL kill points visited on a clean run
        d_all, i_all, s_all, m_all, sc_all = _prep_run(tmp_path / "all")
        visited: list[str] = []
        res_all = step3.run_step3_execute(
            disk_path=d_all,
            root_part_path=i_all,
            state_dir=s_all,
            memroot_root=m_all,
            confirm_memroot=True,
            apply=True,
            max_tail_bytes=64 * 1024 * 1024,
            systemctl_bin=str(sc_all),
            hook=visited.append,
        )
        assert res_all["status"] == "proven"
        assert len(visited) >= 8

        # Kill at EVERY single point and verify ext4 stays checkable & step3 is not falsely proven
        for idx, pt in enumerate(visited):
            d_k, i_k, s_k, m_k, sc_k = _prep_run(tmp_path / f"k_{idx}")
            prepared = common.StateStore(s_k).load()
            prepared["step3_pending"] = {"nonce": "a" * 64, "target_blocks": 8192}

            def _make_hook(target: str) -> Any:
                def _hook(p: str) -> None:
                    if p == target:
                        raise common.SimulatedKillError(p)

                return _hook

            with pytest.raises(common.SimulatedKillError):
                step3.run_step3_execute(
                    disk_path=d_k,
                    root_part_path=i_k,
                    state_dir=s_k,
                    memroot_root=m_k,
                    confirm_memroot=True,
                    apply=True,
                    max_tail_bytes=64 * 1024 * 1024,
                    systemctl_bin=str(sc_k),
                    hook=_make_hook(pt),
                )
            chk = ext4.run_e2fsck(i_k, read_only=True, force=True)
            assert chk.returncode in (0, 1)

            # The memory system and its state are gone; today's system still has the state that
            # was prepared. From there the step can be run again and ends proven.
            common.StateStore(s_k).save(prepared)
            (m_k.parent / "timer_state").write_text("active", encoding="utf-8")
            again = step3.run_step3_execute(
                disk_path=d_k,
                root_part_path=i_k,
                state_dir=s_k,
                memroot_root=m_k,
                confirm_memroot=True,
                apply=True,
                max_tail_bytes=64 * 1024 * 1024,
                systemctl_bin=str(sc_k),
                trigger_reboot=False,  # and with it the wait before a reboot
            )
            assert again["status"] == "proven", pt
            assert again["blocks_after"] == 8192, pt


@pytest.mark.unit
class TestReadOfALiveFileSystem:
    """The Recorder writes while step 3 is prepared."""

    @pytest.mark.parametrize(("bad_reads", "passes"), [(2, True), (99, False)])
    def test_a_checksum_caught_mid_write_is_read_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_reads: int, passes: bool
    ) -> None:
        common, ext4, _, _, _, _ = _import_modules()
        img = _make_populated_ext4_image(tmp_path, size_mib=8)
        monkeypatch.setattr(ext4, "LIVE_READ_WAITS_S", (0.0, 0.0, 0.0))
        count = tmp_path / "reads"
        fake = _make_fake_bin(
            tmp_path / "bin/dumpe2fs",
            f"echo x >> {count}\n"
            f'if [ "$(wc -l < {count})" -le {bad_reads} ]; then\n'
            '  echo "Block bitmap checksum does not match bitmap" >&2; exit 156\nfi\n'
            f'exec {shutil.which("dumpe2fs")} "$@"\n',
        )
        if passes:
            assert ext4.inspect_ext4(img, dumpe2fs_bin=str(fake)).block_count == 2048
        else:
            with pytest.raises(common.ConvertError, match="checksum"):
                ext4.inspect_ext4(img, dumpe2fs_bin=str(fake))
        assert len(count.read_text(encoding="utf-8").splitlines()) == (3 if passes else 4)


@pytest.mark.unit
class TestProofKeptOnTheDisk:
    """A connection that drops during the shrink must not cost a second session."""

    TOKEN = "ab" * 32

    def test_the_token_is_written_into_the_state_directory_of_the_shrunk_system(
        self, tmp_path: Path
    ) -> None:
        _, _, _, _, step3, _ = _import_modules()
        disk_root = tmp_path / "todays-root"
        state_dir = disk_root / "silvasonic-convert"
        state_dir.mkdir(parents=True)
        # A stand-in for mount: the mount point becomes the station's root.
        _make_fake_bin(tmp_path / "mount", f'rmdir "$4" && ln -s {disk_root} "$4"')
        _make_fake_bin(tmp_path / "umount", f'echo "$1" > {tmp_path}/unmounted')

        def keep(mount: str) -> bool:
            return bool(
                step3._keep_proof_on_disk(
                    Path("/dev/x2"),
                    tmp_path / "memroot",
                    self.TOKEN,
                    mount_bin=mount,
                    umount_bin=str(tmp_path / "umount"),
                )
            )

        assert keep(str(tmp_path / "mount"))
        kept = state_dir / step3.STEP3_PROOF_FILE
        assert kept.read_text(encoding="utf-8").strip() == self.TOKEN
        assert kept.stat().st_mode & 0o777 == 0o600
        assert (tmp_path / "unmounted").is_file()
        # Whatever fails here must not fail the shrink that is already done.
        assert not keep("/bin/false")

    def test_confirm_takes_the_kept_token_and_still_checks_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        common, _, _, _, step3, _ = _import_modules()
        state = common.new_initial_state(
            disk_fingerprint={"disk_size_bytes": 1000, "sector_size": 512, "table_type": "mbr"},
            target_layout={},
            station_user={"name": "silvasonic", "uid": 450, "gid": 450},
        )
        state["copies"]["verified"] = True
        for step in ("0", "1", "2"):
            state["steps"][step] = {"status": "proven"}
        state["step3_pending"] = {"nonce": "n"}
        common.StateStore(tmp_path).save(state)
        (tmp_path / step3.STEP3_PROOF_FILE).write_text(self.TOKEN + "\n", encoding="utf-8")
        seen: list[str] = []

        def verify(token: str, *_args: Any) -> float:
            seen.append(token)
            raise common.PreconditionError("checked")

        monkeypatch.setattr(step3, "verify_step3_proof_token", verify)
        monkeypatch.setattr(
            step3.gpt.TargetLayout, "from_dict", lambda _d: type("L", (), {"new_fs_blocks": 1})()
        )
        for given, expected in ((None, self.TOKEN), ("cd" * 32, "cd" * 32)):
            with pytest.raises(common.PreconditionError, match="checked"):
                step3.run_step3_confirm(
                    disk_path=tmp_path,
                    root_part_path=tmp_path,
                    state_dir=tmp_path,
                    proof_token=given,
                )
            assert seen[-1] == expected
