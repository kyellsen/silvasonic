"""Off-station copies, SQLite online backup, SHA-256 manifest, and verification (R3)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from _convert import gpt
from _convert.common import (
    ConvertError,
    KillHook,
    PreconditionError,
    StateStore,
    atomic_write_bytes,
    emit_kill_point,
    merge_and_enforce_recorded_keeps,
    require_step_proven,
    sha256_file,
    under_root,
    utc_now_iso,
)

#: Exact size of the saved disk header backup (first MiB, including sector 0).
FIRST_MIB_BYTES = 1024 * 1024

#: Categories required to exist in every valid conversion copy manifest.
REQUIRED_CATEGORIES: frozenset[str] = frozenset({"database", "identity", "disk", "boot", "fstab"})


def _parse_dev_number(raw: str) -> tuple[int, int] | None:
    """Parse a sysfs ``dev`` file containing ``MAJOR:MINOR``."""
    stripped = raw.strip()
    if ":" not in stripped:
        return None
    maj_s, min_s = stripped.split(":", 1)
    if not (maj_s.isdigit() and min_s.isdigit()):
        return None
    return int(maj_s), int(min_s)


def _parent_block_dev(
    dev: int, *, sys_dev_block: Path = Path("/sys/dev/block")
) -> tuple[int, int] | None:
    """Resolve *dev* (st_dev or st_rdev) to its whole-disk ``(major, minor)`` via sysfs."""
    maj, min_ = os.major(dev), os.minor(dev)
    entry = sys_dev_block / f"{maj}:{min_}"
    if not entry.exists():
        return None
    try:
        resolved = entry.resolve()
        if (resolved / "partition").exists():
            parent_dev_file = resolved.parent / "dev"
            if parent_dev_file.is_file():
                return _parse_dev_number(parent_dev_file.read_text(encoding="utf-8"))
        dev_file = resolved / "dev"
        if dev_file.is_file():
            return _parse_dev_number(dev_file.read_text(encoding="utf-8"))
    except OSError:
        return None
    return None


def _is_on_converted_disk(
    dest_dir: Path,
    root: Path,
    *,
    disk_path: Path | None = None,
    sys_dev_block: Path = Path("/sys/dev/block"),
    stat_dev_fn: Callable[[Path], int] | None = None,
) -> bool:
    """Return True if *dest_dir* lies inside *root* or on any partition of the converted disk."""
    resolved_root = root.resolve()
    probe = dest_dir.resolve()
    # For synthetic test roots below tmp_path, a path inside root is always on the converted tree.
    # For the real host root ``/``, every path is below ``/`` so rely on st_dev / parent disk (L5).
    if resolved_root != Path("/") and (
        probe == resolved_root or probe.is_relative_to(resolved_root)
    ):
        return True
    cur = probe
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    get_dev = stat_dev_fn if stat_dev_fn is not None else (lambda p: os.stat(p).st_dev)
    try:
        dest_dev = get_dev(cur)
        root_dev = get_dev(resolved_root)
    except OSError:
        return True
    if dest_dev == root_dev:
        return True

    dest_parent = _parent_block_dev(dest_dev, sys_dev_block=sys_dev_block)
    root_parent = _parent_block_dev(root_dev, sys_dev_block=sys_dev_block)
    if dest_parent is not None and root_parent is not None and dest_parent == root_parent:
        return True

    if disk_path is not None and disk_path.exists():
        try:
            disk_st = os.stat(disk_path)
            if stat.S_ISBLK(disk_st.st_mode):
                disk_parent = _parent_block_dev(disk_st.st_rdev, sys_dev_block=sys_dev_block) or (
                    os.major(disk_st.st_rdev),
                    os.minor(disk_st.st_rdev),
                )
                if dest_parent is not None and dest_parent == disk_parent:
                    return True
        except OSError:
            pass
    return False


def _backup_sqlite_database(src_db: Path, dst_db: Path, *, hook: KillHook | None = None) -> None:
    """Copy SQLite database strictly via SQLite's online backup API (never raw file copy)."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = dst_db.parent / f".{dst_db.name}.backup.{os.getpid()}"
    emit_kill_point(hook, "copies.before_sqlite_backup")
    src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(tmp_db))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
        chk = dst_conn.execute("PRAGMA integrity_check").fetchone()
        if chk is None or chk[0] != "ok":
            raise ConvertError(f"SQLite online backup integrity check failed: {chk}")
    finally:
        dst_conn.close()
        src_conn.close()
    os.chmod(tmp_db, 0o600)
    os.replace(tmp_db, dst_db)
    emit_kill_point(hook, "copies.after_sqlite_backup")


