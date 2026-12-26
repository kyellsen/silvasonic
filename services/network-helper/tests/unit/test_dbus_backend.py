"""Unit tests for the D-Bus NetworkManager backend and translation helpers."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from silvasonic.network_helper.backend import (
    BackendInternalError,
    NetworkManagerUnavailableError,
    ProfileNotFoundError,
)
from silvasonic.network_helper.dbus_backend import (
    NM_802_11_AP_FLAGS_PRIVACY,
    NM_802_11_AP_SEC_KEY_MGMT_802_1X,
    NM_802_11_AP_SEC_KEY_MGMT_PSK,
    NM_802_11_AP_SEC_KEY_MGMT_SAE,
    NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS,
    NM_DEVICE_STATE_ACTIVATED,
    NM_DEVICE_STATE_FAILED,
    NM_DEVICE_STATE_REASON_NO_SECRETS,
    NM_DEVICE_TYPE_ETHERNET,
    NM_DEVICE_TYPE_WIFI,
    DBusNetworkManagerBackend,
    FileCountryStore,
    SystemDBusClient,
    build_wifi_profile_settings,
    classify_ap_security,
    decode_ssid,
    frequency_to_band,
    is_wifi_client_profile,
    map_failure_reason,
    normalize_country,
    profile_has_password,
)


@pytest.mark.unit
class TestPureHelpers:
    """Pure NetworkManager value translators."""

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

    def test_map_failure_reason(self) -> None:
        assert map_failure_reason(NM_DEVICE_STATE_REASON_NO_SECRETS) == "wrong_password"
        assert map_failure_reason(53) == "not_in_reach"
        assert map_failure_reason(16) == "no_address"
        assert map_failure_reason(999) == "timeout"

    async def test_file_country_store(self, tmp_path: Path) -> None:
        store = FileCountryStore(tmp_path / "wifi-country")
        assert await store.get_country() is None
        await store.set_country("de")
        assert await store.get_country() == "DE"
        with pytest.raises(BackendInternalError):
            await store.set_country("00")


class _FakeDBusClient:
    """Deterministic fake AsyncDBusClient for testing DBusNetworkManagerBackend."""

    def __init__(self) -> None:
        self.wireless_enabled = True
        self.device_state = NM_DEVICE_STATE_ACTIVATED
        self.device_state_reason = (NM_DEVICE_STATE_ACTIVATED, 0)
        self.active_wifi_uuid = "wifi-1"
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.connections: dict[str, dict[str, dict[str, Any]]] = {
            "/conn/eth0": {
                "connection": {"uuid": "eth-1", "type": "802-3-ethernet"},
            },
            "/conn/ap0": {
                "connection": {"uuid": "ap-1", "type": "802-11-wireless"},
                "802-11-wireless": {"ssid": b"Silvasonic-0001", "mode": "ap"},
            },
            "/conn/wifi1": {
                "connection": {
                    "uuid": "wifi-1",
                    "type": "802-11-wireless",
                    "autoconnect-priority": 10,
                    "timestamp": 200,
                },
                "802-11-wireless": {
                    "ssid": b"forest-net",
                    "mode": "infrastructure",
                    "hidden": False,
                },
                "802-11-wireless-security": {"key-mgmt": "wpa-psk"},
            },
        }

    async def call_method(
        self, bus_name: str, object_path: str, interface: str, method: str, *args: Any
    ) -> Any:
        self.calls.append((object_path, method, args))
        if method == "GetDevices":
            return ["/dev/eth0", "/dev/wlan0"]
        if method == "ListConnections":
            return list(self.connections.keys())
        if method == "GetSettings":
            return self.connections[object_path]
        if method == "AddConnection":
            settings = args[0]
            path = f"/conn/{settings['connection']['uuid']}"
            self.connections[path] = settings
            return path
        if method == "Update":
            self.connections[object_path] = args[0]
            return None
        if method == "Delete":
            del self.connections[object_path]
            return None
        if method == "RequestScan":
            return None
        if method == "GetAllAccessPoints":
            return ["/ap/1", "/ap/2", "/ap/hidden"]
        if method == "CheckpointCreate":
            return "/checkpoint/1"
        if method in ("CheckpointDestroy", "CheckpointRollback", "ActivateConnection"):
            return None
        raise AssertionError(f"Unexpected D-Bus method: {method}")

    async def get_property(self, bus_name: str, object_path: str, interface: str, prop: str) -> Any:
        if prop == "DeviceType":
            return NM_DEVICE_TYPE_WIFI if object_path == "/dev/wlan0" else NM_DEVICE_TYPE_ETHERNET
        if prop == "ActiveConnections":
            return ["/active/eth", "/active/wifi"] if self.active_wifi_uuid else ["/active/eth"]
        raise AssertionError(f"Unexpected property: {prop}")

    async def set_property(
        self, bus_name: str, object_path: str, interface: str, prop: str, value: Any
    ) -> None:
        if prop == "WirelessEnabled":
            self.wireless_enabled = bool(value)

    async def get_all_properties(
        self, bus_name: str, object_path: str, interface: str
    ) -> dict[str, Any]:
        if object_path == "/org/freedesktop/NetworkManager":
            return {
                "WirelessEnabled": self.wireless_enabled,
                "ActiveConnections": ["/active/eth", "/active/wifi"],
            }
        if object_path == "/active/eth":
            return {
                "Type": "802-3-ethernet",
                "Default": True,
                "Uuid": "eth-1",
                "Ip4Config": "/ip4/eth",
            }
        if object_path == "/active/wifi":
            return {
                "Type": "802-11-wireless",
                "Default": False,
                "Uuid": self.active_wifi_uuid,
                "Connection": "/conn/wifi1",
                "Devices": ["/dev/wlan0"],
                "Ip4Config": "/ip4/wifi",
            }
        if object_path == "/ip4/eth":
            return {"AddressData": [{"address": "192.0.2.10"}]}
        if object_path == "/ip4/wifi":
            return {"AddressData": [{"address": "192.0.2.20"}]}
        if object_path == "/dev/wlan0":
            return {
                "Bitrate": 433_000,
                "ActiveAccessPoint": "/ap/1",
                "State": self.device_state,
                "StateReason": self.device_state_reason,
                "Ip4Config": "/ip4/wifi",
            }
        if object_path == "/ap/1":
            return {
                "Ssid": b"forest-net",
                "Strength": 75,
                "Frequency": 5180,
                "Flags": NM_802_11_AP_FLAGS_PRIVACY,
                "WpaFlags": NM_802_11_AP_SEC_KEY_MGMT_PSK,
                "RsnFlags": 0,
            }
        if object_path == "/ap/2":
            return {
                "Ssid": b"forest-net",
                "Strength": 50,
                "Frequency": 2412,
                "Flags": NM_802_11_AP_FLAGS_PRIVACY,
                "WpaFlags": NM_802_11_AP_SEC_KEY_MGMT_PSK,
                "RsnFlags": 0,
            }
        if object_path == "/ap/hidden":
            return {
                "Ssid": b"",
                "Strength": 80,
                "Frequency": 2412,
                "Flags": 0,
                "WpaFlags": 0,
                "RsnFlags": 0,
            }
        raise AssertionError(f"Unexpected object_path: {object_path}")


@pytest.mark.unit
class TestDBusNetworkManagerBackend:
    """Verify DBusNetworkManagerBackend calls and safety invariants."""

    async def test_radio_state_scan_and_profile_lifecycle(self, tmp_path: Path) -> None:
        dbus = _FakeDBusClient()
        country_store = FileCountryStore(tmp_path / "country")
        await country_store.set_country("DE")
        backend = DBusNetworkManagerBackend(dbus=dbus, country_store=country_store)

        state = await backend.get_radio_state()
        assert state.ethernet_up is True
        assert state.uplink is not None and state.uplink.type == "ethernet"
        assert state.wifi.enabled is True
        assert state.wifi.country == "DE"
        assert state.wifi.link is not None
        assert state.wifi.link.ssid == "forest-net"
        assert state.wifi.link.signal_percent == 75
        assert state.wifi.link.band == "5ghz"
        assert state.wifi.link.link_rate_bits_per_s == 433_000_000

        # List filters out Ethernet and AP profiles
        profiles = await backend.list_wifi_profiles()
        assert [p.id for p in profiles] == ["wifi-1"]

        # Ethernet and AP rejected with ProfileNotFoundError
        with pytest.raises(ProfileNotFoundError):
            await backend.get_wifi_profile("eth-1")
        with pytest.raises(ProfileNotFoundError):
            await backend.get_wifi_profile("ap-1")

        # Scan deduplicates SSIDs by strongest signal and omits hidden APs
        scanned = await backend.scan_wifi()
        assert len(scanned) == 1
        assert scanned[0].ssid == "forest-net"
        assert scanned[0].signal_percent == 75
        assert scanned[0].known is True

        # Add, update, remove
        created = await backend.add_wifi_profile(
            ssid="field-net",
            password=SecretStr("field-pass-123"),
            hidden=False,
            priority=5,
        )
        assert created.has_password is True
        updated = await backend.update_wifi_profile(
            created.id, update_password=True, password=None, hidden=True, priority=12
        )
        assert updated.has_password is False
        assert updated.hidden is True
        assert updated.priority == 12
        await backend.remove_wifi_profile(created.id)
        with pytest.raises(ProfileNotFoundError):
            await backend.get_wifi_profile(created.id)

    async def test_checkpoint_and_activation_calls(self, tmp_path: Path) -> None:
        dbus = _FakeDBusClient()
        backend = DBusNetworkManagerBackend(
            dbus=dbus, country_store=FileCountryStore(tmp_path / "country")
        )

        cp = await backend.create_wifi_checkpoint(
            rollback_timeout_s=90, delete_new_connections=True
        )
        assert cp == "/checkpoint/1"
        assert (
            "/org/freedesktop/NetworkManager",
            "CheckpointCreate",
            (["/dev/wlan0"], 90, NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS),
        ) in dbus.calls

        await backend.activate_wifi_profile("wifi-1")
        result = await backend.wait_for_wifi_activation("wifi-1", timeout_s=1.0)
        assert result.connected is True

        await backend.destroy_checkpoint(cp)
        await backend.rollback_checkpoint(cp)

        # Failed activation maps NM reason -> wrong_password
        dbus.device_state = NM_DEVICE_STATE_FAILED
        dbus.device_state_reason = (NM_DEVICE_STATE_FAILED, NM_DEVICE_STATE_REASON_NO_SECRETS)
        failed = await backend.wait_for_wifi_activation("wifi-1", timeout_s=1.0)
        assert failed.connected is False
        assert failed.reason == "wrong_password"

    async def test_system_dbus_client_raises_unavailable_without_dbus_fast(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The library is a declared dependency: without this the test would ask the live bus.
        monkeypatch.setitem(sys.modules, "dbus_fast.aio", None)
        client = SystemDBusClient()
        with pytest.raises(NetworkManagerUnavailableError):
            await client.get_all_properties("org.freedesktop.NetworkManager", "/", "iface")
