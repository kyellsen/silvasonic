"""End-to-end unit tests for USB-C provisioning, D5 refusal, parallel boards, and CLI (usb1)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.unit._provision_fixtures import (
    TEST_BCRYPT_HASH,
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)

_PROVISION_DIR = Path(__file__).resolve().parents[2] / "deploy" / "provision"
if str(_PROVISION_DIR) not in sys.path:
    sys.path.insert(0, str(_PROVISION_DIR))

_SPARSE_DISK_BYTES = 64 * 1024**3


def _make_sparse_disk(path: Path, size_bytes: int = _SPARSE_DISK_BYTES) -> Path:
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    return path


def _make_secret_helper(work_dir: Path) -> Path:
    helper = work_dir / "secret_helper.py"
    helper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "kind, ref = sys.argv[1], sys.argv[2]\n"
        "if kind == 'gateway_login':\n"
        f"    print(json.dumps({{'user': 'operator', 'password_hash': {TEST_BCRYPT_HASH!r}}}))\n"
        "elif kind == 'wifi':\n"
        "    print(json.dumps({'ssid': 'BenchNet', 'psk': 'correct-horse-battery-staple'}))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    os.chmod(helper, 0o700)
    return helper


def _setup_usb_batch(
    tmp_path: Path,
    *,
    station_names: tuple[str, ...] = ("Meadow North",),
    include_rpi_eeprom: bool = True,
    with_fleet: bool = False,
) -> tuple[Any, Path, Path, Path]:
    built = build_test_slot_bundle(
        tmp_path / "bundle_src",
        include_rpi_eeprom=include_rpi_eeprom,
    )
    model_cache = tmp_path / "model_cache"
    model_cache.mkdir(parents=True, exist_ok=True)
    for rel_path, blob in built.model_blobs.items():
        dest = model_cache / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)

    cache_dir = tmp_path / "cache"
    ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "operator.pub")
    batch_file = tmp_path / "spring-2027.toml"
    fleet_line = 'fleet_url = "https://fleet.example.invalid"\n' if with_fleet else ""
    station_blocks = "\n".join(f'[[stations]]\nname = "{name}"\n' for name in station_names)
    batch_file.write_text(
        f'[batch]\nid = "spring-2027"\nbundle = "{built.bundle_path}"\n'
        f'bundle_sha256 = "{built.bundle_sha256}"\n{fleet_line}'
        'group = "field-north"\nupdate_channel = "stable"\n\n'
        "[defaults]\n"
        "latitude = 54.0\nlongitude = 10.0\n"
        'timezone = "Europe/Berlin"\n'
        'microphone_profile = "generic_usb"\nmicrophones_expected = 1\n'
        'gateway_login = "bench-gateway"\n'
        f'ssh_keys = ["{ssh_pub}"]\n\n'
        f"{station_blocks}",
        encoding="utf-8",
    )
    from _provision import bundle_cache

    bundle_cache.prepare_bundle_and_models(
        built.bundle_path,
        expected_sha256=built.bundle_sha256,
        keyring_path=built.keyring_path,
        cache_dir=cache_dir,
        model_source_cache=model_cache,
    )
    secret_helper = _make_secret_helper(tmp_path)
    return built, cache_dir, batch_file, secret_helper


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


def _disk_info_for_sparse(
    path: Path,
    *,
    name: str,
    serial: str,
    model: str = "Pi 5 Medium",
    usb_port: str | None = None,
    usb_speed: str | None = None,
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
        model=model,
        serial=serial,
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
        usb_port=usb_port,
        usb_speed=usb_speed,
    )


@pytest.mark.unit
class TestUsbWriteEndToEndR1ToR7:
    """R1-R7 & D1-D5: USB-C write flow with bootloader, port isolation, D5, ledger, and output."""

    def test_write_usb_flashes_bootloader_confirms_once_and_records_ledger_and_timings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import provision
        from _provision import disks, ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_usb_batch(
            tmp_path, station_names=("Station One", "Station Two"), include_rpi_eeprom=True
        )
        usb_root = tmp_path / "sys_usb"
        board_serial = "10000000deadbeef"
        _make_usb_board(usb_root, "1-2.1", serial=board_serial, devnum="10", speed="480")

        disk1_path = _make_sparse_disk(tmp_path / "pi_card1.raw")
        disk2_path = _make_sparse_disk(tmp_path / "pi_card2.raw")
        other_disk_path = _make_sparse_disk(tmp_path / "other_usb.raw")

        disk1 = _disk_info_for_sparse(
            disk1_path,
            name="sdb",
            serial="CARD-001",
            usb_port="1-2.1",
            usb_speed="480 Mb/s (USB 2.0)",
        )
        disk2 = _disk_info_for_sparse(
            disk2_path,
            name="sdc",
            serial="CARD-002",
            usb_port="1-2.1",
            usb_speed="480 Mb/s (USB 2.0)",
        )
        other_disk = _disk_info_for_sparse(
            other_disk_path,
            name="sdd",
            serial="OTHER-999",
            usb_port="1-9",
            usb_speed="5000 Mb/s (USB 3.0)",
        )

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)
        real_which = shutil.which
        monkeypatch.setattr(
            shutil, "which", lambda n: str(fake_bin) if n == "rpiboot" else real_which(n)
        )

        rpiboot_cmds: list[list[str]] = []
        active_disk: list[Any] = []
        prompts_seen: list[str] = []
        now = {"t": 0.0}

        def _sleep_usb(dt_s: float) -> None:
            now["t"] += max(dt_s, 0.5)
            if not (usb_root / "1-2.1").exists():
                _make_usb_board(usb_root, "1-2.1", serial=board_serial, devnum="11", speed="480")

        def _make_rpiboot_runner(target_disk: Any) -> Any:
            def _runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
                rpiboot_cmds.append(list(cmd))
                if "-j" in cmd:
                    # Bootloader flash step: write metadata JSON and remove sysfs entry so
                    # wait_for_board_replug sees real board reboot and return.
                    d_idx = cmd.index("-d")
                    j_idx = cmd.index("-j")
                    sha = hashlib.sha256(
                        (Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()
                    ).hexdigest()
                    (Path(cmd[j_idx + 1]) / f"{board_serial}.json").write_text(
                        json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                        encoding="utf-8",
                    )
                    shutil.rmtree(usb_root / "1-2.1")
                else:
                    # Mass-storage gadget step: expose both an unrelated new USB disk on port
                    # 1-9 AND the target board's disk on port 1-2.1 to exercise port filtering.
                    active_disk.extend([other_disk, target_disk])
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            return _runner

        def _facts() -> list[Any]:
            return list(active_disk)

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=_facts, _allow_sparse_file_for_tests=True
            )

        def _confirm(prompt: str) -> str:
            prompts_seen.append(prompt)
            return "y"

        # Run 1: --bootloader auto -> flashes bootloader, writes disk1 (ignoring other_disk on 1-9).
        res1 = writer.write_station(
            batch_file,
            rpiboot=True,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            rpiboot_runner=_make_rpiboot_runner(disk1),
            confirm_fn=_confirm,
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep_usb,
            _allow_sparse_file_for_tests=True,
        )
        assert len(prompts_seen) == 1
        assert "adbeef" in prompts_seen[0]
        assert "bootloader" in prompts_seen[0].lower()
        assert len(rpiboot_cmds) == 2
        assert (
            "-i" in rpiboot_cmds[0] and board_serial in rpiboot_cmds[0] and "-j" in rpiboot_cmds[0]
        )
        assert (
            "-i" in rpiboot_cmds[1]
            and board_serial in rpiboot_cmds[1]
            and str(gadget) in rpiboot_cmds[1]
        )
        assert res1.way == "usb"
        assert res1.board_serial_suffix == "adbeef"
        assert res1.bootloader_status == "written"
        assert res1.bootloader_date == "2026-01-15"
        assert res1.disk_link_speed == "480 Mb/s (USB 2.0)"
        assert res1.images_seconds is not None and res1.images_seconds >= 0.0
        assert res1.readback_seconds is not None and res1.readback_seconds >= 0.0

        # Check CLI summary formatter (R7) prints ordered next steps, durations, and link speed.
        summary_text = provision.format_write_summary(res1)
        idx_unplug = summary_text.lower().find("unplug")
        idx_net = summary_text.lower().find("network")
        idx_supply = summary_text.lower().find("poe")
        assert 0 <= idx_unplug < idx_net < idx_supply
        assert "480 Mb/s" in summary_text
        assert "Bootloader:" in summary_text
        assert "Images:" in summary_text
        assert "Read-back:" in summary_text

        # Ledger recorded way="usb", board_serial_suffix, and bootloader date+hash.
        lp = ledger.ledger_path_for_batch(batch_file)
        events = ledger.read_ledger(lp)
        written1 = next(e for e in events if e.event == "written")
        assert written1.way == "usb"
        assert written1.board_serial_suffix == "adbeef"
        assert written1.bootloader is not None
        assert written1.bootloader.status == "written"
        assert written1.bootloader.date == "2026-01-15"
        assert written1.bootloader.sha256 == res1.bootloader_sha256

        # Run 2: same board, --bootloader auto -> SKIPS bootloader, only 1 rpiboot call!
        rpiboot_cmds.clear()
        active_disk.clear()
        res2 = writer.write_station(
            batch_file,
            rpiboot=True,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            rpiboot_runner=_make_rpiboot_runner(disk2),
            confirm_fn=_confirm,
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep_usb,
            _allow_sparse_file_for_tests=True,
        )
        assert len(rpiboot_cmds) == 1
        assert "-j" not in rpiboot_cmds[0]
        assert res2.bootloader_status == "skipped"
        assert res2.bootloader_reason == "already_current"

        # Verify `provision.py boards` lists the connected board with port and suffix (R6).
        rc = provision.main(["boards", "--sys-usb-root", str(usb_root)])
        assert rc == 0
        out_boards = capsys.readouterr().out
        assert "1-2.1" in out_boards
        assert "adbeef" in out_boards

        for p in (disk1_path, disk2_path, other_disk_path):
            p.unlink(missing_ok=True)

    def test_d5_refuses_card_and_ssd_at_once_on_same_board_naming_both(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import disks, writer

        built, cache_dir, batch_file, secret_helper = _setup_usb_batch(
            tmp_path, station_names=("Dual Media",), include_rpi_eeprom=False
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="1000000011223344")

        sd_path = _make_sparse_disk(tmp_path / "board_sd.raw")
        ssd_path = _make_sparse_disk(tmp_path / "board_ssd.raw")
        sd_disk = _disk_info_for_sparse(
            sd_path, name="sdb", serial="SD-001", model="SD Card", usb_port="1-2.1"
        )
        ssd_disk = _disk_info_for_sparse(
            ssd_path, name="sdc", serial="NVME-001", model="NVMe SSD", usb_port="1-2.1"
        )

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)
        real_which = shutil.which
        monkeypatch.setattr(
            shutil, "which", lambda n: str(fake_bin) if n == "rpiboot" else real_which(n)
        )

        appeared = {"yes": False}

        def _facts() -> list[Any]:
            return [sd_disk, ssd_disk] if appeared["yes"] else []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            appeared["yes"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with pytest.raises(disks.DiskError) as exc_info:
            writer.write_station(
                batch_file,
                rpiboot=True,
                bootloader_mode="never",
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )
        msg = str(exc_info.value)
        assert str(sd_path) in msg and str(ssd_path) in msg
        assert "partition labels" in msg.lower()
        sd_path.unlink(missing_ok=True)
        ssd_path.unlink(missing_ok=True)

    def test_r6_two_parallel_usb_ports_do_not_disturb_each_other(self, tmp_path: Path) -> None:
        from _provision import disks, ledger

        built, cache_dir, batch_file, secret_helper = _setup_usb_batch(
            tmp_path, station_names=("North", "South"), include_rpi_eeprom=True
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="10000000aaaa1111", devnum="1")
        _make_usb_board(usb_root, "1-2.2", serial="10000000bbbb2222", devnum="2")

        p1 = _make_sparse_disk(tmp_path / "disk_p1.raw")
        p2 = _make_sparse_disk(tmp_path / "disk_p2.raw")

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)

        # Spawn two REAL OS processes targeting distinct --usb-port values against one batch.
        worker_script = tmp_path / "parallel_usb_worker.py"
        worker_script.write_text(
            "import hashlib, json, os, shutil, subprocess, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(_PROVISION_DIR)!r})\n"
            "from _provision import disks, writer, writer_child\n"
            "cfg = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
            "real_which = shutil.which\n"
            "shutil.which = lambda n: cfg['rpiboot_bin'] if n == 'rpiboot' else real_which(n)\n"
            "disk_path = Path(cfg['disk_path'])\n"
            "other_path = Path(cfg['other_path'])\n"
            "usb_root = Path(cfg['usb_root'])\n"
            "st = disk_path.stat()\n"
            "ost = other_path.stat()\n"
            "my_disk = disks.DiskInfo(\n"
            "    name=cfg['disk_name'], path=str(disk_path),\n"
            "    real_path=os.path.realpath(str(disk_path)),\n"
            "    size_bytes=st.st_size, tran='usb', removable=True, disk_type='disk',\n"
            "    model='Pi Medium', serial=cfg['disk_serial'],\n"
            "    st_rdev=st.st_rdev, st_ino=st.st_ino,\n"
            "    is_block_device=False, is_regular_file=True, usb_port=cfg['port'],\n"
            ")\n"
            "other_disk = disks.DiskInfo(\n"
            "    name=cfg['other_name'], path=str(other_path),\n"
            "    real_path=os.path.realpath(str(other_path)),\n"
            "    size_bytes=ost.st_size, tran='usb', removable=True, disk_type='disk',\n"
            "    model='Other Pi Medium', serial=cfg['other_serial'],\n"
            "    st_rdev=ost.st_rdev, st_ino=ost.st_ino,\n"
            "    is_block_device=False, is_regular_file=True, usb_port=cfg['other_port'],\n"
            ")\n"
            "appeared = {'yes': False}\n"
            "now = {'t': 0.0}\n"
            "def _sleep(dt_s):\n"
            "    now['t'] += max(dt_s, 0.5)\n"
            "    pdir = usb_root / cfg['port']\n"
            "    if not pdir.exists():\n"
            "        pdir.mkdir(parents=True, exist_ok=True)\n"
            "        (pdir / 'idVendor').write_text('0a5c\\n', encoding='ascii')\n"
            "        (pdir / 'idProduct').write_text('2712\\n', encoding='ascii')\n"
            "        (pdir / 'serial').write_text(cfg['serial'] + '\\n', encoding='ascii')\n"
            "        (pdir / 'devnum').write_text('99\\n', encoding='ascii')\n"
            "        (pdir / 'speed').write_text('480\\n', encoding='ascii')\n"
            "def _facts():\n"
            "    # Expose sibling + own disks only after rpiboot so port filtering is proved.\n"
            "    return [other_disk, my_disk] if appeared['yes'] else []\n"
            "def _rpiboot(cmd, **_kw):\n"
            "    if '-j' in cmd:\n"
            "        d_idx, j_idx = cmd.index('-d'), cmd.index('-j')\n"
            "        blob = (Path(cmd[d_idx+1]) / 'pieeprom.bin').read_bytes()\n"
            "        sha = hashlib.sha256(blob).hexdigest()\n"
            "        meta = json.dumps({'EEPROM_UPDATE': 'SUCCESS', 'EEPROM_HASH': sha})\n"
            "        (Path(cmd[j_idx+1]) / f\"{cfg['serial']}.json\").write_text(\n"
            "            meta, encoding='utf-8'\n"
            "        )\n"
            "        shutil.rmtree(usb_root / cfg['port'])\n"
            "    else:\n"
            "        appeared['yes'] = True\n"
            "    return subprocess.CompletedProcess(cmd, 0, b'', b'')\n"
            "def _child(plan_path, **_kw):\n"
            "    plan = writer_child.load_write_plan(plan_path)\n"
            "    return writer_child.execute_write_plan(\n"
            "        plan, facts_reader=_facts, _allow_sparse_file_for_tests=True\n"
            "    )\n"
            "res = writer.write_station(\n"
            "    Path(cfg['batch_file']), rpiboot=True, usb_port=cfg['port'],\n"
            "    gadget_dir=Path(cfg['gadget_dir']), keyring_path=Path(cfg['keyring']),\n"
            "    cache_dir=Path(cfg['cache_dir']), secret_command=[cfg['secret_helper']],\n"
            "    facts_reader=_facts, rpiboot_runner=_rpiboot, confirm_fn=lambda _p: 'y',\n"
            "    child_runner=_child, sys_usb_root=usb_root, settle_s=0.0, poll_interval_s=0.0,\n"
            "    monotonic=lambda: now['t'], sleep_fn=_sleep,\n"
            "    _allow_sparse_file_for_tests=True,\n"
            ")\n"
            "print(json.dumps(res.to_dict()))\n",
            encoding="utf-8",
        )

        cfg1 = tmp_path / "cfg1.json"
        cfg2 = tmp_path / "cfg2.json"
        cfg1.write_text(
            json.dumps(
                {
                    "port": "1-2.1",
                    "serial": "10000000aaaa1111",
                    "disk_path": str(p1),
                    "disk_name": "sdb",
                    "disk_serial": "SER-P1",
                    "other_port": "1-2.2",
                    "other_path": str(p2),
                    "other_name": "sdc",
                    "other_serial": "SER-P2",
                    "batch_file": str(batch_file),
                    "gadget_dir": str(gadget),
                    "keyring": str(built.keyring_path),
                    "cache_dir": str(cache_dir),
                    "secret_helper": str(secret_helper),
                    "rpiboot_bin": str(fake_bin),
                    "usb_root": str(usb_root),
                }
            ),
            encoding="utf-8",
        )
        cfg2.write_text(
            json.dumps(
                {
                    "port": "1-2.2",
                    "serial": "10000000bbbb2222",
                    "disk_path": str(p2),
                    "disk_name": "sdc",
                    "disk_serial": "SER-P2",
                    "other_port": "1-2.1",
                    "other_path": str(p1),
                    "other_name": "sdb",
                    "other_serial": "SER-P1",
                    "batch_file": str(batch_file),
                    "gadget_dir": str(gadget),
                    "keyring": str(built.keyring_path),
                    "cache_dir": str(cache_dir),
                    "secret_helper": str(secret_helper),
                    "rpiboot_bin": str(fake_bin),
                    "usb_root": str(usb_root),
                }
            ),
            encoding="utf-8",
        )

        proc1 = subprocess.Popen(
            [sys.executable, str(worker_script), str(cfg1)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc2 = subprocess.Popen(
            [sys.executable, str(worker_script), str(cfg2)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = proc1.communicate(timeout=60)
        out2, err2 = proc2.communicate(timeout=60)
        assert proc1.returncode == 0, f"proc1 failed: {err1}"
        assert proc2.returncode == 0, f"proc2 failed: {err2}"
        r1 = json.loads(out1)
        r2 = json.loads(out2)
        assert r1["device_path"] == str(p1)
        assert r2["device_path"] == str(p2)
        assert r1["station_name"] != r2["station_name"]

        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
        written = [e for e in events if e.event == "written"]
        assert len(written) == 2
        assert {e.board_serial_suffix for e in written} == {"aa1111", "bb2222"}
        p1.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)

    def test_r1_usb_and_rpiboot_aliases_and_bootloader_never_notice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import provision
        from _provision import disks, ledger, writer, writer_child

        parser = provision.build_parser()
        for cmd in ("write", "enrol", "replace"):
            extra = ["--station", "Meadow North"] if cmd in {"enrol", "replace"} else []
            ns_usb = parser.parse_args([cmd, "batch.toml", "--usb", *extra])
            ns_rpi = parser.parse_args([cmd, "batch.toml", "--rpiboot", *extra])
            assert ns_usb.rpiboot is True
            assert ns_rpi.rpiboot is True

        # --bootloader never works on a bundle without rpi-eeprom, records never in ledger & output.
        built, cache_dir, batch_file, secret_helper = _setup_usb_batch(
            tmp_path, station_names=("NoBootloader",), include_rpi_eeprom=False
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="1000000099887766", devnum="5")
        p_disk = _make_sparse_disk(tmp_path / "card.raw")
        d_obj = _disk_info_for_sparse(p_disk, name="sdb", serial="SD-NEVER", usb_port="1-2.1")

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)
        real_which = shutil.which
        monkeypatch.setattr(
            shutil, "which", lambda n: str(fake_bin) if n == "rpiboot" else real_which(n)
        )

        appeared = {"yes": False}

        def _facts() -> list[Any]:
            return [d_obj] if appeared["yes"] else []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            appeared["yes"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=_facts, _allow_sparse_file_for_tests=True
            )

        res = writer.write_station(
            batch_file,
            rpiboot=True,
            bootloader_mode="never",
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            rpiboot_runner=_rpiboot,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            _allow_sparse_file_for_tests=True,
        )
        assert res.bootloader_status == "skipped"
        assert res.bootloader_reason == "never"
        summary = provision.format_write_summary(res)
        assert "--bootloader never" in summary

        events = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
        written = next(e for e in events if e.event == "written")
        assert written.bootloader == ledger.BootloaderRecord(status="skipped", reason="never")
        p_disk.unlink(missing_ok=True)

    def test_r4_interrupt_before_write_leaves_medium_untouched_and_rerun_continues(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import disks, ledger, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_usb_batch(
            tmp_path, station_names=("ResumeBox",), include_rpi_eeprom=True
        )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000feed1234"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="1")
        p_disk = _make_sparse_disk(tmp_path / "resume_card.raw")
        d_obj = _disk_info_for_sparse(p_disk, name="sdb", serial="SD-RESUME", usb_port="1-2.1")

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)
        real_which = shutil.which
        monkeypatch.setattr(
            shutil, "which", lambda n: str(fake_bin) if n == "rpiboot" else real_which(n)
        )

        appeared = {"yes": False}
        bl_flashes = {"n": 0}
        now = {"t": 0.0}

        def _sleep_r4(dt_s: float) -> None:
            now["t"] += max(dt_s, 0.5)
            if not (usb_root / "1-2.1").exists():
                _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="2")

        def _facts() -> list[Any]:
            return [d_obj] if appeared["yes"] else []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            if "-j" in cmd:
                bl_flashes["n"] += 1
                d_idx, j_idx = cmd.index("-d"), cmd.index("-j")
                sha = hashlib.sha256(
                    (Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()
                ).hexdigest()
                (Path(cmd[j_idx + 1]) / f"{serial}.json").write_text(
                    json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                    encoding="utf-8",
                )
                shutil.rmtree(usb_root / "1-2.1")
            else:
                appeared["yes"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # Interrupt at first confirmation (Ctrl-C) -> PreWriteInterruptError, BOTH board
        # (R11 L1: zero bootloader flashes before consent) and medium stay untouched, no ledger.
        def _interrupt_confirm(_prompt: str) -> str:
            raise KeyboardInterrupt

        with pytest.raises(writer_child.PreWriteInterruptError):
            writer.write_station(
                batch_file,
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=_interrupt_confirm,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                monotonic=lambda: now["t"],
                sleep_fn=_sleep_r4,
                _allow_sparse_file_for_tests=True,
            )
        with p_disk.open("rb") as fh:
            assert fh.read(4096) == b"\x00" * 4096
        assert not ledger.ledger_path_for_batch(batch_file).exists()
        assert bl_flashes["n"] == 0

        # Rerun with consent flashes bootloader once and writes the medium cleanly!
        appeared["yes"] = False

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=_facts, _allow_sparse_file_for_tests=True
            )

        res = writer.write_station(
            batch_file,
            rpiboot=True,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            secret_command=[str(secret_helper)],
            facts_reader=_facts,
            rpiboot_runner=_rpiboot,
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep_r4,
            _allow_sparse_file_for_tests=True,
        )
        assert res.station_name == "ResumeBox"
        assert res.bootloader_status == "written"
        assert bl_flashes["n"] == 1
        p_disk.unlink(missing_ok=True)
