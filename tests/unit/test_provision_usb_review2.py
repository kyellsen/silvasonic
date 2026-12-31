"""Unit tests for R11 (usb1_review_2 findings L1-L5), written red-first.

Covers:
- L1: Consent before board changes in ``write --usb``, ``replace --usb``,
  ``enrol --usb``, and ``write-many``; zero ``rpiboot`` / bootloader calls on
  decline; single prompt on D3 blank/factory-formatted media; second prompt
  naming contents on non-blank media.
- L2: Unknown ``--station``, batch without a free station, and failing bundle
  refused before touching any board (zero ``rpiboot`` calls).
- L3: Damaged ``bootloaders.json`` named, set aside, and does not block ``auto``
  or ``always`` flashing.
- L4: Tests killing the three surviving mutants of ``usb1_review_2.md``
  (``bootloader.py:354`` new-devnum 3 s stability, ``bootloader.py:336``
  ``--usb-port`` pin during replug, ``lifecycle.py`` ``token_status="pending"``).
- L5: Bootloader older than ``2025-03-10`` refused with clear reason.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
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
from tests.unit.test_provision_mass_usb import (  # noqa: E402
    _DISK_64GB,
    _disk_for_usb_port,
    _make_sparse,
    _make_usb_board,
    _read_head,
)


def _setup_custom_usb_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    station_names: tuple[str, ...] = ("Alpha Box", "Beta Box"),
    with_fleet: bool = False,
    rpi_eeprom_date: str = "2026-01-15",
    include_rpi_eeprom: bool = True,
) -> tuple[Any, Path, Path, Path, Path, Path]:
    from _provision import disks

    built = build_test_slot_bundle(
        tmp_path / "bundle_src",
        include_rpi_eeprom=include_rpi_eeprom,
        rpi_eeprom_date=rpi_eeprom_date,
    )
    model_cache = tmp_path / "model_cache"
    model_cache.mkdir(parents=True, exist_ok=True)
    for rel_path, blob in built.model_blobs.items():
        dest = model_cache / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)

    cache_dir = tmp_path / "cache"
    ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "operator.pub")
    batch_file = tmp_path / "batch.toml"
    fleet_line = 'fleet_url = "https://fleet.example.invalid"\n' if with_fleet else ""
    station_blocks = "\n".join(f'[[stations]]\nname = "{nm}"\n' for nm in station_names)
    batch_file.write_text(
        f'[batch]\nid = "review2-batch"\nbundle = "{built.bundle_path}"\n'
        f'bundle_sha256 = "{built.bundle_sha256}"\n{fleet_line}'
        'group = "north"\nupdate_channel = "stable"\n\n'
        "[defaults]\n"
        "latitude = 54.0\nlongitude = 10.0\n"
        'timezone = "Europe/Berlin"\n'
        'microphone_profile = "generic_usb"\nmicrophones_expected = 1\n'
        'gateway_login = "bench-gateway"\n'
        f'ssh_keys = ["{ssh_pub}"]\n\n'
        f"{station_blocks}",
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
    os.chmod(fake_bin, 0o755)
    gadget = tmp_path / "prefix" / "share" / "rpiboot" / disks.RPIBOOT_GADGET
    gadget.mkdir(parents=True)
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda n, *a, **kw: str(fake_bin) if n == "rpiboot" else real_which(n, *a, **kw),
    )
    return built, cache_dir, model_cache, batch_file, helper, gadget


@pytest.mark.unit
class TestUsbReview2FindingsR11:
    """R11: L1 consent before flash, L2 pre-board refusal, L3 corrupt cache, L4 mutants, L5 date."""

    def test_l1_decline_leaves_board_untouched_in_all_four_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: declining first confirmation runs zero rpiboot and zero bootloader steps."""
        from _provision import bootloader, ledger, series, writer

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_custom_usb_env(
            tmp_path,
            monkeypatch,
            station_names=("Fresh One", "Written Two", "Pending Three"),
            with_fleet=True,
        )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000deadc0de"
        _make_usb_board(usb_root, "1-2.1", serial=serial)

        # Seed ledger so "Written Two" is eligible for replace, and "Pending Three" for enrol.
        lp = ledger.ledger_path_for_batch(batch_file)
        sid_w2 = ledger.generate_uuid7()
        ledger.record_write_completed(
            lp,
            batch_id="review2-batch",
            station_id=sid_w2,
            name="Written Two",
            host="silvasonic-written-two",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(model="SD", size_bytes=_DISK_64GB, serial="SER-W2"),
            token_status="minted",
            token_id=ledger.generate_uuid7(),
            token_prefix="sft_old1",
        )
        sid_p3 = ledger.generate_uuid7()
        ledger.record_write_completed(
            lp,
            batch_id="review2-batch",
            station_id=sid_p3,
            name="Pending Three",
            host="silvasonic-pending-three",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(model="SD", size_bytes=_DISK_64GB, serial="SER-P3"),
            token_status="pending",
        )

        rpiboot_calls: list[list[str]] = []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            rpiboot_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # 1. write --usb declined -> 0 rpiboot calls; prompt names station, serial, bl, medium.
        prompts_write: list[str] = []
        with pytest.raises(writer.WriteAbortedError):
            writer.write_station(
                batch_file,
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda p: prompts_write.append(p) or "n",
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []
        assert len(prompts_write) == 1
        p_w = prompts_write[0].lower()
        assert "fresh one" in p_w
        assert "eadc0de"[-6:] in p_w
        assert "will be written" in p_w
        assert "overwritten" in p_w
        assert not bootloader.default_bootloader_cache_path(cache_dir).exists()

        # 2. replace --usb declined -> 0 rpiboot calls; prompt names station, serial, bl, medium.
        prompts_replace: list[str] = []
        with pytest.raises(writer.WriteAbortedError):
            writer.replace_station(
                batch_file,
                station_name="Written Two",
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda p: prompts_replace.append(p) or "n",
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []
        assert len(prompts_replace) == 1
        p_r = prompts_replace[0].lower()
        assert "written two" in p_r
        assert "adc0de" in p_r
        assert "will be written" in p_r
        assert "overwritten" in p_r

        # 3. enrol --usb declined -> 0 rpiboot calls, prompt names station and serial suffix.
        prompts_enrol: list[str] = []
        with pytest.raises(writer.WriteAbortedError):
            writer.enrol_station(
                batch_file,
                station_name="Pending Three",
                rpiboot=True,
                gadget_dir=gadget,
                fleet_admin_url="https://fleet-admin.example.invalid",
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda p: prompts_enrol.append(p) or "n",
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []
        assert len(prompts_enrol) == 1
        p_e = prompts_enrol[0].lower()
        assert "pending three" in p_e
        assert "adc0de" in p_e

        # 4. write-many declined -> 0 rpiboot calls and 0 bootloader steps.
        with pytest.raises(series.SeriesAbortedError):
            series.write_many(
                batch_file,
                source="usb",
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "n",
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                install_sigint_handler=False,
                max_polls=50,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []

    def test_l1_blank_medium_asks_once_and_nonblank_medium_asks_second_confirmation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L1: after first consent, blank medium needs no 2nd prompt; non-blank names contents."""
        from _provision import writer, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_custom_usb_env(
            tmp_path, monkeypatch, station_names=("Blank St", "Dirty St")
        )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000bbbb1111"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="4")

        blank_disk_path = _make_sparse(tmp_path / "blank.raw")
        dirty_disk_path = _make_sparse(tmp_path / "dirty.raw")
        with dirty_disk_path.open("r+b") as fh:
            fh.write(b"FOREIGN-FILESYSTEM-HEADER" + b"\x00" * 487)
        dirty_before = _read_head(dirty_disk_path, 512)

        active_disks: list[Any] = []
        now = {"t": 0.0}
        replugged = {"done": False}
        flashed = {"n": 0}
        cur_path: list[Path] = [blank_disk_path]
        cur_name: list[str] = ["sdb"]
        cur_serial: list[str] = ["BL-1"]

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
                flashed["n"] += 1
                shutil.rmtree(usb_root / "1-2.1")
            else:
                active_disks.append(
                    _disk_for_usb_port(
                        cur_path[0],
                        name=cur_name[0],
                        serial=cur_serial[0],
                        usb_port="1-2.1",
                    )
                )
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _sleep(_dt: float) -> None:
            now["t"] += 0.5
            if flashed["n"] > 0 and not replugged["done"]:
                replugged["done"] = True
                _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="9")

        def _facts() -> list[Any]:
            return list(active_disks)

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan, facts_reader=_facts, _allow_sparse_file_for_tests=True
            )

        # Case A: blank medium -> 1 confirmation BEFORE bootloader flash, NO 2nd confirmation!
        prompts_a: list[str] = []
        flashes_at_prompt_a: list[int] = []

        def _confirm_a(p: str) -> str:
            prompts_a.append(p)
            flashes_at_prompt_a.append(flashed["n"])
            return "y"

        res_a = writer.write_station(
            batch_file,
            rpiboot=True,
            gadget_dir=gadget,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            rpiboot_runner=_rpiboot,
            confirm_fn=_confirm_a,
            child_runner=_child,
            sys_usb_root=usb_root,
            settle_s=0.0,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            _allow_sparse_file_for_tests=True,
        )
        assert res_a.station_name == "Blank St"
        assert len(prompts_a) == 1
        assert flashes_at_prompt_a == [0]  # Bootloader had NOT been flashed yet at prompt!
        assert flashed["n"] == 1

        # Case B: non-blank medium -> 2nd confirmation appears naming what is on it; declining
        # leaves the dirty medium completely untouched!
        active_disks.clear()
        cur_path[0] = dirty_disk_path
        cur_name[0] = "sdc"
        cur_serial[0] = "DR-1"
        prompts_b: list[str] = []
        answers_b = iter(["y", "n"])

        with pytest.raises(writer.WriteAbortedError):
            writer.write_station(
                batch_file,
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda p: prompts_b.append(p) or next(answers_b),
                child_runner=_child,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                monotonic=lambda: now["t"],
                sleep_fn=_sleep,
                _allow_sparse_file_for_tests=True,
            )
        assert len(prompts_b) == 2
        assert "contents:" in prompts_b[1].lower()
        assert str(dirty_disk_path) in prompts_b[1]
        assert _read_head(dirty_disk_path, 512) == dirty_before

    def test_l2_unknown_station_full_batch_and_bad_bundle_refused_before_rpiboot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L2: bad --station, exhausted batch, and bad bundle fail with zero rpiboot calls."""
        from _provision import ledger, writer

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_custom_usb_env(
            tmp_path, monkeypatch, station_names=("Only Station",)
        )
        usb_root = tmp_path / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="10000000aaaa2222")

        rpiboot_calls: list[list[str]] = []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            rpiboot_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # 1. Unknown --station -> refused BEFORE board discovery / rpiboot!
        with pytest.raises((ledger.LedgerError, writer.WriteError), match="not listed in batch"):
            writer.write_station(
                batch_file,
                station_name="No Such Station",
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                sys_usb_root=usb_root,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []

        # 2. Unknown --station on replace --usb -> refused with 0 rpiboot calls!
        with pytest.raises((writer.WriteError, ledger.LedgerError)):
            writer.replace_station(
                batch_file,
                station_name="No Such Station",
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                sys_usb_root=usb_root,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []

        # 3. Exhausted batch (all stations written) -> refused with 0 rpiboot calls!
        lp = ledger.ledger_path_for_batch(batch_file)
        ledger.record_write_completed(
            lp,
            batch_id="review2-batch",
            station_id=ledger.generate_uuid7(),
            name="Only Station",
            host="silvasonic-only-station",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(model="SD", size_bytes=_DISK_64GB, serial="SER-1"),
        )
        with pytest.raises(writer.WriteError, match=r"no unwritten|already"):
            writer.write_station(
                batch_file,
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                sys_usb_root=usb_root,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []

        # 4. Bundle failing SHA check -> refused BEFORE any board / rpiboot!
        bad_batch = tmp_path / "bad_bundle.toml"
        bad_batch.write_text(
            batch_file.read_text(encoding="utf-8").replace(built.bundle_sha256, "0" * 64),
            encoding="utf-8",
        )
        from _provision import bundle_cache

        with pytest.raises((bundle_cache.BundleCheckError, writer.WriteError)):
            writer.write_station(
                bad_batch,
                rpiboot=True,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                sys_usb_root=usb_root,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []

    def test_l3_damaged_bootloaders_json_set_aside_and_board_flashed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L3: corrupt bootloaders.json is named, moved aside, and does not block auto/always."""
        from _provision import bootloader, writer, writer_child

        built, cache_dir, model_cache, batch_file, helper, gadget = _setup_custom_usb_env(
            tmp_path, monkeypatch, station_names=("Auto St", "Always St")
        )
        usb_root = tmp_path / "sys_usb"
        serial = "10000000cccc3333"
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="3")
        bl_cache = bootloader.default_bootloader_cache_path(cache_dir)

        modes: tuple[bootloader.BootloaderMode, ...] = ("auto", "always")
        for idx, mode in enumerate(modes):
            bl_cache.parent.mkdir(parents=True, exist_ok=True)
            bl_cache.write_text("{corrupt truncated json", encoding="utf-8")

            disk_path = _make_sparse(tmp_path / f"disk_{idx}.raw")
            active_disks: list[Any] = []
            now = {"t": 0.0}
            flashed = {"n": 0}
            replugged = {"done": False}
            msgs: list[str] = []

            def _rpiboot(
                cmd: list[str],
                *,
                _flashed: dict[str, int] = flashed,
                _active: list[Any] = active_disks,
                _dp: Path = disk_path,
                _i: int = idx,
                **_kw: Any,
            ) -> subprocess.CompletedProcess[bytes]:
                if "-j" in cmd:
                    d_idx, j_idx = cmd.index("-d"), cmd.index("-j")
                    sha = hashlib.sha256(
                        (Path(cmd[d_idx + 1]) / "pieeprom.bin").read_bytes()
                    ).hexdigest()
                    (Path(cmd[j_idx + 1]) / f"{serial}.json").write_text(
                        json.dumps({"EEPROM_UPDATE": "SUCCESS", "EEPROM_HASH": sha}),
                        encoding="utf-8",
                    )
                    _flashed["n"] += 1
                    shutil.rmtree(usb_root / "1-2.1")
                else:
                    _active.append(
                        _disk_for_usb_port(
                            _dp, name=f"sd{chr(98 + _i)}", serial=f"S{_i}", usb_port="1-2.1"
                        )
                    )
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            def _sleep(
                _dt: float,
                *,
                _now: dict[str, float] = now,
                _flashed: dict[str, int] = flashed,
                _replugged: dict[str, bool] = replugged,
                _i: int = idx,
            ) -> None:
                _now["t"] += 0.5
                if _flashed["n"] > 0 and not _replugged["done"]:
                    _replugged["done"] = True
                    _make_usb_board(usb_root, "1-2.1", serial=serial, devnum=str(10 + _i))

            def _facts(_active: list[Any] = active_disks) -> list[Any]:
                return list(_active)

            def _child(
                plan_path: Path, *, _active: list[Any] = active_disks, **_kw: Any
            ) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                return writer_child.execute_write_plan(
                    plan, facts_reader=lambda: list(_active), _allow_sparse_file_for_tests=True
                )

            res = writer.write_station(
                batch_file,
                rpiboot=True,
                bootloader_mode=mode,
                gadget_dir=gadget,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=_facts,
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                child_runner=_child,
                progress_fn=msgs.append,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                monotonic=lambda _now=now: _now["t"],
                sleep_fn=_sleep,
                _allow_sparse_file_for_tests=True,
            )
            assert res.bootloader_status == "written"
            assert flashed["n"] == 1
            # Damaged file was moved aside and replaced with valid JSON containing this board.
            aside = list(cache_dir.glob("bootloaders.json.corrupt*"))
            assert len(aside) >= idx + 1
            assert any("bootloaders.json" in m for m in msgs)
            parsed = json.loads(bl_cache.read_text(encoding="utf-8"))
            assert serial in parsed["boards"]

    def test_l4_kill_three_surviving_mutants(self, tmp_path: Path) -> None:
        """L4: kill the 3 surviving mutants named in usb1_review_2.md."""
        from _provision import bootloader, ledger, lifecycle

        # Mutant 1 (bootloader.py:354): poll misses absence, new devnum present for 3 s.
        usb_root = tmp_path / "sys_usb"
        serial = "10000000dddd4444"
        old_board = bootloader.UsbBootBoard(usb_port="1-2.1", serial=serial, devnum="5")
        # Board is ALREADY present with a NEW devnum ("9"), never observed absent!
        _make_usb_board(usb_root, "1-2.1", serial=serial, devnum="9")

        # (1a) Must NOT return prematurely before stable_s (3.0 s) elapses.
        clk_short = {"t": 0.0}
        with pytest.raises(bootloader.BootloaderError, match="did not return"):
            bootloader.wait_for_board_replug(
                old_board,
                sys_usb_root=usb_root,
                stable_s=3.0,
                timeout_s=2.5,
                poll_interval_s=0.5,
                monotonic=lambda: clk_short["t"],
                sleep_fn=lambda dt: clk_short.__setitem__("t", clk_short["t"] + dt),
                max_polls=50,
            )

        # (1b) MUST return once new devnum stays continuously present for >= 3.0 s!
        clk_ok = {"t": 0.0}
        ret = bootloader.wait_for_board_replug(
            old_board,
            sys_usb_root=usb_root,
            stable_s=3.0,
            timeout_s=10.0,
            poll_interval_s=0.5,
            monotonic=lambda: clk_ok["t"],
            sleep_fn=lambda dt: clk_ok.__setitem__("t", clk_ok["t"] + dt),
            max_polls=50,
        )
        assert ret.devnum == "9"
        assert clk_ok["t"] >= 3.0

        # Mutant 2 (bootloader.py:336): pinned_usb_port MUST be enforced during replug wait.
        usb_root2 = tmp_path / "sys_usb2"
        # Same serial returns ONLY on wrong port 1-2.2 while pinned to 1-2.1 -> must NOT accept!
        _make_usb_board(usb_root2, "1-2.2", serial=serial, devnum="12")
        clk_pin = {"t": 0.0}
        with pytest.raises(bootloader.BootloaderError, match="did not return"):
            bootloader.wait_for_board_replug(
                old_board,
                pinned_usb_port="1-2.1",
                sys_usb_root=usb_root2,
                timeout_s=5.0,
                poll_interval_s=0.5,
                monotonic=lambda: clk_pin["t"],
                sleep_fn=lambda dt: clk_pin.__setitem__("t", clk_pin["t"] + dt),
                max_polls=50,
            )
        # Once it appears on pinned port 1-2.1 -> accepted!
        clk_pin2 = {"t": 0.0}

        def _sleep_move(dt: float) -> None:
            clk_pin2["t"] += dt
            if clk_pin2["t"] >= 1.0 and not (usb_root2 / "1-2.1").exists():
                _make_usb_board(usb_root2, "1-2.1", serial=serial, devnum="15")

        ret_pin = bootloader.wait_for_board_replug(
            old_board,
            pinned_usb_port="1-2.1",
            sys_usb_root=usb_root2,
            timeout_s=10.0,
            poll_interval_s=0.5,
            monotonic=lambda: clk_pin2["t"],
            sleep_fn=_sleep_move,
            max_polls=50,
        )
        assert ret_pin.usb_port == "1-2.1"

        # Mutant 3 (lifecycle.py): token_status == "pending" returns no_fleet immediately (0 HTTP).
        http_calls = {"n": 0}

        def _must_not_call(
            _method: str,
            _url: str,
            _headers: Mapping[str, str],
            _body: bytes | None,
            _timeout: float,
        ) -> tuple[int, Mapping[str, str], bytes]:
            http_calls["n"] += 1
            raise AssertionError("fleet server must not be polled when token_status == 'pending'")

        emitted: list[str] = []
        f_res = lifecycle.follow_station_first_boot(
            station_name="Pending St",
            station_id=ledger.generate_uuid7(),
            host="silvasonic-pending-st",
            written_at="2026-12-30T00:00:00Z",
            fleet_url="https://fleet.example.invalid",
            fleet_admin_url="https://fleet-admin.example.invalid",
            token_status="pending",
            fleet_transport=_must_not_call,
            progress_fn=emitted.append,
            install_sigint_handler=False,
        )
        assert f_res.outcome == "no_fleet"
        assert http_calls["n"] == 0
        assert any("cannot follow" in ln.lower() for ln in emitted)

    def test_l5_bootloader_older_than_2025_03_10_refused_and_boundary_accepted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L5: pieeprom older than 2025-03-10 is refused with reason; 2025-03-10 is accepted."""
        from _provision import bootloader, series, writer

        old_dir = tmp_path / "old_bl"
        old_dir.mkdir()
        built_old, cache_old, mc_old, batch_old, helper_old, gadget_old = _setup_custom_usb_env(
            old_dir, monkeypatch, station_names=("Old Bl",), rpi_eeprom_date="2025-01-01"
        )
        usb_root = old_dir / "sys_usb"
        _make_usb_board(usb_root, "1-2.1", serial="10000000eeee5555")

        rpiboot_calls: list[list[str]] = []

        def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            rpiboot_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        # 1. write --usb refuses old bootloader with reason naming 2025-03-10 and 0 rpiboot calls!
        with pytest.raises(bootloader.BootloaderError, match="2025-03-10"):
            writer.write_station(
                batch_old,
                rpiboot=True,
                gadget_dir=gadget_old,
                keyring_path=built_old.keyring_path,
                cache_dir=cache_old,
                model_cache=mc_old,
                secret_command=[str(helper_old)],
                facts_reader=lambda: [],
                rpiboot_runner=_rpiboot,
                confirm_fn=lambda _p: "y",
                sys_usb_root=usb_root,
                _allow_sparse_file_for_tests=True,
            )
        assert rpiboot_calls == []

        # 2. bootloader command and bootloader-card also refuse < 2025-03-10!
        with pytest.raises(bootloader.BootloaderError, match="2025-03-10"):
            series.flash_bootloaders_many(
                built_old.bundle_path,
                count=1,
                keyring_path=built_old.keyring_path,
                cache_dir=cache_old,
                sys_usb_root=usb_root,
                rpiboot_runner=_rpiboot,
                sudo_session=series.SudoSession(enabled=False),
                output_stream=io.StringIO(),
                install_sigint_handler=False,
                max_polls=10,
            )
        card_path = _make_sparse(old_dir / "card.raw", 512 * 1024 * 1024)
        with pytest.raises(bootloader.BootloaderError, match="2025-03-10"):
            writer.write_bootloader_card(
                built_old.bundle_path,
                device=card_path,
                keyring_path=built_old.keyring_path,
                cache_dir=cache_old,
                facts_reader=lambda: [],
                confirm_fn=lambda _p: "y",
                _allow_sparse_file_for_tests=True,
            )

        # 3. Exact boundary 2025-03-10 is ACCEPTED by extract_bootloader_from_root_img!
        ok_dir = tmp_path / "ok_bl"
        ok_dir.mkdir()
        built_ok, cache_ok, _mc_ok, _b_ok, _h_ok, _g_ok = _setup_custom_usb_env(
            ok_dir, monkeypatch, station_names=("Boundary Bl",), rpi_eeprom_date="2025-03-10"
        )
        from _provision import bundle_cache

        verified = bundle_cache.prepare_verified_bundle_images(
            built_ok.bundle_path,
            expected_sha256=built_ok.bundle_sha256,
            keyring_path=built_ok.keyring_path,
            cache_dir=cache_ok,
        )
        payload = bootloader.extract_bootloader_from_root_img(verified.root_img_path)
        assert payload.date == "2025-03-10"
