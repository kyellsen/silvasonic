#!/usr/bin/env python3
"""Bounded wait utilities executed inside the Debian 13 station box (R1, R7).

Uses event sources with bounded safety wakes:
- ``systemctl is-system-running --wait`` (waiting via ``inotify`` for
  ``/run/systemd/private`` if systemd is still starting, with a short bounded
  retry if the bus is transiently unavailable);
- Linux ``inotify`` (via libc ctypes) for filesystem creation/symlink events;
- ``journalctl --follow`` for systemd unit state transitions, with a bounded
  0.5 s safety wake so silent transitions resolve promptly.

Standard library only (Python 3.11+).
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import os
import select
import subprocess
import sys
import time
from pathlib import Path

_IN_CREATE = 0x00000100
_IN_MOVED_TO = 0x00000080
_IN_CLOSE_WRITE = 0x00000008
_IN_ATTRIB = 0x00000004
_IN_NONBLOCK = 0x00000800
_IN_CLOEXEC = 0x00080000


class _Inotify:
    """Minimal Linux inotify wrapper using libc via ctypes (no third-party deps)."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        fd = self._libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        self.fd = fd

    def add_watch(self, path: Path, mask: int) -> int:
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(path), mask)
        if wd < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"inotify_add_watch({path}): {os.strerror(err)}")
        return int(wd)

    def wait_event(self, timeout_s: float) -> bool:
        if timeout_s <= 0:
            return False
        readable, _, _ = select.select([self.fd], [], [], timeout_s)
        if not readable:
            return False
        while True:
            try:
                data = os.read(self.fd, 4096)
                if not data:
                    break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                raise
        return True

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def _cmd_wait_boot(timeout_s: float) -> int:
    """Block until systemd PID 1 finishes booting via ``systemctl is-system-running --wait``."""
    deadline = time.monotonic() + timeout_s
    last_out = ""
    last_err = ""
    systemd_sock = Path("/run/systemd/private")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(
                f"timeout waiting for systemd boot (stdout={last_out!r}, stderr={last_err!r})",
                file=sys.stderr,
            )
            return 1
        if not systemd_sock.exists():
            # Wait via inotify on /run/systemd (or /run) for the private socket.
            _cmd_wait_file(systemd_sock, None, min(remaining, 5.0))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print("timeout waiting for /run/systemd/private", file=sys.stderr)
                return 1
        try:
            proc = subprocess.run(
                ["systemctl", "is-system-running", "--wait"],
                capture_output=True,
                text=True,
                timeout=remaining,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print("timeout waiting for systemctl is-system-running --wait", file=sys.stderr)
            return 1

        state = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        last_out = state
        last_err = proc.stderr.strip()
        if state in ("running", "degraded"):
            print(state, flush=True)
            return 0
        # Before D-Bus comes up right after `podman start`, systemctl may return
        # "offline" or "Failed to connect to bus" briefly. Retry within deadline.
        if time.monotonic() >= deadline:
            print(
                f"systemd boot did not settle (state={state!r}, err={last_err!r})", file=sys.stderr
            )
            return 1
        time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))


