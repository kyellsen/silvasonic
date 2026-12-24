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
  at a missing file. Step 11 therefore soft-deletes the moved rows exactly the way
  the Janitor treats a removed file (``deleted_at = <utc_epoch_us>``,
  ``deletion_reason = 'retention'``), preserving historical rows while guaranteeing
  every live row (``deleted_at IS NULL``) points at a file that exists.
  ``step11-rollback`` moves the files back by rename and clears ``deleted_at`` /
  ``deletion_reason`` on those exact recorded rows.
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
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    emit_kill_point,
    fingerprint_from_table,
    fsync_directory,
    invalidate_steps_after,
    require_copies_verified,
    require_no_later_step_proven,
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
_AB_DATA_TOP_ENTRIES: frozenset[str] = frozenset(
    {
        "silvasonic",
        "identity",
        "host",
        "update",
        "kept",
        "legacy-root",
        "silvasonic-convert",
        "lost+found",
    }
)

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


def _run_db_recording_update(
    *,
    db_path: Path,
    mode: str,
    rel_paths: Sequence[str] = (),
    recording_ids: Sequence[str] = (),
    runuser_bin: str = "runuser",
) -> list[str]:
    """Soft-delete or restore ``recordings`` rows in *db_path*, dropping to DB owner if root."""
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
        }
    )
    helper_py = (
        "import json, sqlite3, sys\n"
        "req = json.loads(sys.argv[1])\n"
        "conn = sqlite3.connect(req['db_path'])\n"
        "try:\n"
        "    tables = {r[0] for r in conn.execute("
        "\"SELECT name FROM sqlite_master WHERE type='table'\").fetchall()}\n"
        "    if 'recordings' not in tables:\n"
        "        print('[]')\n"
        "        raise SystemExit(0)\n"
        "    if req['mode'] == 'soft_delete':\n"
        "        rels = req['rel_paths']\n"
        "        ph = ','.join('?' for _ in rels)\n"
        "        rows = conn.execute(\n"
        "            f'SELECT id FROM recordings WHERE deleted_at IS NULL '\n"
        "            f'AND (raw_path IN ({ph}) OR processed_path IN ({ph}))',\n"
        "            [*rels, *rels],\n"
        "        ).fetchall()\n"
        "        ids = [str(r[0]) for r in rows]\n"
        "        if ids:\n"
        "            iph = ','.join('?' for _ in ids)\n"
        "            conn.execute(\n"
        '                "UPDATE recordings SET deleted_at = ?, "\n'
        "                \"deletion_reason = 'retention' \"\n"
        "                f'WHERE id IN ({iph})',\n"
        "                [req['now_us'], *ids],\n"
        "            )\n"
        "            conn.commit()\n"
        "        all_rows = conn.execute(\n"
        "            f\"SELECT id FROM recordings WHERE deletion_reason = 'retention' \"\n"
        "            f'AND (raw_path IN ({ph}) OR processed_path IN ({ph})) ORDER BY id',\n"
        "            [*rels, *rels],\n"
        "        ).fetchall()\n"
        "        print(json.dumps([str(r[0]) for r in all_rows]))\n"
        "    else:\n"
        "        ids = list(req['recording_ids'])\n"
        "        if ids:\n"
        "            iph = ','.join('?' for _ in ids)\n"
        "            conn.execute(\n"
        "                f'UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL '\n"
        "                f'WHERE id IN ({iph})',\n"
        "                ids,\n"
        "            )\n"
        "        elif req['rel_paths']:\n"
        "            rels = req['rel_paths']\n"
        "            ph = ','.join('?' for _ in rels)\n"
        "            conn.execute(\n"
        '                f"UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL "\n'
        "                f\"WHERE deletion_reason = 'retention' \"\n"
        "                f'AND (raw_path IN ({ph}) OR processed_path IN ({ph}))',\n"
        "                [*rels, *rels],\n"
        "            )\n"
        "        conn.commit()\n"
        "        print(json.dumps(ids))\n"
        "finally:\n"
        "    conn.close()\n"
    )

    owner = _db_owner_name(db_path) if os.geteuid() == 0 else None
    if owner is not None:
        cmd = [runuser_bin, "-u", owner, "--", sys.executable, "-I", "-B", "-c", helper_py, payload]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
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
            ph = ",".join("?" for _ in rels)
            rows = conn.execute(
                f"SELECT id FROM recordings WHERE deleted_at IS NULL "
                f"AND (raw_path IN ({ph}) OR processed_path IN ({ph}))",
                [*rels, *rels],
            ).fetchall()
            ids = [str(r[0]) for r in rows]
            if ids:
                iph = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE recordings SET deleted_at = ?, deletion_reason = 'retention' "
                    f"WHERE id IN ({iph})",
                    [now_us, *ids],
                )
                conn.commit()
            all_rows = conn.execute(
                f"SELECT id FROM recordings WHERE deletion_reason = 'retention' "
                f"AND (raw_path IN ({ph}) OR processed_path IN ({ph})) ORDER BY id",
                [*rels, *rels],
            ).fetchall()
            return [str(r[0]) for r in all_rows]

        ids = list(recording_ids)
        if ids:
            iph = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL "
                f"WHERE id IN ({iph})",
                ids,
            )
            conn.commit()
            return ids
        if rel_paths:
            rels = list(rel_paths)
            ph = ",".join("?" for _ in rels)
            conn.execute(
                f"UPDATE recordings SET deleted_at = NULL, deletion_reason = NULL "
                f"WHERE deletion_reason = 'retention' "
                f"AND (raw_path IN ({ph}) OR processed_path IN ({ph}))",
                [*rels, *rels],
            )
            conn.commit()
        return []
    finally:
        conn.close()


