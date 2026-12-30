"""Unit tests for ``write-many --source readers``, sudo keepalive, labels, Ctrl-C, and R8 load."""

from __future__ import annotations

import csv
import io
import json
import os
import signal
import sys
import threading
import time
import tracemalloc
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
_WIFI_PSK = "mass1-test-wifi-passphrase-never-leak"


def _make_sparse(path: Path, size_bytes: int = _DISK_64GB) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(size_bytes)
    return path


def _read_head(path: Path, nbytes: int = 512) -> bytes:
    with path.open("rb") as fh:
        return fh.read(nbytes)


def _make_disk(
    path: Path,
    *,
    name: str,
    by_path: str,
    serial: str = "MULTISLOT-SHARED",
    size_bytes: int | None = None,
    tran: str = "usb",
    removable: bool = True,
) -> Any:
    from _provision import disks

    st = path.stat()
    return disks.DiskInfo(
        name=name,
        path=str(path),
        real_path=os.path.realpath(str(path)),
        size_bytes=size_bytes if size_bytes is not None else st.st_size,
        tran=tran,
        removable=removable,
        disk_type="disk",
        model="Multi-Slot USB Reader",
        serial=serial,
        st_rdev=st.st_rdev,
        st_ino=st.st_ino,
        is_block_device=False,
        is_regular_file=True,
        by_path=by_path,
    )


