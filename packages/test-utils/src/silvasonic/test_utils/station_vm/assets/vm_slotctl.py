#!/usr/bin/env python3
"""Guest-side A/B slot boot-control utility for the ADR-0056 §6.3 VM slot rig.

Reads and updates the 1024-byte GRUB environment block (``grubenv``) atomically
so the slot rig can request a try-boot (``try B --attempts 2``), confirm the
booted slot (``confirm``), or inspect slot state (``status``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

GRUBENV_HEADER = b"# GRUB Environment Block\n"
GRUBENV_SIZE = 1024
DEFAULT_GRUBENV = Path("/boot/efi/EFI/debian/grubenv")
VALID_SLOTS = ("A", "B")


def _parse_grubenv(raw: bytes) -> dict[str, str]:
    if len(raw) != GRUBENV_SIZE:
        raise ValueError(f"grubenv must be {GRUBENV_SIZE} bytes, got {len(raw)}")
    if not raw.startswith(GRUBENV_HEADER):
        raise ValueError("grubenv missing header")
    out: dict[str, str] = {}
    for line in raw[len(GRUBENV_HEADER) :].decode("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, val = line.split("=", 1)
            out[key] = val
    return out


def _serialize_grubenv(values: dict[str, str]) -> bytes:
    lines = [f"{k}={v}\n" for k, v in sorted(values.items()) if v != ""]
    body = GRUBENV_HEADER + "".join(lines).encode("utf-8")
    if len(body) > GRUBENV_SIZE:
        raise ValueError(f"grubenv payload exceeds {GRUBENV_SIZE} bytes")
    return body + b"#" * (GRUBENV_SIZE - len(body))


def _write_atomic(path: Path, payload: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _format_state(env: dict[str, str]) -> dict[str, object]:
    attempts_raw = env.get("slot_attempts_left", "0").strip()
    attempts = int(attempts_raw) if attempts_raw.isdigit() else 0
    return {
        "slot_default": env.get("slot_default", "A") or "A",
        "slot_try": env.get("slot_try", ""),
        "slot_attempts_left": attempts,
        "slot_booted": env.get("slot_booted", env.get("slot_default", "A")),
    }


def main(argv: list[str] | None = None) -> int:
    """Inspect or update the A/B slot grubenv block and print JSON state."""
    parser = argparse.ArgumentParser(description="Manage VM A/B slot grubenv state.")
    parser.add_argument("--grubenv", type=Path, default=DEFAULT_GRUBENV)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    p_try = sub.add_parser("try")
    p_try.add_argument("slot", choices=VALID_SLOTS)
    p_try.add_argument("--attempts", type=int, default=2)
    sub.add_parser("confirm")
    args = parser.parse_args(argv)

    env = _parse_grubenv(args.grubenv.read_bytes()) if args.grubenv.is_file() else {}
    if not env.get("slot_default"):
        env["slot_default"] = "A"

    if args.command == "status":
        print(json.dumps(_format_state(env)))
        return 0

    if args.command == "try":
        if args.attempts < 1 or args.attempts > 3:
            raise SystemExit("--attempts must be between 1 and 3")
        env["slot_try"] = args.slot
        env["slot_attempts_left"] = str(args.attempts)
        _write_atomic(args.grubenv, _serialize_grubenv(env))
        print(json.dumps(_format_state(env)))
        return 0

    if args.command == "confirm":
        booted = env.get("slot_booted") or env.get("slot_default", "A")
        if booted not in VALID_SLOTS:
            raise SystemExit(f"cannot confirm unknown booted slot: {booted!r}")
        env["slot_default"] = booted
        env["slot_try"] = ""
        env["slot_attempts_left"] = "0"
        _write_atomic(args.grubenv, _serialize_grubenv(env))
        print(json.dumps(_format_state(env)))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