def _collect_kept_rel_files(
    recorder_root: Path,
    keep_paths: Sequence[Path],
    *,
    kept_root: Path | None = None,
) -> list[str]:
    """Resolve ``--keep`` paths relative to *recorder_root* (or *kept_root* on resume, M1/M5)."""
    rec_resolved = recorder_root.resolve()
    kept_resolved = kept_root.resolve() if kept_root is not None else None
    rels: set[str] = set()
    for kp in keep_paths:
        kp_str = str(kp)
        if kp_str.startswith("/var/lib/silvasonic/recorder/"):
            rel_hint = Path(kp_str.removeprefix("/var/lib/silvasonic/recorder/"))
            cand = recorder_root / rel_hint
        elif kp.is_absolute():
            cand = kp
            try:
                rel_hint = cand.resolve().relative_to(rec_resolved)
            except ValueError as exc:
                raise PreconditionError(
                    f"--keep path {kp} resolves outside recorder directory {rec_resolved}"
                ) from exc
        else:
            rel_hint = kp
            cand = recorder_root / kp

        matched_here: set[str] = set()
        if cand.exists():
            cand_res = cand.resolve()
            if not cand_res.is_relative_to(rec_resolved):
                raise PreconditionError(
                    f"--keep path {kp} resolves outside recorder directory {rec_resolved}"
                )
            if cand_res.is_file():
                matched_here.add(cand_res.relative_to(rec_resolved).as_posix())
            elif cand_res.is_dir():
                for dirpath, dirnames, filenames in os.walk(cand_res):
                    dirnames.sort()
                    filenames.sort()
                    cur = Path(dirpath)
                    for name in filenames:
                        p = cur / name
                        if p.is_file() and not p.is_symlink():
                            matched_here.add(p.relative_to(rec_resolved).as_posix())

        # On resume after a kill, already-moved files live under kept_root (M1).
        if kept_resolved is not None and kept_resolved.is_dir():
            kept_cand = kept_resolved / rel_hint
            if kept_cand.exists():
                kept_cand_res = kept_cand.resolve()
                if kept_cand_res.is_relative_to(kept_resolved):
                    if kept_cand_res.is_file():
                        matched_here.add(kept_cand_res.relative_to(kept_resolved).as_posix())
                    elif kept_cand_res.is_dir():
                        for dirpath, dirnames, filenames in os.walk(kept_cand_res):
                            dirnames.sort()
                            filenames.sort()
                            cur = Path(dirpath)
                            for name in filenames:
                                p = cur / name
                                if p.is_file() and not p.is_symlink():
                                    matched_here.add(p.relative_to(kept_resolved).as_posix())

        if not matched_here:
            raise PreconditionError(
                f"--keep path {kp} does not match any file under {rec_resolved}"
                + (f" or {kept_resolved}" if kept_resolved is not None else "")
            )
        rels.update(matched_here)
    return sorted(rels)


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
    """Refuse Step 11 unless ``autoboot.txt`` points to the confirmed running image slot (H1)."""
    autoboot_mod = slot_bridge.load_slot_module("autoboot", slot_lib_dir=slot_lib_dir)
    state_mod = slot_bridge.load_slot_module("state", slot_lib_dir=slot_lib_dir)

    slot_st = state_mod.read_state(data_dir / "update" / "state.json")
    if (
        slot_st is None
        or slot_st.pending_trial is not None
        or slot_st.confirmed_slot not in ("a", "b")
    ):
        raise PreconditionError(
            "refusing step 11: data/update/state.json does not record a confirmed A/B slot "
            "without a pending trial"
        )
    confirmed_slot = slot_st.confirmed_slot
    slot_rec = slot_st.slots[confirmed_slot]
    if slot_rec.kind != "image" or slot_rec.status != "confirmed":
        raise PreconditionError(
            f"refusing step 11: confirmed slot {confirmed_slot!r} is not a confirmed image slot "
            f"(kind={slot_rec.kind!r}, status={slot_rec.status!r})"
        )

    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=False
    ) as p1_dir:
        ab_state = autoboot_mod.inspect_autoboot_file(p1_dir / "autoboot.txt")
    expected_ab = f"valid_{confirmed_slot}"
    if ab_state != expected_ab:
        raise PreconditionError(
            f"refusing step 11: partition 1 autoboot.txt state is {ab_state!r}, expected "
            f"{expected_ab!r} matching confirmed slot {confirmed_slot!r} "
            "(would leave disk unbootable)"
        )

    dt_available = dt_root is not None or (
        Path("/proc/device-tree/chosen/bootloader/partition").is_file()
        or Path("/run/silvasonic-dt/chosen/bootloader/partition").is_file()
    )
    if dt_available:
        booted_part, is_trial = slot_bridge.read_raw_dt_boot_info(dt_root)
        expected_part = 3 if confirmed_slot == "a" else 4
        if booted_part != expected_part or is_trial:
            raise PreconditionError(
                f"refusing step 11: booted device tree reports partition={booted_part} "
                f"tryboot={is_trial}, expected confirmed slot {confirmed_slot!r} "
                f"(partition={expected_part}, tryboot=False)"
            )
    return confirmed_slot