def _setup_batch(
    tmp_path: Path,
    *,
    station_names: tuple[str, ...] = ("Alpha North", "Beta South", "Gamma East"),
    include_rpi_eeprom: bool = True,
) -> tuple[Any, Path, Path, Path, Path]:
    built = build_test_slot_bundle(
        tmp_path / "bundle_src",
        include_rpi_eeprom=include_rpi_eeprom,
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
    batch_file = tmp_path / "series-2027.toml"
    st_blocks = "\n".join(f'[[stations]]\nname = "{n}"\n' for n in station_names)
    batch_file.write_text(
        f'[batch]\nid = "series-2027"\nbundle = "{built.bundle_path}"\n'
        f'bundle_sha256 = "{built.bundle_sha256}"\n'
        'group = "forest-a"\nupdate_channel = "stable"\n\n'
        "[defaults]\n"
        "latitude = 54.0\nlongitude = 10.0\n"
        'timezone = "Europe/Berlin"\n'
        'microphone_profile = "generic_usb"\nmicrophones_expected = 1\n'
        'wifi = "bench-wifi"\nwifi_country = "DE"\n'
        'gateway_login = "bench-gateway"\n'
        f'ssh_keys = ["{ssh_pub}"]\n\n'
        f"{st_blocks}",
        encoding="utf-8",
    )
    counter_file = tmp_path / "secret_calls.log"
    helper = tmp_path / "secret_helper.py"
    helper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"with open({str(counter_file)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(f'{sys.argv[1]}:{sys.argv[2]}\\n')\n"
        "kind = sys.argv[1]\n"
        "if kind == 'gateway_login':\n"
        f"    print(json.dumps({{'user': 'operator', 'password_hash': {TEST_BCRYPT_HASH!r}}}))\n"
        "elif kind == 'wifi':\n"
        f"    print(json.dumps({{'ssid': 'BenchNet', 'psk': {_WIFI_PSK!r}}}))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    os.chmod(helper, 0o700)
    return built, cache_dir, model_cache, batch_file, helper


class TestReadersSeriesCoreD1ToD4R1ToR8:
    """D1-D4 & R1-R8: card-reader series, reader reuse guard, parallel, secrets, display, labels."""

    def test_readers_series_confirmation_reuse_guard_parallel_secrets_labels_and_r8_single_unpack(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from _provision import bootloader, bundle_cache, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Alpha North", "Beta South", "Gamma East")
        )
        # Pre-seed 2 boards in bootloaders.json matching this bundle's bootloader so D3a count = 2.
        bl_cache = bootloader.default_bootloader_cache_path(cache_dir)
        prepared_once = bundle_cache.prepare_bundle_and_models(
            built.bundle_path,
            expected_sha256=built.bundle_sha256,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_source_cache=model_cache,
        )
        bl_meta = series._compute_bundle_bootloader_sha(
            prepared_once.root_img_path,
            bootloader_config_path=bootloader.DEFAULT_BOOTLOADER_CONFIG_PATH,
            python_runner=series.run_clean_subprocess,
            redactor=series.SecretRedactor(),
        )
        assert bl_meta is not None
        bootloader.record_board_bootloader(
            bl_cache, serial="10000000aaaa0001", sha256=bl_meta[1], date=bl_meta[0]
        )
        bootloader.record_board_bootloader(
            bl_cache, serial="10000000aaaa0002", sha256=bl_meta[1], date=bl_meta[0]
        )

        # Spy on bundle_cache.prepare_bundle_and_models to prove R8 (called ONCE for whole series!).
        real_prepare = bundle_cache.prepare_bundle_and_models
        prepare_calls = {"n": 0}

        def _spy_prepare(*args: Any, **kwargs: Any) -> Any:
            prepare_calls["n"] += 1
            return real_prepare(*args, **kwargs)

        monkeypatch.setattr(bundle_cache, "prepare_bundle_and_models", _spy_prepare)

        # Multi-slot reader with 3 LUNs sharing the SAME USB serial (R1):
        # - LUN 0: empty slot (size_bytes=0) -> ignored!
        # - LUN 1: pre-inserted card BEFORE confirmation -> ignored until removed!
        # - LUN 2: receives non-blank card (with file) -> left untouched, rejected!
        # Then LUN 1 & LUN 2 get blank cards in parallel (--parallel 2), then LUN 1 gets removed
        # and receives a 3rd blank card (keeping the exact same Reader number!).
        lun0 = "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:0"
        lun1 = "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:1"
        lun2 = "pci-0000:00:14.0-usb-0:2.1:1.0-scsi-0:0:0:2"

        empty_slot_path = _make_sparse(tmp_path / "empty_slot.raw", 0)
        pre_card_path = _make_sparse(tmp_path / "pre_card.raw")
        nonblank_path = _make_sparse(tmp_path / "nonblank.raw")
        # Write a non-blank signature in sector 0 so D3 refuses it without touching a byte.
        with nonblank_path.open("r+b") as fh:
            fh.write(b"NOT-BLANK-DATA-DO-NOT-TOUCH" + b"\x00" * 485)
        nonblank_before = _read_head(nonblank_path, 512)

        card1_path = _make_sparse(tmp_path / "card1.raw")
        card2_path = _make_sparse(tmp_path / "card2.raw")
        card3_path = _make_sparse(tmp_path / "card3.raw")

        empty_slot_disk = _make_disk(empty_slot_path, name="sdb", by_path=lun0, size_bytes=0)
        pre_disk = _make_disk(pre_card_path, name="sdc", by_path=lun1)
        nonblank_disk = _make_disk(nonblank_path, name="sdd", by_path=lun2)
        card1_disk = _make_disk(card1_path, name="sdc", by_path=lun1)
        card2_disk = _make_disk(card2_path, name="sdd", by_path=lun2)
        card3_disk = _make_disk(card3_path, name="sdc", by_path=lun1)

        # Synchronize the first 2 parallel writes to prove true concurrent execution (R2)
        # without wall-clock timing!
        parallel_barrier = threading.Barrier(2, timeout=30.0)
        writes_started = {"n": 0}
        writes_lock = threading.Lock()
        stage = {"phase": 0}
        json_buf = io.StringIO()
        # Phases:
        # 0: baseline (before confirm) -> [empty_slot, pre_disk]
        # 1: after confirm -> [empty_slot, pre_disk, nonblank_disk] (pre ignored, nonblank rejected)
        # 2: remove pre_disk and nonblank_disk -> both LUN 1 and LUN 2 idle!
        # 3: insert card1 on LUN 1 and card2 on LUN 2 -> written in parallel!
        # 4: keep card1 & card2 inserted across 2 polls -> D4 MUST NOT reuse readers!
        # 5: remove card1 from LUN 1 -> wait until display emits "ready" for LUN 1!
        # 6: insert card3 on LUN 1 -> finishes 3rd station keeping same Reader number!

        current_disks_lock = threading.Lock()
        current_disks: list[Any] = [empty_slot_disk, pre_disk]

        def _facts() -> list[Any]:
            with current_disks_lock:
                return list(current_disks)

        poll_ticks = {"n": 0}
        fake_time = {"t": 100.0}

        def _json_events_so_far() -> list[dict[str, Any]]:
            return [json.loads(ln) for ln in json_buf.getvalue().splitlines() if ln.strip()]

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            fake_time["t"] += 1.0
            poll_ticks["n"] += 1
            with current_disks_lock:
                p = stage["phase"]
                if p == 0:
                    # Insert nonblank on LUN 2 while pre_disk stays on LUN 1.
                    current_disks[:] = [empty_slot_disk, pre_disk, nonblank_disk]
                    stage["phase"] = 1
                elif p == 1 and any(
                    e.get("event") == "rejected" and e.get("reader_id") == lun2
                    for e in _json_events_so_far()
                ):
                    # Remove both pre_disk and nonblank_disk once nonblank was rejected.
                    current_disks[:] = [empty_slot_disk]
                    stage["phase"] = 2
                elif p == 2:
                    # Insert card1 (LUN 1) and card2 (LUN 2) for parallel writing.
                    current_disks[:] = [empty_slot_disk, card1_disk, card2_disk]
                    stage["phase"] = 3
                elif p == 3:
                    # Wait until BOTH parallel workers have emitted their finished event!
                    finished_n = sum(
                        1 for e in _json_events_so_far() if e.get("event") == "finished"
                    )
                    if finished_n >= 2:
                        stage["phase"] = 4
                        poll_ticks["hold"] = poll_ticks["n"]
                elif p == 4 and poll_ticks["n"] >= poll_ticks.get("hold", 0) + 2:
                    # After 2 polls with cards still in place (proving D4 no reuse), pull card1.
                    current_disks[:] = [empty_slot_disk, card2_disk]
                    stage["phase"] = 5
                elif p == 5 and any(
                    e.get("reader_id") == lun1 and e.get("step") == "ready"
                    for e in _json_events_so_far()
                ):
                    # Once LUN 1 is observed empty & ready, insert card3!
                    current_disks[:] = [empty_slot_disk, card3_disk, card2_disk]
                    stage["phase"] = 6

        def _child_wrapped(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            with writes_lock:
                writes_started["n"] += 1
                my_idx = writes_started["n"]
            if my_idx <= 2:
                # Proves both cards are actively writing in parallel at the same instant!
                parallel_barrier.wait()
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        prompts: list[str] = []

        def _confirm(prompt: str) -> str:
            prompts.append(prompt)
            return "y"

        labels_csv = tmp_path / "labels.csv"

        result = series.write_many(
            batch_file,
            source="readers",
            parallel=2,
            labels_out=labels_csv,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=_facts,
            confirm_fn=_confirm,
            child_runner=_child_wrapped,
            json_mode=True,
            output_stream=json_buf,
            poll_interval_s=0.0,
            monotonic=lambda: fake_time["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=500,
            _allow_sparse_file_for_tests=True,
        )

        # D2 & D3a: exactly ONE confirmation naming stations left, 2 recorded boards, and warning.
        assert len(prompts) == 1
        assert "3 remaining" in prompts[0]
        assert "2 board(s) recorded" in prompts[0]
        assert "may not start" in prompts[0].lower()
        assert "card does not know its board" in prompts[0].lower()
        assert "--wipe is not available" in prompts[0]

        # R8: bundle prepared ONCE for all 3 stations!
        assert prepare_calls["n"] == 1

        # R4: secret helper invoked ONCE per distinct ref (1 gateway_login + 1 wifi, NOT 3x!).
        secret_calls = (tmp_path / "secret_calls.log").read_text(encoding="utf-8").splitlines()
        assert secret_calls == ["gateway_login:bench-gateway", "wifi:bench-wifi"]

        # D3 / M4: both pre-confirmation card (LUN 1) and non-blank card (LUN 2) were named
        # with their reader and left byte-for-byte untouched!
        assert _read_head(nonblank_path, 512) == nonblank_before
        assert len(result.rejected) == 2
        rej_by_rid = {r.reader_id: r for r in result.rejected}
        assert lun1 in rej_by_rid and lun2 in rej_by_rid
        assert rej_by_rid[lun1].slot == "Reader 1"
        assert rej_by_rid[lun2].slot == "Reader 2"

        # D4 & R1: 3 stations written; LUN 1 kept its Reader 1 number across card1 and card3!
        assert result.exit_code == 0
        assert len(result.written) == 3
        assert result.left_over == ()
        assert {w.station_name for w in result.written} == {
            "Alpha North",
            "Beta South",
            "Gamma East",
        }
        lun1_records = [w for w in result.written if w.reader_id == lun1]
        assert len(lun1_records) == 2
        assert lun1_records[0].slot == lun1_records[1].slot == "Reader 1"

        # R5: NDJSON events (one JSON object per line), zero secrets, take out message, summary.
        raw_out = json_buf.getvalue()
        assert _WIFI_PSK not in raw_out
        assert TEST_BCRYPT_HASH not in raw_out
        events = [json.loads(line) for line in raw_out.splitlines() if line.strip()]
        finished_events = [e for e in events if e["event"] == "finished"]
        assert len(finished_events) == 3
        for fev in finished_events:
            assert fev["message"].startswith(f"take out: {fev['station']}, …{fev['short_id']}")
        summary_ev = events[-1]
        assert summary_ev["event"] == "summary"
        assert summary_ev["stats"]["written_count"] == 3
        assert summary_ev["stats"]["cards_per_hour"] > 0
        assert "Reader 1" in summary_ev["stats"]["mb_per_s_by_reader"]
        assert "Reader 2" in summary_ev["stats"]["mb_per_s_by_reader"]

        # R5 human summary table formatting check.
        table_text = series.format_series_summary_table(result)
        assert "Written (3):" in table_text
        assert "Failed (0):" in table_text
        assert "Left over (0):" in table_text
        assert "Time per card:" in table_text
        assert "Cards per hour:" in table_text
        assert "MB/s per reader:" in table_text

        # R6: labels CSV refreshed with exact columns, 3 written stations, zero secrets.
        csv_text = labels_csv.read_text(encoding="utf-8")
        assert _WIFI_PSK not in csv_text
        assert TEST_BCRYPT_HASH not in csv_text
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        assert [r["name"] for r in rows] == ["Alpha North", "Beta South", "Gamma East"]
        assert all(r["group"] == "forest-a" for r in rows)
        assert all(len(r["short_id"]) == 6 for r in rows)
        assert all(r["written_at"].endswith("Z") for r in rows)

    def test_failed_or_pulled_reader_does_not_take_down_sibling_and_returns_station_r2_r7(
        self, tmp_path: Path
    ) -> None:
        from _provision import ledger, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Station A", "Station B")
        )
        lun1 = "pci-0000:00:14.0-usb-0:3.1:1.0-scsi-0:0:0:0"
        lun2 = "pci-0000:00:14.0-usb-0:3.2:1.0-scsi-0:0:0:0"

        card_a = _make_sparse(tmp_path / "card_a.raw")
        card_b = _make_sparse(tmp_path / "card_b.raw")
        card_retry = _make_sparse(tmp_path / "card_retry.raw")

        d_a = _make_disk(card_a, name="sdb", by_path=lun1, serial="R-1")
        d_b = _make_disk(card_b, name="sdc", by_path=lun2, serial="R-2")
        d_retry = _make_disk(card_retry, name="sdb", by_path=lun1, serial="R-1")

        active_disks: list[Any] = []
        lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=30.0)
        first_round_done = threading.Event()
        completed_calls = {"n": 0}
        step = {"p": 0}
        now = {"t": 0.0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            now["t"] += 1.0
            with lock:
                if step["p"] == 0:
                    active_disks[:] = [d_a, d_b]
                    step["p"] = 1
                elif step["p"] == 1 and first_round_done.is_set():
                    # Pull failed card out of lun1.
                    active_disks[:] = [d_b]
                    step["p"] = 2
                elif step["p"] == 2:
                    # Insert replacement blank card in lun1 -> resumes failed station!
                    active_disks[:] = [d_retry, d_b]
                    step["p"] = 3

        failed_once = {"done": False}
        failed_station_id: dict[str, str] = {}

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            if plan.device_path in {str(card_a), str(card_b)}:
                barrier.wait()
            if plan.device_path == str(card_a) and not failed_once["done"]:
                failed_once["done"] = True
                # Simulate card pulled out in the middle AFTER write started!
                progress_fn = kw.get("progress_fn")
                if progress_fn is not None:
                    progress_fn(writer_child.CHILD_WRITE_STARTED_MARKER)
                evs = ledger.read_ledger(ledger.ledger_path_for_batch(batch_file))
                for ev in evs:
                    if ev.medium and ev.medium.serial == "R-1":
                        failed_station_id["sid"] = ev.station_id
                with lock:
                    completed_calls["n"] += 1
                    if completed_calls["n"] >= 2:
                        first_round_done.set()
                raise writer_child.WriterChildError("I/O error: card removed mid-write")

            res = writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )
            with lock:
                completed_calls["n"] += 1
                if completed_calls["n"] >= 2:
                    first_round_done.set()
            return res

        plain_buf = io.StringIO()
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
            json_mode=False,
            is_tty=False,
            output_stream=plain_buf,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=500,
            _allow_sparse_file_for_tests=True,
        )

        # Sibling succeeded, failed station returned to queue and kept its station_id!
        assert len(res.failed) == 1
        assert "removed mid-write" in res.failed[0].reason
        assert len(res.written) == 2
        assert res.left_over == ()
        resumed = [w for w in res.written if w.station_name == res.failed[0].station_name]
        assert len(resumed) == 1
        assert resumed[0].station_id == failed_station_id["sid"]
        # Non-TTY plain lines contain ZERO ANSI escape sequences (R5).
        assert "\x1b[" not in plain_buf.getvalue()

    def test_sudo_keepalive_and_exclusive_reauth_waits_for_running_media_r3(
        self, tmp_path: Path
    ) -> None:
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Sudo One", "Sudo Two")
        )
        lun1 = "pci-0000:00:14.0-usb-0:4.1:1.0-scsi-0:0:0:0"
        lun2 = "pci-0000:00:14.0-usb-0:4.2:1.0-scsi-0:0:0:0"
        c1 = _make_sparse(tmp_path / "c1.raw")
        c2 = _make_sparse(tmp_path / "c2.raw")
        d1 = _make_disk(c1, name="sdb", by_path=lun1, serial="S-1")
        d2 = _make_disk(c2, name="sdc", by_path=lun2, serial="S-2")

        active_disks: list[Any] = []
        lock = threading.Lock()
        running_workers = {"n": 0}
        validate_running_counts: list[int] = []
        refresh_calls = {"n": 0}
        c1_in_progress = threading.Event()
        allow_c1_finish = threading.Event()

        def _validate() -> bool:
            with lock:
                validate_running_counts.append(running_workers["n"])
            return True

        def _refresh() -> bool:
            refresh_calls["n"] += 1
            return True

        sudo_sess = series.SudoSession(
            enabled=True,
            refresh_interval_s=3600.0,  # Driven explicitly without wall-clock races.
            validate_fn=_validate,
            refresh_fn=_refresh,
        )

        phase = {"p": 0}
        now = {"t": 0.0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            now["t"] += 1.0
            with lock:
                if phase["p"] == 0:
                    active_disks[:] = [d1]
                    phase["p"] = 1
                elif phase["p"] == 1 and c1_in_progress.is_set():
                    # While c1 is running, expire sudo and insert c2!
                    # c2 MUST NOT start until c1 finishes AND sudo re-authenticates alone!
                    sudo_sess.mark_reauth_needed()
                    active_disks[:] = [d1, d2]
                    phase["p"] = 2
                elif phase["p"] == 2:
                    # Verify c2 did NOT start while c1 was running; now let c1 finish.
                    assert running_workers["n"] == 1
                    allow_c1_finish.set()
                    phase["p"] = 3

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            with lock:
                running_workers["n"] += 1
            try:
                if plan.device_path == str(c1):
                    c1_in_progress.set()
                    allow_c1_finish.wait(timeout=30.0)
                return writer_child.execute_write_plan(
                    plan,
                    facts_reader=_facts,
                    progress_fn=kw.get("progress_fn"),
                    _allow_sparse_file_for_tests=True,
                )
            finally:
                with lock:
                    running_workers["n"] -= 1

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
            sudo_session=sudo_sess,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=500,
            _allow_sparse_file_for_tests=True,
        )

        # Initial sudo -v AND re-auth sudo -v BOTH ran with 0 running workers (prompt alone!).
        assert validate_running_counts == [0, 0]
        assert len(res.written) == 2
        assert res.exit_code == 0

    def test_ctrl_c_once_finishes_running_and_second_run_continues_r7(self, tmp_path: Path) -> None:
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Int One", "Int Two")
        )
        lun1 = "pci-0000:00:14.0-usb-0:5.1:1.0-scsi-0:0:0:0"
        lun2 = "pci-0000:00:14.0-usb-0:5.2:1.0-scsi-0:0:0:0"
        c1 = _make_sparse(tmp_path / "c1.raw")
        c2 = _make_sparse(tmp_path / "c2.raw")
        d1 = _make_disk(c1, name="sdb", by_path=lun1, serial="I-1")
        d2 = _make_disk(c2, name="sdc", by_path=lun2, serial="I-2")

        active_disks: list[Any] = []
        lock = threading.Lock()
        c1_started = threading.Event()
        allow_c1 = threading.Event()
        phase = {"p": 0}
        now = {"t": 0.0}

        def _facts() -> list[Any]:
            with lock:
                return list(active_disks)

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            now["t"] += 1.0
            with lock:
                if phase["p"] == 0:
                    active_disks[:] = [d1]
                    phase["p"] = 1
                elif phase["p"] == 1 and c1_started.is_set():
                    # Deliver a REAL SIGINT to our process: handler sets flag and NEVER raises!
                    os.kill(os.getpid(), signal.SIGINT)
                    active_disks[:] = [d1, d2]  # d2 appears after Ctrl-C -> MUST NOT start!
                    allow_c1.set()
                    phase["p"] = 2

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            if plan.device_path == str(c1):
                c1_started.set()
                allow_c1.wait(timeout=30.0)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res1 = series.write_many(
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
            install_sigint_handler=True,
            max_polls=500,
            _allow_sparse_file_for_tests=True,
        )
        # Running medium finished cleanly; d2 was never started!
        assert res1.interrupted is True
        assert res1.exit_code == 130
        assert [w.station_name for w in res1.written] == ["Int One"]
        assert res1.left_over == ("Int Two",)

        # Second run continues with what is left (Int Two)!
        active_disks2: list[Any] = []
        p2 = {"p": 0}

        def _sleep2(_dt: float) -> None:
            time.sleep(0.005)
            now["t"] += 1.0
            if p2["p"] == 0:
                active_disks2[:] = [d2]
                p2["p"] = 1

        def _child2(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=lambda: list(active_disks2),
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        res2 = series.write_many(
            batch_file,
            source="readers",
            parallel=2,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: list(active_disks2),
            confirm_fn=lambda _p: "y",
            child_runner=_child2,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep2,
            install_sigint_handler=False,
            max_polls=500,
            _allow_sparse_file_for_tests=True,
        )
        assert res2.exit_code == 0
        assert [w.station_name for w in res2.written] == ["Int Two"]
        assert res2.left_over == ()

    def test_labels_cli_excludes_retired_and_unwritten_and_has_no_secrets_r6(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import provision
        from _provision import ledger

        built, _cache, _mc, batch_file, _helper = _setup_batch(
            tmp_path, station_names=("Written One", "Retired Two", "Pending Three")
        )
        lp = ledger.ledger_path_for_batch(batch_file)
        sid1 = ledger.generate_uuid7()
        sid2 = ledger.generate_uuid7()
        ledger.record_write_completed(
            lp,
            batch_id="series-2027",
            station_id=sid1,
            name="Written One",
            host="silvasonic-written-one",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(model="Card", size_bytes=_DISK_64GB, serial="S1"),
        )
        ledger.record_write_completed(
            lp,
            batch_id="series-2027",
            station_id=sid2,
            name="Retired Two",
            host="silvasonic-retired-two",
            bundle_release=built.release,
            bundle_sha256=built.bundle_sha256,
            medium=ledger.MediumRecord(model="Card", size_bytes=_DISK_64GB, serial="S2"),
        )
        ledger.record_retired(
            lp,
            batch_id="series-2027",
            station_id=sid2,
            name="Retired Two",
            host="silvasonic-retired-two",
        )

        out_csv = tmp_path / "exported.csv"
        rc = provision.main(["labels", str(batch_file), "--out", str(out_csv), "--json"])
        assert rc == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["count"] == 1
        rows = list(csv.DictReader(io.StringIO(out_csv.read_text(encoding="utf-8"))))
        assert len(rows) == 1
        assert rows[0]["name"] == "Written One"
        assert rows[0]["host"] == "silvasonic-written-one"
        assert rows[0]["group"] == "forest-a"
        assert rows[0]["short_id"] == sid1[-6:]
        assert rows[0]["written_at"].endswith("Z")

    def test_bounded_io_buffer_peak_memory_r8(self, tmp_path: Path) -> None:
        from _provision import writer_child

        # Create a 20 MiB source file (5x the 4 MiB chunk size) and stream-write + hash it.
        src = tmp_path / "big_src.img"
        dst = tmp_path / "big_dst.img"
        size = 20 * 1024 * 1024
        block = bytes(range(256)) * (4096 // 256)  # 4 KiB non-zero pattern
        with src.open("wb") as fh:
            for _ in range(size // len(block)):
                fh.write(block)
        with dst.open("wb") as fh:
            fh.truncate(size)

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            fd = os.open(str(dst), os.O_RDWR)
            try:
                written = writer_child.write_image_to_fd(src, fd, 0, size, allow_sparse_skip=False)
                assert written == size
                _h = writer_child.hash_fd_range(fd, 0, size)
            finally:
                os.close(fd)
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        # Peak Python allocation stays strictly bounded (~4 MiB chunk buffer, << 20 MiB file).
        assert peak < 10 * 1024 * 1024

    def test_ctrl_c_twice_terminates_running_child_immediately_r7(self, tmp_path: Path) -> None:
        from _provision import series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Stop One",)
        )
        lun1 = "pci-0000:00:14.0-usb-0:6.1:1.0-scsi-0:0:0:0"
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _make_disk(c1, name="sdb", by_path=lun1, serial="H-1")

        active_disks: list[Any] = []
        started = threading.Event()
        sigint_counts = [0]
        phase = {"p": 0}
        now = {"t": 0.0}

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            now["t"] += 1.0
            if phase["p"] == 0:
                active_disks[:] = [d1]
                phase["p"] = 1
            elif phase["p"] == 1 and started.is_set():
                # First and second Ctrl-C -> hard stop!
                sigint_counts[0] = 2
                phase["p"] = 2

        def _child(plan_path: Path, **_kw: Any) -> writer_child.WriteResult:
            started.set()
            while sigint_counts[0] < 2:
                time.sleep(0.005)
            raise writer_child.PreWriteInterruptError("stopped on second Ctrl-C")

        res = series.write_many(
            batch_file,
            source="readers",
            parallel=1,
            keyring_path=built.keyring_path,
            cache_dir=cache_dir,
            model_cache=model_cache,
            secret_command=[str(helper)],
            facts_reader=lambda: list(active_disks),
            confirm_fn=lambda _p: "y",
            child_runner=_child,
            output_stream=io.StringIO(),
            is_tty=False,
            poll_interval_s=0.0,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=500,
            interrupt_counter=sigint_counts,
            _allow_sparse_file_for_tests=True,
        )
        assert res.interrupted is True
        assert res.exit_code == 130
        assert res.written == ()
        assert res.left_over == ("Stop One",)

    def test_tty_display_updates_one_line_per_reader_and_pauses_cleanly_r5(self) -> None:
        from _provision import series

        buf = io.StringIO()
        disp = series.SeriesDisplay(stream=buf, json_mode=False, is_tty=True)
        disp.update_slot(
            slot="Reader 1",
            reader_id="lun0",
            station="Alpha",
            step="root-a",
            percent=50,
        )
        disp.update_slot(
            slot="Reader 1",
            reader_id="lun0",
            station="Alpha",
            step="done",
            percent=100,
            detail="take out: Alpha, …123456",
        )
        disp.pause_for_prompt()
        disp.resume_after_prompt()
        rendered = buf.getvalue()
        assert "\x1b[1A\r\x1b[J" in rendered
        assert "Reader 1" in rendered
        assert "50%" in rendered
        assert "take out: Alpha, …123456" in rendered
