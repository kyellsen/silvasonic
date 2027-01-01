"""Red-first unit tests for review 3 at ``13a91d72e`` (Findings 1-4 + settle-swap note).

Covers:
- Finding 1 (medium): Every notice from ``write`` reaches the series display and JSON events
  with slot and station; pending tokens and their reasons appear in the ``finished`` event,
  the end table, and a closing ``provision.py enrol`` line while keeping exit code 0;
  missing ``SILVASONIC_FLEET_ADMIN_URL`` with ``fleet_url`` set is announced before the one
  confirmation (without refusing); a failed medium that may carry a station's identity is
  named with a wipe/destroy warning on failure and again in the end table; no secret, token,
  or password hash ever leaks through forwarded notices. Both readers and USB loops covered.
- Finding 2 (low): A running bootloader flash (and ``rpiboot``) is never cut off by Ctrl-C;
  it finishes within its time limit, records the result in ``bootloaders.json``, prints a
  one-sentence notice on the first and second Ctrl-C, starts no new flash after the first
  Ctrl-C, and exits only after ``rpiboot`` is gone. Covered for ``bootloader``,
  ``write-many --source usb``, ``write --usb``, and ``boot_rpiboot_usb_disk_mode``.
- Finding 3 (low): Stations held by another live process are listed as
  ``Held by another process`` in the end table / JSON summary and yield exit code 3 while
  unfinished.
- Finding 4 (low) & notes: Exact ``exhausted`` event/sentence and per-reader ``exhausted``
  step; USB loop exhaustion when another process takes the last station; ``batch_exhausted``
  reset when a sibling fails while another worker is still active; and settle-timer reset
  when a card is swapped within ``settle_s`` on the same path and size.
"""

from __future__ import annotations

import io
import json
import os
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

from tests.unit._provision_fixtures import TEST_BCRYPT_HASH  # noqa: E402
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _WIFI_PSK,
    _make_sparse,
    _setup_batch,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_disk as _disk_for_reader,
)
from tests.unit.test_provision_mass_usb import (  # noqa: E402
    _disk_for_usb_port,
    _make_usb_board,
    _setup_usb_series_env,
)


def _enable_fleet_url(batch_file: Path, *, url: str = "https://fleet.example.invalid") -> None:
    text = batch_file.read_text(encoding="utf-8")
    assert "fleet_url =" not in text
    if 'group = "forest-a"' in text:
        updated = text.replace('group = "forest-a"', f'fleet_url = "{url}"\ngroup = "forest-a"')
    else:
        assert 'group = "' in text
        updated = text.replace('group = "', f'fleet_url = "{url}"\ngroup = "', 1)
    batch_file.write_text(updated, encoding="utf-8")


