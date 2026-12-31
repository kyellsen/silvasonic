"""Red-first unit tests reproducing every code finding from ``.workpack/mass1/review_1.md``.

Covers:
- H1: First Ctrl-C in a real PTY lets running writes finish; second Ctrl-C stops them
  even through a root ``sudo`` stand-in that refuses ``SIGTERM``.
- M1: Parallel stations do not duplicate model files in ``/dev/shm`` (zero model bytes
  staged into tmpfs; models are verified and written directly from disk cache).
- M2: One failing ``lsblk`` poll never terminates running sibling writes.
- M3: A ``by-path`` udev symlink appearing one poll later never causes a second reader
  or second station claim for the same card.
- M4: A card already present before confirmation is named with its reader (while host
  system disks stay silent), and a card inserted after confirmation (e.g. while typing
  ``sudo`` password) is taken.
- M5: Real ``writer_child.py`` exits promptly when ``provision.py`` dies even with a
  surviving ``sudo`` process in between.
- L1: Series loops end promptly at their deadline even when a child is hung.
- L2: A USB board paused for ``sudo`` re-authentication while already in disk mode
  resumes and finishes after re-authentication.
- L3: Live TTY display truncates long lines to terminal width so rows never wrap.
- L4: ``write-many --json`` writes confirmation prompts to ``stderr`` so ``stdout``
  contains only valid JSON lines.
- L5: Five missing test cases (child D3 refusal under ``O_EXCL``, real child termination
  on 2nd Ctrl-C, ``SudoSession`` background keepalive refresh, ``bootloader-card``
  without ``recovery.dat``, and ``write-many --count``).
- L6: ``mb_per_s_by_reader`` reflects actual image writing speed (``images_bytes /
  images_seconds``), not total wall time including registration/replug/read-back.
"""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import pty
import re
import select
import shutil
import signal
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

from tests.unit._provision_fixtures import build_test_slot_bundle  # noqa: E402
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


def _is_lock_held(lock_path: Path) -> bool:
    """Return True iff another live process currently holds an exclusive ``flock`` on *lock_path*.

    Immune to zombie processes and container ``/proc`` PID-namespace mismatches because the kernel
    releases all open file locks immediately upon process exit.
    """
    if not lock_path.exists():
        return False
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


