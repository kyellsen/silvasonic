"""Red-first unit tests reproducing every finding from review_2 at ``44e2c23e7`` (Findings 1-5).

Covers:
- Finding 1 (medium): Card-reader series must wait ``settle_s`` (default 3.0 s) after a new
  card appears before inspecting it, so a desktop automount arriving during settle is seen
  by inspection and cleanly unmounted instead of triggering a spurious TOCTOU refusal.
  Multiple readers settle independently without blocking each other.
- Finding 2 (low): When ``stop_check`` stops a privileged child right after the child emits
  ``CHILD_WRITE_STARTED_MARKER``, remaining buffered stderr lines must be drained before
  checking ``saw_write_started`` so the failure is raised as ``WriteError`` (not
  ``DiskRefusalError(RULE_PRE_WRITE)`` claiming the medium was untouched).
- Finding 3 (low): When another process takes/writes the last remaining station in the
  ledger, the series must stop after at most one inspection and announce that no unclaimed
  stations remain instead of re-inspecting the same card endlessly.
- Finding 4 (low): In ``write-many --source readers``, when the bundle contains a bootloader
  older than ``2025-03-10``, the confirmation prompt must report the actual bootloader error
  instead of falsely stating ``bundle does not contain rpi-eeprom``.
- Finding 5 (low): Raw terminal escape/control characters coming from an ineligible card
  (e.g. a FAT filename or filesystem string) must be stripped before storing in
  ``SeriesRejectedRecord`` and before rendering in ``format_series_summary_table``.
"""

from __future__ import annotations

import io
import os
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
if str(PROVISION_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVISION_ROOT))

from tests.unit._provision_fixtures import (  # noqa: E402
    build_test_slot_bundle,
    write_test_ssh_pubkey,
)
from tests.unit.test_provision_mass_eligibility import (  # noqa: E402
    _PART_OFFSET,
    _PART_SIZE_FAT32,
    _write_mbr,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_disk as _disk_for_reader,
)
from tests.unit.test_provision_mass_readers import (  # noqa: E402
    _make_sparse,
    _setup_batch,
)


