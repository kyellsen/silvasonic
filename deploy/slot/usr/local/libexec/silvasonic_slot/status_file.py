"""Runtime status file ``/run/silvasonic-slot/status.json`` for the Station API (ADR-0057 §2.6).

The switcher's durable state under ``/data/update/`` belongs to ``root`` (mode
``0700``).  This module projects the two facts the unprivileged Station API
needs — the booted slot (``a`` or ``b``) and whether the slot is accepted — into
a world-readable (``0644``) runtime file under ``/run/silvasonic-slot/``.

Every write uses a temporary file opened with ``O_NOFOLLOW``, explicit
``fchmod(0o644)``, ``fsync``, and atomic ``os.replace`` inside a directory
descriptor opened with ``O_DIRECTORY | O_NOFOLLOW``, refusing any symlink at
either the directory or the target file.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import secrets
import stat
from pathlib import Path

from .autoboot import SlotId

#: Current schema version of ``/run/silvasonic-slot/status.json``.
SLOT_STATUS_SCHEMA_VERSION = 1

#: Default runtime status file read by ``silvasonic-api`` on ``GET /station``.
DEFAULT_SLOT_STATUS_PATH = Path("/run/silvasonic-slot/status.json")


def write_slot_status(path: Path, *, slot: SlotId, accepted: bool) -> None:
    """Atomically write ``status.json`` with mode ``0644``, never through a symlink."""
    if slot not in ("a", "b"):
        raise ValueError(f"invalid slot identifier: {slot!r}")
    if not isinstance(accepted, bool):
        raise ValueError(f"accepted must be bool, got {type(accepted).__name__}")

    parent = path.parent
    try:
        st_parent = os.lstat(parent)
    except FileNotFoundError:
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o755)
        st_parent = os.lstat(parent)

    if stat.S_ISLNK(st_parent.st_mode) or not stat.S_ISDIR(st_parent.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-directory parent: {parent}")

    payload = (
        json.dumps(
            {
                "schema_version": SLOT_STATUS_SCHEMA_VERSION,
                "slot": slot,
                "accepted": accepted,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")

    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    tmp_name = f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    replaced = False
    try:
        _refuse_symlink_or_non_regular(path, dir_fd=dir_fd)

        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

        _refuse_symlink_or_non_regular(path, dir_fd=dir_fd)
        os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)


def _refuse_symlink_or_non_regular(path: Path, *, dir_fd: int) -> None:
    try:
        st_target = os.lstat(path.name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st_target.st_mode) or not stat.S_ISREG(st_target.st_mode):
        raise OSError(errno.ELOOP, f"refusing symlink or non-regular status file: {path}")
