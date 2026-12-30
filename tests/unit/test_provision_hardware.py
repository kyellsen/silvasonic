"""Unit tests for ``[defaults.hardware]`` / ``[stations.hardware]`` and mark staging (hw1 R4)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROVISION_DIR = _REPO_ROOT / "deploy" / "provision"
_SLOT_LIBEXEC = _REPO_ROOT / "deploy" / "slot" / "usr" / "local" / "libexec"
for _p in (str(_PROVISION_DIR), str(_SLOT_LIBEXEC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _provision import batch, disks, writer  # noqa: E402
from silvasonic_hardware.bench import HardwareExpected  # noqa: E402
from silvasonic_slot.provisioned import read_provisioned_mark  # noqa: E402

pytestmark = pytest.mark.unit


def _write_batch(tmp_path: Path, body: str) -> Path:
    bundle = tmp_path / "dummy.slot.tar"
    bundle.write_bytes(b"tar")
    p = tmp_path / "batch.toml"
    p.write_text(body.replace("__BUNDLE__", str(bundle)), encoding="utf-8")
    return p


class TestBatchHardwareValidation:
    """R4: [defaults.hardware] and [stations.hardware] parsing, defaults, and line errors."""

    def test_defaults_without_and_with_wifi(self, tmp_path: Path) -> None:
        bp = _write_batch(
            tmp_path,
            """
[batch]
id = "hw-defaults"
bundle = "__BUNDLE__"

[defaults]
gateway_login = "bench-gw"

[[stations]]
name = "Eth Only"

[[stations]]
name = "Eth Plus Wifi"
wifi = "bench-wifi"
wifi_country = "DE"
microphone_profile = "ultramic_384_evo"
microphones_expected = 2
""",
        )
        spec, issues = batch.parse_and_validate_batch(bp)
        assert issues == []
        assert spec is not None
        s0, s1 = spec.stations

        assert s0.hardware.ram_gib_min == 4
        assert s0.hardware.fan is True
        assert s0.hardware.medium == "any"
        assert s0.hardware.network == ("ethernet",)
        assert s0.hardware.power == "supply"

        assert s1.hardware.ram_gib_min == 4
        assert s1.hardware.fan is True
        assert s1.hardware.medium == "any"
        assert s1.hardware.network == ("ethernet", "wifi")
        assert s1.hardware.power == "supply"
        assert s1.microphone_profile == "ultramic_384_evo"
        assert s1.microphones_expected == 2

    def test_defaults_hardware_and_per_station_override(self, tmp_path: Path) -> None:
        bp = _write_batch(
            tmp_path,
            """
[batch]
id = "hw-overrides"
bundle = "__BUNDLE__"

[defaults]
gateway_login = "bench-gw"
wifi = "bench-wifi"
wifi_country = "DE"

[defaults.hardware]
ram_gib_min = 8
medium = "nvme"
power = "poe"

[[stations]]
name = "Inherited"

[[stations]]
name = "Custom"
[stations.hardware]
fan = false
medium = "sd"
network = ["wifi"]
power = "supply"
ram_gib_min = 4
""",
        )
        spec, issues = batch.parse_and_validate_batch(bp)
        assert issues == []
        assert spec is not None
        s0, s1 = spec.stations

        # Inherited defaults (network still auto-adds wifi because network was not explicitly set)
        assert s0.hardware.ram_gib_min == 8
        assert s0.hardware.fan is True
        assert s0.hardware.medium == "nvme"
        assert s0.hardware.network == ("ethernet", "wifi")
        assert s0.hardware.power == "poe"

        # Per-station overrides win
        assert s1.hardware.ram_gib_min == 4
        assert s1.hardware.fan is False
        assert s1.hardware.medium == "sd"
        assert s1.hardware.network == ("wifi",)
        assert s1.hardware.power == "supply"

    def test_unknown_keys_and_wrong_values_refused_with_exact_lines(self, tmp_path: Path) -> None:
        bp = _write_batch(
            tmp_path,
            """[batch]
