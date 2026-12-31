"""Unit tests for bounded waits, stagnant-clock guards, round caps, and child deathsig (R12).

Verifies that every wait loop in ``deploy/provision/_provision/`` ends promptly
on deadline, stop flag, frozen clock + unchanging inputs, or explicit ``max_polls``
cap, and that a ``writer_child`` worker process exits automatically when its
parent dies (Linux ``PR_SET_PDEATHSIG``).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_ROOT = REPO_ROOT / "deploy" / "provision"
if str(PROVISION_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVISION_ROOT))

from tests.unit.test_provision_mass_readers import _setup_batch  # noqa: E402
from tests.unit.test_provision_mass_usb import _setup_usb_series_env  # noqa: E402


@pytest.mark.unit
class TestBoundedWaitsR12:
    """R12: no endless wait under frozen clocks, unchanging inputs, or parent exit."""

    def test_wait_for_rpiboot_board_ends_on_frozen_clock_stop_flag_and_max_polls(
        self, tmp_path: Path
    ) -> None:
        from _provision import bootloader, poll

        usb_root = tmp_path / "sys_usb"
        usb_root.mkdir()

        # 1. Frozen clock + empty sysfs ends cleanly with timeout error (stagnant guard < 200).
        with pytest.raises(bootloader.BootloaderError, match="no Raspberry Pi 5 found"):
            bootloader.wait_for_rpiboot_board(
                sys_usb_root=usb_root,
                timeout_s=60.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                max_polls=200,
            )

        # 2. Stop flag ends immediately before any sleep.
        sleeps = 0

        def _count_sleep(_dt: float) -> None:
            nonlocal sleeps
            sleeps += 1

        with pytest.raises(bootloader.BootloaderInterruptedError):
            bootloader.wait_for_rpiboot_board(
                sys_usb_root=usb_root,
                timeout_s=60.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=_count_sleep,
                stop_check=lambda: True,
            )
        assert sleeps == 0

        # 3. Explicit max_polls fails fast with PollCapExceededError.
        with pytest.raises(poll.PollCapExceededError):
            bootloader.wait_for_rpiboot_board(
                sys_usb_root=usb_root,
                timeout_s=60.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                max_polls=3,
            )

    def test_wait_for_board_replug_ends_on_frozen_clock_and_max_polls(self, tmp_path: Path) -> None:
        from _provision import bootloader, poll

        usb_root = tmp_path / "sys_usb"
        usb_root.mkdir()
        board = bootloader.UsbBootBoard(
            usb_port="1-1.1",
            serial="10000000aaaa1111",
            devnum="2",
        )

        # Frozen clock + board never returning ends cleanly via stagnant-clock guard (< 200).
        with pytest.raises(bootloader.BootloaderError, match="did not return"):
            bootloader.wait_for_board_replug(
                board,
                sys_usb_root=usb_root,
                timeout_s=120.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                max_polls=200,
            )

        # Explicit max_polls cap fails fast.
        with pytest.raises(poll.PollCapExceededError):
            bootloader.wait_for_board_replug(
                board,
                sys_usb_root=usb_root,
                timeout_s=120.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                max_polls=4,
            )

    def test_wait_for_new_disk_ends_on_frozen_clock_stop_flag_and_max_polls(self) -> None:
        from _provision import disks, poll

        # 1. Frozen clock + unchanging empty disk list ends cleanly with [] (stagnant < 200).
        res = disks.wait_for_new_disk(
            [],
            facts_reader=lambda: [],
            timeout_s=60.0,
            settle_s=2.0,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            max_polls=200,
        )
        assert res == []

        # 2. Stop flag ends immediately.
        res_stop = disks.wait_for_new_disk(
            [],
            facts_reader=lambda: [],
            timeout_s=60.0,
            settle_s=2.0,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            stop_check=lambda: True,
        )
        assert res_stop == []

        # 3. Explicit max_polls fails fast.
        with pytest.raises(poll.PollCapExceededError):
            disks.wait_for_new_disk(
                [],
                facts_reader=lambda: [],
                timeout_s=60.0,
                settle_s=2.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                max_polls=3,
            )

    def test_follow_loops_end_on_frozen_clock_and_max_polls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import ledger, lifecycle, poll

        built, _cache, _mc, batch_file, _helper, _gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Stuck One",), with_fleet=True
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        sid = ledger.generate_uuid7()
        ledger.record_write_completed(
            lp,
            batch_id="usb-batch",
            station_id=sid,
            name="Stuck One",
            host="silvasonic-stuck-one",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(model="SD", size_bytes=64 * 1024**3, serial="S"),
            token_id=ledger.generate_uuid7(),
            token_prefix="sft_abcd",
            token_status="minted",
        )

        def _never_ready(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 503, {}, b"{}"

        # 1. Single-station follow with frozen clock -> clean timeout (stagnant guard < 200).
        res1 = lifecycle.follow_station_first_boot(
            station_name="Stuck One",
            station_id=sid,
            host="silvasonic-stuck-one",
            written_at="2026-12-30T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_never_ready,
            timeout_s=1800.0,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            install_sigint_handler=False,
            max_polls=200,
        )
        assert res1.outcome == "timeout"

        # 2. Single-station follow with explicit max_polls -> PollCapExceededError.
        with pytest.raises(poll.PollCapExceededError):
            lifecycle.follow_station_first_boot(
                station_name="Stuck One",
                station_id=sid,
                host="silvasonic-stuck-one",
                written_at="2026-12-30T00:00:00Z",
                fleet_url="https://fleet.example.invalid",
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_never_ready,
                timeout_s=1800.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                install_sigint_handler=False,
                max_polls=3,
            )

        # 3. Batch follow with frozen clock -> clean timeout (stagnant guard < 200).
        res_batch = lifecycle.follow_batch_first_boots(
            batch_file,
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_never_ready,
            timeout_s=1800.0,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            install_sigint_handler=False,
            max_polls=200,
        )
        assert res_batch.outcome == "timeout"

        # 4. Batch follow with explicit max_polls -> PollCapExceededError.
        with pytest.raises(poll.PollCapExceededError):
            lifecycle.follow_batch_first_boots(
                batch_file,
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_never_ready,
                timeout_s=1800.0,
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                install_sigint_handler=False,
                max_polls=3,
            )

    def test_series_loops_end_on_frozen_clock_deadline_stop_flag_and_max_polls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import poll, series

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Idle One",)
        )

        # 1. Readers write_many with frozen clock + empty disk list ends cleanly (< 200).
        res_r = series.write_many(
            batch_file,
            source="readers",
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: [],
            confirm_fn=lambda _p: "y",
            poll_interval_s=0.0,
            output_stream=None,
            is_tty=False,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            install_sigint_handler=False,
            max_polls=200,
            _allow_sparse_file_for_tests=True,
        )
        assert len(res_r.written) == 0
        assert res_r.left_over == ("Idle One",)

        # 2. Readers write_many with explicit max_polls fails fast.
        with pytest.raises(poll.PollCapExceededError):
            series.write_many(
                batch_file,
                source="readers",
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                confirm_fn=lambda _p: "y",
                poll_interval_s=0.0,
                monotonic=lambda: 0.0,
                sleep_fn=lambda _dt: None,
                install_sigint_handler=False,
                max_polls=3,
                _allow_sparse_file_for_tests=True,
            )

        # 3. USB write_many and flash_bootloaders_many with frozen clock + empty sysfs end cleanly.
        usb_dir = tmp_path / "usb_case"
        usb_dir.mkdir()
        built_u, cache_u, mc_u, batch_u, helper_u, gadget_u = _setup_usb_series_env(
            usb_dir, monkeypatch, station_names=("Usb Idle",)
        )
        empty_sys_usb = usb_dir / "empty_sys_usb"
        empty_sys_usb.mkdir()

        res_u = series.write_many(
            batch_u,
            source="usb",
            gadget_dir=gadget_u,
            keyring_path=built_u.keyring_path,
            cache_dir=cache_u,
            model_cache=mc_u,
            secret_command=[str(helper_u)],
            facts_reader=lambda: [],
            confirm_fn=lambda _p: "y",
            sys_usb_root=empty_sys_usb,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            install_sigint_handler=False,
            max_polls=200,
            _allow_sparse_file_for_tests=True,
        )
        assert len(res_u.written) == 0

        sudo_ok = series.SudoSession(
            enabled=True, validate_fn=lambda: True, refresh_fn=lambda: True
        )
        res_bl = series.flash_bootloaders_many(
            batch_u,
            count=1,
            keyring_path=built_u.keyring_path,
            cache_dir=cache_u,
            sys_usb_root=empty_sys_usb,
            sudo_session=sudo_ok,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=lambda _dt: None,
            install_sigint_handler=False,
            max_polls=200,
        )
        assert len(res_bl.boards) == 0

        # 4. Stop flag ends flash_bootloaders_many before sleeping.
        sleeps = 0

        def _sleep_count(_dt: float) -> None:
            nonlocal sleeps
            sleeps += 1

        res_stop = series.flash_bootloaders_many(
            batch_u,
            count=1,
            keyring_path=built_u.keyring_path,
            cache_dir=cache_u,
            sys_usb_root=empty_sys_usb,
            sudo_session=sudo_ok,
            poll_interval_s=0.0,
            monotonic=lambda: 0.0,
            sleep_fn=_sleep_count,
            install_sigint_handler=False,
            stop_check=lambda: True,
        )
        assert sleeps == 0
        assert len(res_stop.boards) == 0

    def test_writer_child_worker_exits_when_parent_dies_r12(self, tmp_path: Path) -> None:
        """Real subprocess test: Linux PR_SET_PDEATHSIG ends worker when parent dies."""
        if sys.platform != "linux":
            pytest.skip("PR_SET_PDEATHSIG is Linux-specific")

        pid_file = tmp_path / "child.pid"
        # Intermediate parent spawns a worker that calls writer_child.install_parent_death_signal()
        # and then sleeps; we SIGKILL the intermediate parent and assert the worker dies promptly.
        child_code = (
            "import pathlib, sys, time; "
            f"sys.path.insert(0, {str(PROVISION_ROOT)!r}); "
            "from _provision import writer_child; "
            "ok = writer_child.install_parent_death_signal(); "
            "assert ok; "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(__import__('os').getpid())); "
            "time.sleep(60)"
        )
        parent_code = (
            "import subprocess, sys, time; "
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
            "time.sleep(60)"
        )
        parent_proc = subprocess.Popen([sys.executable, "-c", parent_code])
        try:
            # Wait up to 15 s for worker PID file to appear.
            wait_end = time.monotonic() + 15.0
            while not pid_file.exists() and time.monotonic() < wait_end:
                time.sleep(0.02)
            assert pid_file.exists(), "worker did not start in time"
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            # Kill parent immediately with SIGKILL -> kernel sends SIGTERM to worker!
            parent_proc.kill()
            parent_proc.wait(timeout=5.0)

            gone = False
            dead_end = time.monotonic() + 10.0
            while time.monotonic() < dead_end:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    gone = True
                    break
                # A terminated child awaiting reap by a subreaper/PID 1 is a zombie ('Z').
                try:
                    stat_txt = Path(f"/proc/{child_pid}/stat").read_text(encoding="ascii")
                    state = stat_txt.rsplit(")", 1)[1].split()[0]
                    if state in {"Z", "X"}:
                        gone = True
                        break
                except OSError, IndexError:
                    gone = True
                    break
                time.sleep(0.02)
            if not gone:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(child_pid, signal.SIGKILL)
            assert gone, f"worker process {child_pid} survived its parent's death"
        finally:
            if parent_proc.poll() is None:
                parent_proc.kill()
                parent_proc.wait(timeout=5.0)
