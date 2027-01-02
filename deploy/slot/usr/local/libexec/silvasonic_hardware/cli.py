"""CLI entrypoint for ``silvasonic-hardware`` (D1, D2, R5)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .bench import (
    HardwareCheckReadError,
    HardwareExpected,
    format_hardware_check_lines,
    read_hardware_check,
    run_bench,
    verify_microphone,
)
from .inventory import run_inventory
from .io_utils import (
    DEFAULT_BENCH_OUTPUT_PATH,
    DEFAULT_INVENTORY_OUTPUT_PATH,
    build_default_environment,
)

EXIT_OK = 0
EXIT_FAIL = 1

#: Cgroup v2 limits matching ``silvasonic-slot-first-boot.service`` for manual runs (D5, L8).
BENCH_SYSTEMD_PROPERTIES: tuple[str, ...] = (
    "MemoryHigh=384M",
    "MemoryMax=512M",
    "CPUWeight=1",
    "CPUQuota=400%",
    "IOWeight=1",
    "OOMScoreAdjust=500",
    "TimeoutStartSec=270",
)


def build_bench_systemd_run_cmd(
    *,
    hardware_bin: Path,
    data_dir: Path | None = None,
    run_dir: Path | None = None,
    output: Path | None = None,
    expected_from: Path | None = None,
    as_json: bool = False,
) -> list[str]:
    """Build a transient ``systemd-run`` command running ``bench`` at lowest cgroup weights."""
    unit_name = f"silvasonic-hardware-bench-{os.getpid()}-{secrets.token_hex(3)}.service"
    cmd: list[str] = [
        "systemd-run",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--service-type=oneshot",
        f"--unit={unit_name}",
        "--description=Silvasonic hardware bench check",
    ]
    for prop in BENCH_SYSTEMD_PROPERTIES:
        cmd.extend(["-p", prop])
    cmd.extend(["--", str(hardware_bin)])
    if as_json:
        cmd.append("--json")
    if data_dir is not None:
        cmd.extend(["--data-dir", os.path.abspath(data_dir)])
    if run_dir is not None:
        cmd.extend(["--run-dir", os.path.abspath(run_dir)])
    cmd.extend(["bench", "--no-systemd-run"])
    if output is not None:
        cmd.extend(["--output", os.path.abspath(output)])
    if expected_from is not None:
        cmd.extend(["--expected-from", os.path.abspath(expected_from)])
    return cmd


def _in_confined_bench_unit() -> bool:
    """Return True if already running inside first-boot or a transient bench service."""
    with contextlib.suppress(OSError):
        cgroup_text = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="replace")
        if (
            "silvasonic-slot-first-boot.service" in cgroup_text
            or "silvasonic-hardware-bench-" in cgroup_text
        ):
            return True
    return False


def _should_wrap_bench_with_systemd_run(no_systemd_run: bool) -> Path | None:
    """Return executable path to wrap with ``systemd-run`` for manual bench runs, else None."""
    if no_systemd_run or os.environ.get("SILVASONIC_HARDWARE_NO_SYSTEMD_RUN", "") == "1":
        return None
    if os.geteuid() != 0:
        return None
    if not Path("/run/systemd/system").is_dir():
        return None
    if shutil.which("systemd-run") is None:
        return None
    if _in_confined_bench_unit():
        return None
    cand = Path(sys.argv[0]) if sys.argv else Path("/usr/local/sbin/silvasonic-hardware")
    if cand.is_file() and os.access(cand, os.X_OK):
        return cand.resolve()
    default_bin = Path("/usr/local/sbin/silvasonic-hardware")
    if default_bin.is_file() and os.access(default_bin, os.X_OK):
        return default_bin
    return None


def _read_regular_json_object(path: Path) -> dict[str, Any]:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"refusing symlink or non-regular file: {path}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"expected JSON object in {path}")
    return doc


def _resolve_expected(
    expected_from: Path | None,
    *,
    data_dir: Path,
    out_path: Path,
) -> tuple[HardwareExpected, str]:
    """Resolve bench expectations from provisioned.json, prior hardware-check.json, or defaults."""
    if expected_from is not None:
        # E1: an explicitly passed path that does not exist or cannot be read is always an error.
        doc = _read_regular_json_object(expected_from)
        return HardwareExpected.from_provisioned_doc(doc), expected_from.name

    mark_path = data_dir / "update" / "provisioned.json"
    try:
        doc = _read_regular_json_object(mark_path)
    except FileNotFoundError:
        pass
    else:
        return HardwareExpected.from_provisioned_doc(doc), "provisioned.json"

    # Accepted station without provisioned.json: reuse expectations from prior bench result (M1).
    try:
        prior = read_hardware_check(out_path)
    except HardwareCheckReadError:
        prior = None
    if prior is not None and isinstance(prior.get("expected"), dict):
        return HardwareExpected.from_expected_dict(prior["expected"]), out_path.name

    return HardwareExpected(), "defaults"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silvasonic-hardware",
        description="Silvasonic station hardware inventory and first-boot bench checks.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Mount point of the data partition (default: /data).",
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        default=None,
        help="Runtime status directory (default: /run/silvasonic-hardware).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_inv = sub.add_parser("inventory", help="Read-only hardware inventory (writes status.json).")
    p_inv.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Output file path (default: {DEFAULT_INVENTORY_OUTPUT_PATH}).",
    )

    p_bench = sub.add_parser(
        "bench",
        help="Active hardware bench checks (writes hardware-check.json; never touches slots/mark).",
    )
    p_bench.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Output file path (default: {DEFAULT_BENCH_OUTPUT_PATH}).",
    )
    p_bench.add_argument(
        "--expected-from",
        type=Path,
        default=None,
        help="Optional provisioned.json path supplying hardware_expected and microphones_expected.",
    )
    p_bench.add_argument(
        "--no-systemd-run",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    p_verify = sub.add_parser(
        "verify-microphone",
        help=(
            "Delayed microphone check once a missing microphone connects and promotes a "
            "segment (updates only the microphone check in hardware-check.json)."
        ),
    )
    p_verify.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"hardware-check.json path (default: {DEFAULT_BENCH_OUTPUT_PATH}).",
    )
    return parser


def _emit_plain_bench(doc: dict[str, Any]) -> None:
    print(f"expected_source: {doc.get('expected_source', 'defaults')}")
    for item in doc.get("checks", []):
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "")).upper()
        name = str(item.get("name", ""))
        summary = str(item.get("summary", ""))
        remedy = item.get("remedy")
        line = f"{status:7} {name:18} {summary}"
        if remedy and status in ("FAIL", "WARN"):
            line += f"; {remedy}"
        print(line)
    # Also surface any non-check issues cleanly if none printed.
    _ = format_hardware_check_lines(doc)


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``silvasonic-hardware inventory`` or ``silvasonic-hardware bench``."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    env = build_default_environment(data_dir=args.data_dir, run_dir=args.run_dir)

    if args.command == "inventory":
        out_path = args.output if args.output is not None else (env.run_dir / "status.json")
        try:
            doc = run_inventory(env, output_path=out_path)
        except OSError as exc:
            print(f"error: failed to write inventory to {out_path}: {exc}", file=sys.stderr)
            return EXIT_FAIL
        if args.json:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            board = doc.get("board") or {}
            mem = doc.get("memory") or {}
            med = doc.get("boot_medium") or {}
            print(
                f"board: {board.get('model') or 'unknown'} "
                f"(...{board.get('serial_last4') or '????'})"
            )
            print(f"memory_mib: {mem.get('total_mib')}")
            print(f"boot_medium: {med.get('kind')} ({med.get('model')})")
            print(f"status_file: {out_path}")
        return EXIT_OK

    if args.command == "bench":
        out_path = (
            args.output
            if args.output is not None
            else (env.data_dir / "update" / "hardware-check.json")
        )
        try:
            expected, expected_source = _resolve_expected(
                args.expected_from,
                data_dir=env.data_dir,
                out_path=out_path,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"error: cannot read hardware expectations: {exc}", file=sys.stderr)
            return EXIT_FAIL

        hw_bin = _should_wrap_bench_with_systemd_run(bool(args.no_systemd_run))
        if hw_bin is not None:
            wrapped = build_bench_systemd_run_cmd(
                hardware_bin=hw_bin,
                data_dir=args.data_dir,
                run_dir=args.run_dir,
                output=args.output,
                expected_from=args.expected_from,
                as_json=bool(args.json),
            )
            proc = subprocess.run(wrapped, check=False)
            return int(proc.returncode)
        try:
            doc = run_bench(
                env,
                expected,
                output_path=out_path,
                install_signal_handlers=True,
                expected_source=expected_source,
            )
        except OSError as exc:
            print(f"error: hardware bench failed: {exc}", file=sys.stderr)
            return EXIT_FAIL
        except RuntimeError as exc:
            print(f"error: hardware bench failed: {exc}", file=sys.stderr)
            return EXIT_FAIL
        if args.json:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            _emit_plain_bench(doc)
        return EXIT_FAIL if doc.get("overall") == "fail" else EXIT_OK

    if args.command == "verify-microphone":
        out_path = (
            args.output
            if args.output is not None
            else (env.data_dir / "update" / "hardware-check.json")
        )
        try:
            outcome = verify_microphone(
                env,
                hardware_check_path=out_path,
                install_signal_handlers=True,
            )
        except OSError as exc:
            print(f"error: delayed microphone verification failed: {exc}", file=sys.stderr)
            return EXIT_FAIL
        if args.json:
            print(json.dumps(outcome, indent=2, ensure_ascii=False))
        else:
            action = str(outcome.get("action") or "")
            if action in ("verified", "verified_partial"):
                raw_check = outcome.get("check")
                check: dict[str, Any] = raw_check if isinstance(raw_check, dict) else {}
                st = str(outcome.get("microphone_status") or "").upper()
                summary = str(check.get("summary") or "")
                remedy = check.get("remedy")
                msg = f"microphone verification {st}: {summary}"
                if remedy and st in ("FAIL", "WARN"):
                    msg += f"; {remedy}"
                stream = sys.stderr if st == "FAIL" else sys.stdout
                print(msg, file=stream)
            elif action == "unreadable":
                print(
                    f"warning: cannot read {out_path}: {outcome.get('detail')}",
                    file=sys.stderr,
                )
            elif action == "lock_error":
                print(
                    f"warning: cannot lock {out_path}: {outcome.get('detail')}",
                    file=sys.stderr,
                )
        if outcome.get("microphone_status") == "fail" or outcome.get("action") == "unreadable":
            return EXIT_FAIL
        return EXIT_OK

    parser.error(f"unknown command: {args.command}")
    return EXIT_FAIL
