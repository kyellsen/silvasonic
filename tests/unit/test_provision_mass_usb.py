"""Unit tests for USB-C series (``write-many --source usb``), ``bootloader``, and batch follow."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import (
    TEST_BCRYPT_HASH,
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
PROVISION_DIR = REPO_ROOT / "deploy" / "provision"
LAYOUT_DIR = REPO_ROOT / "deploy" / "layout"
for _p in (PROVISION_DIR, LAYOUT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

_DISK_64GB = 64 * 1000**3


def _make_sparse(path: Path, size_bytes: int = _DISK_64GB) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    return path


def _read_head(path: Path, nbytes: int = 512) -> bytes:
    with path.open("rb") as fh:
        return fh.read(nbytes)


def _make_usb_board(
    sys_usb_root: Path,
    port: str,
    *,
    serial: str,
    devnum: str = "10",
    speed: str = "480",
) -> None:
    d = sys_usb_root / port
    d.mkdir(parents=True, exist_ok=True)
    (d / "idVendor").write_text("0a5c\n", encoding="ascii")
    (d / "idProduct").write_text("2712\n", encoding="ascii")
    (d / "serial").write_text(f"{serial}\n", encoding="ascii")
    (d / "devnum").write_text(f"{devnum}\n", encoding="ascii")
    (d / "speed").write_text(f"{speed}\n", encoding="ascii")


def _disk_for_usb_port(
    path: Path,
    *,
    name: str,
    serial: str,
    usb_port: str,
) -> Any:
    from _provision import disks

    st = path.stat()
    return disks.DiskInfo(
        name=name,
        path=str(path),
        real_path=os.path.realpath(str(path)),
        size_bytes=st.st_size,
        tran="usb",
        removable=True,
        disk_type="disk",
        model="Pi 5 Gadget",
        serial=serial,
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
        usb_port=usb_port,
        usb_speed="480 Mb/s (USB 2.0)",
    )


def _setup_usb_series_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    station_names: tuple[str, ...] = ("Pine One", "Oak Two"),
    with_fleet: bool = False,
) -> tuple[Any, Path, Path, Path, Path, Path]:
    from _provision import disks

    built = build_test_slot_bundle(
        tmp_path / "bundle_src",
        include_rpi_eeprom=True,
        rpi_eeprom_date="2026-01-15",
    )
    model_cache = tmp_path / "model_cache"
    model_cache.mkdir(parents=True, exist_ok=True)
    for rel_path, blob in built.model_blobs.items():
        dest = model_cache / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)

    cache_dir = tmp_path / "cache"
    ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "operator.pub")
    batch_file = tmp_path / "usb-batch.toml"
    fleet_line = 'fleet_url = "https://fleet.example.invalid"\n' if with_fleet else ""
    st_blocks = "\n".join(f'[[stations]]\nname = "{n}"\n' for n in station_names)
    batch_file.write_text(
        f'[batch]\nid = "usb-batch"\nbundle = "{built.bundle_path}"\n'
        f'bundle_sha256 = "{built.bundle_sha256}"\n{fleet_line}'
        'group = "north"\nupdate_channel = "stable"\n\n'
        "[defaults]\n"
        "latitude = 54.0\nlongitude = 10.0\n"
        'timezone = "Europe/Berlin"\n'
        'microphone_profile = "generic_usb"\nmicrophones_expected = 1\n'
        'gateway_login = "bench-gateway"\n'
        f'ssh_keys = ["{ssh_pub}"]\n\n'
        f"{st_blocks}",
        encoding="utf-8",
    )
    helper = tmp_path / "secret_helper.py"
    helper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if sys.argv[1] == 'gateway_login':\n"
        f"    print(json.dumps({{'user': 'operator', 'password_hash': {TEST_BCRYPT_HASH!r}}}))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    os.chmod(helper, 0o700)

    fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
    gadget.mkdir(parents=True)
    real_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda n: str(fake_bin) if n == "rpiboot" else real_which(n)
    )
    return built, cache_dir, model_cache, batch_file, helper, gadget


class TestUsbSeriesR0AndBootloaderD3a:
    """R0 & D3a: USB series with replug keeping station, rejections, follow, and bootloader."""

    def test_usb_series_replug_keeps_station_while_sibling_writes_and_follows_batch_r0(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import bootloader, bundle_cache, series, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Pine One", "Oak Two"), with_fleet=True
        )
        usb_root = tmp_path / "sys_usb"
        serial_1 = "10000000aaa11111"  # Needs bootloader flash + replug!
        serial_2 = "10000000bbb22222"  # Already has current bootloader in cache!
        _make_usb_board(usb_root, "1-2.1", serial=serial_1, devnum="10")
        _make_usb_board(usb_root, "1-2.2", serial=serial_2, devnum="12")

        # Pre-seed serial_2 in bootloaders.json so serial_2 skips bootloader & replug.
        prepared = bundle_cache.prepare_bundle_and_models(
            built.bundle_path,
            expected_sha256=built.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_source_cache=model_cache,
        )
        bl_meta = series._compute_bundle_bootloader_sha(
            prepared.root_img_path,
            bootloader_config_path=bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
            python_runner=series.run_clean_subprocess,
            redactor=series.SecretRedactor(),
        )
        assert bl_meta is not None
        bl_cache = bootloader.default_bootloader_cache_path(cache_dir)
        bootloader.record_board_bootloader(
            bl_cache, serial=serial_2, sha256=bl_meta[1], date=bl_meta[0]
        )

        d1_path = _make_sparse(tmp_path / "pi1_card.raw")
        d2_path = _make_sparse(tmp_path / "pi2_card.raw")
        disk1 = _disk_for_usb_port(d1_path, name="sdb", serial="PI1-SD", usb_port="1-2.1")
        disk2 = _disk_for_usb_port(d2_path, name="sdc", serial="PI2-SD", usb_port="1-2.2")

        lock = threading.Lock()
        active_disks: list[Any] = []
        board2_finished = threading.Event()
        board1_flashed = threading.Event()
        board1_replugged = {"done": False}
        now = {"t": 0.0}

        def _rpiboot_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            i_idx = cmd.index("-i")
            ser = cmd[i_idx + 1]
            if "-j" in cmd:
                # Bootloader flash for serial_1: write SUCCESS metadata and remove sysfs entry.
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
                    if (usb_root / "1-2.1").exists():
                        shutil.rmtree(usb_root / "1-2.1")
                    board1_flashed.set()
            else:
                with lock:
                    if ser == serial_1:
                        active_disks.append(disk1)
                    elif ser == serial_2:
                        active_disks.append(disk2)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            res = writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )
            if plan.device_path == str(d2_path):
                board2_finished.set()
            return res

        def _sleep(_dt: float) -> None:
            time.sleep(0.02)
            now["t"] += 0.02
            # Only replug board 1 AFTER board 2 has COMPLETELY finished writing!
            # Proves board 1 kept its station across replug while board 2 went on!
            with lock:
                if (
                    board1_flashed.is_set()
                    and board2_finished.is_set()
                    and not board1_replugged["done"]
                ):
                    board1_replugged["done"] = True
                    _make_usb_board(usb_root, "1-2.1", serial=serial_1, devnum="15")

        # Fake fleet server supporting registration, token minting, and batch first-boot follow.
        registered: dict[str, dict[str, Any]] = {}
        follow_polls = {"n": 0}

        def _fleet_transport(
            method: str,
            url: str,
            _headers: Mapping[str, str],
            body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            if method == "PUT" and "/api/v1/stations/" in url:
                sid = url.rsplit("/", 1)[-1]
                doc = json.loads((body or b"{}").decode("utf-8"))
                registered[sid] = {"id": sid, "name": doc["name"], "lifecycle": "prepared"}
                return 201, {}, json.dumps(registered[sid]).encode("utf-8")
            if method == "GET" and "/api/v1/station-tokens" in url:
                return 200, {}, json.dumps({"items": []}).encode("utf-8")
            if method == "POST" and "/api/v1/station-tokens" in url:
                sid = json.loads((body or b"{}").decode("utf-8"))["station_id"]
                tok_id = "00000000-0000-7000-8000-" + sid[-12:]
                return (
                    201,
                    {},
                    json.dumps(
                        {
                            "id": tok_id,
                            "station_id": sid,
                            "token": f"sft_testtok_{sid[-8:]}_secretvalue",
                            "token_prefix": "sft_testtok",
                        }
                    ).encode("utf-8"),
                )
            if method == "GET" and "/api/v1/stations" in url:
                follow_polls["n"] += 1
                out_list = []
                for sid, info in registered.items():
                    if follow_polls["n"] == 1:
                        out_list.append(
                            {
                                "id": sid,
                                "name": info["name"],
                                "lifecycle": "prepared",
                                "last_report_at": None,
                                "report": None,
                            }
                        )
                    else:
                        out_list.append(
                            {
                                "id": sid,
                                "name": info["name"],
                                "lifecycle": "prepared",
                                "last_report_at": "2099-01-01T00:05:00Z",
                                "report": {
                                    "station": {
                                        "software": {
                                            "version": built.release,
                                            "slot": {"booted": "b", "accepted": True},
                                        }
                                    },
                                    "status": {
                                        "recording": {"recording_count": 1, "expected_count": 1}
                                    },
                                    "microphones": [],
                                },
                            }
                        )
                return 200, {}, json.dumps({"items": out_list}).encode("utf-8")
            raise AssertionError(f"unexpected fleet request: {method} {url}")

        json_buf = io.StringIO()
        res = series.write_many(
            batch_file,
            source="usb",
            parallel=2,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            fleet_admin_url="https://fleet-admin.example.invalid",
            fleet_transport=_fleet_transport,
            facts_reader=_facts,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            rpiboot_runner=_rpiboot_runner,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            json_mode=True,
            output_stream=json_buf,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=2000,
            follow_poll_interval_s=1.0,
            _allow_sparse_file_for_tests=True,
        )

        assert res.exit_code == 0
        assert len(res.written) == 2
        assert res.left_over == ()
        # Board 1 (serial_1, port 1-2.1) claimed Pine One BEFORE replug and KEPT it!
        by_suffix = {w.board_serial_suffix: w for w in res.written}
        assert by_suffix["a11111"].station_name == "Pine One"
        assert by_suffix["b22222"].station_name == "Oak Two"
        # Output emits "unplug: <station>, …<short_id>".
        events = [json.loads(ln) for ln in json_buf.getvalue().splitlines() if ln.strip()]
        fin_msgs = [e["message"] for e in events if e["event"] == "finished"]
        assert any(m.startswith("unplug: Pine One, …") for m in fin_msgs)
        assert any(m.startswith("unplug: Oak Two, …") for m in fin_msgs)
        # Whole-batch first-boot follow ran after the last station and saw both accepted!
        assert res.follow_result is not None
        assert res.follow_result.outcome == "accepted"
        assert len(res.follow_result.stations) == 2
        assert all(s.outcome == "accepted" for s in res.follow_result.stations)

    def test_usb_series_rejects_two_media_zero_media_and_nonblank_and_never_retakes_finished_board(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Good Station", "Second Station")
        )
        usb_root = tmp_path / "sys_usb"
        ser_two = "10000000cccc0001"  # Exposes 2 media (SD + NVMe)
        ser_none = "10000000cccc0002"  # Exposes 0 media
        ser_dirty = "10000000cccc0003"  # Exposes non-blank medium
        ser_good = "10000000cccc0004"  # Exposes 1 blank medium

        _make_usb_board(usb_root, "1-3.1", serial=ser_two)
        _make_usb_board(usb_root, "1-3.2", serial=ser_none)
        _make_usb_board(usb_root, "1-3.3", serial=ser_dirty)
        _make_usb_board(usb_root, "1-3.4", serial=ser_good)

        sd_two_a = _make_sparse(tmp_path / "two_a.raw")
        sd_two_b = _make_sparse(tmp_path / "two_b.raw")
        sd_dirty = _make_sparse(tmp_path / "dirty.raw")
        with sd_dirty.open("r+b") as fh:
            fh.write(b"EXISTING-NONBLANK-DATA" + b"\x00" * 490)
        dirty_before = _read_head(sd_dirty, 512)
        sd_good = _make_sparse(tmp_path / "good.raw")

        lock = threading.Lock()
        active_disks: list[Any] = []
        now = {"t": 0.0}
        good_disk_appeared = threading.Event()
        good_done = threading.Event()
        real_start = time.monotonic()

        def _rpiboot_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            ser = cmd[cmd.index("-i") + 1]
            with lock:
                if ser == ser_two:
                    active_disks.append(
                        _disk_for_usb_port(sd_two_a, name="sdb", serial="T1", usb_port="1-3.1")
                    )
                    active_disks.append(
                        _disk_for_usb_port(sd_two_b, name="sdc", serial="T2", usb_port="1-3.1")
                    )
                elif ser == ser_dirty:
                    active_disks.append(
                        _disk_for_usb_port(sd_dirty, name="sdd", serial="D1", usb_port="1-3.3")
                    )
                elif ser == ser_good:
                    active_disks.append(
                        _disk_for_usb_port(sd_good, name="sde", serial="G1", usb_port="1-3.4")
                    )
                    good_disk_appeared.set()
                # ser_none appends nothing -> 0 media!
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            res = writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )
            good_done.set()
            return res

        reconnected = {"done": False}

        def _sleep(_dt: float) -> None:
            if not good_disk_appeared.is_set():
                if (time.monotonic() - real_start) > 30.0:
                    raise AssertionError(
                        "good USB board did not reach rpiboot within 30 s of real time"
                    )
                good_disk_appeared.wait(timeout=0.02)
                return
            time.sleep(0.02)
            now["t"] += 0.25
            # Reconnect ser_good on another USB port after finishing -> MUST NOT be taken again!
            with lock:
                if good_done.is_set() and not reconnected["done"]:
                    reconnected["done"] = True
                    shutil.rmtree(usb_root / "1-3.4")
                    _make_usb_board(usb_root, "1-9.9", serial=ser_good, devnum="99")

        res = series.write_many(
            batch_file,
            source="usb",
            parallel=4,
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
            rpiboot_runner=_rpiboot_runner,
            sys_usb_root=usb_root,
            usb_disk_timeout_s=2.0,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=io.StringIO(),
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=2000,
            stop_after_idle_polls=3,
            _allow_sparse_file_for_tests=True,
        )

        # Only ser_good wrote 1 station (never taken again even after moving to port 1-9.9!).
        assert len(res.written) == 1
        assert res.written[0].board_serial_suffix == "cc0004"
        assert len(res.left_over) == 1
        # All 3 invalid boards were rejected, named with their port, and left completely untouched!
        assert _read_head(sd_dirty, 512) == dirty_before
        rejected_ports = {r.reader_id for r in res.rejected}
        assert rejected_ports == {"1-3.1", "1-3.2", "1-3.3"}
        reasons_by_port = {r.reader_id: r.reason.lower() for r in res.rejected}
        assert "two or more media" in reasons_by_port["1-3.1"]
        assert "no medium" in reasons_by_port["1-3.2"]
        assert "not blank" in reasons_by_port["1-3.3"]

    def test_bootloader_command_flashes_multiple_boards_and_records_cache_d3a(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import bootloader, series

        built, cache_dir, _mc, batch_file, _helper, _gadget = _setup_usb_series_env(
            tmp_path, monkeypatch
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-1.1", serial="10000000dddd0001")
        _make_usb_board(usb_root, "1-1.2", serial="10000000dddd0002")

        flashed_serials: list[str] = []
        lock = threading.Lock()
        now = {"t": 0.0}

        def _rpiboot_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            assert "-n" in cmd  # Uses sudo -n inside series!
            ser = cmd[cmd.index("-i") + 1]
            d_idx = cmd.index("-d")
            j_idx = cmd.index("-j")
            sha = hashlib.sha256((Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()).hexdigest()
            (Path(cmd[j_idx + 1]) / f"{ser}.json").write_text(
                json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                encoding="utf-8",
            )
            with lock:
                flashed_serials.append(ser)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        sudo_ok = series.SudoSession(
            enabled=True, validate_fn=lambda: True, refresh_fn=lambda: True
        )
        json_buf = io.StringIO()
        # Works on a batch TOML file (with --count 2)!
        res = series.flash_bootloaders_many(
            batch_file,
            count=2,
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            sys_usb_root=usb_root,
            rpiboot_runner=_rpiboot_runner,
            sudo_session=sudo_ok,
            json_mode=True,
            output_stream=json_buf,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: time.sleep(0.02),
            install_sigint_handler=False,
            max_polls=2000,
        )
        assert res.exit_code == 0
        assert res.total_recorded_boards == 2
        assert sorted(flashed_serials) == ["10000000dddd0001", "10000000dddd0002"]
        bl_cache = bootloader.default_bootloader_cache_path(cache_dir)
        assert bootloader.count_boards_with_bootloader(bl_cache, sha256=res.bootloader_sha256) == 2

        # Second run directly on the .slot.tar bundle skips already-current boards without flashing!
        flashed_serials.clear()
        res2 = series.flash_bootloaders_many(
            built.bundle_path,
            count=2,
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            sys_usb_root=usb_root,
            rpiboot_runner=_rpiboot_runner,
            sudo_session=sudo_ok,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=lambda _dt: time.sleep(0.02),
            install_sigint_handler=False,
            max_polls=2000,
        )
        assert res2.exit_code == 0
        assert flashed_serials == []
        assert all(b.status == "already_current" for b in res2.boards)

    def test_status_follow_whole_batch_cli_r0(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import provision
        from _provision import ledger, lifecycle

        built, _cache, _mc, batch_file, _helper, _gadget = _setup_usb_series_env(
            tmp_path, monkeypatch, station_names=("Follow A", "Follow B"), with_fleet=True
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        sid_a = ledger.generate_uuid7()
        sid_b = ledger.generate_uuid7()
        for sid, name, host in (
            (sid_a, "Follow A", "silvasonic-follow-a"),
            (sid_b, "Follow B", "silvasonic-follow-b"),
        ):
            ledger.record_write_completed(
                lp,
                batch_id="usb-batch",
                station_id=sid,
                name=name,
                host=host,
                bundle_release=built.release,
                bundle_sha256=built.bundle_sha256,
                medium=ledger.MediumRecord(model="SD", size_bytes=_DISK_64GB, serial="S"),
                token_id=ledger.generate_uuid7(),
                token_prefix="sft_abcd",
                token_status="minted",
            )

        def _transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            docs = [
                {
                    "id": sid,
                    "name": nm,
                    "lifecycle": "prepared",
                    "last_report_at": "2099-01-01T00:05:00Z",
                    "report": {
                        "station": {
                            "software": {
                                "version": built.release,
                                "slot": {"booted": "b", "accepted": True},
                            }
                        },
                        "status": {"recording": {"recording_count": 1, "expected_count": 1}},
                        "microphones": [],
                    },
                }
                for sid, nm in ((sid_a, "Follow A"), (sid_b, "Follow B"))
            ]
            return 200, {}, json.dumps({"items": docs}).encode("utf-8")

        real_follow = lifecycle.follow_batch_first_boots
        clk = {"t": 0.0}

        def _adv_sleep(_dt: float) -> None:
            clk["t"] += 5.0

        monkeypatch.setattr(
            lifecycle,
            "follow_batch_first_boots",
            lambda bp, **kw: real_follow(
                bp,
                fleet_transport=_transport,
                install_sigint_handler=False,
                max_polls=2000,
                poll_interval_s=0.0,
                monotonic=lambda: clk["t"],
                sleep_fn=_adv_sleep,
                **kw,
            ),
        )
        rc = provision.main(
            [
                "status",
                str(batch_file),
                "--follow",
                "--fleet-admin-url",
                "https://fleet-admin.example.invalid",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["outcome"] == "accepted"
        assert {s["station_name"] for s in out["stations"]} == {"Follow A", "Follow B"}
