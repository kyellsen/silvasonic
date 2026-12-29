"""CLI entrypoint for ``silvasonic-hardware`` (D1, D2, R5)."""

from __future__ import annotations

import argparse
import json
import os
import stat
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
)
from .inventory import run_inventory
from .io_utils import (
    DEFAULT_BENCH_OUTPUT_PATH,
    DEFAULT_INVENTORY_OUTPUT_PATH,
    build_default_environment,
)

EXIT_OK = 0
EXIT_FAIL = 1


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
        try:
            doc = _read_regular_json_object(expected_from)
        except FileNotFoundError:
            return HardwareExpected(), "defaults"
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
        doc = run_bench(
            env,
            expected,
            output_path=out_path,
            install_signal_handlers=True,
            expected_source=expected_source,
        )
        if args.json:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            _emit_plain_bench(doc)
        return EXIT_FAIL if doc.get("overall") == "fail" else EXIT_OK

    parser.error(f"unknown command: {args.command}")
    return EXIT_FAIL
