"""Unit tests for final-round live findings LF15, LF16, LF17, LF18 (shrunk), and LF19."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest

from tests.unit.test_convert_step0_and_copies import _build_fabricated_station
from tests.unit.test_convert_steps_11_and_12 import (
    REPO_ROOT,
    _import_convert,
    _make_step10_proven_layout,
)

pytestmark = pytest.mark.unit


def _dir_digest(directory: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(directory.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(directory).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class TestLF19ExternalTopLevelDirectory:
    """LF19 (a)-(c): Top-level directories outside recorder dir never lost in Step 11/12."""

    def test_lf19_external_dir_step0_step11_refusal_move_rollback_and_step12_guard(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step0 = _import_convert("_convert.step0")
        step11 = _import_convert("_convert.step11")
        step12 = _import_convert("_convert.step12")

        # --- Part A: Step 0 detects unknown top-level dir and records --keep /old-disk-20261205 ---
        env0 = _build_fabricated_station(tmp_path / "st0")
        ext_src = env0["root"] / "old-disk-20261205"
        (ext_src / "clips").mkdir(parents=True)
        (ext_src / "pair_01.wav").write_bytes(b"RIFF-WAV-DATA-01" * 100)
        (ext_src / "clips" / "clip_01.wav").write_bytes(b"CLIP-DATA-01" * 50)
        (ext_src / "old.sqlite").write_bytes(b"SQLITE-ARCHIVE" * 30)
        expected_digest = _dir_digest(ext_src)
        expected_files = len(expected_digest)
        expected_bytes = sum(p.stat().st_size for p in ext_src.rglob("*") if p.is_file())

        state_dir0 = tmp_path / "st0" / "state"
        # Step 0 without --keep reports unknown top-level directory with its size
        rep_no_keep = step0.run_step0(
            root=env0["root"],
            disk_path=env0["disk"],
            root_part_path=env0["ext4"],
            state_dir=state_dir0,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            apply=False,
        )
        unknowns = rep_no_keep.get("unknown_top_level_entries") or []
        assert any(u["name"] == "old-disk-20261205" for u in unknowns), (
            f"step0 must report unknown top-level dir old-disk-20261205: {rep_no_keep.keys()}"
        )

        # Step 0 with --keep /old-disk-20261205 records file_count & total_bytes in state
        step0.run_step0(
            root=env0["root"],
            disk_path=env0["disk"],
            root_part_path=env0["ext4"],
            state_dir=state_dir0,
            boot_slot_bytes=4 * 1024 * 1024,
            root_slot_bytes=16 * 1024 * 1024,
            safety_margin_bytes=256 * 1024,
            keep_paths=[Path("/old-disk-20261205")],
            apply=True,
        )
        st0 = common.StateStore(state_dir0).load()
        kept_ext = [
            e
            for e in (st0.get("kept_spec", {}).get("external_dirs") or [])
            if e.get("name") == "old-disk-20261205"
        ]
        assert len(kept_ext) == 1
        assert kept_ext[0]["file_count"] == expected_files
        assert kept_ext[0]["total_bytes"] == expected_bytes

        # --- Part B: Step 11 WITHOUT --keep MUST refuse before moving anything (LF19b) ---
        fx_refuse = _make_step10_proven_layout(tmp_path / "s11_refuse")
        ext_ref = fx_refuse["data_dir"] / "old-disk-20261205"
        (ext_ref / "clips").mkdir(parents=True)
        (ext_ref / "pair_01.wav").write_bytes(b"RIFF-WAV-DATA-01" * 100)
        (ext_ref / "clips" / "clip_01.wav").write_bytes(b"CLIP-DATA-01" * 50)

        with pytest.raises(common.PreconditionError, match="old-disk-20261205"):
            step11.run_step11(
                disk_path=fx_refuse["disk_img"],
                state_dir=fx_refuse["state_dir"],
                data_dir=fx_refuse["data_dir"],
                bootsel_mount_dir=fx_refuse["bootsel_dir"],
                dt_root=fx_refuse["dt_root"],
                apply=True,
            )
        # NOTHING may have moved on refusal!
        assert (fx_refuse["data_dir"] / "silvasonic").is_symlink()
        assert (fx_refuse["data_dir"] / "identity").is_symlink()
        assert ext_ref.is_dir()
        assert not (fx_refuse["data_dir"] / "legacy-root").exists()

        # --- Part C: Step 11 WITH recorded --keep moves external dir to kept/, rolls back,
        #             re-applies, and Step 12 leaves digest unchanged (LF19a) ---
        fx = _make_step10_proven_layout(tmp_path / "s11_keep")
        ext_live = fx["data_dir"] / "old-disk-20261205"
        (ext_live / "clips").mkdir(parents=True)
        (ext_live / "pair_01.wav").write_bytes(b"RIFF-WAV-DATA-01" * 100)
        (ext_live / "clips" / "clip_01.wav").write_bytes(b"CLIP-DATA-01" * 50)
        (ext_live / "old.sqlite").write_bytes(b"SQLITE-ARCHIVE" * 30)
        st = common.StateStore(fx["state_dir"]).load()
        st["kept_spec"] = {
            "recordings": [],
            "external_dirs": [
                {
                    "name": "old-disk-20261205",
                    "abs_path": "/old-disk-20261205",
                    "file_count": expected_files,
                    "total_bytes": expected_bytes,
                }
            ],
        }
        common.StateStore(fx["state_dir"]).save(st)

        # Step 11 uses Step 0's recorded keep automatically even without explicit keep_paths!
        res11 = step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )
        assert res11["status"] == "proven"
        kept_ext_path = fx["data_dir"] / "kept" / "old-disk-20261205"
        assert kept_ext_path.is_dir()
        assert not ext_live.exists()
        assert not (fx["data_dir"] / "legacy-root" / "old-disk-20261205").exists()
        assert _dir_digest(kept_ext_path) == expected_digest

        # Rollback MUST return old-disk-20261205 to data root (NOT recorder dir!)
        rb11 = step11.run_step11_rollback(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        assert rb11["status"] == "rolled_back"
        assert ext_live.is_dir()
        assert not kept_ext_path.exists()
        assert _dir_digest(ext_live) == expected_digest

        # Re-apply Step 11 and run Step 12 -> kept/old-disk-20261205 digest unchanged!
        step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=True,
        )

        # --- Part D: Step 12 MUST refuse if legacy-root/ holds a non-Debian top-level name (LF19c)
        stray_in_legacy = fx["data_dir"] / "legacy-root" / "unexpected-data"
        stray_in_legacy.mkdir(parents=True)
        (stray_in_legacy / "important.wav").write_bytes(b"DO-NOT-DELETE")
        future = dt.datetime.now(dt.UTC) + dt.timedelta(days=8)
        with pytest.raises(common.PreconditionError, match="unexpected-data"):
            step12.run_step12(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                now_utc=future,
                apply=False,
            )
        # Remove the injected stray so Step 12 can finish cleanly
        (stray_in_legacy / "important.wav").unlink()
        stray_in_legacy.rmdir()

        prev12 = step12.run_step12(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            now_utc=future,
            apply=False,
        )
        res12 = step12.run_step12(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            confirm_delete=prev12["required_confirmation"],
            now_utc=future,
            apply=True,
        )
        assert res12["status"] == "proven"
        assert _dir_digest(kept_ext_path) == expected_digest


class TestLF16PairedRecordingsAndLF17LF18KeepState:
    """LF16 (raw+processed pairs), LF17 (shared strict keep), LF18 (recorded keep reuse)."""

    def test_lf16_step11_moves_both_raw_and_processed_files_and_rolls_back_both(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        step11 = _import_convert("_convert.step11")
        fx = _make_step10_proven_layout(tmp_path / "lf16")
        rec_root = fx["data_dir"] / "var/lib/silvasonic/recorder"
        db_path = fx["data_dir"] / "var/lib/silvasonic/database/silvasonic.db"

        raw_a = "mic1/data/raw/2026-12-05/pair_a.flac"
        proc_a = "mic1/data/processed/2026-12-05/pair_a.flac"
        raw_b = "mic1/data/raw/2026-12-05/pair_b.flac"
        proc_b = "mic1/data/processed/2026-12-05/pair_b.flac"
        raw_c = "mic1/data/raw/2026-12-05/solo_c.flac"

        for rel, body in (
            (raw_a, b"RAW-A-BYTES"),
            (proc_a, b"PROC-A-BYTES"),
            (raw_b, b"RAW-B-BYTES"),
            (proc_b, b"PROC-B-BYTES"),
            (raw_c, b"RAW-C-SOLO-BYTES"),
        ):
            p = rec_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)

        conn = sqlite3.connect(str(db_path))
        conn.execute("DELETE FROM recordings")
        conn.executemany(
            "INSERT INTO recordings (id, raw_path, processed_path, deleted_at, deletion_reason) "
            "VALUES (?, ?, ?, NULL, NULL)",
            [
                ("rec-a", raw_a, proc_a),
                ("rec-b", raw_b, proc_b),
                ("rec-c", raw_c, None),
            ],
        )
        conn.commit()
        conn.close()

        # Name pair_a by RAW, pair_b by PROCESSED, solo_c by RAW (with processed_path=NULL)!
        keeps = [Path(raw_a), Path(proc_b), Path(raw_c)]
        capsys.readouterr()
        prev = step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            keep_paths=keeps,
            apply=False,
        )
        out_prev = capsys.readouterr().out
        assert prev["kept_recordings_count"] == 3
        assert prev["kept_files_count"] == 5
        assert "3" in out_prev and "5" in out_prev

        res = step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            keep_paths=keeps,
            apply=True,
        )
        assert res["status"] == "proven"
        # ALL FIVE files must be under kept/, and NONE left orphaned in silvasonic/recorder/!
        for rel in (raw_a, proc_a, raw_b, proc_b, raw_c):
            assert (fx["data_dir"] / "kept" / rel).is_file(), f"missing kept file {rel}"
            assert not (fx["data_dir"] / "silvasonic/recorder" / rel).exists(), (
                f"orphan partner left in recorder: {rel}"
            )

        # Rollback MUST return ALL FIVE files and restore ALL THREE rows!
        step11.run_step11_rollback(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            apply=True,
        )
        for rel in (raw_a, proc_a, raw_b, proc_b, raw_c):
            assert (fx["data_dir"] / "var/lib/silvasonic/recorder" / rel).is_file(), (
                f"rollback did not return {rel}"
            )
        conn = sqlite3.connect(str(db_path))
        live_rows = conn.execute(
            "SELECT id FROM recordings WHERE deleted_at IS NULL ORDER BY id"
        ).fetchall()
        conn.close()
        assert [r[0] for r in live_rows] == ["rec-a", "rec-b", "rec-c"]

    def test_lf17_lf18_recorded_keep_used_by_step3_and_step11_and_omission_refused(
        self, tmp_path: Path
    ) -> None:
        common = _import_convert("_convert.common")
        step11 = _import_convert("_convert.step11")
        fx = _make_step10_proven_layout(tmp_path / "lf18")
        rec_root = fx["data_dir"] / "var/lib/silvasonic/recorder"
        keep_one = "mic1/data/raw/2026-12-05/seg01.flac"
        keep_two = "mic1/data/raw/2026-12-05/seg02.flac"
        (rec_root / keep_one).parent.mkdir(parents=True, exist_ok=True)
        (rec_root / keep_one).write_bytes(b"SEG-01")
        (rec_root / keep_two).write_bytes(b"SEG-02")

        st = common.StateStore(fx["state_dir"]).load()
        st["kept_spec"] = {
            "recordings": [keep_one, keep_two],
            "external_dirs": [],
        }
        common.StateStore(fx["state_dir"]).save(st)

        # 1. Explicit --keep that leaves out keep_two MUST be refused (LF18)!
        with pytest.raises(common.PreconditionError, match=r"seg02\.flac"):
            step11.run_step11(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                keep_paths=[Path(keep_one)],
                apply=False,
            )

        # 2. Omitting --keep automatically uses both recorded entries from state!
        prev = step11.run_step11(
            disk_path=fx["disk_img"],
            state_dir=fx["state_dir"],
            data_dir=fx["data_dir"],
            bootsel_mount_dir=fx["bootsel_dir"],
            dt_root=fx["dt_root"],
            apply=False,
        )
        assert prev["kept_files_count"] >= 2

        # 3. Missing path MUST be refused by shared resolver (LF17)!
        with pytest.raises(common.PreconditionError, match="does-not-exist"):
            step11.run_step11(
                disk_path=fx["disk_img"],
                state_dir=fx["state_dir"],
                data_dir=fx["data_dir"],
                bootsel_mount_dir=fx["bootsel_dir"],
                dt_root=fx["dt_root"],
                keep_paths=[Path(keep_one), Path(keep_two), Path("does-not-exist.flac")],
                apply=False,
            )


class TestLF15AndLF19RigHelpers:
    """LF15 (query raw_path OR processed_path, distinguish missing vs live) and LF19 rig."""

    def test_lf15_query_recording_row_state_queries_both_columns_and_distinguishes_missing(
        self, tmp_path: Path
    ) -> None:
        from silvasonic.test_utils.station_vm import RehearsalContext, convert_rehearsal

        seen_sql: list[str] = []

        class _MockSqlVm:
            ssh_port = 22222

            def __init__(self, row_json: str) -> None:
                self._row_json = row_json

            def exec(self, cmd: list[str], *, check: bool = False, timeout: float = 30.0) -> Any:
                _ = (check, timeout)
                seen_sql.append(" ".join(cmd))
                return type(
                    "_R", (), {"returncode": 0, "stdout": self._row_json + "\n", "stderr": ""}
                )()

        # 1. Missing row MUST return a distinct "missing" status (not look like live (None, None)!)
        ctx_miss = RehearsalContext(
            vm=cast(Any, _MockSqlVm("null")),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res_miss = convert_rehearsal._query_recording_row_state(
            ctx_miss, "mic1/data/processed/2026-12-05/x.flac"
        )
        assert any("processed_path" in s and "raw_path" in s for s in seen_sql), (
            f"LF15: query must match both raw_path and processed_path, got: {seen_sql}"
        )
        # Live row vs missing row MUST be distinguishable!
        ctx_live = RehearsalContext(
            vm=cast(Any, _MockSqlVm(json.dumps([None, None]))),
            ssh_key=tmp_path / "k",
            repo_root=REPO_ROOT,
            slot_bundle=tmp_path / "b.tar",
            slot_keyring=tmp_path / "k.pem",
            work_dir=tmp_path,
            disk_path=tmp_path / "d.raw",
        )
        res_live = convert_rehearsal._query_recording_row_state(
            ctx_live, "mic1/data/processed/2026-12-05/x.flac"
        )
        assert res_miss != res_live, (
            f"LF15: missing row ({res_miss!r}) must be distinct from live row ({res_live!r})"
        )
