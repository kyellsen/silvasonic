"""Step 2: Idempotent, interruptible UID/GID 450 migration and symmetric rollback (R6)."""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from _convert import gpt, login
from _convert.common import (
    TARGET_STATION_GID,
    TARGET_STATION_UID,
    KillHook,
    PreconditionError,
    SimulatedKillError,
    StateStore,
    atomic_write_bytes,
    emit_kill_point,
    fingerprint_from_table,
    require_copies_verified,
    require_no_later_step_active_or_proven,
    require_step_proven,
    under_root,
    utc_now_iso,
    verify_disk_fingerprint,
)

#: Linux POSIX ACL xattr constants (``linux/posix_acl_xattr.h``).
_POSIX_ACL_XATTR_VERSION = 0x0002
_ACL_USER = 0x0002
_ACL_GROUP = 0x0008
_POSIX_ACL_XATTR_NAMES: tuple[str, ...] = (
    "system.posix_acl_access",
    "system.posix_acl_default",
)

#: Top-level virtual directories under ``root`` never walked during ownership migration.
_SKIP_TOP_DIRS: frozenset[str] = frozenset({"proc", "sys", "dev"})


class FsOps(Protocol):
    """Filesystem metadata operations protocol (real POSIX or simulated in unit tests)."""

    def lstat(self, path: Path) -> Any:
        """Return stat-like object for *path* without following symlinks."""
        ...

    def lchown(self, path: Path, uid: int, gid: int) -> None:
        """Change owner and/or group of *path* without following symlinks (-1 leaves unchanged)."""
        ...

    def chmod(self, path: Path, mode: int) -> None:
        """Set permission bits (including set-id) on non-symlink *path*."""
        ...

    def utime(self, path: Path, ns: tuple[int, int]) -> None:
        """Restore ``(atime_ns, mtime_ns)`` on *path* without following symlinks."""
        ...

    def getxattr(self, path: Path, name: str) -> bytes | None:
        """Return extended attribute *name* of *path*, or ``None`` if absent/unsupported."""
        ...

    def setxattr(self, path: Path, name: str, value: bytes) -> None:
        """Set extended attribute *name* on *path* without following symlinks."""
        ...


class RealPosixFsOps:
    """Real Linux POSIX implementation of :class:`FsOps`."""

    def lstat(self, path: Path) -> os.stat_result:
        """Return ``os.lstat(path)``."""
        return os.lstat(path)

    def lchown(self, path: Path, uid: int, gid: int) -> None:
        """Call ``os.lchown(path, uid, gid)``."""
        os.lchown(path, uid, gid)

    def chmod(self, path: Path, mode: int) -> None:
        """Call ``os.chmod(path, mode)``."""
        os.chmod(path, mode)

    def utime(self, path: Path, ns: tuple[int, int]) -> None:
        """Call ``os.utime(path, ns=ns, follow_symlinks=False)``."""
        with contextlib.suppress(NotImplementedError, OSError):
            os.utime(path, ns=ns, follow_symlinks=False)

    def getxattr(self, path: Path, name: str) -> bytes | None:
        """Call ``os.getxattr`` returning ``None`` when absent or unsupported."""
        if not hasattr(os, "getxattr"):
            return None
        try:
            return os.getxattr(path, name, follow_symlinks=False)
        except OSError as exc:
            if exc.errno in (errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM):
                return None
            raise

    def setxattr(self, path: Path, name: str, value: bytes) -> None:
        """Call ``os.setxattr`` without following symlinks."""
        if not hasattr(os, "setxattr"):
            return
        os.setxattr(path, name, value, follow_symlinks=False)


