"""Unit tests for pure D-Bus NetworkManager translation and marshalling helpers.

Full D-Bus round-trip behaviour (profile lifecycle, scan, checkpoints, and
activation against NetworkManager 1.52) is verified through the live helper
process on a private ``dbus-daemon`` in
``tests/integration/test_helper_blackbox.py``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from silvasonic.network_helper.backend import (
    BackendInternalError,
    NetworkManagerUnavailableError,
)
from silvasonic.network_helper.dbus_backend import (
    NM_802_11_AP_FLAGS_PRIVACY,
    NM_802_11_AP_SEC_KEY_MGMT_802_1X,
    NM_802_11_AP_SEC_KEY_MGMT_PSK,
    NM_802_11_AP_SEC_KEY_MGMT_SAE,
    NM_DEVICE_STATE_REASON_NO_SECRETS,
    FileCountryStore,
    SystemDBusClient,
    build_replacement_wifi_profile_settings,
    build_wifi_profile_settings,
    classify_ap_security,
    decode_ssid,
    frequency_to_band,
    is_device_metered,
    is_valid_ipv4_gateway,
    is_wifi_client_profile,
    map_failure_reason,
    marshal_nm_settings,
    normalize_country,
    profile_has_password,
    unwrap_dbus_value,
)


@dataclass(frozen=True)
class _FakeVariant:
    """Minimal stand-in for ``dbus_fast.Variant`` used to unit-test pure helpers."""

    signature: str
    value: Any


@pytest.mark.unit
class TestPureHelpers:
    """Pure NetworkManager value translators and Variant marshalling helpers."""

    def test_decode_ssid_handles_utf8_and_invalid_bytes(self) -> None:
        assert decode_ssid(b"forest-station") == "forest-station"
        assert decode_ssid([65, 66, 67]) == "ABC"
        assert decode_ssid(b"bad-\xff-ssid") == "bad-\ufffd-ssid"
        assert decode_ssid("already-str") == "already-str"

    def test_frequency_to_band(self) -> None:
        assert frequency_to_band(2437) == "2.4ghz"
        assert frequency_to_band(5180) == "5ghz"
        assert frequency_to_band(6115) == "6ghz"

    def test_classify_ap_security(self) -> None:
        assert classify_ap_security(0, 0, 0) == "open"
        assert classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, 0, 0) == "other"
        assert (
            classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, NM_802_11_AP_SEC_KEY_MGMT_PSK, 0)
            == "personal"
        )
        assert (
            classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, 0, NM_802_11_AP_SEC_KEY_MGMT_SAE)
            == "personal"
        )
        assert (
            classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, 0, NM_802_11_AP_SEC_KEY_MGMT_802_1X)
            == "enterprise"
        )

    def test_normalize_country(self) -> None:
        assert normalize_country(None) is None
        assert normalize_country("") is None
        assert normalize_country("00") is None
        assert normalize_country("de\n") == "DE"
        assert normalize_country("invalid") is None

    def test_is_valid_ipv4_gateway(self) -> None:
        assert is_valid_ipv4_gateway("192.0.2.1") is True
        assert is_valid_ipv4_gateway("198.51.100.1") is True
        assert is_valid_ipv4_gateway("") is False
        assert is_valid_ipv4_gateway("   ") is False
        assert is_valid_ipv4_gateway("0.0.0.0") is False
        assert is_valid_ipv4_gateway("not-an-ip") is False
        assert is_valid_ipv4_gateway(None) is False

    def test_is_device_metered(self) -> None:
        assert is_device_metered(0) is False
        assert is_device_metered(1) is True
        assert is_device_metered(2) is False
        assert is_device_metered(3) is True
        assert is_device_metered(4) is False
        assert is_device_metered(True) is False
        assert is_device_metered("1") is False

    def test_wifi_client_profile_filtering(self) -> None:
        assert is_wifi_client_profile(
            {
                "connection": {"type": "802-11-wireless"},
                "802-11-wireless": {"mode": "infrastructure"},
            }
        )
        assert is_wifi_client_profile(
            {"connection": {"type": "802-11-wireless"}, "802-11-wireless": {}}
        )
        assert is_wifi_client_profile(
            {
                "connection": {"type": _FakeVariant("s", "802-11-wireless")},
                "802-11-wireless": {"mode": _FakeVariant("s", "infrastructure")},
            }
        )
        assert not is_wifi_client_profile(
            {"connection": {"type": "802-11-wireless"}, "802-11-wireless": {"mode": "ap"}}
        )
        assert not is_wifi_client_profile({"connection": {"type": "802-3-ethernet"}})
        assert not is_wifi_client_profile({"connection": {"type": "vpn"}})

    def test_build_wifi_profile_settings_uses_system_owned_psk_flags_zero(self) -> None:
        secured = build_wifi_profile_settings(
            ssid="forest-net",
            password=SecretStr("secret-passphrase"),
            hidden=True,
            priority=15,
            profile_uuid="11111111-1111-4111-8111-111111111111",
        )
        assert secured["connection"]["autoconnect-priority"] == 15
        assert secured["802-11-wireless"]["ssid"] == b"forest-net"
        assert secured["802-11-wireless"]["mode"] == "infrastructure"
        assert secured["802-11-wireless"]["hidden"] is True
        assert secured["802-11-wireless-security"] == {
            "key-mgmt": "wpa-psk",
            "psk": "secret-passphrase",
            "psk-flags": 0,
        }
        assert profile_has_password(secured) is True

        open_net = build_wifi_profile_settings(
            ssid="guest",
            password=None,
            hidden=False,
            priority=0,
        )
        assert "802-11-wireless-security" not in open_net
        assert profile_has_password(open_net) is False

    def test_build_replacement_wifi_profile_settings_preserves_variants_and_strips_metadata(
        self,
    ) -> None:
        source = {
            "connection": {
                "id": _FakeVariant("s", "forest-net"),
                "uuid": _FakeVariant("s", "old-uuid"),
                "type": _FakeVariant("s", "802-11-wireless"),
                "autoconnect": _FakeVariant("b", False),
                "autoconnect-priority": _FakeVariant("i", 10),
                "timestamp": _FakeVariant("t", 1_700_000_000),
                "interface-name": _FakeVariant("s", "wlan0"),
                "permissions": _FakeVariant("as", ["user:operator:"]),
            },
            "802-11-wireless": {
                "ssid": _FakeVariant("ay", b"forest-net"),
                "mode": _FakeVariant("s", "infrastructure"),
                "hidden": _FakeVariant("b", True),
                "seen-bssids": _FakeVariant("as", ["02:00:00:00:00:01"]),
            },
            "802-1x": {
                "eap": _FakeVariant("as", ["peap"]),
                "identity": _FakeVariant("s", "station-user"),
            },
            "ipv4": {
                "method": _FakeVariant("s", "manual"),
                "gateway": _FakeVariant("s", "192.0.2.1"),
                "dns": _FakeVariant("au", [0x350200C0]),
            },
            "user": {"data": _FakeVariant("a{ss}", {"k": "v"})},
        }
        replaced = build_replacement_wifi_profile_settings(
            source,
            profile_uuid="new-uuid",
            password=SecretStr("new-secret-123"),
            hidden=None,
            priority=None,
        )
        marshalled = marshal_nm_settings(replaced, _FakeVariant)
        assert marshalled["connection"]["uuid"] == _FakeVariant("s", "new-uuid")
        assert "timestamp" not in marshalled["connection"]
        assert "seen-bssids" not in marshalled["802-11-wireless"]
        assert "802-1x" not in marshalled
        assert marshalled["connection"]["autoconnect"] == _FakeVariant("b", False)
        assert marshalled["connection"]["interface-name"] == _FakeVariant("s", "wlan0")
        assert marshalled["ipv4"]["dns"] == _FakeVariant("au", [0x350200C0])
        assert marshalled["user"]["data"] == _FakeVariant("a{ss}", {"k": "v"})
        assert marshalled["802-11-wireless-security"] == {
            "key-mgmt": _FakeVariant("s", "wpa-psk"),
            "psk": _FakeVariant("s", "new-secret-123"),
            "psk-flags": _FakeVariant("u", 0),
        }
        # Source dict must not be mutated
        assert "timestamp" in source["connection"]
        assert "802-1x" in source

        opened = build_replacement_wifi_profile_settings(
            source,
            profile_uuid="open-uuid",
            password=None,
            hidden=False,
            priority=5,
        )
        assert "802-11-wireless-security" not in opened
        assert "802-1x" not in opened
        assert opened["connection"]["autoconnect-priority"] == 5
        assert opened["802-11-wireless"]["hidden"] is False

    def test_unwrap_dbus_value_unwraps_nested_variants(self) -> None:
        nested = _FakeVariant(
            "aa{sv}",
            [
                {
                    "address": _FakeVariant("s", "192.0.2.40"),
                    "prefix": _FakeVariant("u", 24),
                }
            ],
        )
        assert unwrap_dbus_value(nested) == [{"address": "192.0.2.40", "prefix": 24}]

    def test_marshal_nm_settings_uses_exact_nm_1_52_signatures_and_preserves_variants(
        self,
    ) -> None:
        raw = build_wifi_profile_settings(
            ssid="forest-net",
            password=SecretStr("secret-passphrase"),
            hidden=False,
            priority=-5,
            profile_uuid="11111111-1111-4111-8111-111111111111",
        )
        raw["connection"]["timestamp"] = _FakeVariant("t", 1_700_000_000)
        marshalled = marshal_nm_settings(raw, _FakeVariant)

        assert marshalled["connection"]["autoconnect-priority"] == _FakeVariant("i", -5)
        assert marshalled["connection"]["autoconnect"] == _FakeVariant("b", True)
        assert marshalled["connection"]["timestamp"] == _FakeVariant("t", 1_700_000_000)
        assert marshalled["802-11-wireless"]["ssid"] == _FakeVariant("ay", b"forest-net")
        assert marshalled["802-11-wireless-security"]["psk-flags"] == _FakeVariant("u", 0)
        assert marshalled["802-11-wireless-security"]["key-mgmt"] == _FakeVariant("s", "wpa-psk")

    def test_map_failure_reason(self) -> None:
        assert map_failure_reason(NM_DEVICE_STATE_REASON_NO_SECRETS) == "wrong_password"
        assert map_failure_reason(8) == "wrong_password"
        assert map_failure_reason(53) == "not_in_reach"
        for code in (5, 15, 16, 17):
            assert map_failure_reason(code) == "no_address", (
                f"NM reason {code} must map to no_address"
            )
        assert map_failure_reason(999) == "timeout"

    async def test_file_country_store(self, tmp_path: Path) -> None:
        store = FileCountryStore(tmp_path / "wifi-country")
        assert await store.get_country() is None
        await store.set_country("de")
        assert await store.get_country() == "DE"
        with pytest.raises(BackendInternalError):
            await store.set_country("00")


@pytest.mark.unit
class TestSystemDBusClientFallback:
    """Fallback behaviour when ``dbus_fast`` cannot be imported."""

    async def test_system_dbus_client_raises_unavailable_without_dbus_fast(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The library is a declared dependency: without this the test would ask the live bus.
        monkeypatch.setitem(sys.modules, "dbus_fast.aio", None)
        client = SystemDBusClient()
        with pytest.raises(NetworkManagerUnavailableError):
            await client.get_all_properties("org.freedesktop.NetworkManager", "/", "iface")
