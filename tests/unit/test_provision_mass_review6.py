"""Red-first unit tests for review_1 at ``44c2fd45b`` (Findings 1-5).

Covers:
- Finding 1 (high): Single-command ``write --usb``, ``replace --usb``, and ``enrol --usb``
  (via ``bootloader.ensure_board_bootloader`` and ``disks.boot_rpiboot_usb_disk_mode``) must
  still be able to prompt for the ``sudo`` password on a real controlling pseudo-terminal
  without stopping on ``SIGTTOU``, while keeping ``rpiboot`` shielded in ``process_group=0``.
- Finding 2 (medium): After 1st or 2nd Ctrl-C in ``flash_bootloaders_many`` (``bootloader``),
  the wait loop must remain bounded by deadline, ``stop_check``, ``max_polls``, and its own
  interrupt wait budget (R12).
- Finding 3 (low): Reaching the series time limit (``max_wait_s``) during a running bootloader
  flash in ``bootloader`` or ``write-many --source usb`` must wait for the running ``rpiboot``
  flash to finish and record in ``bootloaders.json`` rather than leaving ``rpiboot`` alive.
- Finding 4 (low): ``follow_batch_first_boots`` (and ``provision.py status --follow``) must
  not return ``outcome == "accepted"`` or exit 0 when one station has a pending token
  (``no_fleet``) and was not followed.
- Finding 5 (low): A disk whose beginning is all zeros but whose last sector still carries a
  backup GPT header (``EFI PART``) must be refused by D3 blank eligibility.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pty
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_ROOT = REPO_ROOT / "deploy" / "provision"
LAYOUT_ROOT = REPO_ROOT / "deploy" / "layout"
for _p in (PROVISION_ROOT, LAYOUT_ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_disk as _disk_for_reader,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_sparse,
    _setup_batch,
)
from tests.unit.test_provision_mass_review5 import (  # noqa: E402
    _make_fake_rpiboot_sudo,
    _proc_is_alive,
)
from tests.unit.test_provision_mass_usb import (  # noqa: E402
    _make_usb_board,
    _setup_usb_series_env,
)


def _make_tty_sudo_standin(bin_dir: Path, *, stamp_file: Path) -> Path:
    """Create a stand-in ``sudo`` that prompts on ``/dev/tty`` with echo off if no stamp exists."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    sudo_bin = bin_dir / "sudo"
    sudo_bin.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, json, os, pathlib, sys, termios\n"
        f"stamp = pathlib.Path({str(stamp_file)!r})\n"
        "args = sys.argv[1:]\n"
        "non_interactive = '-n' in args\n"
        "if not stamp.exists():\n"
        "    if non_interactive:\n"
        "        sys.stderr.write('sudo: a password is required\\n')\n"
        "        raise SystemExit(1)\n"
        "    # Real sudo opens /dev/tty and calls tcsetattr() to disable echo — in a\n"
        "    # background process group the kernel stops the process with SIGTTOU!\n"
        "    fd = os.open('/dev/tty', os.O_RDWR)\n"
        "    old = termios.tcgetattr(fd)\n"
        "    try:\n"
        "        new = list(old)\n"
        "        new[3] = new[3] & ~termios.ECHO\n"
        "        termios.tcsetattr(fd, termios.TCSADRAIN, new)\n"
        "        os.write(fd, b'[sudo] password for operator: ')\n"
        "        buf = bytearray()\n"
        "        while True:\n"
        "            ch = os.read(fd, 1)\n"
        "            if not ch or ch in (b'\\n', b'\\r'):\n"
        "                break\n"
        "            buf.extend(ch)\n"
        "        os.write(fd, b'\\n')\n"
        "    finally:\n"
        "        termios.tcsetattr(fd, termios.TCSADRAIN, old)\n"
        "        os.close(fd)\n"
        "    if bytes(buf) != b'test-sudo-pw':\n"
        "        sys.stderr.write('Sorry, try again.\\n')\n"
        "        raise SystemExit(1)\n"
        "    stamp.write_text('ok', encoding='utf-8')\n"
        "if '-v' in args and not any('rpiboot' in a for a in args):\n"
        "    raise SystemExit(0)\n"
        "if any('rpiboot' in a for a in args):\n"
        "    serial = ''\n"
        "    flash_dir = None\n"
        "    meta_dir = None\n"
        "    for idx, tok in enumerate(args):\n"
        "        if tok == '-i' and idx + 1 < len(args):\n"
        "            serial = args[idx + 1]\n"
        "        elif tok == '-d' and idx + 1 < len(args):\n"
        "            flash_dir = pathlib.Path(args[idx + 1])\n"
        "        elif tok == '-j' and idx + 1 < len(args):\n"
        "            meta_dir = pathlib.Path(args[idx + 1])\n"
        "    if meta_dir is not None and flash_dir is not None:\n"
        "        meta_dir.mkdir(parents=True, exist_ok=True)\n"
        "        ee = (flash_dir / 'pieeprom.bin').read_bytes()\n"
        "        sha = hashlib.sha256(ee).hexdigest()\n"
        "        (meta_dir / f'{serial}.json').write_text(\n"
        "            json.dumps({'EEPROM_UPDATE': 'SUCCESS', 'EEPROM_HASH': sha}),\n"
        "            encoding='utf-8',\n"
        "        )\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    os.chmod(sudo_bin, 0o700)
    return sudo_bin