def _format_factory_fat32(card_path: Path, tmp_path: Path, *, name: str = "fat") -> None:
    """Write a real single-partition empty FAT32 MBR layout onto *card_path*."""
    mkfs = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
    if mkfs is None:
        pytest.skip("mkfs.vfat not installed")
    _write_mbr(card_path, [(0x0C, _PART_OFFSET // 512, _PART_SIZE_FAT32 // 512)])
    part_img = tmp_path / f"{name}.fat"
    with part_img.open("wb") as fh:
        fh.truncate(_PART_SIZE_FAT32)
    subprocess.run([mkfs, "-F", "32", str(part_img)], check=True, capture_output=True)
    with part_img.open("rb") as src, card_path.open("r+b") as dst:
        dst.seek(_PART_OFFSET)
        shutil.copyfileobj(src, dst)


class TestMassReview4Findings:
    """Red-first reproduction suite for Findings 1-5 from review_2 at 44e2c23e7."""

    def test_r4_f1_readers_loop_waits_for_settle_before_inspecting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 1: reader series waits settle_s so desktop automount is seen before inspect."""
        from _provision import disks, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Settle A", "Settle B")
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        c2 = _make_sparse(tmp_path / "c2.raw")
        _format_factory_fat32(c1, tmp_path, name="c1")
        _format_factory_fat32(c2, tmp_path, name="c2")

        # Card 1 appears at t=0.0 unmounted; desktop automounter mounts its FAT partition at t=1.0.
        # Card 2 appears at t=1.5 unmounted and must settle independently at t>=4.5 without
        # blocking Card 1 (which settles at t>=3.0).
        part1_unmounted = disks.DiskChild(
            name="sdb1",
            path=f"{c1}1",
            node_type="part",
            size_bytes=_PART_SIZE_FAT32,
            fstype="vfat",
            mountpoints=(),
            is_swap=False,
        )
        part1_mounted = disks.DiskChild(
            name="sdb1",
            path=f"{c1}1",
            node_type="part",
            size_bytes=_PART_SIZE_FAT32,
            fstype="vfat",
            mountpoints=("/run/media/op/SDCARD",),
            is_swap=False,
        )
        part2_unmounted = disks.DiskChild(
            name="sdc1",
            path=f"{c2}1",
            node_type="part",
            size_bytes=_PART_SIZE_FAT32,
            fstype="vfat",
            mountpoints=(),
            is_swap=False,
        )

        lock = threading.Lock()
        now = {"t": 0.0}
        started = {"yes": False}
        unmounted_c1 = {"yes": False}
        inspect_times: dict[str, list[float]] = {}
        real_inspect = writer_child.inspect_target_disk

        def _make_d1(mounted: bool) -> disks.DiskInfo:
            base = _disk_for_reader(c1, name="sdb", serial="SETTLE-1", by_path="pci-settle-1")
            return disks.DiskInfo(
                **{
                    **base.__dict__,
                    "children": (part1_mounted if mounted else part1_unmounted,),
                }
            )

        def _make_d2() -> disks.DiskInfo:
            base = _disk_for_reader(c2, name="sdc", serial="SETTLE-2", by_path="pci-settle-2")
            return disks.DiskInfo(**{**base.__dict__, "children": (part2_unmounted,)})

        def _facts() -> list[disks.DiskInfo]:
            with lock:
                if not started["yes"]:
                    return []
                t = now["t"]
                out = [_make_d1(mounted=(t >= 1.0 and not unmounted_c1["yes"]))]
                if t >= 1.5:
                    out.append(_make_d2())
                return out

        def _spy_inspect(dev_path: Path, *args: Any, **kwargs: Any) -> writer_child.DiskInspection:
            with lock:
                inspect_times.setdefault(str(dev_path), []).append(now["t"])
            return real_inspect(dev_path, *args, **kwargs)

        monkeypatch.setattr(writer_child, "inspect_target_disk", _spy_inspect)

        def _unmount_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            with lock:
                unmounted_c1["yes"] = True
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        def _child(plan_path: Path, **kw: Any) -> writer_child.WriteResult:
            plan = writer_child.load_write_plan(plan_path)
            return writer_child.execute_write_plan(
                plan,
                facts_reader=_facts,
                unmount_runner=_unmount_runner,
                progress_fn=kw.get("progress_fn"),
                _allow_sparse_file_for_tests=True,
            )

        def _sleep(_dt: float) -> None:
            time.sleep(0.01)
            with lock:
                if not started["yes"]:
                    started["yes"] = True
                else:
                    now["t"] += 0.5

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
            settle_s=3.0,
            poll_interval_s=0.5,
            output_stream=io.StringIO(),
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=200,
            _allow_sparse_file_for_tests=True,
        )

        # Card 1 must NOT be inspected before t=3.0 (so desktop automount at t=1.0 is seen),
        # and Card 2 (inserted at t=1.5) must NOT be inspected before t=4.5.
        assert inspect_times.get(str(c1)), "Card 1 was never inspected"
        assert inspect_times[str(c1)][0] >= 3.0, (
            f"Card 1 was inspected too early at t={inspect_times[str(c1)][0]} (< settle_s=3.0)"
        )
        assert inspect_times.get(str(c2)), "Card 2 was never inspected"
        assert inspect_times[str(c2)][0] >= 4.5, (
            f"Card 2 was inspected too early at t={inspect_times[str(c2)][0]} (< 1.5 + 3.0)"
        )
        assert len(res.written) == 2, f"expected 2 written, got {res.written}, failed={res.failed}"
        assert res.failed == ()
        assert unmounted_c1["yes"] is True

    def test_r4_f2_stop_right_after_first_byte_is_not_called_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 2: stop_check right after CHILD_WRITE_STARTED_MARKER raises WriteError."""
        from _provision import disks, writer

        plan_file = tmp_path / "plan.json"
        plan_file.write_text("{}", encoding="utf-8")
        marker_ready = tmp_path / "marker_ready"

        # Fake sudo executable on PATH (inside tmp_path so conftest allows it): emits
        # CHILD_WRITE_STARTED_MARKER on stderr, touches marker_ready so the parent's
        # stop_check returns True immediately, then exits non-zero.
        fakebin = tmp_path / "fakebin"
        fakebin.mkdir()
        fake_sudo = fakebin / "sudo"
        fake_sudo.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys, time\n"
            f"sys.stderr.write({writer.CHILD_WRITE_STARTED_MARKER!r} + '\\n')\n"
            "sys.stderr.flush()\n"
            f"pathlib.Path({str(marker_ready)!r}).write_text('1', encoding='utf-8')\n"
            "time.sleep(0.1)\n"
            "sys.exit(143)\n",
            encoding="utf-8",
        )
        os.chmod(fake_sudo, 0o700)
        monkeypatch.setenv("PATH", f"{fakebin}:{os.environ.get('PATH', '')}")

        # Wait until the child has written the marker into the stderr pipe BEFORE our first
        # stop_check returns True — so the marker is sitting unread in the stderr pipe when
        # stop_check() triggers!
        deadline = time.monotonic() + 5.0

        def _stop_check() -> bool:
            while not marker_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            return marker_ready.exists()

        with pytest.raises(writer.WriteError) as exc_info:
            writer.run_sudo_writer_child(
                plan_file,
                stop_check=_stop_check,
            )

        assert not isinstance(exc_info.value, disks.DiskRefusalError)
        assert "before modifying medium" not in str(exc_info.value).lower()

    def test_r4_f3_other_process_taking_last_station_ends_series_without_re_inspecting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 3: if another process takes the last station, stop cleanly after 1 inspect."""
        from _provision import ledger, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Only Station",)
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="F3-1", by_path="pci-f3-lun0")

        inspect_calls = {"n": 0}
        real_inspect = writer_child.inspect_target_disk
        started = {"yes": False}
        other_process_wrote = {"done": False}
        now = {"t": 0.0}
        out_buf = io.StringIO()

        def _facts() -> list[Any]:
            return [] if not started["yes"] else [d1]

        def _spy_inspect(dev_path: Path, *args: Any, **kwargs: Any) -> writer_child.DiskInspection:
            inspect_calls["n"] += 1
            if not other_process_wrote["done"]:
                other_process_wrote["done"] = True
                # Simulate another provisioning process writing the last station concurrently!
                lp = ledger.ledger_path_for_batch(batch_file)
                sid = ledger.generate_uuid7()
                ledger.record_write_started(
                    lp,
                    batch_id="series-2027",
                    station_id=sid,
                    name="Only Station",
                    host="only-station",
                    bundle_release=built.release,
                    bundle_sha256=built.bundle_sha256,
                )
                ledger.record_write_completed(
                    lp,
                    batch_id="series-2027",
                    station_id=sid,
                    name="Only Station",
                    host="only-station",
                    bundle_release=built.release,
                    bundle_sha256=built.bundle_sha256,
                    medium=ledger.MediumRecord(
                        model="Other Reader",
                        serial="OTHER-1",
                        size_bytes=64 * 1000**3,
                        gpt_guid="11111111-1111-4111-8111-111111111111",
                    ),
                    way="reader",
                )
            return real_inspect(dev_path, *args, **kwargs)

        monkeypatch.setattr(writer_child, "inspect_target_disk", _spy_inspect)

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            started["yes"] = True
            now["t"] += 0.5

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
            settle_s=0.0,
            poll_interval_s=0.5,
            output_stream=out_buf,
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_wait_s=60.0,
            max_polls=50,
            _allow_sparse_file_for_tests=True,
        )

        assert inspect_calls["n"] == 1, f"card was re-inspected {inspect_calls['n']} times!"
        assert res.written == ()
        assert res.left_over == ()
        assert res.exit_code == 0
        output = out_buf.getvalue().lower()
        assert "no unclaimed stations" in output or "claimed" in output or "written" in output

    def test_r4_f4_old_bootloader_in_readers_prompt_names_age_not_missing_package(
        self, tmp_path: Path
    ) -> None:
        """Finding 4: readers prompt reports old bootloader date instead of missing rpi-eeprom."""
        from _provision import series

        built = build_test_slot_bundle(
            tmp_path / "bundle_src",
            include_rpi_eeprom=True,
            rpi_eeprom_date="2024-01-01",
        )
        model_cache = tmp_path / "model_cache"
        model_cache.mkdir()
        for rel, blob in built.model_blobs.items():
            dst = model_cache / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(blob)

        ssh_pub = write_test_ssh_pubkey(tmp_path / "keys" / "op.pub")
        batch_file = tmp_path / "old-bl.toml"
        batch_file.write_text(
            f'[batch]\nid = "old-bl"\nbundle = "{built.bundle_path}"\n'
            f'bundle_sha256 = "{built.bundle_sha256}"\n'
            'group = "north"\nupdate_channel = "stable"\n\n'
            "[defaults]\nlatitude = 54.0\nlongitude = 10.0\n"
            'timezone = "Europe/Berlin"\nmicrophone_profile = "generic_usb"\n'
            'microphones_expected = 1\ngateway_login = "gw"\n'
            f'ssh_keys = ["{ssh_pub}"]\n\n'
            '[[stations]]\nname = "Old BL"\n',
            encoding="utf-8",
        )

        seen_prompts: list[str] = []

        def _decline(prompt: str) -> str:
            seen_prompts.append(prompt)
            return "n"

        with pytest.raises(series.SeriesAbortedError):
            series.write_many(
                batch_file,
                source="readers",
                keyring_path=built.keyring_path,
                cache_dir=tmp_path / "cache",
                model_cache=model_cache,
                facts_reader=lambda: [],
                confirm_fn=_decline,
                output_stream=io.StringIO(),
                is_tty=False,
                install_sigint_handler=False,
                _allow_sparse_file_for_tests=True,
            )

        assert seen_prompts
        prompt_text = seen_prompts[0]
        assert "bundle does not contain rpi-eeprom" not in prompt_text
        assert "2024-01-01" in prompt_text
        assert "2025-03-10" in prompt_text

    def test_r4_f5_summary_table_sanitizes_control_characters_from_card(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Finding 5: ANSI escape sequences from a rejected card never reach the end table."""
        from _provision import disks, series, writer_child

        built, cache_dir, model_cache, batch_file, helper = _setup_batch(
            tmp_path, station_names=("Sanitize One",)
        )
        c1 = _make_sparse(tmp_path / "c1.raw")
        d1 = _disk_for_reader(c1, name="sdb", serial="F5-1", by_path="pci-f5-lun0")

        # Return an inspection whose blank_probe carries an attacker-controlled FAT filename
        # containing a raw CSI clear-screen escape sequence (\x1b[2J).
        def _evil_inspect(dev_path: Path, **_kw: Any) -> writer_child.DiskInspection:
            return writer_child.DiskInspection(
                disk=d1,
                all_disks=(d1,),
                station_probe=disks.ExistingStationProbe(has_six_labels=False),
                contents_summary="FAT partition",
                blank_probe=disks.BlankMediumProbe(
                    status="not_blank",
                    reason="FAT partition holds files (::/A\x1b[2J.TXT)",
                    partition_kind="fat",
                ),
            )

        monkeypatch.setattr(writer_child, "inspect_target_disk", _evil_inspect)

        started = {"yes": False}
        now = {"t": 0.0}
        out_buf = io.StringIO()

        def _facts() -> list[Any]:
            return [] if not started["yes"] else [d1]

        def _sleep(_dt: float) -> None:
            time.sleep(0.005)
            started["yes"] = True
            now["t"] += 0.5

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
            settle_s=0.0,
            poll_interval_s=0.5,
            stop_after_idle_polls=3,
            output_stream=out_buf,
            is_tty=False,
            monotonic=lambda: now["t"],
            sleep_fn=_sleep,
            install_sigint_handler=False,
            max_polls=50,
            _allow_sparse_file_for_tests=True,
        )

        assert len(res.rejected) == 1
        assert "FAT partition holds files" in res.rejected[0].reason
        assert "\x1b" not in res.rejected[0].reason
        table_text = series.format_series_summary_table(res)
        assert "\x1b" not in table_text
        assert "\x1b" not in out_buf.getvalue()

        # Defense-in-depth: even a directly constructed SeriesWriteResult with raw ESC in
        # rejected/failed/written fields must be sanitized by format_series_summary_table.
        dirty = series.SeriesWriteResult(
            batch_id="b\x1b[31m",
            source="readers",
            written=(),
            failed=(
                series.SeriesFailedRecord(
                    slot="Reader 1",
                    reader_id="r1",
                    station_name="St\x1b[2J",
                    reason="boom\x1b[2J",
                ),
            ),
            rejected=(
                series.SeriesRejectedRecord(
                    slot="Reader 1",
                    reader_id="r1",
                    device_path="/dev/sdb\x1b[2J",
                    reason="file A\x1b[2J.TXT",
                ),
            ),
            left_over=("St\x1b[2J",),
            elapsed_seconds=1.0,
            avg_seconds_per_card=None,
            cards_per_hour=0.0,
            mb_per_s_by_reader={},
            interrupted=False,
            exit_code=0,
        )
        assert "\x1b" not in series.format_series_summary_table(dirty)
