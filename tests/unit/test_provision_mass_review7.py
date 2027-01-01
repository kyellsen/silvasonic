"""Red-first unit tests for review_2 at ``a984c2308`` (Findings 1-3).

Covers:
- Finding 1 (medium): ``write --usb`` must never silently write a station the operator did
  not confirm when a parallel process claims the peeked station while waiting; it must
  reserve the confirmed station or ask again naming the new station before writing.
- Finding 2 (low): No new bootloader flash may start after the 1st or 2nd Ctrl-C in
  ``bootloader`` or ``write-many --source usb`` when Ctrl-C arrives while building/signing
  the EEPROM image before ``rpiboot`` starts.
- Finding 3 (low): Single-command ``write --usb`` (and ``replace --usb`` / ``enrol --usb``)
  must re-run foreground ``sudo -v`` before each ``rpiboot`` call so a lapsed sudo timestamp
  during flash/replug prompts cleanly on ``/dev/tty`` instead of failing with ``sudo -n``;
  and when ``sudoers`` has ``timestamp_timeout=0``, the error names ``timestamp_timeout=0``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pty
import select
import shutil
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

from tests.unit.test_provision_mass_readers import _make_sparse  # noqa: E402
from tests.unit.test_provision_mass_usb import (  # noqa: E402
    _disk_for_usb_port,
    _make_usb_board,
    _setup_usb_series_env,
)


def _run_on_pty_multi(
    code: str,
    *,
    env: dict[str, str],
    password: bytes = b"test-sudo-pw\n",
    timeout_s: float = 20.0,
) -> tuple[int, str, int]:
    """Run *code* on a PTY, answering every sudo password prompt and counting them."""
    master_fd, slave_fd = pty.openpty()
    output_chunks: list[bytes] = []
    prompt_count = 0
    cursor = 0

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
                needle = b"password for operator:"
                idx = joined.find(needle, cursor)
                while idx != -1:
                    prompt_count += 1
                    cursor = idx + len(needle)
                    os.write(master_fd, password)
                    idx = joined.find(needle, cursor)
            if proc.poll() is not None:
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
            return -9, b"".join(output_chunks).decode("utf-8", errors="replace"), prompt_count
        return (
            proc.returncode,
            b"".join(output_chunks).decode("utf-8", errors="replace"),
            prompt_count,
        )
    finally:
        os.close(master_fd)


class TestMassReview7Findings:
    """Red-first reproduction suite for Findings 1-3 from review_2 at a984c2308."""

    @pytest.mark.parametrize("neighbour_takes", [False, True])
    def test_r7_f1_write_usb_never_writes_unconfirmed_station(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, neighbour_takes: bool
    ) -> None:
        """Finding 1 (medium): if a neighbour claims the peeked station, ask again or stop."""
        from _provision import ledger, writer, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Alpha Box", "Beta Box")
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="10000000a1000001", devnum="4")
        sd_path = _make_sparse(tmp_path / "sd.raw")
        d_usb = _disk_for_usb_port(sd_path, name="sdb", serial="F1-USB-1", usb_port="1-2.1")

        active_disks: list[Any] = []
        prompts: list[str] = []
        other = subprocess.Popen(["sleep", "60"]) if neighbour_takes else None
        try:

            def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
                active_disks[:] = [d_usb]
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            def _facts() -> list[Any]:
                return list(active_disks)

            def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                return writer_child.execute_write_plan(
                    plan,
                    facts_reader=_facts,
                    progress_fn=kw.get("progress_fn"),
                    _allow_sparse_file_for_tests=True,
                )

            def _confirm(prompt: str) -> str:
                prompts.append(prompt)
                if len(prompts) == 1 and neighbour_takes and other is not None:
                    # A parallel `write --usb` claims Alpha Box while the prompt stands!
                    lp = ledger.ledger_path_for_batch(batch_file)
                    code = (
                        f"import os, sys; sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
                        "from pathlib import Path\n"
                        "from _provision import ledger\n"
                        f"os.getpid = lambda: {other.pid}\n"
                        f"ledger.reserve_station_for_write(Path({str(lp)!r}), "
                        "batch_id='usb-batch', "
                        "candidates=[('Alpha Box', 'silvasonic-alpha-box'), "
                        "('Beta Box', 'silvasonic-beta-box')])\n"
                    )
                    subprocess.run([sys.executable, "-c", code], check=True)
                return "y"

            res = writer.write_station(
                batch_file,
                rpiboot=True,
                bootloader_mode="never",
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=_facts,
                confirm_fn=_confirm,
                child_runner=_child,
                rpiboot_runner=_rpiboot,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )

            assert prompts, "expected at least one confirmation prompt"
            assert "Alpha Box" in prompts[0]
            if not neighbour_takes:
                assert len(prompts) == 1
                assert res.station_name == "Alpha Box"
            else:
                # Must NEVER silently write Beta Box under a single prompt that named Alpha Box!
                assert res.station_name in prompts[-1], (
                    f"wrote {res.station_name!r} without confirming it; prompts={prompts!r}"
                )
                assert len(prompts) == 2
                assert res.station_name == "Beta Box"
        finally:
            if other is not None:
                other.kill()
                other.wait(timeout=5.0)

    @pytest.mark.parametrize("cmd", ["bootloader", "write-many"])
    @pytest.mark.parametrize("sigint_count", [0, 1, 2])
    def test_r7_f2_no_bootloader_flash_starts_after_ctrl_c(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        cmd: str,
        sigint_count: int,
    ) -> None:
        """Finding 2 (low): Ctrl-C during EEPROM staging prevents rpiboot from starting."""
        from _provision import bootloader, secrets, series

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("No Flash After Interrupt",)
        )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000f2c00001"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="4")

        sig_counts = [0]
        rpiboot_calls = {"n": 0}
        py_calls = {"n": 0}
        real_python_runner = secrets.run_clean_subprocess
        # In `bootloader`, build_bootloader_staging_dir runs once at startup before the loop
        # (2 python_runner calls: embed + read-back) and again inside the worker thread; trigger
        # Ctrl-C inside the worker's staging build so the board was already taken!
        trigger_call = 3 if cmd == "bootloader" else 1

        def _python_runner_triggers_sigint(
            argv: list[str], **kw: Any
        ) -> subprocess.CompletedProcess[bytes]:
            proc = real_python_runner(argv, **kw)
            py_calls["n"] += 1
            if sigint_count > 0 and py_calls["n"] >= trigger_call:
                # Simulate operator pressing Ctrl-C (once or twice) while the worker builds the
                # EEPROM image, right BEFORE rpiboot is invoked!
                sig_counts[0] = sigint_count
            return proc

        def _rpiboot_spy(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            rpiboot_calls["n"] += 1
            if "-j" in argv:
                # Control path (sigint_count == 0): write valid metadata so flash succeeds cleanly.
                j_idx = argv.index("-j")
                d_idx = argv.index("-d")
                meta_dir = Path(argv[j_idx + 1])
                flash_dir = Path(argv[d_idx + 1])
                import hashlib

                sha = hashlib.sha256((flash_dir / "pieeprom.bin").read_bytes()).hexdigest()
                meta_dir.mkdir(parents=True, exist_ok=True)
                (meta_dir / f"{serial}.json").write_text(
                    json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                    encoding="utf-8",
                )
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        # Pre-seed an older cache entry to prove Ctrl-C before flash does NOT invalidate it!
        bl_cache = bootloader.default_bootloader_cache_path(cache_dir)
        bootloader.record_board_bootloader(
            bl_cache, serial=serial, sha256="a" * 64, date="2025-05-01"
        )

        now = {"t": 0.0}
        if cmd == "bootloader":
            res_bl = series.flash_bootloaders_many(
                batch_file,
                count=1,
                parallel=1,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                sys_usb_root=usb_root,
                rpiboot_runner=_rpiboot_spy,
                python_runner=_python_runner_triggers_sigint,
                sudo_session=series.SudoSession(
                    enabled=False, validate_fn=lambda: True, refresh_fn=lambda: True
                ),
                output_stream=io.StringIO(),
                is_tty=False,
                poll_interval_s=0.0,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.005),
                    now.__setitem__("t", now["t"] + 0.1),
                )[0],
                install_sigint_handler=False,
                interrupt_counter=sig_counts,
                max_polls=2000,
            )
            exit_code = res_bl.exit_code
        else:
            # For write-many control (sigint_count == 0), stop right after bootloader flash once
            # rpiboot was called once so the control finishes immediately without replug/write.
            stop_after_control = threading.Event()

            def _rpiboot_wm(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
                out_p = _rpiboot_spy(argv, **kw)
                if sigint_count == 0:
                    stop_after_control.set()
                return out_p

            res_wm = series.write_many(
                batch_file,
                source="usb",
                parallel=1,
                bootloader_mode="auto",
                follow=False,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                confirm_fn=lambda _p: "y",
                rpiboot_runner=_rpiboot_wm,
                python_runner=_python_runner_triggers_sigint,
                sudo_session=series.SudoSession(
                    enabled=False, validate_fn=lambda: True, refresh_fn=lambda: True
                ),
                sys_usb_root=usb_root,
                replug_timeout_s=1.0,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=io.StringIO(),
                is_tty=False,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.005),
                    now.__setitem__("t", now["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                interrupt_counter=sig_counts,
                stop_check=stop_after_control.is_set,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
            exit_code = res_wm.exit_code

        if sigint_count == 0:
            assert rpiboot_calls["n"] >= 1, "control run without Ctrl-C should flash bootloader"
        else:
            assert rpiboot_calls["n"] == 0, (
                f"rpiboot started {rpiboot_calls['n']} time(s) after sigint_count={sigint_count} "
                f"in {cmd}"
            )
            assert exit_code == 130
            # Existing cache record must remain intact (not invalidated before flash!).
            cached = json.loads(bl_cache.read_text(encoding="utf-8")).get("boards", {})
            assert cached.get(serial, {}).get("sha256") == "a" * 64

    def test_r7_f3_write_usb_reprompts_when_sudo_stamp_lapses_and_names_timeout_zero(
        self, tmp_path: Path
    ) -> None:
        """Finding 3 (low): lapsed sudo stamp between flash and disk mode re-prompts cleanly."""
        from _provision import bootloader, disks

        with pytest.MonkeyPatch.context() as mp:
            built, cache_dir, _model_cache, _batch_file, _helper, gadget = _setup_usb_series_env(
                tmp_path, mp, station_names=("Lapsed Sudo",)
            )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000f3000001"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="4")

        # Sub-case A: stamp expires right after bootloader flash (during replug) before
        # boot_rpiboot_usb_disk_mode runs! Stand-in sudo prompts on /dev/tty on `sudo -v`,
        # writes the stamp, then deletes the stamp right after the `-j` bootloader flash
        # completes (and simulates replug with a new devnum) so the next `rpiboot` MUST
        # ask for sudo again in the foreground!
        fake_bin = tmp_path / "fakebin_lapse"
        fake_bin.mkdir()
        stamp = tmp_path / "sudo_lapse.stamp"
        sudo_bin = fake_bin / "sudo"
        sudo_bin.write_text(
            f"#!{sys.executable}\n"
            "import hashlib, json, os, pathlib, sys, termios\n"
            f"stamp = pathlib.Path({str(stamp)!r})\n"
            f"devnum_path = pathlib.Path({str(usb_root / '1-2.1' / 'devnum')!r})\n"
            "args = sys.argv[1:]\n"
            "non_interactive = '-n' in args\n"
            "if not stamp.exists():\n"
            "    if non_interactive:\n"
            "        sys.stderr.write('sudo: a password is required\\n')\n"
            "        raise SystemExit(1)\n"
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
            "        raise SystemExit(1)\n"
            "    stamp.write_text('ok', encoding='utf-8')\n"
            "if '-v' in args and not any('rpiboot' in a for a in args):\n"
            "    raise SystemExit(0)\n"
            "if any('rpiboot' in a for a in args):\n"
            "    if '-j' in args:\n"
            "        d_i = args.index('-d'); j_i = args.index('-j'); i_i = args.index('-i')\n"
            "        fdir = pathlib.Path(args[d_i + 1])\n"
            "        mdir = pathlib.Path(args[j_i + 1])\n"
            "        ser = args[i_i + 1]\n"
            "        mdir.mkdir(parents=True, exist_ok=True)\n"
            "        sha = hashlib.sha256((fdir / 'pieeprom.bin').read_bytes()).hexdigest()\n"
            "        (mdir / f'{ser}.json').write_text(\n"
            "            json.dumps({'EEPROM_UPDATE': 'SUCCESS', 'EEPROM_HASH': sha}),\n"
            "            encoding='utf-8',\n"
            "        )\n"
            "        # Simulate replug (new devnum) AND sudo timestamp lapsing during replug!\n"
            "        devnum_path.write_text('5\\n', encoding='utf-8')\n"
            "        stamp.unlink(missing_ok=True)\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        os.chmod(sudo_bin, 0o700)
        rpiboot_stub = fake_bin / "rpiboot"
        rpiboot_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(rpiboot_stub, 0o700)

        sd_path = _make_sparse(tmp_path / "sd_lapse.raw")
        code = (
            "from pathlib import Path\n"
            "from _provision import bundle_cache, disks, secrets, writer\n"
            "from tests.unit.test_provision_mass_usb import _disk_for_usb_port\n"
            f"v = bundle_cache.prepare_verified_bundle_images("
            f"Path({str(built.bundle_path)!r}), "
            f"expected_sha256={built.bundle_sha256!r}, "
            f"keyring_path=Path({str(built.keyring_path)!r}), "
            f"cache_dir=Path({str(cache_dir)!r}))\n"
            f"d_usb = _disk_for_usb_port(Path({str(sd_path)!r}), name='sdb', serial='L-1', "
            "usb_port='1-2.1')\n"
            "calls = {'n': 0}\n"
            "def _facts():\n"
            "    calls['n'] += 1\n"
            "    return [] if calls['n'] == 1 else [d_usb]\n"
            "insp, ctx = writer._discover_and_inspect_target_disk(\n"
            "    device=None,\n"
            "    rpiboot=True,\n"
            f"    gadget_dir=Path({str(gadget)!r}),\n"
            "    rpiboot_timeout_s=5,\n"
            "    facts_reader=_facts,\n"
            "    rpiboot_runner=secrets.run_clean_subprocess,\n"
            "    inspector_runner=lambda p, **_k: None,\n"
            "    redactor=secrets.SecretRedactor(),\n"
            "    progress_fn=lambda _m: None,\n"
            "    settle_s=0.0,\n"
            "    poll_interval_s=0.01,\n"
            "    run_bootloader=True,\n"
            "    root_img_path=v.root_img_path,\n"
            f"    cache_dir=Path({str(cache_dir)!r}),\n"
            f"    sys_usb_root=Path({str(usb_root)!r}),\n"
            "    replug_timeout_s=30.0,\n"
            "    pre_board_confirm_fn=lambda _b, _d: None,\n"
            "    _allow_sparse_file_for_tests=True,\n"
            ")\n"
            "print('DISCOVER_OK', ctx.way, flush=True)\n"
        )
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "PYTHONPATH": f"{REPO_ROOT}:{PROVISION_ROOT}:{LAYOUT_ROOT}",
        }
        rc, out_text, prompt_count = _run_on_pty_multi(code, env=env, timeout_s=20.0)
        assert rc == 0, f"expected clean sudo re-prompt after lapse, got rc={rc}: {out_text!r}"
        assert "DISCOVER_OK usb" in out_text
        assert prompt_count == 2, f"expected 2 sudo prompts (flash + disk mode), got {prompt_count}"

        # Sub-case B: sudoers with timestamp_timeout=0 (sudo -v exits 0, sudo -n fails with
        # 'a password is required') -> error explicitly names timestamp_timeout=0!
        fake_bin0 = tmp_path / "fakebin_t0"
        fake_bin0.mkdir()
        sudo0 = fake_bin0 / "sudo"
        sudo0.write_text(
            "#!/bin/sh\n"
            'for a in "$@"; do\n'
            '  if [ "$a" = "-v" ]; then exit 0; fi\n'
            '  if [ "$a" = "-n" ]; then\n'
            "    echo 'sudo: a password is required' >&2\n"
            "    exit 1\n"
            "  fi\n"
            "done\n"
            "exit 0\n",
            encoding="utf-8",
        )
        os.chmod(sudo0, 0o700)
        rpiboot0 = fake_bin0 / "rpiboot"
        shutil.copy2(rpiboot_stub, rpiboot0)
        with pytest.MonkeyPatch.context() as mp0:
            mp0.setenv("PATH", f"{fake_bin0}:{os.environ.get('PATH', '')}")
            with pytest.raises(disks.RpibootError) as exc_disk:
                disks.boot_rpiboot_usb_disk_mode(str(rpiboot0), gadget, serial=serial, timeout_s=5)
            assert "timestamp_timeout=0" in str(exc_disk.value)

            board = bootloader.list_rpiboot_boards(sys_usb_root=usb_root)[0]
            built_bl = bootloader.BuiltBootloader(
                date="2026-01-15",
                sha256="b" * 64,
                staging_dir=tmp_path / "bl_stage",
                pieeprom_path=tmp_path / "bl_stage" / "pieeprom.bin",
                sig_path=tmp_path / "bl_stage" / "pieeprom.sig",
                has_recovery_dat=False,
            )
            with pytest.raises(bootloader.BootloaderError) as exc_bl:
                bootloader.flash_bootloader_rpiboot(
                    str(rpiboot0),
                    built_bl,
                    board=board,
                    meta_dir=tmp_path / "bl_meta",
                    timeout_s=5,
                )
            assert "timestamp_timeout=0" in str(exc_bl.value)
