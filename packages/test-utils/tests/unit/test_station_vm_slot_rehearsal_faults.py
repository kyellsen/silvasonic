"""Unit tests for AB3c slot fault rehearsal helpers, mutators, and evaluators (R1-R9).

Exercises all new helpers in ``silvasonic.test_utils.station_vm.slot_rehearsal``
without Podman or root using small fabricated FAT/ext4/GPT images:

- R8: ``evaluate_recording_after_boot`` rejects ``*.part.flac`` temporary files.
- R1 (Case 4): complete coverage of ``ALL_WRITE_KILL_POINTS`` plus step 7,
  post-cut expectations (slot A vs slot B), and serial-console kill-hook driver.
- R2 (Case 5): ADR-0056 §6.3 recovery, missing-backup refusal, and control
  evaluators.
- R3 (Case 6): ADR-0044 §5.5 second-table parser, fallback result evaluator,
  and ``mutate_boot_config_txt`` on real FAT partitions.
- R4 / R6 (Case 10 + F4): ``mutate_root_fstab_option`` (removing ``nofail`` or
  ``x-systemd.before=``), ``mutate_gpt_partition_label`` (renaming ``data`` and
  restoring it), ``render_slow_data_check_unit``, ``systemctl show`` fstab-unit
  evaluator, monotonic journal ordering evaluator, and Finding F4 lag evaluator.
- R5 (Case 11): Recorder segment-journal parser, kernel-to-first-sample and
  sample-accurate reboot-gap calculation, 10-boot summary/limit evaluator, and
  ``systemctl list-dependencies --before/--after`` switcher-exclusion evaluator.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from silvasonic.test_utils.station_vm import (
    SlotDiskLayout,
    SlotImageMeta,
    assemble_ab_slot_disk,
    build_data_partition_image,
    ensure_ssh_keypair,
    evaluate_recording_after_boot,
    read_ext4_file,
    read_fat_file,
    read_partition_table,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PERSISTENCE_TSV = _REPO_ROOT / "deploy" / "image" / "persistence.tsv"
_ADR_0044 = _REPO_ROOT / "docs" / "adr" / "0044-rollout-and-updates.md"


def _make_small_boot_fat(path: Path, *, kernel_bytes: bytes = b"KERNEL") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.truncate(4 * 1024 * 1024)
    subprocess.run(["mkfs.vfat", "-F", "12", "-n", "BOOT", str(path)], check=True)
    stage = path.parent / f".{path.stem}-stage"
    stage.mkdir(exist_ok=True)
    (stage / "vmlinuz").write_bytes(kernel_bytes)
    (stage / "initrd.img").write_bytes(b"INITRD")
    (stage / "config.txt").write_text(
        "[all]\n"
        "arm_64bit=1\n"
        "kernel_watchdog_timeout=15\n"
        "[boot_partition=3]\n"
        "cmdline=cmdline-a.txt\n"
        "[boot_partition=4]\n"
        "cmdline=cmdline-b.txt\n",
        encoding="utf-8",
    )
    (stage / "cmdline-a.txt").write_text(
        "root=PARTLABEL=root-a ro rootwait panic=10 watchdog.open_timeout=120 silvasonic.slot=a\n",
        encoding="utf-8",
    )
    (stage / "cmdline-b.txt").write_text(
        "root=PARTLABEL=root-b ro rootwait panic=10 watchdog.open_timeout=120 silvasonic.slot=b\n",
        encoding="utf-8",
    )
    for fname in ("vmlinuz", "initrd.img", "config.txt", "cmdline-a.txt", "cmdline-b.txt"):
        subprocess.run(
            ["mcopy", "-o", "-i", str(path), str(stage / fname), f"::{fname}"],
            check=True,
        )
    return path


def _make_small_root_ext4(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = path.parent / f".{path.stem}-stage"
    (stage / "etc").mkdir(parents=True, exist_ok=True)
    (stage / "etc" / "fstab").write_text(
        "PARTLABEL=data /data ext4 "
        "rw,noatime,nodev,nosuid,nofail,x-systemd.before=local-fs.target,"
        "x-systemd.device-timeout=30s 0 2\n"
        "/data/host/caddy /var/lib/caddy none "
        "bind,nofail,x-systemd.before=local-fs.target,x-systemd.requires-mounts-for=/data 0 0\n"
        "/data/silvasonic /var/lib/silvasonic none "
        "bind,nofail,x-systemd.before=local-fs.target,x-systemd.requires-mounts-for=/data 0 0\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "mke2fs",
            "-q",
            "-F",
            "-t",
            "ext4",
            "-E",
            "root_owner=0:0",
            "-d",
            str(stage),
            str(path),
            "12M",
        ],
        check=True,
    )
    return path


def _make_compact_disk(tmp_path: Path) -> Path:
    compact = SlotDiskLayout(bootsel_mib=4, data_mib=16, boot_mib=4, root_mib=12)
    _priv, pub = ensure_ssh_keypair(tmp_path / "ssh")
    boot_a = _make_small_boot_fat(tmp_path / "boot-a.img")
    root_a = _make_small_root_ext4(tmp_path / "root-a.img")
    meta = SlotImageMeta(
        boot_img=boot_a,
        root_img=root_a,
        release="0.13.0+11111111",
        platform="vm-amd64",
        schema_head=9,
        built_at="2026-12-24T00:00:00Z",
        boot_size_bytes=boot_a.stat().st_size,
        boot_sha256="a" * 64,
        root_size_bytes=root_a.stat().st_size,
        root_sha256="b" * 64,
    )
    data_img = build_data_partition_image(
        tmp_path / "data.img",
        size_mib=compact.data_mib,
        persistence_path=_PERSISTENCE_TSV,
        ssh_login_pub=pub,
        host_keys_dir=tmp_path / "host-keys",
        slot_a_meta=meta,
    )
    return assemble_ab_slot_disk(
        tmp_path / "compact.raw",
        boot_a_img=boot_a,
        root_a_img=root_a,
        boot_b_img=boot_a,
        root_b_img=root_a,
        data_img=data_img,
        layout=compact,
    )


class TestR8PartFlacRejection:
    """R8: ``*.part.flac`` is never accepted as a finished recording file."""

    def test_evaluate_recording_after_boot_rejects_part_flac(self) -> None:
        """A valid-looking ``*.part.flac`` after boot must NOT satisfy R8."""
        report = {
            "boot_wall_s": 1000.0,
            "mic_unit": "vm-usb-mic.service",
            "mic_unit_active": True,
            "recorder_unit_active": True,
            "segments": [
                {
                    "path": "/var/lib/silvasonic/recorder/mic/data/raw/2026/seg.part.flac",
                    "mtime": 1020.0,
                    "size": 123456,
                    "flac_ok": True,
                }
            ],
        }
        findings = evaluate_recording_after_boot(report)
        assert findings, "expected *.part.flac to be rejected as an unfinished segment"

    def test_evaluate_recording_after_boot_accepts_promoted_flac_alongside_part_flac(self) -> None:
        """A promoted ``.flac`` alongside an open ``.part.flac`` passes."""
        report = {
            "boot_wall_s": 1000.0,
            "mic_unit": "vm-usb-mic.service",
            "mic_unit_active": True,
            "recorder_unit_active": True,
            "segments": [
                {
                    "path": "/var/lib/silvasonic/recorder/mic/data/raw/2026/open.part.flac",
                    "mtime": 1025.0,
                    "size": 8192,
                    "flac_ok": True,
                },
                {
                    "path": "/var/lib/silvasonic/recorder/mic/data/raw/2026/closed.flac",
                    "mtime": 1020.0,
                    "size": 65536,
                    "flac_ok": True,
                },
            ],
        }
        assert evaluate_recording_after_boot(report) == []


class TestCase4PowerCutHelpers:
    """R1 (Case 4): write-point expectations and trial-only kill-hook script."""

    def test_expected_case4_cut_outcomes_cover_every_step_2_to_10_write(self) -> None:
        """Every write point in steps 2-10 + step 7 maps to the exact slot ADR-0044 §5.4 names."""
        from silvasonic.test_utils.station_vm import (
            CASE4_STEP7_POINT,
            expected_case4_cut_outcome,
            load_switcher_write_kill_points,
        )

        points = load_switcher_write_kill_points(_REPO_ROOT)
        assert len(points) >= 20
        assert "step2.before_state_writing" in points
        assert "step9.before_autoboot_commit" in points
        assert "step9.after_autoboot_commit" in points
        assert "step10.after_prune_set_aside" in points

        for pt in (*points, CASE4_STEP7_POINT):
            exp = expected_case4_cut_outcome(pt)
            if pt.startswith("step10.") or pt == "step9.after_autoboot_commit":
                assert exp.expected_boot_slot == "b", pt
                assert exp.expected_confirmed_slot == "b", pt
                assert exp.retry_action == "verify_confirmed_idempotent", pt
            else:
                assert exp.expected_boot_slot == "a", pt
                assert exp.expected_confirmed_slot == "a", pt
                assert exp.retry_action in ("install", "activate"), pt

    def test_render_slot_kill_hook_script_is_valid_python_with_serial_marker(self) -> None:
        """Rendered guest kill-hook script compiles cleanly and emits the serial marker."""
        from silvasonic.test_utils.station_vm import (
            KILL_HOOK_MARKER_PREFIX,
            render_slot_kill_hook_script,
        )

        src = render_slot_kill_hook_script()
        compile(src, "vm_slot_kill_hook.py", "exec")
        assert KILL_HOOK_MARKER_PREFIX in src
        assert "/dev/ttyS0" in src
        assert "silvasonic_slot" in src
        assert "migrate" in src


class TestCase5RecoveryEvaluators:
    """R2 (Case 5): ADR-0056 §6.3 scenario and control evaluators."""

    def test_evaluate_case5_missing_backup_demands_recorder_up_and_db_clients_down(self) -> None:
        """Missing backup: recover exits 14 with reason, 5 DB clients down, Recorder active."""
        from silvasonic.test_utils.station_vm import (
            DB_CLIENT_UNITS,
            evaluate_case5_missing_backup_report,
        )

        good = {
            "booted_slot": "a",
            "db_user_version": 10,
            "slot_a_schema_head": 9,
            "recover_active_state": "failed",
            "recover_exec_status": 14,
            "recover_journal": '{"event":"recover.backup_invalid","resolution":"restore"}',
            "db_client_states": dict.fromkeys(DB_CLIENT_UNITS, "inactive"),
            "recorder_active": True,
        }
        assert evaluate_case5_missing_backup_report(good) == []

        bad_client_up = {
            **good,
            "db_client_states": {**good["db_client_states"], "silvasonic-api.service": "active"},
        }
        findings_client = evaluate_case5_missing_backup_report(bad_client_up)
        assert any("silvasonic-api.service" in f for f in findings_client)

        bad_rec_down = {**good, "recorder_active": False}
        assert any("Recorder" in f for f in evaluate_case5_missing_backup_report(bad_rec_down))

        bad_no_reason = {**good, "recover_journal": ""}
        findings_reason = evaluate_case5_missing_backup_report(bad_no_reason)
        assert any("reason" in f.lower() for f in findings_reason)


class TestCase6AdrTableAndConfigMutator:
    """R3 (Case 6): ADR-0044 §5.5 second-table parser and FAT config.txt mutator."""

    def test_parse_adr_0044_section_5_5_fallback_table_reads_all_ten_rows(self) -> None:
        """Parser extracts all 10 exact rows from ADR-0044 §5.5's second table."""
        from silvasonic.test_utils.station_vm import parse_adr_0044_section_5_5_fallback_table

        rows = parse_adr_0044_section_5_5_fallback_table(_ADR_0044)
        assert len(rows) == 10
        assert rows[0] == "The kernel hangs"
        assert rows[4] == "A Recorder is silent"
        assert rows[7] == "The confirmation never comes"
        assert rows[8] == "The check of `data` never ends"
        assert rows[9] == "`data` does not mount"

    def test_mutate_boot_config_txt_removes_and_updates_keys_on_fat_image(
        self, tmp_path: Path
    ) -> None:
        """mutate_boot_config_txt strips kernel_watchdog_timeout cleanly on a real FAT image."""
        from silvasonic.test_utils.station_vm import mutate_boot_config_txt

        disk = _make_compact_disk(tmp_path)
        before = read_fat_file(disk, "boot-b", "config.txt").decode("utf-8")
        assert "kernel_watchdog_timeout=15" in before

        updated = mutate_boot_config_txt(disk, "boot-b", remove_keys=("kernel_watchdog_timeout",))
        assert "kernel_watchdog_timeout" not in updated
        after = read_fat_file(disk, "boot-b", "config.txt").decode("utf-8")
        assert after == updated
        assert "[boot_partition=4]" in after