def _exempt_top_entries(data_dir: Path, state_dir: Path) -> set[str]:
    """Return top-level names under *data_dir* that Step 11 must never move (LF11, L4)."""
    exempt = set(_AB_DATA_TOP_ENTRIES)
    data_res = data_dir.resolve()
    state_res = state_dir.resolve()
    if state_res != data_res and state_res.is_relative_to(data_res):
        exempt.add(state_res.relative_to(data_res).parts[0])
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

    # Determine kept recordings (supports resume if some already moved to kept/; refuses unknown)
    kept_dir = data_dir / "kept"
    recorder_dir = (data_dir / "silvasonic").resolve() / "recorder"
    kept_rels = _collect_kept_rel_files(recorder_dir, keep_paths, kept_root=kept_dir)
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

    exempt_top = _exempt_top_entries(data_dir, state_dir)
    old_top_entries = sorted(p.name for p in data_dir.iterdir() if p.name not in exempt_top)

    excl_display = ", ".join(excluded_present) if excluded_present else "none"
    plan = [
        f"Step 11 plan (retire today's system by atomic renames only) on {data_dir}:",
        "  1. renameat2(RENAME_EXCHANGE): var/lib/silvasonic <-> silvasonic + fsync parents",
        "  2. renameat2(RENAME_EXCHANGE): etc/silvasonic <-> identity + fsync parents",
        f"  3. Move excluded identity files ({len(excluded_present)}: {excl_display}) into "
        f"legacy-root/{_EXCLUDED_IDENTITY_SUBDIR}/",
        f"  4. Move old root entries ({len(old_top_entries)}: {', '.join(old_top_entries[:8])}) "
        "into legacy-root/ by rename",
        f"  5. Move {len(kept_rels)} kept recording(s) into kept/ by rename and soft-delete "
        "matching live recordings rows like the Janitor (deletion_reason='retention')",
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
            "kept_recordings_count": len(kept_rels),
        }

    step11_rec = dict(state.get("step11") or {})
    moved_excluded: list[str] = list(step11_rec.get("moved_excluded_identity") or [])
    moved_old_top: list[str] = list(step11_rec.get("moved_old_top_entries") or [])
    moved_kept: list[str] = list(step11_rec.get("moved_kept_recordings") or [])
    soft_deleted_ids: list[str] = list(step11_rec.get("soft_deleted_recording_ids") or [])
    moved_boot_entries: list[str] = list(step11_rec.get("moved_boot_entries") or [])

    # M2: mark Step 11 in_progress BEFORE its first rename so step6/9/10-rollback refuse
    # to delete autoboot.txt while Step 11 is half done.
    if state.get("steps", {}).get("11", {}).get("status") != "in_progress":
        state["steps"]["11"] = {
            "status": "in_progress",
            "started_at": utc_now_iso(),
        }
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
    for name in sorted(p.name for p in data_dir.iterdir() if p.name not in exempt_top):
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

    # 5. Move kept recordings into kept/ by rename and soft-delete live DB rows (like Janitor)
    recorder_dir_post = data_dir / "silvasonic" / "recorder"
    for rel in kept_rels:
        src = recorder_dir_post / rel
        dst = kept_dir / rel
        if src.is_file() and not src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            emit_kill_point(hook, f"step11.before_move_kept:{rel}")
            os.rename(src, dst)
            fsync_directory(src.parent)
            fsync_directory(dst.parent)
            _prune_empty_dirs(src.parent, stop_at=recorder_dir_post)
            emit_kill_point(hook, f"step11.after_move_kept:{rel}")
        if dst.is_file() and rel not in moved_kept:
            moved_kept.append(rel)

    all_kept_for_db = sorted(set(moved_kept) | set(kept_rels))
    if all_kept_for_db:
        db_path = data_dir / "silvasonic" / "database" / "silvasonic.db"
        emit_kill_point(hook, "step11.before_db_soft_delete")
        new_ids = _run_db_recording_update(
            db_path=db_path, mode="soft_delete", rel_paths=all_kept_for_db
        )
        for rid in new_ids:
            if rid not in soft_deleted_ids:
                soft_deleted_ids.append(rid)
        emit_kill_point(hook, "step11.after_db_soft_delete")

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
    _verify_gpt(disk_path, state)

    if state.get("steps", {}).get("12", {}).get("status") == "proven":
        raise PreconditionError(
            "cannot roll back step 11 after step 12 removed legacy-root/ and legacy-boot/"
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

    # 1. Move legacy-boot/* back to partition 1 root
    with _open_bootsel(
        boot_part_path=boot_part_path, bootsel_mount_dir=bootsel_mount_dir, writable=True
    ) as p1_dir:
        legacy_boot = p1_dir / "legacy-boot"
        if legacy_boot.is_dir():
            for entry in sorted(legacy_boot.iterdir(), key=lambda p: p.name):
                dst = p1_dir / entry.name
                emit_kill_point(hook, f"step11_rb.before_restore_boot:{entry.name}")
                os.rename(entry, dst)
                fsync_directory(legacy_boot)
                fsync_directory(p1_dir)
                emit_kill_point(hook, f"step11_rb.after_restore_boot:{entry.name}")
            with contextlib.suppress(OSError):
                legacy_boot.rmdir()
                fsync_directory(p1_dir)

    # 2. Move kept/* back into silvasonic/recorder/ and restore DB rows
    kept_dir = data_dir / "kept"
    recorder_dir = (data_dir / "silvasonic").resolve() / "recorder"
    restored_kept_rels: list[str] = []
    if kept_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(kept_dir, topdown=False):
            dirnames.sort()
            filenames.sort()
            cur = Path(dirpath)
            for name in filenames:
                src = cur / name
                rel = src.relative_to(kept_dir).as_posix()
                dst = recorder_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                emit_kill_point(hook, f"step11_rb.before_restore_kept:{rel}")
                os.rename(src, dst)
                fsync_directory(src.parent)
                fsync_directory(dst.parent)
                emit_kill_point(hook, f"step11_rb.after_restore_kept:{rel}")
                restored_kept_rels.append(rel)
            with contextlib.suppress(OSError):
                cur.rmdir()
        fsync_directory(data_dir)

    all_restore_rels = sorted(
        set(restored_kept_rels) | set(step11_rec.get("moved_kept_recordings") or [])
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

    state["steps"]["11"] = {
        "status": "rolled_back",
        "rolled_back_at": utc_now_iso(),
    }
    invalidate_steps_after(state, 11)
    store.save(state, hook=hook)
    return {"status": "rolled_back"}