def _copy_file_with_meta(
    src: Path,
    dst: Path,
    *,
    dest_root: Path,
    category: str,
    source_label: str,
    entries: list[dict[str, Any]],
) -> None:
    """Copy one regular file, verify SHA-256 matches source, and record metadata (R3 L3)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_sha_before = sha256_file(src)
    shutil.copy2(src, dst)
    dst_sha = sha256_file(dst)
    src_sha_after = sha256_file(src)
    if dst_sha != src_sha_before or dst_sha != src_sha_after:
        dst.unlink(missing_ok=True)
        raise ConvertError(
            f"copy SHA-256 mismatch for {source_label}: source={src_sha_before}, "
            f"destination={dst_sha}, source_after={src_sha_after}"
        )
    st = src.lstat()
    entries.append(
        {
            "path": dst.relative_to(dest_root).as_posix(),
            "source": source_label,
            "category": category,
            "size_bytes": dst.stat().st_size,
            "sha256": dst_sha,
            "mode": oct(stat.S_IMODE(st.st_mode)),
        }
    )


def _copy_symlink_with_meta(
    src: Path,
    dst: Path,
    *,
    dest_root: Path,
    category: str,
    source_label: str,
    entries: list[dict[str, Any]],
) -> None:
    """Preserve a symbolic link in *dst* and record its link target hash in *entries*."""
    target = os.readlink(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    os.symlink(target, dst)
    entries.append(
        {
            "path": dst.relative_to(dest_root).as_posix(),
            "source": source_label,
            "category": category,
            "type": "symlink",
            "link_target": target,
            "size_bytes": 0,
            "sha256": hashlib.sha256(target.encode("utf-8")).hexdigest(),
            "mode": "0o777",
        }
    )


def _copy_tree_files(
    src_dir: Path,
    dst_dir: Path,
    *,
    dest_root: Path,
    root_prefix: Path,
    category: str,
    entries: list[dict[str, Any]],
) -> None:
    """Recursively copy regular files and preserve symlinks from *src_dir* into *dst_dir*."""
    if not src_dir.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in filenames:
            src = cur / name
            rel = src.relative_to(src_dir)
            dst = dst_dir / rel
            source_label = (
                "/" + src.relative_to(root_prefix).as_posix()
                if src.is_relative_to(root_prefix)
                else str(src)
            )
            if src.is_symlink():
                _copy_symlink_with_meta(
                    src,
                    dst,
                    dest_root=dest_root,
                    category=category,
                    source_label=source_label,
                    entries=entries,
                )
            elif src.is_file():
                _copy_file_with_meta(
                    src,
                    dst,
                    dest_root=dest_root,
                    category=category,
                    source_label=source_label,
                    entries=entries,
                )


def _format_partition_table_text(disk_path: Path, table: gpt.DiskTable) -> str:
    """Render a deterministic text summary of the disk's partition table."""
    lines = [
        f"disk: {disk_path}",
        f"table_type: {table.table_type}",
        f"sector_size: {table.sector_size}",
        f"total_sectors: {table.total_sectors}",
    ]
    if table.mbr_disk_id is not None:
        lines.append(f"mbr_disk_id: 0x{table.mbr_disk_id:08x}")
    if table.gpt_disk_guid is not None:
        lines.append(f"gpt_disk_guid: {table.gpt_disk_guid}")
    for p in table.partitions:
        lines.append(
            f"p{p.number}: start={p.start_lba} size={p.size_sectors} "
            f"last={p.last_lba} type={p.mbr_type if p.mbr_type is not None else p.type_guid}"
        )
    return "\n".join(lines) + "\n"