@pytest.mark.unit
class TestMassReview1Findings:
    """Red-first reproduction suite for H1, M1-M5, and L1-L6 from review_1.md."""

    def test_h1_first_ctrl_c_in_pty_finishes_running_write_and_second_stops_it(
        self, tmp_path: Path
    ) -> None:
        """H1: first Ctrl-C in a real PTY lets running child finish; second stops it."""
        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Pty One", "Pty Two")
        )
        card1 = _make_sparse(tmp_path / "card1.raw")
        card2 = _make_sparse(tmp_path / "card2.raw")

        # Fake `sudo` that ignores SIGTERM (like a root sudo our user cannot signal!) and
        # spawns the real command keeping stdin connected.
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        started_marker = tmp_path / "child_started.txt"
        release_gate = tmp_path / "release_child.txt"
        child_lock_file = tmp_path / "child.lock"
        result_file_1 = tmp_path / "result1.json"

        fake_sudo = fake_bin / "sudo"
        fake_sudo.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == '-n':\n"
            "    args = args[1:]\n"
            "if args and args[0] == '-v':\n"
            "    raise SystemExit(0)\n"
            # Emulate root sudo that cannot be terminated by an unprivileged parent:
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "p = subprocess.Popen(args)\n"
            "raise SystemExit(p.wait())\n",
            encoding="utf-8",
        )
        os.chmod(fake_sudo, 0o755)

        # Fake writer_child script that emits CHILD_WRITE_STARTED_MARKER, waits on a gate,
        # and honours stdin EOF/STOP (as real writer_child.py must under H1/M5).
        fake_child_script = tmp_path / "fake_writer_child.py"
        fake_child_script.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, json, os, pathlib, signal, sys, time\n"
            f"sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
            "from _provision import writer_child\n"
            "if '--ignore-sigint' in sys.argv:\n"
            "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "if '--watch-stdin' in sys.argv:\n"
            "    fn = getattr(writer_child, 'start_parent_stdin_watcher', None)\n"
            "    if fn is not None:\n"
            "        fn()\n"
            f"lfd = os.open({str(child_lock_file)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(lfd, fcntl.LOCK_EX)\n"
            "print(writer_child.CHILD_WRITE_STARTED_MARKER, file=sys.stderr, flush=True)\n"
            f"pathlib.Path({str(started_marker)!r}).write_text('started')\n"
            f"gate = pathlib.Path({str(release_gate)!r})\n"
            "t0 = time.monotonic()\n"
            "while not gate.exists() and (time.monotonic() - t0) < 20.0:\n"
            "    time.sleep(0.05)\n"
            "print(json.dumps({'gpt_guid': '11111111-1111-4111-8111-111111111111',\n"
            "  'total_bytes': 1024, 'total_seconds': 0.5, 'images_seconds': 0.2,\n"
            "  'images_bytes': 512, 'readback_seconds': 0.1, 'steps': []}), flush=True)\n",
            encoding="utf-8",
        )
        os.chmod(fake_child_script, 0o755)

        driver_code = (
            "import fcntl, io, json, os, pathlib, sys, termios, time\n"
            "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
            f"sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
            "from _provision import disks, series, writer\n"
            f"writer.WRITER_CHILD_SCRIPT = pathlib.Path({str(fake_child_script)!r})\n"
            f"c1 = pathlib.Path({str(card1)!r})\n"
            f"c2 = pathlib.Path({str(card2)!r})\n"
            "st1 = c1.stat(); st2 = c2.stat()\n"
            "d1 = disks.DiskInfo(name='sdb', path=str(c1), real_path=str(c1.resolve()),\n"
            "  size_bytes=st1.st_size, tran='usb', removable=True, disk_type='disk',\n"
            "  model='R', serial='S1', st_rdev=st1.st_rdev, st_ino=st1.st_ino,\n"
            "  is_block_device=False, is_regular_file=True, by_path='pci-test-lun0')\n"
            "d2 = disks.DiskInfo(name='sdc', path=str(c2), real_path=str(c2.resolve()),\n"
            "  size_bytes=st2.st_size, tran='usb', removable=True, disk_type='disk',\n"
            "  model='R', serial='S2', st_rdev=st2.st_rdev, st_ino=st2.st_ino,\n"
            "  is_block_device=False, is_regular_file=True, by_path='pci-test-lun1')\n"
            "phase = {'n': 0}\n"
            "def _facts():\n"
            "    return [] if phase['n'] == 0 else [d1, d2]\n"
            "def _sleep(dt):\n"
            "    phase['n'] += 1\n"
            "    time.sleep(0.05)\n"
            "res = series.write_many(\n"
            f"  pathlib.Path({str(batch_file)!r}), source='readers', parallel=1,\n"
            f"  keyring_path=pathlib.Path({str(built.keyring_path)!r}),\n"
            f"  cache_dir=pathlib.Path({str(cache_dir)!r}),\n"
            f"  model_cache=pathlib.Path({str(model_cache)!r}),\n"
            f"  secret_command=[{str(helper)!r}],\n"
            "  facts_reader=_facts, confirm_fn=lambda _p: 'y',\n"
            "  sudo_session=series.SudoSession(\n"
            "      enabled=True, validate_fn=lambda: True, refresh_fn=lambda: True),\n"
            "  child_runner=None, output_stream=io.StringIO(), is_tty=False,\n"
            "  poll_interval_s=0.05, sleep_fn=_sleep, install_sigint_handler=True,\n"
            "  max_polls=800, _allow_sparse_file_for_tests=True,\n"
            ")\n"
            f"pathlib.Path({str(result_file_1)!r}).write_text(json.dumps(res.to_dict()))\n"
        )

        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"

        def _run_in_pty(send_second_ctrl_c: bool) -> dict[str, Any]:
            started_marker.unlink(missing_ok=True)
            release_gate.unlink(missing_ok=True)
            child_lock_file.unlink(missing_ok=True)
            result_file_1.unlink(missing_ok=True)
            master_fd, slave_fd = pty.openpty()
            attrs = termios.tcgetattr(slave_fd)
            attrs[3] |= termios.ISIG
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
            proc = subprocess.Popen(
                [sys.executable, "-c", driver_code],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            try:
                # Wait until the child has actually started writing.
                end_w = time.monotonic() + 15.0
                while not started_marker.exists() and time.monotonic() < end_w:
                    with contextlib.suppress(OSError):
                        if select.select([master_fd], [], [], 0.05)[0]:
                            os.read(master_fd, 4096)
                assert started_marker.exists(), "writer child did not start in PTY"
                assert _is_lock_held(child_lock_file), "child lock not held after start"

                # Send FIRST Ctrl-C via PTY terminal driver!
                os.write(master_fd, b"\x03")
                time.sleep(0.3)

                if not send_second_ctrl_c:
                    # Child MUST still be alive after first Ctrl-C!
                    assert _is_lock_held(child_lock_file), (
                        "first Ctrl-C killed running child in PTY"
                    )
                    # Let running child complete cleanly.
                    release_gate.write_text("go", encoding="utf-8")
                    proc.wait(timeout=15.0)
                    assert result_file_1.exists()
                    return json.loads(result_file_1.read_text(encoding="utf-8"))

                # Send SECOND Ctrl-C via PTY terminal driver -> must stop child immediately
                # even though fake sudo ignores SIGTERM!
                os.write(master_fd, b"\x03")
                dead_by = time.monotonic() + 5.0
                while _is_lock_held(child_lock_file) and time.monotonic() < dead_by:
                    with contextlib.suppress(OSError):
                        if select.select([master_fd], [], [], 0.05)[0]:
                            os.read(master_fd, 4096)
                assert not _is_lock_held(child_lock_file), (
                    "second Ctrl-C did not stop running child through sudo"
                )
                proc.wait(timeout=10.0)
                assert result_file_1.exists()
                return json.loads(result_file_1.read_text(encoding="utf-8"))
            finally:
                os.close(master_fd)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

        # Case 1: first Ctrl-C finishes Pty One cleanly and never starts Pty Two!
        res_once = _run_in_pty(send_second_ctrl_c=False)
        assert res_once["exit_code"] == 130
        assert [w["station"] for w in res_once["written"]] == ["Pty One"]
        assert res_once["left_over"] == ["Pty Two"]

        # Case 2: second Ctrl-C stops Pty Two immediately!
        res_twice = _run_in_pty(send_second_ctrl_c=True)
        assert res_twice["exit_code"] == 130
        assert res_twice["written"] == []
        assert res_twice["left_over"] == ["Pty Two"]

    def test_m1_parallel_writes_do_not_copy_models_into_dev_shm(self, tmp_path: Path) -> None:
        """M1: concurrent stations copy zero model bytes into RAM staging dirs."""
        from _provision import disks, series, writer_child

        model_size = 2 * 1024 * 1024  # 2 MiB model blob
        built = build_test_slot_bundle(
            tmp_path / "bundle_src",
            model_blobs={"birdnet/big_model.bin": b"M" * model_size},
            include_rpi_eeprom=True,
        )
        model_cache = tmp_path / "model_cache"
        model_cache.mkdir()
        for rel_path, blob in built.model_blobs.items():
            dst = model_cache / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        from tests.unit._provision_fixtures import TEST_BCRYPT_HASH, write_test_ssh_pubkey

        cache_dir = tmp_path / "cache"
        ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "op.pub")
        batch_file = tmp_path / "batch.toml"
        batch_file.write_text(
            f'[batch]\nid = "m1-batch"\nbundle = "{built.bundle_path}"\n'
            f'bundle_sha256 = "{built.bundle_sha256}"\n'
            'group = "north"\nupdate_channel = "stable"\n\n'
            "[defaults]\nlatitude = 54.0\nlongitude = 10.0\n"
            'timezone = "Europe/Berlin"\nmicrophone_profile = "generic_usb"\n'
            'microphones_expected = 1\ngateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Ram One"\n\n'
            '[[stations]]\nname = "Ram Two"\n',
            encoding="utf-8",
        )
        helper = tmp_path / "helper.py"
        helper.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            f"print(json.dumps({{'user': 'op', 'password_hash': {TEST_BCRYPT_HASH!r}}}))\n",
            encoding="utf-8",
        )
        os.chmod(helper, 0o700)

        c1 = _make_sparse(tmp_path / "c1.raw")
        c2 = _make_sparse(tmp_path / "c2.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="M1-1", by_path="pci-m1-lun0")
        d2 = _disk_for_reader(c2, name="sdc", serial="M1-2", by_path="pci-m1-lun1")

        active_disks: list[Any] = []
        staged_sizes: list[int] = []
        barrier = threading.Barrier(2, timeout=15.0)
        lock = threading.Lock()
        now = {"t": 0.0}
        phase = {"p": 0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.02)
            now["t"] += 0.25
            with lock:
                if phase["p"] == 0:
                    active_disks[:] = [d1, d2]
                    phase["p"] = 1

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            # Both workers synchronize while both staging directories are live simultaneously!
            barrier.wait()
            data_dir = Path(plan.data_dir)
            total_staged = sum(f.stat().st_size for f in data_dir.rglob("*") if f.is_file())
            with lock:
                staged_sizes.append(total_staged)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res = series.write_many(
            batch_file,
            source="readers",
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert len(res.written) == 2
        assert len(staged_sizes) == 2
        # Neither station's RAM staging dir may hold the 2 MiB model copy!
        assert all(sz < 512 * 1024 for sz in staged_sizes), (
            f"staged data_dir unexpectedly holds model bytes: {staged_sizes}"
        )
        # Verify the model WAS written into the ext4 data partition on the real target medium!
        from silvasonic_layout import filesystems, table

        layout = table.parse_gpt(c1)
        data_part = next(p for p in layout.partitions if p.label == "data")
        target = filesystems.ext4_offset_target(c1, offset_bytes=data_part.start_lba * 512)
        proc = subprocess.run(
            ["debugfs", "-R", "cat /silvasonic/models/birdnet/big_model.bin", target],
            capture_output=True,
            check=True,
        )
        assert proc.stdout == b"M" * model_size
        assert disks.probe_existing_station_data(c1).station_id is not None

    def test_m2_one_failed_lsblk_poll_does_not_take_running_writes_down(
        self, tmp_path: Path
    ) -> None:
        """M2: transient DiskError from lsblk during a poll must not kill sibling writes."""
        from _provision import disks, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Survivor",)
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="M2-1", by_path="pci-m2-lun0")

        lock = threading.Lock()
        active_disks: list[Any] = []
        child_started = threading.Event()
        release_child = threading.Event()
        lsblk_fail_count = {"n": 0}
        now = {"t": 0.0}
        phase = {"p": 0}

        def _facts() -> list[Any]:
            with lock:
                if child_started.is_set() and lsblk_fail_count["n"] < 2:
                    lsblk_fail_count["n"] += 1
                    raise disks.DiskError("lsblk failed (exit 32)")
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.02)
            now["t"] += 0.25
            with lock:
                if phase["p"] == 0:
                    active_disks[:] = [d1]
                    phase["p"] = 1
                elif lsblk_fail_count["n"] >= 2 and not release_child.is_set():
                    release_child.set()

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            child_started.set()
            release_child.wait(timeout=15.0)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d1],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res = series.write_many(
            batch_file,
            source="readers",
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert lsblk_fail_count["n"] == 2
        assert res.exit_code == 0
        assert [w.station_name for w in res.written] == ["Survivor"]

    def test_m3_udev_by_path_link_appearing_later_never_double_claims_card(
        self, tmp_path: Path
    ) -> None:
        """M3: by-path symlink appearing after write starts must keep one reader & one claim."""
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Single Claim", "Must Not Claim")
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1_no_bypath = _disk_for_reader(c1, name="sdb", serial="M3-1", by_path="")
        d1_with_bypath = _disk_for_reader(
            c1, name="sdb", serial="M3-1", by_path="pci-0000:00:14.0-usb-0:2:1.0-scsi-0:0:0:0"
        )

        lock = threading.Lock()
        active_disks: list[Any] = []
        child_started = threading.Event()
        release_child = threading.Event()
        now = {"t": 0.0}
        phase = {"p": 0}
        polls_with_bypath = {"n": 0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.02)
            now["t"] += 0.25
            with lock:
                if phase["p"] == 0:
                    active_disks[:] = [d1_no_bypath]
                    phase["p"] = 1
                elif phase["p"] == 1 and child_started.is_set():
                    # udev creates the by-path symlink one poll later while write is active!
                    active_disks[:] = [d1_with_bypath]
                    phase["p"] = 2
                elif phase["p"] == 2:
                    polls_with_bypath["n"] += 1
                    if polls_with_bypath["n"] >= 3:
                        release_child.set()
                        phase["p"] = 3

        claimed_stations: list[str] = []

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            with lock:
                claimed_stations.append(plan.device_path)
            child_started.set()
            release_child.wait(timeout=15.0)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d1_with_bypath],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        json_buf = io.StringIO()
        res = series.write_many(
            batch_file,
            source="readers",
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            output_stream=json_buf,
            json_mode=True,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            stop_after_idle_polls=3,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert len(claimed_stations) == 1
        assert [w.station_name for w in res.written] == ["Single Claim"]
        assert res.written[0].slot == "Reader 1"
        assert res.left_over == ("Must Not Claim",)
        assert res.failed == ()

    def test_m4_pre_confirmation_card_is_named_and_system_disk_stays_silent(
        self, tmp_path: Path
    ) -> None:
        """M4: pre-existing reader card is named; system disk silent; post-confirm card taken."""
        from _provision import disks, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("After Confirm",)
        )
        pre_card = _make_sparse(tmp_path / "pre_card.raw")
        post_card = _make_sparse(tmp_path / "post_card.raw")
        pre_before = _read_head(pre_card, 512)

        sys_disk = disks.DiskInfo(
            name="nvme0n1",
            path="/dev/nvme0n1",
            real_path="/dev/nvme0n1",
            size_bytes=512 * 1024**3,
            tran="nvme",
            removable=False,
            disk_type="disk",
            model="Host NVMe",
            serial="HOST-1",
            mountpoints=("/",),
        )
        d_pre = _disk_for_reader(pre_card, name="sdb", serial="PRE-1", by_path="pci-m4-lun0")
        d_post = _disk_for_reader(post_card, name="sdc", serial="POST-1", by_path="pci-m4-lun1")

        lock = threading.Lock()
        active_disks: list[Any] = [sys_disk, d_pre]
        now = {"t": 0.0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sudo_validate() -> bool:
            # Card 2 is inserted AFTER answering 'y', while typing the sudo password!
            with lock:
                active_disks.append(d_post)
            return True

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        json_buf = io.StringIO()
        res = series.write_many(
            batch_file,
            source="readers",
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            sudo_session=series.SudoSession(
                enabled=True, validate_fn=_sudo_validate, refresh_fn=lambda: True
            ),
            child_runner=_child,
            output_stream=json_buf,
            json_mode=True,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: (time.sleep(0.02), now.__setitem__("t", now["t"] + 0.25))[1],
            install_sigint_handler=False,
            stop_after_idle_polls=3,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        # Pre-confirmation card left untouched AND named with its reader!
        assert _read_head(pre_card, 512) == pre_before
        assert any(r.reader_id == "pci-m4-lun0" for r in res.rejected), (
            f"pre-confirmation card was ignored silently: rejected={res.rejected}"
        )
        # System disk stayed completely silent!
        raw_out = json_buf.getvalue()
        assert "nvme0n1" not in raw_out
        assert not any("nvme0n1" in r.device_path for r in res.rejected)
        # Card inserted during sudo password prompt (after confirmation) WAS taken and written!
        assert [w.station_name for w in res.written] == ["After Confirm"]

    def test_m5_worker_exits_when_provision_dies_with_sudo_in_between(self, tmp_path: Path) -> None:
        """M5: real writer_child.py exits when provision dies even with sudo still alive."""
        worker_lock = tmp_path / "worker.lock"
        worker_ready = tmp_path / "worker.ready"
        worker_pid_file = tmp_path / "worker.pid"
        sudo_pid_file = tmp_path / "sudo.pid"

        # Stand-in sudo stays alive (30 s) even after provision dies, passing stdin pipe
        # through to the real writer_child.py CLI!
        fake_sudo = tmp_path / "sudo"
        fake_sudo.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, subprocess, sys, time\n"
            f"pathlib.Path({str(sudo_pid_file)!r}).write_text(str(os.getpid()))\n"
            "args = [a for a in sys.argv[1:] if a != '-n']\n"
            "p = subprocess.Popen(args)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        os.chmod(fake_sudo, 0o755)

        # Fake lsblk holds an exclusive flock while real writer_child.py --inspect runs it.
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_lsblk = fake_bin / "lsblk"
        fake_lsblk.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, pathlib, time\n"
            f"lfd = os.open({str(worker_lock)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(lfd, fcntl.LOCK_EX)\n"
            f"pathlib.Path({str(worker_pid_file)!r}).write_text(str(os.getppid()))\n"
            f"pathlib.Path({str(worker_ready)!r}).write_text('ready')\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        os.chmod(fake_lsblk, 0o755)
        shutil.copy2(fake_sudo, fake_bin / "sudo")

        # Parent invokes real writer.run_sudo_inspector (spawns sudo -> writer_child.py).
        parent_code = (
            "import pathlib, sys\n"
            f"sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
            "from _provision import writer\n"
            "writer.run_sudo_inspector(pathlib.Path('/dev/null'), sudo_non_interactive=True)\n"
        )
        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        parent = subprocess.Popen([sys.executable, "-c", parent_code], env=env)
        sudo_pid: int | None = None
        worker_pid: int | None = None
        try:
            wait_end = time.monotonic() + 10.0
            while not worker_ready.exists() and time.monotonic() < wait_end:
                time.sleep(0.02)
            assert worker_ready.exists(), "real writer_child.py did not start"
            assert _is_lock_held(worker_lock), "worker lock not held while running"
            worker_pid = int(worker_pid_file.read_text(encoding="utf-8").strip())
            sudo_pid = int(sudo_pid_file.read_text(encoding="utf-8").strip())

            # SIGKILL provision parent while stand-in sudo stays alive in between!
            parent.kill()
            parent.wait(timeout=5.0)

            dead_end = time.monotonic() + 3.0
            while _is_lock_held(worker_lock) and time.monotonic() < dead_end:
                time.sleep(0.02)
            assert not _is_lock_held(worker_lock), (
                f"real writer_child.py ({worker_pid}) outlived provision.py "
                f"with sudo ({sudo_pid}) in between"
            )
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5.0)
            for pid in (worker_pid, sudo_pid):
                if pid is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    def test_l1_series_loop_ends_at_deadline_even_with_hung_child(self, tmp_path: Path) -> None:
        """L1: write_many ends promptly at max_wait_s even when a worker child hangs."""
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Hung One",)
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="L1-1", by_path="pci-l1-lun0")

        hung_release = threading.Event()
        child_entered = threading.Event()
        now = {"t": 0.0}
        phase = {"p": 0}
        polls = {"n": 0}
        real_start = time.monotonic()

        def _facts() -> list[Any]:
            return [] if phase["p"] == 0 else [d1]

        def _sleep(_dt: float) -> None:
            if phase["p"] == 0:
                phase["p"] = 1
                return
            if not child_entered.is_set():
                if (time.monotonic() - real_start) > 30.0:
                    raise AssertionError(
                        "worker thread did not enter hung child within 30 s of real time"
                    )
                child_entered.wait(timeout=0.05)
                return
            polls["n"] += 1
            now["t"] += 1.0
            time.sleep(0.002)

        def _hung_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            child_entered.set()
            hung_release.wait(timeout=30.0)
            raise RuntimeError("hung child cancelled")

        try:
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
                child_runner=_hung_child,
                output_stream=io.StringIO(),
                is_tty=False,
                settle_s=0.0,
                poll_interval_s=1.0,
                monotonic=lambda: now["t"],
                sleep_fn=_sleep,
                install_sigint_handler=False,
                max_wait_s=50.0,
                max_polls=1000,
                _allow_sparse_file_for_tests=True,
            )
            assert child_entered.is_set()
            assert polls["n"] < 80, f"loop ran past deadline ({polls['n']} polls)"
            assert now["t"] < 80.0, f"loop ran past 80 clock seconds ({now['t']}s)"
            assert res.written == ()
        finally:
            hung_release.set()

    def test_l2_usb_board_paused_for_sudo_in_disk_mode_resumes_after_reauth(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: a USB board needing sudo re-auth while in disk mode resumes and finishes."""
        from _provision import series, writer, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Usb Reauth",)
        )
        usb_root = tmp_path / "sys_usb"
        ser = "10000000f00d0001"
        _make_usb_board(usb_root, "1-2.1", serial=ser, devnum="4")

        sd_path = _make_sparse(tmp_path / "sd.raw")
        lock = threading.Lock()
        active_disks: list[Any] = []
        now = {"t": 0.0}
        reauth_calls = {"n": 0}
        first_write_raised = {"done": False}

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            with lock:
                # Entering USB disk mode removes the 0a5c:2712 boot-mode node from sysfs!
                shutil.rmtree(usb_root / "1-2.1", ignore_errors=True)
                active_disks.append(
                    _disk_for_usb_port(sd_path, name="sdb", serial="UR1", usb_port="1-2.1")
                )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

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

        def _validate() -> bool:
            reauth_calls["n"] += 1
            return True

        sudo_sess = series.SudoSession(
            enabled=True,
            refresh_interval_s=3600.0,
            validate_fn=_validate,
            refresh_fn=lambda: True,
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
            sudo_session=sudo_sess,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=io.StringIO(),
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: (time.sleep(0.02), now.__setitem__("t", now["t"] + 0.1))[1],
            install_sigint_handler=False,
            stop_after_idle_polls=5,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert reauth_calls["n"] == 2
        assert [w.station_name for w in res.written] == ["Usb Reauth"]

    def test_l3_tty_display_truncates_long_lines_to_terminal_width(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: TTY display truncates every rendered line to fit within terminal columns."""
        from _provision import series

        monkeypatch.setattr(
            shutil, "get_terminal_size", lambda fallback=(80, 24): os.terminal_size((80, 24))
        )
        buf = io.StringIO()
        disp = series.SeriesDisplay(stream=buf, is_tty=True)
        disp.update_slot(
            slot="Reader 1",
            reader_id="pci-0000:00:14.0-usb-0:1:1.0-scsi-0:0:0:0",
            station="-",
            step="rejected",
            percent=None,
            detail="left untouched: existing Silvasonic station medium " + ("x" * 160),
            event_kind="rejected",
        )
        rendered = _strip_ansi(buf.getvalue())
        lines = [ln for ln in rendered.splitlines() if ln]
        assert lines
        assert all(len(ln) <= 80 for ln in lines), (
            f"line exceeded 80 cols: {[len(x) for x in lines]}"
        )

    def test_l4_json_stdout_contains_only_valid_json_lines(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """L4: write-many --json puts confirmation on stderr and ONLY JSON lines on stdout."""
        import provision
        from _provision import disks, series

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Json St",)
        )
        monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
        monkeypatch.setattr(disks, "read_disk_facts", lambda: [])
        real_write_many = series.write_many
        monkeypatch.setattr(
            series,
            "write_many",
            lambda bp, **kw: real_write_many(
                bp,
                install_sigint_handler=False,
                max_polls=20,
                _allow_sparse_file_for_tests=True,
                **kw,
            ),
        )
        rc = provision.main(
            [
                "write-many",
                str(batch_file),
                "--source",
                "readers",
                "--json",
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
                "--model-cache",
                str(model_cache),
                "--secret-cmd",
                str(helper),
            ]
        )
        assert rc == 1
        captured = capsys.readouterr()
        # stdout MUST contain zero non-JSON lines (the confirmation prompt went to stderr!).
        for line in captured.out.splitlines():
            if line.strip():
                json.loads(line)
        assert "Start series writing" in captured.err

    def test_l5_missing_tests_kill_all_five_gaps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L5: child D3 refusal, 2nd Ctrl-C real kill, keepalive, no recovery.dat, --count."""
        import provision
        from _provision import (
            batch,
            bundle_cache,
            disks,
            ledger,
            secrets,
            series,
            staging,
            writer,
            writer_child,
        )

        # (1) writer_child D3 refusal under O_EXCL when disk is non-blank!
        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path / "case1", station_names=("Child D3", "Count Two", "Count Three")
        )
        dirty = _make_sparse(tmp_path / "case1" / "dirty.raw")
        with dirty.open("r+b") as fh:
            fh.write(b"NOT-BLANK-DATA-BEFORE-OEXCL" + b"\x00" * 485)
        dirty_head = _read_head(dirty, 512)
        d_dirty = _disk_for_reader(dirty, name="sdb", serial="DIRTY-1", by_path="pci-l5-lun0")

        spec, _ = batch.parse_and_validate_batch(batch_file)
        assert spec is not None
        prepared = bundle_cache.prepare_bundle_and_models(
            spec.bundle_path,
            expected_sha256=spec.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_source_cache=model_cache,
        )
        gw = secrets.GatewayLoginSecret(user="operator", password_hash="$2b$12$" + "a" * 53)
        wifi_sec = secrets.WifiSecret(ssid="bench-ssid", psk="bench-passphrase-123456")
        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw,
            wifi=wifi_sec,
            existing_station_id=ledger.generate_uuid7(),
        ) as staged:
            plan = writer_child.WritePlan(
                device_path=d_dirty.path,
                expected_real_path=d_dirty.real_path,
                expected_model=d_dirty.model,
                expected_serial=d_dirty.serial,
                expected_size_bytes=d_dirty.size_bytes,
                expected_st_rdev=d_dirty.st_rdev,
                expected_st_ino=d_dirty.st_ino,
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
                readback_files=("identity/station-id",),
                require_series_blank_eligibility=True,
                series_source="readers",
            )
            with pytest.raises(disks.DiskRefusalError) as exc_d3:
                writer_child.execute_write_plan(
                    plan,
                    facts_reader=lambda: [d_dirty],
                    _allow_sparse_file_for_tests=True,
                )
            assert exc_d3.value.rule == disks.RULE_SERIES_ELIGIBILITY
        assert _read_head(dirty, 512) == dirty_head

        # (2) Second Ctrl-C actually terminates a real subprocess via series.py:1029!
        fake_bin_l5 = tmp_path / "case1" / "bin_l5"
        fake_bin_l5.mkdir()
        sub_lock = tmp_path / "case1" / "sub.lock"
        sub_ready = tmp_path / "case1" / "sub.ready"
        (fake_bin_l5 / "sudo").write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, pathlib, time\n"
            f"lfd = os.open({str(sub_lock)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(lfd, fcntl.LOCK_EX)\n"
            f"pathlib.Path({str(sub_ready)!r}).write_text('ready')\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        os.chmod(fake_bin_l5 / "sudo", 0o755)
        monkeypatch.setenv("PATH", f"{fake_bin_l5}:{os.environ.get('PATH', '')}")

        c_sub = _make_sparse(tmp_path / "case1" / "sub.raw")
        d_sub = _disk_for_reader(c_sub, name="sdc", serial="SUB-1", by_path="pci-l5-sub")
        sig_counts = [0]
        now_s = {"t": 0.0}
        phase_s = {"p": 0}

        def _sleep_sub(_dt: float) -> None:
            time.sleep(0.02)
            now_s["t"] += 0.25
            if phase_s["p"] == 0:
                phase_s["p"] = 1
            elif phase_s["p"] == 1 and sub_ready.exists():
                sig_counts[0] = 2
                phase_s["p"] = 2

        res_kill = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: [] if phase_s["p"] == 0 else [d_sub],
            confirm_fn=lambda _p: "y",
            child_runner=None,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now_s["t"],
            sleep_fn=_sleep_sub,
            install_sigint_handler=False,
            interrupt_counter=sig_counts,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res_kill.exit_code == 130
        assert sub_ready.exists()
        assert not _is_lock_held(sub_lock), "2nd Ctrl-C did not terminate running subprocess"

        # (3) SudoSession background keepalive actually fires refresh_fn and marks reauth!
        refreshed = threading.Event()
        refresh_calls = {"n": 0}

        def _refresh() -> bool:
            refresh_calls["n"] += 1
            if refresh_calls["n"] >= 2:
                refreshed.set()
                return False
            return True

        sess = series.SudoSession(
            enabled=True,
            refresh_interval_s=0.02,
            validate_fn=lambda: True,
            refresh_fn=_refresh,
        )
        assert sess.authenticate() is True
        sess.start_keepalive()
        try:
            assert refreshed.wait(timeout=3.0), "keepalive thread never called refresh_fn"
            time.sleep(0.05)
            assert sess.reauth_needed is True
        finally:
            sess.stop_keepalive()

        # (4) R9 bootloader-card WITHOUT recovery.dat (matching real rpi-eeprom 28.41)!
        built_no_dat = build_test_slot_bundle(
            tmp_path / "no_dat_bundle",
            include_rpi_eeprom=True,
            include_recovery_dat=False,
            rpi_eeprom_date="2026-02-01",
        )
        card_img = _make_sparse(tmp_path / "no_dat_card.raw", 512 * 1024 * 1024)
        d_card = _disk_for_reader(card_img, name="sdd", serial="CARD-ND", by_path="pci-l5-card")

        def _card_child(plan_path: Path, **kw: Any) -> writer_child.BootloaderCardResult:
            cplan = writer_child.load_bootloader_card_plan(plan_path)
            return writer_child.execute_bootloader_card_plan(
                cplan,
                facts_reader=lambda: [d_card],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        card_res = writer.write_bootloader_card(
            built_no_dat.bundle_path,
            device=card_img,
            keyring_path=built_no_dat.keyring_path,
            cache_dir=tmp_path / "no_dat_cache",
            facts_reader=lambda: [d_card],
            confirm_fn=lambda _p: "y",
            card_child_runner=_card_child,
            _allow_sparse_file_for_tests=True,
        )
        assert card_res.files_written == (
            "recovery.bin",
            "pieeprom.bin",
            "pieeprom.sig",
            "config.txt",
        )

        # (5) write-many --count 1 stops after 1 station and leaves 2 in left_over (CLI)!
        c_cnt1 = _make_sparse(tmp_path / "case1" / "cnt1.raw")
        c_cnt2 = _make_sparse(tmp_path / "case1" / "cnt2.raw")
        d_cnt1 = _disk_for_reader(c_cnt1, name="sde", serial="CNT-1", by_path="pci-l5-cnt1")
        d_cnt2 = _disk_for_reader(c_cnt2, name="sdf", serial="CNT-2", by_path="pci-l5-cnt2")
        cnt_phase = {"p": 0}
        cnt_now = {"t": 0.0}

        def _cnt_child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: [d_cnt1, d_cnt2],
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        out_cnt = io.StringIO()
        real_wm = series.write_many
        monkeypatch.setattr(
            series,
            "write_many",
            lambda bp, **kw: real_wm(
                bp,
                facts_reader=lambda: [] if cnt_phase["p"] == 0 else [d_cnt1, d_cnt2],
                confirm_fn=lambda _p: "y",
                child_runner=_cnt_child,
                output_stream=out_cnt,
                is_tty=False,
                poll_interval_s=0.0,
                monotonic=lambda: cnt_now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.02),
                    cnt_phase.__setitem__("p", cnt_phase["p"] + 1),
                    cnt_now.__setitem__("t", cnt_now["t"] + 0.25),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
                **kw,
            ),
        )
        rc_cnt = provision.main(
            [
                "write-many",
                str(batch_file),
                "--source",
                "readers",
                "--count",
                "1",
                "--parallel",
                "2",
                "--json",
                "--keyring",
                str(built.keyring_path),
                "--cache-dir",
                str(cache_dir),
                "--model-cache",
                str(model_cache),
                "--secret-cmd",
                str(helper),
            ]
        )
        assert rc_cnt == 0
        summary_ev = [json.loads(ln) for ln in out_cnt.getvalue().splitlines() if ln.strip()][-1]
        assert summary_ev["event"] == "summary"
        assert len(summary_ev["written"]) == 1
        assert len(summary_ev["left_over"]) == 2

    def test_l6_reader_mb_per_s_uses_image_write_time_not_total_wall_time(
        self, tmp_path: Path
    ) -> None:
        """L6: mb_per_s_by_reader measures image write speed (images_bytes / images_seconds)."""
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Speed One",)
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="L6-1", by_path="pci-l6-lun0")
        now = {"t": 0.0}
        phase = {"p": 0}

        def _fake_child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            # Simulate 60 s of non-write overhead (registration, replug, read-back) vs 2.0 s of
            # pure image writing for 40 MB of images (steps store write+readback = 2x image bytes)!
            now["t"] += 60.0
            return writer_child.WriteResult(
                gpt_guid="11111111-1111-4111-8111-111111111111",
                total_bytes=100_000_000,
                total_seconds=50.0,
                steps=(
                    writer_child.StepTiming("boot-a", 10_000_000, 0.5),
                    writer_child.StepTiming("root-a", 30_000_000, 0.5),
                    writer_child.StepTiming("boot-b", 10_000_000, 0.5),
                    writer_child.StepTiming("root-b", 30_000_000, 0.5),
                ),
                images_seconds=2.0,
                readback_seconds=10.0,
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
            child_runner=_fake_child,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: (
                time.sleep(0.02),
                phase.__setitem__("p", phase["p"] + 1),
                now.__setitem__("t", now["t"] + 0.1),
            )[0],
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert len(res.written) == 1
        # Must reflect ~20.0 MB/s (40 MB / 2.0 s), NOT 100 MB / 60 s (~1.67 MB/s)!
        assert res.mb_per_s_by_reader["Reader 1"] == pytest.approx(20.0, rel=0.05)
        assert res.written[0].mb_per_s == pytest.approx(20.0, rel=0.05)
