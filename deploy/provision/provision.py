#!/usr/bin/env python3
"""Silvasonic workstation station-provisioning CLI (ADR-0057, ND2-ND4, usb1, mass1).

Standard library only (Python 3.12+). Implements ``check <batch>``,
``write <batch>``, ``write-many <batch>``, ``bootloader <batch|bundle>``,
``bootloader-card <bundle> --device <path>``, ``labels <batch> --out <csv>``,
``enrol <batch> --station <name>``, ``replace <batch> --station <name>``,
``status <batch>``, ``deliver <batch>``, ``retire <batch> --station <name>``,
and ``boards``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# Allow invoking ``python3 deploy/provision/provision.py`` from any working directory.
_SELF_DIR = Path(__file__).resolve().parent
if str(_SELF_DIR) not in sys.path:
    sys.path.insert(0, str(_SELF_DIR))

from _provision import (  # noqa: E402
    DEFAULT_KEYRING_PATH,
    batch,
    bootloader,
    bundle_cache,
    disks,
    lifecycle,
    series,
    writer,
    writer_child,
)
from _provision.secrets import SecretRedactor  # noqa: E402

EXIT_OK = lifecycle.EXIT_OK
EXIT_ERROR = lifecycle.EXIT_ERROR
EXIT_USAGE = lifecycle.EXIT_USAGE
EXIT_ATTENTION = lifecycle.EXIT_ATTENTION
EXIT_SERVER_UNAVAILABLE = lifecycle.EXIT_SERVER_UNAVAILABLE


def _cmd_check(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    cache_dir = Path(args.cache_dir) if args.cache_dir is not None else None
    model_cache = Path(args.model_cache) if args.model_cache is not None else None
    keyring_path = Path(args.keyring) if args.keyring is not None else DEFAULT_KEYRING_PATH

    # Pass 1: syntax, keys, secrets, structural validation (all errors at once).
    spec, issues = batch.parse_and_validate_batch(batch_path)

    # Also check ledger state if ledger module is present and file exists (R0/L7).
    ledger_used_names: set[str] = set()
    ledger_used_hosts: set[str] = set()
    done_station_names: set[str] = set()
    ledger_error: str | None = None
    try:
        from _provision import ledger as ledger_mod
    except ImportError:
        ledger_mod = None

    effective_batch_id = spec.batch_id if spec is not None else batch.extract_batch_id(batch_path)
    terminal_events = {"written", "enrolled", "delivered", "replaced", "retired"}
    ledger_terminal_by_name: dict[str, str] = {}
    ledger_terminal_by_host: dict[str, str] = {}

    if ledger_mod is not None:
        lp = ledger_mod.ledger_path_for_batch(batch_path)
        if lp.exists() or lp.is_symlink():
            try:
                events = ledger_mod.read_ledger(lp)
                for ev in events:
                    if effective_batch_id is not None and ev.batch_id != effective_batch_id:
                        ledger_error = (
                            f"ledger {lp.name} belongs to batch {ev.batch_id!r}, "
                            f"not {effective_batch_id!r}"
                        )
                        break
                    if ev.event in terminal_events:
                        ledger_terminal_by_name[ev.name] = ev.host
                        ledger_terminal_by_host[ev.host.lower()] = ev.name
            except ledger_mod.LedgerError as exc:
                ledger_error = redactor.redact(str(exc))

    # L7: a station already written under the same batch.id with matching (name, host)
    # is reported as done, not as an error; a mismatched name/host conflict is still refused.
    if ledger_error is None and spec is not None:
        for st in spec.stations:
            recorded_host = ledger_terminal_by_name.get(st.name)
            recorded_name = ledger_terminal_by_host.get(st.host.lower())
            if recorded_host is not None and recorded_host.lower() == st.host.lower():
                done_station_names.add(st.name)
            else:
                if recorded_host is not None:
                    ledger_used_names.add(st.name)
                if recorded_name is not None and recorded_name != st.name:
                    ledger_used_hosts.add(st.host)

    prepared: bundle_cache.PreparedBundle | None = None
    bundle_error: str | None = None

    # Always attempt bundle verification whenever [batch].bundle points to an existing file,
    # even if other fields had errors, so release-aware checks report all errors in one run (F5).
    candidate_bundle, candidate_sha = batch.extract_bundle_reference(batch_path)
    if candidate_bundle is not None:
        try:
            prepared = bundle_cache.prepare_bundle_and_models(
                candidate_bundle,
                expected_sha256=candidate_sha,
                keyring_path=keyring_path,
                cache_dir=cache_dir,
                model_source_cache=model_cache,
                redactor=redactor,
            )
        except bundle_cache.BundleCheckError as exc:
            bundle_error = redactor.redact(str(exc))

    # Pass 2: re-validate with release profiles, max_microphones, and ledger uniqueness.
    if prepared is not None or ledger_used_names or ledger_used_hosts:
        spec, issues = batch.parse_and_validate_batch(
            batch_path,
            known_profiles=prepared.profile_slugs if prepared is not None else None,
            max_microphones=prepared.max_microphones if prepared is not None else None,
            ledger_used_names=ledger_used_names or None,
            ledger_used_hosts=ledger_used_hosts or None,
        )

    all_errors: list[str] = [redactor.redact(i.format_line(batch_path)) for i in issues]
    bundle_error_line: int | None = None
    if bundle_error is not None:
        bundle_line, sha_line = batch.extract_bundle_reference_lines(batch_path)
        bundle_error_line = sha_line if "SHA-256 mismatch" in bundle_error else bundle_line
        all_errors.append(f"{batch_path}:{bundle_error_line}: [bundle] {bundle_error}")
    if ledger_error is not None:
        all_errors.append(f"{batch_path}: [ledger] {ledger_error}")

    if all_errors or spec is None or prepared is None:
        if args.json:
            payload: dict[str, Any] = {
                "ok": False,
                "batch": str(batch_path),
                "issues": [
                    {
                        "line": i.line,
                        "field": i.field,
                        "code": i.code,
                        "message": redactor.redact(i.message),
                    }
                    for i in issues
                ],
                "bundle_error": bundle_error,
                "bundle_error_line": bundle_error_line,
                "ledger_error": ledger_error,
            }
            print(redactor.redact(json.dumps(payload, indent=2, sort_keys=True)))
        else:
            for line in all_errors:
                print(line, file=sys.stderr)
        return EXIT_ERROR

    done_list = [st.name for st in spec.stations if st.name in done_station_names]
    summary: dict[str, Any] = {
        "ok": True,
        "batch_id": spec.batch_id,
        "group": spec.group,
        "update_channel": spec.update_channel,
        "bundle_release": prepared.bundle_manifest.release,
        "bundle_sha256": prepared.bundle_manifest.bundle_sha256,
        "cert_not_after": prepared.cert_not_after.isoformat().replace("+00:00", "Z"),
        "models_verified": len(prepared.release_models),
        "station_count": len(spec.stations),
        "done_count": len(done_list),
        "done_stations": done_list,
        "stations": [
            {
                "name": st.name,
                "host": st.host,
                "status": "done" if st.name in done_station_names else "pending",
            }
            for st in spec.stations
        ],
    }
    if args.json:
        print(redactor.redact(json.dumps(summary, indent=2, sort_keys=True)))
    else:
        done_part = f", {len(done_list)} done" if done_list else ""
        print(
            f"OK: batch {spec.batch_id} ({len(spec.stations)} station(s){done_part}, "
            f"release {prepared.bundle_manifest.release}, "
            f"{len(prepared.release_models)} model(s) verified)"
        )
    return EXIT_OK


def format_write_summary(
    result: writer.ProvisionedMediumResult,
    *,
    is_replace: bool = False,
) -> str:
    """Format post-write label, durations, link speed, and ordered next steps (R7, D3)."""
    heading = "Replacement medium" if is_replace else "Medium"
    lines: list[str] = [
        f"Label: {result.station_name} | {result.host} | {result.short_id}",
        f"{heading} written and verified ({result.device_path}, GPT {result.gpt_guid}).",
    ]
    for algo, fp in sorted(result.ssh_host_key_fingerprints.items()):
        lines.append(f"  SSH {algo}: {fp}")

    if is_replace and (result.known_hosts_remove_command or result.known_hosts_lines):
        lines.append("Replace old SSH host keys in ~/.ssh/known_hosts:")
        if result.known_hosts_remove_command:
            lines.append(f"  {result.known_hosts_remove_command}")
        for kh_line in result.known_hosts_lines:
            lines.append(f"  {kh_line}")

    if result.bootloader_reason == "never":
        lines.append("Note: bootloader update was skipped (--bootloader never).")

    # Step durations (R7) and optional disk link speed.
    lines.append("Durations:")
    if result.way == "usb":
        if result.bootloader_status == "written" and result.bootloader_seconds is not None:
            lines.append(
                f"  Bootloader: {result.bootloader_seconds:.1f}s ({result.bootloader_date or ''})"
            )
        elif result.bootloader_reason == "never":
            lines.append("  Bootloader: skipped (--bootloader never)")
        elif result.bootloader_status == "skipped":
            lines.append("  Bootloader: skipped (already current)")
    if result.images_seconds is not None:
        lines.append(f"  Images:     {result.images_seconds:.1f}s")
    if result.readback_seconds is not None:
        lines.append(f"  Read-back:  {result.readback_seconds:.1f}s")
    lines.append(f"  Total:      {result.total_seconds:.1f}s")
    if result.disk_link_speed is not None:
        lines.append(f"Disk link speed: {result.disk_link_speed}")

    lines.append("Next steps:")
    if result.way == "usb":
        lines.append("  1. Unplug the USB-C cable from this workstation.")
        lines.append(
            "  2. Connect the network (Ethernet cable or configured Wi-Fi) and microphone."
        )
        lines.append(
            "  3. Connect the power supply or PoE the station will really run on "
            "(the first boot tests that supply; a workstation USB port is no measure for it)."
        )
    else:
        lines.append("  1. Remove the medium from the reader and insert it into the Pi 5.")
        lines.append(
            "  2. Connect the network (Ethernet cable or configured Wi-Fi) and microphone."
        )
        lines.append(
            "  3. Connect the power supply or PoE the station will really run on "
            "(the first boot tests that supply)."
        )
    return "\n".join(lines)


def _cmd_write(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    device = Path(args.device) if args.device is not None else None
    gadget_dir = Path(args.gadget_dir) if args.gadget_dir is not None else None
    keyring_path = Path(args.keyring) if args.keyring is not None else DEFAULT_KEYRING_PATH
    cache_dir = Path(args.cache_dir) if args.cache_dir is not None else None
    model_cache = Path(args.model_cache) if args.model_cache is not None else None

    extra_usb_kwargs: dict[str, Any] = {}
    if getattr(args, "usb_port", None) is not None:
        extra_usb_kwargs["usb_port"] = args.usb_port
    if getattr(args, "board", None) is not None:
        extra_usb_kwargs["board_suffix"] = args.board
    if getattr(args, "bootloader", None) is not None:
        extra_usb_kwargs["bootloader_mode"] = args.bootloader

    result = writer.write_station(
        batch_path,
        station_name=args.station,
        device=device,
        wipe=bool(args.wipe),
        rpiboot=bool(args.rpiboot),
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=int(args.rpiboot_timeout),
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        model_cache=model_cache,
        secret_command=args.secret_cmd,
        fleet_admin_url=args.fleet_admin_url,
        **extra_usb_kwargs,
    )
    if args.json:
        print(redactor.redact(json.dumps(result.to_dict(), indent=2, sort_keys=True)), flush=True)
    else:
        print(redactor.redact(format_write_summary(result, is_replace=False)), flush=True)

    # R7a & L3: follow first boot after write --usb unless --no-follow; ending or failing
    # to follow MUST NEVER fail `write` or suggest the medium is incomplete.
    if result.way == "usb" and not bool(getattr(args, "no_follow", False)):
        follow_stream = sys.stderr if args.json else sys.stdout

        def _emit_follow(line: str) -> None:
            print(redactor.redact(line), file=follow_stream, flush=True)

        try:
            lifecycle.follow_station_first_boot(
                station_name=result.station_name,
                station_id=result.station_id,
                host=result.host,
                written_at=result.written_at,
                fleet_url=result.fleet_url,
                fleet_admin_url=args.fleet_admin_url,
                token_status=result.token_status,
                min_expected_mics=result.microphones_expected,
                batch_path=batch_path,
                progress_fn=_emit_follow,
                redactor=redactor,
            )
        except KeyboardInterrupt:
            _emit_follow(
                f"{result.station_name}: stopped following (medium is written and verified)."
            )
        except Exception as exc:
            _emit_follow(
                f"{result.station_name}: first-boot follow ended with an error "
                f"({exc}); the medium is written and verified."
            )
    return EXIT_OK


def _cmd_enrol(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    device = Path(args.device) if args.device is not None else None
    gadget_dir = Path(args.gadget_dir) if args.gadget_dir is not None else None

    extra_usb_kwargs: dict[str, Any] = {}
    if getattr(args, "usb_port", None) is not None:
        extra_usb_kwargs["usb_port"] = args.usb_port
    if getattr(args, "board", None) is not None:
        extra_usb_kwargs["board_suffix"] = args.board

    result = writer.enrol_station(
        batch_path,
        station_name=args.station,
        device=device,
        rpiboot=bool(args.rpiboot),
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=int(args.rpiboot_timeout),
        fleet_admin_url=args.fleet_admin_url,
        **extra_usb_kwargs,
    )
    if args.json:
        print(redactor.redact(json.dumps(result.to_dict(), indent=2, sort_keys=True)))
    else:
        print(
            f"Enrolled: {result.station_name} | {result.host} | {result.short_id}\n"
            f"Fleet credentials written and verified ({result.device_path}, "
            f"token {result.token_prefix}..., GPT {result.gpt_guid})."
        )
    return EXIT_OK


def _cmd_replace(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    device = Path(args.device) if args.device is not None else None
    gadget_dir = Path(args.gadget_dir) if args.gadget_dir is not None else None
    keyring_path = Path(args.keyring) if args.keyring is not None else DEFAULT_KEYRING_PATH
    cache_dir = Path(args.cache_dir) if args.cache_dir is not None else None
    model_cache = Path(args.model_cache) if args.model_cache is not None else None

    extra_usb_kwargs: dict[str, Any] = {}
    if getattr(args, "usb_port", None) is not None:
        extra_usb_kwargs["usb_port"] = args.usb_port
    if getattr(args, "board", None) is not None:
        extra_usb_kwargs["board_suffix"] = args.board
    if getattr(args, "bootloader", None) is not None:
        extra_usb_kwargs["bootloader_mode"] = args.bootloader

    result = writer.replace_station(
        batch_path,
        station_name=args.station,
        device=device,
        wipe=bool(args.wipe),
        rpiboot=bool(args.rpiboot),
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=int(args.rpiboot_timeout),
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        model_cache=model_cache,
        secret_command=args.secret_cmd,
        fleet_admin_url=args.fleet_admin_url,
        **extra_usb_kwargs,
    )
    if args.json:
        print(redactor.redact(json.dumps(result.to_dict(), indent=2, sort_keys=True)))
    else:
        print(redactor.redact(format_write_summary(result, is_replace=True)), flush=True)
    return EXIT_OK


def _cmd_write_many(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    gadget_dir = Path(args.gadget_dir) if args.gadget_dir is not None else None
    keyring_path = Path(args.keyring) if args.keyring is not None else DEFAULT_KEYRING_PATH
    cache_dir = Path(args.cache_dir) if args.cache_dir is not None else None
    model_cache = Path(args.model_cache) if args.model_cache is not None else None
    labels_out = Path(args.labels) if args.labels is not None else None

    follow_opt: bool | None = None
    if getattr(args, "no_follow", False):
        follow_opt = False
    elif getattr(args, "follow", False):
        follow_opt = True

    res = series.write_many(
        batch_path,
        source=args.source,
        parallel=int(args.parallel),
        count=int(args.count) if args.count is not None else None,
        bootloader_mode=args.bootloader,
        labels_out=labels_out,
        follow=follow_opt,
        gadget_dir=gadget_dir,
        rpiboot_timeout_s=int(args.rpiboot_timeout),
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        model_cache=model_cache,
        secret_command=args.secret_cmd,
        fleet_admin_url=args.fleet_admin_url,
        json_mode=bool(args.json),
    )
    return res.exit_code


def _cmd_bootloader(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    del redactor
    target_path = Path(args.target)
    keyring_path = Path(args.keyring) if args.keyring is not None else DEFAULT_KEYRING_PATH
    cache_dir = Path(args.cache_dir) if args.cache_dir is not None else None
    res = series.flash_bootloaders_many(
        target_path,
        count=int(args.count) if args.count is not None else None,
        parallel=int(args.parallel),
        mode=args.bootloader,
        rpiboot_timeout_s=int(args.rpiboot_timeout),
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        json_mode=bool(args.json),
    )
    return res.exit_code


def _cmd_bootloader_card(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    bundle_path = Path(args.bundle)
    device = Path(args.device)
    keyring_path = Path(args.keyring) if args.keyring is not None else DEFAULT_KEYRING_PATH
    cache_dir = Path(args.cache_dir) if args.cache_dir is not None else None
    res = writer.write_bootloader_card(
        bundle_path,
        device=device,
        wipe=bool(args.wipe),
        keyring_path=keyring_path,
        cache_dir=cache_dir,
        confirm_fn=series.prompt_stderr if args.json else None,
    )
    if args.json:
        print(redactor.redact(json.dumps(res.to_dict(), indent=2, sort_keys=True)))
    else:
        print(
            f"Bootloader card written and verified ({res.device_path}).\n"
            f"  Bundle:     {res.bundle_release}\n"
            f"  Bootloader: {res.bootloader_date} (sha256={res.bootloader_sha256[:12]}...)\n"
            f"  Files:      {', '.join(res.files_written)}\n"
            f"  Duration:   {res.total_seconds:.1f}s\n"
            "Usage: insert into a Raspberry Pi 5 and power on; wait for the fast green LED, "
            "power off, and reuse the card on the next board.\n"
            "Note: boards updated with a bootloader card do not enter the workstation record "
            "of finished boards (bootloaders.json)."
        )
    return EXIT_OK


def _cmd_labels(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    out_path = Path(args.out)
    rows = series.write_labels_csv(batch_path, out_path, redactor=redactor)
    if args.json:
        payload = {
            "ok": True,
            "out": str(out_path),
            "count": len(rows),
            "labels": [
                {
                    "name": r.name,
                    "host": r.host,
                    "group": r.group,
                    "short_id": r.short_id,
                    "written_at": r.written_at,
                }
                for r in rows
            ],
        }
        print(redactor.redact(json.dumps(payload, indent=2, sort_keys=True)))
    else:
        print(f"Wrote {len(rows)} station label(s) to {out_path}.")
    return EXIT_OK


def _cmd_boards(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    sys_usb_root = (
        Path(args.sys_usb_root)
        if getattr(args, "sys_usb_root", None) is not None
        else bootloader.DEFAULT_SYS_USB_ROOT
    )
    boards = bootloader.list_rpiboot_boards(sys_usb_root=sys_usb_root)
    if args.json:
        payload = {"boards": [b.to_public_dict() for b in boards]}
        print(redactor.redact(json.dumps(payload, indent=2, sort_keys=True)))
        return EXIT_OK
    if not boards:
        print("No Raspberry Pi 5 boards found in USB boot mode (0a5c:2712).")
        return EXIT_OK
    print("PORT       BOARD")
    print("---------  ---------")
    for b in boards:
        print(f"{b.usb_port:<9}  ...{b.serial_suffix}")
    return EXIT_OK


def _cmd_status(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    follow_station = getattr(args, "follow", None)
    if follow_station is not None:
        follow_stream = sys.stderr if args.json else sys.stdout

        def _emit_follow(line: str) -> None:
            print(redactor.redact(line), file=follow_stream, flush=True)

        if follow_station == "":
            bres = lifecycle.follow_batch_first_boots(
                batch_path,
                fleet_admin_url=args.fleet_admin_url,
                progress_fn=_emit_follow,
                redactor=redactor,
            )
            if args.json:
                print(redactor.redact(json.dumps(bres.to_dict(), indent=2, sort_keys=True)))
            if bres.outcome == "accepted":
                return EXIT_OK
            if bres.outcome in {"no_fleet", "auth_refused"}:
                return EXIT_SERVER_UNAVAILABLE
            if bres.outcome in {"partial", "timeout", "interrupted"}:
                return EXIT_ATTENTION
            return EXIT_ERROR

        fres = lifecycle.follow_batch_station(
            batch_path,
            station_name=follow_station,
            fleet_admin_url=args.fleet_admin_url,
            progress_fn=_emit_follow,
            redactor=redactor,
        )
        if args.json:
            print(redactor.redact(json.dumps(fres.to_dict(), indent=2, sort_keys=True)))
        if fres.outcome == "accepted":
            return EXIT_OK
        if fres.outcome in {"no_fleet", "auth_refused"} or (
            fres.outcome == "timeout" and fres.last_state == "server_unavailable"
        ):
            return EXIT_SERVER_UNAVAILABLE
        if fres.outcome in {"timeout", "interrupted"}:
            return EXIT_ATTENTION
        return EXIT_ERROR

    report = lifecycle.inspect_batch_status(
        batch_path,
        fleet_admin_url=args.fleet_admin_url,
        redactor=redactor,
    )
    if args.json:
        print(redactor.redact(json.dumps(report.to_dict(), indent=2, sort_keys=True)))
    else:
        print(redactor.redact(lifecycle.format_status_report(report)))
    return report.exit_code


def _cmd_deliver(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    result = lifecycle.deliver_batch(
        batch_path,
        station_name=args.station,
        unseen=bool(args.unseen),
        fleet_admin_url=args.fleet_admin_url,
        redactor=redactor,
    )
    if args.json:
        print(redactor.redact(json.dumps(result.to_dict(), indent=2, sort_keys=True)))
    else:
        print(redactor.redact(lifecycle.format_deliver_result(result)))
    return result.exit_code


def _cmd_retire(args: argparse.Namespace, *, redactor: SecretRedactor) -> int:
    batch_path = Path(args.batch)
    result = lifecycle.retire_station(
        batch_path,
        station_name=args.station,
        fleet_admin_url=args.fleet_admin_url,
        redactor=redactor,
    )
    if args.json:
        print(redactor.redact(json.dumps(result.to_dict(), indent=2, sort_keys=True)))
    else:
        print(redactor.redact(lifecycle.format_retire_result(result)))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """Build the ``provision.py`` CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="provision.py",
        description="Silvasonic workstation station provisioning tool (ADR-0057).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser(
        "check",
        help="Validate a batch file, verify its bundle and models, and check its ledger.",
    )
    p_check.add_argument("batch", help="Path to the TOML batch file.")
    p_check.add_argument(
        "--keyring",
        default=None,
        help="Slot signing keyring PEM path (default: deploy/image/keyring/slot-keyring.pem).",
    )
    p_check.add_argument(
        "--cache-dir",
        default=None,
        help="Workstation cache directory for unpacked bundle images and models.",
    )
    p_check.add_argument(
        "--model-cache",
        default=None,
        help="Optional local directory of pre-downloaded model files or archives.",
    )
    p_check.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_write = sub.add_parser(
        "write",
        help="Write and verify a blank SD card or NVMe SSD for the next (or named) station.",
    )
    p_write.add_argument("batch", help="Path to the TOML batch file.")
    p_write.add_argument(
        "--station",
        default=None,
        help="Write a specific station by name instead of picking the next unclaimed station.",
    )
    p_write.add_argument(
        "--device",
        default=None,
        help="Target whole-disk device path (e.g. /dev/sdb); skips waiting for a new disk.",
    )
    p_write.add_argument(
        "--wipe",
        action="store_true",
        help="Allow overwriting an existing station medium (requires typing disk serial).",
    )
    p_write.add_argument(
        "--usb",
        "--rpiboot",
        dest="rpiboot",
        action="store_true",
        help=(
            "Write a card or SSD inside a Raspberry Pi 5 over USB-C via rpiboot "
            "(updates the bootloader first by default; --rpiboot is an alias)."
        ),
    )
    p_write.add_argument(
        "--usb-port",
        default=None,
        help="Select one Raspberry Pi 5 by sysfs USB port path (e.g. 1-2.3) when using --usb.",
    )
    p_write.add_argument(
        "--board",
        default=None,
        help="Select one Raspberry Pi 5 by the last characters of its serial when using --usb.",
    )
    p_write.add_argument(
        "--bootloader",
        choices=("auto", "always", "never"),
        default=None,
        help=(
            "Pi 5 bootloader update policy with --usb: auto (default, flash once per board+hash), "
            "always (force re-flash), or never (skip bootloader update)."
        ),
    )
    p_write.add_argument(
        "--no-follow",
        action="store_true",
        help="Do not follow first-boot status on the fleet server after write --usb finishes.",
    )
    p_write.add_argument(
        "--gadget-dir",
        default=None,
        help=f"Override directory of the {disks.RPIBOOT_GADGET} rpiboot boot image.",
    )
    p_write.add_argument(
        "--rpiboot-timeout",
        type=int,
        default=disks.RPIBOOT_TIMEOUT_S,
        help=f"Timeout in seconds for rpiboot (default: {disks.RPIBOOT_TIMEOUT_S}).",
    )
    p_write.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_write.add_argument(
        "--secret-cmd",
        default=None,
        help="Override operator secret-lookup command (default: SILVASONIC_PROVISION_SECRET_CMD).",
    )
    p_write.add_argument(
        "--keyring",
        default=None,
        help="Slot signing keyring PEM path (default: deploy/image/keyring/slot-keyring.pem).",
    )
    p_write.add_argument(
        "--cache-dir",
        default=None,
        help="Workstation cache directory for unpacked bundle images and models.",
    )
    p_write.add_argument(
        "--model-cache",
        default=None,
        help="Optional local directory of pre-downloaded model files or archives.",
    )
    p_write.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_enrol = sub.add_parser(
        "enrol",
        help="Register an offline-written medium on the fleet server and write its token.",
    )
    p_enrol.add_argument("batch", help="Path to the TOML batch file.")
    p_enrol.add_argument(
        "--station",
        required=True,
        help="Name of the station whose offline-written medium is being enrolled.",
    )
    p_enrol.add_argument(
        "--device",
        default=None,
        help="Target whole-disk device path (e.g. /dev/sdb); skips waiting for a new disk.",
    )
    p_enrol.add_argument(
        "--usb",
        "--rpiboot",
        dest="rpiboot",
        action="store_true",
        help=(
            "Enrol a card or SSD inside a Raspberry Pi 5 over USB-C via rpiboot "
            "(--rpiboot is an alias)."
        ),
    )
    p_enrol.add_argument(
        "--usb-port",
        default=None,
        help="Select one Raspberry Pi 5 by sysfs USB port path (e.g. 1-2.3) when using --usb.",
    )
    p_enrol.add_argument(
        "--board",
        default=None,
        help="Select one Raspberry Pi 5 by the last characters of its serial when using --usb.",
    )
    p_enrol.add_argument(
        "--gadget-dir",
        default=None,
        help=f"Override directory of the {disks.RPIBOOT_GADGET} rpiboot boot image.",
    )
    p_enrol.add_argument(
        "--rpiboot-timeout",
        type=int,
        default=disks.RPIBOOT_TIMEOUT_S,
        help=f"Timeout in seconds for rpiboot (default: {disks.RPIBOOT_TIMEOUT_S}).",
    )
    p_enrol.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_enrol.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_replace = sub.add_parser(
        "replace",
        help="Write a replacement medium for a known station, keeping its station-id.",
    )
    p_replace.add_argument("batch", help="Path to the TOML batch file.")
    p_replace.add_argument(
        "--station",
        required=True,
        help="Name of the existing station whose medium is being replaced.",
    )
    p_replace.add_argument(
        "--device",
        default=None,
        help="Target whole-disk device path (e.g. /dev/sdb); skips waiting for a new disk.",
    )
    p_replace.add_argument(
        "--wipe",
        action="store_true",
        help="Allow overwriting another station's medium (requires typing disk serial).",
    )
    p_replace.add_argument(
        "--usb",
        "--rpiboot",
        dest="rpiboot",
        action="store_true",
        help=(
            "Write a replacement card or SSD inside a Raspberry Pi 5 over USB-C via rpiboot "
            "(--rpiboot is an alias)."
        ),
    )
    p_replace.add_argument(
        "--usb-port",
        default=None,
        help="Select one Raspberry Pi 5 by sysfs USB port path (e.g. 1-2.3) when using --usb.",
    )
    p_replace.add_argument(
        "--board",
        default=None,
        help="Select one Raspberry Pi 5 by the last characters of its serial when using --usb.",
    )
    p_replace.add_argument(
        "--bootloader",
        choices=("auto", "always", "never"),
        default=None,
        help=(
            "Pi 5 bootloader update policy with --usb: auto (default, flash once per board+hash), "
            "always (force re-flash), or never (skip bootloader update)."
        ),
    )
    p_replace.add_argument(
        "--gadget-dir",
        default=None,
        help=f"Override directory of the {disks.RPIBOOT_GADGET} rpiboot boot image.",
    )
    p_replace.add_argument(
        "--rpiboot-timeout",
        type=int,
        default=disks.RPIBOOT_TIMEOUT_S,
        help=f"Timeout in seconds for rpiboot (default: {disks.RPIBOOT_TIMEOUT_S}).",
    )
    p_replace.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_replace.add_argument(
        "--secret-cmd",
        default=None,
        help="Override operator secret-lookup command (default: SILVASONIC_PROVISION_SECRET_CMD).",
    )
    p_replace.add_argument(
        "--keyring",
        default=None,
        help="Slot signing keyring PEM path (default: deploy/image/keyring/slot-keyring.pem).",
    )
    p_replace.add_argument(
        "--cache-dir",
        default=None,
        help="Workstation cache directory for unpacked bundle images and models.",
    )
    p_replace.add_argument(
        "--model-cache",
        default=None,
        help="Optional local directory of pre-downloaded model files or archives.",
    )
    p_replace.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_status = sub.add_parser(
        "status",
        help=(
            "Compare a batch ledger against the fleet server (read-only; exit 0=ok, "
            "3=action needed, 4=server unavailable)."
        ),
    )
    p_status.add_argument("batch", help="Path to the TOML batch file.")
    p_status.add_argument(
        "--follow",
        nargs="?",
        const="",
        metavar="STATION",
        default=None,
        help=(
            "Follow first boots on the fleet server until accepted (pass a station name "
            "for one station, or omit the name to follow all written stations in the batch)."
        ),
    )
    p_status.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output with UTC RFC 3339 timestamps.",
    )

    p_deliver = sub.add_parser(
        "deliver",
        help=(
            "Mark benched prepared stations as delivered at the server and in the ledger "
            "(exit 0=all delivered, 3=not all went)."
        ),
    )
    p_deliver.add_argument("batch", help="Path to the TOML batch file.")
    p_deliver.add_argument(
        "--station",
        default=None,
        help="Deliver only one named station of the batch.",
    )
    p_deliver.add_argument(
        "--unseen",
        action="store_true",
        help=(
            "Allow delivering a named station (--station required) that has never reported "
            "or whose replacement medium has not been seen "
            "(first alarm arms only after its first field report)."
        ),
    )
    p_deliver.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_deliver.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_retire = sub.add_parser(
        "retire",
        help=(
            "Permanently retire one station, revoking its fleet tokens (requires typing its name)."
        ),
    )
    p_retire.add_argument("batch", help="Path to the TOML batch file.")
    p_retire.add_argument(
        "--station",
        required=True,
        help="Name of the single station to permanently retire.",
    )
    p_retire.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_retire.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    p_boards = sub.add_parser(
        "boards",
        help="List Raspberry Pi 5 boards currently in USB boot mode (0a5c:2712).",
    )
    p_boards.add_argument(
        "--sys-usb-root",
        default=None,
        help=argparse.SUPPRESS,
    )
    p_boards.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_write_many = sub.add_parser(
        "write-many",
        help=(
            "Write a series of stations with one confirmation, over USB-C (default) or "
            "card readers (--source readers)."
        ),
    )
    p_write_many.add_argument("batch", help="Path to the TOML batch file.")
    p_write_many.add_argument(
        "--source",
        choices=("usb", "readers"),
        default="usb",
        help="Provisioning transport: usb (default, bootloader + medium via USB-C) or readers.",
    )
    p_write_many.add_argument(
        "--parallel",
        type=int,
        default=series.DEFAULT_PARALLEL,
        help=f"Maximum stations written concurrently (default: {series.DEFAULT_PARALLEL}).",
    )
    p_write_many.add_argument(
        "--count",
        type=int,
        default=None,
        help="Stop after writing this many stations in this run (default: all remaining).",
    )
    p_write_many.add_argument(
        "--labels",
        metavar="CSV",
        default=None,
        help="Refresh this labels CSV file (name, host, group, short_id, written_at) at the end.",
    )
    p_write_many.add_argument(
        "--bootloader",
        choices=("auto", "always", "never"),
        default=None,
        help=("Pi 5 bootloader update policy with --source usb: auto (default), always, or never."),
    )
    follow_grp = p_write_many.add_mutually_exclusive_group()
    follow_grp.add_argument(
        "--follow",
        action="store_true",
        help="Follow the batch's first boots after writing finishes.",
    )
    follow_grp.add_argument(
        "--no-follow",
        action="store_true",
        help="Do not follow first boots after write-many finishes.",
    )
    p_write_many.add_argument(
        "--gadget-dir",
        default=None,
        help=f"Override directory of the {disks.RPIBOOT_GADGET} rpiboot boot image.",
    )
    p_write_many.add_argument(
        "--rpiboot-timeout",
        type=int,
        default=disks.RPIBOOT_TIMEOUT_S,
        help=f"Timeout in seconds for rpiboot (default: {disks.RPIBOOT_TIMEOUT_S}).",
    )
    p_write_many.add_argument(
        "--fleet-admin-url",
        default=None,
        help="Fleet administration listener URL (default: SILVASONIC_FLEET_ADMIN_URL).",
    )
    p_write_many.add_argument(
        "--secret-cmd",
        default=None,
        help="Override operator secret-lookup command (default: SILVASONIC_PROVISION_SECRET_CMD).",
    )
    p_write_many.add_argument(
        "--keyring",
        default=None,
        help="Slot signing keyring PEM path (default: deploy/image/keyring/slot-keyring.pem).",
    )
    p_write_many.add_argument(
        "--cache-dir",
        default=None,
        help="Workstation cache directory for unpacked bundle images and models.",
    )
    p_write_many.add_argument(
        "--model-cache",
        default=None,
        help="Optional local directory of pre-downloaded model files or archives.",
    )
    p_write_many.add_argument(
        "--json",
        action="store_true",
        help="Emit one NDJSON event per line.",
    )

    p_bl = sub.add_parser(
        "bootloader",
        help=(
            "Update Raspberry Pi 5 bootloaders over USB-C for boards without media "
            "(step 1 before write-many --source readers)."
        ),
    )
    p_bl.add_argument(
        "target",
        help="Path to a TOML batch file or a signed .slot.tar bundle file.",
    )
    p_bl.add_argument(
        "--count",
        type=int,
        default=None,
        help="Stop after updating this many boards.",
    )
    p_bl.add_argument(
        "--parallel",
        type=int,
        default=series.DEFAULT_PARALLEL,
        help=f"Maximum boards flashed concurrently (default: {series.DEFAULT_PARALLEL}).",
    )
    p_bl.add_argument(
        "--bootloader",
        choices=("auto", "always"),
        default="auto",
        help="Bootloader update policy: auto (default, skip already current) or always.",
    )
    p_bl.add_argument(
        "--rpiboot-timeout",
        type=int,
        default=bootloader.BOOTLOADER_RPIBOOT_TIMEOUT_S,
        help=(
            f"Timeout in seconds for rpiboot (default: {bootloader.BOOTLOADER_RPIBOOT_TIMEOUT_S})."
        ),
    )
    p_bl.add_argument(
        "--keyring",
        default=None,
        help="Slot signing keyring PEM path (default: deploy/image/keyring/slot-keyring.pem).",
    )
    p_bl.add_argument(
        "--cache-dir",
        default=None,
        help="Workstation cache directory for unpacked bundle images and bootloaders.json.",
    )
    p_bl.add_argument(
        "--json",
        action="store_true",
        help="Emit one NDJSON event per line.",
    )

    p_bl_card = sub.add_parser(
        "bootloader-card",
        help=(
            "Write a reusable Pi 5 FAT32 bootloader recovery card (recovery.bin, "
            "recovery.dat, pieeprom.bin, pieeprom.sig, config.txt)."
        ),
    )
    p_bl_card.add_argument(
        "bundle",
        help="Path to a signed .slot.tar bundle (or a TOML batch file).",
    )
    p_bl_card.add_argument(
        "--device",
        required=True,
        help="Target whole-disk device path for the small FAT32 card (e.g. /dev/sdb).",
    )
    p_bl_card.add_argument(
        "--wipe",
        action="store_true",
        help="Allow overwriting an existing station medium (requires typing disk serial).",
    )
    p_bl_card.add_argument(
        "--keyring",
        default=None,
        help="Slot signing keyring PEM path (default: deploy/image/keyring/slot-keyring.pem).",
    )
    p_bl_card.add_argument(
        "--cache-dir",
        default=None,
        help="Workstation cache directory for unpacked bundle images.",
    )
    p_bl_card.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    p_labels = sub.add_parser(
        "labels",
        help="Export name, host, group, short_id, and written_at CSV of all written stations.",
    )
    p_labels.add_argument("batch", help="Path to the TOML batch file.")
    p_labels.add_argument(
        "--out",
        required=True,
        help="Destination CSV file path.",
    )
    p_labels.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    redactor = SecretRedactor()
    try:
        if args.command == "check":
            return _cmd_check(args, redactor=redactor)
        if args.command == "write":
            return _cmd_write(args, redactor=redactor)
        if args.command == "write-many":
            return _cmd_write_many(args, redactor=redactor)
        if args.command == "bootloader":
            return _cmd_bootloader(args, redactor=redactor)
        if args.command == "bootloader-card":
            return _cmd_bootloader_card(args, redactor=redactor)
        if args.command == "labels":
            return _cmd_labels(args, redactor=redactor)
        if args.command == "enrol":
            return _cmd_enrol(args, redactor=redactor)
        if args.command == "replace":
            return _cmd_replace(args, redactor=redactor)
        if args.command == "status":
            return _cmd_status(args, redactor=redactor)
        if args.command == "deliver":
            return _cmd_deliver(args, redactor=redactor)
        if args.command == "retire":
            return _cmd_retire(args, redactor=redactor)
        if args.command == "boards":
            return _cmd_boards(args, redactor=redactor)
        parser.error(f"unknown command: {args.command}")
    except writer_child.PreWriteInterruptError as exc:
        msg = str(exc).strip() or "cancelled before modifying medium (medium untouched)"
        if "medium untouched" not in msg.lower():
            msg = f"{msg} (medium untouched)"
        print(redactor.redact(msg), file=sys.stderr)
        return 130
    except writer_child.PostWriteInterruptError as exc:
        print(redactor.redact(str(exc)), file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        if args.command in {"check", "status", "deliver", "retire", "boards", "labels"}:
            print("interrupted", file=sys.stderr)
        else:
            print(
                "interrupted while modifying medium (medium may be incomplete; re-run to recover)",
                file=sys.stderr,
            )
        return 130
    except Exception as exc:
        print(f"error: {redactor.redact(str(exc))}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
