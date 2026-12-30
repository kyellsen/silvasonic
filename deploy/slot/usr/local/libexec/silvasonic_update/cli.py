"""Command-line interface for ``silvasonic-update`` (D2, R3, R9).

Subcommands:
- ``status`` — display current update status from ``/run/silvasonic-update/status.json``.
- ``check`` — operator-triggered immediate check (fetches bypassing backoff, then applies/reports).
- ``retry`` — clear failed release record(s) so a failed release may be tried again.
- ``apply [--now]`` — run Apply (``--now`` ignores the update window, and nothing else).
- ``fetch`` — internal systemd unit entrypoint for the unprivileged Fetch half.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import signal
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

from silvasonic_slot.boot import (
    DEFAULT_BOOTSEL_DEVICE,
    DEFAULT_BOOTSEL_MOUNTPOINT,
    DEFAULT_DEVICE_TREE_ROOT,
    Pi5FirmwareBootBackend,
)
from silvasonic_slot.confirm import build_default_confirmation_environment
from silvasonic_slot.switcher import SlotSwitcher, SwitcherConfig

from .apply import (
    ApplyEnvironment,
    ApplyLockBusyError,
    is_apply_lock_held,
    run_apply,
    run_retry,
)
from .config import (
    DEFAULT_STATION_ID_PATH,
    DEFAULT_UPDATE_ENV_PATH,
    MIN_WINDOW_REMAINING_MINUTES,
    evaluate_window,
    load_update_config,
)
from .fetch import FetchEnvironment, run_fetch
from .state import build_status_document, format_utc, read_status_file

_STOP_EVENT = threading.Event()


def _handle_stop_signal(_signum: int, _frame: FrameType | None) -> None:
    """Signal handler setting a cooperative stop flag and never raising (Rule 4)."""
    _STOP_EVENT.set()


def _install_signal_handlers() -> None:
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, _handle_stop_signal)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="silvasonic-update",
        description="Silvasonic autonomous pull-update client (ADR-0044 §6).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_UPDATE_DATA_DIR", "/data")),
        help="Mount point of the data partition (default: /data).",
    )
    parser.add_argument(
        "--spool-dir",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_UPDATE_SPOOL_DIR", "/data/update-spool")),
        help="Unprivileged Fetch spool directory (default: /data/update-spool).",
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_UPDATE_RUN_DIR", "/run/silvasonic-update")),
        help="Runtime directory for status.json (default: /run/silvasonic-update).",
    )
    parser.add_argument(
        "--update-env",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_UPDATE_ENV", str(DEFAULT_UPDATE_ENV_PATH))),
        help="Path to identity/update.env.",
    )
    parser.add_argument(
        "--station-id-file",
        type=Path,
        default=Path(os.environ.get("SILVASONIC_STATION_ID_FILE", str(DEFAULT_STATION_ID_PATH))),
        help="Path to identity/station-id.",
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
        help="Hardware platform identifier (default: rpi5-arm64).",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show current update client status.")
    sub.add_parser("check", help="Run an immediate update check (bypassing backoff).")
    p_fetch = sub.add_parser("fetch", help="Internal: run unprivileged network Fetch half.")
    p_fetch.add_argument(
        "--bypass-backoff",
        action="store_true",
        help="Ignore failure backoff timer for this run.",
    )
    p_apply = sub.add_parser("apply", help="Run privileged no-network Apply half.")
    p_apply.add_argument(
        "--now",
        action="store_true",
        help="Ignore the configured update window (and nothing else).",
    )
    p_retry = sub.add_parser("retry", help="Clear failed release list so it can be retried.")
    p_retry.add_argument(
        "--release",
        default=None,
        help="Optional specific release string to clear (default: clear all).",
    )
    return parser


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
    cfg = SwitcherConfig(
        platform=args.platform,
        data_dir=args.data_dir,
        run_dir=Path(os.environ.get("SILVASONIC_SLOT_RUN_DIR", "/run/silvasonic-slot")),
        keyring_path=args.keyring,
    )
    env = build_default_confirmation_environment(data_dir=args.data_dir)
    return SlotSwitcher(boot_backend=backend, config=cfg, confirm_env=env)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif isinstance(payload, dict):
        for k, v in payload.items():
            print(f"{k}: {v}")
    else:
        print(payload)


_FORCE_CHECK_FILENAME = "force-check"
_APPLY_NOW_FILENAME = "apply-now"


def _default_unit_runner(unit: str) -> int:
    """Start a systemd unit via ``systemctl start``."""
    try:
        proc = subprocess.run(["systemctl", "start", unit], check=False)
    except OSError as exc:
        print(f"failed to start {unit}: {exc}", file=sys.stderr)
        return 1
    return proc.returncode


def _write_flag_file(run_dir: Path, filename: str, *, mode: int) -> Path:
    """Atomically write a marker file in ``run_dir`` with exact ``mode``."""
    run_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(run_dir, 0o755)
    flag_path = run_dir / filename
    tmp_path = run_dir / f".{filename}.tmp.{os.getpid()}"
    fd = os.open(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        mode,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(b"1\n")
            fh.flush()
            os.fchmod(fh.fileno(), mode)
        os.replace(tmp_path, flag_path)
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
    return flag_path


def _has_force_check_flag(run_dir: Path) -> bool:
    """Return ``True`` when a regular non-symlink ``force-check`` marker exists in ``run_dir``."""
    flag_path = run_dir / _FORCE_CHECK_FILENAME
    try:
        st = os.lstat(flag_path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _consume_apply_now_flag(run_dir: Path) -> bool:
    """Remove the ``apply-now`` marker; ``True`` if it was a root-only ``0600`` file (L5).

    The run that reads the marker removes it: a CLI killed before its own clean-up must not
    leave later timer runs activating outside the window.
    """
    flag_path = run_dir / _APPLY_NOW_FILENAME
    try:
        st = os.lstat(flag_path)
        flag_path.unlink()
    except OSError:
        return False
    return (
        stat.S_ISREG(st.st_mode)
        and not stat.S_ISLNK(st.st_mode)
        and st.st_nlink == 1
        and st.st_uid == os.geteuid()
        and (stat.S_IMODE(st.st_mode) & 0o077) == 0
    )


def _read_or_fallback_status(args: argparse.Namespace) -> dict[str, Any]:
    status_path = args.run_dir / "status.json"
    doc = read_status_file(status_path)
    if doc is not None:
        return doc
    cfg = load_update_config(
        update_env_path=args.update_env,
        station_id_path=args.station_id_file,
        platform=args.platform,
    )
    win = evaluate_window(
        cfg.window_raw,
        cfg.timezone_raw,
        dt.datetime.now(dt.UTC),
        min_remaining_minutes=MIN_WINDOW_REMAINING_MINUTES,
    )
    return build_status_document(
        mode=cfg.mode,
        channel=cfg.channel,
        group=cfg.group,
        running_release=None,
        offered_release=None,
        phase="disabled" if cfg.mode == "manual" else "idle",
        reason="mode_manual" if cfg.mode == "manual" else "idle",
        percent=None,
        last_check=None,
        last_success=None,
        next_window=format_utc(win.next_window_utc),
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    euid: int | None = None,
    unit_runner: Callable[[str], int] | None = None,
    fetch_env_factory: Callable[[argparse.Namespace], FetchEnvironment] | None = None,
    apply_env_factory: Callable[[argparse.Namespace], ApplyEnvironment] | None = None,
) -> int:
    """CLI entrypoint for ``silvasonic-update``."""
    _STOP_EVENT.clear()
    _install_signal_handlers()
    parser = _build_parser()
    args = parser.parse_args(argv)
    effective_uid = os.geteuid() if euid is None else euid

    if args.command == "status":
        _emit(_read_or_fallback_status(args), as_json=args.json)
        return 0

    if args.command == "fetch":
        f_env = (
            fetch_env_factory(args)
            if fetch_env_factory is not None
            else FetchEnvironment(
                spool_dir=args.spool_dir,
                models_dir=args.data_dir / "silvasonic" / "models",
                keyring_path=args.keyring,
                update_env_path=args.update_env,
                station_id_path=args.station_id_file,
                platform=args.platform,
            )
        )
        bypass = bool(args.bypass_backoff) or _has_force_check_flag(args.run_dir)
        res = run_fetch(f_env, bypass_backoff=bypass, stop_flag=_STOP_EVENT)
        _emit(
            {
                "phase": res.phase,
                "reason": res.reason,
                "detail": res.detail,
                "offered_release": res.offered_release,
                "bundle_ready": res.bundle_ready,
                "models_ready": res.models_ready,
                "percent": res.percent,
            },
            as_json=args.json,
        )
        return 0

    if args.command == "check":
        if effective_uid != 0:
            print(
                "silvasonic-update check must be run as root (try: sudo silvasonic-update check)",
                file=sys.stderr,
            )
            return 1
        runner = unit_runner or _default_unit_runner
        flag_path: Path | None = None
        try:
            flag_path = _write_flag_file(args.run_dir, _FORCE_CHECK_FILENAME, mode=0o644)
            # C7: Apply's Wants= pulls Fetch once with force-check present.
            rc_apply = runner("silvasonic-update-apply.service")
        finally:
            if flag_path is not None:
                with contextlib.suppress(OSError):
                    flag_path.unlink(missing_ok=True)
        _emit(_read_or_fallback_status(args), as_json=args.json)
        return rc_apply

    if args.command == "apply":
        if effective_uid != 0:
            print(
                "silvasonic-update apply must be run as root (try: sudo silvasonic-update apply)",
                file=sys.stderr,
            )
            return 1
        if args.now:
            # L5: probe the Apply lock before starting the unit; never run Apply in-process.
            lock_path = args.run_dir / "apply.lock"
            if is_apply_lock_held(lock_path):
                print(
                    "silvasonic-update apply --now: another update apply run is in progress; "
                    "try again once it finishes",
                    file=sys.stderr,
                )
                return 1
            runner = unit_runner or _default_unit_runner
            now_flag: Path | None = None
            try:
                now_flag = _write_flag_file(args.run_dir, _APPLY_NOW_FILENAME, mode=0o600)
                rc_now = runner("silvasonic-update-apply.service")
            finally:
                if now_flag is not None:
                    with contextlib.suppress(OSError):
                        now_flag.unlink(missing_ok=True)
            _emit(_read_or_fallback_status(args), as_json=args.json)
            return rc_now
        a_env = (
            apply_env_factory(args)
            if apply_env_factory is not None
            else ApplyEnvironment(
                switcher=_build_default_switcher(args),
                data_dir=args.data_dir,
                spool_dir=args.spool_dir,
                run_dir=args.run_dir,
                update_env_path=args.update_env,
                station_id_path=args.station_id_file,
                keyring_path=args.keyring,
                platform=args.platform,
            )
        )
        doc = run_apply(a_env, now_override=_consume_apply_now_flag(args.run_dir))
        _emit(doc, as_json=args.json)
        return 0

    if args.command == "retry":
        if effective_uid != 0:
            print(
                "silvasonic-update retry must be run as root (try: sudo silvasonic-update retry)",
                file=sys.stderr,
            )
            return 1
        a_env = (
            apply_env_factory(args)
            if apply_env_factory is not None
            else ApplyEnvironment(
                switcher=_build_default_switcher(args),
                data_dir=args.data_dir,
                spool_dir=args.spool_dir,
                run_dir=args.run_dir,
                update_env_path=args.update_env,
                station_id_path=args.station_id_file,
                keyring_path=args.keyring,
                platform=args.platform,
            )
        )
        try:
            out = run_retry(a_env, release=args.release)
        except ApplyLockBusyError as exc:
            print(
                f"silvasonic-update retry: another update apply run is in progress ({exc}); "
                "try again once it finishes",
                file=sys.stderr,
            )
            return 1
        _emit(out, as_json=args.json)
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2