id = "hw-errors"
bundle = "__BUNDLE__"

[defaults]
gateway_login = "bench-gw"

[defaults.hardware]
ram_gib_min = 0
fan = "yes"
medium = "usb"
network = ["bluetooth"]
power = "battery"
mystery_key = 42

[[stations]]
name = "Bad Station"
[stations.hardware]
ram_gib_min = true
network = ["ethernet", "ethernet"]
extra_station_key = "nope"
""",
        )
        spec, issues = batch.parse_and_validate_batch(bp)
        assert spec is None
        by_field = {i.field: i for i in issues}

        assert by_field["defaults.hardware.ram_gib_min"].line == 9
        assert by_field["defaults.hardware.fan"].line == 10
        assert by_field["defaults.hardware.medium"].line == 11
        assert by_field["defaults.hardware.network"].line == 12
        assert by_field["defaults.hardware.power"].line == 13
        assert by_field["defaults.hardware.mystery_key"].line == 14
        assert by_field["defaults.hardware.mystery_key"].code == "unknown_key"

        assert by_field["stations[0].hardware.ram_gib_min"].line == 19
        assert by_field["stations[0].hardware.network"].line == 20
        assert by_field["stations[0].hardware.extra_station_key"].line == 21
        assert by_field["stations[0].hardware.extra_station_key"].code == "unknown_key"

    def test_l7_wifi_in_hardware_network_without_wifi_profile_is_refused(
        self, tmp_path: Path
    ) -> None:
        """L7: expecting 'wifi' in hardware.network without configuring wifi is refused."""
        bp = _write_batch(
            tmp_path,
            """[batch]
id = "hw-wifi-missing"
bundle = "__BUNDLE__"

[defaults]
gateway_login = "bench-gw"

[[stations]]
name = "Wifi Expected No Creds"
[stations.hardware]
network = ["wifi"]
""",
        )
        spec, issues = batch.parse_and_validate_batch(bp)
        assert spec is None
        assert any(i.field == "stations[0].hardware.network" and i.line == 11 for i in issues), (
            issues
        )


class TestStagingAndConfirmationSummary:
    """R4 & D4: staged provisioned.json carries hardware_expected; prompt names them."""

    def test_confirmation_prompt_names_hardware_expectations(self, tmp_path: Path) -> None:
        bp = _write_batch(
            tmp_path,
            """
[batch]
id = "hw-prompt"
bundle = "__BUNDLE__"

[defaults]
gateway_login = "bench-gw"
wifi = "bench-wifi"
wifi_country = "DE"
microphone_profile = "ultramic_384_evo"
microphones_expected = 2

[defaults.hardware]
ram_gib_min = 8
fan = false
medium = "nvme"
network = ["ethernet", "wifi"]
power = "poe"

[[stations]]
name = "North Ridge"
""",
        )
        spec, issues = batch.parse_and_validate_batch(bp)
        assert issues == [] and spec is not None
        disk = disks.DiskInfo(
            name="sdb",
            path="/dev/sdb",
            real_path="/dev/sdb",
            size_bytes=256 * 1000**3,
            tran="usb",
            removable=True,
            disk_type="disk",
            model="USB-SSD",
            serial="SER123",
        )
        prompt = writer._build_confirmation_prompt(
            disk,
            spec.stations[0],
            station_id="01960000-0000-7000-8000-000000123456",
            batch_spec=spec,
            bundle_release="0.14.0+11111111",
            figures=None,
            needs_serial_override=False,
            needs_size_model_override=False,
            needs_wipe_serial=False,
        )
        assert "Hardware:" in prompt
        assert "RAM>=8 GiB" in prompt
        assert "fan=no" in prompt
        assert "medium=nvme" in prompt
        assert "ethernet+wifi" in prompt
        assert "power=poe" in prompt
        assert "2x ultramic_384_evo" in prompt

    def test_staged_mark_roundtrips_to_hardware_expected(self, tmp_path: Path) -> None:
        from _provision.staging import build_hardware_expected_dict

        bp = _write_batch(
            tmp_path,
            """