def compute_verification_receipt(manifest_sha256: str, entries: Sequence[dict[str, Any]]) -> str:
    """Compute the deterministic verification receipt binding manifest and all verified hashes."""
    digest = hashlib.sha256()
    digest.update(b"silvasonic-copies-verified:v1:")
    digest.update(manifest_sha256.encode("ascii"))
    for entry in sorted(entries, key=lambda e: str(e["path"])):
        line = f"\n{entry['path']}:{entry['size_bytes']}:{entry['sha256']}"
        digest.update(line.encode("utf-8"))
    return digest.hexdigest()


def run_copies(
    *,
    root: Path,
    disk_path: Path,
    state_dir: Path,
    dest_dir: Path,
    keep_paths: Sequence[Path] = (),
    data_root_rel: str = "var/lib/silvasonic",
    fetch_from_here: bool = False,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Take all ADR-0044 §5.6 copies into *dest_dir* with a SHA-256 manifest.

    Refuses a *dest_dir* on the disk being converted unless *fetch_from_here* is
    explicitly set. Never prints secret file contents.
    """
    store = StateStore(state_dir)
    state = store.load()
    require_step_proven(state, 0)

    on_same_disk = _is_on_converted_disk(dest_dir, root, disk_path=disk_path)
    if on_same_disk and not fetch_from_here:
        raise PreconditionError(
            f"destination {dest_dir} lies on the disk being converted; "
            "choose an external path or pass --fetch-from-here if you will fetch it off-host"
        )

    recorder_dir = under_root(root, f"{data_root_rel}/recorder")
    resolved_keeps, used_recorded_keeps = merge_and_enforce_recorded_keeps(
        state,
        keep_paths,
        root_dir=root,
        recorder_dir=recorder_dir,
    )
    total_keep_items = len(resolved_keeps.recording_entries) + len(resolved_keeps.external_dirs)

    plan = [
        f"Copies plan into {dest_dir}:",
        "  - SQLite database via online sqlite3.Connection.backup()",
        "  - Identity and credentials (/etc/silvasonic/**)",
        f"  - Data-root configuration (/{data_root_rel}/config/**)",
        "  - NetworkManager Wi-Fi profiles (/etc/NetworkManager/system-connections/**)",
        "  - SSH host keys (/etc/ssh/ssh_host_*) and operator authorized_keys",
        "  - First 1 MiB of disk (including sector 0) and partition table text",
        "  - All boot files (/boot/firmware/**) and /etc/fstab",
        f"  - Kept paths: {total_keep_items} path(s)"
        + (" (from step 0 state)" if used_recorded_keeps else ""),
    ]
    for line in plan:
        print(line)

    if not apply:
        return {"status": "dry_run", "plan": plan}

    dest_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)
    entries: list[dict[str, Any]] = []

    # 1. SQLite database via online backup API
    src_db = under_root(root, f"{data_root_rel}/database/silvasonic.db")
    if not src_db.is_file():
        raise PreconditionError(f"station SQLite database not found: {src_db}")
    dst_db = dest_dir / "database" / "silvasonic.db"
    _backup_sqlite_database(src_db, dst_db, hook=hook)
    entries.append(
        {
            "path": dst_db.relative_to(dest_dir).as_posix(),
            "source": f"/{data_root_rel}/database/silvasonic.db",
            "category": "database",
            "size_bytes": dst_db.stat().st_size,
            "sha256": sha256_file(dst_db),
            "mode": "0o600",
            "method": "sqlite3_backup",
        }
    )

    # 2. Identity + credentials (/etc/silvasonic/**)
    _copy_tree_files(
        under_root(root, "/etc/silvasonic"),
        dest_dir / "identity",
        dest_root=dest_dir,
        root_prefix=root,
        category="identity",
        entries=entries,
    )

    # 3. Configuration of the data root
    _copy_tree_files(
        under_root(root, f"{data_root_rel}/config"),
        dest_dir / "data_config",
        dest_root=dest_dir,
        root_prefix=root,
        category="config",
        entries=entries,
    )

    # 4. NetworkManager Wi-Fi profiles
    _copy_tree_files(
        under_root(root, "/etc/NetworkManager/system-connections"),
        dest_dir / "wifi",
        dest_root=dest_dir,
        root_prefix=root,
        category="wifi",
        entries=entries,
    )

    # 5. SSH host keys and operator authorized_keys
    ssh_dir = under_root(root, "/etc/ssh")
    if ssh_dir.is_dir():
        for key_file in sorted(ssh_dir.glob("ssh_host_*")):
            if key_file.is_file() and not key_file.is_symlink():
                _copy_file_with_meta(
                    key_file,
                    dest_dir / "ssh" / "host_keys" / key_file.name,
                    dest_root=dest_dir,
                    category="ssh",
                    source_label=f"/etc/ssh/{key_file.name}",
                    entries=entries,
                )
    home_dir = under_root(root, "/home")
    if home_dir.is_dir():
        for auth in sorted(home_dir.glob("*/.ssh/authorized_keys")):
            if auth.is_file() and not auth.is_symlink():
                user = auth.parent.parent.name
                _copy_file_with_meta(
                    auth,
                    dest_dir / "ssh" / "authorized_keys" / f"{user}.authorized_keys",
                    dest_root=dest_dir,
                    category="ssh",
                    source_label=f"/home/{user}/.ssh/authorized_keys",
                    entries=entries,
                )
    root_auth = under_root(root, "/root/.ssh/authorized_keys")
    if root_auth.is_file() and not root_auth.is_symlink():
        _copy_file_with_meta(
            root_auth,
            dest_dir / "ssh" / "authorized_keys" / "root.authorized_keys",
            dest_root=dest_dir,
            category="ssh",
            source_label="/root/.ssh/authorized_keys",
            entries=entries,
        )

    # 6. First 1 MiB of disk (including sector 0) + partition table as text
    table = gpt.parse_disk_table(disk_path)
    with disk_path.open("rb") as fh:
        first_mib = fh.read(FIRST_MIB_BYTES)
    sector0 = first_mib[: table.sector_size]

    disk_mib_dst = dest_dir / "disk" / "disk_first_1mib.bin"
    atomic_write_bytes(
        disk_mib_dst, first_mib, mode=0o600, hook=hook, hook_prefix="copies.disk_first_1mib"
    )
    entries.append(
        {
            "path": disk_mib_dst.relative_to(dest_dir).as_posix(),
            "source": str(disk_path),
            "category": "disk",
            "size_bytes": len(first_mib),
            "sha256": hashlib.sha256(first_mib).hexdigest(),
            "mode": "0o600",
        }
    )

    table_txt_dst = dest_dir / "disk" / "partition_table.txt"
    table_txt = _format_partition_table_text(disk_path, table).encode("utf-8")
    atomic_write_bytes(
        table_txt_dst, table_txt, mode=0o600, hook=hook, hook_prefix="copies.partition_table"
    )
    entries.append(
        {
            "path": table_txt_dst.relative_to(dest_dir).as_posix(),
            "source": str(disk_path),
            "category": "disk",
            "size_bytes": len(table_txt),
            "sha256": hashlib.sha256(table_txt).hexdigest(),
            "mode": "0o600",
        }
    )

    # Also keep sector 0 inside state_dir for step 5 rollback verification
    sec0_state_path = state_dir / "saved_sector0.bin"
    atomic_write_bytes(
        sec0_state_path, sector0, mode=0o600, hook=hook, hook_prefix="copies.saved_sector0"
    )

    # 7. All of partition 1 (/boot/firmware/**)
    _copy_tree_files(
        under_root(root, "/boot/firmware"),
        dest_dir / "boot",
        dest_root=dest_dir,
        root_prefix=root,
        category="boot",
        entries=entries,
    )

    # 8. /etc/fstab and every other rewritable file Step 0 found (e.g. initramfs resume)
    fstab_src = under_root(root, "/etc/fstab")
    if fstab_src.is_file() and not fstab_src.is_symlink():
        _copy_file_with_meta(
            fstab_src,
            dest_dir / "fstab" / "fstab",
            dest_root=dest_dir,
            category="fstab",
            source_label="/etc/fstab",
            entries=entries,
        )
    rewritable_extras = set(state.get("mbr_id_files", []))
    rewritable_extras.add("etc/initramfs-tools/conf.d/resume")
    for rel_str in sorted(rewritable_extras):
        if rel_str == "etc/fstab" or rel_str.startswith("boot/firmware/"):
            continue
        extra_src = under_root(root, rel_str)
        if extra_src.is_file() and not extra_src.is_symlink():
            _copy_file_with_meta(
                extra_src,
                dest_dir / "rewritable" / rel_str,
                dest_root=dest_dir,
                category="fstab",
                source_label="/" + rel_str.lstrip("/"),
                entries=entries,
            )

    # 9. Kept recordings / external kept directories (LF17, LF18, LF19a)
    for idx, resolved_kp in enumerate(resolved_keeps.all_resolved_paths):
        if resolved_kp.is_dir():
            _copy_tree_files(
                resolved_kp,
                dest_dir / "kept" / f"{idx:02d}_{resolved_kp.name}",
                dest_root=dest_dir,
                root_prefix=root,
                category="kept",
                entries=entries,
            )
        elif resolved_kp.is_file() and not resolved_kp.is_symlink():
            _copy_file_with_meta(
                resolved_kp,
                dest_dir / "kept" / f"{idx:02d}_{resolved_kp.name}",
                dest_root=dest_dir,
                category="kept",
                source_label=str(resolved_kp),
                entries=entries,
            )
        else:
            raise PreconditionError(f"--keep path does not exist: {resolved_kp}")

    if resolved_keeps.recording_entries or resolved_keeps.external_dirs:
        state["kept_spec"] = resolved_keeps.to_state_spec()

    entries.sort(key=lambda e: str(e["path"]))
    manifest = {
        "schema_version": 1,
        "created_at": utc_now_iso(),
        "disk_fingerprint": state["disk_fingerprint"],
        "files": entries,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    manifest_path = dest_dir / "manifest.json"
    atomic_write_bytes(
        manifest_path, manifest_bytes, mode=0o600, hook=hook, hook_prefix="copies.manifest"
    )
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    expected_receipt = compute_verification_receipt(manifest_sha256, entries)

    state["saved_sector0_path"] = str(sec0_state_path)
    state["saved_sector0_sha256"] = hashlib.sha256(sector0).hexdigest()
    state["copies"] = {
        "taken": True,
        "taken_at": utc_now_iso(),
        "verified": False,
        "dest_dir": str(dest_dir),
        "fetch_from_here": fetch_from_here,
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha256,
        "expected_receipt_sha256": expected_receipt,
        "receipt_sha256": None,
        "verified_at": None,
        "file_count": len(entries),
    }
    store.save(state, hook=hook)

    print(f"Copied {len(entries)} file(s) to {dest_dir}. Manifest SHA-256: {manifest_sha256}")
    print("Fetch this directory to another machine and run verify-copies before step 1.")
    return {
        "status": "copied",
        "file_count": len(entries),
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha256,
    }


def run_verify_copies(*, copies_dir: Path) -> dict[str, Any]:
    """Verify a fetched copy directory against its ``manifest.json`` (runs on any machine)."""
    manifest_path = copies_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ConvertError(f"manifest.json not found in {copies_dir}")

    raw_manifest = manifest_path.read_bytes()
    manifest_sha256 = hashlib.sha256(raw_manifest).hexdigest()
    try:
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConvertError(f"invalid manifest.json: {exc}") from exc

    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ConvertError("manifest.json contains no file entries")

    categories_seen: set[str] = set()
    db_files: list[Path] = []
    for entry in files:
        rel = str(entry["path"])
        expected_size = int(entry["size_bytes"])
        expected_sha = str(entry["sha256"])
        cat = str(entry.get("category", ""))
        categories_seen.add(cat)

        fpath = copies_dir / rel
        if entry.get("type") == "symlink":
            if not fpath.is_symlink():
                raise ConvertError(f"missing copied symlink: {rel}")
            actual_target = os.readlink(fpath)
            expected_target = str(entry.get("link_target", ""))
            if actual_target != expected_target:
                raise ConvertError(
                    f"symlink target mismatch for {rel}: "
                    f"expected {expected_target!r}, got {actual_target!r}"
                )
            actual_sha = hashlib.sha256(actual_target.encode("utf-8")).hexdigest()
            if actual_sha != expected_sha:
                raise ConvertError(
                    f"symlink SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
                )
            continue
        if not fpath.is_file():
            raise ConvertError(f"missing copied file: {rel}")
        actual_size = fpath.stat().st_size
        if actual_size != expected_size:
            raise ConvertError(
                f"size mismatch for {rel}: expected {expected_size}, got {actual_size}"
            )
        actual_sha = sha256_file(fpath)
        if actual_sha != expected_sha:
            raise ConvertError(
                f"SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
            )
        if cat == "database":
            db_files.append(fpath)

    missing_cats = sorted(REQUIRED_CATEGORIES - categories_seen)
    if missing_cats:
        raise ConvertError(f"manifest is missing required categories: {', '.join(missing_cats)}")

    # Verify SQLite backup passes PRAGMA integrity_check
    for db_file in db_files:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if row is None or row[0] != "ok":
                raise ConvertError(f"SQLite integrity check failed for {db_file.name}: {row}")
        finally:
            conn.close()

    receipt = compute_verification_receipt(manifest_sha256, files)
    print(f"Verified {len(files)} file(s) in {copies_dir} (SQLite integrity_check=ok).")
    print(f"Verification receipt: {receipt}")
    return {
        "verified": True,
        "file_count": len(files),
        "manifest_sha256": manifest_sha256,
        "receipt_sha256": receipt,
    }


def record_copies_verification(
    *,
    state_dir: Path,
    receipt_sha256: str,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Record a verified off-host ``verify-copies`` receipt into the station's state file."""
    store = StateStore(state_dir)
    state = store.load()
    require_step_proven(state, 0)

    copies = state.get("copies", {})
    if not isinstance(copies, dict) or not copies.get("taken"):
        raise PreconditionError("no copies have been recorded yet; run copies --apply first")

    expected = copies.get("expected_receipt_sha256")
    if not isinstance(expected, str) or receipt_sha256.strip().lower() != expected.lower():
        raise PreconditionError("verification receipt does not match the recorded copy manifest")

    print(f"Will record copies verification for manifest {copies.get('manifest_sha256')}.")
    if not apply:
        return {"status": "dry_run", "manifest_sha256": copies.get("manifest_sha256")}

    copies["verified"] = True
    copies["receipt_sha256"] = expected
    copies["verified_at"] = utc_now_iso()
    state["copies"] = copies
    store.save(state, hook=hook)
    return {"status": "verified", "receipt_sha256": expected}