def rewrite_posix_acl_xattr(
    raw: bytes, *, src_uid: int, dst_uid: int, src_gid: int, dst_gid: int
) -> tuple[bytes, bool]:
    """Rewrite ``ACL_USER(src_uid)`` and ``ACL_GROUP(src_gid)`` inside a POSIX ACL xattr blob.

    Returns ``(updated_bytes, changed)``.
    """
    if len(raw) < 4 or (len(raw) - 4) % 8 != 0:
        return raw, False
    (version,) = struct.unpack_from("<I", raw, 0)
    if version != _POSIX_ACL_XATTR_VERSION:
        return raw, False

    buf = bytearray(raw)
    changed = False
    for off in range(4, len(buf), 8):
        tag, perm, ident = struct.unpack_from("<HHI", buf, off)
        if tag == _ACL_USER and ident == src_uid:
            struct.pack_into("<HHI", buf, off, tag, perm, dst_uid)
            changed = True
        elif tag == _ACL_GROUP and ident == src_gid:
            struct.pack_into("<HHI", buf, off, tag, perm, dst_gid)
            changed = True
    return bytes(buf), changed


def _rewrite_passwd_file(
    passwd_path: Path,
    *,
    station_user: str,
    src_uid: int,
    dst_uid: int,
    src_gid: int,
    dst_gid: int,
    hook: KillHook | None,
) -> bool:
    """Atomically update *station_user* UID/GID in ``/etc/passwd``; idempotent."""
    lines = passwd_path.read_text(encoding="utf-8").splitlines()
    out_lines: list[str] = []
    changed = False
    found_user = False

    for line in lines:
        parts = line.split(":")
        if len(parts) >= 4 and parts[2].isdigit() and parts[3].isdigit():
            name, uid, gid = parts[0], int(parts[2]), int(parts[3])
            if name == station_user:
                found_user = True
                if uid == src_uid:
                    parts[2] = str(dst_uid)
                    changed = True
                elif uid != dst_uid:
                    raise PreconditionError(
                        f"/etc/passwd entry {station_user!r} has unexpected UID {uid} "
                        f"(expected {src_uid} or {dst_uid})"
                    )
                if gid == src_gid:
                    parts[3] = str(dst_gid)
                    changed = True
                elif gid != dst_gid:
                    raise PreconditionError(
                        f"/etc/passwd entry {station_user!r} has unexpected GID {gid} "
                        f"(expected {src_gid} or {dst_gid})"
                    )
            else:
                if uid == dst_uid:
                    raise PreconditionError(
                        f"target UID {dst_uid} is already owned by account {name!r}"
                    )
            out_lines.append(":".join(parts))
        else:
            out_lines.append(line)

    if not found_user:
        raise PreconditionError(f"account {station_user!r} not found in {passwd_path}")

    if changed:
        atomic_write_bytes(
            passwd_path,
            ("\n".join(out_lines) + "\n").encode("utf-8"),
            mode=0o644,
            hook=hook,
            hook_prefix="step2.passwd",
        )
    return changed


def _rewrite_group_file(
    group_path: Path,
    *,
    station_group: str,
    src_gid: int,
    dst_gid: int,
    hook: KillHook | None,
) -> bool:
    """Atomically update *station_group* GID in ``/etc/group``; idempotent."""
    lines = group_path.read_text(encoding="utf-8").splitlines()
    out_lines: list[str] = []
    changed = False
    found_group = False

    for line in lines:
        parts = line.split(":")
        if len(parts) >= 3 and parts[2].isdigit():
            name, gid = parts[0], int(parts[2])
            if name == station_group:
                found_group = True
                if gid == src_gid:
                    parts[2] = str(dst_gid)
                    changed = True
                elif gid != dst_gid:
                    raise PreconditionError(
                        f"/etc/group entry {station_group!r} has unexpected GID {gid} "
                        f"(expected {src_gid} or {dst_gid})"
                    )
            elif gid == dst_gid:
                raise PreconditionError(f"target GID {dst_gid} is already owned by group {name!r}")
            out_lines.append(":".join(parts))
        else:
            out_lines.append(line)

    if not found_group:
        raise PreconditionError(f"group {station_group!r} not found in {group_path}")

    if changed:
        atomic_write_bytes(
            group_path,
            ("\n".join(out_lines) + "\n").encode("utf-8"),
            mode=0o644,
            hook=hook,
            hook_prefix="step2.group",
        )
    return changed


