"""Tail thinning: find tail extents through the filesystem and remove recordings via Janitor."""

from __future__ import annotations

import json
import os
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


def _invoke_janitor_remove_paths(
    *,
    janitor_python: str,
    db_path: Path,
    recordings_dir: Path,
    candidate_rel_paths: Sequence[str],
    keep_paths: Sequence[Path],
    work_dir: Path,
) -> dict[str, Any]:
    """Invoke ``silvasonic.processor.janitor remove-paths`` via subprocess (stdlib-only caller)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    paths_file = work_dir / f"thin_paths_{os.getpid()}.json"
    paths_file.write_text(json.dumps(list(candidate_rel_paths)), encoding="utf-8")
    try:
        cmd = [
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
            cmd.extend(["--keep", str(kp)])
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
    janitor_python: str = DEFAULT_JANITOR_PYTHON,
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
            keep_paths=keep_paths,
            work_dir=db_path.parent,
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