[batch]
id = "hw-stage"
bundle = "__BUNDLE__"

[defaults]
gateway_login = "bench-gw"
microphone_profile = "rode_nt_usb"
microphones_expected = 1
wifi = "bench-wifi"
wifi_country = "DE"

[defaults.hardware]
ram_gib_min = 8
fan = true
medium = "nvme"
power = "poe"

[[stations]]
name = "Meadow One"
""",
        )
        spec, issues = batch.parse_and_validate_batch(bp)
        assert issues == [] and spec is not None
        st = spec.stations[0]
        hw_dict = build_hardware_expected_dict(st)
        mark_path = tmp_path / "provisioned.json"
        mark_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "microphones_expected": st.microphones_expected,
                    "state": "pending",
                    "hardware_expected": hw_dict,
                }
            ),
            encoding="utf-8",
        )
        parsed_mark = read_provisioned_mark(mark_path)
        assert parsed_mark is not None
        assert parsed_mark.hardware_expected == hw_dict

        bench_exp = HardwareExpected.from_provisioned_doc(parsed_mark.to_dict())
        assert bench_exp.ram_gib_min == 8
        assert bench_exp.fan is True
        assert bench_exp.medium == "nvme"
        assert bench_exp.network == ("ethernet", "wifi")
        assert bench_exp.power == "poe"
        assert bench_exp.microphone_profile == "rode_nt_usb"
        assert bench_exp.microphones_expected == 1

    def test_m3_stage_station_writes_hardware_expected_into_provisioned_mark(
        self, tmp_path: Path
    ) -> None:
        """M3: real stage_station writes hardware_expected into staged provisioned.json."""
        from _provision import secrets as prov_secrets
        from _provision import staging

        from tests.unit.test_provision_staging import TEST_BCRYPT_HASH, _build_prepared

        built, prepared = _build_prepared(tmp_path)
        bp = tmp_path / "batch_stage.toml"
        bp.write_text(
            f"""
[batch]
id = "hw-stage-real"
bundle = "{built.bundle_path}"
bundle_sha256 = "{built.bundle_sha256}"

[defaults]
gateway_login = "bench-gw"
wifi = "bench-wifi"
wifi_country = "DE"
microphone_profile = "ultramic_384_evo"
microphones_expected = 2

[defaults.hardware]
ram_gib_min = 8
fan = false
medium = "nvme"
power = "poe"

[[stations]]
name = "Stage Real One"
""",
            encoding="utf-8",
        )
        spec, issues = batch.parse_and_validate_batch(
            bp, known_profiles={"generic_usb", "ultramic_384_evo"}, max_microphones=5
        )
        assert issues == [] and spec is not None
        gw_secret = prov_secrets.GatewayLoginSecret(
            user="stationadmin", password_hash=TEST_BCRYPT_HASH
        )
        wifi_secret = prov_secrets.WifiSecret(ssid="BenchNet", psk="TestWifiPassphrase123")

        with staging.stage_station(
            spec,
            spec.stations[0],
            prepared=prepared,
            gateway_login=gw_secret,
            wifi=wifi_secret,
        ) as staged:
            mark_path = staged.data_dir / "update" / "provisioned.json"
            parsed = read_provisioned_mark(mark_path)
            assert parsed is not None
            assert parsed.hardware_expected == {
                "ram_gib_min": 8,
                "fan": False,
                "medium": "nvme",
                "network": ["ethernet", "wifi"],
                "power": "poe",
                "microphone_profile": "ultramic_384_evo",
            }
            exp = HardwareExpected.from_provisioned_doc(parsed.to_dict())
            assert exp.ram_gib_min == 8
            assert exp.fan is False
            assert exp.medium == "nvme"
            assert exp.network == ("ethernet", "wifi")
            assert exp.power == "poe"
            assert exp.microphone_profile == "ultramic_384_evo"
            assert exp.microphones_expected == 2
