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

import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import py_compile
import re
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.test_utils.station_vm import (
    DEFAULT_SIGNAL_FREQ_HZ,
    DEFAULT_USB_MIC,
    GRUBENV_SIZE_BYTES,
    USB_MIC_UNIT,
    VIRTUAL_USB_SOUND_DRIVER,
    VM_ASSETS_DIR,
    BootBaseline,
    BootSample,
    CloudImagePin,
    DownloadRecord,
    SlotPartitionSpec,
    SlotState,
    StationVm,
    UsbMicSpec,
    VmError,
    build_baseline,
    build_qemu_cmd,
    build_slot_disk_layout,
    build_ssh_cmd,
    check_usb_mic_modules,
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
    render_usb_mic_service_unit,
    save_baseline,
    serialize_grubenv,
    simulate_grub_boot,
    validate_cloud_image_pin,
    verify_file_sha512,
    verify_pcm_signal,
)
from silvasonic.test_utils.station_vm.vm import provision_base_command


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
    """R2: virtual USB microphone module checks, systemd unit, and tone proof."""

    def test_check_usb_mic_modules_accepts_full_set_and_refuses_missing(self) -> None:
        assert check_usb_mic_modules(["vhci-hcd", "snd-usb-audio"]) == ("vhci_hcd", "snd_usb_audio")

        with pytest.raises(VmError, match="vhci_hcd"):
            check_usb_mic_modules(["snd_usb_audio"])

    def test_usb_mic_unit_outlives_the_controller_at_shutdown(self) -> None:
        """Systemd stops units in reverse order: the microphone goes after the Controller."""
        unit = render_usb_mic_service_unit(DEFAULT_USB_MIC)
        section = unit.split("[Service]")[0]
        before = [ln for ln in section.splitlines() if ln.startswith("Before=")]
        assert before == ["Before=silvasonic-controller.service"]

    def test_usb_mic_unit_starts_the_guest_script_with_the_default_mic(self) -> None:
        spec = DEFAULT_USB_MIC
        assert isinstance(spec, UsbMicSpec)
        assert spec.instance_id == "0869-0389-VM000001"
        assert spec.workspace_name == "ultramic-384-evo-0001"
        assert spec.recorder_unit == "silvasonic-recorder@0869-0389-VM000001.service"

        unit = render_usb_mic_service_unit(spec)
        exec_start = next(
            line.removeprefix("ExecStart=")
            for line in unit.splitlines()
            if line.startswith("ExecStart=")
        )
        argv = shlex.split(exec_start)
        script = argv.index("/usr/local/lib/silvasonic-vm/vm_usb_mic.py")
        options = dict(zip(argv[script + 1 :: 2], argv[script + 2 :: 2], strict=True))
        assert options == {
            "--vendor-id": "0869",
            "--product-id": "0389",
            "--manufacturer": "Dodotronic",
            "--product": "UltraMic 384K",
            "--serial": "VM000001",
            "--sample-rate": "384000",
            "--freq-hz": "4000",
            "--amplitude": "0.1",
        }

    def test_signal_verifier_accepts_known_sine_and_rejects_silence_and_wrong_freq(self) -> None:
        sr = 384000
        pcm_4k = generate_sine_pcm_s16le(
            freq_hz=DEFAULT_SIGNAL_FREQ_HZ,
            sample_rate_hz=sr,
            duration_s=0.4,
            amplitude=0.1,
        )
        samples_4k = struct.unpack(f"<{len(pcm_4k) // 2}h", pcm_4k)
        peak_hz = detect_tone_hz(samples_4k, sample_rate_hz=sr)
        assert math.isclose(peak_hz, DEFAULT_SIGNAL_FREQ_HZ, abs_tol=15.0)
        result = verify_pcm_signal(
            pcm_4k, sample_rate_hz=sr, expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert result["ok"] is True
        assert result["snr_db"] > 20.0

        # Pure silence must be rejected.
        silence = b"\x00\x00" * (sr // 2)
        res_silent = verify_pcm_signal(
            silence, sample_rate_hz=sr, expected_freq_hz=DEFAULT_SIGNAL_FREQ_HZ
        )
        assert res_silent["ok"] is False

        # Wrong tone (440 Hz instead of 4000 Hz) must be rejected.
        pcm_440 = generate_sine_pcm_s16le(
            freq_hz=440.0, sample_rate_hz=sr, duration_s=0.4, amplitude=0.1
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
                critical_chain=f"{DEFAULT_USB_MIC.recorder_unit} @3.0s",
            )
            for idx, val in enumerate(values)
        ]
        baseline = build_baseline(
            git_commit="1111111122222222333333334444444455555555",
            release_id="0.9.5+11111111",
            arch="amd64",
            accel="kvm",
            sound_driver=VIRTUAL_USB_SOUND_DRIVER,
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


def _exec_rendered_grub_cfg(grub_cfg: str, grubenv_path: Path) -> tuple[str, str]:
    """Minimal faithful interpreter for the GRUB script emitted by ``render_grub_cfg()`` (L1).

    Evaluates ``set``, ``load_env``, ``save_env``, ``if``/``elif``/``else``/``fi``,
    and ``linux`` directly against a real 1024-byte ``grubenv`` file so any
    divergence between ``render_grub_cfg()`` and ``simulate_grub_boot()`` fails.
    """
    env: dict[str, str] = {}
    kernel_line = ""

    def expand(expr: str) -> str:
        text = expr.strip().strip('"')
        return re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)", lambda m: env.get(m.group(1), ""), text)

    def eval_cond(cond: str) -> bool:
        inner = cond.strip().removeprefix("[").removesuffix("]").strip()
        if inner.startswith("-z "):
            return expand(inner[3:]) == ""
        if inner.startswith("-n "):
            return expand(inner[3:]) != ""
        if " = " in inner:
            lhs, rhs = inner.split(" = ", 1)
            return expand(lhs) == expand(rhs)
        raise AssertionError(f"unsupported grub condition: {cond!r}")

    lines = [
        ln.strip() for ln in grub_cfg.splitlines() if ln.strip() and not ln.strip().startswith("#")
    ]
    # Stack entries: [parent_active, branch_taken, current_active]
    stack: list[list[bool]] = []

    for line in lines:
        parent_active = all(frame[2] for frame in stack)
        if line.startswith("if "):
            cond = line.removeprefix("if ").removesuffix("; then").strip()
            taken = parent_active and eval_cond(cond)
            stack.append([parent_active, taken, taken])
        elif line.startswith("elif "):
            frame = stack[-1]
            cond = line.removeprefix("elif ").removesuffix("; then").strip()
            taken = frame[0] and (not frame[1]) and eval_cond(cond)
            frame[1] = frame[1] or taken
            frame[2] = taken
        elif line == "else":
            frame = stack[-1]
            frame[2] = frame[0] and (not frame[1])
            frame[1] = True
        elif line == "fi":
            stack.pop()
        elif not parent_active:
            continue
        elif line.startswith("set "):
            k, v = line[4:].split("=", 1)
            env[k.strip()] = expand(v)
        elif line.startswith("load_env "):
            env.update(parse_grubenv(grubenv_path.read_bytes()))
        elif line.startswith("save_env "):
            tokens = line.split()
            keys = tokens[tokens.index("-f") + 2 :]
            current = parse_grubenv(grubenv_path.read_bytes())
            for k in keys:
                val = env.get(k, "")
                if val == "":
                    current.pop(k, None)
                else:
                    current[k] = val
            grubenv_path.write_bytes(serialize_grubenv(current))
        elif line.startswith("linux "):
            kernel_line = expand(line)

    assert kernel_line, "grub.cfg never emitted a linux boot line"
    match = re.search(r"silvasonic\.slot=([AB])", kernel_line)
    assert match is not None, f"missing silvasonic.slot= in {kernel_line!r}"
    return match.group(1), kernel_line


@pytest.mark.unit
class TestReview1Findings:
    """Red-first tests covering review 1 code findings (H1, L1, L4, L7, L8, arm64)."""

    def test_print_keys_refuses_unpinned_cloud_image(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """H1/M1: `print-keys` must fail loudly on an unpinned cloud image."""
        from silvasonic.test_utils.station_vm.__main__ import main as vm_cli_main

        unpinned = {
            "amd64": CloudImagePin(
                arch="amd64",
                release="",
                filename="debian-13-generic-amd64.qcow2",
                url="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2",
                sha512="",
            ),
            "arm64": CloudImagePin(
                arch="arm64",
                release="",
                filename="debian-13-generic-arm64.qcow2",
                url="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-arm64.qcow2",
                sha512="",
            ),
        }
        with patch(
            "silvasonic.test_utils.station_vm.__main__.load_cloud_image_pins",
            return_value=unpinned,
        ):
            rc = vm_cli_main(["print-keys"])
        captured = capsys.readouterr()
        assert rc != 0, f"print-keys exited 0 on unpinned image: {captured.out}"
        assert "resolve-pins" in captured.err

    def test_committed_cloud_image_pins_are_valid(self) -> None:
        """M1: committed cloud_image_pins.json entries must be dated, never latest, with SHA-512."""
        pins = load_cloud_image_pins()
        assert set(pins) == {"amd64", "arm64"}
        for pin in pins.values():
            assert "/latest/" not in pin.url, f"rolling latest URL forbidden: {pin.url}"
            assert pin.release != "latest" and pin.release != ""
            validate_cloud_image_pin(pin)

    def test_print_keys_succeeds_with_committed_pins(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """M1: `print-keys` succeeds against the committed pinned Debian 13 cloud images."""
        from silvasonic.test_utils.station_vm.__main__ import main as vm_cli_main

        rc = vm_cli_main(["print-keys"])
        captured = capsys.readouterr()
        assert rc == 0, f"print-keys failed on committed pins: {captured.err}"
        doc = json.loads(captured.out)
        assert re.fullmatch(r"[0-9a-f]{16}", doc["base_image_key"])
        assert re.fullmatch(r"[0-9a-f]{16}", doc["slot_image_key"])

    def test_base_image_key_changes_when_ssh_public_key_changes(self) -> None:
        """L4: regenerating the VM SSH keypair must invalidate the base image content key."""
        pin = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/20261215-2320/debian-13-generic-amd64-20261215-2320.qcow2",
            sha512="d" * 128,
        )
        k1 = compute_vm_base_image_key(pin, ssh_public_key="ssh-ed25519 AAAAkey1 vm@test")
        k2 = compute_vm_base_image_key(pin, ssh_public_key="ssh-ed25519 AAAAkey2 vm@test")
        assert k1 != k2

    def test_spawn_qemu_redirects_stderr_to_file_not_pipe(self, tmp_path: Path) -> None:
        """L7: QEMU stderr must go to a log file, never an unread subprocess.PIPE."""
        backing = tmp_path / "base.qcow2"
        backing.write_bytes(b"")
        key = tmp_path / "id_ed25519"
        key.write_text("dummy", encoding="utf-8")
        fw = tmp_path / "OVMF_CODE.fd"
        fw.write_bytes(b"")

        captured_kwargs: dict[str, Any] = {}

        class _FakeProc:
            pid = 99999

            def poll(self) -> None:
                return None

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float = 5.0) -> int:
                _ = timeout
                return 0

        def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
            _ = cmd
            captured_kwargs.update(kwargs)
            return _FakeProc()

        with (
            patch(
                "silvasonic.test_utils.station_vm.vm.find_uefi_firmware",
                return_value=fw,
            ),
            patch(
                "silvasonic.test_utils.station_vm.vm._create_qcow2_overlay",
                return_value=tmp_path / "disk.qcow2",
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=fake_popen),
            patch(
                "silvasonic.test_utils.station_vm.vm._qmp_query_usernet_port",
                return_value=42000,
            ),
        ):
            vm = StationVm(
                backing,
                work_dir=tmp_path / "work",
                ssh_key=key,
                arch="amd64",
            )
            vm._spawn_qemu()
            vm.close()

        assert captured_kwargs.get("stderr") != subprocess.PIPE
        assert (tmp_path / "work" / "qemu-stderr.log").is_file()

    def test_control_socket_path_stays_bindable_below_a_deep_work_dir(self, tmp_path: Path) -> None:
        """Linux binds a Unix socket path of at most 107 bytes; pytest's directories are longer."""
        fw = tmp_path / "OVMF.fd"
        fw.write_bytes(b"\0" * 1024)
        sockets: list[Path] = []

        class _FakeProc:
            pid = 99999

            def poll(self) -> None:
                return None

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float = 5.0) -> int:
                _ = timeout
                return 0

        def fake_popen(cmd: list[str], **_kwargs: Any) -> _FakeProc:
            arg = next(a for a in cmd if a.startswith("unix:"))
            sockets.append(Path(arg.removeprefix("unix:").split(",", 1)[0]))
            assert sockets[-1].parent.is_dir()
            return _FakeProc()

        with (
            patch("silvasonic.test_utils.station_vm.vm.find_uefi_firmware", return_value=fw),
            patch(
                "silvasonic.test_utils.station_vm.vm._create_qcow2_overlay",
                return_value=tmp_path / "disk.qcow2",
            ),
            patch("shutil.which", return_value="/usr/bin/qemu-system-x86_64"),
            patch("subprocess.Popen", side_effect=fake_popen),
            patch(
                "silvasonic.test_utils.station_vm.vm._qmp_query_usernet_port", return_value=42000
            ),
        ):
            vm = StationVm(
                tmp_path / "backing.qcow2",
                work_dir=tmp_path / ("deep-" + "x" * 100),
                ssh_key=tmp_path / "id",
                arch="amd64",
            )
            vm._spawn_qemu()
            vm.close()

        assert len(str(sockets[0])) <= 107
        assert not sockets[0].parent.exists()

    def test_arm64_unpadded_firmware_uses_bios_and_padded_uses_pflash(self, tmp_path: Path) -> None:
        """Arm64 UEFI: unpadded <64 MiB QEMU_EFI.fd uses -bios; 64 MiB pflash uses pflash."""
        disk = tmp_path / "disk.qcow2"
        qmp = tmp_path / "qmp.sock"
        serial = tmp_path / "serial.log"

        small_fw = tmp_path / "QEMU_EFI.fd"
        small_fw.write_bytes(b"\x00" * (3 * 1024 * 1024))
        cmd_small = build_qemu_cmd(
            arch="arm64",
            disk_path=disk,
            qmp_socket=qmp,
            serial_log=serial,
            use_kvm=False,
            firmware_code=small_fw,
        )
        assert "-bios" in cmd_small and cmd_small[cmd_small.index("-bios") + 1] == str(small_fw)
        assert not any("if=pflash" in arg for arg in cmd_small)

        padded_fw = tmp_path / "AAVMF_CODE.fd"
        with padded_fw.open("wb") as fh:
            fh.truncate(64 * 1024 * 1024)
        cmd_padded = build_qemu_cmd(
            arch="arm64",
            disk_path=disk,
            qmp_socket=qmp,
            serial_log=serial,
            use_kvm=False,
            firmware_code=padded_fw,
        )
        assert "-bios" not in cmd_padded
        assert any(
            f"if=pflash,format=raw,readonly=on,file={padded_fw}" == arg for arg in cmd_padded
        )

    def test_station_box_and_station_vm_share_guest_station_helpers(self) -> None:
        """L8: StationBox and StationVm share guest station-setup/installer helpers."""
        from silvasonic.test_utils.station_box import guest_ops

        assert callable(guest_ops.build_extract_operator_scripts_py)
        assert callable(guest_ops.build_installer_argv)
        assert callable(guest_ops.build_accept_station_argv)

    @pytest.mark.parametrize("arch", ["amd64", "arm64"])
    def test_rendered_grub_cfg_executes_slot_transitions_and_fallback(
        self, tmp_path: Path, arch: str
    ) -> None:
        """L1: execute the actual rendered grub.cfg against a 1024-byte grubenv file."""
        cfg = render_grub_cfg(arch=arch)
        grubenv = tmp_path / "grubenv"
        grubenv.write_bytes(serialize_grubenv(SlotState().to_grubenv_dict()))

        # 1. Default boots A.
        slot1, cmdline1 = _exec_rendered_grub_cfg(cfg, grubenv)
        assert slot1 == "A" and "SILVA_ROOT_A" in cmdline1

        # 2. Try B (attempts=2) boots B and decrements to 1; confirm switches default to B.
        grubenv.write_bytes(
            serialize_grubenv(
                SlotState(slot_default="A", slot_try="B", slot_attempts_left=2).to_grubenv_dict()
            )
        )
        slot2, cmdline2 = _exec_rendered_grub_cfg(cfg, grubenv)
        assert slot2 == "B" and "SILVA_ROOT_B" in cmdline2
        assert parse_grubenv(grubenv.read_bytes())["slot_attempts_left"] == "1"

        # 3. Unconfirmed B with 2 attempts boots B twice, then falls back to A on boot 3.
        slot3, _ = _exec_rendered_grub_cfg(cfg, grubenv)
        assert slot3 == "B"
        assert parse_grubenv(grubenv.read_bytes())["slot_attempts_left"] == "0"
        slot4, cmdline4 = _exec_rendered_grub_cfg(cfg, grubenv)
        assert slot4 == "A" and "SILVA_ROOT_A" in cmdline4
        final_env = parse_grubenv(grubenv.read_bytes())
        assert final_env.get("slot_try", "") == ""
        assert final_env["slot_default"] == "A"

    def test_vm_audio_verify_guest_script_on_real_flac(self, tmp_path: Path) -> None:
        """L1: run the actual guest vm_audio_verify.py CLI on real encoded FLAC fixtures."""
        flac_bin = shutil.which("flac")
        assert flac_bin is not None, "flac CLI expected in environment for guest verifier test"
        verifier = VM_ASSETS_DIR / "vm_audio_verify.py"

        def encode_flac(pcm: bytes, name: str) -> Path:
            raw_path = tmp_path / f"{name}.raw"
            flac_path = tmp_path / f"{name}.flac"
            raw_path.write_bytes(pcm)
            subprocess.run(
                [
                    flac_bin,
                    "-s",
                    "-f",
                    "--endian=little",
                    "--sign=signed",
                    "--channels=1",
                    "--bps=16",
                    "--sample-rate=48000",
                    "-o",
                    str(flac_path),
                    str(raw_path),
                ],
                check=True,
            )
            return flac_path

        flac_1k = encode_flac(
            generate_sine_pcm_s16le(freq_hz=1000.0, sample_rate_hz=48000, duration_s=1.0),
            "tone_1k",
        )
        flac_440 = encode_flac(
            generate_sine_pcm_s16le(freq_hz=440.0, sample_rate_hz=48000, duration_s=1.0),
            "tone_440",
        )
        flac_silent = encode_flac(b"\x00\x00" * 48000, "silence")

        res_ok = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(verifier),
                "--flac",
                str(flac_1k),
                "--expected-freq-hz",
                "1000",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
        assert json.loads(res_ok.stdout)["ok"] is True

        for bad_flac in (flac_440, flac_silent):
            res_bad = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(verifier),
                    "--flac",
                    str(bad_flac),
                    "--expected-freq-hz",
                    "1000",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res_bad.returncode == 1, f"{bad_flac.name} unexpectedly passed: {res_bad.stdout}"
            assert json.loads(res_bad.stdout)["ok"] is False

    def test_vm_boot_measure_guest_script_on_fixture_journal(self, tmp_path: Path) -> None:
        """L1: run the actual guest vm_boot_measure.py CLI against fixture journald/systemd."""
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()

        systemctl_sh = fake_bin / "systemctl"
        systemctl_sh.write_text(
            "#!/bin/sh\n"
            'if echo "$*" | grep -q UserspaceTimestampMonotonic; then echo 1250000; '
            "else echo 3100000; fi\n",
            encoding="utf-8",
        )
        journalctl_sh = fake_bin / "journalctl"
        journalctl_sh.write_text(
            "#!/bin/sh\n"
            'printf \'%s\\n\' \'{"__MONOTONIC_TIMESTAMP":"4625000",'
            '"MESSAGE":"{\\"event\\":\\"pipeline.starting\\"}"}\'\n',
            encoding="utf-8",
        )
        analyze_sh = fake_bin / "systemd-analyze"
        analyze_sh.write_text(
            "#!/bin/sh\necho 'silvasonic-recorder@vm-loopback-0.service @3.1s'\n",
            encoding="utf-8",
        )
        for p in (systemctl_sh, journalctl_sh, analyze_sh):
            p.chmod(stat.S_IRWXU)

        measure_script = VM_ASSETS_DIR / "vm_boot_measure.py"
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(measure_script), "--instance", "vm-loopback-0"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(proc.stdout)
        assert math.isclose(doc["kernel_to_userspace_s"], 1.25, rel_tol=1e-6)
        assert math.isclose(doc["kernel_to_recorder_exec_s"], 3.1, rel_tol=1e-6)
        assert math.isclose(doc["kernel_to_recording_s"], 4.625, rel_tol=1e-6)
        assert "silvasonic-recorder@vm-loopback-0.service" in doc["critical_chain"]
        assert doc["boot_id"]


