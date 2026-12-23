#!/usr/bin/env python3
"""Virtual USB microphone of the station VM: a USB device in user space (test-only).

Attaches a USB Audio Class 1 microphone (full speed, mono, S16_LE) to the
kernel's ``vhci_hcd`` over a local socket pair and answers its USB/IP requests.
The card is a real ``snd_usb_audio`` device with vendor, product and serial, so
the product's own udev rule and Controller enroll it. It carries a sine tone in
real time. The device exists while this process runs: stopping it is the unplug.

``dummy_hcd`` with ``usb_f_uac2`` cannot do this: it "does not include
isochronous transfers" (``drivers/usb/gadget/udc/dummy_hcd.c``), and USB audio
has no other kind.
"""

from __future__ import annotations

import argparse
import heapq
import math
import select
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

_VHCI = Path("/sys/devices/platform/vhci_hcd.0")
_SPEED_FULL = 2
_CMD_SUBMIT, _CMD_UNLINK, _RET_SUBMIT, _RET_UNLINK = 1, 2, 3, 4
_EPIPE, _ECONNRESET = 32, 104
_HEADER = struct.Struct(">5I28s")
_SUBMIT = struct.Struct(">5i8s")
_ISO = struct.Struct(">4i")
_AUDIO_EP = 1
#: A longer pause starts the clock anew; a shorter stall is caught up, so the rate holds.
_MAX_LAG_S = 0.25


def _descriptor(kind: int, body: bytes) -> bytes:
    return bytes([len(body) + 2, kind]) + body


def _string(text: str) -> bytes:
    return _descriptor(3, text.encode("utf-16-le"))


class Microphone:
    """Descriptors and control requests of a mono 16-bit USB Audio Class 1 microphone."""

    def __init__(
        self, *, vendor: int, product: int, strings: tuple[str, str, str], rate: int
    ) -> None:
        """Build the descriptors once; they never change."""
        if rate % 1000:
            raise ValueError(f"sample rate must be a multiple of 1000 Hz, got {rate}")
        self.packet_bytes = rate // 1000 * 2
        if self.packet_bytes > 1023:
            raise ValueError(f"{rate} Hz does not fit a full-speed isochronous packet")
        self.rate = rate
        self.device = _descriptor(
            1, struct.pack("<H4B3H4B", 0x0110, 0, 0, 0, 64, vendor, product, 0x0100, 1, 2, 3, 1)
        )
        self.strings = [_descriptor(3, struct.pack("<H", 0x0409)), *map(_string, strings)]
        control_units = _descriptor(0x24, struct.pack("<BBHBBHBB", 2, 1, 0x0201, 0, 1, 0, 0, 0))
        control_units += _descriptor(0x24, struct.pack("<BBHBBB", 3, 2, 0x0101, 0, 1, 0))
        control_header = _descriptor(
            0x24, struct.pack("<BHHBB", 1, 0x0100, 9 + len(control_units), 1, 1)
        )
        body = b"".join(
            (
                _descriptor(4, bytes([0, 0, 0, 1, 1, 0, 0])),
                control_header,
                control_units,
                _descriptor(4, bytes([1, 0, 0, 1, 2, 0, 0])),
                _descriptor(4, bytes([1, 1, 1, 1, 2, 0, 0])),
                _descriptor(0x24, struct.pack("<BBBH", 1, 2, 1, 1)),
                _descriptor(0x24, bytes([2, 1, 1, 2, 16, 1]) + rate.to_bytes(3, "little")),
                _descriptor(
                    5, struct.pack("<BBHBBB", 0x80 | _AUDIO_EP, 5, self.packet_bytes, 1, 0, 0)
                ),
                _descriptor(0x25, struct.pack("<BBBH", 1, 0, 0, 0)),
            )
        )
        self.configuration = (
            _descriptor(2, struct.pack("<H5B", 9 + len(body), 2, 1, 0, 0x80, 50)) + body
        )
        self.alt_setting = 0

    def control(self, setup: bytes) -> bytes | None:
        """Return the data of one control request, ``None`` to stall it."""
        request_type, request, value, index, length = struct.unpack("<BBHHH", setup)
        reply: bytes | None = None
        if request_type == 0x80 and request == 6:
            kind, number = value >> 8, value & 0xFF
            if kind == 1:
                reply = self.device
            elif kind == 2:
                reply = self.configuration
            elif kind == 3 and number < len(self.strings):
                reply = self.strings[number]
        elif request == 0 and request_type & 0xE0 == 0x80:
            reply = b"\0\0"
        elif request_type == 0x80 and request == 8:
            reply = b"\x01"
        elif request_type == 0x81 and request == 10:
            reply = bytes([self.alt_setting if index == 1 else 0])
        elif request_type == 0xA2 and request in (0x81, 0x82, 0x83):
            reply = self.rate.to_bytes(3, "little")
        elif request_type == 0x01 and request == 11:
            self.alt_setting = value if index == 1 else 0
            reply = b""
        elif request_type in (0x00, 0x02, 0x22):
            reply = b""
        return None if reply is None else reply[:length]


