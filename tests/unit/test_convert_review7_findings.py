"""Red-first unit tests reproducing Review 3 (run 3) findings M1, M2, L2, L3, L6."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_convert_step7 import (
    PERSISTENCE_TSV,
    _import_convert,
)
from tests.unit.test_convert_steps_8_to_10 import _make_step7_proven_env
from tests.unit.test_convert_steps_11_and_12 import _make_step10_proven_layout, _write_dt

pytestmark = pytest.mark.unit


def _kill_at(common: Any, target: str) -> Any:
    def _h(point: str) -> None:
        if point == target:
            raise common.SimulatedKillError(point)

    return _h


def _make_stub_runuser(path: Path) -> Path:
    """Create an executable stand-in for ``runuser -u <user> -- <cmd...>``."""
    path.write_text(
        "#!/bin/sh\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--" ]; then shift; break; fi\n'
        "  shift\n"
        "done\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class TestReview7MediumFindings:
    """M1 (large keep set argv/SQLite limits) and M2 (step7/step7-rollback after armed step8)."""

    def test_m1_step11_large_keep_set_works_via_root_runuser_in_process_and_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        step11 = _import_convert("_convert.step11")

        # 1. Root runuser branch with 3,000 pairs (6,000 paths, >400 KiB JSON -> exceeds 128 KiB
        #    Linux MAX_ARG_STRLEN if passed via argv!).
        db_root = tmp_path / "m1_root.db"
        conn = sqlite3.connect(str(db_root))
        conn.execute(
            "CREATE TABLE recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT, processed_path TEXT, "
            "deleted_at INTEGER, deletion_reason TEXT)"
        )
        n_root = 3000
        rows_root = [
            (
                f"rec-{i:05d}",
                f"ultramic-384-evo-0001/data/raw/2026-12-05/2026-12-05T00-00-{i:05d}Z.wav",
                f"ultramic-384-evo-0001/data/processed/2026-12-05/2026-12-05T00-00-{i:05d}Z.flac",
                None,
                None,
            )
            for i in range(n_root)
        ]
        conn.executemany("INSERT INTO recordings VALUES (?, ?, ?, ?, ?)", rows_root)
        conn.commit()
        conn.close()

        all_paths_root = [p for _id, raw, proc, _, _ in rows_root for p in (raw, proc)]
        stub_runuser = _make_stub_runuser(tmp_path / "stub-runuser")
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(step11, "_db_owner_name", lambda _p: "silvasonic")

        soft_ids = step11._run_db_recording_update(
            db_path=db_root,
            mode="soft_delete",
            rel_paths=all_paths_root,
            runuser_bin=str(stub_runuser),
        )
        assert len(soft_ids) == n_root

        conn = sqlite3.connect(str(db_root))
        live_after_del = conn.execute(
            "SELECT COUNT(*) FROM recordings WHERE deleted_at IS NULL"
        ).fetchone()[0]
        conn.close()
        assert live_after_del == 0

        step11._run_db_recording_update(
            db_path=db_root,
            mode="restore",
            rel_paths=all_paths_root,
            recording_ids=soft_ids,
            runuser_bin=str(stub_runuser),
        )
        conn = sqlite3.connect(str(db_root))
        live_after_rb = conn.execute(
            "SELECT COUNT(*) FROM recordings WHERE deleted_at IS NULL"
        ).fetchone()[0]
        conn.close()
        assert live_after_rb == n_root

        # 2. In-process branch + _expand_kept_recording_pairs with 17,000 paths (>32,766 SQLite
        #    variable limit when bound twice in one IN clause!).
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        db_big = tmp_path / "m1_big.db"
        conn = sqlite3.connect(str(db_big))
        conn.execute(
            "CREATE TABLE recordings ("
            "id TEXT PRIMARY KEY, raw_path TEXT, processed_path TEXT, "
            "deleted_at INTEGER, deletion_reason TEXT)"
        )
        n_big = 17_000
        rows_big = [
            (f"big-{i:05d}", f"mic1/data/raw/2026-12-05/s{i:05d}.flac", None, None, None)
            for i in range(n_big)
        ]
        conn.executemany("INSERT INTO recordings VALUES (?, ?, ?, ?, ?)", rows_big)
        conn.commit()
        conn.close()

        big_rels = [raw for _id, raw, _, _, _ in rows_big]
        exp_files, exp_cnt, _exp_b = step11._expand_kept_recording_pairs(
            db_path=db_big,
            recorder_root=tmp_path / "no_rec",
            kept_root=tmp_path / "no_kept",
            seed_rels=big_rels,
        )
        assert len(exp_files) == n_big and exp_cnt == n_big

        big_ids = step11._run_db_recording_update(
            db_path=db_big, mode="soft_delete", rel_paths=big_rels
        )
        assert len(big_ids) == n_big
        step11._run_db_recording_update(
            db_path=db_big, mode="restore", rel_paths=big_rels, recording_ids=big_ids
        )
        conn = sqlite3.connect(str(db_big))
        assert (
            conn.execute("SELECT COUNT(*) FROM recordings WHERE deleted_at IS NULL").fetchone()[0]
            == n_big
        )
        conn.close()

        # 3. End-to-end run_step11 forward, rerun, and run_step11_rollback with 2,000 files
        #    through the root runuser branch (PATH stub for `runuser`).
        fx_e2e = _make_step10_proven_layout(tmp_path / "m1_e2e")
        rec_dir = fx_e2e["data_dir"] / "var/lib/silvasonic/recorder/mic1/data/raw/2026-12-06"
        rec_dir.mkdir(parents=True, exist_ok=True)
        n_e2e = 2000
        e2e_rows: list[tuple[str, str, None, None, None]] = []
        for i in range(n_e2e):
            fname = f"2026-12-06T00-00-{i:04d}Z.flac"
            (rec_dir / fname).write_bytes(b"F")
            e2e_rows.append((f"e2e-{i:04d}", f"mic1/data/raw/2026-12-06/{fname}", None, None, None))
        db_e2e = fx_e2e["data_dir"] / "var/lib/silvasonic/database/silvasonic.db"
        conn = sqlite3.connect(str(db_e2e))
        conn.execute("DELETE FROM recordings")
        conn.executemany("INSERT INTO recordings VALUES (?, ?, ?, ?, ?)", e2e_rows)
        conn.commit()
        conn.close()

        bin_dir = tmp_path / "m1_bin"
        bin_dir.mkdir()
        _make_stub_runuser(bin_dir / "runuser")
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(step11, "_db_owner_name", lambda _p: "silvasonic")

        keep_dir = Path("mic1/data/raw/2026-12-06")
        r_fwd = step11.run_step11(
            disk_path=fx_e2e["disk_img"],
            state_dir=fx_e2e["state_dir"],
            data_dir=fx_e2e["data_dir"],
            bootsel_mount_dir=fx_e2e["bootsel_dir"],
            dt_root=fx_e2e["dt_root"],
            keep_paths=[keep_dir],
            apply=True,
        )
        assert r_fwd["status"] == "proven"
        assert len(r_fwd["moved_kept_recordings"]) == n_e2e
        assert len(r_fwd["soft_deleted_recording_ids"]) == n_e2e

        # Kill-free idempotent rerun
        r_rerun = step11.run_step11(
            disk_path=fx_e2e["disk_img"],
            state_dir=fx_e2e["state_dir"],
            data_dir=fx_e2e["data_dir"],
            bootsel_mount_dir=fx_e2e["bootsel_dir"],
            dt_root=fx_e2e["dt_root"],
            keep_paths=[keep_dir],
            apply=True,
        )
        assert r_rerun["status"] == "proven"

        # Way back restores all 2,000 files and all 2,000 DB rows
        r_rb = step11.run_step11_rollback(
            disk_path=fx_e2e["disk_img"],
            state_dir=fx_e2e["state_dir"],
            data_dir=fx_e2e["data_dir"],
            bootsel_mount_dir=fx_e2e["bootsel_dir"],
            apply=True,
        )
        assert r_rb["status"] == "rolled_back"
        conn = sqlite3.connect(str(db_e2e))
        assert (
            conn.execute("SELECT COUNT(*) FROM recordings WHERE deleted_at IS NULL").fetchone()[0]
            == n_e2e
        )
        conn.close()

    def test_m2_after_real_switcher_armed_step8_trial_step7_and_step7_rollback_succeed(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step7 = _import_convert("_convert.step7")
        step8 = _import_convert("_convert.step8")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        # 1. Arm 'plain' through the REAL SlotSwitcher -> pending_trial is written to state.json!
        fx = _make_step7_proven_env(tmp_path / "m2_restage")
        step8.run_step8_arm(
            trial="plain",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            now_wall_s=2000.0,
            apply=True,
        )
        sst_armed = state_mod.read_state(fx["root"] / "update/state.json")
        assert sst_armed is not None and sst_armed.pending_trial is not None

        # Back on today's system (DT partition 3, tryboot=False):
        # (a) Re-running step7 (e.g. staging a fixed bundle after a failed trial) MUST SUCCEED!
        res7 = step7.run_step7(
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            bundle_path=fx["bundle_path"],
            keyring_path=fx["cert_path"],
            state_dir=fx["state_dir"],
            persistence_path=PERSISTENCE_TSV,
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            chown_fn=fx["fs_ops"].chown,
            owner_fn=fx["fs_ops"].get_owner,
            allow_unweighted_io=True,
            apply=True,
        )
        assert res7["status"] == "proven"
        sst_after7 = state_mod.read_state(fx["root"] / "update/state.json")
        assert sst_after7 is not None and sst_after7.pending_trial is None

        # (b) Arm 'plain' again -> pending_trial is back -> step7-rollback MUST SUCCEED on p3!
        step8.run_step8_arm(
            trial="plain",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            now_wall_s=3000.0,
            apply=True,
        )
        assert state_mod.read_state(fx["root"] / "update/state.json").pending_trial is not None

        # Safety check: if STILL booted inside slot B trial (p4, tryboot=True), BOTH still refuse!
        dt_b_trial = tmp_path / "m2_dt_b"
        _write_dt(dt_b_trial, partition=4, tryboot=1)
        with pytest.raises(common.PreconditionError):
            step7.run_step7_rollback(
                root=fx["root"],
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                dt_root=dt_b_trial,
                apply=True,
            )

        # Back on today's system (p3, tryboot=False): step7-rollback succeeds cleanly!
        rb7 = step7.run_step7_rollback(
            root=fx["root"],
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        assert rb7["status"] == "rolled_back"
        assert not (fx["root"] / "update").exists()

        # (c) step8 record on return to legacy slot A clears pending_trial in data/update/state.json
        fx_rec = _make_step7_proven_env(tmp_path / "m2_record")
        step8.run_step8_arm(
            trial="plain",
            root=fx_rec["root"],
            disk_path=fx_rec["disk_img"],
            boot_b_part_path=fx_rec["boot_b_dev"],
            root_b_part_path=fx_rec["root_b_dev"],
            state_dir=fx_rec["state_dir"],
            bootsel_mount_dir=fx_rec["bootsel_dir"],
            boot_b_mount_dir=fx_rec["boot_b_dir"],
            slot_b_root_dir=fx_rec["slot_b_root"],
            dt_root=fx_rec["dt_root"],
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            now_wall_s=2000.0,
            apply=True,
        )
        assert state_mod.read_state(fx_rec["root"] / "update/state.json").pending_trial is not None
        with pytest.raises(common.ConvertError):
            step8.run_step8_record(
                trial="plain",
                root=fx_rec["root"],
                disk_path=fx_rec["disk_img"],
                state_dir=fx_rec["state_dir"],
                bootsel_mount_dir=fx_rec["bootsel_dir"],
                dt_root=fx_rec["dt_root"],
                boot_back_wall_s=2090.0,
                check_recording_fn=lambda: (True, "recording ok"),
                apply=True,
            )
        sst_after_rec = state_mod.read_state(fx_rec["root"] / "update/state.json")
        assert sst_after_rec is not None and sst_after_rec.pending_trial is None
        assert sst_after_rec.slots["b"].status == "written"


class TestReview7LowFindings:
    """L2 (DB booked before move), L3 (step11-rollback unstarted & collision), L6 (4Kn scale)."""

    def test_l2_and_l3_step11_books_db_before_move_and_rollback_guards_unstarted_and_collision(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        # L3(a): step11-rollback when Step 11 NEVER ran MUST refuse (not record rolled_back)!
        fx_unstarted = _make_step10_proven_layout(tmp_path / "l3_unstarted")
        with pytest.raises(common.PreconditionError, match="step 11"):
            step11.run_step11_rollback(
                disk_path=fx_unstarted["disk_img"],
                state_dir=fx_unstarted["state_dir"],
                data_dir=fx_unstarted["data_dir"],
                bootsel_mount_dir=fx_unstarted["bootsel_dir"],
                apply=True,
            )
        assert "11" not in common.StateStore(fx_unstarted["state_dir"]).load()["steps"]

        # L2: Kill right BEFORE moving kept file -> DB row MUST ALREADY be soft-deleted so
        #     no live row ever points at a missing file during a kill!
        fx_l2 = _make_step10_proven_layout(tmp_path / "l2")
        rec_root = fx_l2["data_dir"] / "var/lib/silvasonic/recorder"
        seg = "mic1/data/raw/2026-12-05/seg01.flac"
        (rec_root / seg).parent.mkdir(parents=True, exist_ok=True)
        (rec_root / seg).write_bytes(b"FLAC-DATA")
        db_init = fx_l2["data_dir"] / "var/lib/silvasonic/database/silvasonic.db"
        conn = sqlite3.connect(str(db_init))
        conn.execute("DELETE FROM recordings")
        conn.execute(
            "INSERT INTO recordings (id, raw_path, processed_path, deleted_at, deletion_reason) "
            "VALUES ('id-l2', ?, NULL, NULL, NULL)",
            (seg,),
        )
        conn.commit()
        conn.close()

        with pytest.raises(common.SimulatedKillError):
            step11.run_step11(
                disk_path=fx_l2["disk_img"],
                state_dir=fx_l2["state_dir"],
                data_dir=fx_l2["data_dir"],
                bootsel_mount_dir=fx_l2["bootsel_dir"],
                dt_root=fx_l2["dt_root"],
                keep_paths=[Path(seg)],
                apply=True,
                hook=_kill_at(common, f"step11.after_move_kept:{seg}"),
            )
        # File is already moved out of recorder/, so live rows MUST NOT reference it!
        live_db = fx_l2["data_dir"] / "silvasonic/database/silvasonic.db"
        conn = sqlite3.connect(str(live_db))
        live_rows = conn.execute(
            "SELECT raw_path FROM recordings WHERE deleted_at IS NULL"
        ).fetchall()
        conn.close()
        assert live_rows == [], f"L2: live row points at moved/missing file! {live_rows}"

        # Complete step 11, then place a colliding directory at data_dir/opt before rollback (L3b)
        step11.run_step11(
            disk_path=fx_l2["disk_img"],
            state_dir=fx_l2["state_dir"],
            data_dir=fx_l2["data_dir"],
            bootsel_mount_dir=fx_l2["bootsel_dir"],
            dt_root=fx_l2["dt_root"],
            apply=True,
        )
        (fx_l2["data_dir"] / "opt").mkdir()
        (fx_l2["data_dir"] / "opt/blocker.txt").write_text("collision\n", encoding="utf-8")
        with pytest.raises(common.PreconditionError, match="collision"):
            step11.run_step11_rollback(
                disk_path=fx_l2["disk_img"],
                state_dir=fx_l2["state_dir"],
                data_dir=fx_l2["data_dir"],
                bootsel_mount_dir=fx_l2["bootsel_dir"],
                apply=True,
            )

    def test_l6_step6_format_scales_sysfs_start_and_size_for_4k_sectors(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        gpt = _import_convert("_convert.gpt")
        step6 = _import_convert("_convert.step6")

        # Build a 4096-byte logical sector GPT disk image + sysfs reporting 512-byte units (8x)
        sector_size = 4096
        scale = sector_size // 512
        total_sectors = 100_000  # ~409.6 MiB
        disk_img = tmp_path / "nvme4k.img"
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * sector_size)
        layout = gpt.compute_target_layout(
            disk_size_bytes=total_sectors * sector_size,
            sector_size=sector_size,
            p1_start=256,
            p1_size=2560,
            p2_start=2816,
            fs_block_size=4096,
            boot_slot_bytes=8 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
        )
        ids = gpt.generate_gpt_identifiers(6)
        gpt.write_gpt_in_order(disk_img, layout, ids)
        table = gpt.parse_disk_table(disk_img, sector_size=sector_size)

        sys_block = tmp_path / "sys_block"
        disk_sys = sys_block / disk_img.name
        disk_sys.mkdir(parents=True)
        for p in table.partitions:
            pdir = disk_sys / f"{disk_img.name}p{p.number}"
            pdir.mkdir()
            (pdir / "partition").write_text(f"{p.number}\n", encoding="utf-8")
            (pdir / "start").write_text(f"{p.start_lba * scale}\n", encoding="utf-8")
            (pdir / "size").write_text(f"{p.size_sectors * scale}\n", encoding="utf-8")

        state_dir = tmp_path / "state"
        st = common.new_initial_state(
            disk_fingerprint=common.fingerprint_from_table(disk_img, table),
            target_layout=layout.to_dict(),
        )
        st["copies"]["verified"] = True
        for i in range(6):
            st["steps"][str(i)] = {"status": "proven"}
        common.StateStore(state_dir).save(st)

        p1_dir = tmp_path / "p1"
        p1_dir.mkdir()
        (p1_dir / "config.txt").write_text("[all]\n", encoding="utf-8")
        (p1_dir / "cmdline.txt").write_text("root=UUID=1234\n", encoding="utf-8")
        boot_p1 = tmp_path / f"{disk_img.name}p1"
        boot_a = tmp_path / f"{disk_img.name}p3"
        boot_p1.write_bytes(b"\x00" * 4096)
        boot_a.write_bytes(b"\x00" * 4096)
        rt = tmp_path / "root"
        (rt / "proc").mkdir(parents=True)
        (rt / "proc/mounts").write_text("", encoding="utf-8")

        # Preview MUST accept p3 when sysfs reports 512-byte scaled start/size!
        res = step6.run_step6_format(
            disk_path=disk_img,
            boot_part_path=boot_p1,
            boot_a_part_path=boot_a,
            state_dir=state_dir,
            root=rt,
            boot_source_dir=p1_dir,
            sys_block_dir=sys_block,
            apply=False,
        )
        assert res["status"] == "dry_run"

    def test_l5_step8_emits_kill_hooks_between_probe_hold_and_slot_state_writes(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step8 = _import_convert("_convert.step8")

        fx = _make_step7_proven_env(tmp_path / "l5")
        # Mark plain passed so we can arm 'held' (exercises probe, hold marker+dropin, slot state).
        store = common.StateStore(fx["state_dir"])
        st = store.load()
        st["steps"]["8"] = {"status": "in_progress"}
        st["step8"] = {"trials": {"plain": {"status": "passed"}}}
        store.save(st)

        seen: list[str] = []
        step8.run_step8_arm(
            trial="held",
            root=fx["root"],
            disk_path=fx["disk_img"],
            boot_b_part_path=fx["boot_b_dev"],
            root_b_part_path=fx["root_b_dev"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            boot_b_mount_dir=fx["boot_b_dir"],
            slot_b_root_dir=fx["slot_b_root"],
            dt_root=fx["dt_root"],
            active_recorders_fn=lambda: ["mic1"],
            reboot_fn=lambda _a: None,
            now_wall_s=4000.0,
            apply=True,
            hook=seen.append,
        )
        for expected_point in (
            "step8.probe.after_script",
            "step8.probe.after_unit",
            "step8.probe.after_link",
            "step8.held.after_hold_marker",
            "step8.held.after_hold_dropin",
            "step8.before_slot_state",
            "step8.after_slot_state",
        ):
            assert expected_point in seen, f"missing L5 kill point {expected_point!r} in {seen}"
