"""Tail thinning: find tail extents through the filesystem and remove recordings via Janitor."""

from __future__ import annotations

import json
import os
import pwd
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from _convert import ext4
from _convert.common import (
    DEFAULT_MAX_TAIL_MOVE_BYTES,
    ConvertError,
    KillHook,
    PreconditionError,
    emit_kill_point,
    resolve_keep_paths,
)

#: Default release Python executable holding ``silvasonic.processor.janitor``.
DEFAULT_JANITOR_PYTHON = "/opt/silvasonic/current/venv/bin/python"


def count_tail_bytes(
    root_part_path: Path,
    *,
    new_block_count: int,
    dumpe2fs_bin: str = "dumpe2fs",
) -> tuple[int, int, int]:
    """Return ``(used_tail_blocks, block_size, used_tail_bytes)`` from ext4 block bitmaps."""
    info = ext4.inspect_ext4(
        root_part_path, new_block_count=new_block_count, dumpe2fs_bin=dumpe2fs_bin
    )
    return (
        info.used_blocks_behind_target,
        info.block_size,
        info.used_blocks_behind_target * info.block_size,
    )


def assert_tail_within_limit(
    root_part_path: Path,
    *,
    new_block_count: int,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_MOVE_BYTES,
    dumpe2fs_bin: str = "dumpe2fs",
) -> dict[str, int]:
    """Verify remaining used tail bytes from block bitmaps are <= *max_tail_bytes* (2 GiB gate)."""
    tail_blocks, block_size, tail_bytes = count_tail_bytes(
        root_part_path, new_block_count=new_block_count, dumpe2fs_bin=dumpe2fs_bin
    )
    if tail_bytes > max_tail_bytes:
        raise PreconditionError(
            f"refusing to start shrink session: remaining tail to move is "
            f"{tail_bytes} bytes ({tail_blocks} blocks of {block_size} B), "
            f"above limit {max_tail_bytes} bytes"
        )
    return {
        "used_tail_blocks": tail_blocks,
        "block_size": block_size,
        "used_tail_bytes": tail_bytes,
        "max_tail_bytes": max_tail_bytes,
    }


def other_files_behind_end(
    root: Path, *, recordings_dir: Path, new_end_bytes: int, limit: int = 10
) -> list[tuple[int, Path]]:
    """Return the largest files behind the new end that are no recordings, with their sizes.

    The Janitor removes recordings and nothing else. When something else holds the tail, the
    operator has to know its name.
    """
    device = root.stat().st_dev
    found: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        dirnames[:] = [
            name
            for name in dirnames
            if cur / name != recordings_dir and _on_device(cur / name, device)
        ]
        for name in filenames:
            path = cur / name
            try:
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_blocks == 0:
                    continue
                extents = ext4.file_extents_fiemap(path)
            except OSError:
                continue
            behind = sum(
                min(length, phys + length - new_end_bytes)
                for phys, length in extents
                if phys + length > new_end_bytes
            )
            if behind:
                found.append((behind, path))
    return sorted(found, key=lambda hit: (-hit[0], hit[1]))[:limit]


def _on_device(path: Path, device: int) -> bool:
    try:
        return path.lstat().st_dev == device
    except OSError:
        return False


def resolve_and_validate_keep_paths(
    keep_paths: Sequence[Path],
    *,
    root: Path | None = None,
    recordings_dir: Path | None = None,
) -> list[Path]:
    """Validate and resolve every ``--keep`` path via the shared keep resolver (LF17, LF19a).

    Raises ``PreconditionError`` before any deletion if any path does not exist.
    Returns resolved recording paths for Janitor exclusion (external top-level directories
    are validated and never thinned by the Janitor).
    """
    if not keep_paths:
        return []
    rec_dir = (
        recordings_dir
        if recordings_dir is not None
        else ((root / "var/lib/silvasonic/recorder") if root is not None else Path("."))
    )
    root_dir = root if root is not None else rec_dir
    resolved = resolve_keep_paths(keep_paths, root_dir=root_dir, recorder_dir=rec_dir)
    return list(resolved.resolved_recording_paths)


def _resolve_db_owner_user(db_path: Path) -> str | None:
    """Return the non-root owner username of *db_path*, or None if root-owned / unreadable."""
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