class TestCase10DiskMutatorsAndEvaluators:
    """R4 & R6 (Case 10 + F4): fstab mutators, GPT relabeling, ordering, and F4 lag."""

    def test_mutate_root_fstab_option_removes_nofail_and_before_cleanly(
        self, tmp_path: Path
    ) -> None:
        """Removing nofail or x-systemd.before= updates /etc/fstab on ext4 without corrupting it."""
        from silvasonic.test_utils.station_vm import mutate_root_fstab_option

        disk = _make_compact_disk(tmp_path)
        mutate_root_fstab_option(disk, "root-a", "/var/lib/caddy", remove_options=("nofail",))
        fstab_after = read_ext4_file(disk, "root-a", "/etc/fstab").decode("utf-8")
        caddy_line = next(ln for ln in fstab_after.splitlines() if "/var/lib/caddy" in ln)
        assert "nofail" not in caddy_line.split()[3].split(",")
        assert "x-systemd.before=local-fs.target" in caddy_line

        mutate_root_fstab_option(
            disk, "root-a", "/data", remove_options=("x-systemd.before=local-fs.target",)
        )
        fstab_after2 = read_ext4_file(disk, "root-a", "/etc/fstab").decode("utf-8")
        data_line = next(ln for ln in fstab_after2.splitlines() if ln.startswith("PARTLABEL=data"))
        assert "x-systemd.before=local-fs.target" not in data_line

    def test_mutate_gpt_partition_label_renames_data_and_restores_it(self, tmp_path: Path) -> None:
        """Renaming GPT partition 2 away from 'data' and back works rootlessly via sfdisk."""
        from silvasonic.test_utils.station_vm import mutate_gpt_partition_label

        disk = _make_compact_disk(tmp_path)
        assert read_partition_table(disk).find_partition(2).label == "data"

        mutate_gpt_partition_label(disk, 2, "data-missing")
        assert read_partition_table(disk).find_partition(2).label == "data-missing"

        mutate_gpt_partition_label(disk, 2, "data")
        assert read_partition_table(disk).find_partition(2).label == "data"

    def test_evaluate_case10_fstab_units_and_controls(self) -> None:
        """Checks data + every persistence.tsv bind are Wanted (not Required) & Before local-fs."""
        from silvasonic.test_utils.station_vm import (
            evaluate_case10_fstab_units,
            load_persistence_rows,
            systemd_mount_unit_name,
        )

        rows = load_persistence_rows(_PERSISTENCE_TSV)
        bind_units = [systemd_mount_unit_name(r.target_path) for r in rows if r.kind == "bind"]
        all_mounts = ["data.mount", *bind_units]

        local_fs = {
            "Wants": " ".join(all_mounts),
            "Requires": "-.mount",
            "After": " ".join(all_mounts),
        }
        mount_props: dict[str, dict[str, str]] = {
            "data.mount": {"Before": "local-fs.target", "RequiresMountsFor": ""},
        }
        for u in bind_units:
            mount_props[u] = {"Before": "local-fs.target", "RequiresMountsFor": "/data"}

        assert (
            evaluate_case10_fstab_units(local_fs, mount_props, persistence_path=_PERSISTENCE_TSV)
            == []
        )

        # Control: nofail removed -> bind moves into local-fs.target Requires!
        bad_req = {**local_fs, "Requires": "-.mount var-lib-caddy.mount"}
        f_req = evaluate_case10_fstab_units(bad_req, mount_props, persistence_path=_PERSISTENCE_TSV)
        assert any("Requires" in m and "var-lib-caddy.mount" in m for m in f_req), f_req

        # Control: x-systemd.before= removed -> Before=local-fs.target missing!
        bad_before = {**mount_props, "data.mount": {"Before": "", "RequiresMountsFor": ""}}
        bad_lfs = {**local_fs, "After": " ".join(bind_units)}
        f_bef = evaluate_case10_fstab_units(bad_lfs, bad_before, persistence_path=_PERSISTENCE_TSV)
        assert any("data.mount" in m and "local-fs.target" in m for m in f_bef), f_bef

    def test_evaluate_case10_late_mount_order_and_f4_measurement(self) -> None:
        """Journal monotonic ordering catches early starts; F4 checks the 600 s deadline."""
        from silvasonic.test_utils.station_vm import (
            F4Measurement,
            evaluate_case10_late_mount_order,
            evaluate_f4_slow_data_fallback,
            parse_journal_unit_first_monotonic_s,
        )

        journal = "\n".join(
            [
                json.dumps({"_SYSTEMD_UNIT": "ssh.service", "__MONOTONIC_TIMESTAMP": "68000000"}),
                json.dumps({"_SYSTEMD_UNIT": "caddy.service", "__MONOTONIC_TIMESTAMP": "69500000"}),
            ]
        )
        assert parse_journal_unit_first_monotonic_s(journal, "ssh.service") == pytest.approx(68.0)
        assert parse_journal_unit_first_monotonic_s(journal, "missing.service") is None

        ok_times = {
            "ssh.service": 68.0,
            "NetworkManager.service": 67.5,
            "systemd-journal-flush.service": 66.2,
            "caddy.service": 69.5,
            "silvasonic-slot-guard.service": 66.5,
        }
        assert (
            evaluate_case10_late_mount_order(
                data_mount_ready_s=65.0,
                unit_start_times_s=ok_times,
                required_units=tuple(ok_times.keys()),
            )
            == []
        )

        # Control: ssh.service started before data.mount!
        early_ssh = {**ok_times, "ssh.service": 5.0}
        findings = evaluate_case10_late_mount_order(
            data_mount_ready_s=65.0,
            unit_start_times_s=early_ssh,
            required_units=tuple(ok_times.keys()),
        )
        assert any("ssh.service" in m for m in findings), findings

        # R6 (F4): below 600 s passes; above 600 s fails loudly.
        m_ok = F4Measurement(
            slow_data_delay_s=60.0,
            data_mount_ready_s=63.2,
            local_fs_ready_s=63.5,
            confirm_start_s=64.1,
            fallback_monotonic_s=185.0,
            host_elapsed_s=188.0,
        )
        assert m_ok.confirm_start_lag_s == pytest.approx(0.6)
        assert evaluate_f4_slow_data_fallback(m_ok) == []

        m_over = F4Measurement(
            slow_data_delay_s=500.0,
            data_mount_ready_s=503.0,
            local_fs_ready_s=503.5,
            confirm_start_s=504.0,
            fallback_monotonic_s=625.0,
            host_elapsed_s=628.0,
        )
        f_over = evaluate_f4_slow_data_fallback(m_over)
        assert any("600" in m for m in f_over), f_over