@pytest.mark.unit
class TestReview2Findings:
    """Red-first tests reproducing Review 2 findings (H1, H2, M1, L2, L3, L5)."""

    def test_guest_assets_parse_on_debian13_python313(self) -> None:
        """H1: every guest Python asset must parse cleanly on Debian 13's Python 3.13."""
        import ast

        from silvasonic.test_utils.station_box.box import ASSETS_DIR as BOX_ASSETS_DIR

        asset_files = [
            *sorted(VM_ASSETS_DIR.glob("*.py")),
            *sorted(BOX_ASSETS_DIR.glob("*.py")),
        ]
        assert asset_files
        for py_file in asset_files:
            source = py_file.read_text(encoding="utf-8")
            ast.parse(source, filename=str(py_file), feature_version=(3, 13))

    def test_slot_image_key_changes_when_grub_cfg_or_grubenv_changes(self) -> None:
        """M1: editing render_grub_cfg() or initial grubenv must invalidate the slot image key."""
        k1 = compute_slot_image_key(base_key="0123456789abcdef", arch="amd64")
        with patch(
            "silvasonic.test_utils.station_vm.slot.render_grub_cfg",
            return_value="# modified grub cfg\n",
        ):
            k2 = compute_slot_image_key(base_key="0123456789abcdef", arch="amd64")
        assert k2 != k1, "slot image key did not change when render_grub_cfg() changed"

    def test_base_image_key_changes_when_cloud_init_user_data_changes(self) -> None:
        """L5: editing render_cloud_init_user_data() must invalidate the base image key."""
        pin = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/20261215-2320/debian-13-generic-amd64-20261215-2320.qcow2",
            sha512="e" * 128,
        )
        k1 = compute_vm_base_image_key(pin, ssh_public_key="ssh-ed25519 AAAAkey vm@test")
        with patch(
            "silvasonic.test_utils.station_vm.image.render_cloud_init_user_data",
            return_value="#cloud-config\n# altered\n",
        ):
            k2 = compute_vm_base_image_key(pin, ssh_public_key="ssh-ed25519 AAAAkey vm@test")
        assert k2 != k1, "base image key did not change when cloud-init user-data changed"

    def test_build_command_names_downloads_immediately_even_when_later_step_fails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """L3: build must emit each download line as it happens, not only after all steps pass."""
        from silvasonic.test_utils.station_vm.__main__ import main as vm_cli_main

        fake_base = tmp_path / "base.qcow2"
        fake_base.write_bytes(b"")
        fake_key = tmp_path / "id_ed25519"
        fake_key.write_text("k", encoding="utf-8")
        fake_key.with_suffix(".pub").write_text("ssh-ed25519 AAAA vm", encoding="utf-8")
        fake_pin = CloudImagePin(
            arch="amd64",
            release="20261215-2320",
            filename="debian-13-generic-amd64-20261215-2320.qcow2",
            url="https://cloud.debian.org/images/cloud/trixie/20261215-2320/debian-13-generic-amd64-20261215-2320.qcow2",
            sha512="f" * 128,
        )
        fake_rec = DownloadRecord(
            url=fake_pin.url,
            path=fake_base,
            sha512=fake_pin.sha512,
            size_bytes=123,
            downloaded=True,
        )

        def fake_ensure_base(*_args: Any, **_kwargs: Any) -> Any:
            print(f"DOWNLOAD: {fake_pin.url} (sha512={fake_pin.sha512[:16]}...)", file=sys.stderr)
            return fake_base, fake_key, fake_rec, fake_pin, [f"DOWNLOAD: {fake_pin.url}"]

        def fake_pull_builders(*, arch: str, **_kwargs: Any) -> list[str]:
            line = f"DOWNLOAD: docker.io/library/rust:1.100-slim-trixie (platform=linux/{arch})"
            print(line, file=sys.stderr)
            return [line]

        with (
            patch(
                "silvasonic.test_utils.station_vm.__main__.ensure_vm_base_image",
                side_effect=fake_ensure_base,
            ),
            patch(
                "silvasonic.test_utils.station_vm.__main__.ensure_vm_slot_image",
                return_value=tmp_path / "slot.qcow2",
            ),
            patch(
                "silvasonic.test_utils.station_vm.__main__.resolve_prebuilt_bundle",
                return_value=None,
            ),
            patch(
                "silvasonic.test_utils.station_vm.__main__.ensure_builder_images_pulled",
                side_effect=fake_pull_builders,
            ),
            patch(
                "silvasonic.test_utils.station_vm.__main__.ensure_vm_bundles",
                side_effect=VmError("simulated bundle build failure"),
            ),
        ):
            rc = vm_cli_main(["build", "--arch", "amd64"])

        captured = capsys.readouterr()
        assert rc == 1
        assert f"DOWNLOAD: {fake_pin.url}" in captured.err
        assert "DOWNLOAD: docker.io/library/rust:1.100-slim-trixie" in captured.err

    def test_vm_test_helpers_enforce_segment_survival_and_intent_window(self) -> None:
        """L2: behavioral check of VM test helpers (not source-string matching)."""
        import importlib.util

        repo_root = Path(__file__).resolve().parents[4]
        spec = importlib.util.spec_from_file_location(
            "_vm_suite_under_test", repo_root / "tests" / "vm" / "test_station_vm.py"
        )
        assert spec is not None and spec.loader is not None
        vm_suite = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vm_suite)

        class _FakeVm:
            def __init__(self, segments: list[str], exec_stdout: str = "READY\n") -> None:
                self._segments = segments
                self._exec_stdout = exec_stdout

            def exec(self, cmd: list[str], **_kwargs: Any) -> Any:
                _ = cmd
                return subprocess.CompletedProcess(cmd, 0, self._exec_stdout, "")

            def list_recorded_segments(self, **_kwargs: Any) -> list[str]:
                return list(self._segments)

        # M3 behavior: missing pre-cut segment fails _assert_segments_survived.
        with pytest.raises(AssertionError, match="closed segments lost"):
            vm_suite._assert_segments_survived(
                _FakeVm(["/seg1.flac"]),
                ["/seg1.flac", "/seg2.flac"],
                workspace_name=DEFAULT_USB_MIC.workspace_name,
                wait_for_new=False,
            )

        # M2 behavior: already-committed migration fails _wait_for_migration_intent_in_flight.
        with pytest.raises(VmError, match="already committed"):
            vm_suite._wait_for_migration_intent_in_flight(
                _FakeVm([], exec_stdout="COMMITTED:8\n"),
                installer=subprocess.Popen(["true"]),
                target_version=8,
                base_version=7,
                timeout=1.0,
            )

        # An installer that ended before its migration is reported with its output, at once.
        ended = subprocess.Popen(
            ["sh", "-c", "echo refused; exit 3"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ended.wait(5.0)
        with pytest.raises(VmError, match=r"(?s)exit 3.*refused"):
            vm_suite._wait_for_migration_intent_in_flight(
                _FakeVm([], exec_stdout="WAIT:no-journal\n"),
                installer=ended,
                target_version=8,
                base_version=7,
                timeout=5.0,
            )


@pytest.mark.unit
class TestReview3Findings:
    """Red-first tests reproducing Review 3 findings (H1, M1, L1, L2) and chief decisions."""

    def test_virtual_usb_mic_matches_product_profile_and_survives_controller_sync(
        self, tmp_path: Path
    ) -> None:
        """H1: virtual USB mic is discovered by real DeviceScanner and kept by Controller."""
        import yaml
        from silvasonic.controller.device_scanner import DeviceScanner
        from silvasonic.controller.profile_matcher import ProfileMatcher
        from silvasonic.controller.recorder_config import (
            RecorderConfigStore,
            build_recorder_config,
        )
        from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
        from silvasonic.core.database.models.system import Microphone
        from silvasonic.test_utils.station_vm import audio as vm_audio

        spec = vm_audio.DEFAULT_USB_MIC
        repo_root = Path(__file__).resolve().parents[4]
        profile_cfg = yaml.safe_load(
            (repo_root / "config" / "profiles" / f"{spec.profile_slug}.yml").read_text(
                encoding="utf-8"
            )
        )
        assert spec.usb_vendor_id == profile_cfg["audio"]["match"]["usb_vendor_id"]
        assert spec.usb_product_id == profile_cfg["audio"]["match"]["usb_product_id"]
        assert spec.sample_rate_hz == profile_cfg["audio"]["sample_rate_hz"] == 384000
        assert spec.channels == profile_cfg["audio"]["channels"] == 1
        assert spec.sample_size_bytes == 2

        # The sysfs and /proc/asound/cards layout the VM shows for the mic on vhci_hcd,
        # beside a card that is no USB microphone and that DeviceScanner ignores.
        usb_subsys = tmp_path / "sys" / "bus" / "usb"
        usb_subsys.mkdir(parents=True)
        usb_dev = tmp_path / "sys" / "devices" / "platform" / "vhci_hcd.0" / "usb1" / "1-1"
        usb_dev.mkdir(parents=True)
        (usb_dev / "subsystem").symlink_to(usb_subsys)
        (usb_dev / "uevent").write_text("DEVTYPE=usb_device\n", encoding="utf-8")
        (usb_dev / "idVendor").write_text(f"{spec.usb_vendor_id}\n", encoding="utf-8")
        (usb_dev / "idProduct").write_text(f"{spec.usb_product_id}\n", encoding="utf-8")
        (usb_dev / "serial").write_text(f"{spec.usb_serial}\n", encoding="utf-8")

        card1_real = usb_dev / "1-1:1.0" / "sound" / "card1"
        card1_real.mkdir(parents=True)
        sound_class = tmp_path / "sys" / "class" / "sound"
        sound_class.mkdir(parents=True)
        (sound_class / "card1").symlink_to(card1_real)

        cards_file = tmp_path / "cards"
        cards_file.write_text(
            " 0 [Loopback       ]: Loopback - Loopback\n"
            f" 1 [UltraMic384K   ]: USB-Audio - {spec.product}\n",
            encoding="utf-8",
        )

        scan = DeviceScanner(cards_path=cards_file, sys_sound_path=sound_class).scan()
        assert scan.unknown_cards == []
        assert scan.refused_cards == []
        assert len(scan.devices) == 1
        dev = scan.devices[0]
        assert dev.stable_device_id == spec.instance_id

        # ProfileMatcher gives exact USB VID+PID match score 100 (auto-enroll).
        profile_row = MicProfileDB(
            slug=profile_cfg["slug"],
            name=profile_cfg["name"],
            description=profile_cfg.get("description"),
            config=profile_cfg,
            built_in=True,
        )
        matcher = ProfileMatcher()
        assert matcher._score_profile(dev, profile_row) == 100

        mic = Microphone(
            hardware_id=dev.stable_device_id,
            name=dev.alsa_name,
            serial_number=dev.usb_serial or dev.stable_device_id,
            model=dev.alsa_name,
            connection_state="connected",
            enrollment_state="enrolled",
            enabled=True,
            profile_slug=profile_row.slug,
            hardware={
                "alsa_card_index": dev.alsa_card_index,
                "alsa_device": dev.alsa_device,
                "alsa_name": dev.alsa_name,
                "usb_vendor_id": dev.usb_vendor_id,
                "usb_product_id": dev.usb_product_id,
                "usb_serial": dev.usb_serial,
                "usb_bus_path": dev.usb_bus_path,
            },
        )
        cfg = build_recorder_config(mic, profile_row)
        assert cfg.instance_id == spec.instance_id
        assert cfg.workspace_name == spec.workspace_name
        assert cfg.audio.sample_rate_hz == 384000

        # Real RecorderConfigStore.sync() writes the config and keeps it on subsequent cycles.
        cfg_dir = tmp_path / "config" / "recorder"
        rec_dir = tmp_path / "recorder"
        store = RecorderConfigStore(cfg_dir, recorder_dir=rec_dir)
        res1 = store.sync([cfg], remove_orphans=True)
        assert spec.instance_id in res1.written
        assert res1.removed == frozenset()
        res2 = store.sync([cfg], remove_orphans=True)
        assert spec.instance_id in res2.unchanged
        assert res2.removed == frozenset()
        assert (cfg_dir / f"{spec.instance_id}.json").is_file()

    def test_no_aloop_dummy_handwritten_config_or_test_udev_rule_in_station_vm(self) -> None:
        """H1: snd-aloop, snd-dummy, hand-written Recorder config, and test udev rule are gone."""
        pkg_dir = Path(__file__).resolve().parents[2] / "src" / "silvasonic" / "test_utils"
        vm_pkg = pkg_dir / "station_vm"
        repo_root = Path(__file__).resolve().parents[4]

        for rel in ("audio.py", "vm.py", "__init__.py", "assets/vm_provision_base.sh"):
            text = (vm_pkg / rel).read_text(encoding="utf-8")
            for forbidden in (
                "snd-aloop",
                "snd-dummy",
                "91-silvasonic-vm-sound.rules",
                "build_vm_recorder_config",
                "render_vm_sound_udev_rule",
            ):
                assert forbidden not in text, f"{rel} still references forbidden {forbidden!r}"

        vm_tests_text = (repo_root / "tests" / "vm" / "test_station_vm.py").read_text(
            encoding="utf-8"
        )
        assert "SILVASONIC_VM_ALLOW_DUMMY_SILENCE" not in vm_tests_text
        assert "SoundDriver" not in vm_tests_text

    def test_unplug_and_plug_stop_and_start_the_microphone(self, tmp_path: Path) -> None:
        """H1: the USB device exists while its unit runs, so the unit is the plug."""
        fw = tmp_path / "OVMF_CODE.fd"
        fw.write_bytes(b"")
        executed: list[list[str]] = []

        def fake_exec(cmd: list[str], **_kwargs: Any) -> Any:
            executed.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch("silvasonic.test_utils.station_vm.vm.find_uefi_firmware", return_value=fw),
            patch(
                "silvasonic.test_utils.station_vm.vm._create_qcow2_overlay",
                return_value=tmp_path / "disk.qcow2",
            ),
        ):
            vm = StationVm(
                tmp_path / "base.qcow2",
                work_dir=tmp_path / "work",
                ssh_key=tmp_path / "id_ed25519",
                arch="amd64",
            )

        with patch.object(vm, "exec", side_effect=fake_exec):
            vm.unplug_virtual_usb_mic()
            vm.plug_virtual_usb_mic()

        assert executed == [
            ["systemctl", "stop", USB_MIC_UNIT],
            ["systemctl", "start", USB_MIC_UNIT],
        ]

    def test_r12_usb_mic_unit_is_not_named_silvasonic(self) -> None:
        """AB3b R12: virtual USB mic unit must not match silvasonic-* (product tools stop those)."""
        assert not USB_MIC_UNIT.startswith("silvasonic-"), USB_MIC_UNIT
        assert USB_MIC_UNIT.endswith(".service"), USB_MIC_UNIT

    def test_vm_audio_verify_verifies_384khz_flac_automatically(self, tmp_path: Path) -> None:
        """H1: vm_audio_verify.py reads sample rate from FLAC and verifies 384 kHz 4000 Hz tone."""
        flac_bin = shutil.which("flac")
        assert flac_bin is not None
        verifier = VM_ASSETS_DIR / "vm_audio_verify.py"

        def encode_384k(pcm: bytes, name: str) -> Path:
            raw_path = tmp_path / f"{name}.raw"
            flac_path = tmp_path / f"{name}.flac"
            raw_path.write_bytes(pcm)
            subprocess.run(
                [
                    flac_bin,
                    "-s",
                    "-f",
                    "--endian=little",
                    "--sign=signed",
                    "--channels=1",
                    "--bps=16",
                    "--sample-rate=384000",
                    "-o",
                    str(flac_path),
                    str(raw_path),
                ],
                check=True,
            )
            return flac_path

        flac_4k = encode_384k(
            generate_sine_pcm_s16le(freq_hz=4000.0, sample_rate_hz=384000, duration_s=0.6),
            "tone_4k_384k",
        )
        res = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(verifier),
                "--flac",
                str(flac_4k),
                "--expected-freq-hz",
                "4000",
                "--expected-sample-rate",
                "384000",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        doc = json.loads(res.stdout)
        assert doc["ok"] is True
        assert doc["sample_rate_hz"] == 384000

    def test_power_cut_qemu_cmd_and_station_vm_support_cache_none(self, tmp_path: Path) -> None:
        """L1: power-cut QEMU runs must use cache=none (or directsync) instead of writeback."""
        disk = tmp_path / "disk.qcow2"
        qmp = tmp_path / "qmp.sock"
        serial = tmp_path / "serial.log"
        cmd_none = build_qemu_cmd(
            arch="amd64",
            disk_path=disk,
            qmp_socket=qmp,
            serial_log=serial,
            disk_cache="none",
        )
        assert any(f"file={disk},if=virtio,format=qcow2,cache=none" == arg for arg in cmd_none)

        cmd_ds = build_qemu_cmd(
            arch="amd64",
            disk_path=disk,
            qmp_socket=qmp,
            serial_log=serial,
            disk_cache="directsync",
        )
        assert any(f"file={disk},if=virtio,format=qcow2,cache=directsync" == arg for arg in cmd_ds)

        with pytest.raises(VmError, match="disk_cache"):
            build_qemu_cmd(
                arch="amd64",
                disk_path=disk,
                qmp_socket=qmp,
                serial_log=serial,
                disk_cache="bogus",
            )

    def test_build_command_pulls_missing_builder_images_inside_build(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """L2: builder image pull lives inside station_vm build and names every pull on stderr."""
        from silvasonic.test_utils.station_box.bundle import RUST_DEBIAN13_IMAGE, UV_IMAGE
        from silvasonic.test_utils.station_vm import vm as vm_mod

        pulled: list[list[str]] = []

        def fake_exists(image_ref: str, *, arch: str, podman_bin: str = "podman") -> bool:
            _ = arch, podman_bin
            return image_ref == UV_IMAGE  # UV cached, Rust missing

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            pulled.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch(
                "silvasonic.test_utils.station_vm.vm.image_exists_for_arch",
                side_effect=fake_exists,
            ),
            patch("subprocess.run", side_effect=fake_run),
        ):
            records = vm_mod.ensure_builder_images_pulled(arch="amd64")

        captured = capsys.readouterr()
        assert len(pulled) == 1
        assert pulled[0] == ["podman", "pull", "--platform", "linux/amd64", RUST_DEBIAN13_IMAGE]
        assert f"DOWNLOAD: {RUST_DEBIAN13_IMAGE}" in captured.err
        assert f"CACHED: {UV_IMAGE}" in captured.err
        assert any(r.startswith(f"DOWNLOAD: {RUST_DEBIAN13_IMAGE}") for r in records)
        assert any(r.startswith(f"CACHED: {UV_IMAGE}") for r in records)


@pytest.mark.unit
class TestProvisionMirror:
    """The Debian mirror of the base image build is a setting, not a constant."""

    def test_default_command_names_no_mirror(self) -> None:
        assert provision_base_command({}) == [
            "bash",
            "/usr/local/lib/silvasonic-vm/vm_provision_base.sh",
        ]

    def test_mirror_reaches_the_guest(self) -> None:
        mirror = "http://mirror.example/debian"
        command = provision_base_command({"SILVASONIC_VM_APT_MIRROR": mirror})
        assert command[:2] == ["env", f"SILVASONIC_VM_APT_MIRROR={mirror}"]
        script = (VM_ASSETS_DIR / "vm_provision_base.sh").read_text(encoding="utf-8")
        assert "${SILVASONIC_VM_APT_MIRROR:-}" in script

    @pytest.mark.parametrize("mirror", ["ftp://mirror.example/debian", "http://a b/", "$(id)"])
    def test_anything_but_a_plain_url_is_refused(self, mirror: str) -> None:
        with pytest.raises(VmError, match="SILVASONIC_VM_APT_MIRROR"):
            provision_base_command({"SILVASONIC_VM_APT_MIRROR": mirror})


def _load_usb_mic() -> Any:
    spec = importlib.util.spec_from_file_location("vm_usb_mic", VM_ASSETS_DIR / "vm_usb_mic.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Kernel:
    """The kernel's end of the USB/IP connection to ``vm_usb_mic.serve``."""

    def __init__(self) -> None:
        self.module = _load_usb_mic()
        self.sock, device_side = socket.socketpair()
        self.sock.settimeout(5.0)
        mic = self.module.Microphone(
            vendor=0x0869, product=0x0389, strings=("Dodotronic", "Mic", "VM1"), rate=384000
        )
        tone = self.module.Tone(rate=384000, freq_hz=4000, amplitude=0.1)
        self._seqnum = 0

        def run() -> None:
            with device_side, contextlib.suppress(ConnectionError):
                self.module.serve(device_side, mic, tone)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.sock.close()
        self._thread.join(5.0)
        assert not self._thread.is_alive(), "the microphone outlived its USB port"

    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            assert chunk, "the microphone closed the connection"
            data += chunk
        return data

    def submit(
        self, *, endpoint: int, length: int, setup: bytes = bytes(8), packets: int = 0
    ) -> int:
        self._seqnum += 1
        head = struct.pack(">5I", 1, self._seqnum, 1, 1, endpoint)
        head += struct.pack(">5i", 0, length, 0, packets, 0) + setup
        size = length // packets if packets else 0
        table = b"".join(struct.pack(">4i", i * size, size, 0, 0) for i in range(packets))
        self.sock.sendall(head + table)
        return self._seqnum

    def unlink(self, victim: int) -> int:
        self._seqnum += 1
        self.sock.sendall(struct.pack(">6I24x", 2, self._seqnum, 1, 0, 0, victim))
        return self._seqnum

    def reply(self) -> tuple[int, int, int, bytes]:
        """Return command, sequence number, status and data of the next reply."""
        command, seqnum, _, _, _, status, actual, _, packets, _ = struct.unpack(
            ">5I5i8x", self._read(48)
        )
        data = self._read(actual) if command == 3 else b""
        self._read(16 * packets if command == 3 else 0)
        return command, seqnum, status, data

    def control(
        self, request_type: int, request: int, value: int, length: int
    ) -> tuple[int, bytes]:
        setup = struct.pack("<BBHHH", request_type, request, value, 0, length)
        self.submit(endpoint=0, length=length, setup=setup)
        _, _, status, data = self.reply()
        return status, data


@pytest.fixture
def usb_kernel() -> Generator[_Kernel]:
    kernel = _Kernel()
    yield kernel
    kernel.close()


@pytest.mark.unit
class TestVirtualUsbMicrophone:
    """The guest's USB microphone, driven over its USB/IP connection as the kernel does."""

    def test_descriptors_name_the_mic_and_an_unknown_request_stalls(
        self, usb_kernel: _Kernel
    ) -> None:
        status, device = usb_kernel.control(0x80, 6, 0x0100, 64)
        assert status == 0
        assert struct.unpack_from("<HH", device, 8) == (0x0869, 0x0389)

        _, config = usb_kernel.control(0x80, 6, 0x0200, 4096)
        assert struct.unpack_from("<H", config, 2)[0] == len(config)
        walked = 0
        while walked < len(config):
            assert config[walked] >= 2
            walked += config[walked]
        assert walked == len(config)

        assert usb_kernel.control(0x80, 6, 0x0303, 255)[1][2:].decode("utf-16-le") == "VM1"
        assert usb_kernel.control(0x80, 6, 0x0600, 10) == (-32, b"")

    def test_audio_is_an_unbroken_tone_in_real_time(self, usb_kernel: _Kernel) -> None:
        begin = time.monotonic()
        for _ in range(20):
            usb_kernel.submit(endpoint=1, length=8 * 768, packets=8)
        pcm = b"".join(usb_kernel.reply()[3] for _ in range(20))
        elapsed = time.monotonic() - begin

        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        assert len(samples) == 160 * 384
        assert max(samples) == round(0.1 * 32767)
        assert samples[96:] == samples[:-96]
        assert elapsed >= 0.15, "160 ms of audio came faster than real time"

    def test_unlink_answers_whether_the_request_was_still_waiting(
        self, usb_kernel: _Kernel
    ) -> None:
        waiting = usb_kernel.submit(endpoint=1, length=768 * 400, packets=400)
        unlink = usb_kernel.unlink(waiting)
        assert usb_kernel.reply()[:3] == (4, unlink, -104)
        again = usb_kernel.unlink(waiting)
        assert usb_kernel.reply()[:3] == (4, again, 0)