def _invoke_janitor_remove_paths(
    *,
    janitor_python: str,
    db_path: Path,
    recordings_dir: Path,
    candidate_rel_paths: Sequence[str],
    keep_paths: Sequence[Path],
    work_dir: Path,
    runuser_bin: str = "runuser",
) -> dict[str, Any]:
    """Invoke ``silvasonic.processor.janitor remove-paths`` via subprocess (stdlib-only caller).

    When running as root (``os.geteuid() == 0``) against a non-root-owned database,
    drops to the database owner via ``runuser -u <db_owner> -- ...`` so SQLite never
    creates root-owned ``-wal``/``-shm`` files (R3 L1).
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    paths_file = work_dir / f"thin_paths_{os.getpid()}.json"
    paths_file.write_text(json.dumps(list(candidate_rel_paths)), encoding="utf-8")
    os.chmod(paths_file, 0o644)
    try:
        inner_cmd = [
            janitor_python,
            "-m",
            "silvasonic.processor.janitor",
            "remove-paths",
            "--db-path",
            str(db_path),
            "--recordings-dir",
            str(recordings_dir),
            "--paths-file",
            str(paths_file),
        ]
        for kp in keep_paths:
            inner_cmd.extend(["--keep", str(kp)])
        db_owner = _resolve_db_owner_user(db_path) if os.geteuid() == 0 else None
        cmd = [runuser_bin, "-u", db_owner, "--", *inner_cmd] if db_owner is not None else inner_cmd
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise ConvertError(
                f"Janitor removal failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ConvertError(
                f"Janitor returned invalid JSON: {exc}; stdout={proc.stdout[:200]!r}"
            ) from exc
        if not isinstance(payload, dict):
            raise ConvertError("Janitor returned unexpected non-object JSON payload")
        return payload
    finally:
        paths_file.unlink(missing_ok=True)


def run_thinning(
    *,
    root_part_path: Path,
    recordings_dir: Path,
    db_path: Path,
    new_block_count: int,
    keep_paths: Sequence[Path] = (),
    root: Path | None = None,
    janitor_python: str = DEFAULT_JANITOR_PYTHON,
    runuser_bin: str = "runuser",
    max_tail_bytes: int = DEFAULT_MAX_TAIL_MOVE_BYTES,
    image_recordings_prefix: str | None = None,
    dumpe2fs_bin: str = "dumpe2fs",
    debugfs_bin: str = "debugfs",
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Find files with extents behind *new_block_count* and remove recordings via Janitor (R7).

    Never deletes recordings directly: delegates every deletion to
    ``services/processor/src/silvasonic/processor/janitor.py`` so no DB row
    points at a missing file, and protected, in-buffer, and ``--keep`` files
    are never removed.
    """
    # Validate and resolve EVERY --keep path BEFORE touching anything (R3 M1)
    resolved_keeps = resolve_and_validate_keep_paths(
        keep_paths, root=root, recordings_dir=recordings_dir
    )

    before_blocks, block_size, before_bytes = count_tail_bytes(
        root_part_path, new_block_count=new_block_count, dumpe2fs_bin=dumpe2fs_bin
    )
    new_end_bytes = new_block_count * block_size

    # Find tail files through the filesystem itself
    if image_recordings_prefix is not None:
        raw_hits = ext4.find_tail_files_in_image(
            root_part_path,
            new_block_count,
            prefix=image_recordings_prefix,
            debugfs_bin=debugfs_bin,
        )
        prefix_norm = "/" + image_recordings_prefix.strip("/")
        candidate_rel_paths: list[str] = []
        for hit in raw_hits:
            if hit.startswith(prefix_norm + "/"):
                candidate_rel_paths.append(hit[len(prefix_norm) + 1 :])
            elif hit.startswith("/"):
                candidate_rel_paths.append(hit.lstrip("/"))
    else:
        mounted_hits = ext4.find_tail_files_mounted(recordings_dir, new_end_bytes)
        rec_root = recordings_dir.resolve()
        candidate_rel_paths = [p.resolve().relative_to(rec_root).as_posix() for p in mounted_hits]

    plan = [
        f"Tail thinning plan (cutoff block {new_block_count}, {new_end_bytes} bytes):",
        f"  - Bitmap tail used before thinning: {before_bytes} bytes ({before_blocks} blocks)",
        f"  - Files with extents behind cutoff: {len(candidate_rel_paths)}",
        f"  - Kept paths excluded (--keep): {len(keep_paths)}",
        f"  - Removal delegated exclusively to Janitor ({janitor_python})",
    ]
    if image_recordings_prefix is None and root is not None and before_bytes > max_tail_bytes:
        others = other_files_behind_end(
            root, recordings_dir=recordings_dir, new_end_bytes=new_end_bytes
        )
        if others:
            plan.append("  - Largest other files behind cutoff (moved, never removed):")
            plan += [f"      {size} bytes  {path}" for size, path in others]
    for line in plan:
        print(line)

    if not apply:
        return {
            "status": "dry_run",
            "plan": plan,
            "tail_bytes_before": before_bytes,
            "tail_files_found": len(candidate_rel_paths),
        }

    janitor_res: dict[str, Any] = {
        "recordings_deleted": 0,
        "bytes_freed": 0,
        "skipped_protected": [],
        "skipped_kept": [],
        "skipped_in_buffer": [],
        "skipped_unindexed": [],
        "errors": 0,
    }
    if candidate_rel_paths:
        emit_kill_point(hook, "step3.thin.before_janitor")
        janitor_res = _invoke_janitor_remove_paths(
            janitor_python=janitor_python,
            db_path=db_path,
            recordings_dir=recordings_dir,
            candidate_rel_paths=candidate_rel_paths,
            keep_paths=resolved_keeps,
            work_dir=db_path.parent,
            runuser_bin=runuser_bin,
        )
        emit_kill_point(hook, "step3.thin.after_janitor")

    # Sync and re-read block bitmaps to measure what remains to move
    os.sync()
    after_blocks, _bs, after_bytes = count_tail_bytes(
        root_part_path, new_block_count=new_block_count, dumpe2fs_bin=dumpe2fs_bin
    )
    within_limit = after_bytes <= max_tail_bytes

    return {
        "status": "thinned" if within_limit else "above_limit",
        "tail_bytes_before": before_bytes,
        "tail_bytes_after": after_bytes,
        "tail_blocks_after": after_blocks,
        "max_tail_bytes": max_tail_bytes,
        "within_limit": within_limit,
        "tail_files_found": len(candidate_rel_paths),
        "janitor": janitor_res,
    }