def _run_on_pty(
    code: str,
    *,
    env: dict[str, str],
    password: bytes = b"test-sudo-pw\n",
    timeout_s: float = 20.0,
) -> tuple[int, str, bool]:
    """Run *code* in a new session attached to a PTY, answering a sudo password prompt."""
    master_fd, slave_fd = pty.openpty()
    output_chunks: list[bytes] = []
    prompted = False
    answered = False

    def _setup_ctty() -> None:
        os.setsid()
        import fcntl
        import termios

        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        preexec_fn=_setup_ctty,
        close_fds=True,
    )
    os.close(slave_fd)
    try:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.1)
            if rlist:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output_chunks.append(chunk)
                joined = b"".join(output_chunks)
                if not answered and b"password for operator:" in joined:
                    prompted = True
                    answered = True
                    os.write(master_fd, password)
            if proc.poll() is not None:
                # Drain any remaining PTY bytes.
                while True:
                    r2, _, _ = select.select([master_fd], [], [], 0.05)
                    if not r2:
                        break
                    try:
                        more = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not more:
                        break
                    output_chunks.append(more)
                break
        # The PTY closes a moment before the process can be reaped: EIO is no hang.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
            return -9, b"".join(output_chunks).decode("utf-8", errors="replace"), prompted
        return proc.returncode, b"".join(output_chunks).decode("utf-8", errors="replace"), prompted
    finally:
        os.close(master_fd)


