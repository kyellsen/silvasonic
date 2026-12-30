"""Regression tests reproducing review_1 findings M1-M3 and L1-L6 for usb1."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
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
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    os.chmod(helper, 0o700)
    return helper


def _make_usb_board(
    sys_usb_root: Path,
    port: str,
    *,
    serial: str,
    devnum: str | None = "7",
    speed: str = "480",
) -> Path:
    d = sys_usb_root / port
    d.mkdir(parents=True, exist_ok=True)
    (d / "idVendor").write_text("0a5c\n", encoding="ascii")
    (d / "idProduct").write_text("2712\n", encoding="ascii")
    (d / "serial").write_text(f"{serial}\n", encoding="ascii")
    if devnum is not None:
        (d / "devnum").write_text(f"{devnum}\n", encoding="ascii")
    (d / "speed").write_text(f"{speed}\n", encoding="ascii")
    return d


def _remove_usb_board(sys_usb_root: Path, port: str) -> None:
    d = sys_usb_root / port
    if d.exists():
        for p in d.iterdir():
            p.unlink()
        d.rmdir()


def _disk_info_for_sparse(
    path: Path,
    *,
    name: str,
    serial: str,
    model: str = "Pi Medium",
    usb_port: str | None = None,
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
    )


def _setup_batch(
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


@pytest.mark.unit
class TestReview1MediumFindings:
    """Reproduce review_1 medium findings M1, M2, and M3."""

    def test_m1_failed_or_interrupted_reflash_invalidates_bootloader_cache(
        self, tmp_path: Path
    ) -> None:
        """M1: after ok auto flash, a failed/Ctrl-C always flash must force next auto to flash."""
        from _provision import bootloader

        from tests.unit.test_provision_usb_bootloader import _build_root_img_with_eeprom

        root_img = _build_root_img_with_eeprom(tmp_path)
        usb_root = tmp_path / "sys_usb"
        serial = "10000000aabbcc11"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="1")
        board = bootloader.list_rpiboot_boards(sys_usb_root=usb_root)[0]
        cache_path = tmp_path / "cache" / "bootloaders.json"

        now = {"t": 0.0}
        dev_seq = {"n": 1}

        def _mono() -> float:
            return now["t"]

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)
            if not (usb_root / "1-2.1").exists():
                dev_seq["n"] += 1
                _make_usb_board(usb_root, "1-2.1", serial=serial, devnum=str(dev_seq["n"]))

        calls: list[str] = []

        def _ok_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append("ok")
            d_idx, j_idx = cmd.index("-d"), cmd.index("-j")
            sha = hashlib.sha256((Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()).hexdigest()
            (Path(cmd[j_idx + 1]) / f"{serial}.json").write_text(
                json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                encoding="utf-8",
            )
            _remove_usb_board(usb_root, "1-2.1")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # 1. Initial auto flash succeeds and populates cache.
        board, out1 = bootloader.ensure_board_bootloader(
            board,
            root_img=root_img,
            mode="auto",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_ok_rpiboot,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert out1.status == "written"

        # 2. Forced re-flash (--bootloader always) fails mid-transfer (cable cut).
        def _cut_rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append("cut")
            return subprocess.CompletedProcess(cmd, 1, b"", b"usb disconnect")

        with pytest.raises(bootloader.BootloaderError):
            bootloader.ensure_board_bootloader(
                board,
                root_img=root_img,
                mode="always",
                rpiboot_bin="/usr/bin/rpiboot",
                cache_path=cache_path,
                sys_usb_root=usb_root,
                rpiboot_runner=_cut_rpiboot,
                monotonic=_mono,
                sleep_fn=_sleep,
            )

        # 3. Next plain auto run MUST NOT trust the stale cache entry — it must flash!
        board, out2 = bootloader.ensure_board_bootloader(
            board,
            root_img=root_img,
            mode="auto",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_ok_rpiboot,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert out2.status == "written"
        assert calls == ["ok", "cut", "ok"]

        # 4. Interrupted (--bootloader always with KeyboardInterrupt) must also invalidate cache.
        def _kbi_rpiboot(_cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            calls.append("kbi")
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            bootloader.ensure_board_bootloader(
                board,
                root_img=root_img,
                mode="always",
                rpiboot_bin="/usr/bin/rpiboot",
                cache_path=cache_path,
                sys_usb_root=usb_root,
                rpiboot_runner=_kbi_rpiboot,
                monotonic=_mono,
                sleep_fn=_sleep,
            )

        board, out3 = bootloader.ensure_board_bootloader(
            board,
            root_img=root_img,
            mode="auto",
            rpiboot_bin="/usr/bin/rpiboot",
            cache_path=cache_path,
            sys_usb_root=usb_root,
            rpiboot_runner=_ok_rpiboot,
            monotonic=_mono,
            sleep_fn=_sleep,
        )
        assert out3.status == "written"
        assert calls == ["ok", "cut", "ok", "kbi", "ok"]

    def test_m2_replug_wait_not_fooled_by_second_stage_usb_enumeration(
        self, tmp_path: Path
    ) -> None:
        """M2: a changed devnum present at start that then disappears must not return early."""
        from _provision import bootloader

        usb_root = tmp_path / "sys_usb"
        serial = "10000000beef2222"
        # Original ROM board before flash had devnum 7; stage-2 recovery bumped it to devnum 8
        # before recovery_reboot=1 removes it at t=1s, then operator replugs at t=12s (devnum 9).
        old_board = bootloader.UsbBootBoard(usb_port="1-2.1", serial=serial, devnum="7")
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="8")

        now = {"t": 0.0}
        messages: list[str] = []

        def _mono() -> float:
            return now["t"]

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 0.5)
            if 0.5 <= now["t"] < 12.0:
                _remove_usb_board(usb_root, "1-2.1")
            elif now["t"] >= 12.0:
                _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="9")

        returned = bootloader.wait_for_board_replug(
            old_board,
            sys_usb_root=usb_root,
            prompt_after_s=10.0,
            timeout_s=60.0,
            poll_interval_s=0.5,
            monotonic=_mono,
            sleep_fn=_sleep,
            progress_fn=messages.append,
        )
        assert returned.devnum == "9"
        assert any("unplug" in m.lower() and "power button" in m.lower() for m in messages)

    def test_m3_status_follow_uses_real_ledger_and_ignores_reports_older_than_written_at(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """M3: real status --follow resolves ledger and ignores reports older than written_at."""
        import provision
        from _provision import fleet_client, ledger, lifecycle

        built = build_test_slot_bundle(tmp_path / "bsrc")
        ssh_pub = write_test_ssh_pubkey(tmp_path / "op.pub")
        batch_file = tmp_path / "batch.toml"
        batch_file.write_text(
            f'[batch]\nid = "b-m3"\nbundle = "{built.bundle_path}"\n'
            'fleet_url = "https://fleet.example.invalid"\n\n'
            "[defaults]\n"
            'gateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Meadow North"\n',
            encoding="utf-8",
        )
        sid = ledger.generate_uuid7()
        lp = ledger.ledger_path_for_batch(batch_file)
        # Write ledger with an explicit newer written_at timestamp.
        ev = ledger.LedgerEvent(
            event="written",
            batch_id="b-m3",
            station_id=sid,
            name="Meadow North",
            host="silvasonic-meadow-north",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(
                model="SD", size_bytes=64_000_000_000, serial="S2", gpt_guid="g2"
            ),
            way="usb",
            board_serial_suffix="aa1111",
            token_id=ledger.generate_uuid7(),
            token_prefix="sft_abcd",
            token_status="minted",
            timestamp="2026-12-30T10:00:00Z",
        )
        ledger.append_event(lp, ev)

        # First poll returns an OLD report (from before written_at!) claiming accepted;
        # follow MUST treat it as registered/unseen, NOT accepted!
        # Second poll returns a FRESH report (after written_at) with slot b accepted.
        old_report_doc = {
            "id": sid,
            "name": "Meadow North",
            "lifecycle": "prepared",
            "last_report_at": "2026-12-30T09:50:00Z",
            "report": {
                "station": {
                    "software": {
                        "version": "0.13.0+old",
                        "api_version": "1",
                        "slot": {"booted": "b", "accepted": True},
                    }
                },
                "status": {"recording": {"recording_count": 1, "expected_count": 1}},
                "microphones": [],
            },
        }
        new_report_doc = {
            "id": sid,
            "name": "Meadow North",
            "lifecycle": "prepared",
            "last_report_at": "2026-12-30T10:04:00Z",
            "report": {
                "station": {
                    "software": {
                        "version": "0.14.0+new",
                        "api_version": "1",
                        "slot": {"booted": "b", "accepted": True},
                    }
                },
                "status": {"recording": {"recording_count": 1, "expected_count": 1}},
                "microphones": [],
            },
        }
        polls = {"n": 0}

        def _fake_transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            polls["n"] += 1
            doc = old_report_doc if polls["n"] == 1 else new_report_doc
            return 200, {}, json.dumps(doc).encode("utf-8")

        monkeypatch.setattr(fleet_client, "_stdlib_http_transport", _fake_transport)
        monkeypatch.setattr(lifecycle, "FOLLOW_POLL_INTERVAL_S", 0.0)
        rc = provision.main(
            [
                "status",
                str(batch_file),
                "--follow",
                "Meadow North",
                "--fleet-admin-url",
                "https://fleet-admin.example.invalid",
            ]
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert polls["n"] == 2
        assert "registered" in out
        assert "0.13.0+old" not in out
        assert "0.14.0+new" in out
        assert "accepted" in out


@pytest.mark.unit
class TestReview1LowFindings:
    """Reproduce review_1 low findings L1-L6."""

    def test_l1_decline_or_interrupt_after_bootloader_flash_names_bootloader_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: declining or Ctrl-C after bootloader update says bootloader was already updated."""
        from _provision import disks, writer, writer_child

        built, cache_dir, batch_file, secret_helper = _setup_batch(
            tmp_path, station_names=("CancelBox",), include_rpi_eeprom=True
        )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000c0ffee11"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="1")
        p_disk = _make_sparse_disk(tmp_path / "disk.raw")
        d_obj = _disk_info_for_sparse(p_disk, name="sdb", serial="SER-L1", usb_port="1-2.1")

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
        now = {"t": 0.0}

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)
            if not (usb_root / "1-2.1").exists():
                _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="2")

        def _facts() -> list[Any]:
            return [d_obj] if appeared["yes"] else []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            if "-j" in cmd:
                d_idx, j_idx = cmd.index("-d"), cmd.index("-j")
                sha = hashlib.sha256(
                    (Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()
                ).hexdigest()
                (Path(cmd[j_idx + 1]) / f"{serial}.json").write_text(
                    json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                    encoding="utf-8",
                )
                _remove_usb_board(usb_root, "1-2.1")
            else:
                appeared["yes"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # Non-blank medium triggers a second confirmation after bootloader flash (R11 L1).
        with p_disk.open("r+b") as fh:
            fh.write(b"EXISTING-USER-DATA" + b"\x00" * 494)

        # Decline at second confirmation -> WriteAbortedError must mention bootloader was updated!
        answers_decline = iter(["y", "n"])
        with pytest.raises(writer.WriteAbortedError) as exc_decline:
            writer.write_station(
                batch_file,
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: next(answers_decline),
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                monotonic=lambda: now["t"],
                sleep_fn=_sleep,
                _allow_sparse_file_for_tests=True,
            )
        assert "bootloader" in str(exc_decline.value).lower()

        # Also Ctrl-C at second confirmation after forced re-flash -> PreWriteInterruptError names
        # the bootloader change!
        appeared["yes"] = False
        kbi_calls = {"n": 0}

        def _kbi_on_second(_p: str) -> str:
            kbi_calls["n"] += 1
            if kbi_calls["n"] == 1:
                return "y"
            raise KeyboardInterrupt

        with pytest.raises(writer_child.PreWriteInterruptError) as exc_kbi:
            writer.write_station(
                batch_file,
                rpiboot=True,
                bootloader_mode="always",
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=_kbi_on_second,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                monotonic=lambda: now["t"],
                sleep_fn=_sleep,
                _allow_sparse_file_for_tests=True,
            )
        assert "bootloader" in str(exc_kbi.value).lower()
        p_disk.unlink(missing_ok=True)

    def test_l2_unreachable_server_is_never_reported_as_unseen_after_10_minutes(self) -> None:
        """L2: when the server could never be reached, follow must never claim 'not seen'."""
        from _provision import ledger, lifecycle

        sid = ledger.generate_uuid7()
        now = {"t": 0.0}

        def _down_transport(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            raise ConnectionRefusedError("connection refused")

        def _sleep(dt_s: float) -> None:
            now["t"] += max(dt_s, 1.0)

        emitted: list[str] = []
        res = lifecycle.follow_station_first_boot(
            station_name="Unreachable Box",
            station_id=sid,
            host="silvasonic-unreachable",
            written_at="2026-12-30T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="minted",
            fleet_transport=_down_transport,
            progress_fn=emitted.append,
            poll_interval_s=120.0,
            timeout_s=1800.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
        )
        assert res.outcome == "timeout"
        assert not any("not seen after 10 minutes" in line.lower() for line in emitted)
        assert not any("bootloader" in line.lower() for line in emitted)

    def test_l3_ctrl_c_or_unexpected_error_in_follow_never_fails_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """L3: Ctrl-C before SIGINT handler or unexpected error in follow still returns exit 0."""
        import provision
        from _provision import ledger, lifecycle, writer

        sid = ledger.generate_uuid7()
        fake_res = writer.ProvisionedMediumResult(
            batch_id="b-l3",
            station_id=sid,
            station_name="Meadow North",
            host="silvasonic-meadow-north",
            device_path="/dev/sdb",
            gpt_guid="g1",
            bundle_release="0.14.0+12345678",
            token_id="tok1",
            token_prefix="sft_abcd",
            token_status="minted",
            ssh_host_key_fingerprints={"ed25519": "SHA256:fp"},
            total_bytes=4096,
            total_seconds=10.0,
            way="usb",
            board_serial_suffix="aa1111",
            fleet_url="https://fleet.example.invalid",
            written_at="2026-12-30T00:00:00Z",
        )
        monkeypatch.setattr(writer, "write_station", lambda *_a, **_kw: fake_res)

        # Case 1: KeyboardInterrupt right as follow begins (before SIGINT handler installed).
        def _kbi_follow(**_kw: Any) -> Any:
            raise KeyboardInterrupt

        monkeypatch.setattr(lifecycle, "follow_station_first_boot", _kbi_follow)
        rc1 = provision.main(["write", str(tmp_path / "b.toml"), "--usb"])
        cap1 = capsys.readouterr()
        assert rc1 == 0
        assert "may be incomplete" not in (cap1.out + cap1.err).lower()

        # Case 2: unexpected exception inside follow.
        def _boom_follow(**_kw: Any) -> Any:
            raise RuntimeError("unexpected follow bug")

        monkeypatch.setattr(lifecycle, "follow_station_first_boot", _boom_follow)
        rc2 = provision.main(["write", str(tmp_path / "b.toml"), "--usb"])
        cap2 = capsys.readouterr()
        assert rc2 == 0
        assert "unexpected follow bug" in (cap2.out + cap2.err)

    def test_l4_status_follow_returns_exit_server_unavailable_on_auth_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L4: status --follow returns EXIT_SERVER_UNAVAILABLE (4) on HTTP 401/403."""
        import provision
        from _provision import fleet_client, ledger, lifecycle

        built = build_test_slot_bundle(tmp_path / "bsrc")
        ssh_pub = write_test_ssh_pubkey(tmp_path / "op.pub")
        batch_file = tmp_path / "batch.toml"
        batch_file.write_text(
            f'[batch]\nid = "b-l4"\nbundle = "{built.bundle_path}"\n'
            'fleet_url = "https://fleet.example.invalid"\n\n'
            "[defaults]\n"
            'gateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Meadow North"\n',
            encoding="utf-8",
        )
        sid = ledger.generate_uuid7()
        ledger.record_write_completed(
            ledger.ledger_path_for_batch(batch_file),
            batch_id="b-l4",
            station_id=sid,
            name="Meadow North",
            host="silvasonic-meadow-north",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(
                model="SD", size_bytes=64_000_000_000, serial="S1", gpt_guid="g1"
            ),
            way="usb",
            board_serial_suffix="aa1111",
            token_id=ledger.generate_uuid7(),
            token_prefix="sft_abcd",
            token_status="minted",
        )

        def _auth_401(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            return 401, {}, json.dumps({"detail": "unauthorized"}).encode("utf-8")

        monkeypatch.setattr(fleet_client, "_stdlib_http_transport", _auth_401)
        rc = provision.main(
            [
                "status",
                str(batch_file),
                "--follow",
                "Meadow North",
                "--fleet-admin-url",
                "https://fleet-admin.example.invalid",
            ]
        )
        assert rc == lifecycle.EXIT_SERVER_UNAVAILABLE

    def test_l5_refusal_branches_missing_eeprom_update_nonzero_rpiboot_and_selectors_without_usb(
        self, tmp_path: Path
    ) -> None:
        """L5: test missing EEPROM_UPDATE key, non-zero rpiboot exit, and flags without --usb."""
        from _provision import bootloader, writer

        from tests.unit.test_provision_usb_bootloader import _build_root_img_with_eeprom

        root_img = _build_root_img_with_eeprom(tmp_path)
        payload = bootloader.extract_bootloader_from_root_img(root_img)
        stage_dir = tmp_path / "stage"
        stage_dir.mkdir(mode=0o700)
        built_bl = bootloader.build_bootloader_staging_dir(payload, stage_dir, now_ts=1767000000)
        board = bootloader.UsbBootBoard(usb_port="1-2.1", serial="10000000abcd1234", devnum="5")

        # 1. Missing EEPROM_UPDATE key in metadata JSON -> BootloaderError naming recovery.
        meta_missing = tmp_path / "meta_missing"
        meta_missing.mkdir(mode=0o700)

        def _missing_key_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            j_idx = cmd.index("-j")
            (Path(cmd[j_idx + 1]) / f"{board.serial}.json").write_text(
                json.dumps({"EEPROM_HASH": built_bl.sha256}), encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with pytest.raises(bootloader.BootloaderError, match=r"(?i)ROM|recover"):
            bootloader.flash_bootloader_rpiboot(
                "/usr/bin/rpiboot",
                built_bl,
                board=board,
                meta_dir=meta_missing,
                runner=_missing_key_runner,
            )

        # 2. Non-zero exit code from rpiboot -> BootloaderError naming recovery.
        meta_rc = tmp_path / "meta_rc"
        meta_rc.mkdir(mode=0o700)

        def _nonzero_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 2, b"", b"usb transfer failed")

        with pytest.raises(bootloader.BootloaderError, match=r"(?i)exit 2.*ROM|recover"):
            bootloader.flash_bootloader_rpiboot(
                "/usr/bin/rpiboot",
                built_bl,
                board=board,
                meta_dir=meta_rc,
                runner=_nonzero_runner,
            )

        # 3. --usb-port, --board, or --bootloader without --usb -> WriteError.
        built, cache_dir, batch_file, secret_helper = _setup_batch(
            tmp_path / "no_usb", include_rpi_eeprom=False
        )
        with pytest.raises(writer.WriteError, match="--usb"):
            writer.write_station(
                batch_file,
                rpiboot=False,
                usb_port="1-2.1",
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=list,
            )
        with pytest.raises(writer.WriteError, match="--usb"):
            writer.write_station(
                batch_file,
                rpiboot=False,
                board_suffix="ab1234",
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=list,
            )
        with pytest.raises(writer.WriteError, match="--usb"):
            writer.write_station(
                batch_file,
                rpiboot=False,
                bootloader_mode="never",
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=list,
            )

    def test_l6_second_medium_appearing_after_settle_is_still_refused_d5(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L6: a second medium on the board's port seen in all_after or inspection is refused."""
        from _provision import disks, writer

        built, cache_dir, batch_file, secret_helper = _setup_batch(
            tmp_path, station_names=("LateDual",), include_rpi_eeprom=False
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="1000000055667788", devnum="3")
        sd_path = _make_sparse_disk(tmp_path / "late_sd.raw")
        ssd_path = _make_sparse_disk(tmp_path / "late_ssd.raw")
        sd_disk = _disk_info_for_sparse(
            sd_path, name="sdb", serial="SD-LATE", model="SD Card", usb_port="1-2.1"
        )
        ssd_disk = _disk_info_for_sparse(
            ssd_path, name="sdc", serial="SSD-LATE", model="NVMe SSD", usb_port="1-2.1"
        )

        fake_bin = tmp_path / "prefix" / "bin" / "rpiboot"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
        gadget.mkdir(parents=True)
        real_which = shutil.which
        monkeypatch.setattr(
            shutil,
            "which",
            lambda n, *a, **kw: str(fake_bin) if n == "rpiboot" else real_which(n, *a, **kw),
        )

        # Call 1 (before snapshot): []
        # Call 2-3 (wait_for_new_disk polls): [sd_disk] -> settles with settle_s=0 and returns!
        # Call 4 (all_after): [sd_disk, ssd_disk] -> second medium just finished enumerating!
        poll_count = {"n": 0}

        def _late_facts() -> list[Any]:
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return []
            if poll_count["n"] in {2, 3}:
                return [sd_disk]
            return [sd_disk, ssd_disk]

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        prompt_called = {"n": 0}

        def _confirm(_p: str) -> str:
            prompt_called["n"] += 1
            # Prompt 1 is R11 L1 pre-board consent (before rpiboot); accept it so USB disk mode
            # exposes both media, then D5 must refuse before any disk write or second prompt.
            return "y"

        with pytest.raises(disks.DiskError) as exc_d5:
            writer.write_station(
                batch_file,
                rpiboot=True,
                bootloader_mode="never",
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                secret_command=[str(secret_helper)],
                facts_reader=_late_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=_confirm,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )
        assert prompt_called["n"] == 1
        msg = str(exc_d5.value)
        assert str(sd_path) in msg and str(ssd_path) in msg
        assert "partition labels" in msg.lower()
        sd_path.unlink(missing_ok=True)
        ssd_path.unlink(missing_ok=True)
