"""Step 11: Retire today's system by atomic renames only (ADR-0044 §5.6 row 11, R8, R17).

Uses Linux ``renameat2(AT_FDCWD, a, AT_FDCWD, b, RENAME_EXCHANGE)`` with parent
directory ``fsync`` so ``silvasonic`` and ``identity`` on ``data`` ALWAYS resolve
to the real data root and real identity directory at every instant — across any
kill point in both forward execution and rollback.

Kept recordings decision (R8):
  Recordings named with ``--keep`` (e.g. 5 December) are moved out of
  ``<data>/silvasonic/recorder/`` into ``<data>/kept/`` by ``os.rename`` so the
  Janitor and Step 12 never touch them. Because ``recordings.raw_path`` is resolved
  strictly below ``/var/lib/silvasonic/recorder/``, moving a file out of the
  Recorder workspace without updating the database would leave a live row pointing
  at a missing file. Step 11 therefore soft-deletes the moved rows
  (``deleted_at = <utc_epoch_us>``, ``deletion_reason = 'retention'``) while
  leaving clip files and detections rows intact for rollback, guaranteeing every
  live row (``deleted_at IS NULL``) points at a file that exists.
  ``step11-rollback`` moves the files back by rename and clears ``deleted_at`` /
  ``deletion_reason`` on both the recorded IDs and any moved paths marked
  ``retention`` or ``missing``.
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import json
import os
import platform
import pwd
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from _convert import gpt, slot_bridge
from _convert.common import (
    AB_AND_TOOL_TOP_LEVEL_ENTRIES,
    DEBIAN_TOP_LEVEL_ENTRIES,
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    dir_file_count_and_bytes,
    emit_kill_point,
    find_unknown_top_level_entries,
    fingerprint_from_table,
    fsync_directory,
    invalidate_steps_after,
    merge_and_enforce_recorded_keeps,
    require_copies_verified,
    require_no_later_step_proven,
    require_step12_not_started,
    require_step_proven,
    utc_now_iso,
    verify_disk_fingerprint,
)

DEFAULT_BOOTSEL_MOUNT = Path("/run/silvasonic-convert/mnt-bootsel")

#: Linux ``renameat2`` syscall numbers and flags (``linux/fs.h``).
_SYS_RENAMEAT2: dict[str, int] = {"x86_64": 316, "aarch64": 276}
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2

#: Top-level names on ``data`` that belong to the A/B layout and never move to ``legacy-root/``.
_AB_DATA_TOP_ENTRIES: frozenset[str] = AB_AND_TOOL_TOP_LEVEL_ENTRIES | frozenset({"lost+found"})

#: Subdirectory inside ``legacy-root/`` holding excluded files moved out of ``identity/``.
_EXCLUDED_IDENTITY_SUBDIR = "etc-silvasonic-excluded"

_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def rename_exchange(path_a: Path, path_b: Path) -> None:
    """Atomically exchange *path_a* and *path_b* via Linux ``renameat2(RENAME_EXCHANGE)``.

    Both paths must reside on the same filesystem. Syncs both parent directories
    immediately afterwards so the exchange is durable on power loss.
    """
    arch = platform.machine()
    nr = _SYS_RENAMEAT2.get(arch)
    if nr is None:
        raise ConvertError(f"unsupported architecture for renameat2 syscall: {arch!r}")

    libc = ctypes.CDLL(None, use_errno=True)
    raw_a = os.fsencode(path_a)
    raw_b = os.fsencode(path_b)
    rc = int(
        libc.syscall(
            ctypes.c_long(nr),
            ctypes.c_int(_AT_FDCWD),
            ctypes.c_char_p(raw_a),
            ctypes.c_int(_AT_FDCWD),
            ctypes.c_char_p(raw_b),
            ctypes.c_uint(_RENAME_EXCHANGE),
        )
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"renameat2(RENAME_EXCHANGE, {path_a}, {path_b}): {os.strerror(err)}")

    fsync_directory(path_a.parent)
    if path_b.parent.resolve() != path_a.parent.resolve():
        fsync_directory(path_b.parent)


def _utc_epoch_us() -> int:
    return (dt.datetime.now(dt.UTC) - _EPOCH) // dt.timedelta(microseconds=1)


def _db_owner_name(db_path: Path) -> str | None:
    try:
        uid = db_path.stat().st_uid
    except OSError:
        return None
    if uid == 0:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


#: Maximum paths or IDs per SQLite ``IN (...)`` batch (staying far below 32,766 limit, M1).
_SQL_CHUNK_SIZE = 400


def _run_db_recording_update(
    *,
    db_path: Path,
    mode: str,
    rel_paths: Sequence[str] = (),
    recording_ids: Sequence[str] = (),
    runuser_bin: str = "runuser",
) -> list[str]:
    """Soft-delete or restore ``recordings`` rows in *db_path*, dropping to DB owner if root.

    Passes the JSON request on stdin (avoiding Linux's 128 KiB ``MAX_ARG_STRLEN`` limit) and
    chunks every ``IN (...)`` query into ``_SQL_CHUNK_SIZE`` slices (avoiding SQLite's bind
    parameter limit on large ``--keep`` directories, M1).
    """
    if not db_path.is_file():
        return []
    if mode == "soft_delete" and not rel_paths:
        return []
    if mode == "restore" and not rel_paths and not recording_ids:
        return []

    now_us = _utc_epoch_us()
    payload = json.dumps(
        {
            "db_path": str(db_path),
            "mode": mode,
            "rel_paths": list(rel_paths),
            "recording_ids": list(recording_ids),
            "now_us": now_us,
            "chunk_size": _SQL_CHUNK_SIZE,
        }
    )
    helper_py = (
        "import json, sqlite3, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "chunk = max(1, int(req.get('chunk_size', 400)))\n"
        "conn = sqlite3.connect(req['db_path'])\n"
        "try:\n"
        "    tables = {r[0] for r in conn.execute("
        "\"SELECT name FROM sqlite_master WHERE type='table'\").fetchall()}\n"
        "    if 'recordings' not in tables:\n"
        "        print('[]')\n"
        "        raise SystemExit(0)\n"
        "    if req['mode'] == 'soft_delete':\n"
        "        rels = req['rel_paths']\n"
        "        live_ids = set()\n"
        "        for i in range(0, len(rels), chunk):\n"
        "            part = rels[i:i + chunk]\n"
        "            ph = ','.join('?' for _ in part)\n"
        "            rows = conn.execute(\n"
        "                f'SELECT id FROM recordings WHERE deleted_at IS NULL '\n"
        "                f'AND (raw_path IN ({ph}) OR processed_path IN ({ph}))',\n"
        "                [*part, *part],\n"
        "            ).fetchall()\n"
        "            live_ids.update(str(r[0]) for r in rows)\n"
        "        sorted_live = sorted(live_ids)\n"
        "        for i in range(0, len(sorted_live), chunk):\n"
        "            part_ids = sorted_live[i:i + chunk]\n"
        "            iph = ','.join('?' for _ in part_ids)\n"
        "            conn.execute(\n"
        '                "UPDATE recordings SET deleted_at = ?, "\n'
        "                \"deletion_reason = 'retention' \"\n"
        "                f'WHERE id IN ({iph})',\n"
        "                [req['now_us'], *part_ids],\n"
        "            )\n"
        "        if sorted_live:\n"
        "            conn.commit()\n"
        "        all_ids = set()\n"
        "        for i in range(0, len(rels), chunk):\n"
        "            part = rels[i:i + chunk]\n"
        "            ph = ','.join('?' for _ in part)\n"
        "            rows = conn.execute(\n"
        "                f\"SELECT id FROM recordings WHERE deletion_reason = 'retention' \"\n"
        "                f'AND (raw_path IN ({ph}) OR processed_path IN ({ph}))',\n"
        "                [*part, *part],\n"
        "            ).fetchall()\n"
        "            all_ids.update(str(r[0]) for r in rows)\n"
        "        print(json.dumps(sorted(all_ids)))\n"
        "    else:\n"
        "        ids = list(req['recording_ids'])\n"
        "        for i in range(0, len(ids), chunk):\n"
        "            part_ids = ids[i:i + chunk]\n"
        "            iph = ','.join('?' for _ in part_ids)\n"
        "            conn.execute(\n"
        "                f'UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL '\n"
        "                f'WHERE id IN ({iph})',\n"
        "                part_ids,\n"
        "            )\n"
        "        rels = req['rel_paths']\n"
        "        for i in range(0, len(rels), chunk):\n"
        "            part = rels[i:i + chunk]\n"
        "            ph = ','.join('?' for _ in part)\n"
        "            conn.execute(\n"
        '                f"UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL "\n'
        "                f\"WHERE deletion_reason IN ('retention', 'missing') \"\n"
        "                f'AND (raw_path IN ({ph}) OR processed_path IN ({ph}))',\n"
        "                [*part, *part],\n"
        "            )\n"
        "        conn.commit()\n"
        "        print(json.dumps(ids))\n"
        "finally:\n"
        "    conn.close()\n"
    )

    owner = _db_owner_name(db_path) if os.geteuid() == 0 else None
    if owner is not None:
        cmd = [runuser_bin, "-u", owner, "--", sys.executable, "-I", "-B", "-c", helper_py]
        proc = subprocess.run(cmd, input=payload, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise ConvertError(
                f"database update ({mode}) failed as {owner} (rc={proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        return [str(x) for x in json.loads(proc.stdout.strip() or "[]")]

    # Direct in-process SQLite execution when unprivileged or root-owned DB
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "recordings" not in tables:
            return []
        if mode == "soft_delete":
            rels = list(rel_paths)
            live_ids: set[str] = set()
            for i in range(0, len(rels), _SQL_CHUNK_SIZE):
                part = rels[i : i + _SQL_CHUNK_SIZE]
                ph = ",".join("?" for _ in part)
                rows = conn.execute(
                    f"SELECT id FROM recordings WHERE deleted_at IS NULL "
                    f"AND (raw_path IN ({ph}) OR processed_path IN ({ph}))",
                    [*part, *part],
                ).fetchall()
                live_ids.update(str(r[0]) for r in rows)
            sorted_live = sorted(live_ids)
            for i in range(0, len(sorted_live), _SQL_CHUNK_SIZE):
                part_ids = sorted_live[i : i + _SQL_CHUNK_SIZE]
                iph = ",".join("?" for _ in part_ids)
                conn.execute(
                    f"UPDATE recordings SET deleted_at = ?, deletion_reason = 'retention' "
                    f"WHERE id IN ({iph})",
                    [now_us, *part_ids],
                )
            if sorted_live:
                conn.commit()
            all_ids: set[str] = set()
            for i in range(0, len(rels), _SQL_CHUNK_SIZE):
                part = rels[i : i + _SQL_CHUNK_SIZE]
                ph = ",".join("?" for _ in part)
                rows = conn.execute(
                    f"SELECT id FROM recordings WHERE deletion_reason = 'retention' "
                    f"AND (raw_path IN ({ph}) OR processed_path IN ({ph}))",
                    [*part, *part],
                ).fetchall()
                all_ids.update(str(r[0]) for r in rows)
            return sorted(all_ids)

        ids = list(recording_ids)
        for i in range(0, len(ids), _SQL_CHUNK_SIZE):
            part_ids = ids[i : i + _SQL_CHUNK_SIZE]
            iph = ",".join("?" for _ in part_ids)
            conn.execute(
                f"UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL "
                f"WHERE id IN ({iph})",
                part_ids,
            )
        if rel_paths:
            rels = list(rel_paths)
            for i in range(0, len(rels), _SQL_CHUNK_SIZE):
                part = rels[i : i + _SQL_CHUNK_SIZE]
                ph = ",".join("?" for _ in part)
                conn.execute(
                    f"UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL "
                    f"WHERE deletion_reason IN ('retention', 'missing') "
                    f"AND (raw_path IN ({ph}) OR processed_path IN ({ph}))",
                    [*part, *part],
                )
        conn.commit()
        return ids
    finally:
        conn.close()


def _expand_kept_recording_pairs(
    *,
    db_path: Path,
    recorder_root: Path,
    kept_root: Path,
    seed_rels: Sequence[str],
) -> tuple[list[str], int, int]:
    """Expand kept recording paths to include both ``raw_path`` and ``processed_path`` (LF16).

    Returns ``(all_file_rels, recording_count, total_bytes)``.
    """
    if not seed_rels:
        return [], 0, 0
    expanded: set[str] = set(seed_rels)
    matched_ids: set[str] = set()
    covered_rels: set[str] = set()

    if db_path.is_file():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "recordings" in tables:
                rels = sorted(expanded)
                for i in range(0, len(rels), _SQL_CHUNK_SIZE):
                    part = rels[i : i + _SQL_CHUNK_SIZE]
                    ph = ",".join("?" for _ in part)
                    rows = conn.execute(
                        f"SELECT id, raw_path, processed_path FROM recordings "
                        f"WHERE raw_path IN ({ph}) OR processed_path IN ({ph})",
                        [*part, *part],
                    ).fetchall()
                    for rid, raw_p, proc_p in rows:
                        matched_ids.add(str(rid))
                        for partner in (raw_p, proc_p):
                            if not isinstance(partner, str) or not partner.strip():
                                continue
                            rel = partner.strip()
                            covered_rels.add(rel)
                            if (recorder_root / rel).is_file() or (kept_root / rel).is_file():
                                expanded.add(rel)
        finally:
            conn.close()

    unindexed_count = len(set(seed_rels) - covered_rels)
    recording_count = len(matched_ids) + unindexed_count
    sorted_files = sorted(expanded)
    total_bytes = 0
    for rel in sorted_files:
        cand = recorder_root / rel
        if not cand.is_file():
            cand = kept_root / rel
        if cand.is_file() and not cand.is_symlink():
            total_bytes += int(cand.lstat().st_size)
    return sorted_files, recording_count, total_bytes


def _prune_empty_dirs(directory: Path, *, stop_at: Path) -> None:
    """Remove empty parent directories upward until *stop_at* (exclusive)."""
    cur = directory
    stop_res = stop_at.resolve()
    while cur.resolve() != stop_res:
        try:
            cur.rmdir()
        except OSError:
            break
        fsync_directory(cur.parent)
        cur = cur.parent


def _verify_gpt(disk_path: Path, state: dict[str, Any]) -> None:
    rec_fp = state.get("disk_fingerprint", {})
    sector_size = int(rec_fp.get("sector_size", 512))
    table = gpt.parse_disk_table(disk_path, sector_size=sector_size)
    if table.table_type != "gpt" or len(table.partitions) < 6:
        raise PreconditionError("step 11 requires the 6-partition GPT")
    verify_disk_fingerprint(state, fingerprint_from_table(disk_path, table))


@contextlib.contextmanager
def _open_bootsel(
    *,
    boot_part_path: Path | None,
    bootsel_mount_dir: Path | None,
    writable: bool,
) -> Any:
    if bootsel_mount_dir is not None:
        yield bootsel_mount_dir
        return
    dev = boot_part_path or Path("/dev/disk/by-partlabel/bootsel")
    with slot_bridge.mount_partition(
        dev, fstype="vfat", mountpoint=DEFAULT_BOOTSEL_MOUNT, writable=writable
    ) as mnt:
        yield mnt


def _verify_autoboot_and_confirmed_slot(
    *,
    data_dir: Path,
    boot_part_path: Path | None,
    bootsel_mount_dir: Path | None,
    dt_root: Path | None,
    slot_lib_dir: Path | None,
) -> str:
    """Refuse Step 11 unless ``autoboot.txt`` and state confirm the running image slot (M2)."""
    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=False
    ) as p1_dir:
        return slot_bridge.verify_confirmed_running_image_slot(
            data_dir=data_dir,
            bootsel_dir=p1_dir,
            dt_root=dt_root,
            slot_lib_dir=slot_lib_dir,
            step_label="step 11",
            require_dt=False,
        )


def _exempt_top_entries(data_dir: Path, state_dir: Path) -> set[str]:
    """Return top-level names under *data_dir* that Step 11 must never move (LF11, L4, L13)."""
    exempt = set(_AB_DATA_TOP_ENTRIES)
    data_res = data_dir.resolve()
    state_res = state_dir.resolve()
    if state_res != data_res and state_res.is_relative_to(data_res):
        top = state_res.relative_to(data_res).parts[0]
        if top in DEBIAN_TOP_LEVEL_ENTRIES:
            raise PreconditionError(
                f"refusing step 11: --state-dir ({state_dir}) lies inside legacy Debian "
                f"directory '/{top}'; move conversion state to /silvasonic-convert "
                "(or /data/silvasonic-convert) first"
            )
        exempt.add(top)
    return exempt


def run_step11(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path = Path("/data"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    dt_root: Path | None = None,
    slot_lib_dir: Path | None = None,
    keep_paths: Sequence[Path] = (),
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Retire today's system by atomic ``renameat2(RENAME_EXCHANGE)`` and renames only (R8, R17)."""
    store = StateStore(state_dir)
    state = store.load()
    require_copies_verified(state)
    require_step_proven(state, 10)
    require_no_later_step_proven(state, 11)
    require_step12_not_started(state, action="run step 11")
    _verify_gpt(disk_path, state)
    _verify_autoboot_and_confirmed_slot(
        data_dir=data_dir,
        boot_part_path=boot_part_path,
        bootsel_mount_dir=bootsel_mount_dir,
        dt_root=dt_root,
        slot_lib_dir=slot_lib_dir,
    )

    silv_link = data_dir / "silvasonic"
    ident_link = data_dir / "identity"
    if not (silv_link.exists() or silv_link.is_symlink()):
        raise PreconditionError(f"missing {silv_link}; cannot retire today's system")
    if not (ident_link.exists() or ident_link.is_symlink()):
        raise PreconditionError(f"missing {ident_link}; cannot retire today's system")

    # Resolve kept recordings and external top-level directories via shared keep logic
    # (LF17, LF18, LF19a, M2). Persisted planned keep entries from an in_progress or
    # prior run are inherited when --keep is omitted and enforced against a narrower --keep.
    step11_prev = dict(state.get("step11") or {})
    step11_status = str(state.get("steps", {}).get("11", {}).get("status") or "")
    step11_in_progress = step11_status == "in_progress"
    planned_prev_recs = [
        str(x)
        for x in (
            *(step11_prev.get("planned_kept_recordings") or ()),
            *(step11_prev.get("moved_kept_recordings") or ()),
        )
        if str(x).strip()
    ]
    planned_prev_exts = [
        str(x)
        for x in (
            *(step11_prev.get("planned_external_dirs") or ()),
            *(step11_prev.get("moved_external_dirs") or ()),
        )
        if str(x).strip()
    ]
    effective_keep_state = state
    if step11_status in ("in_progress", "proven") and (planned_prev_recs or planned_prev_exts):
        base_spec = dict(state.get("kept_spec") or {})
        merged_recs = list(
            dict.fromkeys([*(base_spec.get("recordings") or ()), *planned_prev_recs])
        )
        base_exts = [dict(x) for x in (base_spec.get("external_dirs") or ()) if isinstance(x, dict)]
        have_ext_names = {str(x.get("name")) for x in base_exts if x.get("name")}
        for ename in planned_prev_exts:
            if ename not in have_ext_names:
                base_exts.append({"name": ename, "abs_path": f"/{ename}"})
                have_ext_names.add(ename)
        effective_keep_state = {
            **state,
            "kept_spec": {
                "recordings": merged_recs,
                "external_dirs": base_exts,
            },
        }
    kept_dir = data_dir / "kept"
    recorder_dir = (data_dir / "silvasonic").resolve() / "recorder"
    db_path_pre = (data_dir / "silvasonic").resolve() / "database" / "silvasonic.db"
    resolved_keeps, used_recorded_keeps = merge_and_enforce_recorded_keeps(
        effective_keep_state,
        keep_paths,
        root_dir=data_dir,
        recorder_dir=recorder_dir,
        kept_root=kept_dir,
        already_moved_recordings=sorted(set(planned_prev_recs)),
        already_moved_external_dirs=sorted(set(planned_prev_exts)),
        allow_unrecorded_kept_resume=step11_in_progress,
    )
    if used_recorded_keeps:
        total_rec_k = len(resolved_keeps.recording_entries) + len(resolved_keeps.external_dirs)
        print(f"Using {total_rec_k} recorded --keep entry/entries from conversion state.")

    # LF16: Expand kept recordings to include BOTH raw_path and processed_path of every row.
    kept_rels, kept_recordings_count, kept_recording_bytes = _expand_kept_recording_pairs(
        db_path=db_path_pre,
        recorder_root=recorder_dir,
        kept_root=kept_dir,
        seed_rels=resolved_keeps.recording_rels,
    )

    # LF19(a): Compare external directories against Step 0's recorded counts when present.
    recorded_ext_by_name: dict[str, dict[str, Any]] = {}
    for item in (state.get("kept_spec") or {}).get("external_dirs") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            recorded_ext_by_name[item["name"]] = item
    for ext_d in resolved_keeps.external_dirs:
        rec_ext = recorded_ext_by_name.get(ext_d["name"])
        if rec_ext is not None:
            exp_fc = rec_ext.get("file_count")
            exp_tb = rec_ext.get("total_bytes")
            if (exp_fc is not None and int(exp_fc) != int(ext_d["file_count"])) or (
                exp_tb is not None and int(exp_tb) != int(ext_d["total_bytes"])
            ):
                raise PreconditionError(
                    f"kept external directory /{ext_d['name']} changed since step 0: "
                    f"recorded=({exp_fc} files, {exp_tb} bytes), "
                    f"current=({ext_d['file_count']} files, {ext_d['total_bytes']} bytes)"
                )

    exempt_top = _exempt_top_entries(data_dir, state_dir)
    kept_ext_names = set(resolved_keeps.external_dir_names)

    # LF19(b): Refuse BEFORE moving anything if any top-level entry is outside Debian + A/B + keep!
    unknown_top = find_unknown_top_level_entries(data_dir, exempt_names=exempt_top | kept_ext_names)
    if unknown_top:
        details = "; ".join(
            f"/{u['name']} ({u['file_count']} file(s), {u['total_bytes']} bytes)"
            for u in unknown_top
        )
        raise PreconditionError(
            "refusing step 11: unexpected top-level entry/entries on data outside Debian "
            f"system layout and --keep: {details}. Pass --keep /<name> to preserve in kept/ "
            "or remove them before running step 11."
        )

    excluded_id_files = list(
        dict.fromkeys(
            [
                *(state.get("step7", {}).get("unreferenced_identity_files") or []),
                "stage2-migration",
                "cutover-state.json",
            ]
        )
    )
    ident_resolved = ident_link.resolve()
    excluded_present = [
        rel
        for rel in excluded_id_files
        if (ident_resolved / rel).exists() or (ident_resolved / rel).is_symlink()
    ]

    old_top_entries = sorted(
        p.name for p in data_dir.iterdir() if p.name not in (exempt_top | kept_ext_names)
    )

    excl_display = ", ".join(excluded_present) if excluded_present else "none"
    ext_display = (
        ", ".join(
            f"/{d['name']} ({d['file_count']} file(s), {d['total_bytes']} bytes)"
            for d in resolved_keeps.external_dirs
        )
        if resolved_keeps.external_dirs
        else "none"
    )
    plan = [
        f"Step 11 plan (retire today's system by atomic renames only) on {data_dir}:",
        "  1. renameat2(RENAME_EXCHANGE): var/lib/silvasonic <-> silvasonic + fsync parents",
        "  2. renameat2(RENAME_EXCHANGE): etc/silvasonic <-> identity + fsync parents",
        f"  3. Move excluded identity files ({len(excluded_present)}: {excl_display}) into "
        f"legacy-root/{_EXCLUDED_IDENTITY_SUBDIR}/",
        f"  4. Move old root entries ({len(old_top_entries)}: {', '.join(old_top_entries[:8])}) "
        "into legacy-root/ by rename",
        f"  5. Move {kept_recordings_count} kept recording(s) "
        f"({len(kept_rels)} file(s), {kept_recording_bytes} bytes) into kept/ by rename and "
        "soft-delete matching live recordings rows like the Janitor (deletion_reason='retention')",
        f"  5b. Move kept external directories ({len(resolved_keeps.external_dirs)}: "
        f"{ext_display}) whole into kept/ by single rename (no DB rows touched)",
        "  6. On partition 1 (bootsel): move everything except autoboot.txt into legacy-boot/",
        "  - Today's system will no longer boot after this step (reversible via step11-rollback)",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "old_top_entries": old_top_entries,
            "excluded_identity_files": excluded_present,
            "kept_recordings_count": kept_recordings_count,
            "kept_files_count": len(kept_rels),
            "kept_recording_bytes": kept_recording_bytes,
            "kept_external_dirs": [dict(d) for d in resolved_keeps.external_dirs],
        }

    step11_rec = dict(state.get("step11") or {})
    moved_excluded: list[str] = list(step11_rec.get("moved_excluded_identity") or [])
    moved_old_top: list[str] = list(step11_rec.get("moved_old_top_entries") or [])
    moved_kept: list[str] = list(step11_rec.get("moved_kept_recordings") or [])
    moved_external_dirs: list[str] = list(step11_rec.get("moved_external_dirs") or [])
    soft_deleted_ids: list[str] = list(step11_rec.get("soft_deleted_recording_ids") or [])
    moved_boot_entries: list[str] = list(step11_rec.get("moved_boot_entries") or [])

    # M2: persist Step 11 in_progress AND the resolved keep set BEFORE the first rename so
    # rollbacks refuse mid-run, step11-rollback knows every external dir even after a kill,
    # and a resumed/second run inherits the keep set and refuses any narrower --keep.
    planned_recs_merged = sorted(set(planned_prev_recs) | set(kept_rels))
    planned_exts_merged = sorted(set(planned_prev_exts) | set(kept_ext_names))
    if (
        state.get("steps", {}).get("11", {}).get("status") != "in_progress"
        or step11_rec.get("planned_kept_recordings") != planned_recs_merged
        or step11_rec.get("planned_external_dirs") != planned_exts_merged
    ):
        state["steps"]["11"] = {
            "status": "in_progress",
            "started_at": state.get("steps", {}).get("11", {}).get("started_at") or utc_now_iso(),
        }
        step11_rec["planned_kept_recordings"] = planned_recs_merged
        step11_rec["planned_external_dirs"] = planned_exts_merged
        state["step11"] = step11_rec
        store.save(state)

    # 1. RENAME_EXCHANGE: var/lib/silvasonic <-> silvasonic (atomic, idempotent on resume)
    if silv_link.is_symlink():
        real_silv = data_dir / os.readlink(silv_link)
        if not real_silv.is_dir():
            raise PreconditionError(f"silvasonic symlink target missing: {real_silv}")
        emit_kill_point(hook, "step11.before_exchange_silvasonic")
        rename_exchange(real_silv, silv_link)
        emit_kill_point(hook, "step11.after_exchange_silvasonic")

    # 2. RENAME_EXCHANGE: etc/silvasonic <-> identity (atomic, idempotent on resume)
    if ident_link.is_symlink():
        real_ident = data_dir / os.readlink(ident_link)
        if not real_ident.is_dir():
            raise PreconditionError(f"identity symlink target missing: {real_ident}")
        emit_kill_point(hook, "step11.before_exchange_identity")
        rename_exchange(real_ident, ident_link)
        emit_kill_point(hook, "step11.after_exchange_identity")

    legacy_root = data_dir / "legacy-root"
    legacy_root.mkdir(parents=True, exist_ok=True)
    fsync_directory(data_dir)

    # 3. Move non-carried files out of identity/ into legacy-root/etc-silvasonic-excluded/ (H1).
    # Expand directories into individual file moves so having both 'stage2-migration/state.json'
    # (recorded by Step 7) and 'stage2-migration' NEVER attempts os.rename onto a non-empty dir.
    ident_dir_post = data_dir / "identity"
    excl_base = legacy_root / _EXCLUDED_IDENTITY_SUBDIR
    excl_file_rels: list[str] = []
    excl_dirs_to_prune: list[Path] = []
    for rel in excluded_id_files:
        cand = ident_dir_post / rel
        if cand.is_symlink() or cand.is_file():
            if rel not in excl_file_rels:
                excl_file_rels.append(rel)
        elif cand.is_dir():
            excl_dirs_to_prune.append(cand)
            for dirpath, dirnames, filenames in os.walk(cand):
                dirnames.sort()
                filenames.sort()
                cur = Path(dirpath)
                for name in filenames:
                    frel = (cur / name).relative_to(ident_dir_post).as_posix()
                    if frel not in excl_file_rels:
                        excl_file_rels.append(frel)

    for rel in excl_file_rels:
        src = ident_dir_post / rel
        dst = excl_base / rel
        if src.exists() or src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            emit_kill_point(hook, f"step11.before_move_excluded:{rel}")
            os.rename(src, dst)
            fsync_directory(src.parent)
            fsync_directory(dst.parent)
            _prune_empty_dirs(src.parent, stop_at=ident_dir_post)
            emit_kill_point(hook, f"step11.after_move_excluded:{rel}")
    for d in excl_dirs_to_prune:
        if d.is_dir() and not d.is_symlink():
            for dirpath, dirnames, _filenames in os.walk(d, topdown=False):
                dirnames.sort()
                with contextlib.suppress(OSError):
                    Path(dirpath).rmdir()
            fsync_directory(d.parent)
    if excl_base.is_dir():
        for dirpath, dirnames, filenames in os.walk(excl_base):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            for name in filenames:
                frel = (cur / name).relative_to(excl_base).as_posix()
                if frel not in moved_excluded:
                    moved_excluded.append(frel)

    # 4. Move the rest of the old root tree on data into legacy-root/ by rename
    for name in sorted(
        p.name for p in data_dir.iterdir() if p.name not in (exempt_top | kept_ext_names)
    ):
        src = data_dir / name
        dst = legacy_root / name
        if dst.exists() or dst.is_symlink():
            raise PreconditionError(
                f"collision moving {src} to {dst}: destination already exists in legacy-root"
            )
        emit_kill_point(hook, f"step11.before_move_old:{name}")
        os.rename(src, dst)
        fsync_directory(data_dir)
        fsync_directory(legacy_root)
        emit_kill_point(hook, f"step11.after_move_old:{name}")
        if name not in moved_old_top:
            moved_old_top.append(name)
    # Reconstruct entries already moved to legacy-root/ before an earlier kill (M1).
    for entry in sorted(legacy_root.iterdir(), key=lambda p: p.name):
        if entry.name != _EXCLUDED_IDENTITY_SUBDIR and entry.name not in moved_old_top:
            moved_old_top.append(entry.name)

    # 5a. Move kept external directories as a whole by one rename to kept/<name>/ (LF19a)
    for ext_d in resolved_keeps.external_dirs:
        ext_name = str(ext_d["name"])
        src_ext = data_dir / ext_name
        dst_ext = kept_dir / ext_name
        if src_ext.is_dir() and not src_ext.is_symlink():
            kept_dir.mkdir(parents=True, exist_ok=True)
            if dst_ext.exists() or dst_ext.is_symlink():
                raise PreconditionError(
                    f"collision moving {src_ext} to {dst_ext}: already exists in kept/"
                )
            emit_kill_point(hook, f"step11.before_move_kept_ext:{ext_name}")
            os.rename(src_ext, dst_ext)
            fsync_directory(data_dir)
            fsync_directory(kept_dir)
            emit_kill_point(hook, f"step11.after_move_kept_ext:{ext_name}")
        if dst_ext.is_dir():
            post_fc, post_tb = dir_file_count_and_bytes(dst_ext)
            rec_ext = recorded_ext_by_name.get(ext_name)
            if rec_ext is not None and (
                int(rec_ext.get("file_count", post_fc)) != post_fc
                or int(rec_ext.get("total_bytes", post_tb)) != post_tb
            ):
                raise PreconditionError(
                    f"kept external directory {dst_ext} mismatch after rename: "
                    f"got ({post_fc} files, {post_tb} bytes), expected "
                    f"({rec_ext.get('file_count')} files, {rec_ext.get('total_bytes')} bytes)"
                )
            if ext_name not in moved_external_dirs:
                moved_external_dirs.append(ext_name)

    # 5b. Soft-delete matching DB rows BEFORE moving files out of silvasonic/recorder/ so no
    # live row (deleted_at IS NULL) ever points at a missing file even across a kill (L2).
    all_kept_for_db = sorted(set(moved_kept) | set(kept_rels))
    if all_kept_for_db:
        db_path = data_dir / "silvasonic" / "database" / "silvasonic.db"
        emit_kill_point(hook, "step11.before_db_soft_delete")
        new_ids = _run_db_recording_update(
            db_path=db_path, mode="soft_delete", rel_paths=all_kept_for_db
        )
        soft_deleted_set = set(soft_deleted_ids)
        for rid in new_ids:
            if rid not in soft_deleted_set:
                soft_deleted_set.add(rid)
                soft_deleted_ids.append(rid)
        emit_kill_point(hook, "step11.after_db_soft_delete")

    # 5c. Move kept recordings (both raw & processed pairs) into kept/ by rename.
    # Batch fsync per unique parent directory (in finally so kills still sync) and use set
    # lookup so large --keep directories (thousands of segments) stay fast and low-I/O (M1).
    recorder_dir_post = data_dir / "silvasonic" / "recorder"
    moved_kept_set = set(moved_kept)
    touched_src_dirs: set[Path] = set()
    touched_dst_dirs: set[Path] = set()
    try:
        for rel in kept_rels:
            src = recorder_dir_post / rel
            dst = kept_dir / rel
            if src.is_file() and not src.is_symlink():
                dst.parent.mkdir(parents=True, exist_ok=True)
                emit_kill_point(hook, f"step11.before_move_kept:{rel}")
                os.rename(src, dst)
                touched_src_dirs.add(src.parent)
                touched_dst_dirs.add(dst.parent)
                emit_kill_point(hook, f"step11.after_move_kept:{rel}")
            if dst.is_file() and rel not in moved_kept_set:
                moved_kept_set.add(rel)
                moved_kept.append(rel)
    finally:
        for d in sorted(touched_dst_dirs):
            if d.is_dir():
                fsync_directory(d)
        for d in sorted(touched_src_dirs, reverse=True):
            if d.is_dir():
                fsync_directory(d)
                _prune_empty_dirs(d, stop_at=recorder_dir_post)
        if touched_src_dirs and recorder_dir_post.is_dir():
            fsync_directory(recorder_dir_post)

    # 6. Partition 1 (bootsel): move everything except autoboot.txt into legacy-boot/
    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=True
    ) as p1_dir:
        legacy_boot = p1_dir / "legacy-boot"
        legacy_boot.mkdir(parents=True, exist_ok=True)
        fsync_directory(p1_dir)
        for entry in sorted(p1_dir.iterdir(), key=lambda p: p.name):
            if entry.name in ("autoboot.txt", "legacy-boot"):
                continue
            dst = legacy_boot / entry.name
            if dst.exists() or dst.is_symlink():
                raise PreconditionError(f"collision moving {entry} to {dst} on partition 1")
            emit_kill_point(hook, f"step11.before_move_boot:{entry.name}")
            os.rename(entry, dst)
            fsync_directory(p1_dir)
            fsync_directory(legacy_boot)
            emit_kill_point(hook, f"step11.after_move_boot:{entry.name}")
            if entry.name not in moved_boot_entries:
                moved_boot_entries.append(entry.name)
        for entry in sorted(legacy_boot.iterdir(), key=lambda p: p.name):
            if entry.name not in moved_boot_entries:
                moved_boot_entries.append(entry.name)

    completed_iso = utc_now_iso()
    state["step11"] = {
        "completed_at": completed_iso,
        "moved_excluded_identity": sorted(moved_excluded),
        "moved_old_top_entries": sorted(moved_old_top),
        "moved_kept_recordings": sorted(moved_kept),
        "moved_external_dirs": sorted(moved_external_dirs),
        "soft_deleted_recording_ids": sorted(soft_deleted_ids),
        "moved_boot_entries": sorted(moved_boot_entries),
        "kept_db_policy": (
            "soft_delete_retention (matches Janitor: deleted_at=utc_epoch_us, "
            "deletion_reason='retention' so live rows only point to existing workspace files)"
        ),
    }
    state["steps"]["11"] = {
        "status": "proven",
        "completed_at": completed_iso,
    }
    store.save(state, hook=hook)
    return {
        "status": "proven",
        "completed_at": completed_iso,
        "moved_old_top_entries": moved_old_top,
        "moved_kept_recordings": moved_kept,
        "moved_external_dirs": sorted(moved_external_dirs),
        "soft_deleted_recording_ids": soft_deleted_ids,
        "moved_boot_entries": moved_boot_entries,
    }


