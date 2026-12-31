"""Red-first unit tests reproducing every finding from review at ``d18a5e37e`` (F1-F7).

Covers:
- F1: After a ``sudo`` pause, a USB board in disk mode must re-verify port, serial, size,
  and ``diskseq`` before inspecting/writing — another disk under the same path is refused.
- F2: First Ctrl-C lets a claimed USB board finish its replug wait, and helper tools
  (``ssh-keygen``, ``debugfs``, ``lsblk``) run in their own process group during a series
  so a real PTY Ctrl-C does not kill staging of an already-claimed station.
- F3: One transient ``lsblk`` ``DiskError`` during USB disk discovery never fails a board.
- F4: Ending a series due to failed ``sudo`` re-authentication with work left returns a
  non-zero exit code (3) in both ``write-many`` and ``bootloader``.
- F5: ``sudo`` re-authentication is never prompted once Ctrl-C or the last station already
  ends the series.
- F6: An internal non-removable data disk (e.g. unmounted NVMe) is never numbered as a
  ``Reader`` or listed in ``rejected`` in the baseline.
- F7: Uncached model read-back catches same-length silent content corruption (SHA-256
  mismatch with matching byte size).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_ROOT = REPO_ROOT / "deploy" / "provision"
if str(PROVISION_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVISION_ROOT))

from tests.unit._provision_fixtures import (  # noqa: E402
    TEST_BCRYPT_HASH,
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_disk as _disk_for_reader,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_sparse,
    _read_head,
    _setup_batch,
)
from tests.unit.test_provision_mass_usb import (  # noqa: E402
    _disk_for_usb_port,
    _make_usb_board,
    _setup_usb_series_env,
)


@pytest.mark.unit
class TestMassReview3Findings:
    """Red-first reproduction suite for F1-F7 from review at d18a5e37e."""

    def test_f1_after_sudo_pause_another_disk_under_same_name_is_not_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F1: after sudo pause, a different disk at the same path on another port is refused."""
        from _provision import series, writer, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Board A",)
        )
        usb_root = tmp_path / "sys_usb"
        ser_a = "10000000aaaa0001"
        _make_usb_board(usb_root, "1-2.1", serial=ser_a, devnum="4")

        # Shared device path: initially points to board A's card, then during sudo re-auth
        # board A is unplugged and a DIFFERENT blank USB disk on port 3-1 takes the same path!
        shared_dev = tmp_path / "sdb.raw"
        _make_sparse(shared_dev)
        other_head_before = _read_head(shared_dev, 512)

        disk_board_a = _disk_for_usb_port(
            shared_dev, name="sdb", serial="BOARD-A-SD", usb_port="1-2.1"
        )
        disk_other_stick = _disk_for_usb_port(
            shared_dev, name="sdb", serial="OTHER-USB-STICK", usb_port="3-1"
        )

        lock = threading.Lock()
        active_disks: list[Any] = []
        now = {"t": 0.0}
        reauth_calls = {"n": 0}
        first_write_raised = {"done": False}

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            with lock:
                shutil.rmtree(usb_root / "1-2.1", ignore_errors=True)
                active_disks[:] = [disk_board_a]
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _validate() -> bool:
            reauth_calls["n"] += 1
            if reauth_calls["n"] == 2:
                # While sudo prompt waits, operator unplugs board A and plugs another USB disk!
                with lock:
                    active_disks[:] = [disk_other_stick]
            return True

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            with lock:
                if not first_write_raised["done"]:
                    first_write_raised["done"] = True
                    raise writer.SudoAuthRequiredError("sudo: a password is required")
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res = series.write_many(
            batch_file,
            source="usb",
            parallel=1,
            bootloader_mode="never",
            follow=False,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            rpiboot_runner=_rpiboot,
            sudo_session=series.SudoSession(
                enabled=True,
                refresh_interval_s=3600.0,
                validate_fn=_validate,
                refresh_fn=lambda: True,
            ),
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=io.StringIO(),
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: (time.sleep(0.02), now.__setitem__("t", now["t"] + 0.1))[1],
            install_sigint_handler=False,
            stop_after_idle_polls=4,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert reauth_calls["n"] == 2
        assert res.written == (), (
            f"wrong disk on port 3-1 was overwritten after sudo pause: {res.written}"
        )
        assert _read_head(shared_dev, 512) == other_head_before
        assert len(res.failed) == 1
        assert res.left_over == ("Board A",)

    def test_f2_first_ctrl_c_lets_replugging_board_and_staging_helpers_finish(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F2: first Ctrl-C lets a claimed replugging USB board and PTY ssh-keygen finish."""
        from _provision import series, writer_child

        # Sub-case 1: USB board waiting for replug after bootloader flash survives 1st Ctrl-C.
        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path / "replug", monkeypatch, station_names=("Replug Finish", "Not Started")
        )
        usb_root = tmp_path / "replug" / "sys_usb"
        ser1 = "10000000f2000001"
        ser2 = "10000000f2000002"
        _make_usb_board(usb_root, "1-2.1", serial=ser1, devnum="4")

        sd1 = _make_sparse(tmp_path / "replug" / "sd1.raw")
        d1 = _disk_for_usb_port(sd1, name="sdb", serial="F2-SD1", usb_port="1-2.1")

        lock = threading.Lock()
        active_disks: list[Any] = []
        flashed_ev = threading.Event()
        sigint_counts = [0]
        replugged = {"done": False}
        now = {"t": 0.0}
        real_start = time.monotonic()

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            ser = cmd[cmd.index("-i") + 1]
            if "-j" in cmd:
                d_idx = cmd.index("-d")
                j_idx = cmd.index("-j")
                sha = hashlib.sha256(
                    (Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()
                ).hexdigest()
                (Path(cmd[j_idx + 1]) / f"{ser}.json").write_text(
                    json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                    encoding="utf-8",
                )
                with lock:
                    shutil.rmtree(usb_root / "1-2.1", ignore_errors=True)
                flashed_ev.set()
            else:
                with lock:
                    active_disks.append(d1)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        def _sleep(_dt: float) -> None:
            if (time.monotonic() - real_start) > 30.0:
                raise AssertionError("F2 replug test exceeded 30 s real time")
            time.sleep(0.02)
            with lock:
                if flashed_ev.is_set() and sigint_counts[0] == 0:
                    # Send FIRST Ctrl-C while board 1 is waiting for replug, and connect board 2!
                    sigint_counts[0] = 1
                    _make_usb_board(usb_root, "1-2.2", serial=ser2, devnum="5")
                elif sigint_counts[0] == 1 and not replugged["done"]:
                    replugged["done"] = True
                    _make_usb_board(usb_root, "1-2.1", serial=ser1, devnum="6")
            if replugged["done"]:
                now["t"] += 0.05

        res = series.write_many(
            batch_file,
            source="usb",
            parallel=2,
            follow=False,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            rpiboot_runner=_rpiboot,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=io.StringIO(),
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            interrupt_counter=sigint_counts,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res.exit_code == 130
        assert [w.station_name for w in res.written] == ["Replug Finish"], (
            f"first Ctrl-C aborted replugging board: failed={res.failed}"
        )
        assert res.failed == ()
        assert res.left_over == ("Not Started",)

        # Sub-case 2: real PTY \x03 while ssh-keygen runs during station staging does NOT fail it!
        built2, cache2, mcache2, batch2, helper2 = _setup_batch(
            tmp_path / "pty_stage", station_names=("Stage One", "Stage Two")
        )
        c1 = _make_sparse(tmp_path / "pty_stage" / "c1.raw")
        c2 = _make_sparse(tmp_path / "pty_stage" / "c2.raw")
        real_keygen = shutil.which("ssh-keygen")
        assert real_keygen is not None

        fake_bin = tmp_path / "pty_stage" / "fake_bin"
        fake_bin.mkdir()
        keygen_marker = tmp_path / "pty_stage" / "keygen.started"
        result_json = tmp_path / "pty_stage" / "result.json"

        # Stand-in ssh-keygen sleeps 0.8s on the first call so PTY \x03 hits inside ssh-keygen!
        (fake_bin / "ssh-keygen").write_text(
            f"#!{sys.executable}\n"
            "import pathlib, subprocess, sys, time\n"
            f"m = pathlib.Path({str(keygen_marker)!r})\n"
            "if not m.exists():\n"
            "    m.write_text('in-keygen')\n"
            "    time.sleep(0.8)\n"
            f"rc = subprocess.run([{real_keygen!r}, *sys.argv[1:]], check=False).returncode\n"
            "raise SystemExit(rc)\n",
            encoding="utf-8",
        )
        os.chmod(fake_bin / "ssh-keygen", 0o755)

        driver = (
            "import fcntl, io, json, pathlib, sys, termios, time\n"
            "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
            f"sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
            "from _provision import disks, series, writer_child\n"
            f"c1 = pathlib.Path({str(c1)!r})\n"
            f"c2 = pathlib.Path({str(c2)!r})\n"
            "s1 = c1.stat(); s2 = c2.stat()\n"
            "d1 = disks.DiskInfo(name='sdb', path=str(c1), real_path=str(c1.resolve()),\n"
            "  size_bytes=s1.st_size, tran='usb', removable=True, disk_type='disk',\n"
            "  model='R', serial='ST1', st_rdev=s1.st_rdev, st_ino=s1.st_ino,\n"
            "  is_block_device=False, is_regular_file=True, by_path='pci-st-lun0')\n"
            "d2 = disks.DiskInfo(name='sdc', path=str(c2), real_path=str(c2.resolve()),\n"
            "  size_bytes=s2.st_size, tran='usb', removable=True, disk_type='disk',\n"
            "  model='R', serial='ST2', st_rdev=s2.st_rdev, st_ino=s2.st_ino,\n"
            "  is_block_device=False, is_regular_file=True, by_path='pci-st-lun1')\n"
            "phase = {'n': 0}\n"
            "def _facts():\n"
            "    return [] if phase['n'] == 0 else [d1, d2]\n"
            "def _sleep(_dt):\n"
            "    phase['n'] += 1\n"
            "    time.sleep(0.05)\n"
            "def _child(plan_path, **kw):\n"
            "    return writer_child.WriteResult(\n"
            "        gpt_guid='11111111-1111-4111-8111-111111111111',\n"
            "        total_bytes=1024, total_seconds=0.1, images_seconds=0.1,\n"
            "        images_bytes=512, readback_seconds=0.05, steps=())\n"
            "res = series.write_many(\n"
            f"  pathlib.Path({str(batch2)!r}), source='readers', parallel=1,\n"
            f"  keyring_path=pathlib.Path({str(built2.keyring_path)!r}),\n"
            f"  cache_dir=pathlib.Path({str(cache2)!r}),\n"
            f"  model_cache=pathlib.Path({str(mcache2)!r}),\n"
            f"  secret_command=[{str(helper2)!r}],\n"
            "  facts_reader=_facts, confirm_fn=lambda _p: 'y',\n"
            "  child_runner=_child, output_stream=io.StringIO(), is_tty=False,\n"
            "  poll_interval_s=0.05, sleep_fn=_sleep, install_sigint_handler=True,\n"
            "  max_polls=800, _allow_sparse_file_for_tests=True)\n"
            f"pathlib.Path({str(result_json)!r}).write_text(json.dumps(res.to_dict()))\n"
        )
        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        master_fd, slave_fd = pty.openpty()
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] |= termios.ISIG
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
        proc = subprocess.Popen(
            [sys.executable, "-c", driver],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        try:
            end_w = time.monotonic() + 15.0
            while not keygen_marker.exists() and time.monotonic() < end_w:
                with contextlib.suppress(OSError):
                    if select.select([master_fd], [], [], 0.05)[0]:
                        os.read(master_fd, 4096)
            assert keygen_marker.exists(), "stand-in ssh-keygen never started in PTY"
            # Send FIRST Ctrl-C via PTY while ssh-keygen is running!
            os.write(master_fd, b"\x03")
            proc.wait(timeout=20.0)
        finally:
            os.close(master_fd)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
        assert result_json.exists()
        doc = json.loads(result_json.read_text(encoding="utf-8"))
        assert doc["exit_code"] == 130
        assert [w["station"] for w in doc["written"]] == ["Stage One"], (
            f"first Ctrl-C killed staging helper ssh-keygen: {doc}"
        )
        assert doc["failed"] == []
        assert doc["left_over"] == ["Stage Two"]

    def test_f3_one_failed_lsblk_does_not_fail_usb_board_waiting_for_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F3: transient lsblk DiskError during USB disk discovery never fails the board."""
        from _provision import disks, series, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Usb Tolerant",)
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="10000000f3000001", devnum="4")

        sd = _make_sparse(tmp_path / "sd.raw")
        d_sd = _disk_for_usb_port(sd, name="sdb", serial="F3-1", usb_port="1-2.1")

        lock = threading.Lock()
        active_disks: list[Any] = []
        facts_call = {"n": 0}
        now = {"t": 0.0}
        rpiboot_done = threading.Event()
        real_start = time.monotonic()

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            with lock:
                shutil.rmtree(usb_root / "1-2.1", ignore_errors=True)
                active_disks.append(d_sd)
            rpiboot_done.set()
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            with lock:
                facts_call["n"] += 1
                # Inject transient DiskError at all 3 USB worker lsblk points:
                # call 1 (before_disks), call 3 (wait_for_new_disk), call 5 (all_after)!
                if facts_call["n"] in {1, 3, 5}:
                    raise disks.DiskError("lsblk failed (exit 32)")
                return list(active_disks)

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d_sd],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        def _sleep(_dt: float) -> None:
            if (time.monotonic() - real_start) > 30.0:
                raise AssertionError("F3 test exceeded 30 s real time")
            time.sleep(0.02)
            if rpiboot_done.is_set():
                now["t"] += 0.1

        res = series.write_many(
            batch_file,
            source="usb",
            parallel=1,
            bootloader_mode="never",
            follow=False,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            rpiboot_runner=_rpiboot,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=io.StringIO(),
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            stop_after_idle_polls=4,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert [w.station_name for w in res.written] == ["Usb Tolerant"]
        assert res.failed == ()
        assert res.exit_code == 0

    def test_f4_failed_sudo_reauth_returns_nonzero_exit_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F4: failed sudo re-auth with remaining work returns exit code 3 (not 0)."""
        from _provision import series

        # Sub-case 1: write_many (readers)
        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path / "wm", station_names=("Left One", "Left Two")
        )
        val_calls = {"n": 0}

        def _validate_then_fail() -> bool:
            val_calls["n"] += 1
            return val_calls["n"] == 1

        sudo_sess = series.SudoSession(
            enabled=True,
            refresh_interval_s=3600.0,
            validate_fn=_validate_then_fail,
            refresh_fn=lambda: False,
        )
        now = {"t": 0.0}

        def _sleep(_dt: float) -> None:
            now["t"] += 0.25
            sudo_sess.mark_reauth_needed()

        res = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: [],
            confirm_fn=lambda _p: "y",
            sudo_session=sudo_sess,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert val_calls["n"] == 2
        assert res.left_over == ("Left One", "Left Two")
        assert res.exit_code == 3, (
            f"expected exit_code 3 after failed sudo reauth, got {res.exit_code}"
        )

        # Sub-case 2: flash_bootloaders_many
        built_u, cache_u, _mc, batch_u, _h, _g = _setup_usb_series_env(tmp_path / "bl", monkeypatch)
        empty_usb = tmp_path / "bl" / "empty_usb"
        empty_usb.mkdir()
        bl_val_calls = {"n": 0}

        def _bl_validate() -> bool:
            bl_val_calls["n"] += 1
            return bl_val_calls["n"] == 1

        sudo_bl = series.SudoSession(
            enabled=True,
            refresh_interval_s=3600.0,
            validate_fn=_bl_validate,
            refresh_fn=lambda: False,
        )
        now_bl = {"t": 0.0}
        res_bl = series.flash_bootloaders_many(
            batch_u,
            count=2,
            parallel=1,
            keyring_path=built_u.keyring_path,
            cache_dir=cache_u,
            sys_usb_root=empty_usb,
            sudo_session=sudo_bl,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now_bl["t"],
            sleep_fn=lambda _dt: (
                now_bl.__setitem__("t", now_bl["t"] + 0.25),
                sudo_bl.mark_reauth_needed(),
            )[0],
            install_sigint_handler=False,
            max_polls=2000,
        )
        assert bl_val_calls["n"] == 2
        assert res_bl.exit_code == 3

    def test_f5_no_sudo_reauth_prompt_after_ctrl_c_or_after_last_station(
        self, tmp_path: Path
    ) -> None:
        """F5: do not ask for sudo password again after Ctrl-C or after the last station."""
        from _provision import series, writer_child

        # Sub-case 1: Ctrl-C + expired sudo while running station finishes -> NO 2nd sudo prompt!
        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path / "ctrlc", station_names=("Only Running", "Skipped After CtrlC")
        )
        c1 = _make_sparse(tmp_path / "ctrlc" / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="F5-1", by_path="pci-f5-lun0")

        val_calls = {"n": 0}
        sudo_sess = series.SudoSession(
            enabled=True,
            refresh_interval_s=3600.0,
            validate_fn=lambda: (val_calls.__setitem__("n", val_calls["n"] + 1), True)[1],
            refresh_fn=lambda: True,
        )
        sig_counts = [0]
        child_started = threading.Event()
        release_child = threading.Event()
        phase = {"p": 0}
        now = {"t": 0.0}

        def _sleep(_dt: float) -> None:
            time.sleep(0.02)
            now["t"] += 0.25
            if phase["p"] == 0:
                phase["p"] = 1
            elif phase["p"] == 1 and child_started.is_set():
                sig_counts[0] = 1
                sudo_sess.mark_reauth_needed()
                release_child.set()
                phase["p"] = 2

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            child_started.set()
            release_child.wait(timeout=15.0)
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d1],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: [] if phase["p"] == 0 else [d1],
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            sudo_session=sudo_sess,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            interrupt_counter=sig_counts,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res.exit_code == 130
        assert [w.station_name for w in res.written] == ["Only Running"]
        assert val_calls["n"] == 1, f"sudo re-authenticated after Ctrl-C ({val_calls['n']} calls)"

        # Sub-case 2: expired sudo while the LAST station finishes -> NO 2nd sudo prompt!
        built2, cache2, mcache2, batch2, helper2 = _setup_batch(
            tmp_path / "last", station_names=("Last Station",)
        )
        c2 = _make_sparse(tmp_path / "last" / "c2.raw")
        d2 = _disk_for_reader(c2, name="sdc", serial="F5-2", by_path="pci-f5-lun1")
        val_calls2 = {"n": 0}
        sudo_sess2 = series.SudoSession(
            enabled=True,
            refresh_interval_s=3600.0,
            validate_fn=lambda: (val_calls2.__setitem__("n", val_calls2["n"] + 1), True)[1],
            refresh_fn=lambda: True,
        )
        phase2 = {"p": 0}
        now2 = {"t": 0.0}

        def _child_last(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            sudo_sess2.mark_reauth_needed()
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d2],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res2 = series.write_many(
            batch2,
            source="readers",
            parallel=1,
            keyring_path=built2.keyring_path,
            cache_dir=cache2,
            model_cache=mcache2,
            secret_command=[str(helper2)],
            facts_reader=lambda: [] if phase2["p"] == 0 else [d2],
            confirm_fn=lambda _p: "y",
            child_runner=_child_last,
            sudo_session=sudo_sess2,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now2["t"],
            sleep_fn=lambda _dt: (
                time.sleep(0.02),
                phase2.__setitem__("p", 1),
                now2.__setitem__("t", now2["t"] + 0.25),
            )[0],
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res2.exit_code == 0
        assert [w.station_name for w in res2.written] == ["Last Station"]
        assert val_calls2["n"] == 1, (
            f"sudo re-authenticated after last station finished ({val_calls2['n']} calls)"
        )

    def test_f6_internal_non_removable_data_disk_is_not_called_a_reader(
        self, tmp_path: Path
    ) -> None:
        """F6: an internal unmounted NVMe/SATA disk is never numbered Reader 1 or rejected."""
        from _provision import disks, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Card Only",)
        )
        internal_nvme = disks.DiskInfo(
            name="nvme1n1",
            path="/dev/nvme1n1",
            real_path="/dev/nvme1n1",
            size_bytes=1000 * 1000**3,
            tran="nvme",
            removable=False,
            disk_type="disk",
            model="Secondary NVMe",
            serial="NVME-DATA-1",
            mountpoints=(),
        )
        card = _make_sparse(tmp_path / "card.raw")
        d_card = _disk_for_reader(card, name="sdb", serial="F6-CARD", by_path="pci-f6-lun0")

        lock = threading.Lock()
        active_disks: list[Any] = [internal_nvme]
        phase = {"p": 0}
        now = {"t": 0.0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.02)
            now["t"] += 0.25
            with lock:
                if phase["p"] == 0:
                    active_disks.append(d_card)
                    phase["p"] = 1

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        out_buf = io.StringIO()
        res = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            output_stream=out_buf,
            json_mode=True,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert "nvme1n1" not in out_buf.getvalue()
        assert res.rejected == ()
        assert len(res.written) == 1
        assert res.written[0].slot == "Reader 1"

    def test_f7_model_readback_catches_same_length_silent_corruption(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F7: uncached model read-back catches SHA-256 mismatch with identical file length."""
        from _provision import batch, bundle_cache, ledger, secrets, staging, writer_child

        model_blob = b"A" * 65536
        corrupted_same_len = b"B" * 65536
        built = build_test_slot_bundle(
            tmp_path / "bundle_src",
            model_blobs={"birdnet/model.bin": model_blob},
            include_rpi_eeprom=True,
        )
        model_cache = tmp_path / "model_cache"
        model_cache.mkdir()
        for rel, blob in built.model_blobs.items():
            dst = model_cache / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "op.pub")
        batch_file = tmp_path / "batch.toml"
        batch_file.write_text(
            f'[batch]\nid = "f7-batch"\nbundle = "{built.bundle_path}"\n'
            f'bundle_sha256 = "{built.bundle_sha256}"\n'
            'group = "north"\nupdate_channel = "stable"\n\n'
            "[defaults]\nlatitude = 54.0\nlongitude = 10.0\n"
            'timezone = "Europe/Berlin"\nmicrophone_profile = "generic_usb"\n'
            'microphones_expected = 1\ngateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Silent Corrupt"\n',
            encoding="utf-8",
        )
        spec, _ = batch.parse_and_validate_batch(batch_file)
        assert spec is not None
        prepared = bundle_cache.prepare_bundle_and_models(
            spec.bundle_path,
            expected_sha256=spec.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=tmp_path / "cache",
            model_source_cache=model_cache,
        )
        gw = secrets.GatewayLoginSecret(user="operator", password_hash=TEST_BCRYPT_HASH)

        img = _make_sparse(tmp_path / "disk.raw")
        d = _disk_for_reader(img, name="sdb", serial="F7-1", by_path="pci-f7-lun0")
        cached_model = prepared.models_dir / "birdnet" / "model.bin"
        real_run_debugfs = writer_child._run_debugfs_script

        def _swap_same_len_before_write(
            ext4_target: str, commands: Any, *, write: bool, work_dir: Path, redactor: Any = None
        ) -> tuple[str, list[str]]:
            if write and any("birdnet/model.bin" in str(c) for c in commands):
                cached_model.write_bytes(corrupted_same_len)
            return real_run_debugfs(
                ext4_target, commands, write=write, work_dir=work_dir, redactor=redactor
            )

        try:
            with monkeypatch.context() as mp:
                mp.setattr(writer_child, "_run_debugfs_script", _swap_same_len_before_write)
                with staging.stage_station(
                    spec,
                    spec.stations[0],
                    prepared=prepared,
                    gateway_login=gw,
                    existing_station_id=ledger.generate_uuid7(),
                    copy_models_into_data_dir=False,
                ) as staged:
                    plan = writer_child.WritePlan(
                        device_path=d.path,
                        expected_real_path=d.real_path,
                        expected_model=d.model,
                        expected_serial=d.serial,
                        expected_size_bytes=d.size_bytes,
                        expected_st_rdev=d.st_rdev,
                        expected_st_ino=d.st_ino,
                        boot_img_path=str(prepared.boot_img_path),
                        boot_sha256=prepared.bundle_manifest.boot_sha256,
                        boot_size_bytes=prepared.bundle_manifest.boot_size_bytes,
                        root_img_path=str(prepared.root_img_path),
                        root_sha256=prepared.bundle_manifest.root_sha256,
                        root_size_bytes=prepared.bundle_manifest.root_size_bytes,
                        bootsel_dir=str(staged.bootsel_dir),
                        data_dir=str(staged.data_dir),
                        data_manifest=tuple(
                            writer_child.PlanManifestEntry(
                                rel_path=e.rel_path,
                                kind=e.kind,
                                uid=e.uid,
                                gid=e.gid,
                                mode=e.mode,
                            )
                            for e in staged.manifest.entries
                        ),
                        model_files=tuple(
                            writer_child.PlanModelFile(
                                rel_path=m.rel_path,
                                src_path=str(m.src_path),
                                sha256=m.sha256,
                                size_bytes=m.size_bytes,
                            )
                            for m in staged.model_files
                        ),
                        readback_files=("identity/station-id",),
                    )
                    with pytest.raises(writer_child.ReadbackError, match="SHA-256 mismatch"):
                        writer_child.execute_write_plan(
                            plan,
                            facts_reader=lambda: [d],
                            _allow_sparse_file_for_tests=True,
                        )
        finally:
            cached_model.write_bytes(model_blob)
