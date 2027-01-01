"""Command-line interface for ``silvasonic-slot`` (ADR-0044 §5.4, §5.5, R2)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .boot import (
    DEFAULT_BOOTSEL_DEVICE,
    DEFAULT_BOOTSEL_MOUNTPOINT,
    DEFAULT_DEVICE_TREE_ROOT,
    BootBackendError,
    Pi5FirmwareBootBackend,
)
from .bundle import BundleVerificationError, stream_decompress_member_to_device
from .confirm import (
    DEFAULT_CONFIRM_TIMEOUT_S,
    DEFAULT_RECORDING_TIMEOUT_S,
    build_default_confirmation_environment,
)
from .provisioned import format_hardware_check_status_lines
from .switcher import (
    DEFAULT_HARDWARE_BENCH_TIMEOUT_S,
    SlotRefusalError,
    SlotSwitcher,
    SwitcherConfig,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_VERIFY_FAILED = 4

#: Commands of the systemd units. Some carry ``FailureAction=reboot``.
_UNIT_COMMANDS = frozenset({"guard", "confirm", "first-boot", "deadline"})

_VERIFY_CODES = frozenset(
    {
        "bundle_missing",
        "bundle_invalid_archive",
        "signature_missing",
        "signature_invalid",
        "certificate_expired",
        "certificate_not_yet_valid",
        "certificate_untrusted",
        "manifest_invalid",
        "contract_version_unsupported",
        "image_size_mismatch",
        "image_hash_mismatch",
    }
)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silvasonic-slot",
        description="Silvasonic A/B system slot switcher (ADR-0044 §5.4).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_SLOT_DATA_DIR", "/data")),
        help="Mount point of the data partition (default: /data).",
    )
    parser.add_argument(
        "--keyring",
        type=Path,
        default=Path(
            os.environ.get("SILVASONIC_SLOT_KEYRING", "/usr/share/silvasonic/slot-keyring.pem")
        ),
        help="Path to the running slot's PEM keyring.",
    )
    parser.add_argument(
        "--platform",
        default=os.environ.get("SILVASONIC_SLOT_PLATFORM", "rpi5-arm64"),
        help="Expected hardware platform identifier (default: rpi5-arm64).",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show booted slot, autoboot.txt default, and slot state.")

    p_inst = sub.add_parser("install", help="Verify and write a signed slot bundle (steps 1-5).")
    p_inst.add_argument("bundle", type=Path, help="Path to the signed slot bundle file.")
    p_inst.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow installing a bundle older than the running release.",
    )
    p_inst.add_argument(
        "--repair",
        action="store_true",
        help="Bypass the pre-install active-recording check to deliver a repair release.",
    )

    p_act = sub.add_parser(
        "activate", help="Re-hash boot, validate target units, and arm tryboot (step 6)."
    )
    p_act.add_argument(
        "--repair",
        action="store_true",
        help="Bypass the pre-activation active-recording check to arm a repair trial.",
    )
    sub.add_parser("rollback", help="Arm a trial boot of the previously confirmed slot.")

    p_log = sub.add_parser("log", help="Display the update audit log on data.")
    p_log.add_argument("--limit", type=int, default=None, help="Show at most N latest entries.")

    sub.add_parser("guard", help="Internal: run boot guard decision table (systemd unit).")
    sub.add_parser("confirm", help="Internal: run local acceptance and commit (systemd unit).")
    sub.add_parser(
        "first-boot",
        help="Internal: run first-boot acceptance and one-shot slot-B trial (systemd unit).",
    )

    p_dead = sub.add_parser("deadline", help="Internal: deadline timer fallback (systemd unit).")
    p_dead.add_argument(
        "--mode",
        choices=("normal", "force"),
        required=True,
        help="normal (plain reboot) or force (systemctl reboot --force).",
    )

    p_stream = sub.add_parser(
        "stream-image",
        help="Internal: stream one compressed bundle image into a partition (run under IOWeight).",
    )
    p_stream.add_argument("--bundle", type=Path, required=True)
    p_stream.add_argument("--member", required=True)
    p_stream.add_argument("--target", type=Path, required=True)
    p_stream.add_argument("--size", type=int, required=True)
    p_stream.add_argument("--sha256", required=True)
    return parser


def _default_systemd_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _in_first_boot_unit() -> bool:
    """Return True when running inside ``silvasonic-slot-first-boot.service`` (already limited)."""
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "silvasonic-slot-first-boot.service" in cgroup


def _build_default_switcher(args: argparse.Namespace) -> SlotSwitcher:
    backend = Pi5FirmwareBootBackend(
        device_tree_root=Path(
            os.environ.get("SILVASONIC_SLOT_DT_ROOT", str(DEFAULT_DEVICE_TREE_ROOT))
        ),
        bootsel_device=Path(
            os.environ.get("SILVASONIC_SLOT_BOOTSEL_DEV", str(DEFAULT_BOOTSEL_DEVICE))
        ),
        mountpoint=Path(
            os.environ.get("SILVASONIC_SLOT_BOOTSEL_MNT", str(DEFAULT_BOOTSEL_MOUNTPOINT))
        ),
    )
    use_systemd_run = shutil.which("systemd-run") is not None and (
        os.environ.get("SILVASONIC_SLOT_NO_SYSTEMD_RUN", "") != "1"
    )
    use_systemd_run_for_bench = (
        use_systemd_run
        and os.geteuid() == 0
        and Path("/run/systemd/system").is_dir()
        and not _in_first_boot_unit()
    )
    cfg = SwitcherConfig(
        platform=args.platform,
        data_dir=args.data_dir,
        run_dir=Path(os.environ.get("SILVASONIC_SLOT_RUN_DIR", "/run/silvasonic-slot")),
        keyring_path=args.keyring,
        systemd_io_runner=_default_systemd_runner if use_systemd_run else None,
        use_systemd_run_for_bench=use_systemd_run_for_bench,
        recording_timeout_s=_env_float(
            "SILVASONIC_SLOT_RECORDING_TIMEOUT_S", DEFAULT_RECORDING_TIMEOUT_S
        ),
        confirm_timeout_s=_env_float(
            "SILVASONIC_SLOT_CONFIRM_TIMEOUT_S", DEFAULT_CONFIRM_TIMEOUT_S
        ),
        hardware_bench_timeout_s=_env_float(
            "SILVASONIC_HARDWARE_BENCH_TIMEOUT_S", DEFAULT_HARDWARE_BENCH_TIMEOUT_S
        ),
    )
    env = build_default_confirmation_environment(data_dir=args.data_dir)
    return SlotSwitcher(boot_backend=backend, config=cfg, confirm_env=env)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif isinstance(payload, list):
        for item in payload:
            print(json.dumps(item, ensure_ascii=False))
    elif isinstance(payload, dict):
        mic_payload = payload.get("microphone")
        hw_payload = payload.get("hardware_check")
        hw_has_pure_mic_missing = False
        if isinstance(hw_payload, dict) and isinstance(hw_payload.get("checks"), list):
            hw_has_pure_mic_missing = any(
                isinstance(item, dict)
                and item.get("name") == "microphone"
                and item.get("status") == "warn"
                and isinstance(item.get("details"), dict)
                and item["details"].get("code") == "microphone_missing"
                and not item["details"].get("extra_warnings")
                for item in hw_payload["checks"]
            )
        has_missing_mic = isinstance(mic_payload, dict) and mic_payload.get("state") == "missing"
        has_connected_unverified_mic = (
            isinstance(mic_payload, dict)
            and mic_payload.get("state") == "unverified"
            and mic_payload.get("present") is not None
            and mic_payload.get("expected") is not None
            and int(mic_payload["present"]) >= int(mic_payload["expected"])
            and hw_has_pure_mic_missing
        )
        for k, v in payload.items():
            if k == "provisioned" and "first_boot" in payload:
                continue
            if k == "microphone":
                if (
                    isinstance(v, dict)
                    and v.get("state") == "missing"
                    and v.get("present") is not None
                    and v.get("expected") is not None
                ):
                    remedy = v.get("remedy") or "connect it, recording starts by itself"
                    print(
                        f"microphone: missing ({v['present']} of {v['expected']} connected); "
                        f"{remedy}"
                    )
                elif has_connected_unverified_mic and isinstance(v, dict):
                    remedy = v.get("remedy") or "wait for first segment or check driver/profile"
                    print(
                        f"microphone: connected ({v['present']} of {v['expected']} connected), "
                        f"not yet recording/verified; {remedy}"
                    )
                continue
            if k == "hardware_check":
                if isinstance(v, dict):
                    if v.get("valid") is False:
                        err = " ".join(str(v.get("error") or "unreadable result").split())
                        print(
                            f"hardware (fail): hardware_check: {err}; "
                            "run 'silvasonic-hardware bench' to re-test"
                        )
                    else:
                        hw_for_lines = v
                        if (has_missing_mic or has_connected_unverified_mic) and isinstance(
                            v.get("checks"), list
                        ):
                            filtered_checks = [
                                item
                                for item in v["checks"]
                                if not (
                                    isinstance(item, dict)
                                    and item.get("name") == "microphone"
                                    and item.get("status") == "warn"
                                    and isinstance(item.get("details"), dict)
                                    and item["details"].get("code") == "microphone_missing"
                                    and not item["details"].get("extra_warnings")
                                )
                            ]
                            hw_for_lines = {**v, "checks": filtered_checks}
                        for status, line in format_hardware_check_status_lines(hw_for_lines):
                            print(f"hardware ({status}): {line}")
                continue
            print(f"{k}: {v}")
    else:
        print(payload)


def _emit_unit_result(payload: Any, *, as_json: bool) -> None:
    """Print a unit's result; output that cannot be written is no failure of the command.

    The work is done and recorded by then. An exit code from the output alone would let
    ``FailureAction=reboot`` restart a station whose slot is already committed.
    """
    try:
        _emit(payload, as_json=as_json)
        sys.stdout.flush()
    except OSError:
        # The interpreter flushes standard output once more at its end.
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``silvasonic-slot``."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "stream-image":
            stream_decompress_member_to_device(
                args.bundle,
                args.member,
                args.target,
                expected_size=args.size,
                expected_sha256=args.sha256,
            )
            return EXIT_OK
        switcher = _build_default_switcher(args)
        result: Any
        if args.command == "status":
            result = switcher.status()
        elif args.command == "install":
            result = switcher.install(
                args.bundle,
                allow_downgrade=args.allow_downgrade,
                repair=args.repair,
            )
        elif args.command == "activate":
            result = switcher.activate(repair=args.repair)
        elif args.command == "rollback":
            result = switcher.rollback()
        elif args.command == "log":
            result = switcher.log(limit=args.limit)
        elif args.command == "guard":
            result = switcher.guard()
            if result.get("action") == "slot_lock_timeout":
                _emit_unit_result(result, as_json=args.json)
                return EXIT_ERROR
        elif args.command == "confirm":
            result = switcher.confirm()
            if result.get("result") == "failed":
                _emit_unit_result(result, as_json=args.json)
                return EXIT_ERROR
        elif args.command == "first-boot":
            result = switcher.first_boot()
            if result.get("result") == "failed":
                _emit_unit_result(result, as_json=args.json)
                return EXIT_ERROR
        elif args.command == "deadline":
            result = switcher.deadline(mode=args.mode)
        else:
            parser.error(f"unknown command: {args.command}")
            return EXIT_USAGE
        if args.command in _UNIT_COMMANDS:
            _emit_unit_result(result, as_json=args.json)
        else:
            _emit(result, as_json=args.json)
        return EXIT_OK
    except SlotRefusalError as exc:
        err_payload = {"error": exc.code, "message": str(exc), "details": exc.details}
        if args.json:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"refused ({exc.code}): {exc}", file=sys.stderr)
        return EXIT_VERIFY_FAILED if exc.code in _VERIFY_CODES else EXIT_REFUSED
    except BundleVerificationError as exc:
        err_payload = {"error": exc.code, "message": str(exc), "details": exc.details}
        if args.json:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"verify error ({exc.code}): {exc}", file=sys.stderr)
        return EXIT_VERIFY_FAILED
    except BootBackendError as exc:
        if args.json:
            print(json.dumps({"error": "boot_backend", "message": str(exc)}), file=sys.stderr)
        else:
            print(f"boot error: {exc}", file=sys.stderr)
        return EXIT_ERROR