class TestMassReview6Findings:
    """Red-first reproduction suite for Findings 1-5 from review_1 at 44c2fd45b."""

    @pytest.mark.parametrize("has_timestamp", [False, True])
    @pytest.mark.parametrize("caller", ["bootloader_flash", "usb_disk_mode"])
    def test_r6_f1_single_usb_commands_can_prompt_for_sudo_password_on_pty(
        self, tmp_path: Path, has_timestamp: bool, caller: str
    ) -> None:
        """Finding 1 (high): single write/replace/enrol --usb must prompt sudo on a PTY."""
        with pytest.MonkeyPatch.context() as mp:
            built, cache_dir, _mc, _bf, _helper, gadget = _setup_usb_series_env(
                tmp_path, mp, station_names=("Pty Board",)
            )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000f1000001"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="4")

        fake_bin = tmp_path / "fakebin"
        stamp = tmp_path / "sudo.stamp"
        if has_timestamp:
            stamp.write_text("ok", encoding="utf-8")
        _make_tty_sudo_standin(fake_bin, stamp_file=stamp)
        rpiboot_stub = fake_bin / "rpiboot"
        rpiboot_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(rpiboot_stub, 0o700)

        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "PYTHONPATH": f"{PROVISION_ROOT}:{LAYOUT_ROOT}",
        }

        if caller == "bootloader_flash":
            code = (
                "from pathlib import Path\n"
                "from _provision import bootloader, bundle_cache\n"
                f"v = bundle_cache.prepare_verified_bundle_images("
                f"Path({str(built.bundle_path)!r}), "
                f"expected_sha256={built.bundle_sha256!r}, "
                f"keyring_path=Path({str(built.keyring_path)!r}), "
                f"cache_dir=Path({str(cache_dir)!r}))\n"
                f"boards = bootloader.list_rpiboot_boards(sys_usb_root=Path({str(usb_root)!r}))\n"
                "b, out = bootloader.ensure_board_bootloader(\n"
                "    boards[0],\n"
                "    root_img=v.root_img_path,\n"
                "    mode='auto',\n"
                f"    rpiboot_bin={str(rpiboot_stub)!r},\n"
                f"    cache_path=Path({str(cache_dir / 'bootloaders.json')!r}),\n"
                f"    sys_usb_root=Path({str(usb_root)!r}),\n"
                "    rpiboot_timeout_s=3,\n"
                "    wait_for_replug=False,\n"
                ")\n"
                "print('FLASH_OK', out.status, flush=True)\n"
            )
        else:
            code = (
                "from pathlib import Path\n"
                "from _provision import disks\n"
                f"disks.boot_rpiboot_usb_disk_mode({str(rpiboot_stub)!r}, "
                f"Path({str(gadget)!r}), serial={serial!r}, timeout_s=3)\n"
                "print('DISK_MODE_OK', flush=True)\n"
            )

        rc, out_text, prompted = _run_on_pty(code, env=env, timeout_s=15.0)
        assert rc == 0, f"{caller} (has_timestamp={has_timestamp}) failed (rc={rc}): {out_text!r}"
        if not has_timestamp:
            assert prompted, f"expected sudo password prompt on PTY; output={out_text!r}"
            assert stamp.exists()
        if caller == "bootloader_flash":
            assert "FLASH_OK written" in out_text
            bl_cache = cache_dir / "bootloaders.json"
            assert bl_cache.is_file()
            assert serial in json.loads(bl_cache.read_text(encoding="utf-8")).get("boards", {})
        else:
            assert "DISK_MODE_OK" in out_text

    @pytest.mark.parametrize("sigint_count", [1, 2])
    def test_r6_f2_bootloader_ctrl_c_wait_is_bounded_by_clock_stop_flag_and_max_polls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sigint_count: int
    ) -> None:
        """Finding 2 (medium): bootloader Ctrl-C wait respects deadline, stop_check, max_polls."""
        from _provision import poll, series

        built, cache_dir, _mc, batch_file, _helper, _gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Hung Flash",)
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="10000000f2000001", devnum="4")

        # Sub-case A: injected clock deadline + stop_check end the Ctrl-C wait promptly.
        worker_entered = threading.Event()
        release_worker = threading.Event()
        sig_counts = [0]
        stop_flag = [False]
        now = {"t": 0.0}
        polls = {"n": 0}
        real_start = time.monotonic()

        def _hung_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            worker_entered.set()
            release_worker.wait(timeout=30.0)
            return subprocess.CompletedProcess(cmd, 1, b"", b"stopped")

        def _sleep_deadline(_dt: float) -> None:
            if not worker_entered.is_set():
                if (time.monotonic() - real_start) > 15.0:
                    raise AssertionError("worker did not enter rpiboot within 15 s")
                worker_entered.wait(timeout=0.05)
                return
            sig_counts[0] = sigint_count
            polls["n"] += 1
            now["t"] += 10.0
            if polls["n"] >= 3:
                stop_flag[0] = True
            if polls["n"] > 200:
                raise AssertionError(
                    f"Ctrl-C wait ignored deadline & stop_check ({polls['n']} polls, t={now['t']}s)"
                )
            time.sleep(0.002)

        try:
            res = series.flash_bootloaders_many(
                batch_file,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                sys_usb_root=usb_root,
                rpiboot_runner=_hung_rpiboot,
                sudo_session=series.SudoSession(
                    enabled=False, validate_fn=lambda: True, refresh_fn=lambda: True
                ),
                output_stream=io.StringIO(),
                is_tty=False,
                poll_interval_s=0.1,
                monotonic=lambda: now["t"],
                sleep_fn=_sleep_deadline,
                install_sigint_handler=False,
                interrupt_counter=sig_counts,
                stop_check=lambda: stop_flag[0],
                max_wait_s=50.0,
                max_polls=2000,
            )
            assert worker_entered.is_set()
            assert res.interrupted is True
            assert polls["n"] < 20, f"expected prompt exit, took {polls['n']} polls"
        finally:
            release_worker.set()

        # Sub-case B: max_polls cap also fires during Ctrl-C wait!
        worker_entered2 = threading.Event()
        release_worker2 = threading.Event()
        sig_counts2 = [0]
        now2 = {"t": 0.0}
        real_start2 = time.monotonic()

        def _hung_rpiboot2(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            worker_entered2.set()
            release_worker2.wait(timeout=30.0)
            return subprocess.CompletedProcess(cmd, 1, b"", b"stopped")

        def _sleep_cap(_dt: float) -> None:
            if not worker_entered2.is_set():
                if (time.monotonic() - real_start2) > 15.0:
                    raise AssertionError("worker did not enter rpiboot within 15 s")
                worker_entered2.wait(timeout=0.05)
                return
            sig_counts2[0] = sigint_count
            now2["t"] += 0.1
            time.sleep(0.002)

        try:
            with pytest.raises(poll.PollCapExceededError):
                series.flash_bootloaders_many(
                    batch_file,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    sys_usb_root=usb_root,
                    rpiboot_runner=_hung_rpiboot2,
                    sudo_session=series.SudoSession(
                        enabled=False, validate_fn=lambda: True, refresh_fn=lambda: True
                    ),
                    output_stream=io.StringIO(),
                    is_tty=False,
                    poll_interval_s=0.1,
                    monotonic=lambda: now2["t"],
                    sleep_fn=_sleep_cap,
                    install_sigint_handler=False,
                    interrupt_counter=sig_counts2,
                    max_wait_s=10_000.0,
                    max_polls=15,
                )
        finally:
            release_worker2.set()

    @pytest.mark.parametrize("cmd", ["bootloader", "write-many"])
    def test_r6_f3_time_limit_waits_for_running_flash_and_records_it(
        self, tmp_path: Path, cmd: str
    ) -> None:
        """Finding 3 (low): reaching max_wait_s waits for a running flash and records it."""
        with pytest.MonkeyPatch.context() as mp:
            built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
                tmp_path, mp, station_names=("Deadline Flash",)
            )
        usb_root = tmp_path / "sys_usb"
        serial1 = "10000000f3aa0001"
        _make_usb_board(usb_root, "1-2.1", serial=serial1, devnum="4")

        fake_bin = tmp_path / "fakebin"
        pid_file = tmp_path / "rpiboot.pid"
        # Stand-in rpiboot runs 2.5 s; max_wait_s is 1.0 s (expires mid-flash!).
        _make_fake_rpiboot_sudo(fake_bin, pid_file=pid_file, sleep_s=2.5)
        rpiboot_stub = fake_bin / "rpiboot"
        rpiboot_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(rpiboot_stub, 0o700)

        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "PYTHONPATH": f"{PROVISION_ROOT}:{LAYOUT_ROOT}",
        }

        if cmd == "bootloader":
            code = (
                "from pathlib import Path\n"
                "from _provision import series\n"
                f"res = series.flash_bootloaders_many(Path({str(batch_file)!r}), "
                f"keyring_path=Path({str(built.keyring_path)!r}), "
                f"cache_dir=Path({str(cache_dir)!r}), "
                f"sys_usb_root=Path({str(usb_root)!r}), "
                "parallel=1, rpiboot_timeout_s=30, max_wait_s=1.0)\n"
                "raise SystemExit(res.exit_code)\n"
            )
        else:
            code = (
                "from pathlib import Path\n"
                "from _provision import series\n"
                f"res = series.write_many(Path({str(batch_file)!r}), source='usb', parallel=1, "
                f"keyring_path=Path({str(built.keyring_path)!r}), "
                f"cache_dir=Path({str(cache_dir)!r}), "
                f"model_cache=Path({str(model_cache)!r}), "
                f"secret_command=[{str(helper)!r}], "
                "facts_reader=lambda: [], confirm_fn=lambda _p: 'y', "
                f"sys_usb_root=Path({str(usb_root)!r}), "
                f"gadget_dir=Path({str(gadget)!r}), "
                "rpiboot_timeout_s=30, max_wait_s=1.0)\n"
                "raise SystemExit(res.exit_code)\n"
            )

        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        child_pid: int | None = None
        try:
            wait_end = time.monotonic() + 25.0
            while not pid_file.exists() and time.monotonic() < wait_end and proc.poll() is None:
                time.sleep(0.05)
            assert pid_file.exists(), (
                f"rpiboot stand-in did not start (rc={proc.poll()}): "
                f"{proc.stdout.read() if proc.stdout else ''}"
            )
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            rc = proc.wait(timeout=25.0)
            out_text = proc.stdout.read() if proc.stdout is not None else ""
            alive = _proc_is_alive(child_pid)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            if child_pid is not None and _proc_is_alive(child_pid):
                os.kill(child_pid, signal.SIGKILL)

        assert not alive, f"rpiboot process {child_pid} left alive after time limit in {cmd}!"
        bl_cache = cache_dir / "bootloaders.json"
        assert bl_cache.is_file(), (
            f"finished flash not recorded in bootloaders.json at deadline ({cmd}); out={out_text!r}"
        )
        assert serial1 in json.loads(bl_cache.read_text(encoding="utf-8")).get("boards", {})
        if cmd == "write-many":
            assert rc == 3, f"expected exit 3 on write-many deadline, got {rc}; out={out_text!r}"

    def test_r6_f4_batch_follow_with_pending_station_is_not_accepted_and_exits_nonzero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 4 (low): batch follow with a pending station must not report accepted/exit 0."""
        import provision as provision_cli
        from _provision import ledger, lifecycle

        built, _cache, _mc, batch_file, _helper = _setup_batch(
            tmp_path, station_names=("Pine One", "Oak Two")
        )
        text = batch_file.read_text(encoding="utf-8")
        batch_file.write_text(
            text.replace(
                'group = "forest-a"',
                'fleet_url = "https://fleet.example.invalid"\ngroup = "forest-a"',
            ),
            encoding="utf-8",
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        sid_pine = ledger.generate_uuid7()
        sid_oak = ledger.generate_uuid7()
        for sid, name, host, tok_status in (
            (sid_pine, "Pine One", "silvasonic-pine-one", "minted"),
            (sid_oak, "Oak Two", "silvasonic-oak-two", "pending"),
        ):
            ledger.record_write_started(
                lp,
                batch_id="series-2027",
                station_id=sid,
                name=name,
                host=host,
                bundle_release=built.release,
                bundle_sha256=built.bundle_sha256,
                token_status=tok_status,
            )
            ledger.record_write_completed(
                lp,
                batch_id="series-2027",
                station_id=sid,
                name=name,
                host=host,
                bundle_release=built.release,
                bundle_sha256=built.bundle_sha256,
                medium=ledger.MediumRecord(
                    model="Reader",
                    serial=f"SER-{host}",
                    size_bytes=64 * 1000**3,
                    gpt_guid="11111111-1111-4111-8111-111111111111",
                ),
                way="reader",
                token_status=tok_status,
            )

        def _fleet_transport(
            method: str, url: str, headers: Any, body: Any, timeout: float
        ) -> tuple[int, dict[str, str], bytes]:
            payload = {
                "items": [
                    {
                        "id": sid_pine,
                        "name": "Pine One",
                        "lifecycle": "prepared",
                        "last_report_at": "2099-01-01T00:00:00Z",
                        "report": {
                            "station": {
                                "software": {
                                    "version": built.release,
                                    "slot": {"booted": "b", "accepted": True},
                                }
                            }
                        },
                    }
                ]
            }
            return (
                200,
                {"content-type": "application/json"},
                json.dumps(payload).encode("utf-8"),
            )

        bres = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_fleet_transport,
            progress_fn=lambda _line: None,
            timeout_s=60.0,
            poll_interval_s=0.0,
            install_sigint_handler=False,
        )
        assert bres.outcome != "accepted", (
            f"batch follow returned 'accepted' despite unfollowed station: "
            f"{[(s.station_name, s.outcome) for s in bres.stations]}"
        )
        assert [(s.station_name, s.outcome) for s in bres.stations] == [
            ("Pine One", "accepted"),
            ("Oak Two", "no_fleet"),
        ]

        # CLI `provision.py status <batch> --follow` must return a non-zero exit code!
        real_follow = lifecycle.follow_batch_first_boots

        def _wrapped_follow(
            bp: Path,
            *,
            fleet_admin_url: str | None = None,
            progress_fn: Any = None,
            redactor: Any = None,
        ) -> Any:
            return real_follow(
                bp,
                fleet_admin_url=fleet_admin_url,
                fleet_transport=_fleet_transport,
                progress_fn=progress_fn,
                redactor=redactor,
                timeout_s=60.0,
                poll_interval_s=0.0,
                install_sigint_handler=False,
            )

        monkeypatch.setattr(lifecycle, "follow_batch_first_boots", _wrapped_follow)
        rc = provision_cli.main(
            [
                "status",
                str(batch_file),
                "--follow",
                "--fleet-admin-url",
                "https://fleet-admin.example.invalid",
            ]
        )
        assert rc != 0, f"expected non-zero exit code for partial batch follow, got {rc}"

    def test_r6_f5_backup_gpt_header_in_last_sector_is_rejected_under_d3(
        self, tmp_path: Path
    ) -> None:
        """Finding 5 (low): leftover backup GPT header in last sector must fail D3 eligibility."""
        from _provision import disks

        img = _make_sparse(tmp_path / "backup_gpt_only.raw")
        # Beginning of disk (sector 0, LBA 1, ext4 superblock, BOOTSEL) stays all zeros;
        # only the last sector carries a backup GPT header signature ("EFI PART").
        size_bytes = img.stat().st_size
        with img.open("r+b") as fh:
            fh.seek(size_bytes - 512)
            fh.write(b"EFI PART" + b"\x00" * 504)

        disk = _disk_for_reader(img, name="sdb", serial="BGPT-1", by_path="pci-bgpt-lun0")
        station_probe = disks.ExistingStationProbe(has_six_labels=False)
        blank_probe = disks.probe_blank_or_factory_formatted(img, disk, station_probe)

        assert blank_probe.status == "not_blank"
        assert "gpt" in blank_probe.reason.lower()
        assert (
            disks.check_series_medium_eligibility(disk, blank_probe, source="readers") is not None
        )
        assert disks.check_series_medium_eligibility(disk, blank_probe, source="usb") is not None
