"""Unit tests for native Recorder config file generation and atomic writes (ADR-0042, rc2 R1)."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.recorder_config import (
    RecorderConfigStore,
    build_recorder_config,
)
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.schemas.recorder import RecorderConfig
from structlog.testing import capture_logs

REPO_ROOT = Path(__file__).resolve().parents[4]
SCHEMA_PATH = REPO_ROOT / "contracts" / "recorder-config" / "schema.json"
VECTORS_PATH = (
    REPO_ROOT / "contracts" / "recorder-config" / "examples" / "device_identity_vectors.json"
)


def _make_profile(
    slug: str = "ultramic_384_evo",
    *,
    sample_rate_hz: int = 384_000,
    channels: int = 1,
    sample_format: str = "S16LE",
    gain_db: float = 12.0,
    raw_enabled: bool = True,
    processed_enabled: bool = True,
    segment_duration_s: int = 10,
    output_format: str | None = None,
) -> MicProfileDB:
    stream: dict[str, Any] = {
        "raw_enabled": raw_enabled,
        "processed_enabled": processed_enabled,
        "segment_duration_s": segment_duration_s,
    }
    if output_format is not None:
        stream["format"] = output_format
    return MicProfileDB(
        slug=slug,
        name=slug,
        config={
            "audio": {
                "sample_rate_hz": sample_rate_hz,
                "channels": channels,
                "sample_format": sample_format,
            },
            "processing": {"gain_db": gain_db, "chunk_frames": 8192},
            "stream": stream,
        },
    )


def _make_mic(
    hardware_id: str = "0869-0389-00000000CAFE",
    *,
    workspace_name: str = "ultramic-384-evo-cafe",
    profile_slug: str = "ultramic_384_evo",
    usb_vendor_id: str | None = "0869",
    usb_product_id: str | None = "0389",
    usb_serial: str | None = "00000000CAFE",
    usb_bus_path: str | None = "1-1.2",
    alsa_device: str = "hw:2,0",
) -> Microphone:
    return Microphone(
        hardware_id=hardware_id,
        name="UltraMic 384K",
        serial_number=usb_serial or hardware_id,
        model="UltraMic 384K",
        connection_state="connected",
        enrollment_state="enrolled",
        enabled=True,
        profile_slug=profile_slug,
        workspace_name=workspace_name,
        hardware={
            "alsa_card_index": 2,
            "alsa_device": alsa_device,
            "alsa_name": "UltraMic 384K",
            "usb_vendor_id": usb_vendor_id,
            "usb_product_id": usb_product_id,
            "usb_serial": usb_serial,
            "usb_bus_path": usb_bus_path,
        },
    )


def _create_synthetic_sysfs_card(
    sysfs_root: Path,
    *,
    card_index: int,
    vendor_id: str | None,
    product_id: str | None,
    serial: str | None,
    bus_path: str | None,
) -> str:
    """Create a synthetic sysfs layout for ``udev-identify`` testing."""
    if vendor_id is None and product_id is None and bus_path is None:
        # Non-USB platform sound card
        card_dir = sysfs_root / "devices" / "platform" / "soc" / "sound" / f"card{card_index}"
        card_dir.mkdir(parents=True, exist_ok=True)
        return f"/devices/platform/soc/sound/card{card_index}"

    bus_dir_name = bus_path or "1-1"
    usb_bus = sysfs_root / "bus" / "usb"
    usb_bus.mkdir(parents=True, exist_ok=True)

    usb_dev = sysfs_root / "devices" / "pci0000:00" / "usb1" / bus_dir_name
    card_dir = usb_dev / f"{bus_dir_name}:1.0" / "sound" / f"card{card_index}"
    card_dir.mkdir(parents=True, exist_ok=True)

    subsys_link = usb_dev / "subsystem"
    if not subsys_link.exists():
        subsys_link.symlink_to(usb_bus)
    (usb_dev / "uevent").write_text("DEVTYPE=usb_device\n", encoding="utf-8")
    if vendor_id is not None:
        (usb_dev / "idVendor").write_text(f"{vendor_id}\n", encoding="utf-8")
    if product_id is not None:
        (usb_dev / "idProduct").write_text(f"{product_id}\n", encoding="utf-8")
    if serial is not None:
        (usb_dev / "serial").write_text(f"{serial}\n", encoding="utf-8")
    return f"/devices/pci0000:00/usb1/{bus_dir_name}/{bus_dir_name}:1.0/sound/card{card_index}"


@pytest.mark.unit
class TestBuildRecorderConfig:
    """Building contract-valid ``RecorderConfig`` documents from DB models."""

    def test_usb_serial_microphone_builds_valid_config(self) -> None:
        mic = _make_mic()
        profile = _make_profile()

        cfg = build_recorder_config(mic, profile)

        assert isinstance(cfg, RecorderConfig)
        assert cfg.contract_version == 1
        assert cfg.revision == 1
        assert cfg.instance_id == "0869-0389-00000000CAFE"
        assert cfg.profile_slug == "ultramic_384_evo"
        assert cfg.workspace_name == "ultramic-384-evo-cafe"
        assert cfg.device.kind == "usb_serial"
        assert cfg.device.usb_vendor_id == "0869"
        assert cfg.device.usb_product_id == "0389"
        assert cfg.device.usb_serial == "00000000CAFE"
        assert cfg.audio.sample_rate_hz == 384_000
        assert cfg.audio.channels == 1
        assert cfg.audio.sample_format == "S16LE"
        assert cfg.processing.gain_db == 12.0
        assert cfg.stream.raw_enabled is True
        assert cfg.stream.processed_enabled is True
        assert cfg.stream.segment_duration_s == 10
        assert cfg.output_format == "flac"

    def test_usb_port_microphone_builds_port_selector(self) -> None:
        mic = _make_mic(
            hardware_id="19f7-0003-port1-3.2",
            workspace_name="rode-nt-usb-p1d3d2",
            profile_slug="rode_nt_usb",
            usb_vendor_id="19f7",
            usb_product_id="0003",
            usb_serial=None,
            usb_bus_path="1-3.2",
        )
        profile = _make_profile(
            "rode_nt_usb",
            sample_rate_hz=48_000,
            channels=2,
            gain_db=0.0,
            processed_enabled=False,
        )

        cfg = build_recorder_config(mic, profile)

        assert cfg.instance_id == "19f7-0003-port1-3.2"
        assert cfg.device.kind == "usb_port"
        assert cfg.device.usb_vendor_id == "19f7"
        assert cfg.device.usb_product_id == "0003"
        assert cfg.device.usb_bus_path == "1-3.2"
        assert cfg.audio.channels == 2
        assert cfg.stream.processed_enabled is False

    def test_alsa_fallback_builds_alsa_selector(self) -> None:
        mic = _make_mic(
            hardware_id="alsa-card3",
            workspace_name="generic-usb-c003",
            profile_slug="generic_usb",
            usb_vendor_id=None,
            usb_product_id=None,
            usb_serial=None,
            usb_bus_path=None,
            alsa_device="hw:3,0",
        )
        profile = _make_profile(
            "generic_usb",
            sample_rate_hz=48_000,
            channels=1,
            gain_db=0.0,
            processed_enabled=False,
            output_format="wav",
        )

        cfg = build_recorder_config(mic, profile)

        assert cfg.device.kind == "alsa"
        assert cfg.device.alsa_device == "hw:3,0"
        assert cfg.output_format == "wav"

    def test_profile_with_raw_disabled_is_rejected(self) -> None:
        mic = _make_mic()
        profile = _make_profile(raw_enabled=False)

        with pytest.raises(ValueError, match="raw_enabled=False"):
            build_recorder_config(mic, profile)

    def test_capture_channels_override_output_channels(self) -> None:
        mic = _make_mic()
        profile = _make_profile(channels=1)
        profile.config["audio"]["capture_channels"] = 2

        cfg = build_recorder_config(mic, profile)

        assert cfg.audio.channels == 2

    @pytest.mark.parametrize(
        "bad_id",
        [
            "../escape",
            "sub/dir",
            ".hidden",
            "-leading-dash",
            "0869-0389-SN:00 12",
            "0869-0389-UNIT/01",
            "a" * 129,
            "bad\x00id",
            "",
        ],
    )
    def test_rejects_invalid_instance_id(self, bad_id: str) -> None:
        mic = _make_mic(hardware_id=bad_id)
        profile = _make_profile()

        with pytest.raises((ValueError, ValidationError)):
            build_recorder_config(mic, profile)

    def test_matches_device_identity_vectors(self) -> None:
        """Controller ``instance_id`` equals ``DeviceInfo.stable_device_id`` on all vectors."""
        doc = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
        profile = _make_profile()

        for idx, case in enumerate(doc["vectors"]):
            vendor = case["usb_vendor_id"]
            product = case["usb_product_id"]
            serial = case["usb_serial"] or None
            bus_path = case["usb_bus_path"]

            info = DeviceInfo(
                alsa_card_index=idx,
                alsa_name="Synthetic",
                alsa_device=f"hw:{idx},0",
                usb_vendor_id=vendor,
                usb_product_id=product,
                usb_serial=serial,
                usb_bus_path=bus_path,
            )

            if case["expected_accepted"]:
                mic = _make_mic(
                    hardware_id=info.stable_device_id,
                    workspace_name=f"mic-{idx}",
                    usb_vendor_id=vendor,
                    usb_product_id=product,
                    usb_serial=serial,
                    usb_bus_path=bus_path,
                    alsa_device=info.alsa_device,
                )
                cfg = build_recorder_config(mic, profile)
                assert cfg.instance_id == case["expected_instance_id"], case["name"]
            elif vendor and product:
                mic = _make_mic(
                    hardware_id=info.stable_device_id,
                    workspace_name=f"mic-{idx}",
                    usb_vendor_id=vendor,
                    usb_product_id=product,
                    usb_serial=serial,
                    usb_bus_path=bus_path,
                )
                with pytest.raises((ValueError, ValidationError)):
                    build_recorder_config(mic, profile)

    def test_udev_identify_binary_matches_all_device_identity_vectors(self, tmp_path: Path) -> None:
        """When built, ``udev-identify`` agrees with Controller on all device identity vectors."""
        binary = REPO_ROOT / "target" / "debug" / "silvasonic-recorder"
        if not binary.is_file():
            pytest.skip("target/debug/silvasonic-recorder not built")

        doc = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
        profile = _make_profile()
        for idx, case in enumerate(doc["vectors"]):
            if not case["expected_accepted"]:
                continue
            vendor = case["usb_vendor_id"]
            product = case["usb_product_id"]
            serial = case["usb_serial"] or None
            bus_path = case["usb_bus_path"]

            info = DeviceInfo(
                alsa_card_index=idx,
                alsa_name="Synthetic",
                alsa_device=f"hw:{idx},0",
                usb_vendor_id=vendor,
                usb_product_id=product,
                usb_serial=serial,
                usb_bus_path=bus_path,
            )
            mic = _make_mic(
                hardware_id=info.stable_device_id,
                workspace_name=f"mic-{idx}",
                usb_vendor_id=vendor,
                usb_product_id=product,
                usb_serial=serial,
                usb_bus_path=bus_path,
                alsa_device=info.alsa_device,
            )
            cfg = build_recorder_config(mic, profile)

            sysfs = tmp_path / f"sysfs-{idx}"
            devpath = _create_synthetic_sysfs_card(
                sysfs,
                card_index=idx,
                vendor_id=vendor,
                product_id=product,
                serial=serial,
                bus_path=bus_path,
            )
            proc = subprocess.run(
                [
                    str(binary),
                    "udev-identify",
                    "--sysfs-root",
                    str(sysfs),
                    "--devpath",
                    devpath,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            assert proc.returncode == 0, f"{case['name']}: {proc.stderr}"
            assert proc.stdout.strip() == f"SILVASONIC_DEVICE_ID={cfg.instance_id}"


@pytest.mark.unit
class TestRecorderConfigStore:
    """Atomic writes, revision bumping, no-op on unchanged, removal, and path confinement."""

    def test_writes_atomically_with_file_and_dir_fsync(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())

        events: list[str] = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd: int) -> None:
            kind = "dir_fsync" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file_fsync"
            events.append(kind)
            real_fsync(fd)

        def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            events.append(f"replace:{Path(dst).name}")
            real_replace(src, dst)

        with (
            patch("silvasonic.controller.recorder_config.os.fsync", side_effect=spy_fsync),
            patch("silvasonic.controller.recorder_config.os.replace", side_effect=spy_replace),
        ):
            written = store.write_if_changed(cfg)

        assert written is True
        # Exact binding order for both <instance_id>.json and .revisions:
        # fsync temp file -> atomic os.replace -> fsync containing directory.
        assert events == [
            "file_fsync",
            f"replace:{cfg.instance_id}.json",
            "dir_fsync",
            "file_fsync",
            "replace:.revisions",
            "dir_fsync",
        ]

        target = config_dir / f"{cfg.instance_id}.json"
        assert target.is_file()
        assert [p for p in config_dir.iterdir() if not p.name.startswith(".")] == [target]
        assert [p for p in config_dir.iterdir() if p.name.endswith(".tmp")] == []
        parsed = RecorderConfig.model_validate_json(target.read_text(encoding="utf-8"))
        assert parsed.revision == 1
        assert parsed.instance_id == cfg.instance_id

    def test_crash_between_write_and_rename_leaves_old_file_intact(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        mic = _make_mic()
        initial = build_recorder_config(mic, _make_profile(gain_db=6.0))
        assert store.write_if_changed(initial) is True

        target = config_dir / f"{initial.instance_id}.json"
        old_bytes = target.read_bytes()

        updated = build_recorder_config(mic, _make_profile(gain_db=18.0))
        with (
            patch(
                "silvasonic.controller.recorder_config.os.replace",
                side_effect=OSError("simulated power loss during rename"),
            ),
            pytest.raises(OSError, match="simulated power loss"),
        ):
            store.write_if_changed(updated)

        # Old file is byte-for-byte intact and no temporary file lingers.
        assert target.read_bytes() == old_bytes
        assert [p for p in config_dir.iterdir() if not p.name.startswith(".")] == [target]
        assert [p for p in config_dir.iterdir() if p.name.endswith(".tmp")] == []

        # A subsequent successful write still cleanly advances revision from 1 to 2.
        assert store.write_if_changed(updated) is True
        parsed = RecorderConfig.model_validate_json(target.read_text(encoding="utf-8"))
        assert parsed.revision == 2
        assert parsed.processing.gain_db == 18.0

    def test_unchanged_content_writes_nothing(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())

        assert store.write_if_changed(cfg) is True
        target = config_dir / f"{cfg.instance_id}.json"
        before_stat = target.stat()

        with patch("silvasonic.controller.recorder_config.os.replace") as mock_replace:
            assert store.write_if_changed(cfg) is False
            mock_replace.assert_not_called()

        after_stat = target.stat()
        assert after_stat.st_ino == before_stat.st_ino
        assert after_stat.st_mtime_ns == before_stat.st_mtime_ns

    def test_revision_rises_on_content_change_and_across_restarts(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config" / "recorder"
        mic = _make_mic()
        store1 = RecorderConfigStore(config_dir)

        cfg1 = build_recorder_config(mic, _make_profile(gain_db=0.0))
        assert store1.write_if_changed(cfg1) is True
        target = config_dir / f"{cfg1.instance_id}.json"
        assert RecorderConfig.model_validate_json(target.read_text()).revision == 1

        cfg2 = build_recorder_config(mic, _make_profile(gain_db=12.0))
        assert store1.write_if_changed(cfg2) is True
        assert RecorderConfig.model_validate_json(target.read_text()).revision == 2

        # Fresh store simulates Controller restart reading disk state.
        store2 = RecorderConfigStore(config_dir)
        assert store2.write_if_changed(cfg2) is False
        assert RecorderConfig.model_validate_json(target.read_text()).revision == 2

        cfg3 = build_recorder_config(mic, _make_profile(gain_db=12.0, segment_duration_s=30))
        assert store2.write_if_changed(cfg3) is True
        assert RecorderConfig.model_validate_json(target.read_text()).revision == 3

    def test_two_microphones_produce_two_independent_files(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)

        mic_a = _make_mic(
            hardware_id="0869-0389-00000000CAFE",
            workspace_name="ultramic-384-evo-cafe",
            usb_serial="00000000CAFE",
        )
        mic_b = _make_mic(
            hardware_id="19f7-0003-port1-3.2",
            workspace_name="rode-nt-usb-p1d3d2",
            profile_slug="rode_nt_usb",
            usb_vendor_id="19f7",
            usb_product_id="0003",
            usb_serial=None,
            usb_bus_path="1-3.2",
        )
        cfg_a = build_recorder_config(mic_a, _make_profile("ultramic_384_evo", gain_db=6.0))
        cfg_b = build_recorder_config(
            mic_b,
            _make_profile(
                "rode_nt_usb", sample_rate_hz=48_000, channels=2, processed_enabled=False
            ),
        )

        result = store.sync([cfg_a, cfg_b])
        assert result.written == {cfg_a.instance_id, cfg_b.instance_id}
        assert result.removed == set()
        assert {p.name for p in config_dir.glob("*.json")} == {
            "0869-0389-00000000CAFE.json",
            "19f7-0003-port1-3.2.json",
        }

        stat_b_before = (config_dir / "19f7-0003-port1-3.2.json").stat()

        # Change only mic A: mic B must not be rewritten.
        cfg_a2 = build_recorder_config(mic_a, _make_profile("ultramic_384_evo", gain_db=12.0))
        result2 = store.sync([cfg_a2, cfg_b])
        assert result2.written == {cfg_a.instance_id}
        assert (config_dir / "19f7-0003-port1-3.2.json").stat().st_ino == stat_b_before.st_ino
        assert (
            RecorderConfig.model_validate_json(
                (config_dir / "0869-0389-00000000CAFE.json").read_text()
            ).revision
            == 2
        )
        assert (
            RecorderConfig.model_validate_json(
                (config_dir / "19f7-0003-port1-3.2.json").read_text()
            ).revision
            == 1
        )

    def test_sync_removes_disabled_and_unplugged_files_and_respects_preserve_and_scan_failure(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg_a = build_recorder_config(
            _make_mic("0869-0389-00000000AAAA", workspace_name="mic-a", usb_serial="00000000AAAA"),
            _make_profile(),
        )
        cfg_b = build_recorder_config(
            _make_mic("0869-0389-00000000BBBB", workspace_name="mic-b", usb_serial="00000000BBBB"),
            _make_profile(),
        )
        store.sync([cfg_a, cfg_b])

        # On scan failure (remove_orphans=False), neither file is deleted.
        scan_fail = store.sync([], remove_orphans=False)
        assert scan_fail.removed == set()
        assert (config_dir / f"{cfg_a.instance_id}.json").is_file()
        assert (config_dir / f"{cfg_b.instance_id}.json").is_file()

        # Held id in preserve_ids stays while unpreserved orphan is removed.
        held = store.sync([], preserve_ids=frozenset({cfg_a.instance_id}))
        assert held.removed == {cfg_b.instance_id}
        assert (config_dir / f"{cfg_a.instance_id}.json").is_file()
        assert not (config_dir / f"{cfg_b.instance_id}.json").exists()

        # Re-adding removed mic bumps its revision past the deleted revision (1 -> 2).
        re_added = store.sync([cfg_a, cfg_b])
        assert re_added.written == {cfg_b.instance_id}
        assert (
            RecorderConfig.model_validate_json(
                (config_dir / f"{cfg_b.instance_id}.json").read_text()
            ).revision
            == 2
        )

    @pytest.mark.parametrize(
        "bad_id",
        [
            "../outside",
            "../../etc/passwd",
            "sub/path",
            ".dotfile",
            "bad:char",
            "bad space",
            "bad\\slash",
            "",
        ],
    )
    def test_unexpected_id_cannot_leave_directory(self, tmp_path: Path, bad_id: str) -> None:
        config_dir = tmp_path / "config" / "recorder"
        config_dir.mkdir(parents=True)
        store = RecorderConfigStore(config_dir)

        with pytest.raises(ValueError, match="instance_id"):
            store.config_path(bad_id)

        with pytest.raises(ValueError, match="instance_id"):
            store.remove(bad_id)

        # Nothing written outside config_dir
        assert list(tmp_path.rglob("*.json")) == []

    def test_failed_write_of_one_microphone_still_removes_a_disabled_one(
        self, tmp_path: Path
    ) -> None:
        """Disk full on mic B write must still remove disabled mic A's config file (Finding 2)."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg_a = build_recorder_config(
            _make_mic("0869-0389-00000000AAAA", workspace_name="mic-a", usb_serial="00000000AAAA"),
            _make_profile(),
        )
        cfg_b = build_recorder_config(
            _make_mic("0869-0389-00000000BBBB", workspace_name="mic-b", usb_serial="00000000BBBB"),
            _make_profile(),
        )
        store.sync([cfg_a])

        with patch(
            "silvasonic.controller.recorder_config.tempfile.NamedTemporaryFile",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            result = store.sync([cfg_b])

        assert not (config_dir / f"{cfg_a.instance_id}.json").exists()
        assert result.removed == {cfg_a.instance_id}
        assert result.failed == {cfg_b.instance_id}

    def test_failed_write_of_one_microphone_still_writes_the_other(self, tmp_path: Path) -> None:
        """An I/O error writing mic A must not stop mic B's config file from being written."""
        config_dir = tmp_path / "config" / "recorder"
        config_dir.mkdir(parents=True)
        store = RecorderConfigStore(config_dir)
        cfg_a = build_recorder_config(
            _make_mic("0869-0389-00000000AAAA", workspace_name="mic-a", usb_serial="00000000AAAA"),
            _make_profile(),
        )
        cfg_b = build_recorder_config(
            _make_mic("0869-0389-00000000BBBB", workspace_name="mic-b", usb_serial="00000000BBBB"),
            _make_profile(),
        )

        real_replace = os.replace

        def fail_only_a(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            if cfg_a.instance_id in str(dst):
                raise OSError(errno.EIO, "Input/output error")
            real_replace(src, dst)

        with patch("silvasonic.controller.recorder_config.os.replace", side_effect=fail_only_a):
            result = store.sync([cfg_a, cfg_b])

        assert (config_dir / f"{cfg_b.instance_id}.json").is_file()
        assert not (config_dir / f"{cfg_a.instance_id}.json").exists()
        assert result.written == {cfg_b.instance_id}
        assert result.failed == {cfg_a.instance_id}

    def test_revision_rises_after_removal_and_controller_restart(self, tmp_path: Path) -> None:
        """Revision must keep rising after disable/removal and a Controller restart (Finding 4)."""
        config_dir = tmp_path / "config" / "recorder"
        mic = _make_mic("0869-0389-00000000AAAA", workspace_name="mic-a", usb_serial="00000000AAAA")
        store = RecorderConfigStore(config_dir)
        store.sync([build_recorder_config(mic, _make_profile(gain_db=0.0))])
        store.sync([build_recorder_config(mic, _make_profile(gain_db=6.0))])
        store.sync([])

        # Fresh store simulates Controller restart after the file was removed.
        RecorderConfigStore(config_dir).sync(
            [build_recorder_config(mic, _make_profile(gain_db=12.0))]
        )
        doc = RecorderConfig.model_validate_json(
            (config_dir / f"{mic.hardware_id}.json").read_text(encoding="utf-8")
        )
        assert doc.revision > 2

    def test_sync_cleans_up_stale_tmp_files_from_power_loss(self, tmp_path: Path) -> None:
        """Stale .*.tmp files left by power loss are cleaned up during sync (Finding 8)."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())
        store.sync([cfg])

        stale_tmp = config_dir / f".{cfg.instance_id}.crash123.tmp"
        stale_tmp.write_text("partial-write", encoding="utf-8")

        store.sync([cfg])

        assert not stale_tmp.exists()
        assert (config_dir / f"{cfg.instance_id}.json").is_file()
        assert (config_dir / ".revisions").is_file()

    def test_written_config_file_mode_is_0644(self, tmp_path: Path) -> None:
        """Written config file must be world-readable (0644) for the native Recorder user."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())

        assert store.write_if_changed(cfg) is True

        target = config_dir / f"{cfg.instance_id}.json"
        assert stat.S_IMODE(target.stat().st_mode) == 0o644

    def test_atomic_tmp_file_created_in_config_dir(self, tmp_path: Path) -> None:
        """Temp file must live inside config_dir so os.replace stays on the same filesystem."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())

        dirs_seen: list[Path | None] = []
        real_ntf = tempfile.NamedTemporaryFile

        def spy_ntf(*args: Any, **kwargs: Any) -> Any:
            raw_dir = kwargs.get("dir")
            dirs_seen.append(Path(raw_dir) if raw_dir is not None else None)
            return real_ntf(*args, **kwargs)

        with patch(
            "silvasonic.controller.recorder_config.tempfile.NamedTemporaryFile",
            side_effect=spy_ntf,
        ):
            assert store.write_if_changed(cfg) is True

        assert dirs_seen
        assert all(d == config_dir for d in dirs_seen)

    def test_remove_fsyncs_config_directory(self, tmp_path: Path) -> None:
        """Removing a config file must fsync config_dir so the unlink is durable."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())
        store.write_if_changed(cfg)

        fsynced_dirs: list[Path] = []

        def spy_fsync_dir(directory: Path) -> None:
            fsynced_dirs.append(directory)

        with (
            patch("silvasonic.controller.recorder_config._fsync_dir", side_effect=spy_fsync_dir),
            # Disable _save_revisions side-effect so only remove()'s own fsync is measured.
            patch.object(store, "_save_revisions"),
        ):
            assert store.remove(cfg.instance_id) is True

        assert fsynced_dirs == [config_dir]

    def test_symlink_escaping_config_dir_is_rejected(self, tmp_path: Path) -> None:
        """A symlink inside config_dir targeting an outside path must be rejected."""
        config_dir = tmp_path / "config" / "recorder"
        config_dir.mkdir(parents=True)
        outside = tmp_path / "outside.json"
        outside.write_text("keep-me", encoding="utf-8")

        cfg = build_recorder_config(_make_mic(), _make_profile())
        link = config_dir / f"{cfg.instance_id}.json"
        link.symlink_to(outside)

        store = RecorderConfigStore(config_dir)
        with pytest.raises(ValueError, match="escapes"):
            store.config_path(cfg.instance_id)
        with pytest.raises(ValueError, match="escapes"):
            store.write_if_changed(cfg)
        with pytest.raises(ValueError, match="escapes"):
            store.remove(cfg.instance_id)

        assert outside.read_text(encoding="utf-8") == "keep-me"

    def test_sync_ignores_unexpected_json_filename(self, tmp_path: Path) -> None:
        """A foreign .json file failing INSTANCE_ID_PATTERN is logged and never deleted (L4)."""
        config_dir = tmp_path / "config" / "recorder"
        config_dir.mkdir(parents=True)
        unexpected = config_dir / "bad:name!.json"
        unexpected.write_text('{"note": "operator"}\n', encoding="utf-8")

        store = RecorderConfigStore(config_dir)
        with capture_logs() as logs:
            result = store.sync([])

        assert unexpected.is_file()
        assert result.removed == frozenset()
        assert any(
            e["event"] == "recorder_config.ignoring_unexpected_file"
            and e.get("name") == "bad:name!.json"
            for e in logs
        )

    @pytest.mark.parametrize(
        ("label", "mic", "profile"),
        [
            (
                "usb_serial_flac_default",
                _make_mic(),
                _make_profile(),
            ),
            (
                "usb_port_flac",
                _make_mic(
                    hardware_id="19f7-0003-port1-3.2",
                    workspace_name="rode-nt-usb-p1d3d2",
                    profile_slug="rode_nt_usb",
                    usb_vendor_id="19f7",
                    usb_product_id="0003",
                    usb_serial=None,
                    usb_bus_path="1-3.2",
                ),
                _make_profile("rode_nt_usb", sample_rate_hz=48_000, channels=1),
            ),
            (
                "alsa_explicit_wav",
                _make_mic(
                    hardware_id="alsa-card3",
                    workspace_name="generic-usb-c003",
                    profile_slug="generic_usb",
                    usb_vendor_id=None,
                    usb_product_id=None,
                    usb_serial=None,
                    usb_bus_path=None,
                    alsa_device="hw:3,0",
                ),
                _make_profile("generic_usb", sample_rate_hz=48_000, output_format="wav"),
            ),
        ],
    )
    def test_written_json_validates_against_contract_schema(
        self, tmp_path: Path, label: str, mic: Microphone, profile: MicProfileDB
    ) -> None:
        """Written JSON files conform to contracts/recorder-config/schema.json (R1a)."""
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)

        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        cfg = build_recorder_config(mic, profile)
        assert store.write_if_changed(cfg) is True

        raw = json.loads((config_dir / f"{cfg.instance_id}.json").read_text(encoding="utf-8"))
        errors = list(validator.iter_errors(raw))
        assert errors == [], f"{label}: {[e.message for e in errors]}"
        assert raw["contract_version"] == 1
        assert raw["instance_id"] == cfg.instance_id
        assert raw["workspace_name"] == cfg.workspace_name
        assert raw["output_format"] == cfg.output_format
        assert "flac_compression_level" in raw
        assert "heartbeat_interval_s" in raw
        assert "ring_buffer_s" in raw
        assert "stall_timeout_s" in raw

    def test_ensures_workspace_dir_exists_before_writing_config_file(self, tmp_path: Path) -> None:
        """<data_root>/recorder/<workspace_name> is created BEFORE <instance_id>.json (S8-2)."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        store = RecorderConfigStore(config_dir, recorder_dir=recorder_dir)
        cfg = build_recorder_config(_make_mic(), _make_profile())
        expected_ws = recorder_dir / cfg.workspace_name

        ws_existed_at_replace: list[bool] = []
        real_replace = os.replace

        def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            if Path(dst).name == f"{cfg.instance_id}.json":
                ws_existed_at_replace.append(expected_ws.is_dir())
            real_replace(src, dst)

        with patch("silvasonic.controller.recorder_config.os.replace", side_effect=spy_replace):
            assert store.write_if_changed(cfg) is True

        assert ws_existed_at_replace == [True]
        assert expected_ws.is_dir()

        # Unchanged cycle touches neither config file nor workspace dir.
        with (
            patch("silvasonic.controller.recorder_config.os.replace") as mock_replace,
            patch.object(Path, "mkdir") as mock_mkdir,
        ):
            assert store.write_if_changed(cfg) is False
            mock_replace.assert_not_called()
            mock_mkdir.assert_not_called()

    def test_workspace_dir_symlink_escape_is_refused_without_writing_config(
        self, tmp_path: Path
    ) -> None:
        """A symlinked workspace directory escaping recorder_dir is refused before config write."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        recorder_dir.mkdir(parents=True)
        outside = tmp_path / "outside-dir"
        outside.mkdir()

        cfg = build_recorder_config(_make_mic(), _make_profile())
        (recorder_dir / cfg.workspace_name).symlink_to(outside)

        store = RecorderConfigStore(config_dir, recorder_dir=recorder_dir)
        with pytest.raises(ValueError, match="workspace"):
            store.write_if_changed(cfg)

        assert not (config_dir / f"{cfg.instance_id}.json").exists()

    def test_workspace_dir_failure_on_one_mic_is_isolated_from_sibling(
        self, tmp_path: Path
    ) -> None:
        """A workspace dir failure for mic A does not block writing mic B (K-01)."""
        config_dir = tmp_path / "config" / "recorder"
        recorder_dir = tmp_path / "recorder"
        recorder_dir.mkdir(parents=True)

        cfg_a = build_recorder_config(
            _make_mic("0869-0389-00000000AAAA", workspace_name="mic-a", usb_serial="00000000AAAA"),
            _make_profile(),
        )
        cfg_b = build_recorder_config(
            _make_mic("0869-0389-00000000BBBB", workspace_name="mic-b", usb_serial="00000000BBBB"),
            _make_profile(),
        )
        # Put a regular file where mic-a's workspace directory should be.
        (recorder_dir / cfg_a.workspace_name).write_text("not-a-dir", encoding="utf-8")

        store = RecorderConfigStore(config_dir, recorder_dir=recorder_dir)
        result = store.sync([cfg_a, cfg_b])

        assert result.failed == {cfg_a.instance_id}
        assert result.written == {cfg_b.instance_id}
        assert not (config_dir / f"{cfg_a.instance_id}.json").exists()
        assert (config_dir / f"{cfg_b.instance_id}.json").is_file()
        assert (recorder_dir / cfg_b.workspace_name).is_dir()

    def test_sync_overwrite_existing_false_preserves_existing_file_on_content_change(
        self, tmp_path: Path
    ) -> None:
        """K-01: overwrite_existing=False keeps existing files untouched when content differs."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)

        cfg_a_v1 = build_recorder_config(
            _make_mic("0869-0389-00000000AAAA", workspace_name="mic-a", usb_serial="00000000AAAA"),
            _make_profile(),
        )
        store.sync([cfg_a_v1])
        path_a = config_dir / f"{cfg_a_v1.instance_id}.json"
        before_bytes = path_a.read_bytes()
        before_ino = path_a.stat().st_ino

        # Changed content for mic A, plus brand-new mic B not yet on disk.
        new_gain = cfg_a_v1.processing.gain_db + 6.0
        cfg_a_v2 = cfg_a_v1.model_copy(
            update={"processing": cfg_a_v1.processing.model_copy(update={"gain_db": new_gain})}
        )
        cfg_b = build_recorder_config(
            _make_mic("0869-0389-00000000BBBB", workspace_name="mic-b", usb_serial="00000000BBBB"),
            _make_profile(),
        )

        res = store.sync([cfg_a_v2, cfg_b], remove_orphans=False, overwrite_existing=False)
        assert res.unchanged == {cfg_a_v1.instance_id}
        assert res.written == {cfg_b.instance_id}
        assert path_a.read_bytes() == before_bytes
        assert path_a.stat().st_ino == before_ino
        assert json.loads(before_bytes)["revision"] == 1

        # Once overwrite_existing returns to True, mic A updates cleanly to revision 2.
        res_recover = store.sync([cfg_a_v2, cfg_b], remove_orphans=True, overwrite_existing=True)
        assert res_recover.written == {cfg_a_v1.instance_id}
        assert json.loads(path_a.read_text(encoding="utf-8"))["revision"] == 2


@pytest.mark.unit
class TestWorkspaceNamesExtraction:
    """S8-1: workspace_names.py owns naming helpers and container_spec re-exports them."""

    def test_workspace_names_module_and_container_spec_reexport(self) -> None:
        from silvasonic.controller import container_spec, workspace_names

        assert workspace_names.generate_workspace_name is container_spec.generate_workspace_name
        assert workspace_names._device_suffix is container_spec._device_suffix
        mic = _make_mic(workspace_name="")
        assert workspace_names.generate_workspace_name("ultramic_384_evo", mic) == (
            "ultramic-384-evo-cafe"
        )
