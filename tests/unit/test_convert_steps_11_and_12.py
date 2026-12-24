"""Unit tests for Steps 11 and 12 (R8, R9, R17) and full convert.py CLI parsing (R1)."""

from __future__ import annotations

import datetime as dt
import importlib
import os
import sqlite3
import struct
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
CONVERT_DIR = REPO_ROOT / "deploy" / "convert"
STATION_APPLICATION_ID = 0x5356534E


def _import_convert(name: str) -> Any:
    if str(CONVERT_DIR) not in sys.path:
        sys.path.insert(0, str(CONVERT_DIR))
    return importlib.import_module(name)


def _write_dt(dt_root: Path, *, partition: int, tryboot: int = 0) -> None:
    base = dt_root / "chosen" / "bootloader"
    base.mkdir(parents=True, exist_ok=True)
    (base / "partition").write_bytes(struct.pack(">I", partition))
    (base / "tryboot").write_bytes(struct.pack(">I", tryboot))


def _make_step10_proven_layout(
    tmp_path: Path, *, shared_disk_img: Path | None = None
) -> dict[str, Any]:
    """Create a realistic post-Step-10 ``data`` dir, ``bootsel`` dir, SQLite DB, and GPT disk."""
    common = _import_convert("_convert.common")
    gpt = _import_convert("_convert.gpt")
    slot_bridge = _import_convert("_convert.slot_bridge")
    autoboot_mod = slot_bridge.load_slot_module("autoboot")
    state_mod = slot_bridge.load_slot_module("state")

    tmp_path.mkdir(parents=True, exist_ok=True)

    # GPT disk + conversion state through Step 10
    total_sectors = 200_000
    layout = gpt.compute_target_layout(
        disk_size_bytes=total_sectors * 512,
        sector_size=512,
        p1_start=2048,
        p1_size=20_480,
        p2_start=22_528,
        fs_block_size=4096,
        boot_slot_bytes=4 * 1024 * 1024,
        root_slot_bytes=16 * 1024 * 1024,
        safety_margin_bytes=256 * 1024,
    )
    ids = gpt.generate_gpt_identifiers(6)
    if shared_disk_img is not None:
        disk_img = shared_disk_img
    else:
        disk_img = tmp_path / "disk.img"
        with disk_img.open("wb") as fh:
            fh.truncate(total_sectors * 512)
        gpt.write_gpt_in_order(disk_img, layout, ids)
    table = gpt.parse_disk_table(disk_img)

    state_dir = tmp_path / "state"
    state = common.new_initial_state(
        disk_fingerprint=common.fingerprint_from_table(
            disk_img,
            table,
            boot_fs_uuid="1122-3344",
            root_fs_uuid="11111111-2222-3333-4444-555555555555",
            root_block_size=4096,
            root_block_count=layout.new_fs_blocks,
        ),
        target_layout=layout.to_dict(),
        saved_sector0_path=str(state_dir / "saved_sector0.bin"),
        saved_sector0_sha256="0" * 64,
    )
    state["gpt_identifiers"] = ids.to_dict()
    state["copies"]["verified"] = True
    state["step7"] = {"unreferenced_identity_files": ["cutover-state.json"]}
    for s in range(11):
        state["steps"][str(s)] = {"status": "proven"}
    common.StateStore(state_dir).save(state)

    # Data partition tree (before Step 11: old root + symlinks + host/ + update/)
    data_dir = tmp_path / "data"
    for rel in (
        "var/lib/silvasonic/database",
        "var/lib/silvasonic/recorder/mic1/data/raw/2026-12-05",
        "var/lib/silvasonic/recorder/mic1/data/raw/2026-12-23",
        "etc/silvasonic/credentials",
        "usr/bin",
        "opt/silvasonic/releases",
        "home/silvasonic",
        "host/ssh",
        "update",
        "lost+found",
    ):
        (data_dir / rel).mkdir(parents=True, exist_ok=True)

    # Old OS files
    (data_dir / "etc/fstab").write_text(
        "UUID=11111111-2222-3333-4444-555555555555 / ext4 defaults 0 1\n", encoding="utf-8"
    )
    (data_dir / "usr/bin/old-binary").write_bytes(b"OLDBIN" * 200)
    (data_dir / "opt/silvasonic/releases/old").write_bytes(b"OLDREL" * 200)

    # Identity + cut-over file excluded by §5.3
    (data_dir / "etc/silvasonic/credentials/encryption-key").write_text(
        "ENCKEY\n", encoding="utf-8"
    )
    (data_dir / "etc/silvasonic/gateway.env").write_text("HASH=abc\n", encoding="utf-8")
    (data_dir / "etc/silvasonic/cutover-state.json").write_text(
        '{"cutover":true}\n', encoding="utf-8"
    )

    # Recordings: kept (5 Dec) and regular (23 Dec)
    kept_rel_1 = "mic1/data/raw/2026-12-05/2026-12-05T08-00-00Z_10s.flac"
    kept_rel_2 = "mic1/data/raw/2026-12-05/2026-12-05T08-00-10Z_10s.flac"
    live_rel = "mic1/data/raw/2026-12-23/2026-12-23T08-00-00Z_10s.flac"
    for r, body in (
        (kept_rel_1, b"FLAC-DEC5-1" * 100),
        (kept_rel_2, b"FLAC-DEC5-2" * 100),
        (live_rel, b"FLAC-DEC23" * 100),
    ):
        (data_dir / "var/lib/silvasonic/recorder" / r).write_bytes(body)

    # Station SQLite database with recordings table matching core schema
    db_path = data_dir / "var/lib/silvasonic/database/silvasonic.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(f"PRAGMA application_id = {STATION_APPLICATION_ID}")
    conn.execute("PRAGMA user_version = 12")
    conn.execute(
        """
        CREATE TABLE recordings (
            id TEXT PRIMARY KEY,
            raw_path TEXT NOT NULL UNIQUE,
            processed_path TEXT UNIQUE,
            deleted_at INTEGER,
            deletion_reason TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO recordings (id, raw_path, processed_path, deleted_at, deletion_reason) "
        "VALUES (?, ?, NULL, NULL, NULL)",
        ("rec-dec5-1", kept_rel_1),
    )
    conn.execute(
        "INSERT INTO recordings (id, raw_path, processed_path, deleted_at, deletion_reason) "
        "VALUES (?, ?, NULL, NULL, NULL)",
        ("rec-dec5-2", kept_rel_2),
    )
    conn.execute(
        "INSERT INTO recordings (id, raw_path, processed_path, deleted_at, deletion_reason) "
        "VALUES (?, ?, NULL, NULL, NULL)",
        ("rec-dec23-1", live_rel),
    )
    conn.commit()
    conn.close()

    # Step 7 relative symlinks
    os.symlink("var/lib/silvasonic", data_dir / "silvasonic")
    os.symlink("etc/silvasonic", data_dir / "identity")

    # Switcher state: slot A confirmed (image), slot B confirmed_once
    slot_st = state_mod.SlotState(
        confirmed_slot="a",
        slots={
            "a": state_mod.SlotRecord(
                slot="a",
                status="confirmed",
                kind="image",
                confirmed_once=True,
                release="0.14.1+22222222",
            ),
            "b": state_mod.SlotRecord(
                slot="b",
                status="confirmed",
                kind="image",
                confirmed_once=True,
                release="0.14.0+11111111",
            ),
        },
        pending_trial=None,
        last_updated_at="2026-12-23T12:00:00Z",
    )
    state_mod.write_state_durable(data_dir / "update/state.json", slot_st)

    # Partition 1 (bootsel): autoboot.txt + legacy boot files
    bootsel_dir = tmp_path / "bootsel"
    bootsel_dir.mkdir(parents=True)
    autoboot_mod.repair_autoboot_file(bootsel_dir / "autoboot.txt", "a")
    (bootsel_dir / "cmdline.txt").write_text("root=UUID=11111111-2222-3333-4444-555555555555\n")
    (bootsel_dir / "config.txt").write_text("[all]\narm_64bit=1\n")
    (bootsel_dir / "kernel_2712.img").write_bytes(b"KERNEL" * 200)
    (bootsel_dir / "overlays").mkdir()
    (bootsel_dir / "overlays/foo.dtbo").write_bytes(b"DTBO" * 32)

    dt_root = tmp_path / "dt"
    _write_dt(dt_root, partition=3, tryboot=0)

    return {
        "disk_img": disk_img,
        "state_dir": state_dir,
        "data_dir": data_dir,
        "bootsel_dir": bootsel_dir,
        "dt_root": dt_root,
        "keep_dir": Path("mic1/data/raw/2026-12-05"),
        "kept_rels": (kept_rel_1, kept_rel_2),
        "live_rel": live_rel,
    }


def _assert_both_links_always_resolve(data_dir: Path) -> None:
    """Invariant of R8: silvasonic and identity always lead to real data root & identity."""
    silv = (data_dir / "silvasonic").resolve(strict=True)
    ident = (data_dir / "identity").resolve(strict=True)
    assert silv.is_dir(), f"silvasonic did not resolve to dir: {silv}"
    assert (silv / "database/silvasonic.db").is_file(), "data root lost database!"
    assert ident.is_dir(), f"identity did not resolve to dir: {ident}"
    assert (ident / "credentials/encryption-key").is_file(), "identity lost encryption-key!"


class TestStep11AtomicRenameExchangeAndRollbackR8:
    """R8, R17: renameat2 RENAME_EXCHANGE, kept/ + DB consistency, kill at every point."""

    @pytest.mark.parametrize("slice_idx", [0, 1, 2, 3])
    def test_r8_step11_forward_and_rollback_kill_every_point_never_breaks_links(
        self, tmp_path: Path, slice_idx: int
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        # 1. Discover ALL forward and rollback kill points
        fx0 = _make_step10_proven_layout(tmp_path / "disc")
        fwd_pts: list[str] = []
        res_fwd = step11.run_step11(
            disk_path=fx0["disk_img"],
            data_dir=fx0["data_dir"],
            state_dir=fx0["state_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            keep_paths=[fx0["keep_dir"]],
            apply=True,
            hook=fwd_pts.append,
        )
        assert res_fwd["status"] == "proven"
        assert len(fwd_pts) >= 10

        # Verify post-Step-11 layout: silvasonic and identity are REAL dirs (not symlinks!)
        dd = fx0["data_dir"]
        assert (dd / "silvasonic").is_dir() and not (dd / "silvasonic").is_symlink()
        assert (dd / "identity").is_dir() and not (dd / "identity").is_symlink()
        assert not (dd / "identity/cutover-state.json").exists()
        assert (dd / "legacy-root/etc-silvasonic-excluded/cutover-state.json").is_file()
        assert (dd / "legacy-root/usr/bin/old-binary").is_file()
        assert (dd / "legacy-root/etc/fstab").is_file()
        assert not (dd / "usr").exists()
        assert not (dd / "etc").exists()

        # Kept recordings moved to kept/ and DB rows soft-deleted like Janitor
        for krel in fx0["kept_rels"]:
            assert (dd / "kept" / krel).is_file()
            assert not (dd / "silvasonic/recorder" / krel).exists()
        assert (dd / "silvasonic/recorder" / fx0["live_rel"]).is_file()

        conn = sqlite3.connect(str(dd / "silvasonic/database/silvasonic.db"))
        rows = dict(
            conn.execute("SELECT raw_path, deleted_at, deletion_reason FROM recordings").fetchall()
            and [
                (r[0], (r[1], r[2]))
                for r in conn.execute(
                    "SELECT raw_path, deleted_at, deletion_reason FROM recordings"
                ).fetchall()
            ]
        )
        conn.close()
        for krel in fx0["kept_rels"]:
            del_at, del_reason = rows[krel]
            assert isinstance(del_at, int) and del_at > 0
            assert del_reason == "retention"
        assert rows[fx0["live_rel"]] == (None, None)

        # Partition 1: ONLY autoboot.txt and legacy-boot/ remain at top level
        p1_names = sorted(p.name for p in fx0["bootsel_dir"].iterdir())
        assert p1_names == ["autoboot.txt", "legacy-boot"]
        assert (fx0["bootsel_dir"] / "legacy-boot/cmdline.txt").is_file()
        assert (fx0["bootsel_dir"] / "legacy-boot/overlays/foo.dtbo").is_file()

        # Discover rollback kill points
        rb_pts: list[str] = []
        res_rb = step11.run_step11_rollback(
            disk_path=fx0["disk_img"],
            data_dir=fx0["data_dir"],
            state_dir=fx0["state_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            apply=True,
            hook=rb_pts.append,
        )
        assert res_rb["status"] == "rolled_back"
        assert len(rb_pts) >= 10
        assert (dd / "silvasonic").is_symlink()
        assert (dd / "identity").is_symlink()
        _assert_both_links_always_resolve(dd)
        assert not (dd / "legacy-root").exists()
        assert not (dd / "kept").exists()
        assert not (fx0["bootsel_dir"] / "legacy-boot").exists()
        assert (fx0["bootsel_dir"] / "cmdline.txt").is_file()
        assert (dd / "etc/silvasonic/cutover-state.json").is_file()
        # Kept files moved back AND DB rows restored to live (deleted_at IS NULL)!
        conn = sqlite3.connect(str(dd / "silvasonic/database/silvasonic.db"))
        rb_rows = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT raw_path, deleted_at, deletion_reason FROM recordings"
            ).fetchall()
        }
        conn.close()
        for krel in fx0["kept_rels"]:
            assert (dd / "silvasonic/recorder" / krel).is_file()
            assert rb_rows[krel] == (None, None)

        # 2. Kill sweep at EVERY forward point: invariant holds at kill & re-run converges!
        for idx, pt in enumerate(fwd_pts):
            if idx % 4 != slice_idx:
                continue
            fx = _make_step10_proven_layout(
                tmp_path / f"fwd_{idx}", shared_disk_img=fx0["disk_img"]
            )

            def _kill(target: str) -> Any:
                def _h(point: str) -> None:
                    if point == target:
                        raise common.SimulatedKillError(point)

                return _h

            with pytest.raises(common.SimulatedKillError):
                step11.run_step11(
                    disk_path=fx["disk_img"],
                    data_dir=fx["data_dir"],
                    state_dir=fx["state_dir"],
                    bootsel_mount_dir=fx["bootsel_dir"],
                    keep_paths=[fx["keep_dir"]],
                    apply=True,
                    hook=_kill(pt),
                )
            # Invariant AT THE MOMENT OF KILL!
            _assert_both_links_always_resolve(fx["data_dir"])
            # Resume converges to exact proven state
            res = step11.run_step11(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                keep_paths=[fx["keep_dir"]],
                apply=True,
            )
            assert res["status"] == "proven", pt
            _assert_both_links_always_resolve(fx["data_dir"])
            assert not (fx["data_dir"] / "silvasonic").is_symlink(), pt
            assert not (fx["data_dir"] / "identity").is_symlink(), pt

    @pytest.mark.parametrize("slice_idx", [0, 1, 2, 3])
    def test_r8_step11_rollback_kill_every_point_never_breaks_links(
        self, tmp_path: Path, slice_idx: int
    ) -> None:
        """R8, R17: Killing step11-rollback at EVERY write point preserves links and converges."""
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")

        fx0 = _make_step10_proven_layout(tmp_path / "disc")
        step11.run_step11(
            disk_path=fx0["disk_img"],
            data_dir=fx0["data_dir"],
            state_dir=fx0["state_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            keep_paths=[fx0["keep_dir"]],
            apply=True,
        )
        rb_pts: list[str] = []
        res_rb = step11.run_step11_rollback(
            disk_path=fx0["disk_img"],
            data_dir=fx0["data_dir"],
            state_dir=fx0["state_dir"],
            bootsel_mount_dir=fx0["bootsel_dir"],
            apply=True,
            hook=rb_pts.append,
        )
        assert res_rb["status"] == "rolled_back"
        assert len(rb_pts) >= 10

        # Kill sweep at EVERY rollback point: invariant holds at kill & re-run converges!
        for idx, pt in enumerate(rb_pts):
            if idx % 4 != slice_idx:
                continue
            fx = _make_step10_proven_layout(tmp_path / f"rb_{idx}", shared_disk_img=fx0["disk_img"])
            step11.run_step11(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                keep_paths=[fx["keep_dir"]],
                apply=True,
            )

            def _kill_rb(target: str) -> Any:
                def _h(point: str) -> None:
                    if point == target:
                        raise common.SimulatedKillError(point)

                return _h

            with pytest.raises(common.SimulatedKillError):
                step11.run_step11_rollback(
                    disk_path=fx["disk_img"],
                    data_dir=fx["data_dir"],
                    state_dir=fx["state_dir"],
                    bootsel_mount_dir=fx["bootsel_dir"],
                    apply=True,
                    hook=_kill_rb(pt),
                )
            _assert_both_links_always_resolve(fx["data_dir"])
            res = step11.run_step11_rollback(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                apply=True,
            )
            assert res["status"] == "rolled_back", pt
            _assert_both_links_always_resolve(fx["data_dir"])
            assert (fx["data_dir"] / "silvasonic").is_symlink(), pt
            assert (fx["data_dir"] / "identity").is_symlink(), pt


class TestStep12RemovalGuardsR9:
    """R9, R17: Step 12 age gate, confirmed-slot gate, exact size confirmation, kept/ untouched."""

    def test_r9_step12_gates_explicit_confirmation_kept_untouched_and_kill_resume(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")
        slot_bridge = _import_convert("_convert.slot_bridge")
        state_mod = slot_bridge.load_slot_module("state")

        fx = _make_step10_proven_layout(tmp_path / "s12")
        step11.run_step11(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            keep_paths=[fx["keep_dir"]],
            apply=True,
        )

        kept_before = {
            p.relative_to(fx["data_dir"] / "kept").as_posix(): p.read_bytes()
            for p in (fx["data_dir"] / "kept").rglob("*")
            if p.is_file()
        }
        assert len(kept_before) == 2

        # Set Step 11 completed_at to 2026-12-23T12:00:00Z
        st = common.StateStore(fx["state_dir"]).load()
        st["steps"]["11"]["completed_at"] = "2026-12-23T12:00:00Z"
        common.StateStore(fx["state_dir"]).save(st)

        # 1. Refused while Step 11 is younger than 7 days (e.g. only 3 days old)
        too_soon = dt.datetime(2026, 12, 26, 12, 0, 0, tzinfo=dt.UTC)
        with pytest.raises(common.PreconditionError, match=r"younger|wait|days"):
            step12.run_step12(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=too_soon,
                apply=True,
            )
        assert (fx["data_dir"] / "legacy-root").is_dir()

        # 2. Refused while running slot is NOT confirmed (e.g. trial boot!)
        ready_time = dt.datetime(2026, 12, 31, 12, 0, 0, tzinfo=dt.UTC)
        dt_trial = tmp_path / "dt_trial"
        _write_dt(dt_trial, partition=3, tryboot=1)
        slot_st = state_mod.read_state(fx["data_dir"] / "update/state.json")
        assert slot_st is not None
        slot_st.confirmed_slot = "b"
        state_mod.write_state_durable(fx["data_dir"] / "update/state.json", slot_st)
        with pytest.raises(common.PreconditionError, match=r"confirmed|trial"):
            step12.run_step12(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=dt_trial,
                now_utc=ready_time,
                apply=True,
            )
        # Restore confirmed slot A
        slot_st.confirmed_slot = "a"
        state_mod.write_state_durable(fx["data_dir"] / "update/state.json", slot_st)

        # 3. Preview gives exact confirmation string naming both dirs and both byte sizes
        preview = step12.run_step12(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=ready_time,
            apply=False,
        )
        assert preview["status"] == "dry_run"
        confirm_str = preview["required_confirmation"]
        assert str(fx["data_dir"] / "legacy-root") in confirm_str
        assert str(fx["bootsel_dir"] / "legacy-boot") in confirm_str
        assert str(preview["legacy_root_bytes"]) in confirm_str
        assert str(preview["legacy_boot_bytes"]) in confirm_str

        # Wrong confirmation string -> refused, nothing deleted!
        with pytest.raises(common.PreconditionError, match="confirm"):
            step12.run_step12(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=ready_time,
                confirm_delete="DELETE WRONG",
                apply=True,
            )
        assert (fx["data_dir"] / "legacy-root").is_dir()
        assert (fx["bootsel_dir"] / "legacy-boot").is_dir()

        # 4. Kill after deletion before final state save -> re-run converges cleanly (R17)!
        def _kill_after_rm(pt: str) -> None:
            if pt == "step12.after_remove_legacy_boot":
                raise common.SimulatedKillError(pt)

        with pytest.raises(common.SimulatedKillError):
            step12.run_step12(
                disk_path=fx["disk_img"],
                data_dir=fx["data_dir"],
                state_dir=fx["state_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=ready_time,
                confirm_delete=confirm_str,
                apply=True,
                hook=_kill_after_rm,
            )
        assert not (fx["data_dir"] / "legacy-root").exists()
        assert not (fx["bootsel_dir"] / "legacy-boot").exists()

        res = step12.run_step12(
            disk_path=fx["disk_img"],
            data_dir=fx["data_dir"],
            state_dir=fx["state_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=ready_time,
            confirm_delete=confirm_str,
            apply=True,
        )
        assert res["status"] == "proven"
        assert (fx["bootsel_dir"] / "autoboot.txt").is_file()
        # kept/ is COMPLETELY UNTOUCHED!
        kept_after = {
            p.relative_to(fx["data_dir"] / "kept").as_posix(): p.read_bytes()
            for p in (fx["data_dir"] / "kept").rglob("*")
            if p.is_file()
        }
        assert kept_after == kept_before


class TestConvertCliWiringR1:
    """R1: Every new subcommand (steps 6..12 and rollbacks) parses cleanly in convert.py."""

    def test_r1_convert_cli_parses_all_ab4b_subcommands(self) -> None:
        convert = _import_convert("convert")
        parser = convert.build_parser()
        samples = [
            ["--disk", "/dev/vda", "--boot-part", "/dev/vda1", "step6", "--phase", "format"],
            ["--disk", "/dev/vda", "step6", "--phase", "test-boot"],
            ["--disk", "/dev/vda", "step6", "--phase", "autoboot"],
            ["--disk", "/dev/vda", "step6", "--phase", "confirm"],
            ["--disk", "/dev/vda", "step6-rollback"],
            [
                "--disk",
                "/dev/vda",
                "step7",
                "--bundle",
                "/data/update/b.tar",
                "--keyring",
                "/k.pem",
            ],
            ["--disk", "/dev/vda", "step7-rollback"],
            ["--disk", "/dev/vda", "verify-slot-b"],
            ["--disk", "/dev/vda", "step8", "--trial", "plain", "--phase", "arm"],
            ["--disk", "/dev/vda", "step8", "--trial", "held", "--phase", "check"],
            ["--disk", "/dev/vda", "step8", "--trial", "no-root", "--phase", "record"],
            [
                "--disk",
                "/dev/vda",
                "step9",
                "--phase",
                "activate",
                "--bundle",
                "/data/update/b.tar",
                "--keyring",
                "/k.pem",
            ],
            ["--disk", "/dev/vda", "step9", "--phase", "confirm"],
            ["--disk", "/dev/vda", "step9-rollback"],
            ["--disk", "/dev/vda", "step10", "--phase", "pre"],
            ["--disk", "/dev/vda", "step10", "--phase", "post"],
            ["--disk", "/dev/vda", "step10-rollback"],
            ["--disk", "/dev/vda", "step11", "--keep", "mic1/data/raw/2026-12-05"],
            ["--disk", "/dev/vda", "step11-rollback"],
            ["--disk", "/dev/vda", "step12", "--confirm-delete", "DELETE X"],
        ]
        for argv in samples:
            ns = parser.parse_args(argv)
            assert callable(ns.func)