def run_step11_rollback(
    *,
    disk_path: Path,
    state_dir: Path,
    data_dir: Path = Path("/data"),
    boot_part_path: Path | None = None,
    bootsel_mount_dir: Path | None = None,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Way back from Step 11: move everything back by renames and re-exchange links (R8, R17)."""
    store = StateStore(state_dir)
    state = store.load()
    require_step12_not_started(state, action="roll back step 11")
    _verify_gpt(disk_path, state)

    # L3: refuse to roll back Step 11 if Step 11 has never started (neither in state nor on disk).
    step11_st = str(state.get("steps", {}).get("11", {}).get("status") or "")
    has_on_disk_step11_state = (
        (data_dir / "legacy-root").exists()
        or (data_dir / "kept").exists()
        or (data_dir / "var" / "lib" / "silvasonic").is_symlink()
        or (data_dir / "etc" / "silvasonic").is_symlink()
    )
    if (
        step11_st not in ("in_progress", "rolling_back", "proven", "rolled_back")
        and not has_on_disk_step11_state
    ):
        raise PreconditionError(
            "cannot roll back step 11: step 11 has not been started yet "
            f"(current status: {step11_st or 'not run'})"
        )

    plan = [
        f"Step 11 rollback plan for {data_dir}:",
        "  1. Move legacy-boot/* back to partition 1 root and remove empty legacy-boot/",
        "  2. Move kept/* back into silvasonic/recorder/ and restore soft-deleted DB rows",
        f"  3. Move legacy-root/{_EXCLUDED_IDENTITY_SUBDIR}/* back into identity/",
        "  4. Move legacy-root/* back to data root and remove empty legacy-root/",
        "  5. renameat2(RENAME_EXCHANGE): identity <-> etc/silvasonic + fsync parents",
        "  6. renameat2(RENAME_EXCHANGE): silvasonic <-> var/lib/silvasonic + fsync parents",
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    step11_rec = dict(state.get("step11") or {})
    soft_deleted_ids: list[str] = list(step11_rec.get("soft_deleted_recording_ids") or [])

    # L3: mark Step 11 rolling_back BEFORE the first move so Step 12 refuses if rollback is killed.
    if state.get("steps", {}).get("11", {}).get("status") != "rolling_back":
        state["steps"]["11"] = {
            "status": "rolling_back",
            "started_at": utc_now_iso(),
        }
        store.save(state)

    # 1. Move legacy-boot/* back to partition 1 root
    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=True
    ) as p1_dir:
        legacy_boot = p1_dir / "legacy-boot"
        if legacy_boot.is_dir():
            for entry in sorted(legacy_boot.iterdir(), key=lambda p: p.name):
                dst = p1_dir / entry.name
                if dst.exists() or dst.is_symlink():
                    raise PreconditionError(
                        f"collision restoring {entry} to {dst} on partition 1: destination exists"
                    )
                emit_kill_point(hook, f"step11_rb.before_restore_boot:{entry.name}")
                os.rename(entry, dst)
                fsync_directory(legacy_boot)
                fsync_directory(p1_dir)
                emit_kill_point(hook, f"step11_rb.after_restore_boot:{entry.name}")
            with contextlib.suppress(OSError):
                legacy_boot.rmdir()
                fsync_directory(p1_dir)

    # 2a. Return kept external directories from kept/<name>/ back to data/<name>/ (LF19a, M2)
    kept_dir = data_dir / "kept"
    known_ext_names: set[str] = set(step11_rec.get("moved_external_dirs") or []) | set(
        step11_rec.get("planned_external_dirs") or []
    )
    for item in (state.get("kept_spec") or {}).get("external_dirs") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            known_ext_names.add(item["name"])
    if kept_dir.is_dir():
        for ext_name in sorted(known_ext_names):
            src_ext = kept_dir / ext_name
            dst_ext = data_dir / ext_name
            if src_ext.is_dir() and not src_ext.is_symlink():
                if dst_ext.exists() or dst_ext.is_symlink():
                    raise PreconditionError(
                        f"collision restoring {src_ext} to {dst_ext}: destination exists"
                    )
                emit_kill_point(hook, f"step11_rb.before_restore_kept_ext:{ext_name}")
                os.rename(src_ext, dst_ext)
                fsync_directory(kept_dir)
                fsync_directory(data_dir)
                emit_kill_point(hook, f"step11_rb.after_restore_kept_ext:{ext_name}")

    # 2b. Move kept recording files back into silvasonic/recorder/ and restore DB rows
    recorder_dir = (data_dir / "silvasonic").resolve() / "recorder"
    restored_kept_rels: list[str] = []
    if kept_dir.is_dir():
        rb_touched_dst: set[Path] = set()
        rb_touched_src: set[Path] = set()
        try:
            for dirpath, dirnames, filenames in os.walk(kept_dir, topdown=False):
                dirnames.sort()
                filenames.sort()
                cur = Path(dirpath)
                for name in filenames:
                    src = cur / name
                    rel = src.relative_to(kept_dir).as_posix()
                    dst = recorder_dir / rel
                    if dst.exists() or dst.is_symlink():
                        raise PreconditionError(
                            f"collision restoring {src} to {dst}: destination exists"
                        )
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    emit_kill_point(hook, f"step11_rb.before_restore_kept:{rel}")
                    os.rename(src, dst)
                    rb_touched_src.add(src.parent)
                    rb_touched_dst.add(dst.parent)
                    emit_kill_point(hook, f"step11_rb.after_restore_kept:{rel}")
                    restored_kept_rels.append(rel)
                if cur in rb_touched_src and cur.is_dir():
                    fsync_directory(cur)
                with contextlib.suppress(OSError):
                    cur.rmdir()
        finally:
            for d in sorted(rb_touched_dst):
                if d.is_dir():
                    fsync_directory(d)
            for d in sorted(rb_touched_src):
                if d.is_dir():
                    fsync_directory(d)
        fsync_directory(data_dir)

    all_restore_rels = sorted(
        set(restored_kept_rels)
        | set(step11_rec.get("moved_kept_recordings") or [])
        | set(step11_rec.get("planned_kept_recordings") or [])
    )
    if soft_deleted_ids or all_restore_rels:
        db_path = (data_dir / "silvasonic").resolve() / "database" / "silvasonic.db"
        emit_kill_point(hook, "step11_rb.before_db_restore")
        _run_db_recording_update(
            db_path=db_path,
            mode="restore",
            rel_paths=all_restore_rels,
            recording_ids=soft_deleted_ids,
        )
        emit_kill_point(hook, "step11_rb.after_db_restore")

    # 3. Restore excluded identity files from legacy-root/etc-silvasonic-excluded/
    legacy_root = data_dir / "legacy-root"
    excl_base = legacy_root / _EXCLUDED_IDENTITY_SUBDIR
    ident_dir = (data_dir / "identity").resolve()
    if excl_base.is_dir():
        for dirpath, dirnames, filenames in os.walk(excl_base, topdown=False):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            for name in filenames:
                src = cur / name
                rel = src.relative_to(excl_base).as_posix()
                dst = ident_dir / rel
                if dst.exists() or dst.is_symlink():
                    raise PreconditionError(
                        f"collision restoring {src} to {dst}: destination exists"
                    )
                dst.parent.mkdir(parents=True, exist_ok=True)
                emit_kill_point(hook, f"step11_rb.before_restore_excluded:{rel}")
                os.rename(src, dst)
                fsync_directory(src.parent)
                fsync_directory(dst.parent)
                emit_kill_point(hook, f"step11_rb.after_restore_excluded:{rel}")
            with contextlib.suppress(OSError):
                cur.rmdir()

    # 4. Move legacy-root/* back to data root
    if legacy_root.is_dir():
        for entry in sorted(legacy_root.iterdir(), key=lambda p: p.name):
            dst = data_dir / entry.name
            if dst.exists() or dst.is_symlink():
                raise PreconditionError(
                    f"collision restoring {entry} to {dst}: destination already exists on data"
                )
            emit_kill_point(hook, f"step11_rb.before_restore_old:{entry.name}")
            os.rename(entry, dst)
            fsync_directory(legacy_root)
            fsync_directory(data_dir)
            emit_kill_point(hook, f"step11_rb.after_restore_old:{entry.name}")
        with contextlib.suppress(OSError):
            legacy_root.rmdir()
            fsync_directory(data_dir)

    # 5. RENAME_EXCHANGE: identity <-> etc/silvasonic (only if identity is still a real dir)
    ident_top = data_dir / "identity"
    etc_silv = data_dir / "etc" / "silvasonic"
    if ident_top.is_dir() and not ident_top.is_symlink() and etc_silv.is_symlink():
        emit_kill_point(hook, "step11_rb.before_exchange_identity")
        rename_exchange(ident_top, etc_silv)
        emit_kill_point(hook, "step11_rb.after_exchange_identity")

    # 6. RENAME_EXCHANGE: silvasonic <-> var/lib/silvasonic (only if silvasonic is still a real dir)
    silv_top = data_dir / "silvasonic"
    var_silv = data_dir / "var" / "lib" / "silvasonic"
    if silv_top.is_dir() and not silv_top.is_symlink() and var_silv.is_symlink():
        emit_kill_point(hook, "step11_rb.before_exchange_silvasonic")
        rename_exchange(silv_top, var_silv)
        emit_kill_point(hook, "step11_rb.after_exchange_silvasonic")

    # L1: clear per-run step11 record so stale soft_deleted_recording_ids never shadow cycle 2.
    state.pop("step11", None)
    state["steps"]["11"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    invalidate_steps_after(state, 11)
    store.save(state, hook=hook)
    return {"status": "rolled_back"}