STATION_TARGET = "silvasonic.target"


def _account_home(root: Path, name: str) -> str:
    """Return the home directory of account *name*, or an empty string."""
    for line in under_root(root, "/etc/passwd").read_text(encoding="utf-8").splitlines():
        parts = line.split(":")
        if len(parts) >= 6 and parts[0] == name:
            return parts[5]
    return ""


def needs_detaching(state_dir: Path, *, rollback: bool) -> bool:
    """Whether the account whose number changes has a session, perhaps the caller's own."""
    if rollback:
        return login.has_session(TARGET_STATION_UID)
    user = StateStore(state_dir).load().get("station_user")
    uid = user.get("uid") if isinstance(user, dict) else None
    return isinstance(uid, int) and login.has_session(uid)


def _running_processes(uid: int, *, proc_root: Path = Path("/proc")) -> list[str]:
    """Return the processes that run under *uid*."""
    running: list[str] = []
    for entry in proc_root.glob("[0-9]*"):
        try:
            if entry.stat().st_uid != uid:
                continue
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        running.append(f"pid={entry.name}({comm})")
    return running


def _end_processes(
    uid: int,
    *,
    systemctl_bin: str,
    attempts: int = 40,
    pause_s: float = 0.25,
    probe: Callable[[int], list[str]] = _running_processes,
) -> None:
    """Return at a moment at which nothing runs under *uid* (A-31).

    Whoever is cut off signs in again at once, and has the old number until ``/etc/passwd`` names
    the new one. So sessions are ended until none is left, and the caller changes the file then.
    """
    running: list[str] = []
    for _ in range(attempts):
        running = probe(uid)
        if not running:
            return
        login.end_sessions(uid, systemctl_bin=systemctl_bin)
        if not probe(uid):
            return
        time.sleep(pause_s)
    raise PreconditionError(f"processes still running under UID {uid}: {', '.join(running[:10])}")


