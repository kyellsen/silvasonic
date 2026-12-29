"""Unit tests for ``silvasonic_hardware`` inventory and bench checks (hw1 R1, R2, R5, R6, R7, R8).

Uses injectable fixture trees and fake clocks/runners — no Pi, no wall-clock timing.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import signal
import stat
import struct
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SLOT_ROOT = _REPO_ROOT / "deploy" / "slot"
_LIBEXEC = _SLOT_ROOT / "usr" / "local" / "libexec"
if str(_LIBEXEC) not in sys.path:
    sys.path.insert(0, str(_LIBEXEC))

pytestmark = pytest.mark.unit


DEFAULT_TEST_USB_SERIAL = "24F3190361B2C4D5"
DEFAULT_TEST_INSTANCE_ID = f"0869-0389-{DEFAULT_TEST_USB_SERIAL}"


class FakeClock:
    """Deterministic monotonic clock and sleep stub (zero wall-clock waits)."""

    def __init__(
        self,
        start: float = 1000.0,
        on_sleep: Callable[[float], None] | None = None,
    ) -> None:
        """Initialize deterministic clock."""
        self.now = start
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(seconds)


@dataclass
class BoardFixture:
    """Builder for a fake Linux sysfs/procfs/device-tree/data tree."""

    root: Path
    clock: FakeClock = field(default_factory=FakeClock)
    cmd_responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = field(
        default_factory=dict
    )
    cmd_handler: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    free_bytes: int = 20 * 1024**3
    cpu_count: int = 4
    btime: int = 1_767_000_000
    now_utc: dt.datetime = field(
        default_factory=lambda: dt.datetime(2026, 12, 29, 12, 0, 0, tzinfo=dt.UTC)
    )

    @property
    def dt_root(self) -> Path:
        return self.root / "proc" / "device-tree"

    @property
    def proc_root(self) -> Path:
        return self.root / "proc"

    @property
    def sys_root(self) -> Path:
        return self.root / "sys"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def run_dir(self) -> Path:
        return self.root / "run" / "silvasonic-hardware"

    @property
    def recorder_run_dir(self) -> Path:
        return self.root / "run" / "silvasonic"

    @property
    def recorder_data_dir(self) -> Path:
        return self.data_dir / "silvasonic" / "recorder"

    def init_dirs(self) -> None:
        for d in (
            self.dt_root,
            self.proc_root,
            self.sys_root / "block",
            self.sys_root / "class" / "net",
            self.sys_root / "class" / "hwmon",
            self.sys_root / "class" / "thermal",
            self.data_dir / "update",
            self.recorder_run_dir,
            self.recorder_data_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        self.set_stat_btime(self.btime)

    def set_stat_btime(self, btime: int) -> None:
        self.btime = btime
        (self.proc_root / "stat").write_text(
            f"cpu  0 0 0 0 0 0 0 0 0 0\nbtime {btime}\n",
            encoding="utf-8",
        )

    def set_board(
        self,
        *,
        model: str = "Raspberry Pi 5 Model B Rev 1.0",
        serial: str = "10000000deadbeef",
        bootloader_date: str | None = "2025-05-08",
        max_current_ma: int | None = 5000,
        usb_max_current_enable: bool | None = True,
    ) -> None:
        self.dt_root.mkdir(parents=True, exist_ok=True)
        (self.dt_root / "model").write_bytes(model.encode("utf-8") + b"\x00")
        (self.dt_root / "serial-number").write_bytes(serial.encode("utf-8") + b"\x00")
        if bootloader_date is not None:
            ts = int(
                dt.datetime.strptime(bootloader_date, "%Y-%m-%d").replace(tzinfo=dt.UTC).timestamp()
            )
            bl_dir = self.dt_root / "chosen" / "bootloader"
            bl_dir.mkdir(parents=True, exist_ok=True)
            (bl_dir / "build-timestamp").write_bytes(struct.pack(">I", ts))
        pw_dir = self.dt_root / "chosen" / "power"
        pw_dir.mkdir(parents=True, exist_ok=True)
        if max_current_ma is not None:
            (pw_dir / "max_current").write_bytes(struct.pack(">I", max_current_ma))
        if usb_max_current_enable is not None:
            (pw_dir / "usb_max_current_enable").write_bytes(
                struct.pack(">I", 1 if usb_max_current_enable else 0)
            )

    def set_hat(self, vendor: str, product: str) -> None:
        hat_dir = self.dt_root / "hat"
        hat_dir.mkdir(parents=True, exist_ok=True)
        (hat_dir / "vendor").write_bytes(vendor.encode("utf-8") + b"\x00")
        (hat_dir / "product").write_bytes(product.encode("utf-8") + b"\x00")

    def set_memory(
        self,
        *,
        total_mib: int = 4048,
        available_mib: int = 3200,
        cgroup_high_mib: int | None = 384,
        cgroup_max_mib: int | None = 512,
    ) -> None:
        (self.proc_root / "meminfo").write_text(
            f"MemTotal:       {total_mib * 1024} kB\n"
            f"MemFree:        {available_mib * 1024} kB\n"
            f"MemAvailable:   {available_mib * 1024} kB\n",
            encoding="utf-8",
        )
        cg_rel = "system.slice/silvasonic-slot-first-boot.service"
        (self.proc_root / "self").mkdir(parents=True, exist_ok=True)
        (self.proc_root / "self" / "cgroup").write_text(f"0::/{cg_rel}\n", encoding="utf-8")
        cg_dir = self.sys_root / "fs" / "cgroup" / cg_rel
        cg_dir.mkdir(parents=True, exist_ok=True)
        (cg_dir / "memory.high").write_text(
            f"{cgroup_high_mib * 1024 * 1024}\n" if cgroup_high_mib is not None else "max\n",
            encoding="utf-8",
        )
        (cg_dir / "memory.max").write_text(
            f"{cgroup_max_mib * 1024 * 1024}\n" if cgroup_max_mib is not None else "max\n",
            encoding="utf-8",
        )

    def add_block_device(
        self,
        name: str,
        *,
        model: str = "SC256",
        size_bytes: int = 256 * 1000**3,
        is_boot: bool = False,
        boot_part_suffix: str = "p5",
        nvme_link_speed: str | None = None,
        usb: bool = False,
        partlabels: tuple[str, ...] = (
            "bootsel",
            "data",
            "boot-a",
            "boot-b",
            "root-a",
            "root-b",
        ),
    ) -> None:
        blk = self.sys_root / "block" / name
        (blk / "device").mkdir(parents=True, exist_ok=True)
        if name.startswith("mmcblk"):
            (blk / "device" / "name").write_text(f"{model}\n", encoding="utf-8")
        else:
            (blk / "device" / "model").write_text(f"{model}\n", encoding="utf-8")
        (blk / "size").write_text(f"{size_bytes // 512}\n", encoding="utf-8")
        if nvme_link_speed is not None:
            pci_dev = blk / "device" / "device"
            pci_dev.mkdir(parents=True, exist_ok=True)
            (pci_dev / "current_link_speed").write_text(f"{nvme_link_speed}\n", encoding="utf-8")
        if usb:
            (blk / "removable").write_text("1\n", encoding="utf-8")
            usb_target = self.sys_root / "devices" / "platform" / "usb1" / name
            usb_target.mkdir(parents=True, exist_ok=True)
            (usb_target / "model").write_text(f"{model}\n", encoding="utf-8")
            dev_link = blk / "device"
            if dev_link.is_dir() and not dev_link.is_symlink():
                for child in dev_link.iterdir():
                    child.unlink()
                dev_link.rmdir()
            dev_link.symlink_to(usb_target)
        for idx, lbl in enumerate(partlabels, start=1):
            part_name = f"{name}p{idx}" if name.startswith(("mmcblk", "nvme")) else f"{name}{idx}"
            pdir = blk / part_name
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "uevent").write_text(
                f"DEVNAME={part_name}\nDEVTYPE=partition\nPARTN={idx}\nPARTNAME={lbl}\n",
                encoding="utf-8",
            )
        if is_boot:
            (self.proc_root / "self").mkdir(parents=True, exist_ok=True)
            root_dev = f"/dev/{name}{boot_part_suffix}"
            (self.proc_root / "self" / "mountinfo").write_text(
                f"27 1 179:5 / / ro,noatime - ext4 {root_dev} rw\n",
                encoding="utf-8",
            )

    def add_net_iface(
        self,
        name: str,
        *,
        kind: str = "ethernet",
        carrier: bool = True,
        operstate: str = "up",
        speed_mbps: int | None = 1000,
    ) -> None:
        iface = self.sys_root / "class" / "net" / name
        (iface / "device").mkdir(parents=True, exist_ok=True)
        if kind == "wifi":
            (iface / "wireless").mkdir(parents=True, exist_ok=True)
        (iface / "carrier").write_text("1\n" if carrier else "0\n", encoding="utf-8")
        (iface / "operstate").write_text(f"{operstate}\n", encoding="utf-8")
        if speed_mbps is not None:
            (iface / "speed").write_text(f"{speed_mbps}\n", encoding="utf-8")

    def set_fan(
        self,
        *,
        rpm: int = 1200,
        cur_state: int = 1,
        max_state: int = 4,
        policy: str = "step_wise",
        available_policies: str = "step_wise user_space",
        temp_c: float = 45.0,
    ) -> tuple[Path, Path, Path]:
        hw = self.sys_root / "class" / "hwmon" / "hwmon1"
        hw.mkdir(parents=True, exist_ok=True)
        (hw / "name").write_text("pwmfan\n", encoding="utf-8")
        rpm_path = hw / "fan1_input"
        rpm_path.write_text(f"{rpm}\n", encoding="utf-8")

        cdev = self.sys_root / "class" / "thermal" / "cooling_device0"
        cdev.mkdir(parents=True, exist_ok=True)
        (cdev / "type").write_text("pwm-fan\n", encoding="utf-8")
        (cdev / "max_state").write_text(f"{max_state}\n", encoding="utf-8")
        cur_path = cdev / "cur_state"
        cur_path.write_text(f"{cur_state}\n", encoding="utf-8")

        tz = self.sys_root / "class" / "thermal" / "thermal_zone0"
        tz.mkdir(parents=True, exist_ok=True)
        (tz / "type").write_text("cpu-thermal\n", encoding="utf-8")
        (tz / "temp").write_text(f"{int(temp_c * 1000)}\n", encoding="utf-8")
        policy_path = tz / "policy"
        policy_path.write_text(f"{policy}\n", encoding="utf-8")
        (tz / "available_policies").write_text(f"{available_policies}\n", encoding="utf-8")
        return rpm_path, cur_path, policy_path

    def set_thermal_only(self, *, temp_c: float = 45.0) -> Path:
        tz = self.sys_root / "class" / "thermal" / "thermal_zone0"
        tz.mkdir(parents=True, exist_ok=True)
        (tz / "type").write_text("cpu-thermal\n", encoding="utf-8")
        temp_path = tz / "temp"
        temp_path.write_text(f"{int(temp_c * 1000)}\n", encoding="utf-8")
        return temp_path

    def set_throttled(self, value: int) -> Path:
        fw = self.sys_root / "bus" / "platform" / "drivers" / "raspberrypi-firmware" / "fw0"
        fw.mkdir(parents=True, exist_ok=True)
        p = fw / "get_throttled"
        p.write_text(f"{value:x}\n", encoding="utf-8")
        return p

    def add_usb_mic(
        self,
        card: int,
        *,
        name: str = "Dodotronic UltraMic 384K EVO at usb-xhci-hcd.0-1, high speed : USB Audio",
        card_id: str = "UltraMic384K",
        usb_id: str = "0869:0389",
        rates: str = "384000",
        channels: int = 1,
        capture: bool = True,
    ) -> None:
        cdir = self.proc_root / "asound" / f"card{card}"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "id").write_text(f"{card_id}\n", encoding="utf-8")
        (cdir / "usbid").write_text(f"{usb_id}\n", encoding="utf-8")
        cap_block = (
            f"\nCapture:\n  Status: Running\n  Interface 1\n    Altset 1\n"
            f"    Format: S16_LE\n    Channels: {channels}\n    Rates: {rates}\n"
            if capture
            else "\nPlayback:\n  Status: Stop\n    Channels: 2\n    Rates: 48000\n"
        )
        (cdir / "stream0").write_text(f"{name}\n{cap_block}", encoding="utf-8")

    def set_recorder_status(
        self,
        instance_id: str = DEFAULT_TEST_INSTANCE_ID,
        *,
        state: str = "recording",
        start_count: int = 1,
        frames_dropped: int = 0,
        segments_promoted: int = 3,
        last_segment_at: str = "2026-12-29T11:59:55Z",
    ) -> Path:
        p = self.recorder_run_dir / instance_id / "status.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "instance_id": instance_id,
            "timestamp": self.now_utc.timestamp(),
            "recorder": {
                "state": state,
                "start_count": start_count,
                "frames_dropped": frames_dropped,
                "segments_promoted": segments_promoted,
                "last_segment_at": last_segment_at,
            },
        }
        p.write_text(json.dumps(doc), encoding="utf-8")
        return p

    def write_segment(
        self,
        workspace: str = DEFAULT_TEST_INSTANCE_ID,
        *,
        filename: str = "20261229T115950Z_11223344_00000001.flac",
        kind: str = "sine",
        sample_rate: int = 48000,
        duration_s: float = 0.2,
        mtime: float | None = None,
    ) -> Path:
        seg_dir = self.recorder_data_dir / workspace / "data" / "raw" / "2026-12-29"
        seg_dir.mkdir(parents=True, exist_ok=True)
        seg_path = seg_dir / filename
        n = int(sample_rate * duration_s)
        t = np.arange(n, dtype=np.float32) / sample_rate
        if kind == "sine":
            samples = 0.25 * np.sin(2.0 * math.pi * 1000.0 * t)
        elif kind == "constant":
            samples = np.full(n, 0.0, dtype=np.float32)
        elif kind == "dc":
            samples = np.full(n, 0.125, dtype=np.float32)
        elif kind == "clipped":
            samples = np.clip(2.0 * np.sin(2.0 * math.pi * 1000.0 * t), -1.0, 1.0)
        else:
            raise ValueError(kind)
        sf.write(str(seg_path), samples, sample_rate, subtype="PCM_16")
        ts = mtime if mtime is not None else float(self.btime + 60)
        os.utime(seg_path, (ts, ts))
        return seg_path

    def make_cmd_runner(self) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
        def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if self.cmd_handler is not None:
                return self.cmd_handler(cmd)
            key = tuple(cmd)
            if key in self.cmd_responses:
                return self.cmd_responses[key]
            # Default benign responses for standard probes
            if cmd[:2] == ["timedatectl", "show"]:
                return subprocess.CompletedProcess(cmd, 0, "yes\n", "")
            if cmd[:4] == ["ip", "-j", "addr", "show"]:
                iface = cmd[-1]
                payload = [
                    {
                        "ifname": iface,
                        "addr_info": [
                            {
                                "family": "inet",
                                "local": "198.51.100.42",
                                "scope": "global",
                            }
                        ],
                    }
                ]
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            if cmd[:1] == ["nmcli"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    "eth0:ethernet:connected\n",
                    "",
                )
            return subprocess.CompletedProcess(cmd, 1, "", "mocked command not configured")

        return _run

    def build_env(self, *, load_runner: Callable[[float, Any], None] | None = None) -> Any:
        from silvasonic_hardware.io_utils import HardwareEnvironment

        def _default_load(dur: float, _stop: Any) -> None:
            self.clock.sleep(dur)
            # Simulate healthy Recorder heartbeats and segment promotion during active load.
            if self.recorder_run_dir.is_dir():
                self.now_utc = self.now_utc + dt.timedelta(seconds=dur)
                for inst_dir in sorted(self.recorder_run_dir.iterdir()):
                    sp = inst_dir / "status.json"
                    if not sp.is_file():
                        continue
                    doc = json.loads(sp.read_text(encoding="utf-8"))
                    rec = doc.get("recorder")
                    if isinstance(rec, dict) and rec.get("state") == "recording":
                        doc["timestamp"] = self.now_utc.timestamp()
                        rec["segments_promoted"] = int(rec.get("segments_promoted") or 0) + max(
                            1, int(dur // 10)
                        )
                        sp.write_text(json.dumps(doc), encoding="utf-8")

        return HardwareEnvironment(
            dt_root=self.dt_root,
            proc_root=self.proc_root,
            sys_root=self.sys_root,
            data_dir=self.data_dir,
            run_dir=self.run_dir,
            recorder_run_dir=self.recorder_run_dir,
            recorder_data_dir=self.recorder_data_dir,
            profiles_dir=_REPO_ROOT / "config" / "profiles",
            release_python=Path(sys.executable),
            cmd_runner=self.make_cmd_runner(),
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
            now_utc=lambda: self.now_utc,
            free_space_bytes=lambda _p: self.free_bytes,
            cpu_count=lambda: self.cpu_count,
            load_runner=load_runner or _default_load,
            mem_test_max_mib=2,
            medium_test_mib=2,
            medium_chunk_mib=1,
            load_duration_s=30.0,
            network_timeout_s=90.0,
            fan_sample_count=4,
            fan_sample_interval_s=0.5,
        )


def _make_pi5_4gb_sd_with_fan(tmp_path: Path) -> tuple[BoardFixture, Path]:
    fx = BoardFixture(tmp_path)
    fx.init_dirs()
    fx.set_board(
        model="Raspberry Pi 5 Model B Rev 1.0",
        serial="10000000abcd9876",
        bootloader_date="2025-05-08",
        max_current_ma=5000,
        usb_max_current_enable=True,
    )
    fx.set_memory(total_mib=3980, available_mib=3100)
    fx.add_block_device("mmcblk0", model="SC256", size_bytes=256 * 1000**3, is_boot=True)
    fx.add_net_iface("eth0", kind="ethernet", carrier=True, speed_mbps=1000)
    rpm_path, cur_path, _policy_path = fx.set_fan(rpm=1100, cur_state=1, max_state=4, temp_c=44.0)
    fx.set_throttled(0)
    fx.add_usb_mic(
        1,
        name="Dodotronic UltraMic 384K EVO at usb-xhci-hcd.0-1, high speed : USB Audio",
        card_id="UltraMic384K",
        usb_id="0869:0389",
        rates="384000",
        channels=1,
    )
    fx.set_recorder_status(DEFAULT_TEST_INSTANCE_ID, segments_promoted=3, frames_dropped=0)
    fx.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="sine")

    # Simulate fan spinning up when cur_state reaches max_state
    def _on_sleep(_secs: float) -> None:
        if cur_path.read_text(encoding="utf-8").strip() == "4":
            rpm_path.write_text("4200\n", encoding="utf-8")

    fx.clock.on_sleep = _on_sleep
    return fx, rpm_path


class TestR1Inventory:
    """R1 & R6: read-only inventory, null on unreadable, no PII/secrets, atomic 0644."""

    def test_inventory_4gb_sd_with_fan_and_privacy(self, tmp_path: Path) -> None:
        from silvasonic_hardware.inventory import run_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_hat("Raspberry Pi Ltd.", "M.2 HAT+")
        env = fx.build_env()
        out_path = fx.run_dir / "status.json"
        doc = run_inventory(env, output_path=out_path)

        assert doc["schema_version"] == 1
        assert doc["board"]["model"] == "Raspberry Pi 5 Model B Rev 1.0"
        assert doc["board"]["serial_last4"] == "9876"
        assert doc["memory"]["total_mib"] == 3980
        assert doc["bootloader"]["build_date"] == "2025-05-08"
        assert doc["power"]["max_current_ma"] == 5000
        assert doc["power"]["usb_max_current_enable"] is True
        assert doc["hat"]["identifiable"] is True
        assert doc["hat"]["vendor"] == "Raspberry Pi Ltd."
        assert doc["hat"]["product"] == "M.2 HAT+"
        assert doc["boot_medium"]["kind"] == "sd"
        assert doc["boot_medium"]["model"] == "SC256"
        assert doc["boot_medium"]["size_bytes"] == 256 * 1000**3
        assert doc["nvme_devices"] == []
        assert doc["other_silvasonic_media"] == []
        assert len(doc["network_interfaces"]) == 1
        iface = doc["network_interfaces"][0]
        assert iface == {
            "name": "eth0",
            "kind": "ethernet",
            "link": True,
            "speed_mbps": 1000,
            "has_address": True,
        }
        assert doc["fan"] == {"present": True, "rpm": 1100}
        assert doc["thermal"]["temperature_c"] == 44.0
        assert doc["throttling"]["raw_hex"] == "0x0"
        assert doc["throttling"]["undervoltage_now"] is False
        assert len(doc["audio_devices"]) == 1
        assert doc["audio_devices"][0]["usb_id"] == "0869:0389"
        assert doc["audio_devices"][0]["rates"] == [384000]
        assert doc["audio_devices"][0]["channels"] == [1]
        assert doc["clock"]["synchronized"] is True

        # Atomic 0644 file with zero full serial / IP / SSID / hostname.
        raw_text = out_path.read_text(encoding="utf-8")
        assert stat.S_IMODE(out_path.stat().st_mode) == 0o644
        assert "10000000abcd9876" not in raw_text
        assert "198.51.100.42" not in raw_text
        assert "Wired connection 1" not in raw_text

    def test_inventory_8gb_nvme_anonymous_hat(self, tmp_path: Path) -> None:
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.set_board(serial="1000000000004321", max_current_ma=3000, usb_max_current_enable=False)
        fx.set_memory(total_mib=8050, available_mib=6800)
        fx.add_block_device(
            "nvme0n1",
            model="NVMe-SSD-1T",
            size_bytes=1000 * 1000**3,
            is_boot=True,
            nvme_link_speed="5.0 GT/s PCIe",
        )
        env = fx.build_env()
        doc = collect_inventory(env)

        assert doc["board"]["serial_last4"] == "4321"
        assert doc["memory"]["total_mib"] == 8050
        assert doc["hat"]["identifiable"] is False
        assert doc["hat"]["status"] == "not identifiable"
        assert doc["hat"]["vendor"] is None
        assert doc["hat"]["product"] is None
        assert doc["boot_medium"]["kind"] == "nvme"
        assert doc["nvme_devices"] == [
            {
                "device": "nvme0n1",
                "model": "NVMe-SSD-1T",
                "size_bytes": 1000 * 1000**3,
                "link_speed": "5.0 GT/s PCIe",
            }
        ]

    def test_inventory_empty_unreadable_tree_never_raises(self, tmp_path: Path) -> None:
        from silvasonic_hardware.inventory import collect_inventory

        fx = BoardFixture(tmp_path / "missing")
        env = fx.build_env()
        doc = collect_inventory(env)

        assert doc["schema_version"] == 1
        assert doc["board"] == {"model": None, "serial_last4": None}
        assert doc["memory"] == {"total_mib": None}
        assert doc["bootloader"] == {"build_date": None}
        assert doc["power"] == {"max_current_ma": None, "usb_max_current_enable": None}
        assert doc["hat"]["status"] == "not identifiable"
        assert doc["boot_medium"]["kind"] is None
        assert doc["fan"] == {"present": None, "rpm": None}
        assert doc["thermal"] == {"temperature_c": None}
        assert doc["throttling"]["raw_hex"] is None
        assert doc["nvme_devices"] is None
        assert doc["network_interfaces"] is None
        assert doc["audio_devices"] is None
        assert doc["other_silvasonic_media"] is None

    def test_inventory_refuses_symlink_output(self, tmp_path: Path) -> None:
        from silvasonic_hardware.io_utils import write_json_atomic_0644

        target = tmp_path / "real.json"
        target.write_text("{}\n", encoding="utf-8")
        link = tmp_path / "status.json"
        link.symlink_to(target)
        with pytest.raises(OSError):
            write_json_atomic_0644(link, {"schema_version": 1})


class TestR2BenchChecks:
    """R2, D5, R6, R7: every active bench check with deterministic fixtures."""

    def test_bench_4gb_sd_with_fan_passes_and_writes_0644(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        env = fx.build_env()
        expected = HardwareExpected(
            ram_gib_min=4,
            fan=True,
            medium="sd",
            network=("ethernet",),
            power="supply",
            microphone_profile="ultramic_384_evo",
            microphones_expected=1,
        )
        out_path = fx.data_dir / "update" / "hardware-check.json"
        # Fake medium write speed > 10 MiB/s by advancing clock 0.05s per call? Clock is 0 -> fast!
        # Give realistic non-zero elapsed time by stepping monotonic slightly via wrapper.
        result = run_bench(env, expected, output_path=out_path)

        assert result["schema_version"] == 1
        assert result["overall"] == "ok", result["checks"]
        by_name = {c["name"]: c for c in result["checks"]}
        for name in (
            "bootloader",
            "memory",
            "fan",
            "medium",
            "thermal",
            "power",
            "network",
            "microphone",
            "duplicate_medium",
            "recording",
        ):
            assert by_name[name]["status"] == "ok", (name, by_name[name])

        assert out_path.is_file()
        assert stat.S_IMODE(out_path.stat().st_mode) == 0o644
        raw = out_path.read_text(encoding="utf-8")
        assert "10000000abcd9876" not in raw
        assert DEFAULT_TEST_USB_SERIAL not in raw
        assert "198.51.100.42" not in raw
        # No temp file left on /data
        assert not list((fx.data_dir / "update").glob(".hwcheck-*"))

    def test_bootloader_old_fails(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import check_bootloader
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_board(bootloader_date="2025-02-15")
        env = fx.build_env()
        res = check_bootloader(collect_inventory(env))
        assert res["status"] == "fail"
        assert "2025-02-15" in res["summary"]

    def test_memory_below_expected_fails_and_4gb_board_passes(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_memory
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_memory(total_mib=1950, available_mib=1500)
        env = fx.build_env()
        res = check_memory(env, collect_inventory(env), HardwareExpected(ram_gib_min=4))
        assert res["status"] == "fail"

        # 4 GB Pi 5 reports ~3800-4048 MiB to Linux -> must pass ram_gib_min=4
        fx.set_memory(total_mib=3850, available_mib=3000)
        res_ok = check_memory(env, collect_inventory(env), HardwareExpected(ram_gib_min=4))
        assert res_ok["status"] == "ok"

        # Memory test bounded by cgroup limit
        fx.set_memory(total_mib=8050, available_mib=7000, cgroup_high_mib=256, cgroup_max_mib=320)
        env_big = fx.build_env()
        env_big.mem_test_max_mib = 1024
        # Without allocating 128 MiB in test, inspect computed budget helper directly
        from silvasonic_hardware.bench import compute_memory_test_mib

        budget = compute_memory_test_mib(env_big, available_mib=7000)
        assert budget <= 256 - 128
        assert budget <= int(7000 * 0.40)

    def test_fan_missing_fails_and_not_expected_skips(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_fan

        fx = BoardFixture(tmp_path)
        fx.init_dirs()
        fx.set_thermal_only(temp_c=45.0)
        env = fx.build_env()

        res_fail = check_fan(env, HardwareExpected(fan=True))
        assert res_fail["status"] == "fail"
        assert "fan header" in (res_fail["remedy"] or "").lower()

        res_skip = check_fan(env, HardwareExpected(fan=False))
        assert res_skip["status"] == "skipped"
        assert res_skip["summary"]

    def test_fan_restores_state_on_normal_exception_and_sigterm(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, StopFlag, check_fan

        # 1. Normal completion
        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "norm")
        tz_policy = fx.sys_root / "class" / "thermal" / "thermal_zone0" / "policy"
        cur_state = fx.sys_root / "class" / "thermal" / "cooling_device0" / "cur_state"
        env = fx.build_env()
        res = check_fan(env, HardwareExpected(fan=True))
        assert res["status"] == "ok"
        assert cur_state.read_text(encoding="utf-8").strip() == "1"
        assert tz_policy.read_text(encoding="utf-8").strip() == "step_wise"

        # 2. Exception during sleep -> cur_state restored, thermal policy untouched
        fx2, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "exc")
        tz_policy2 = fx2.sys_root / "class" / "thermal" / "thermal_zone0" / "policy"
        cur_state2 = fx2.sys_root / "class" / "thermal" / "cooling_device0" / "cur_state"
        env2 = fx2.build_env()

        def _boom(_s: float) -> None:
            assert tz_policy2.read_text(encoding="utf-8").strip() == "step_wise"
            assert cur_state2.read_text(encoding="utf-8").strip() == "4"
            raise RuntimeError("injected fan sleep failure")

        env2.sleep = _boom
        with pytest.raises(RuntimeError, match="injected fan sleep failure"):
            check_fan(env2, HardwareExpected(fan=True))
        assert cur_state2.read_text(encoding="utf-8").strip() == "1"
        assert tz_policy2.read_text(encoding="utf-8").strip() == "step_wise"

        # 3. SIGTERM stop flag during loop -> restores cur_state without raising
        fx3, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "sig")
        tz_policy3 = fx3.sys_root / "class" / "thermal" / "thermal_zone0" / "policy"
        cur_state3 = fx3.sys_root / "class" / "thermal" / "cooling_device0" / "cur_state"
        env3 = fx3.build_env()
        stop = StopFlag()

        def _trigger_sig(_s: float) -> None:
            assert tz_policy3.read_text(encoding="utf-8").strip() == "step_wise"
            assert cur_state3.read_text(encoding="utf-8").strip() == "4"
            stop.handle_signal(signal.SIGTERM, None)

        env3.sleep = _trigger_sig
        res3 = check_fan(env3, HardwareExpected(fan=True), stop_flag=stop)
        assert stop.requested is True
        assert res3["status"] == "fail"
        assert cur_state3.read_text(encoding="utf-8").strip() == "1"
        assert tz_policy3.read_text(encoding="utf-8").strip() == "step_wise"

    def test_medium_skipped_below_2gib_slow_write_fails_and_wrong_kind_fails(
        self, tmp_path: Path
    ) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_medium
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.free_bytes = 1 * 1024**3  # 1 GiB < 2 GiB
        env = fx.build_env()
        inv = collect_inventory(env)
        res_skip = check_medium(env, inv, HardwareExpected(medium="any"))
        assert res_skip["status"] == "skipped"
        assert "2 GiB" in res_skip["summary"]

        # Wrong medium kind: booted SD, expected NVMe
        fx.free_bytes = 20 * 1024**3
        env2 = fx.build_env()
        res_wrong = check_medium(env2, inv, HardwareExpected(medium="nvme"))
        assert res_wrong["status"] == "fail"
        assert "nvme" in res_wrong["summary"].lower()

        # Slow write (< 10 MiB/s) simulated via deterministic clock stepping
        ticks = iter([0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0])
        env3 = fx.build_env()
        env3.monotonic = lambda: next(ticks, 10.0)
        res_slow = check_medium(env3, inv, HardwareExpected(medium="sd"))
        assert res_slow["status"] == "fail"
        assert "10 MiB/s" in res_slow["summary"]
        assert not list((fx.data_dir / "update").glob(".hwcheck-*"))

    def test_thermal_hot_and_new_throttled_flag_fail(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import check_thermal

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "hot")
        temp_file = fx.sys_root / "class" / "thermal" / "thermal_zone0" / "temp"

        def _heat_up(dur: float, _stop: Any) -> None:
            temp_file.write_text("82500\n", encoding="utf-8")
            fx.clock.sleep(dur)

        env = fx.build_env(load_runner=_heat_up)
        res = check_thermal(env)
        assert res["status"] == "fail"
        assert "82.5" in res["summary"]

        fx2, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "thr")
        thr_file = fx2.set_throttled(0)

        def _throttle(dur: float, _stop: Any) -> None:
            thr_file.write_text("50005\n", encoding="utf-8")
            fx2.clock.sleep(dur)

        env2 = fx2.build_env(load_runner=_throttle)
        res2 = check_thermal(env2)
        assert res2["status"] == "fail"
        assert "0x50005" in res2["summary"]

    def test_power_undervoltage_fails_and_supply_vs_poe(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_power
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.set_board(max_current_ma=3000, usb_max_current_enable=False)
        env = fx.build_env()
        inv = collect_inventory(env)

        res_supply = check_power(inv, HardwareExpected(power="supply"))
        assert res_supply["status"] == "warn"
        assert "3000" in res_supply["summary"]

        res_poe = check_power(inv, HardwareExpected(power="poe"))
        assert res_poe["status"] == "ok"
        assert "3000" in res_poe["summary"]

        fx.set_throttled(0x10000)  # undervoltage occurred
        res_uv = check_power(collect_inventory(env), HardwareExpected(power="poe"))
        assert res_uv["status"] == "fail"

    def test_network_wifi_only_both_simultaneous_and_ethernet_speeds(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_network

        # 1. Wi-Fi only
        fx = BoardFixture(tmp_path / "wifi-only")
        fx.init_dirs()
        fx.add_net_iface("wlan0", kind="wifi", carrier=True, speed_mbps=None)
        fx.cmd_responses[("nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status")] = (
            subprocess.CompletedProcess([], 0, "wlan0:wifi:connected\n", "")
        )
        res_wifi = check_network(fx.build_env(), HardwareExpected(network=("wifi",)))
        assert res_wifi["status"] == "ok"

        # 2. Both ethernet + wifi expected, only ethernet connected -> fails after 90s timeout
        fx2 = BoardFixture(tmp_path / "both-missing-wifi")
        fx2.init_dirs()
        fx2.add_net_iface("eth0", kind="ethernet", carrier=True, speed_mbps=1000)
        fx2.add_net_iface("wlan0", kind="wifi", carrier=False, operstate="down", speed_mbps=None)
        fx2.cmd_responses[("nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status")] = (
            subprocess.CompletedProcess(
                [], 0, "eth0:ethernet:connected\nwlan0:wifi:disconnected\n", ""
            )
        )
        res_both = check_network(fx2.build_env(), HardwareExpected(network=("ethernet", "wifi")))
        assert res_both["status"] == "fail"
        assert "wifi" in res_both["summary"].lower()

        # 3. Ethernet 100 Mbit/s -> warn; 10 Mbit/s -> fail
        fx3 = BoardFixture(tmp_path / "eth-speeds")
        fx3.init_dirs()
        fx3.add_net_iface("eth0", kind="ethernet", carrier=True, speed_mbps=100)
        fx3.cmd_responses[("nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status")] = (
            subprocess.CompletedProcess([], 0, "eth0:ethernet:connected\n", "")
        )
        res_100 = check_network(fx3.build_env(), HardwareExpected(network=("ethernet",)))
        assert res_100["status"] == "warn"
        assert "100" in res_100["summary"]

        (fx3.sys_root / "class" / "net" / "eth0" / "speed").write_text("10\n", encoding="utf-8")
        res_10 = check_network(fx3.build_env(), HardwareExpected(network=("ethernet",)))
        assert res_10["status"] == "fail"
        assert "10" in res_10["summary"]

    def test_microphone_count_profile_and_signal_judgement(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, check_microphone
        from silvasonic_hardware.inventory import collect_inventory

        # 1. No microphone when 1 expected -> fail
        fx_none = BoardFixture(tmp_path / "no-mic")
        fx_none.init_dirs()
        env_none = fx_none.build_env()
        res_none = check_microphone(
            env_none,
            collect_inventory(env_none),
            HardwareExpected(microphones_expected=1, microphone_profile="generic_usb"),
        )
        assert res_none["status"] == "fail"

        # 2. Wrong microphone for expected profile -> fail; generic_usb -> ok
        fx_wrong, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "wrong-mic")
        env_wrong = fx_wrong.build_env()
        inv_wrong = collect_inventory(env_wrong)
        res_wrong = check_microphone(
            env_wrong,
            inv_wrong,
            HardwareExpected(microphones_expected=1, microphone_profile="rode_nt_usb"),
        )
        assert res_wrong["status"] == "fail"
        assert "rode_nt_usb" in res_wrong["summary"]

        res_any = check_microphone(
            env_wrong,
            inv_wrong,
            HardwareExpected(microphones_expected=1, microphone_profile="generic_usb"),
        )
        assert res_any["status"] == "ok"

        # 3. Identical samples (constant / dead ADC) -> fail
        fx_flat, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "flat-mic")
        for f in (fx_flat.recorder_data_dir).rglob("*.flac"):
            f.unlink()
        fx_flat.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="constant")
        env_flat = fx_flat.build_env()
        res_flat = check_microphone(
            env_flat,
            collect_inventory(env_flat),
            HardwareExpected(microphones_expected=1, microphone_profile="ultramic_384_evo"),
        )
        assert res_flat["status"] == "fail"
        assert "identical" in res_flat["summary"].lower()

        # 4. Clipped signal -> warn (never fail)
        fx_clip, _ = _make_pi5_4gb_sd_with_fan(tmp_path / "clip-mic")
        for f in (fx_clip.recorder_data_dir).rglob("*.flac"):
            f.unlink()
        fx_clip.write_segment(DEFAULT_TEST_INSTANCE_ID, kind="clipped")
        env_clip = fx_clip.build_env()
        res_clip = check_microphone(
            env_clip,
            collect_inventory(env_clip),
            HardwareExpected(microphones_expected=1, microphone_profile="ultramic_384_evo"),
        )
        assert res_clip["status"] == "warn"
        assert "clipped" in res_clip["summary"].lower()

    def test_duplicate_medium_fails_naming_both(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import check_duplicate_medium
        from silvasonic_hardware.inventory import collect_inventory

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        fx.add_block_device(
            "nvme0n1",
            model="Second-NVMe",
            size_bytes=512 * 1000**3,
            is_boot=False,
            nvme_link_speed="5.0 GT/s PCIe",
        )
        env = fx.build_env()
        inv = collect_inventory(env)
        assert len(inv["other_silvasonic_media"]) == 1
        assert inv["other_silvasonic_media"][0]["device"] == "nvme0n1"

        res = check_duplicate_medium(env, inv)
        assert res["status"] == "fail"
        assert "mmcblk0" in res["summary"]
        assert "nvme0n1" in res["summary"]

    def test_lost_segment_during_bench_is_fail(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)

        def _drop_frame_during_load(dur: float, _stop: Any) -> None:
            fx.clock.sleep(dur)
            fx.set_recorder_status(
                DEFAULT_TEST_INSTANCE_ID, segments_promoted=3, frames_dropped=128
            )

        env = fx.build_env(load_runner=_drop_frame_during_load)
        res = run_bench(
            env,
            HardwareExpected(
                ram_gib_min=4,
                fan=True,
                medium="sd",
                network=("ethernet",),
                power="supply",
                microphone_profile="ultramic_384_evo",
                microphones_expected=1,
            ),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        assert res["overall"] == "fail"
        by_name = {c["name"]: c for c in res["checks"]}
        assert by_name["recording"]["status"] == "fail"

    def test_standalone_bench_touches_neither_mark_nor_slot_state(self, tmp_path: Path) -> None:
        from silvasonic_hardware.bench import HardwareExpected, run_bench

        fx, _ = _make_pi5_4gb_sd_with_fan(tmp_path)
        mark_path = fx.data_dir / "update" / "provisioned.json"
        state_path = fx.data_dir / "update" / "state.json"
        mark_before = '{"schema_version": 1, "microphones_expected": 1, "state": "pending"}\n'
        state_before = '{"schema_version": 1, "confirmed_slot": "b"}\n'
        mark_path.write_text(mark_before, encoding="utf-8")
        state_path.write_text(state_before, encoding="utf-8")

        run_bench(
            fx.build_env(),
            HardwareExpected(),
            output_path=fx.data_dir / "update" / "hardware-check.json",
        )
        assert mark_path.read_text(encoding="utf-8") == mark_before
        assert state_path.read_text(encoding="utf-8") == state_before


class TestR8ToolsAndUnit:
    """R8 & D6: every external tool is in deploy/image/packages.txt; inventory unit is safe."""

    def test_all_probed_tools_are_in_packages_txt(self) -> None:
        import ast

        from silvasonic_hardware.io_utils import EXTERNAL_TOOL_PACKAGES

        pkgs_text = (_REPO_ROOT / "deploy" / "image" / "packages.txt").read_text(encoding="utf-8")
        pkgs = {
            line.split("#", 1)[0].strip()
            for line in pkgs_text.splitlines()
            if line.split("#", 1)[0].strip()
        }
        lock_doc = json.loads(
            (_REPO_ROOT / "deploy" / "image" / "packages.lock").read_text(encoding="utf-8")
        )
        arm64_lock_pkgs = {
            entry["name"]
            for entry in lock_doc.get("architectures", {}).get("arm64", {}).get("packages", [])
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        }
        for tool, deb_pkg in EXTERNAL_TOOL_PACKAGES.items():
            assert deb_pkg in pkgs or deb_pkg in arm64_lock_pkgs, (
                f"tool {tool!r} requires package {deb_pkg!r} not in packages.txt or arm64 lock"
            )

        # AST-scan every literal command invocation across silvasonic_hardware/*.py so an
        # unlisted external binary cannot slip past EXTERNAL_TOOL_PACKAGES (L5).
        discovered: set[str] = set()
        for py_path in sorted((_LIBEXEC / "silvasonic_hardware").glob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    fn_name = (
                        fn.attr
                        if isinstance(fn, ast.Attribute)
                        else (fn.id if isinstance(fn, ast.Name) else "")
                    )
                    if fn_name in ("cmd_runner", "run", "Popen") and node.args:
                        arg0 = node.args[0]
                        if (
                            isinstance(arg0, ast.List)
                            and arg0.elts
                            and isinstance(arg0.elts[0], ast.Constant)
                            and isinstance(arg0.elts[0].value, str)
                        ):
                            discovered.add(arg0.elts[0].value)
                    elif fn_name == "which" and node.args:
                        arg0 = node.args[0]
                        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                            discovered.add(arg0.value)
        assert discovered, "AST scan found no external command invocations"
        unlisted = discovered - set(EXTERNAL_TOOL_PACKAGES.keys())
        assert not unlisted, f"unlisted external tools invoked in silvasonic_hardware: {unlisted}"

    def test_inventory_unit_never_blocks_recorder_or_reboots(self) -> None:
        unit_path = (
            _SLOT_ROOT / "etc" / "systemd" / "system" / "silvasonic-hardware-inventory.service"
        )
        assert unit_path.is_file()
        text = unit_path.read_text(encoding="utf-8")
        active_lines = "\n".join(
            ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")
        )
        assert "FailureAction" not in active_lines
        assert "silvasonic-recorder@" not in active_lines
        assert "silvasonic-capture.slice" not in active_lines
        assert "RequiresMountsFor" not in active_lines
        assert "/usr/local/sbin/silvasonic-hardware inventory" in active_lines

        wants_link = (
            _SLOT_ROOT
            / "etc"
            / "systemd"
            / "system"
            / "multi-user.target.wants"
            / "silvasonic-hardware-inventory.service"
        )
        assert wants_link.is_symlink()
        assert os.readlink(wants_link) == "../silvasonic-hardware-inventory.service"

    def test_silvasonic_hardware_is_stdlib_only_and_python311_compatible(self) -> None:
        import ast

        stdlib = sys.stdlib_module_names
        hw_bin = _SLOT_ROOT / "usr" / "local" / "sbin" / "silvasonic-hardware"
        py_files = [hw_bin, *sorted((_LIBEXEC / "silvasonic_hardware").glob("*.py"))]
        assert len(py_files) >= 6
        for path in py_files:
            tree = ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path),
                feature_version=(3, 11),
            )
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        assert top in stdlib or top == "silvasonic_hardware", (
                            f"{path}: non-stdlib import {alias.name!r}"
                        )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    assert top in stdlib or top == "silvasonic_hardware", (
                        f"{path}: non-stdlib import from {node.module!r}"
                    )