class Tone:
    """An endless sine; its table holds a whole number of periods."""

    def __init__(self, *, rate: int, freq_hz: int, amplitude: float) -> None:
        """Compute the table once."""
        frames = rate // math.gcd(rate, freq_hz)
        scale = amplitude * 32767.0
        samples = [round(scale * math.sin(2 * math.pi * freq_hz * i / rate)) for i in range(frames)]
        self._table = struct.pack(f"<{frames}h", *samples)
        self._pos = 0

    def read(self, size: int) -> bytes:
        """Return the next ``size`` bytes of the tone."""
        table = self._table
        end = self._pos + size
        data = (table * (end // len(table) + 1))[self._pos : end]
        self._pos = end % len(table)
        return data


def _receive(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("the kernel closed the USB port")
        data += chunk
    return data


def serve(sock: socket.socket, mic: Microphone, tone: Tone) -> None:
    """Answer USB/IP requests until the port is closed; audio is paced at 1 ms per packet."""
    waiting: list[tuple[float, int, int, list[tuple[int, int, int, int]]]] = []
    clock = 0.0

    def reply(command: int, seqnum: int, tail: bytes, payload: bytes = b"") -> None:
        sock.sendall(_HEADER.pack(command, seqnum, 0, 0, 0, tail.ljust(28, b"\0")) + payload)

    while True:
        timeout = max(0.0, waiting[0][0] - time.monotonic()) if waiting else None
        readable, _, _ = select.select([sock], [], [], timeout)
        now = time.monotonic()
        while waiting and waiting[0][0] <= now:
            _, seqnum, start_frame, packets = heapq.heappop(waiting)
            sizes = [min(length, mic.packet_bytes) for _, length, _, _ in packets]
            table = b"".join(
                _ISO.pack(offset, length, size, 0)
                for (offset, length, _, _), size in zip(packets, sizes, strict=True)
            )
            tail = struct.pack(">5i", 0, sum(sizes), start_frame, len(packets), 0)
            reply(_RET_SUBMIT, seqnum, tail, tone.read(sum(sizes)) + table)
        if not readable:
            continue

        command, seqnum, _devid, direction, endpoint, rest = _HEADER.unpack(_receive(sock, 48))
        if command == _CMD_UNLINK:
            victim = struct.unpack(">I", rest[:4])[0]
            kept = [entry for entry in waiting if entry[1] != victim]
            status = -_ECONNRESET if len(kept) < len(waiting) else 0
            waiting = kept
            heapq.heapify(waiting)
            reply(_RET_UNLINK, seqnum, struct.pack(">i", status))
            continue
        if command != _CMD_SUBMIT:
            raise ConnectionError(f"unexpected USB/IP command {command}")
        _flags, length, start_frame, packet_count, _interval, setup = _SUBMIT.unpack(rest)
        if direction == 0 and length:
            _receive(sock, length)
        if endpoint == _AUDIO_EP and packet_count > 0:
            raw = _receive(sock, packet_count * _ISO.size)
            packets = [tuple(entry) for entry in _ISO.iter_unpack(raw)]
            if now - clock > _MAX_LAG_S:
                clock = now
            clock += packet_count / 1000.0
            heapq.heappush(waiting, (clock, seqnum, start_frame, packets))
            continue
        data = mic.control(setup) if endpoint == 0 else None
        status, data = (-_EPIPE, b"") if data is None else (0, data)
        actual = len(data) if direction else length
        reply(_RET_SUBMIT, seqnum, struct.pack(">5i", status, actual, 0, 0, 0), data)


def _free_port() -> int:
    """Return the first free high-speed port of ``vhci_hcd`` (status 4: not connected)."""
    for line in (_VHCI / "status").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if len(fields) > 2 and fields[0] == "hs" and int(fields[2]) == 4:
            return int(fields[1])
    raise RuntimeError("vhci_hcd has no free port")


def main(argv: list[str] | None = None) -> int:
    """Attach the microphone and serve it until the process is stopped."""
    parser = argparse.ArgumentParser(description="Virtual USB microphone with a known sine tone.")
    parser.add_argument("--vendor-id", required=True)
    parser.add_argument("--product-id", required=True)
    parser.add_argument("--manufacturer", required=True)
    parser.add_argument("--product", required=True)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--sample-rate", type=int, required=True)
    parser.add_argument("--freq-hz", type=int, required=True)
    parser.add_argument("--amplitude", type=float, required=True)
    args = parser.parse_args(argv)

    mic = Microphone(
        vendor=int(args.vendor_id, 16),
        product=int(args.product_id, 16),
        strings=(args.manufacturer, args.product, args.serial),
        rate=args.sample_rate,
    )
    tone = Tone(rate=args.sample_rate, freq_hz=args.freq_hz, amplitude=args.amplitude)
    subprocess.run(["modprobe", "-a", "vhci_hcd", "snd_usb_audio"], check=True, timeout=30.0)

    kernel_side, device_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with device_side:
        with kernel_side:
            port = _free_port()
            attach = f"{port} {kernel_side.fileno()} {port + 1} {_SPEED_FULL}"
            (_VHCI / "attach").write_text(attach, encoding="ascii")
        print(f"microphone attached to port {port}", flush=True)
        try:
            serve(device_side, mic, tone)
        except ConnectionError as exc:
            print(f"microphone detached: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