def _running_station_services(systemctl_bin: str) -> list[str]:
    """Return the station's running services, without the units of this conversion."""
    proc = subprocess.run(
        [
            systemctl_bin,
            "list-units",
            "--plain",
            "--no-legend",
            "--no-pager",
            "--state=running,activating,reloading",
            "silvasonic-*.service",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    names = [line.split()[0] for line in proc.stdout.splitlines() if line.strip()]
    return sorted(
        name
        for name in names
        if name.startswith("silvasonic-")
        and name.endswith(".service")
        and not name.startswith("silvasonic-convert")
    )


def _recorder_units(services: Sequence[str]) -> list[str]:
    return [name for name in services if name.startswith("silvasonic-recorder@")]


#: Runtime directories of the station: a memory file system the walk over the root never enters.
_RUNTIME_DIRS: tuple[str, ...] = ("/run/silvasonic", "/run/silvasonic-network-helper")

#: A Recorder that cannot work ends within a moment of its start and is started again and again.
_RECORDER_SETTLE_S = 5.0


def _stop_station_units(systemctl_bin: str, services: Sequence[str] = ()) -> None:
    """Stop the station and wait for it: every service is named.

    ``systemctl stop`` waits for the units it is given and for no other. With the target alone
    it returns while the services the target takes along are still writing.
    """
    subprocess.run(
        [
            systemctl_bin,
            "stop",
            "silvasonic.target",
            "silvasonic-recorder@*.service",
            "silvasonic-network-helper.service",
            *(name for name in services if name != "silvasonic-network-helper.service"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _start_station_units(systemctl_bin: str, recorders: Sequence[str] = ()) -> None:
    """Start the station again, with the Recorders that ran before.

    The target does not know the Recorders: udev starts them when a microphone appears, and
    none appears here. Without their names recording would rest until the next boot.
    """
    # A Recorder first, and on its own: nothing the target does may keep it from recording.
    for args in ([systemctl_bin, "start", *recorders], [systemctl_bin, "start", STATION_TARGET]):
        if len(args) > 2:
            subprocess.run(args, capture_output=True, text=True, check=False)
    if recorders:
        time.sleep(_RECORDER_SETTLE_S)
    silent = [
        name
        for name in recorders
        if subprocess.run(
            [systemctl_bin, "is-active", "--quiet", name], capture_output=True, check=False
        ).returncode
        != 0
    ]
    if silent:
        print(
            f"WARNING: not recording after the restart: {', '.join(silent)}. "
            "Look at its journal, then reboot the station.",
            file=sys.stderr,
        )


def _walk_candidates(
    root: Path,
    *,
    excluded_dirs: tuple[Path, ...],
) -> list[Path]:
    """Walk all files, symlinks, and directories under *root* outside *excluded_dirs*."""
    resolved_root = root.resolve()
    excluded = tuple(d.resolve(strict=False) for d in excluded_dirs)
    root_dev = os.lstat(root).st_dev
    paths: list[Path] = []

    def _is_excluded(p: Path) -> bool:
        # Resolve parent only so symlinks are checked by their own path, never followed.
        rp = p.parent.resolve(strict=False) / p.name
        return any(rp == ex or rp.is_relative_to(ex) for ex in excluded)

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        cur = Path(dirpath)
        rel_cur = cur.resolve(strict=False).relative_to(resolved_root)

        # Prune virtual directories, cross-filesystem mounts, and excluded trees
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            child = cur / dname
            if rel_cur == Path(".") and dname in _SKIP_TOP_DIRS:
                continue
            if _is_excluded(child):
                continue
            try:
                cst = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISLNK(cst.st_mode):
                # Symlink to a directory: treat as a symlink entry, do not descend
                paths.append(child)
                continue
            if cst.st_dev != root_dev:
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        if cur != root and not _is_excluded(cur):
            paths.append(cur)
        for fname in sorted(filenames):
            child = cur / fname
            if not _is_excluded(child):
                paths.append(child)

    return paths


def _drain_pending_restores(
    *,
    root: Path,
    state: dict[str, Any],
    store: StateStore,
    ops: FsOps,
) -> None:
    """Complete any mode/ACL/time restoration interrupted after ``lchown`` (R2 L1)."""
    pending = state.get("step2_pending_restore")
    if not isinstance(pending, dict) or not pending:
        return
    for rel_label in sorted(list(pending)):
        rec = pending[rel_label]
        if not isinstance(rec, dict):
            pending.pop(rel_label, None)
            continue
        p = root / rel_label
        try:
            st = ops.lstat(p)
        except FileNotFoundError:
            pending.pop(rel_label, None)
            continue
        if not stat.S_ISLNK(st.st_mode):
            if "mode" in rec:
                ops.chmod(p, int(rec["mode"]))
            acls = rec.get("acls")
            if isinstance(acls, dict):
                for attr_name, hex_bytes in acls.items():
                    ops.setxattr(p, str(attr_name), bytes.fromhex(str(hex_bytes)))
            if "atime_ns" in rec and "mtime_ns" in rec:
                ops.utime(p, (int(rec["atime_ns"]), int(rec["mtime_ns"])))
        pending.pop(rel_label, None)
    state["step2_pending_restore"] = pending
    store.save(state)


def _migrate_single_entry(
    path: Path,
    *,
    src_uid: int,
    src_gid: int,
    dst_uid: int,
    dst_gid: int,
    ops: FsOps,
    hook: KillHook | None,
    rel_label: str,
    state: dict[str, Any] | None = None,
    store: StateStore | None = None,
) -> bool:
    """Migrate owner, group, and POSIX ACLs of one entry while preserving set-id bits and times."""
    try:
        st = ops.lstat(path)
    except FileNotFoundError:
        return False
    is_symlink = stat.S_ISLNK(st.st_mode)
    orig_mode = stat.S_IMODE(st.st_mode)
    orig_times = (st.st_atime_ns, st.st_mtime_ns)

    new_uid = dst_uid if st.st_uid == src_uid else -1
    new_gid = dst_gid if st.st_gid == src_gid else -1

    # Read POSIX ACL xattrs BEFORE lchown/chmod so we preserve ACL_MASK and update numeric IDs
    acl_updates: list[tuple[str, bytes, bool]] = []
    if not is_symlink:
        for attr_name in _POSIX_ACL_XATTR_NAMES:
            raw_acl = ops.getxattr(path, attr_name)
            if raw_acl is not None:
                updated_acl, acl_changed = rewrite_posix_acl_xattr(
                    raw_acl,
                    src_uid=src_uid,
                    dst_uid=dst_uid,
                    src_gid=src_gid,
                    dst_gid=dst_gid,
                )
                acl_updates.append((attr_name, updated_acl, acl_changed))

    needs_chown = new_uid != -1 or new_gid != -1
    needs_acl_rewrite = any(changed for _, _, changed in acl_updates)
    if not needs_chown and not needs_acl_rewrite:
        return False

    needs_journal = (
        not is_symlink
        and state is not None
        and store is not None
        and (bool(st.st_mode & (stat.S_ISUID | stat.S_ISGID)) or bool(acl_updates))
    )
    if needs_journal and state is not None and store is not None:
        pending = state.setdefault("step2_pending_restore", {})
        pending[rel_label] = {
            "mode": orig_mode,
            "acls": {attr_name: acl_bytes.hex() for attr_name, acl_bytes, _ in acl_updates},
            "atime_ns": orig_times[0],
            "mtime_ns": orig_times[1],
        }
        store.save(state)

    emit_kill_point(hook, f"step2.before_entry:{rel_label}")
    if needs_chown:
        ops.lchown(path, new_uid, new_gid)
        # Restore S_ISUID / S_ISGID bits cleared by Linux kernel on chown
        if not is_symlink and (st.st_mode & (stat.S_ISUID | stat.S_ISGID)):
            ops.chmod(path, orig_mode)

    # Restore/update POSIX ACLs AFTER chmod so ACL_MASK is never clobbered
    for attr_name, acl_bytes, _changed in acl_updates:
        ops.setxattr(path, attr_name, acl_bytes)

    # Restore original atime/mtime
    ops.utime(path, orig_times)
    if needs_journal and state is not None and store is not None:
        pending = state.get("step2_pending_restore")
        if isinstance(pending, dict):
            pending.pop(rel_label, None)
            store.save(state)
    emit_kill_point(hook, f"step2.after_entry:{rel_label}")
    return True


#: PID 1 recovery guard timer restarting silvasonic.target if step 2 is SIGKILLed (R3 L4).
STEP2_RESTART_GUARD_UNIT = "silvasonic-convert-step2-guard"
DEFAULT_STEP2_GUARD_MINUTES = 15


def _arm_step2_restart_guard(
    *,
    systemd_run_bin: str,
    systemctl_bin: str,
    root: Path,
    recorders: Sequence[str] = (),
    timeout_minutes: int = DEFAULT_STEP2_GUARD_MINUTES,
) -> bool:
    """Arm an independent PID 1 timer to restart ``silvasonic.target`` if step 2 dies (R3 L4)."""
    is_live_systemd = (root / "run/systemd/system").is_dir()
    if systemd_run_bin == "systemd-run" and not is_live_systemd:
        return False
    cmd = [
        systemd_run_bin,
        f"--unit={STEP2_RESTART_GUARD_UNIT}",
        f"--on-active={timeout_minutes}min",
        "--timer-property=AccuracySec=1s",
        "--description=Silvasonic Step 2 recovery guard restarting station target",
        systemctl_bin,
        "start",
        "silvasonic.target",
        *recorders,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise PreconditionError(
            f"failed to arm step 2 restart guard via {systemd_run_bin}: "
            f"rc={proc.returncode} stderr={proc.stderr.strip()!r}"
        )
    return True


def _cancel_step2_restart_guard(systemctl_bin: str) -> None:
    """Cancel the Step 2 PID 1 recovery guard timer once station units are back up."""
    subprocess.run(
        [systemctl_bin, "stop", f"{STEP2_RESTART_GUARD_UNIT}.timer"],
        capture_output=True,
        text=True,
        check=False,
    )


def _migrate_uid_gid(
    *,
    root: Path,
    state_dir: Path,
    disk_path: Path | None,
    src_uid: int,
    src_gid: int,
    dst_uid: int,
    dst_gid: int,
    station_user: str,
    data_root_rel: str,
    rollback: bool,
    systemctl_bin: str,
    systemd_run_bin: str,
    fs_ops: FsOps | None,
    check_processes: bool,
    apply: bool,
    hook: KillHook | None,
) -> dict[str, Any]:
    """Single shared idempotent engine for Step 2 forward and Step 2 rollback (R6)."""
    ops: FsOps = fs_ops if fs_ops is not None else RealPosixFsOps()
    store = StateStore(state_dir)
    state = store.load()

    if rollback:
        require_no_later_step_active_or_proven(state, 2, action="roll back step 2")
    else:
        require_copies_verified(state)
        require_step_proven(state, 1)

    # Verify live disk fingerprint against step 0 (R1 / R2 M4)
    fp = state.get("disk_fingerprint")
    rec_disk_str = fp.get("disk_path") if isinstance(fp, dict) else None
    effective_disk: Path | None = disk_path
    if effective_disk is None and isinstance(rec_disk_str, str) and rec_disk_str:
        cand_disk = Path(rec_disk_str)
        if cand_disk.exists():
            effective_disk = cand_disk
    if effective_disk is not None:
        sector_size = int(fp.get("sector_size", 512)) if isinstance(fp, dict) else 512
        live_table = gpt.parse_disk_table(effective_disk, sector_size=sector_size)
        live_fp = fingerprint_from_table(effective_disk, live_table)
        verify_disk_fingerprint(state, live_fp)

    # Support resuming an interrupted migration cleanly using persisted (src, dst) pair
    in_prog = state.get("step2_migration")
    if (
        isinstance(in_prog, dict)
        and in_prog.get("in_progress") is True
        and in_prog.get("rollback") is rollback
    ):
        src_uid = int(in_prog["src_uid"])
        src_gid = int(in_prog["src_gid"])
        dst_uid = int(in_prog["dst_uid"])
        dst_gid = int(in_prog["dst_gid"])

    network_helper_dir = under_root(root, f"{data_root_rel}/network-helper")
    excluded_dirs = (network_helper_dir, state_dir)

    direction = "rollback" if rollback else "forward"
    if not apply:
        preview_candidates = _walk_candidates(root, excluded_dirs=excluded_dirs)
        plan = [
            f"Step 2 ({direction}) UID/GID migration plan under {root}:",
            f"  - Account {station_user!r}: UID {src_uid} -> {dst_uid}, GID {src_gid} -> {dst_gid}",
            f"  - Stop station units, then walk ~{len(preview_candidates)} entries "
            "(owner & group separately)",
            f"  - Preserve ACLs, set-id bits, and times; keep {network_helper_dir} root:root",
            "  - Restart station units when finished (and on any error)",
            f"  - Sessions of {station_user!r} end first; it can sign in again during the step",
        ]
        for line in plan:
            print(line)
        return {
            "status": "dry_run",
            "plan": plan,
            "src_uid": src_uid,
            "src_gid": src_gid,
            "dst_uid": dst_uid,
            "dst_gid": dst_gid,
            "scanned_entries": len(preview_candidates),
        }

    plan = [
        f"Step 2 ({direction}) UID/GID migration plan under {root}:",
        f"  - Account {station_user!r}: UID {src_uid} -> {dst_uid}, GID {src_gid} -> {dst_gid}",
        "  - Stop station units first, then scan filesystem entries (owner & group separately)",
        f"  - Preserve ACLs, set-id bits, and times; keep {network_helper_dir} root:root",
        "  - Restart station units when finished (and on any error)",
    ]
    for line in plan:
        print(line, flush=True)

    # Ignore SIGHUP and SIGINT so SSH drop / Ctrl-C never aborts mid-migration (R3 L4)
    prev_sighup = signal.getsignal(signal.SIGHUP)
    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    guard_armed = False
    units_stopped = False
    units_restarted = False
    simulated_kill = False
    recorders: list[str] = []
    try:
        if check_processes:
            # Before anything changes: the operator may sign in with this very account.
            home = _account_home(root, station_user)
            login.keep_open(root=root, user=station_user, home=home, systemctl_bin=systemctl_bin)
            login.announce_end(src_uid)
        services = _running_station_services(systemctl_bin)
        # A run that was killed left the Recorders stopped: their names are in its record.
        earlier = in_prog.get("recorder_units") if isinstance(in_prog, dict) else None
        if isinstance(earlier, list) and in_prog.get("in_progress") is True:
            recorders = sorted({*recorders, *(str(name) for name in earlier)})
        recorders = sorted({*recorders, *_recorder_units(services)})

        # Persist migration intent FIRST so a kill at any point can be resumed cleanly
        state["step2_migration"] = {
            "in_progress": True,
            "rollback": rollback,
            "src_uid": src_uid,
            "src_gid": src_gid,
            "dst_uid": dst_uid,
            "dst_gid": dst_gid,
            "started_at": utc_now_iso(),
            "recorder_units": recorders,
        }
        store.save(state, hook=hook)

        guard_armed = _arm_step2_restart_guard(
            systemd_run_bin=systemd_run_bin,
            systemctl_bin=systemctl_bin,
            root=root,
            recorders=recorders,
        )
        _stop_station_units(systemctl_bin, services)
        units_stopped = True
        if check_processes:
            _end_processes(src_uid, systemctl_bin=systemctl_bin)

        passwd_path = under_root(root, "/etc/passwd")
        group_path = under_root(root, "/etc/group")
        _rewrite_passwd_file(
            passwd_path,
            station_user=station_user,
            src_uid=src_uid,
            dst_uid=dst_uid,
            src_gid=src_gid,
            dst_gid=dst_gid,
            hook=hook,
        )
        _rewrite_group_file(
            group_path,
            station_group=station_user,
            src_gid=src_gid,
            dst_gid=dst_gid,
            hook=hook,
        )

        if check_processes and login.has_session(src_uid):
            # Somebody signed in just before the new number: their shell keeps the old one. It
            # ends before the walk, so that what it writes last is walked too.
            login.end_sessions(src_uid, systemctl_bin=systemctl_bin)

        # Complete any set-id/ACL restoration interrupted after lchown in a prior run (R2 L1)
        _drain_pending_restores(root=root, state=state, store=store, ops=ops)

        # Walk AFTER station units are stopped so no in-flight Recorder files are missed (H5)
        candidates = _walk_candidates(root, excluded_dirs=excluded_dirs)
        # With files of the old number in there no service starts again before the next boot.
        for name in _RUNTIME_DIRS:
            runtime_dir = under_root(root, name)
            if runtime_dir.is_dir() and not runtime_dir.is_symlink():
                candidates += [runtime_dir, *_walk_candidates(runtime_dir, excluded_dirs=())]
        migrated_count = 0
        for entry in candidates:
            rel_label = os.path.relpath(entry, root).replace(os.sep, "/")
            if _migrate_single_entry(
                entry,
                src_uid=src_uid,
                src_gid=src_gid,
                dst_uid=dst_uid,
                dst_gid=dst_gid,
                ops=ops,
                hook=hook,
                rel_label=rel_label,
                state=state,
                store=store,
            ):
                migrated_count += 1

        # Verify network-helper/ remained root:root
        if network_helper_dir.exists():
            nh_st = ops.lstat(network_helper_dir)
            if nh_st.st_uid != 0 or nh_st.st_gid != 0:
                raise PreconditionError(
                    f"network-helper directory {network_helper_dir} is not root:root "
                    f"({nh_st.st_uid}:{nh_st.st_gid})"
                )

        _start_station_units(systemctl_bin, recorders)
        units_restarted = True
        if guard_armed:
            _cancel_step2_restart_guard(systemctl_bin)
            guard_armed = False

        state["step2_migration"]["in_progress"] = False
        state["step2_migration"]["completed_at"] = utc_now_iso()
        status_val = "rolled_back" if rollback else "proven"
        state["steps"]["2"] = {
            "status": status_val,
            "completed_at": utc_now_iso(),
            "src_uid": src_uid,
            "src_gid": src_gid,
            "dst_uid": dst_uid,
            "dst_gid": dst_gid,
            "entries_migrated": migrated_count,
        }
        store.save(state, hook=hook)
        if check_processes:
            login.close(root=root, systemctl_bin=systemctl_bin)
        return {
            "status": status_val,
            "entries_migrated": migrated_count,
            "src_uid": src_uid,
            "src_gid": src_gid,
            "dst_uid": dst_uid,
            "dst_gid": dst_gid,
        }
    except SimulatedKillError:
        simulated_kill = True
        raise
    finally:
        if units_stopped and not units_restarted and not simulated_kill:
            _start_station_units(systemctl_bin, recorders)
            if guard_armed:
                _cancel_step2_restart_guard(systemctl_bin)
        signal.signal(signal.SIGHUP, prev_sighup)
        signal.signal(signal.SIGINT, prev_sigint)


def run_step2(
    *,
    root: Path,
    state_dir: Path,
    disk_path: Path | None = None,
    data_root_rel: str = "var/lib/silvasonic",
    systemctl_bin: str = "systemctl",
    systemd_run_bin: str = "systemd-run",
    fs_ops: FsOps | None = None,
    check_processes: bool = True,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Run Step 2 forward: migrate station user/group from step 0's numbers to 450:450."""
    state = StateStore(state_dir).load()
    su = state.get("station_user", {})
    if not isinstance(su, dict) or su.get("uid") is None or su.get("gid") is None:
        raise PreconditionError("step 0 state does not record station_user uid/gid")
    return _migrate_uid_gid(
        root=root,
        state_dir=state_dir,
        disk_path=disk_path,
        src_uid=int(su["uid"]),
        src_gid=int(su["gid"]),
        dst_uid=TARGET_STATION_UID,
        dst_gid=TARGET_STATION_GID,
        station_user=str(su.get("name", "silvasonic")),
        data_root_rel=data_root_rel,
        rollback=False,
        systemctl_bin=systemctl_bin,
        systemd_run_bin=systemd_run_bin,
        fs_ops=fs_ops,
        check_processes=check_processes,
        apply=apply,
        hook=hook,
    )


def run_step2_rollback(
    *,
    root: Path,
    state_dir: Path,
    disk_path: Path | None = None,
    data_root_rel: str = "var/lib/silvasonic",
    systemctl_bin: str = "systemctl",
    systemd_run_bin: str = "systemd-run",
    fs_ops: FsOps | None = None,
    check_processes: bool = True,
    apply: bool = False,
    hook: KillHook | None = None,
) -> dict[str, Any]:
    """Run Step 2 way back: exact same engine with 450:450 and old UID/GID exchanged (R6)."""
    state = StateStore(state_dir).load()
    su = state.get("station_user", {})
    if not isinstance(su, dict) or su.get("uid") is None or su.get("gid") is None:
        raise PreconditionError("step 0 state does not record original station_user uid/gid")
    return _migrate_uid_gid(
        root=root,
        state_dir=state_dir,
        disk_path=disk_path,
        src_uid=TARGET_STATION_UID,
        src_gid=TARGET_STATION_GID,
        dst_uid=int(su["uid"]),
        dst_gid=int(su["gid"]),
        station_user=str(su.get("name", "silvasonic")),
        data_root_rel=data_root_rel,
        rollback=True,
        systemctl_bin=systemctl_bin,
        systemd_run_bin=systemd_run_bin,
        fs_ops=fs_ops,
        check_processes=check_processes,
        apply=apply,
        hook=hook,
    )
