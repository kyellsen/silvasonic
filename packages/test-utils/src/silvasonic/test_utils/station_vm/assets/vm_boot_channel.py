#!/usr/bin/env python3
"""Small guest-side boot interface for Pi 5 firmware and the station VM rig (R2, R3).

Stdlib-only and Python 3.13-compatible so it runs inside Debian 13 guests and
can be adopted directly underneath the slot switcher's boot interface:
- Reads the booted partition and ``tryboot`` flag as big-endian 32-bit integers
  from ``/proc/device-tree/chosen/bootloader/{partition,tryboot}`` (or a
  configured stand-in directory on non-device-tree VM architectures such as
  ``amd64``).
- Sends a reboot argument (such as ``"0 tryboot"``) out-of-band over the
  QEMU ``virtio-serial`` port ``org.silvasonic.bootctl`` before rebooting when
  running inside the station VM, or invokes ``reboot <arg>`` directly on real
  Raspberry Pi 5 hardware where the kernel's ``reboot(2)`` restart handler
  delivers the argument to the board firmware.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

#: Virtio-serial port name attached by the host VM firmware stand-in.
BOOTCTL_PORT_NAME: str = "org.silvasonic.bootctl"
#: Guest character device exposed by Linux ``virtio_console`` for ``BOOTCTL_PORT_NAME``.
BOOTCTL_DEVICE_PATH: Path = Path(f"/dev/virtio-ports/{BOOTCTL_PORT_NAME}")
#: Hardware Raspberry Pi 5 Linux device-tree directory holding ``partition`` and ``tryboot``.
PI_BOOTLOADER_DT_DIR: Path = Path("/proc/device-tree/chosen/bootloader")
#: Stand-in directory populated by the VM rig on non-device-tree architectures (``amd64``).
VM_BOOTLOADER_DT_DIR: Path = Path("/run/silvasonic-dt/chosen/bootloader")
#: Environment variable overriding the bootloader device-tree directory.
BOOTLOADER_DT_DIR_ENV: str = "SILVASONIC_BOOTLOADER_DT_DIR"


@dataclasses.dataclass(frozen=True)
class BootedState:
    """Booted partition number and one-shot trial flag reported by the firmware."""

    partition: int
    tryboot: bool


def encode_dt_u32(value: int) -> bytes:
    """Encode an unsigned 32-bit integer in big-endian device-tree format."""
    if value < 0 or value > 0xFFFFFFFF:
        raise ValueError(f"uint32 out of range: {value}")
    return struct.pack(">I", value)


def decode_dt_u32(raw: bytes) -> int:
    """Decode a 4-byte big-endian device-tree unsigned 32-bit integer."""
    if len(raw) != 4:
        raise ValueError(f"expected exactly 4 bytes for big-endian u32, got {len(raw)}")
    value: int = struct.unpack(">I", raw)[0]
    return value


def parse_reboot_arg(arg: str) -> tuple[int | None, bool]:
    """Parse a Raspberry Pi ``reboot`` argument into ``(explicit_partition, tryboot)``.

    Accepts:
    - ``""`` -> ``(None, False)`` (plain reboot)
    - ``"0 tryboot"`` -> ``(None, True)`` (one-shot ``[tryboot]`` section)
    - ``"<N>"`` (``N >= 1``) -> ``(N, False)`` (one-shot explicit partition, ADR-0044 A-28)
    - ``"<N> tryboot"`` (``N >= 1``) -> ``(N, True)``
    - ``"0"`` -> ``(None, False)``
    """
    tokens = arg.strip().split()
    if not tokens:
        return None, False
    if len(tokens) > 2:
        raise ValueError(f"unsupported reboot argument: {arg!r}")
    try:
        part_num = int(tokens[0])
    except ValueError as exc:
        raise ValueError(f"unsupported reboot argument (expected partition int): {arg!r}") from exc
    if part_num < 0:
        raise ValueError(f"unsupported negative partition in reboot argument: {arg!r}")
    tryboot = False
    if len(tokens) == 2:
        if tokens[1] != "tryboot":
            raise ValueError(f"unsupported reboot argument flag {tokens[1]!r} in {arg!r}")
        tryboot = True
    return (part_num if part_num > 0 else None), tryboot


def resolve_bootloader_dt_dir(explicit_dir: Path | None = None) -> Path:
    """Resolve the directory holding the big-endian ``partition`` and ``tryboot`` files."""
    if explicit_dir is not None:
        return explicit_dir
    env_dir = os.environ.get(BOOTLOADER_DT_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir)
    if PI_BOOTLOADER_DT_DIR.is_dir():
        return PI_BOOTLOADER_DT_DIR
    if VM_BOOTLOADER_DT_DIR.is_dir():
        return VM_BOOTLOADER_DT_DIR
    raise FileNotFoundError(
        f"bootloader device-tree directory not found at {PI_BOOTLOADER_DT_DIR} "
        f"or {VM_BOOTLOADER_DT_DIR}"
    )


def _default_reboot_runner(argv: list[str]) -> None:
    subprocess.run(argv, check=True)


class FirmwareBootClient:
    """Small guest-side boot transport usable by both the VM rig and the slot switcher."""

    def __init__(
        self,
        *,
        bootloader_dir: Path | None = None,
        bootctl_device: Path = BOOTCTL_DEVICE_PATH,
        reboot_runner: Callable[[list[str]], None] | None = None,
        io_timeout_s: float = 5.0,
    ) -> None:
        """Create a boot client targeting ``bootloader_dir`` and ``bootctl_device``."""
        self.bootloader_dir = bootloader_dir
        self.bootctl_device = bootctl_device
        self._reboot_runner = reboot_runner or _default_reboot_runner
        self._io_timeout_s = io_timeout_s

    def read_booted_state(self, bootloader_dir: Path | None = None) -> BootedState:
        """Read ``partition`` and ``tryboot`` (big-endian u32) from the device-tree directory."""
        dt_dir = resolve_bootloader_dt_dir(
            bootloader_dir if bootloader_dir is not None else self.bootloader_dir
        )
        part_raw = (dt_dir / "partition").read_bytes()
        try_raw = (dt_dir / "tryboot").read_bytes()
        return BootedState(
            partition=decode_dt_u32(part_raw),
            tryboot=decode_dt_u32(try_raw) != 0,
        )

    def _send_bootctl(self, payload: dict[str, str]) -> dict[str, object]:
        wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        st = self.bootctl_device.stat()
        if stat.S_ISSOCK(st.st_mode):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self._io_timeout_s)
                sock.connect(str(self.bootctl_device))
                sock.sendall(wire)
                buf = bytearray()
                while b"\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
        else:
            fd = os.open(self.bootctl_device, os.O_RDWR | os.O_NONBLOCK)
            try:
                view = memoryview(wire)
                written = 0
                deadline = time.monotonic() + self._io_timeout_s
                while written < len(view):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"timed out writing to {self.bootctl_device}")
                    _, wlist, _ = select.select([], [fd], [], remaining)
                    if wlist:
                        written += os.write(fd, view[written:])
                buf = bytearray()
                while b"\n" not in buf:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"timed out awaiting ACK from {self.bootctl_device}")
                    rlist, _, _ = select.select([fd], [], [], remaining)
                    if rlist:
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            break
                        buf.extend(chunk)
            finally:
                os.close(fd)
        line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            raise RuntimeError(f"empty reply from bootctl channel {self.bootctl_device}")
        reply: dict[str, object] = json.loads(line)
        if reply.get("ok") is not True:
            raise RuntimeError(f"bootctl rejected request {payload!r}: {reply!r}")
        return reply

    def notify_watchdog_armed(self) -> None:
        """Notify the host VM rig that user space has opened ``/dev/watchdog``."""
        if self.bootctl_device.exists():
            self._send_bootctl({"cmd": "watchdog_armed"})

    def request_reboot(self, arg: str = "") -> None:
        """Reboot the guest, delivering ``arg`` via ``bootctl`` in the VM or ``reboot <arg>``.

        Inside a VM (when ``bootctl_device`` exists), every reboot — including a
        plain reboot (``arg=""``) — sends ``{"cmd": "reboot", "arg": arg}`` so
        any stale trial request from an earlier failed/inhibited reboot is
        cleared. If the local reboot command raises after sending a non-empty
        argument, the pending request is rolled back with an empty argument.
        """
        cleaned = arg.strip()
        parse_reboot_arg(cleaned)
        if self.bootctl_device.exists():
            self._send_bootctl({"cmd": "reboot", "arg": cleaned})
            try:
                self._reboot_runner(["reboot"])
            except BaseException:
                if cleaned:
                    with contextlib.suppress(Exception):
                        self._send_bootctl({"cmd": "reboot", "arg": ""})
                raise
            return
        if not cleaned:
            self._reboot_runner(["reboot"])
            return
        self._reboot_runner(["reboot", cleaned])

    def reboot_tryboot(self, partition: int = 0) -> None:
        """Request a one-shot ``[tryboot]`` trial reboot (default ``0 tryboot``)."""
        if partition < 0:
            raise ValueError(f"partition must be >= 0, got {partition}")
        self.request_reboot(f"{partition} tryboot")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for inspecting boot state or triggering a trial reboot inside a guest."""
    parser = argparse.ArgumentParser(description="Read firmware boot info or request tryboot.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Print booted partition and tryboot flag as JSON.")
    p_status.add_argument("--dt-dir", type=Path, default=None)

    p_reboot = sub.add_parser("reboot", help="Trigger a plain or tryboot reboot.")
    p_reboot.add_argument("arg", nargs="?", default="", help="Reboot argument, e.g. '0 tryboot'.")
    p_reboot.add_argument("--bootctl", type=Path, default=BOOTCTL_DEVICE_PATH)

    p_wd = sub.add_parser("watchdog-armed", help="Notify host rig that /dev/watchdog is open.")
    p_wd.add_argument("--bootctl", type=Path, default=BOOTCTL_DEVICE_PATH)

    args = parser.parse_args(argv)
    if args.command == "status":
        client = FirmwareBootClient(bootloader_dir=args.dt_dir)
        state = client.read_booted_state()
        print(json.dumps({"partition": state.partition, "tryboot": state.tryboot}))
        return 0
    if args.command == "reboot":
        client = FirmwareBootClient(bootctl_device=args.bootctl)
        client.request_reboot(str(args.arg))
        return 0
    if args.command == "watchdog-armed":
        client = FirmwareBootClient(bootctl_device=args.bootctl)
        client.notify_watchdog_armed()
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
