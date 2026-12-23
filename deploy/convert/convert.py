#!/usr/bin/env python3
"""Silvasonic running-station A/B conversion tool (ADR-0044 §5.6, steps 0 to 5).

Standard library only; runs on Debian 13's system Python as root.
Every mutating command prints what it will do first and writes only with ``--apply``.
Laid out with a modular step registry so AB4b adds steps 6 to 12 cleanly.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# Allow invoking ``python3 deploy/convert/convert.py`` directly from any working directory.
_SELF_DIR = Path(__file__).resolve().parent
if str(_SELF_DIR) not in sys.path:
    sys.path.insert(0, str(_SELF_DIR))

from _convert import common, gpt, step5  # noqa: E402


def _cmd_status(args: argparse.Namespace) -> int:
    """Print conversion state, step progress, and live disk fingerprint comparison."""
    store = common.StateStore(args.state_dir)
    out: dict[str, Any] = {
        "state_dir": str(args.state_dir),
        "state_exists": store.exists(),
        "steps_registered": [
            {
                "number": s.number,
                "name": s.name,
                "title": s.title,
                "has_rollback": s.has_rollback,
            }
            for s in common.STEP_REGISTRY
        ],
    }
    if store.exists():
        state = store.load()
        out["copies"] = state.get("copies", {})
        out["steps"] = state.get("steps", {})
        out["recorded_fingerprint"] = state.get("disk_fingerprint", {})
        if args.disk is not None and Path(args.disk).exists():
            table = gpt.parse_disk_table(Path(args.disk))
            live_fp = common.fingerprint_from_table(Path(args.disk), table)
            out["live_fingerprint"] = live_fp
            try:
                common.verify_disk_fingerprint(state, live_fp)
                out["fingerprint_match"] = True
            except common.FingerprintMismatchError as exc:
                out["fingerprint_match"] = False
                out["fingerprint_diff"] = str(exc)
    elif args.disk is not None and Path(args.disk).exists():
        table = gpt.parse_disk_table(Path(args.disk))
        out["live_fingerprint"] = common.fingerprint_from_table(Path(args.disk), table)

    if args.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(f"State dir: {args.state_dir} (exists={out['state_exists']})")
        if "copies" in out:
            print(f"Copies verified: {out['copies'].get('verified', False)}")
        steps = out.get("steps", {})
        for spec in common.STEP_REGISTRY:
            st = steps.get(str(spec.number), {}).get("status", "pending")
            print(f"  Step {spec.number} ({spec.name}): {st} — {spec.title}")
        if "fingerprint_match" in out:
            if out["fingerprint_match"]:
                print("Disk fingerprint: MATCH")
            else:
                print(f"Disk fingerprint: MISMATCH ({out['fingerprint_diff']})")
    return common.EXIT_OK


def _cmd_step5(args: argparse.Namespace) -> int:
    """Run or preview Step 5 (write GPT in ADR-0044 §5.6 order)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step5")
    res = step5.run_step5(disk_path=Path(args.disk), state_dir=args.state_dir, apply=args.apply)
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def _cmd_step5_rollback(args: argparse.Namespace) -> int:
    """Run or preview Step 5 rollback (restore sector 0 first, clear GPT copies)."""
    common.ensure_root(args.allow_non_root)
    if args.disk is None:
        raise common.PreconditionError("--disk is required for step5-rollback")
    res = step5.run_step5_rollback(
        disk_path=Path(args.disk), state_dir=args.state_dir, apply=args.apply
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    return common.EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="silvasonic-convert",
        description="Convert a running Silvasonic station to A/B layout (ADR-0044 §5.6).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("/"),
        help="Root filesystem prefix (default: /).",
    )
    parser.add_argument(
        "--disk",
        type=Path,
        default=None,
        help="Whole-disk block device or disk image path (e.g. /dev/nvme0n1).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=common.DEFAULT_STATE_DIR,
        help=f"Directory for conversion state/reports (default: {common.DEFAULT_STATE_DIR}).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform writes. Without --apply, commands only print their plan.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON result.",
    )
    parser.add_argument(
        "--allow-non-root",
        action="store_true",
        help="Bypass the root UID check (for unprivileged tests and off-host verification).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show conversion state and disk fingerprint status.")
    p_status.set_defaults(func=_cmd_status)

    p_step5 = sub.add_parser("step5", help="Step 5: write the 6-partition GPT in atomic order.")
    p_step5.set_defaults(func=_cmd_step5)

    p_step5_rb = sub.add_parser(
        "step5-rollback", help="Step 5 way back: restore saved MBR first, then clear GPT."
    )
    p_step5_rb.set_defaults(func=_cmd_step5_rollback)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning a structured exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except common.ConvertError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