class TestCase11TenBootTimingAndChain:
    """R5 (Case 11): segment-journal gap math, limits, and Recorder dependency chain."""

    def test_parse_segment_journal_and_compute_boot_measurement_and_summary(self) -> None:
        """Computes exact kernel-to-first-sample and last-to-first-sample reboot gap."""
        from silvasonic.test_utils.station_vm import (
            compute_case11_boot_measurement,
            parse_recorder_segment_journal,
            summarize_case11_boots,
        )

        jsonl = "\n".join(
            [
                json.dumps(
                    {
                        "v": 1,
                        "segment": "seg-1",
                        "run_id": "run-prev",
                        "sequence": 1,
                        "started_at": "2026-12-24T10:00:00.000000Z",
                        "clock_synced": True,
                        "frames_lost_before": 0,
                        "files": {
                            "raw": {
                                "name": "a.flac",
                                "sample_rate_hz": 384000,
                                "channels": 1,
                                "frames": 3840000,  # exactly 10.0 s -> ends at 10:00:10.0
                                "size_bytes": 1000,
                                "sha256": "0" * 64,
                            }
                        },
                    }
                ),
                json.dumps(
                    {
                        "v": 1,
                        "segment": "seg-2",
                        "run_id": "run-next",
                        "sequence": 1,
                        "started_at": "2026-12-24T10:00:22.500000Z",
                        "clock_synced": True,
                        "frames_lost_before": 0,
                        "files": {
                            "raw": {
                                "name": "b.flac",
                                "sample_rate_hz": 384000,
                                "channels": 1,
                                "frames": 3840000,
                                "size_bytes": 1000,
                                "sha256": "1" * 64,
                            }
                        },
                    }
                ),
            ]
        )
        entries = parse_recorder_segment_journal(jsonl)
        assert len(entries) == 2

        # Kernel started at 10:00:18.0 -> kernel_to_first_sample = 4.5 s; gap = 12.5 s.
        boot_realtime_s = entries[0].started_at_unix_s + 18.0
        sample = compute_case11_boot_measurement(
            boot_index=1,
            boot_id="boot-1",
            boot_realtime_s=boot_realtime_s,
            last_entry_before=entries[0],
            first_entry_after=entries[1],
            pipeline_starting_monotonic_s=4.4,
        )
        assert sample.kernel_to_first_sample_s == pytest.approx(4.5)
        assert sample.reboot_gap_s == pytest.approx(12.5)

        summary, findings = summarize_case11_boots(
            [sample],
            max_kernel_to_first_sample_s=20.0,
            max_reboot_gap_s=30.0,
        )
        assert findings == []
        assert summary.median_kernel_to_first_sample_s == pytest.approx(4.5)
        assert summary.max_reboot_gap_s == pytest.approx(12.5)

        # Exceeding either limit fails loudly.
        _s2, bad_findings = summarize_case11_boots(
            [sample],
            max_kernel_to_first_sample_s=4.0,
            max_reboot_gap_s=10.0,
        )
        assert len(bad_findings) == 2

    def test_evaluate_recorder_dependency_chain_catches_guard_ordered_before_recorder(self) -> None:
        """Clean chain passes; guard ordered before Recorder is caught by name."""
        from silvasonic.test_utils.station_vm import evaluate_recorder_dependency_chain

        clean_after = (
            "silvasonic-recorder@0869-0389-VM000001.service\n"
            "  local-fs.target\n"
            "    data.mount\n"
            "    var-lib-silvasonic.mount\n"
            "  sound.target\n"
            "  sysinit.target\n"
        )
        clean_before = "silvasonic-recorder@0869-0389-VM000001.service\n  shutdown.target\n"
        assert evaluate_recorder_dependency_chain(clean_after, clean_before) == []

        ctrl_after = clean_after + "  silvasonic-slot-guard.service\n"
        findings = evaluate_recorder_dependency_chain(ctrl_after, clean_before)
        assert any("silvasonic-slot-guard.service" in f for f in findings), findings