def _unit_active_state(unit: str) -> str:
    proc = subprocess.run(
        ["systemctl", "show", "-p", "ActiveState", "--value", unit],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip()


def _cmd_wait_unit(unit: str, want_state: str, fail_on_failed: bool, timeout_s: float) -> int:
    """Wait for ``unit`` to reach ``want_state`` using journald follow events."""
    deadline = time.monotonic() + timeout_s
    current = _unit_active_state(unit)
    if current == want_state:
        print(current, flush=True)
        return 0
    if fail_on_failed and current == "failed":
        print(f"unit {unit} entered failed state", file=sys.stderr)
        return 2

    follower = subprocess.Popen(
        ["journalctl", "--follow", "--lines=0", "-u", unit, "-u", "init.scope"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert follower.stdout is not None
        fd = follower.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(
                    f"timeout waiting for {unit} to reach {want_state!r} (last={current!r})",
                    file=sys.stderr,
                )
                return 1
            # Wake on any journal line from the unit or PID 1, with a short upper bound
            # so a silent transition still resolves promptly.
            ready, _, _ = select.select([fd], [], [], min(0.5, remaining))
            if ready:
                line = follower.stdout.readline()
                if not line:
                    time.sleep(min(0.1, remaining))
            current = _unit_active_state(unit)
            if current == want_state:
                print(current, flush=True)
                return 0
            if fail_on_failed and current == "failed":
                print(f"unit {unit} entered failed state", file=sys.stderr)
                return 2
    finally:
        follower.terminate()
        try:
            follower.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            follower.kill()
            follower.wait(timeout=2.0)


def _file_matches(target: Path, symlink_target: str | None) -> bool:
    if symlink_target is not None:
        if not target.is_symlink():
            return False
        try:
            return os.readlink(target) == symlink_target
        except OSError:
            return False
    return target.exists() or target.is_symlink()


def _cmd_wait_file(target: Path, symlink_target: str | None, timeout_s: float) -> int:
    """Wait via Linux inotify until ``target`` exists (and optionally matches symlink target)."""
    deadline = time.monotonic() + timeout_s
    if _file_matches(target, symlink_target):
        print("EVENT:READY", flush=True)
        return 0

    inotify = _Inotify()
    try:
        watched: set[Path] = set()
        mask = _IN_CREATE | _IN_MOVED_TO | _IN_CLOSE_WRITE | _IN_ATTRIB
        while True:
            if _file_matches(target, symlink_target):
                print("EVENT:READY", flush=True)
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"timeout waiting for {target}", file=sys.stderr)
                return 1
            # Watch the nearest existing ancestor directory so creation of intermediate
            # directories also wakes us immediately.
            ancestor = target.parent
            while not ancestor.exists() and ancestor != ancestor.parent:
                ancestor = ancestor.parent
            if ancestor.is_dir() and ancestor not in watched:
                inotify.add_watch(ancestor, mask)
                watched.add(ancestor)
            inotify.wait_event(min(0.5, remaining))
    finally:
        inotify.close()


def _find_populated_staging(releases_dir: Path, prefix: str) -> Path | None:
    if not releases_dir.is_dir():
        return None
    for entry in releases_dir.iterdir():
        if entry.name.startswith(prefix) and entry.is_dir():
            try:
                if any(entry.iterdir()):
                    return entry
            except OSError:
                continue
    return None


def _cmd_wait_unpack(releases_dir: Path, release_id: str, timeout_s: float) -> int:
    """Wait via Linux inotify for ``install.py`` to start unpacking into ``.staging-<id>-*``."""
    deadline = time.monotonic() + timeout_s
    prefix = f".staging-{release_id}-"
    if _find_populated_staging(releases_dir, prefix) is not None:
        print("EVENT:UNPACK_STARTED", flush=True)
        return 0

    inotify = _Inotify()
    try:
        watched: set[Path] = set()
        mask = _IN_CREATE | _IN_MOVED_TO | _IN_CLOSE_WRITE
        while True:
            if _find_populated_staging(releases_dir, prefix) is not None:
                print("EVENT:UNPACK_STARTED", flush=True)
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(
                    f"timeout waiting for unpack staging {prefix}* under {releases_dir}",
                    file=sys.stderr,
                )
                return 1
            ancestor = releases_dir
            while not ancestor.exists() and ancestor != ancestor.parent:
                ancestor = ancestor.parent
            if ancestor.is_dir() and ancestor not in watched:
                inotify.add_watch(ancestor, mask)
                watched.add(ancestor)
            if releases_dir.is_dir():
                for entry in releases_dir.iterdir():
                    if entry.name.startswith(prefix) and entry.is_dir() and entry not in watched:
                        try:
                            inotify.add_watch(entry, mask)
                            watched.add(entry)
                        except OSError:
                            pass
            inotify.wait_event(min(0.25, remaining))
    finally:
        inotify.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for in-box event-driven waiters."""
    parser = argparse.ArgumentParser(description="Event-driven waiters inside the station box.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_boot = sub.add_parser("wait-boot", help="Wait for systemd boot completion.")
    p_boot.add_argument("--timeout", type=float, default=60.0)

    p_unit = sub.add_parser("wait-unit", help="Wait for a systemd unit state.")
    p_unit.add_argument("unit")
    p_unit.add_argument("--state", default="active")
    p_unit.add_argument("--no-fail-fast", action="store_true")
    p_unit.add_argument("--timeout", type=float, default=60.0)

    p_file = sub.add_parser("wait-file", help="Wait for a file or symlink via inotify.")
    p_file.add_argument("path", type=Path)
    p_file.add_argument("--symlink-target", default=None)
    p_file.add_argument("--timeout", type=float, default=60.0)

    p_unpack = sub.add_parser("wait-unpack", help="Wait for install.py staging unpack.")
    p_unpack.add_argument("releases_dir", type=Path)
    p_unpack.add_argument("release_id")
    p_unpack.add_argument("--timeout", type=float, default=120.0)

    args = parser.parse_args(argv)
    if args.cmd == "wait-boot":
        return _cmd_wait_boot(args.timeout)
    if args.cmd == "wait-unit":
        return _cmd_wait_unit(args.unit, args.state, not args.no_fail_fast, args.timeout)
    if args.cmd == "wait-file":
        return _cmd_wait_file(args.path, args.symlink_target, args.timeout)
    if args.cmd == "wait-unpack":
        return _cmd_wait_unpack(args.releases_dir, args.release_id, args.timeout)
    return 2


if __name__ == "__main__":
    sys.exit(main())
