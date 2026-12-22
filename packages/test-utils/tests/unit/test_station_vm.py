"""Unit tests for the station VM helper (``silvasonic.test_utils.station_vm``).

Covers every pure, KVM/network/QEMU-free part of R1, R2, R3, and R4:
- R1: Debian 13 generic cloud image pin validation, strict SHA-512 verification,
  named download reporting, content-keyed base/slot image caching, KVM detection,
  headless QEMU command builder (no graphical console, runtime loopback SSH port,
  ``restrict=on`` offline test network, QMP socket, rootless), and NoCloud seed
  metadata rendering;
- R2: virtual sound card driver selection (``snd-aloop`` preferred over
  ``snd-dummy``), test-only udev rule and ``recorder-config`` JSON rendering,
  and deterministic sine-wave signal verification (rejecting silence and wrong
  frequencies);
- R3: slow-migration bundle derivation reusing ``station_box.bundle.repack_bundle``,
  journald ``pipeline.starting`` monotonic boot measurement parsing, ten-boot
  baseline JSON statistics, and ADR-0056 P3 spread comparison;
- R4: ADR-0056 §6.3 A/B slot rig GPT partition spec, 1024-byte GRUB ``grubenv``
  round-tripping, attempt-counting ``grub.cfg`` generation, and full state-machine
  proof (root A boots, root B boots and confirms, unconfirmed root B falls back
  to A);
- syntax checks and dry calls for every guest script shipped in ``assets/``.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import py_compile
import re
import struct
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.test_utils.station_vm import (
    DEFAULT_SIGNAL_FREQ_HZ,
    GRUBENV_SIZE_BYTES,
    VM_ASSETS_DIR,
    BootBaseline,
    BootSample,
    CloudImagePin,
    DownloadRecord,
    SlotPartitionSpec,
    SlotState,
    SoundDriver,
    VmError,
    build_baseline,
    build_qemu_cmd,
    build_slot_disk_layout,
    build_ssh_cmd,
    build_vm_recorder_config,
    compare_against_baseline,
    compute_slot_image_key,
    compute_vm_base_image_key,
    create_slow_migration_bundle,
    detect_kvm,
    detect_tone_hz,
    download_pinned_cloud_image,
    ensure_nocloud_seed,
    find_prepared_vm_artifacts,
    generate_sine_pcm_s16le,
    load_baseline,
    load_cloud_image_pins,
    parse_grubenv,
    parse_journal_recording_monotonic_s,
    parse_sha512sums,
    parse_usernet_hostfwd_port,
    render_cloud_init_meta_data,
    render_cloud_init_user_data,
    render_grub_cfg,
    render_vm_sound_udev_rule,
    save_baseline,
    select_sound_driver,
    serialize_grubenv,
    simulate_grub_boot,
    validate_cloud_image_pin,
    verify_file_sha512,
    verify_pcm_signal,
)


def _compress_zstd(raw: bytes) -> bytes:
    """Compress raw tar bytes with stdlib ``compression.zstd`` or ``zstd`` CLI."""
    try:
        from compression import zstd as stdlib_zstd

        result: bytes = stdlib_zstd.compress(raw)
        return result
    except ImportError:
        proc = subprocess.run(["zstd", "-q", "-c"], input=raw, capture_output=True, check=True)
        return proc.stdout


def _decompress_zstd(data: bytes) -> bytes:
    """Decompress zstd bytes with stdlib ``compression.zstd`` or ``zstd`` CLI."""
    try:
        from compression import zstd as stdlib_zstd

        result: bytes = stdlib_zstd.decompress(data)
        return result
    except ImportError:
        proc = subprocess.run(
            ["zstd", "-q", "-d", "-c"], input=data, capture_output=True, check=True
        )
        return proc.stdout


def _make_synthetic_stage2_bundle(
    dest_dir: Path,
    *,
    version: str = "0.9.5",
    commit: str = "1111111122222222333333334444444455555555",
    min_schema_version: int = 7,
) -> Path:
    """Create a minimal Stage 2 ``.tar.zst`` bundle for pure repacker tests."""
    release_id = f"{version}+{commit[:8]}"
    site_mig_prefix = "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations"
    files: dict[str, tuple[bytes, bool, str]] = {
        "bin/silvasonic-recorder": (
            f"\x7fELF\x02\x01\x01\x00FAKE_{release_id}_END\x00".encode(),
            True,
            "binary",
        ),
        "release.env": (f"SILVASONIC_RELEASE_VERSION={release_id}\n".encode(), False, "config"),
        "venv/pyvenv.cfg": (
            f"home = /opt/silvasonic/releases/{release_id}/python/bin\n".encode(),
            False,
            "python_env",
        ),
        "deploy/native/install.py": (b"#!/usr/bin/env python3\n", True, "other"),
    }
    for num in range(1, min_schema_version + 1):
        files[f"{site_mig_prefix}/{num:04d}_step_{num}.sql"] = (
            f"CREATE TABLE t_{num} (id INTEGER PRIMARY KEY);\n".encode(),
            False,
            "python_env",
        )

    artifacts = [
        {
            "path": rel,
            "kind": kind,
            "size_bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "executable": is_exec,
        }
        for rel, (payload, is_exec, kind) in sorted(files.items())
    ]
    manifest: dict[str, Any] = {
        "contract_version": 1,
        "version": version,
        "commit": commit,
        "built_at": "2026-12-22T00:00:00Z",
        "target_arch": "x86_64",
        "target_os": "debian-13",
        "min_schema_version": min_schema_version,
        "contracts": {"release-manifest": "1.1.0"},
        "artifacts": artifacts,
        "models": [],
    }
    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        rows = [
            (rel, payload, 0o755 if is_exec else 0o644)
            for rel, (payload, is_exec, _kind) in files.items()
        ]
        rows.append(("manifest.json", manifest_bytes, 0o644))
        rows.sort(key=lambda r: r[0])
        for rel, payload, mode in rows:
            info = tarfile.TarInfo(name=rel)
            info.size = len(payload)
            info.mode = mode
            tf.addfile(info, io.BytesIO(payload))

    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / f"silvasonic-{release_id}-linux-amd64.tar.zst"
    out.write_bytes(_compress_zstd(buf.getvalue()))
    return out


@pytest.mark.unit
class TestCloudImagePinsAndDownloads:
    """R1: Debian 13 generic cloud image pins, SHA-512 verification, and download reporting."""

    def test_cloud_image_pins_file_declares_generic_amd64_and_arm64(self) -> None:
        pins = load_cloud_image_pins()
        assert set(pins) == {"amd64", "arm64"}
        for arch, pin in pins.items():
            assert pin.arch == arch
            assert "debian-13-generic-" in pin.filename
            assert "genericcloud" not in pin.filename
            assert pin.url.startswith("https://cloud.debian.org/images/cloud/trixie/")

    def test_validate_cloud_image_pin_rejects_unpinned_or_latest_or_bad_sha512(self) -> None:
        valid_sha = "a" * 128
        good = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/20261215-2320/debian-13-generic-amd64-20261215-2320.qcow2",
            sha512=valid_sha,
        )
        validate_cloud_image_pin(good)

        # Unpinned empty SHA-512 must be refused loudly with resolve-pins guidance.
        unpinned = CloudImagePin(
            arch="amd64",
            release="",
            filename="debian-13-generic-amd64.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2",
            sha512="",
        )
        with pytest.raises(VmError, match="resolve-pins"):
            validate_cloud_image_pin(unpinned)

        # Rolling /latest/ URLs are refused even with a 128-hex digest.
        rolling = CloudImagePin(
            arch="amd64",
            release="latest",
            filename="debian-13-generic-amd64.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2",
            sha512=valid_sha,
        )
        with pytest.raises(VmError, match="immutable"):
            validate_cloud_image_pin(rolling)

        # Short or non-hex SHA-512 is refused.
        short_hash = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url=good.url,
            sha512="deadbeef",
        )
        with pytest.raises(VmError, match="SHA-512"):
            validate_cloud_image_pin(short_hash)

    def test_parse_sha512sums_extracts_entries_and_ignores_unrelated_lines(self) -> None:
        h1 = "1" * 128
        h2 = "2" * 128
        text = (
            f"{h1}  debian-13-generic-amd64-20261215-2320.qcow2\n"
            f"{h2} *debian-13-generic-arm64-20261215-2320.qcow2\n"
            "# comment\n\n"
        )
        parsed = parse_sha512sums(text)
        assert parsed == {
            "debian-13-generic-amd64-20261215-2320.qcow2": h1,
            "debian-13-generic-arm64-20261215-2320.qcow2": h2,
        }

    def test_verify_file_sha512_and_download_reports_and_deletes_corrupt_files(
        self, tmp_path: Path
    ) -> None:
        payload = b"debian-13-generic-synthetic-qcow2-payload"
        digest = hashlib.sha512(payload).hexdigest()
        pin = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/20261215-2320/debian-13-generic-amd64-20261215-2320.qcow2",
            sha512=digest,
        )

        # First call downloads via fetcher and records the download explicitly.
        calls: list[str] = []

        def fake_fetch(url: str, dest: Path) -> None:
            calls.append(url)
            dest.write_bytes(payload)

        cache_dir = tmp_path / "cloud-cache"
        path1, rec1 = download_pinned_cloud_image(pin, cache_dir=cache_dir, fetcher=fake_fetch)
        assert calls == [pin.url]
        assert path1.is_file()
        assert verify_file_sha512(path1, digest) == digest
        assert isinstance(rec1, DownloadRecord)
        assert rec1.downloaded is True
        assert rec1.url == pin.url
        assert rec1.sha512 == digest

        # Second call reuses the verified cached image without calling fetcher.
        path2, rec2 = download_pinned_cloud_image(pin, cache_dir=cache_dir, fetcher=fake_fetch)
        assert calls == [pin.url]
        assert path2 == path1
        assert rec2.downloaded is False

        # Corrupt download fails verification and removes partial/corrupt file.
        bad_cache = tmp_path / "bad-cache"

        def corrupt_fetch(url: str, dest: Path) -> None:
            _ = url
            dest.write_bytes(b"corrupted-bytes")

        with pytest.raises(VmError, match="SHA-512 mismatch"):
            download_pinned_cloud_image(pin, cache_dir=bad_cache, fetcher=corrupt_fetch)
        assert not (bad_cache / pin.filename).exists()

    def test_content_keys_are_deterministic_and_sensitive(self, tmp_path: Path) -> None:
        pin = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/20261215-2320/debian-13-generic-amd64-20261215-2320.qcow2",
            sha512="b" * 128,
        )
        k1 = compute_vm_base_image_key(pin)
        k2 = compute_vm_base_image_key(pin)
        assert k1 == k2
        assert re.fullmatch(r"[0-9a-f]{16}", k1)

        # Changing SHA-512 or arch invalidates the key.
        pin_alt = CloudImagePin(
            arch="amd64",
            release=pin.release,
            filename=pin.filename,
            url=pin.url,
            sha512="c" * 128,
        )
        assert compute_vm_base_image_key(pin_alt) != k1

        # Changing a guest asset invalidates the key.
        alt_assets = tmp_path / "assets"
        alt_assets.mkdir()
        for src in VM_ASSETS_DIR.iterdir():
            if src.is_file():
                (alt_assets / src.name).write_bytes(src.read_bytes())
        assert compute_vm_base_image_key(pin, assets_dir=alt_assets) == k1
        (alt_assets / "vm_provision_base.sh").write_text("#!/bin/sh\n# changed\n", encoding="utf-8")
        assert compute_vm_base_image_key(pin, assets_dir=alt_assets) != k1

        # Slot image key tracks base key and slot builder assets.
        s1 = compute_slot_image_key(base_key=k1, arch="amd64")
        s2 = compute_slot_image_key(base_key=k1, arch="arm64")
        assert s1 != s2
        assert re.fullmatch(r"[0-9a-f]{16}", s1)


@pytest.mark.unit
class TestQemuCommandAndOfflineRunIsolation:
    """R1: headless QEMU command, KVM detection, runtime loopback port, and offline run."""

    def test_detect_kvm_requires_native_arch_and_rw_dev_kvm(self) -> None:
        with (
            patch("os.path.exists", return_value=True),
            patch("os.access", return_value=True),
        ):
            assert detect_kvm(target_arch="amd64", host_arch_name="amd64") is True
            assert detect_kvm(target_arch="arm64", host_arch_name="amd64") is False
        with patch("os.path.exists", return_value=False):
            assert detect_kvm(target_arch="amd64", host_arch_name="amd64") is False

    def test_build_qemu_cmd_headless_loopback_port_restrict_and_kvm_fallback(
        self, tmp_path: Path
    ) -> None:
        disk = tmp_path / "disk.qcow2"
        qmp = tmp_path / "qmp.sock"
        serial = tmp_path / "serial.log"
        ovmf = tmp_path / "OVMF_CODE.fd"
        ovmf.write_bytes(b"")

        # Offline test run with KVM: restrict=on, no graphical display, runtime port 0.
        cmd_kvm = build_qemu_cmd(
            arch="amd64",
            disk_path=disk,
            qmp_socket=qmp,
            serial_log=serial,
            ssh_host_port=0,
            use_kvm=True,
            restrict_network=True,
            firmware_code=ovmf,
        )
        assert cmd_kvm[0] == "qemu-system-x86_64"
        assert "-display" in cmd_kvm and cmd_kvm[cmd_kvm.index("-display") + 1] == "none"
        assert "-enable-kvm" in cmd_kvm
        assert "-cpu" in cmd_kvm and cmd_kvm[cmd_kvm.index("-cpu") + 1] == "host"
        assert any("restrict=on" in arg and "hostfwd=tcp:127.0.0.1:0-:22" in arg for arg in cmd_kvm)
        assert any(f"unix:{qmp}" in arg for arg in cmd_kvm)
        assert any(f"file:{serial}" in arg for arg in cmd_kvm)

        # Fallback without KVM on arm64 with network allowed (build phase only).
        cmd_tcg = build_qemu_cmd(
            arch="arm64",
            disk_path=disk,
            qmp_socket=qmp,
            serial_log=serial,
            ssh_host_port=22222,
            use_kvm=False,
            restrict_network=False,
            firmware_code=ovmf,
        )
        assert cmd_tcg[0] == "qemu-system-aarch64"
        assert "-enable-kvm" not in cmd_tcg
        assert "-accel" in cmd_tcg and cmd_tcg[cmd_tcg.index("-accel") + 1] == "tcg"
        assert any(
            "restrict=off" in arg and "hostfwd=tcp:127.0.0.1:22222-:22" in arg for arg in cmd_tcg
        )

    def test_parse_usernet_hostfwd_port_extracts_runtime_assigned_port(self) -> None:
        sample = (
            "VLAN -1 (net0):\n"
            "  Protocol[State]    FD  Source Address  Port   Dest. Address  Port RecvQ SendQ\n"
            "  TCP[HOST_FORWARD]  14       127.0.0.1 41893        10.0.2.15    22     0     0\n"
        )
        assert parse_usernet_hostfwd_port(sample, guest_port=22) == 41893
        with pytest.raises(VmError, match="hostfwd"):
            parse_usernet_hostfwd_port("no forwards here\n", guest_port=22)

    def test_ssh_command_and_cloud_init_seed_rendering(self, tmp_path: Path) -> None:
        key = tmp_path / "id_ed25519"
        cmd = build_ssh_cmd(port=41893, key_path=key, remote_cmd=["systemctl", "is-system-running"])
        assert cmd[0] == "ssh"
        assert "127.0.0.1" in " ".join(cmd)
        assert "41893" in cmd
        assert "StrictHostKeyChecking=no" in cmd
        assert "BatchMode=yes" in cmd

        user_data = render_cloud_init_user_data("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest vm-key")
        meta_data = render_cloud_init_meta_data("silvasonic-vm-1")
        assert user_data.startswith("#cloud-config\n")
        assert "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest vm-key" in user_data
        assert "instance-id: silvasonic-vm-1" in meta_data

        # Dry check of ensure_nocloud_seed using a mocked ISO builder.
        seed_out = tmp_path / "seed.iso"
        ran: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            ran.append(argv)
            seed_out.write_bytes(b"ISO9660")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch(
                "shutil.which",
                side_effect=lambda name: "/usr/bin/xorriso" if name == "xorriso" else None,
            ),
            patch("subprocess.run", side_effect=fake_run),
        ):
            built = ensure_nocloud_seed(
                seed_out,
                public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest vm-key",
                instance_id="silvasonic-vm-1",
            )
        assert built == seed_out
        assert ran and ran[0][0] == "/usr/bin/xorriso"
        assert "cidata" in ran[0]

    def test_find_prepared_vm_artifacts_fails_loudly_when_missing(self, tmp_path: Path) -> None:
        with pytest.raises(VmError, match="build-vm"):
            find_prepared_vm_artifacts(tmp_path, arch="amd64", env={})


@pytest.mark.unit
class TestVirtualSoundCardAndSignalVerification:
    """R2: snd-aloop / snd-dummy selection, udev rule, recorder-config, and tone proof."""

    def test_select_sound_driver_prefers_aloop_falls_back_to_dummy_and_refuses_none(self) -> None:
        d1 = select_sound_driver(["snd-dummy", "snd-aloop"])
        assert d1 == SoundDriver.ALOOP
        assert d1.kernel_module == "snd-aloop"
        assert d1.capture_device == "hw:Loopback,1,0"
        assert d1.playback_device == "hw:Loopback,0,0"

        d2 = select_sound_driver(["snd-dummy"])
        assert d2 == SoundDriver.DUMMY
        assert d2.kernel_module == "snd-dummy"
        assert d2.capture_device == "hw:Dummy,0,0"
        assert d2.playback_device is None

        with pytest.raises(VmError, match="snd-aloop"):
            select_sound_driver([])

    def test_udev_rule_and_recorder_config_match_real_recorder_contract(self) -> None:
        rule = render_vm_sound_udev_rule(instance_id="vm-loopback-0")
        assert 'SUBSYSTEM=="sound"' in rule
        assert 'KERNEL=="card[0-9]*"' in rule
        assert 'ENV{SOUND_INITIALIZED}=="1"' in rule
        assert 'ATTR{id}=="Loopback"' in rule
        assert 'ATTR{id}=="Dummy"' in rule
        assert 'ENV{SYSTEMD_WANTS}+="silvasonic-recorder@vm-loopback-0.service"' in rule

        cfg = build_vm_recorder_config(
            instance_id="vm-loopback-0",
            driver=SoundDriver.ALOOP,
            segment_duration_s=5,
        )
        assert cfg["contract_version"] == 1
        assert cfg["instance_id"] == "vm-loopback-0"
        assert cfg["device"] == {"kind": "alsa", "alsa_device": "hw:Loopback,1,0"}
        assert cfg["audio"]["sample_rate_hz"] == 48000
        assert cfg["audio"]["channels"] == 1
        assert cfg["audio"]["sample_format"] == "S16LE"
        assert cfg["output_format"] == "flac"
        assert cfg["stream"]["segment_duration_s"] == 5

    def test_signal_verifier_accepts_known_sine_and_rejects_silence_and_wrong_freq(self) -> None:
        sr = 48000
        pcm_1k = generate_sine_pcm_s16le(
            freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
            sample_rate_hz=sr,
            duration_s=1.0,
            amplitude=0.35,
        )
        samples_1k = struct.unpack(f"<{len(pcm_1k) // 2}h", pcm_1k)
        peak_hz = detect_tone_hz(samples_1k, sample_rate_hz=sr)
        assert math.isclose(peak_hz, DEFAULT_SIGNAL_FREQ_HZ, abs_tol=15.0)
        result = verify_pcm_signal(
            pcm_1k, sample_rate_hz=sr, expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert result["ok"] is True
        assert result["snr_db"] > 20.0

        # Pure silence must be rejected.
        silence = b"\x00\x00" * sr
        res_silent = verify_pcm_signal(
            silence, sample_rate_hz=sr, expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert res_silent["ok"] is False

        # Wrong tone (440 Hz instead of 1000 Hz) must be rejected.
        pcm_440 = generate_sine_pcm_s16le(
            freq_hz=440.0, sample_rate_hz=sr, duration_s=1.0, amplitude=0.35
        )
        res_wrong = verify_pcm_signal(
            pcm_440, sample_rate_hz=sr, expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert res_wrong["ok"] is False


@pytest.mark.unit
class TestSlowMigrationBundleAndBootBaseline:
    """R3: slow-migration bundle repacking and ten-boot Recorder baseline statistics."""

    def test_create_slow_migration_bundle_reuses_repacker_and_bumps_schema(
        self, tmp_path: Path
    ) -> None:
        base = _make_synthetic_stage2_bundle(tmp_path / "base", min_schema_version=7)
        out = create_slow_migration_bundle(
            base,
            tmp_path / "slow",
            new_commit="2222222222222222333333334444444455555555",
            recursive_steps=250_000,
        )
        raw = _decompress_zstd(out.read_bytes())
        members: dict[str, bytes] = {}
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    fh = tf.extractfile(member)
                    assert fh is not None
                    members[member.name] = fh.read()
        manifest = json.loads(members["manifest.json"].decode("utf-8"))
        assert manifest["min_schema_version"] == 8
        mig_path = (
            "venv/lib/python3.14/site-packages/silvasonic/core/database/migrations/"
            "0008_vm_slow_schema_probe.sql"
        )
        assert mig_path in members
        sql_text = members[mig_path].decode("utf-8")
        assert "WITH RECURSIVE" in sql_text
        assert "250000" in sql_text

    def test_parse_journal_recording_monotonic_s_extracts_first_pipeline_starting(self) -> None:
        lines = "\n".join(
            [
                json.dumps(
                    {
                        "__MONOTONIC_TIMESTAMP": "2100000",
                        "MESSAGE": json.dumps({"event": "recorder.starting"}),
                    }
                ),
                json.dumps(
                    {
                        "__MONOTONIC_TIMESTAMP": "4350000",
                        "MESSAGE": json.dumps({"event": "pipeline.starting", "engine": "rust"}),
                    }
                ),
                json.dumps(
                    {
                        "__MONOTONIC_TIMESTAMP": "9900000",
                        "MESSAGE": json.dumps({"event": "pipeline.starting", "engine": "rust"}),
                    }
                ),
            ]
        )
        assert math.isclose(parse_journal_recording_monotonic_s(lines), 4.35, rel_tol=1e-6)

        with pytest.raises(VmError, match=r"pipeline\.starting"):
            parse_journal_recording_monotonic_s(
                json.dumps({"__MONOTONIC_TIMESTAMP": "1000000", "MESSAGE": "other"})
            )

    def test_ten_boot_baseline_persistence_and_p3_spread_comparison(self, tmp_path: Path) -> None:
        values = [3.8, 4.1, 4.0, 4.2, 3.9, 4.3, 4.1, 4.0, 4.4, 4.2]
        samples = [
            BootSample(
                boot_index=idx + 1,
                boot_id=f"boot-{idx + 1:02d}",
                kernel_to_userspace_s=1.2,
                kernel_to_recorder_exec_s=3.0,
                kernel_to_recording_s=val,
                critical_chain="silvasonic-recorder@vm-loopback-0.service @3.0s",
            )
            for idx, val in enumerate(values)
        ]
        baseline = build_baseline(
            git_commit="1111111122222222333333334444444455555555",
            release_id="0.9.5+11111111",
            arch="amd64",
            accel="kvm",
            sound_driver=SoundDriver.ALOOP,
            samples=samples,
        )
        assert isinstance(baseline, BootBaseline)
        assert baseline.boots_count == 10
        assert math.isclose(baseline.min_s, 3.8, rel_tol=1e-6)
        assert math.isclose(baseline.max_s, 4.4, rel_tol=1e-6)
        assert math.isclose(baseline.spread_s, 0.6, rel_tol=1e-6)

        out_path = tmp_path / "recorder-boot-baseline.json"
        save_baseline(baseline, out_path)
        reloaded = load_baseline(out_path)
        assert reloaded == baseline

        # Candidate within baseline spread passes; regression above baseline max fails.
        ok_cmp = compare_against_baseline(reloaded, candidate_samples=[4.0, 4.1, 4.3, 4.2])
        assert ok_cmp["within_baseline_spread"] is True
        bad_cmp = compare_against_baseline(reloaded, candidate_samples=[5.1, 5.2, 5.4, 5.3])
        assert bad_cmp["within_baseline_spread"] is False


@pytest.mark.unit
class TestSlotRigAndGrubAttemptStateMachine:
    """R4: ADR-0056 §6.3 A/B slot rig layout, grubenv block, grub.cfg, and fallback proof."""

    def test_slot_disk_layout_has_esp_two_roots_and_shared_data_partition(self) -> None:
        layout = build_slot_disk_layout()
        assert len(layout) == 4
        assert all(isinstance(part, SlotPartitionSpec) for part in layout)
        assert [p.label for p in layout] == [
            "SILVA_ESP",
            "SILVA_ROOT_A",
            "SILVA_ROOT_B",
            "SILVA_DATA",
        ]
        assert layout[0].filesystem == "vfat"
        assert layout[1].filesystem == "ext4"
        assert layout[2].filesystem == "ext4"
        assert layout[3].filesystem == "ext4"

    def test_grubenv_round_trip_is_exact_1024_byte_block(self) -> None:
        raw = serialize_grubenv(
            {"slot_default": "A", "slot_try": "B", "slot_attempts_left": "2", "slot_booted": "A"}
        )
        assert len(raw) == GRUBENV_SIZE_BYTES
        assert raw.startswith(b"# GRUB Environment Block\n")
        assert raw.endswith(b"#")
        parsed = parse_grubenv(raw)
        assert parsed == {
            "slot_default": "A",
            "slot_try": "B",
            "slot_attempts_left": "2",
            "slot_booted": "A",
        }

        with pytest.raises(VmError, match="1024"):
            parse_grubenv(b"too short")

    def test_grub_cfg_contains_attempt_countdown_fallback_and_arch_console(self) -> None:
        cfg_amd64 = render_grub_cfg(arch="amd64")
        cfg_arm64 = render_grub_cfg(arch="arm64")
        assert "console=ttyS0,115200n8" in cfg_amd64
        assert "console=ttyAMA0,115200n8" in cfg_arm64
        for cfg in (cfg_amd64, cfg_arm64):
            assert "SILVA_ROOT_A" in cfg
            assert "SILVA_ROOT_B" in cfg
            assert "slot_default" in cfg
            assert "slot_try" in cfg
            assert "slot_attempts_left" in cfg
            assert "save_env" in cfg
            assert "silvasonic.slot=" in cfg

    def test_slot_state_machine_proves_a_boots_b_boots_and_unconfirmed_b_falls_back_to_a(
        self,
    ) -> None:
        # 1. Initial state: root A boots.
        state = SlotState(slot_default="A", slot_try="", slot_attempts_left=0)
        boot1, state = simulate_grub_boot(state)
        assert boot1 == "A"
        assert state.slot_booted == "A"

        # 2. Try B (2 attempts) -> boots B, confirm switches default to B -> next boot stays B.
        state = state.request_try("B", attempts=2)
        boot2, state = simulate_grub_boot(state)
        assert boot2 == "B"
        assert state.slot_attempts_left == 1
        state = state.confirm()
        assert state.slot_default == "B"
        assert state.slot_try == ""
        assert state.slot_attempts_left == 0
        boot3, state = simulate_grub_boot(state)
        assert boot3 == "B"

        # 3. Return default to A, try B with 2 attempts, NEVER confirm -> falls back to A on boot 3.
        state = SlotState(slot_default="A", slot_try="B", slot_attempts_left=2)
        b_try1, state = simulate_grub_boot(state)
        assert b_try1 == "B"
        assert state.slot_attempts_left == 1
        b_try2, state = simulate_grub_boot(state)
        assert b_try2 == "B"
        assert state.slot_attempts_left == 0
        b_fallback, state = simulate_grub_boot(state)
        assert b_fallback == "A"
        assert state.slot_default == "A"
        assert state.slot_try == ""
        assert state.slot_attempts_left == 0


@pytest.mark.unit
class TestVmGuestAssetsSyntaxAndDryCalls:
    """Every guest helper script in ``station_vm/assets/`` parses cleanly and works offline."""

    def test_python_and_shell_guest_assets_pass_syntax_checks(self) -> None:
        py_assets = sorted(VM_ASSETS_DIR.glob("*.py"))
        sh_assets = sorted(VM_ASSETS_DIR.glob("*.sh"))
        assert py_assets, "expected Python guest assets in station_vm/assets/"
        assert sh_assets, "expected shell guest assets in station_vm/assets/"
        for py_file in py_assets:
            py_compile.compile(str(py_file), doraise=True)
        for sh_file in sh_assets:
            proc = subprocess.run(
                ["bash", "-n", str(sh_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"bash -n failed on {sh_file}: {proc.stderr}"

    def test_vm_slotctl_cli_dry_run_on_local_grubenv(self, tmp_path: Path) -> None:
        grubenv = tmp_path / "grubenv"
        grubenv.write_bytes(serialize_grubenv({"slot_default": "A", "slot_attempts_left": "0"}))
        slotctl = VM_ASSETS_DIR / "vm_slotctl.py"

        def run_ctl(*args: str) -> dict[str, Any]:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(slotctl), "--grubenv", str(grubenv), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed: dict[str, Any] = json.loads(proc.stdout)
            return parsed

        st0 = run_ctl("status")
        assert st0["slot_default"] == "A"
        st1 = run_ctl("try", "B", "--attempts", "2")
        assert st1["slot_try"] == "B"
        assert st1["slot_attempts_left"] == 2
        assert len(grubenv.read_bytes()) == GRUBENV_SIZE_BYTES

        # Simulate GRUB having booted B, then confirm B.
        grubenv.write_bytes(
            serialize_grubenv(
                {
                    "slot_default": "A",
                    "slot_try": "B",
                    "slot_attempts_left": "1",
                    "slot_booted": "B",
                }
            )
        )
        st2 = run_ctl("confirm")
        assert st2["slot_default"] == "B"
        assert st2["slot_try"] == ""
        assert st2["slot_attempts_left"] == 0