def _down_transport(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("connection refused")


def _make_fake_rpiboot_sudo(
    bin_dir: Path,
    *,
    pid_file: Path,
    sleep_s: float,
    write_meta_success: bool = True,
) -> Path:
    """Create a stand-in ``sudo`` that simulates a multi-second ``rpiboot`` flash."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    sudo_script = bin_dir / "sudo"
    sudo_script.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, json, os, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "if '-v' in args and not any('rpiboot' in a for a in args):\n"
        "    raise SystemExit(0)\n"
        "if any('rpiboot' in a for a in args):\n"
        f"    pf = pathlib.Path({str(pid_file)!r})\n"
        "    tmp = pf.with_suffix('.tmp')\n"
        "    tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
        "    os.replace(tmp, pf)\n"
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
        f"    time.sleep({sleep_s!r})\n"
        f"    if {write_meta_success!r} and meta_dir is not None and flash_dir is not None:\n"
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
    os.chmod(sudo_script, 0o700)
    return sudo_script


def _proc_is_alive(pid: int) -> bool:
    proc_stat = Path(f"/proc/{pid}/stat")
    if not proc_stat.exists():
        return False
    try:
        state = proc_stat.read_text(encoding="ascii").rsplit(")", 1)[1].split()[0]
    except OSError, IndexError:
        return False
    return state not in {"Z", "X"}


class TestMassReview5Findings:
    """Red-first reproduction suite for Findings 1-4 and notes from review 3 at 13a91d72e."""

    @pytest.mark.parametrize("source", ["readers", "usb"])
    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("admin_url", [None, "https://fleet-admin.example.invalid"])
    def test_r5_f1a_series_surfaces_pending_token_notices_table_and_enrol_cmd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        json_mode: bool,
        admin_url: str | None,
    ) -> None:
        """Finding 1a: notices, pre-confirm admin URL note, finished/table pending token, enrol."""
        from _provision import series, writer_child

        prompts: list[str] = []
        out_buf = io.StringIO()
        now = {"t": 0.0}

        if source == "readers":
            built, cache_dir, model_cache, batch_file, helper = _setup_batch(
                tmp_path, station_names=("Offline One",)
            )
            _enable_fleet_url(batch_file)
            c1 = _make_sparse(tmp_path / "c1.raw")
            d1 = _disk_for_reader(c1, name="sdb", serial="F1A-R1", by_path="pci-f1a-lun0")
            phase = {"p": 0}

            def _facts_r() -> list[Any]:
                return [] if phase["p"] == 0 else [d1]

            def _child_r(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                return writer_child.execute_write_plan(
                    plan,
                    facts_reader=_facts_r,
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
                fleet_admin_url=admin_url,
                fleet_transport=_down_transport,
                facts_reader=_facts_r,
                confirm_fn=lambda p: (prompts.append(p), "y")[1],
                child_runner=_child_r,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=out_buf,
                json_mode=json_mode,
                is_tty=False,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.01),
                    phase.__setitem__("p", 1),
                    now.__setitem__("t", now["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
        else:
            built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
                tmp_path, monkeypatch, station_names=("Offline One",)
            )
            _enable_fleet_url(batch_file)
            usb_root = tmp_path / "sys_usb"
            _make_usb_board(usb_root, "1-2.1", serial="10000000f1a00001", devnum="4")
            sd = _make_sparse(tmp_path / "sd.raw")
            d_usb = _disk_for_usb_port(sd, name="sdb", serial="F1A-U1", usb_port="1-2.1")
            lock = threading.Lock()
            active_disks: list[Any] = []

            def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
                with lock:
                    active_disks[:] = [d_usb]
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            def _facts_u() -> list[Any]:
                with lock:
                    return list(active_disks)

            def _child_u(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                return writer_child.execute_write_plan(
                    plan,
                    facts_reader=_facts_u,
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
                fleet_admin_url=admin_url,
                fleet_transport=_down_transport,
                facts_reader=_facts_u,
                confirm_fn=lambda p: (prompts.append(p), "y")[1],
                child_runner=_child_u,
                rpiboot_runner=_rpiboot,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=out_buf,
                json_mode=json_mode,
                is_tty=False,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.01),
                    now.__setitem__("t", now["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )

        assert res.exit_code == 0, "offline writing with pending token must keep exit code 0"
        assert len(res.written) == 1
        assert res.written[0].token_status == "pending"
        expected_reason = "not_configured" if admin_url is None else "unreachable"
        assert res.written[0].token_pending_reason == expected_reason

        # Missing admin URL with fleet_url set MUST be announced before confirmation (no refusal).
        assert prompts
        if admin_url is None:
            assert "SILVASONIC_FLEET_ADMIN_URL" in prompts[0] or "admin" in prompts[0].lower()
            assert "pending" in prompts[0].lower() or "enrol" in prompts[0].lower()

        raw_out = out_buf.getvalue()
        if json_mode:
            events = [json.loads(line) for line in raw_out.splitlines() if line.strip()]
            notices = [e for e in events if e.get("event") == "notice"]
            assert any(
                e.get("station") == "Offline One"
                and e.get("slot")
                and "pending" in str(e.get("message", "")).lower()
                for e in notices
            ), f"expected notice event with slot & station for pending token; got {notices!r}"
            finished = [e for e in events if e.get("event") == "finished"]
            assert len(finished) == 1
            assert finished[0].get("token_status") == "pending"
            assert finished[0].get("token_pending_reason") == expected_reason
            summaries = [e for e in events if e.get("event") == "summary"]
            assert len(summaries) == 1
            assert summaries[0]["written"][0].get("token_status") == "pending"
            assert summaries[0]["written"][0].get("token_pending_reason") == expected_reason
            assert "Offline One" in summaries[0].get("pending_enrol", [])
        else:
            assert "Offline One" in raw_out
            assert "pending" in raw_out.lower()
            assert (
                expected_reason in raw_out
                or "not configured" in raw_out.lower()
                or "unreachable" in raw_out.lower()
            )
            assert "provision.py enrol" in raw_out

    @pytest.mark.parametrize("source", ["readers", "usb"])
    def test_r5_f1b_failed_medium_carrying_identity_named_on_failure_and_end_table(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        """Finding 1b: failed medium that may carry station identity is named to wipe/destroy."""
        from _provision import ledger, series, writer, writer_child

        out_buf = io.StringIO()
        now = {"t": 0.0}
        state = {"fail_first": True}

        if source == "readers":
            built, cache_dir, model_cache, batch_file, helper = _setup_batch(
                tmp_path, station_names=("Twin Station",)
            )
            c1 = _make_sparse(tmp_path / "c1.raw")
            c2 = _make_sparse(tmp_path / "c2.raw")
            d1 = _disk_for_reader(c1, name="sdb", serial="CARD-A", by_path="pci-twin-lun0")
            d2 = _disk_for_reader(c2, name="sdc", serial="CARD-B", by_path="pci-twin-lun1")
            phase = {"p": 0}

            def _facts_r() -> list[Any]:
                if phase["p"] == 0:
                    return []
                return [d1] if state["fail_first"] else [d1, d2]

            def _child_r(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                res_w = writer_child.execute_write_plan(
                    plan,
                    facts_reader=_facts_r,
                    progress_fn=kw.get("progress_fn"),
                    _allow_sparse_file_for_tests=True,
                )
                if state["fail_first"]:
                    state["fail_first"] = False
                    raise writer.WriteError(
                        "privileged writer child failed: read-back of gpt: Input/output error"
                    )
                return res_w

            res = series.write_many(
                batch_file,
                source="readers",
                parallel=1,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                facts_reader=_facts_r,
                confirm_fn=lambda _p: "y",
                child_runner=_child_r,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=out_buf,
                is_tty=False,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.01),
                    phase.__setitem__("p", 1),
                    now.__setitem__("t", now["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
            slot_token = "Reader 1"
        else:
            built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
                tmp_path, monkeypatch, station_names=("Twin Station",)
            )
            usb_root = tmp_path / "sys_usb"
            _make_usb_board(usb_root, "1-2.1", serial="10000000bbbb0001", devnum="4")
            sd1 = _make_sparse(tmp_path / "sd1.raw")
            sd2 = _make_sparse(tmp_path / "sd2.raw")
            d1 = _disk_for_usb_port(sd1, name="sdb", serial="USB-CARD-A", usb_port="1-2.1")
            d2 = _disk_for_usb_port(sd2, name="sdc", serial="USB-CARD-B", usb_port="1-2.2")
            lock = threading.Lock()
            active_disks: list[Any] = []

            def _rpiboot(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
                with lock:
                    if "10000000bbbb0001" in cmd:
                        active_disks[:] = [d1]
                    else:
                        active_disks[:] = [d1, d2]
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            def _facts_u() -> list[Any]:
                with lock:
                    return list(active_disks)

            def _child_u(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
                plan = writer_child.load_write_plan(plan_path)
                res_w = writer_child.execute_write_plan(
                    plan,
                    facts_reader=_facts_u,
                    progress_fn=kw.get("progress_fn"),
                    _allow_sparse_file_for_tests=True,
                )
                if state["fail_first"]:
                    state["fail_first"] = False
                    _make_usb_board(usb_root, "1-2.2", serial="10000000bbbb0002", devnum="5")
                    raise writer.WriteError(
                        "privileged writer child failed: read-back of gpt: Input/output error"
                    )
                return res_w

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
                facts_reader=_facts_u,
                confirm_fn=lambda _p: "y",
                child_runner=_child_u,
                rpiboot_runner=_rpiboot,
                sys_usb_root=usb_root,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=out_buf,
                is_tty=False,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.01),
                    now.__setitem__("t", now["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
            slot_token = "port 1-2.1"

        ids = {e.station_id for e in ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))}
        assert len(res.written) == 1
        assert len(res.failed) == 1
        assert len(ids) == 1
        assert res.failed[0].may_carry_identity is True

        # Must warn on failure AND again in the end table!
        full_out = out_buf.getvalue()
        table_text = series.format_series_summary_table(res)
        pre_table = full_out.split("Series summary", 1)[0]
        assert slot_token in pre_table
        assert "Twin Station" in pre_table
        assert "wiped or destroyed" in pre_table.lower()
        assert slot_token in table_text
        assert "Twin Station" in table_text
        assert "wiped or destroyed" in table_text.lower()

    def test_r5_f1c_no_secret_token_or_hash_leaks_through_forwarded_notices(
        self, tmp_path: Path
    ) -> None:
        """Finding 1c: gateway hash, Wi-Fi PSK, and fleet token never leak via notices."""
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Secret Check",)
        )
        _enable_fleet_url(batch_file)
        leaked_token = "sft_0123456789abcdef0123456789abcdef"
        leaked_token_alt = "silvasonic_st_0123456789abcdef0123456789abcdef"
        now = {"t": 0.0}

        for json_mode in (False, True):
            c1 = _make_sparse(tmp_path / f"c1_{json_mode}.raw")
            d1 = _disk_for_reader(c1, name="sdb", serial=f"F1C-{json_mode}", by_path="pci-f1c-lun0")
            phase = {"p": 0}

            def _facts(disk: Any = d1, ph: dict[str, int] = phase) -> list[Any]:
                return [] if ph["p"] == 0 else [disk]

            def _leaky_transport(*_a: Any, **_k: Any) -> Any:
                raise OSError(
                    f"upstream error exposing {TEST_BCRYPT_HASH} {_WIFI_PSK} "
                    f"{leaked_token} {leaked_token_alt}"
                )

            def _child(plan_path: Path, _f: Any = _facts, **kw: Any) -> writer_child.WriteResult:
                pfn = kw.get("progress_fn")
                if pfn is not None:
                    pfn(
                        f"Notice leaking {TEST_BCRYPT_HASH} and {_WIFI_PSK} and "
                        f"{leaked_token} and {leaked_token_alt}"
                    )
                plan = writer_child.load_write_plan(plan_path)
                return writer_child.execute_write_plan(
                    plan,
                    facts_reader=_f,
                    progress_fn=pfn,
                    _allow_sparse_file_for_tests=True,
                )

            out_buf = io.StringIO()
            # Use a fresh ledger copy per mode by removing ledger before second run.
            ledger_p = batch_file.with_suffix(".ledger.jsonl")
            ledger_p.unlink(missing_ok=True)
            claims_p = ledger_p.with_name(f".{ledger_p.name}.claims.json")
            claims_p.unlink(missing_ok=True)

            res = series.write_many(
                batch_file,
                source="readers",
                parallel=1,
                keyring_path=built.keyring_path,
                cache_dir=cache_dir,
                model_cache=model_cache,
                secret_command=[str(helper)],
                fleet_admin_url="https://fleet-admin.example.invalid",
                fleet_transport=_leaky_transport,
                facts_reader=_facts,
                confirm_fn=lambda _p: "y",
                child_runner=_child,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=out_buf,
                json_mode=json_mode,
                is_tty=False,
                monotonic=lambda: now["t"],
                sleep_fn=lambda _dt, ph=phase: (
                    time.sleep(0.01),
                    ph.__setitem__("p", 1),
                    now.__setitem__("t", now["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
            assert len(res.written) == 1
            text = out_buf.getvalue() + series.format_series_summary_table(res)
            assert TEST_BCRYPT_HASH not in text
            assert _WIFI_PSK not in text
            assert leaked_token not in text
            assert leaked_token_alt not in text
            assert "[REDACTED]" in text

    @pytest.mark.parametrize("cmd", ["bootloader", "write-many", "write-usb", "usb-disk-mode"])
    def test_r5_f2_ctrl_c_never_cuts_off_running_rpiboot_and_records_result(
        self, tmp_path: Path, cmd: str
    ) -> None:
        """Finding 2: 1st & 2nd Ctrl-C wait for running rpiboot/flash, record it, leave no child."""
        with pytest.MonkeyPatch.context() as mp:
            built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
                tmp_path, mp, station_names=("Flash One", "Flash Two")
            )
        usb_root = tmp_path / "sys_usb"
        serial1 = "10000000f2aa0001"
        serial2 = "10000000f2aa0002"
        _make_usb_board(usb_root, "1-2.1", serial=serial1, devnum="4")
        if cmd in {"bootloader", "write-many"}:
            # Second board waiting in USB boot mode must NOT start flashing after 1st Ctrl-C.
            _make_usb_board(usb_root, "1-2.2", serial=serial2, devnum="5")

        fake_bin = tmp_path / "fakebin"
        pid_file = tmp_path / "rpiboot.pid"
        # Use 6.0 s for write-many (exceeds old thr.join(timeout=5.0)) and 3.0 s for bootloader
        # (exceeds old thr.join(timeout=2.0)) so the red-first test reliably catches premature exit!
        sleep_s = 6.0 if cmd == "write-many" else (3.0 if cmd == "bootloader" else 1.5)
        _make_fake_rpiboot_sudo(fake_bin, pid_file=pid_file, sleep_s=sleep_s)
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
                "parallel=1, rpiboot_timeout_s=30)\n"
                "raise SystemExit(res.exit_code)\n"
            )
        elif cmd == "write-many":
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
                "rpiboot_timeout_s=30)\n"
                "raise SystemExit(res.exit_code)\n"
            )
        elif cmd == "write-usb":
            code = (
                "from pathlib import Path\n"
                "from _provision import writer\n"
                "try:\n"
                f"    writer.write_station(Path({str(batch_file)!r}), rpiboot=True, "
                f"keyring_path=Path({str(built.keyring_path)!r}), "
                f"cache_dir=Path({str(cache_dir)!r}), "
                f"model_cache=Path({str(model_cache)!r}), "
                f"secret_command=[{str(helper)!r}], "
                "facts_reader=lambda: [], confirm_fn=lambda _p: 'y', "
                f"sys_usb_root=Path({str(usb_root)!r}), "
                f"gadget_dir=Path({str(gadget)!r}), "
                "rpiboot_timeout_s=30)\n"
                "except (KeyboardInterrupt, writer.PreWriteInterruptError) as exc:\n"
                "    print(f'INTERRUPTED: {exc}', flush=True)\n"
                "    raise SystemExit(130)\n"
            )
        else:
            code = (
                "from pathlib import Path\n"
                "from _provision import disks\n"
                "try:\n"
                f"    disks.boot_rpiboot_usb_disk_mode({str(rpiboot_stub)!r}, "
                f"Path({str(gadget)!r}), serial={serial1!r}, timeout_s=30)\n"
                "except KeyboardInterrupt:\n"
                "    print('INTERRUPTED_DISK_MODE', flush=True)\n"
                "    raise SystemExit(130)\n"
                "raise SystemExit(0)\n"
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
            wait_end = time.monotonic() + 30.0
            while not pid_file.exists() and time.monotonic() < wait_end and proc.poll() is None:
                time.sleep(0.05)
            assert pid_file.exists(), (
                f"rpiboot stand-in did not start (rc={proc.poll()}): "
                f"{proc.stdout.read() if proc.stdout else ''}"
            )
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            # Send 1st and 2nd SIGINT while rpiboot is actively running.
            time.sleep(0.25)
            proc.send_signal(signal.SIGINT)
            time.sleep(0.35)
            proc.send_signal(signal.SIGINT)

            rc = proc.wait(timeout=30.0)
            out_text = proc.stdout.read() if proc.stdout is not None else ""
            alive = _proc_is_alive(child_pid)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            if child_pid is not None and _proc_is_alive(child_pid):
                os.kill(child_pid, signal.SIGKILL)

        assert not alive, f"rpiboot process {child_pid} outlived {cmd}!"
        assert rc == 130, f"expected exit 130 after Ctrl-C in {cmd}, got {rc}; out={out_text!r}"
        assert "time limit" in out_text.lower() or "finish" in out_text.lower(), (
            f"expected Ctrl-C notice explaining running rpiboot finishes; out={out_text!r}"
        )

        if cmd in {"bootloader", "write-many", "write-usb"}:
            bl_cache = cache_dir / "bootloaders.json"
            assert bl_cache.is_file(), (
                f"finished bootloader flash was not recorded in bootloaders.json ({cmd}); "
                f"out={out_text!r}"
            )
            doc = json.loads(bl_cache.read_text(encoding="utf-8"))
            assert serial1 in doc.get("boards", {}), (
                f"board {serial1} missing from bootloaders.json: {doc!r}"
            )
            if cmd in {"bootloader", "write-many"}:
                assert serial2 not in doc.get("boards", {}), (
                    f"second board {serial2} started flashing after Ctrl-C: {doc!r}"
                )

    @pytest.mark.parametrize("source", ["readers", "usb"])
    def test_r5_f3_station_held_by_another_process_listed_and_exits_3(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        """Finding 3: station held by another process is listed as held and returns exit code 3."""
        from _provision import ledger, series

        other = subprocess.Popen(["sleep", "60"])
        try:
            if source == "readers":
                built, cache_dir, model_cache, batch_file, helper = _setup_batch(
                    tmp_path, station_names=("Held One",)
                )
                c1 = _make_sparse(tmp_path / "c1.raw")
                d1 = _disk_for_reader(c1, name="sdb", serial="F3-H1", by_path="pci-f3h-lun0")
                started = {"yes": False}

                def _confirm_claim(_p: str) -> str:
                    lp = ledger.ledger_path_for_batch(batch_file)
                    code = (
                        f"import os, sys; sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
                        "from pathlib import Path\n"
                        "from _provision import ledger\n"
                        f"os.getpid = lambda: {other.pid}\n"
                        f"ledger.reserve_station_for_write(Path({str(lp)!r}), "
                        "batch_id='series-2027', "
                        "candidates=[('Held One', 'silvasonic-held-one')])\n"
                    )
                    subprocess.run([sys.executable, "-c", code], check=True)
                    return "y"

                now = {"t": 0.0}
                out_buf = io.StringIO()
                res = series.write_many(
                    batch_file,
                    source="readers",
                    parallel=1,
                    keyring_path=built.keyring_path,
                    cache_dir=cache_dir,
                    model_cache=model_cache,
                    secret_command=[str(helper)],
                    facts_reader=lambda: [] if not started["yes"] else [d1],
                    confirm_fn=_confirm_claim,
                    settle_s=0.0,
                    poll_interval_s=0.0,
                    output_stream=out_buf,
                    is_tty=False,
                    monotonic=lambda: now["t"],
                    sleep_fn=lambda _dt: (
                        time.sleep(0.005),
                        started.__setitem__("yes", True),
                        now.__setitem__("t", now["t"] + 0.5),
                    )[0],
                    install_sigint_handler=False,
                    max_polls=2000,
                    _allow_sparse_file_for_tests=True,
                )
            else:
                built, cache_dir, model_cache, batch_file, helper, gadget = _setup_usb_series_env(
                    tmp_path, monkeypatch, station_names=("Held One",)
                )
                usb_root = tmp_path / "sys_usb"
                _make_usb_board(usb_root, "1-2.1", serial="10000000f3000001", devnum="4")

                def _confirm_claim_u(_p: str) -> str:
                    lp = ledger.ledger_path_for_batch(batch_file)
                    code = (
                        f"import os, sys; sys.path.insert(0, {str(PROVISION_ROOT)!r})\n"
                        "from pathlib import Path\n"
                        "from _provision import ledger\n"
                        f"os.getpid = lambda: {other.pid}\n"
                        f"ledger.reserve_station_for_write(Path({str(lp)!r}), "
                        "batch_id='usb-batch', "
                        "candidates=[('Held One', 'silvasonic-held-one')])\n"
                    )
                    subprocess.run([sys.executable, "-c", code], check=True)
                    return "y"

                now = {"t": 0.0}
                out_buf = io.StringIO()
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
                    facts_reader=lambda: [],
                    confirm_fn=_confirm_claim_u,
                    sys_usb_root=usb_root,
                    settle_s=0.0,
                    poll_interval_s=0.0,
                    output_stream=out_buf,
                    is_tty=False,
                    monotonic=lambda: now["t"],
                    sleep_fn=lambda _dt: (
                        time.sleep(0.005),
                        now.__setitem__("t", now["t"] + 0.5),
                    )[0],
                    install_sigint_handler=False,
                    max_polls=2000,
                    _allow_sparse_file_for_tests=True,
                )

            assert res.written == ()
            assert res.held_by_other == ("Held One",)
            assert res.exit_code == 3
            table_text = series.format_series_summary_table(res)
            assert "held by another process" in table_text.lower()
            assert "Held One" in table_text
            assert res.to_summary_dict()["held_by_other"] == ["Held One"]
        finally:
            other.kill()
            other.wait(timeout=5.0)

    def test_r5_f4_exhausted_events_usb_sibling_reset_and_settle_swap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 4 & notes: exhausted events, USB, sibling-failure reset, and settle swap."""
        from _provision import disks, ledger, series, writer_child

        # Sub-case 1: Readers JSON exhausted event + per-reader step="exhausted" (kills
        # f3_silent_readers and f3_silent_slot).
        sub1 = tmp_path / "sub1"
        sub1.mkdir()
        built1, cache1, mc1, bf1, helper1 = _setup_batch(sub1, station_names=("Only One",))
        c1 = _make_sparse(sub1 / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="F4-1", by_path="pci-f4-lun0")
        started1 = {"yes": False}
        now1 = {"t": 0.0}
        out1 = io.StringIO()

        def _confirm_write_last(_p: str) -> str:
            lp = ledger.ledger_path_for_batch(bf1)
            sid = ledger.generate_uuid7()
            ledger.record_write_started(
                lp,
                batch_id="series-2027",
                station_id=sid,
                name="Only One",
                host="silvasonic-only-one",
                bundle_release=built1.release,
                bundle_sha256=built1.bundle_sha256,
            )
            ledger.record_write_completed(
                lp,
                batch_id="series-2027",
                station_id=sid,
                name="Only One",
                host="silvasonic-only-one",
                bundle_release=built1.release,
                bundle_sha256=built1.bundle_sha256,
                medium=ledger.MediumRecord(
                    model="Other",
                    serial="OTH-1",
                    size_bytes=64 * 1000**3,
                    gpt_guid="11111111-1111-4111-8111-111111111111",
                ),
                way="reader",
            )
            return "y"

        res1 = series.write_many(
            bf1,
            source="readers",
            parallel=1,
            keyring_path=built1.keyring_path,
            cache_dir=cache1,
            model_cache=mc1,
            secret_command=[str(helper1)],
            facts_reader=lambda: [] if not started1["yes"] else [d1],
            confirm_fn=_confirm_write_last,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=out1,
            json_mode=True,
            is_tty=False,
            monotonic=lambda: now1["t"],
            sleep_fn=lambda _dt: (
                time.sleep(0.005),
                started1.__setitem__("yes", True),
                now1.__setitem__("t", now1["t"] + 0.5),
            )[0],
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res1.exit_code == 0
        evs1 = [json.loads(ln) for ln in out1.getvalue().splitlines() if ln.strip()]
        assert any(e.get("event") == "exhausted" and e.get("step") == "exhausted" for e in evs1), (
            f"missing per-reader exhausted slot event: {evs1!r}"
        )
        assert any(
            e.get("event") == "exhausted"
            and "no unclaimed stations remain in batch" in str(e.get("message", "")).lower()
            for e in evs1
        ), f"missing top-level exhausted event sentence: {evs1!r}"

        # Sub-case 2: USB loop exhausted when another process writes the last station (kills
        # f3_usb_never_exhausted).
        sub2 = tmp_path / "sub2"
        sub2.mkdir()
        built2, cache2, mc2, bf2, helper2, gadget2 = _setup_usb_series_env(
            sub2, monkeypatch, station_names=("Usb Last",)
        )
        usb2 = sub2 / "sys_usb"
        _make_usb_board(usb2, "1-2.1", serial="10000000f4000001", devnum="4")
        now2 = {"t": 0.0}
        out2 = io.StringIO()

        def _confirm_write_last_usb(_p: str) -> str:
            lp = ledger.ledger_path_for_batch(bf2)
            sid = ledger.generate_uuid7()
            ledger.record_write_started(
                lp,
                batch_id="usb-batch",
                station_id=sid,
                name="Usb Last",
                host="silvasonic-usb-last",
                bundle_release=built2.release,
                bundle_sha256=built2.bundle_sha256,
            )
            ledger.record_write_completed(
                lp,
                batch_id="usb-batch",
                station_id=sid,
                name="Usb Last",
                host="silvasonic-usb-last",
                bundle_release=built2.release,
                bundle_sha256=built2.bundle_sha256,
                medium=ledger.MediumRecord(
                    model="Other",
                    serial="OTH-U",
                    size_bytes=64 * 1000**3,
                    gpt_guid="22222222-2222-4222-8222-222222222222",
                ),
                way="usb",
            )
            return "y"

        res2 = series.write_many(
            bf2,
            source="usb",
            parallel=1,
            bootloader_mode="never",
            follow=False,
            gadget_dir=gadget2,
            keyring_path=built2.keyring_path,
            cache_dir=cache2,
            model_cache=mc2,
            secret_command=[str(helper2)],
            facts_reader=lambda: [],
            confirm_fn=_confirm_write_last_usb,
            sys_usb_root=usb2,
            settle_s=0.0,
            poll_interval_s=0.0,
            output_stream=out2,
            json_mode=True,
            is_tty=False,
            monotonic=lambda: now2["t"],
            sleep_fn=lambda _dt: (
                time.sleep(0.005),
                now2.__setitem__("t", now2["t"] + 0.5),
            )[0],
            install_sigint_handler=False,
            max_polls=2000,
            _allow_sparse_file_for_tests=True,
        )
        assert res2.exit_code == 0 and res2.written == ()
        evs2 = [json.loads(ln) for ln in out2.getvalue().splitlines() if ln.strip()]
        assert any(
            e.get("event") == "exhausted"
            and "no unclaimed stations remain in batch" in str(e.get("message", "")).lower()
            for e in evs2
        ), f"USB loop did not emit exhausted event: {evs2!r}"

        # Sub-case 3: Reset after failed sibling while another sibling is STILL running (kills
        # f3_no_reset_after_failure!). 3 stations in batch (target_count=3), another process
        # writes St3 during confirmation so only St1 and St2 remain:
        #   - Reader 1 claims St1, Reader 2 claims St2.
        #   - Since 2 < target_count(3), Reader 3 inspects, hits reservation is None ->
        #     batch_exhausted=True + step="exhausted".
        #   - Reader 1 FAILS (returning St1 to queue) while Reader 2 holds its worker open
        #     until Reader 3 starts writing St1!
        sub3 = tmp_path / "sub3"
        sub3.mkdir()
        built3, cache3, mc3, bf3, helper3 = _setup_batch(sub3, station_names=("St1", "St2", "St3"))
        s3_c1 = _make_sparse(sub3 / "c1.raw")
        s3_c2 = _make_sparse(sub3 / "c2.raw")
        s3_c3 = _make_sparse(sub3 / "c3.raw")
        s3_d1 = _disk_for_reader(s3_c1, name="sdb", serial="S3-1", by_path="pci-s3-lun0")
        s3_d2 = _disk_for_reader(s3_c2, name="sdc", serial="S3-2", by_path="pci-s3-lun1")
        s3_d3 = _disk_for_reader(s3_c3, name="sdd", serial="S3-3", by_path="pci-s3-lun2")

        r1_r2_in_child = threading.Barrier(2, timeout=20.0)
        r3_saw_exhausted = threading.Event()
        r3_started_write = threading.Event()
        started3 = {"yes": False}
        now3 = {"t": 0.0}
        out3 = io.StringIO()

        def _confirm_take_st3(_p: str) -> str:
            lp = ledger.ledger_path_for_batch(bf3)
            sid = ledger.generate_uuid7()
            ledger.record_write_started(
                lp,
                batch_id="series-2027",
                station_id=sid,
                name="St3",
                host="silvasonic-st3",
                bundle_release=built3.release,
                bundle_sha256=built3.bundle_sha256,
            )
            ledger.record_write_completed(
                lp,
                batch_id="series-2027",
                station_id=sid,
                name="St3",
                host="silvasonic-st3",
                bundle_release=built3.release,
                bundle_sha256=built3.bundle_sha256,
                medium=ledger.MediumRecord(
                    model="Other",
                    serial="OTH-3",
                    size_bytes=64 * 1000**3,
                    gpt_guid="33333333-3333-4333-8333-333333333333",
                ),
                way="reader",
            )
            return "y"

        orig_update_slot = series.SeriesDisplay.update_slot

        def _spy_update_slot(self_disp: Any, **kw: Any) -> None:
            orig_update_slot(self_disp, **kw)
            if kw.get("step") == "exhausted":
                r3_saw_exhausted.set()

        # Insert cards 1 and 2 first; once both enter child, insert card 3 so card 3
        # deterministically hits reservation is None while both workers are active!
        two_active = threading.Event()
        active_cnt = {"n": 0}
        cnt_lock = threading.Lock()

        def _facts3_staged() -> list[Any]:
            if not started3["yes"]:
                return []
            if two_active.is_set():
                return [s3_d1, s3_d2, s3_d3]
            return [s3_d1, s3_d2]

        def _child3(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            if plan.device_path in {str(s3_c1), str(s3_c2)}:
                with cnt_lock:
                    active_cnt["n"] += 1
                    if active_cnt["n"] == 2:
                        two_active.set()
                r1_r2_in_child.wait()
                assert r3_saw_exhausted.wait(timeout=15.0), "Reader 3 never hit exhausted"
                if plan.device_path == str(s3_c1):
                    raise disks.DiskRefusalError(disks.RULE_PRE_WRITE, "simulated card 1 failure")
                # Card 2 holds its worker open until Card 3 actually begins writing St1!
                assert r3_started_write.wait(timeout=15.0), (
                    "Reader 3 did not start after Reader 1 failed while Reader 2 was still running"
                )
            elif plan.device_path == str(s3_c3):
                r3_started_write.set()
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts3_staged,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        with monkeypatch.context() as mp3:
            mp3.setattr(series.SeriesDisplay, "update_slot", _spy_update_slot)
            res3 = series.write_many(
                bf3,
                source="readers",
                parallel=3,
                keyring_path=built3.keyring_path,
                cache_dir=cache3,
                model_cache=mc3,
                secret_command=[str(helper3)],
                facts_reader=_facts3_staged,
                confirm_fn=_confirm_take_st3,
                child_runner=_child3,
                settle_s=0.0,
                poll_interval_s=0.0,
                output_stream=out3,
                is_tty=False,
                monotonic=lambda: now3["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.01),
                    started3.__setitem__("yes", True),
                    now3.__setitem__("t", now3["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                stop_after_idle_polls=5,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
        assert len(res3.written) == 2 and res3.left_over == ()
        assert r3_started_write.is_set()

        # Sub-case 4: Swap within settle_s on the same path and size MUST reset the settle timer
        # (kills f1_settle_not_reset_on_removal!).
        sub4 = tmp_path / "sub4"
        sub4.mkdir()
        built4, cache4, mc4, bf4, helper4 = _setup_batch(sub4, station_names=("Swap Settle",))
        c_swap = _make_sparse(sub4 / "swap.raw")
        d_swap = _disk_for_reader(c_swap, name="sdb", serial="SWAP-1", by_path="pci-swap-lun0")
        now4 = {"t": 0.0}
        started4 = {"yes": False}
        inspect_t4: list[float] = []
        real_inspect4 = writer_child.inspect_target_disk

        def _facts4() -> list[Any]:
            if not started4["yes"]:
                return []
            t = now4["t"]
            # Card A present 0.0..1.5, removed at t=2.0, Card B (same path/size) inserted at t=2.5.
            if 1.9 <= t < 2.4:
                return []
            return [d_swap]

        def _spy_inspect4(dev_path: Path, *args: Any, **kwargs: Any) -> writer_child.DiskInspection:
            inspect_t4.append(now4["t"])
            return real_inspect4(dev_path, *args, **kwargs)

        def _child4(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts4,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        with monkeypatch.context() as mp4:
            mp4.setattr(writer_child, "inspect_target_disk", _spy_inspect4)
            res4 = series.write_many(
                bf4,
                source="readers",
                parallel=1,
                keyring_path=built4.keyring_path,
                cache_dir=cache4,
                model_cache=mc4,
                secret_command=[str(helper4)],
                facts_reader=_facts4,
                confirm_fn=lambda _p: "y",
                child_runner=_child4,
                settle_s=3.0,
                poll_interval_s=0.5,
                output_stream=io.StringIO(),
                is_tty=False,
                monotonic=lambda: now4["t"],
                sleep_fn=lambda _dt: (
                    time.sleep(0.005),
                    started4.__setitem__("yes", True)
                    if not started4["yes"]
                    else now4.__setitem__("t", now4["t"] + 0.5),
                )[0],
                install_sigint_handler=False,
                max_polls=2000,
                _allow_sparse_file_for_tests=True,
            )
        assert len(res4.written) == 1
        assert inspect_t4, "card was never inspected"
        assert inspect_t4[0] >= 5.5, (
            f"settle timer did not reset when card was removed at t=2.0 and re-inserted at t=2.5 "
            f"(inspected at t={inspect_t4[0]} < 5.5)"
        )
