#!/usr/bin/env python3
"""Box-only stand-in Recorder fixture for testing install.py's 'recording again' check (R3).

Lives strictly in the test box (never a switch in the product). Invoked via a
per-instance drop-in on ``silvasonic-recorder@<id>.service`` using the active
release's Python interpreter (``/opt/silvasonic/current/venv/bin/python``) so
``/proc/<MainPID>/exe`` genuinely belongs to the active release directory.

Standard library only (runs cleanly under ``python3 -I -B``).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

_STOP = False


def _handle_stop(_signum: int, _frame: Any) -> None:
    global _STOP
    _STOP = True


def _sd_notify(payload: str) -> None:
    """Send one datagram to systemd's ``NOTIFY_SOCKET`` if configured."""
    addr = os.environ.get("NOTIFY_SOCKET", "").strip()
    if not addr:
        return
    target: bytes | str = b"\0" + addr[1:].encode("utf-8") if addr.startswith("@") else addr
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(payload.encode("utf-8"), target)


def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    data = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _build_status(
    *,
    instance_id: str,
    release_version: str,
    mode: str,
    standby_reason: str,
    segments_promoted: int,
    interval_s: float,
) -> dict[str, Any]:
    now_s = time.time()
    now_iso = dt.datetime.fromtimestamp(now_s, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if mode == "standby":
        healthy = standby_reason == "no_config"
        component_state = "starting" if healthy else "failed"
        component_details = f"standby: {standby_reason}"
        recorder_block: dict[str, Any] = {
            "state": "standby",
            "reason": standby_reason,
            "start_count": 1,
            "segments_promoted": 0,
            "frames_dropped": 0,
        }
        activity = "standby"
    else:
        healthy = True
        component_state = "running"
        component_details = "recording"
        recorder_block = {
            "state": "recording",
            "start_count": 1,
            "segments_promoted": segments_promoted,
            "last_segment_at": now_iso,
            "frames_dropped": 0,
        }
        activity = "recording"
    return {
        "contract_version": 1,
        "service": "recorder",
        "instance_id": instance_id,
        "timestamp": now_s,
        "health": {
            "status": "ok" if healthy else "error",
            "live": True,
            "components": {
                "recorder": {
                    "healthy": healthy,
                    "details": component_details,
                    "required": True,
                    "state": component_state,
                }
            },
        },
        "activity": activity,
        "meta": {"resources": {}},
        "interval_s": interval_s,
        "version": release_version,
        "recorder": recorder_block,
    }


def main(argv: list[str] | None = None) -> int:
    """Emit READY=1 and keep a contract-valid status.json updated until SIGTERM."""
    parser = argparse.ArgumentParser(description="Box-only stand-in Recorder fixture.")
    parser.add_argument("--instance", required=True, help="Recorder systemd instance id.")
    parser.add_argument(
        "--mode",
        choices=("recording", "standby", "fail"),
        default="recording",
        help="Simulated recorder state.",
    )
    parser.add_argument(
        "--standby-reason",
        default="device_missing",
        help="Standby reason when --mode=standby.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Status update interval in seconds.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Write one status.json and exit 0 (for dry-run tests).",
    )
    args = parser.parse_args(argv)

    if args.mode == "fail":
        return 1

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    runtime_root = Path(os.environ.get("SILVASONIC_RUNTIME_PATH", "/run/silvasonic"))
    release_version = os.environ.get("SILVASONIC_RELEASE_VERSION", "").strip()
    if not release_version:
        # Derive from /opt/silvasonic/releases/<id>/... when release.env was not loaded.
        parts = Path(sys.executable).resolve().parts
        if "releases" in parts:
            idx = parts.index("releases")
            if idx + 1 < len(parts):
                release_version = parts[idx + 1]
    if not release_version:
        release_version = "0.0.0+unknown0"

    status_path = runtime_root / args.instance / "status.json"
    segments = 1

    _atomic_write_json(
        status_path,
        _build_status(
            instance_id=args.instance,
            release_version=release_version,
            mode=args.mode,
            standby_reason=args.standby_reason,
            segments_promoted=segments,
            interval_s=args.interval,
        ),
    )
    _sd_notify("READY=1")

    if args.once:
        return 0

    while not _STOP:
        time.sleep(max(0.2, min(args.interval, 5.0)))
        if _STOP:
            break
        segments += 1
        _atomic_write_json(
            status_path,
            _build_status(
                instance_id=args.instance,
                release_version=release_version,
                mode=args.mode,
                standby_reason=args.standby_reason,
                segments_promoted=segments,
                interval_s=args.interval,
            ),
        )
        _sd_notify("WATCHDOG=1")

    return 0


if __name__ == "__main__":
    sys.exit(main())
