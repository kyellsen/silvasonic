"""Private D-Bus daemon and NetworkManager 1.52 stand-in service (ADR-0048, ADR-0059).

Starts an isolated ``dbus-daemon`` bound to a short Unix socket inside the
clone's ``.tmp/`` directory (never touching the host's system bus) and exports
a NetworkManager 1.52 stand-in implementing every D-Bus object, method,
property, and signal used by ``silvasonic-network-helper`` with strict D-Bus
``Variant`` signature validation and autonomous checkpoint rollback timers.

Imports ``dbus_fast`` dynamically via :mod:`importlib` and imports nothing from
``silvasonic.network_helper``.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import pytest

# --- NetworkManager 1.52 D-Bus constants -----------------------------------------

NM_BUS_NAME: Final = "org.freedesktop.NetworkManager"
NM_OBJECT_PATH: Final = "/org/freedesktop/NetworkManager"
NM_SETTINGS_PATH: Final = "/org/freedesktop/NetworkManager/Settings"

NM_IFACE: Final = "org.freedesktop.NetworkManager"
NM_CHECKPOINT_IFACE: Final = "org.freedesktop.NetworkManager.Checkpoint"
NM_SETTINGS_IFACE: Final = "org.freedesktop.NetworkManager.Settings"
NM_CONNECTION_IFACE: Final = "org.freedesktop.NetworkManager.Settings.Connection"
NM_DEVICE_IFACE: Final = "org.freedesktop.NetworkManager.Device"
NM_DEVICE_WIRELESS_IFACE: Final = "org.freedesktop.NetworkManager.Device.Wireless"
NM_AP_IFACE: Final = "org.freedesktop.NetworkManager.AccessPoint"
NM_ACTIVE_CONN_IFACE: Final = "org.freedesktop.NetworkManager.Connection.Active"
NM_IP4_CONFIG_IFACE: Final = "org.freedesktop.NetworkManager.IP4Config"

NM_DEVICE_TYPE_ETHERNET: Final = 1
NM_DEVICE_TYPE_WIFI: Final = 2

NM_ACTIVE_CONNECTION_STATE_UNKNOWN: Final = 0
NM_ACTIVE_CONNECTION_STATE_ACTIVATING: Final = 1
NM_ACTIVE_CONNECTION_STATE_ACTIVATED: Final = 2

NM_DEVICE_STATE_UNAVAILABLE: Final = 20
NM_DEVICE_STATE_DISCONNECTED: Final = 30
NM_DEVICE_STATE_PREPARE: Final = 40
NM_DEVICE_STATE_ACTIVATED: Final = 100
NM_DEVICE_STATE_FAILED: Final = 120

NM_DEVICE_STATE_REASON_NONE: Final = 0
NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE: Final = 5
NM_DEVICE_STATE_REASON_NO_SECRETS: Final = 7
NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT: Final = 8
NM_DEVICE_STATE_REASON_DHCP_START_FAILED: Final = 15
NM_DEVICE_STATE_REASON_DHCP_ERROR: Final = 16
NM_DEVICE_STATE_REASON_DHCP_FAILED: Final = 17
NM_DEVICE_STATE_REASON_SSID_NOT_FOUND: Final = 53

NM_CHECKPOINT_FLAG_DELETE_NEW_CONNECTIONS: Final = 0x02

NM_METERED_UNKNOWN: Final = 0
NM_METERED_YES: Final = 1
NM_METERED_NO: Final = 2
NM_METERED_GUESS_YES: Final = 3
NM_METERED_GUESS_NO: Final = 4

NM_802_11_AP_FLAGS_PRIVACY: Final = 0x01
NM_802_11_AP_SEC_KEY_MGMT_PSK: Final = 0x100
NM_802_11_AP_SEC_KEY_MGMT_802_1X: Final = 0x200
NM_802_11_AP_SEC_KEY_MGMT_SAE: Final = 0x400

#: Exact NetworkManager 1.52 D-Bus Variant signatures for connection setting properties.
#: Any setting sent with a different signature is rejected with InvalidProperty.
NM_1_52_SETTING_SIGNATURES: Final[dict[tuple[str, str], str]] = {
    ("connection", "id"): "s",
    ("connection", "uuid"): "s",
    ("connection", "type"): "s",
    ("connection", "autoconnect"): "b",
    ("connection", "autoconnect-priority"): "i",
    ("connection", "timestamp"): "t",
    ("connection", "interface-name"): "s",
    ("connection", "permissions"): "as",
    ("connection", "metered"): "i",
    ("802-11-wireless", "ssid"): "ay",
    ("802-11-wireless", "mode"): "s",
    ("802-11-wireless", "hidden"): "b",
    ("802-11-wireless", "seen-bssids"): "as",
    ("802-11-wireless", "powersave"): "u",
    ("802-11-wireless", "assigned-mac-address"): "s",
    ("802-11-wireless-security", "key-mgmt"): "s",
    ("802-11-wireless-security", "psk"): "s",
    ("802-11-wireless-security", "psk-flags"): "u",
    ("802-1x", "eap"): "as",
    ("802-1x", "identity"): "s",
    ("ipv4", "method"): "s",
    ("ipv4", "address-data"): "aa{sv}",
    ("ipv4", "gateway"): "s",
    ("ipv4", "dns"): "au",
    ("ipv4", "dns-search"): "as",
    ("ipv4", "route-metric"): "x",
    ("ipv6", "method"): "s",
    ("user", "data"): "a{ss}",
}


def is_ci() -> bool:
    """Return True when running in CI (``CI=true``)."""
    return os.environ.get("CI", "").strip().lower() == "true"


def require_dbus_daemon() -> str:
    """Return the path to ``dbus-daemon``, skipping locally or failing in CI if absent."""
    binary = shutil.which("dbus-daemon")
    if binary is None:
        if is_ci():
            pytest.fail("dbus-daemon is missing on PATH in CI (CI=true)")
        pytest.skip("dbus-daemon is not installed on this developer machine")
    return binary


def load_dbus_fast() -> tuple[Any, Any, Any, Any]:
    """Import ``(dbus_fast, dbus_fast.aio, dbus_fast.service, dbus_fast.errors)``.

    ``dbus-fast`` is a declared dependency of ``silvasonic-network-helper``;
    its absence is a broken environment and always fails rather than skipping
    (only a missing system ``dbus-daemon`` binary skips locally).
    """
    try:
        dbus_fast = importlib.import_module("dbus_fast")
        dbus_aio = importlib.import_module("dbus_fast.aio")
        dbus_service = importlib.import_module("dbus_fast.service")
        dbus_errors = importlib.import_module("dbus_fast.errors")
    except ModuleNotFoundError as exc:
        pytest.fail(
            f"dbus-fast is a declared dependency of silvasonic-network-helper "
            f"but could not be imported: {exc}"
        )
    return dbus_fast, dbus_aio, dbus_service, dbus_errors


# --- Private dbus-daemon lifecycle -----------------------------------------------


class PrivateDBusDaemon:
    """Manages an isolated ``dbus-daemon`` bound to a clone-local Unix socket."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.socket_path = directory / "bus.sock"
        self.config_path = directory / "bus.conf"
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_path = directory / "dbus.stderr.log"
        self._stderr_file: Any | None = None
        self.address: str = ""
        self.guid: str = ""

    def start(self) -> str:
        """Start the private ``dbus-daemon`` and return its ``DBUS_SYSTEM_BUS_ADDRESS``."""
        binary = require_dbus_daemon()
        self.config_path.write_text(
            '<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"\n'
            ' "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n'
            "<busconfig>\n"
            "  <type>system</type>\n"
            f"  <listen>unix:path={self.socket_path}</listen>\n"
            "  <auth>EXTERNAL</auth>\n"
            '  <policy context="default">\n'
            '    <allow send_destination="*" eavesdrop="true"/>\n'
            '    <allow eavesdrop="true"/>\n'
            '    <allow own="*"/>\n'
            '    <allow user="*"/>\n'
            "  </policy>\n"
            "</busconfig>\n",
            encoding="utf-8",
        )
        self._stderr_file = self._stderr_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [binary, f"--config-file={self.config_path}", "--nofork", "--print-address=1"],
            stdout=subprocess.PIPE,
            stderr=self._stderr_file,
            text=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        proc.stdout.close()
        if not line:
            proc.kill()
            proc.wait(timeout=5.0)
            self._stderr_file.close()
            stderr = self._stderr_path.read_text(encoding="utf-8", errors="replace")
            msg = f"Private dbus-daemon failed to print address (stderr={stderr!r})"
            raise RuntimeError(msg)
        self._proc = proc
        self.address = line
        if ",guid=" in line:
            self.guid = line.split(",guid=", 1)[1].split(",", 1)[0]
        return line

    def stop(self) -> None:
        """Terminate the private ``dbus-daemon`` and wait for exit."""
        if self._proc is None:
            return
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5.0)
        self._proc = None
        if self._stderr_file is not None:
            with contextlib.suppress(OSError):
                self._stderr_file.close()
            self._stderr_file = None


# --- Stand-in state models -------------------------------------------------------


@dataclass
class AccessPointState:
    """One simulated 802.11 access point exported on D-Bus."""

    path: str
    ssid: bytes
    strength: int
    frequency: int
    flags: int = NM_802_11_AP_FLAGS_PRIVACY
    wpa_flags: int = NM_802_11_AP_SEC_KEY_MGMT_PSK
    rsn_flags: int = 0


@dataclass
class ProfileRecord:
    """One NetworkManager connection profile stored by the stand-in."""

    path: str
    uuid: str
    settings: dict[str, dict[str, Any]]  # Variant values, NEVER contains psk
    psk: str | None = None
    #: ``Update`` was called since the last activation: a rollback cannot bring it back.
    modified_since_activation: bool = False


@dataclass
class CheckpointRecord:
    """Snapshot held by an active NetworkManager checkpoint."""

    path: str
    devices: list[str]
    rollback_timeout_s: int
    flags: int
    previous_wifi_enabled: bool
    previous_active_wifi_uuid: str | None
    previous_wifi_state: int
    existing_profile_uuids: frozenset[str]
    previous_wifi_has_default_route: bool = True
    previous_wifi_gateway: str | None = None
    timer_task: asyncio.Task[None] | None = None


@dataclass
class ActivationPlan:
    """Scripted outcome for the next ``ActivateConnection`` on the Wi-Fi device."""

    succeed: bool = True
    delay_s: float = 0.05
    fail_reason: int = NM_DEVICE_STATE_REASON_NO_SECRETS
    hang: bool = False  # stays in PREPARE so checkpoint timeout triggers rollback
    ipv4_address: str = "192.0.2.55"
    has_default_route: bool = True
    gateway: str | None = None
    #: Address and gateway of the network before, which ``IP4Config`` still shows for
    #: ``ip4_config_lag_s`` after ``ACTIVATED``: the object belongs to the device, and
    #: NetworkManager brings its properties up to date up to 0.3 s later.
    previous_ip4_config: tuple[str, str] | None = None
    ip4_config_lag_s: float = 0.35


@dataclass
class StandinState:
    """Mutable state of the NetworkManager 1.52 stand-in, inspectable by tests."""

    wireless_enabled: bool = True
    #: Reads of ``WirelessEnabled`` that still show the old value after a write, as the real
    #: NetworkManager does until its rfkill monitor has caught up.
    wireless_lag_reads: int = 0
    wireless_stale_reads_left: int = 0
    #: Address and gateway ``IP4Config`` shows until the monotonic time beside them.
    stale_ip4_config: tuple[str, str, float] | None = None
    metered: int = NM_METERED_NO
    has_wifi_device: bool = True
    ethernet_up: bool = False
    ethernet_ipv4: str = "192.0.2.40"
    ethernet_gateway: str = "192.0.2.1"
    ethernet_metered: int = NM_METERED_NO

    active_wifi_uuid: str | None = None
    active_wifi_state: int = NM_ACTIVE_CONNECTION_STATE_UNKNOWN
    active_ap_uuid: str | None = None
    wifi_state: int = NM_DEVICE_STATE_DISCONNECTED
    wifi_state_reason: tuple[int, int] = (NM_DEVICE_STATE_DISCONNECTED, 0)
    wifi_ipv4: str | None = None
    wifi_has_default_route: bool = True
    wifi_gateway: str | None = None
    wifi_metered: int = NM_METERED_NO
    wifi_bitrate_kbps: int = 433_000
    wifi_active_ap: str = "/"

    access_points: list[AccessPointState] = field(default_factory=list)
    profiles: dict[str, ProfileRecord] = field(default_factory=dict)  # path -> record
    checkpoints: dict[str, CheckpointRecord] = field(default_factory=dict)
    vanished_active_connections: list[str] = field(default_factory=list)
    vanished_profiles: list[str] = field(default_factory=list)

    # Test controls & audit log
    fail_scan: bool = False
    fail_add_connection: bool = False
    fail_activate_call: bool = False
    fail_next_checkpoint_destroy_with_rollback: bool = False
    fail_next_property_reads: dict[tuple[str, str], list[str | None]] = field(default_factory=dict)
    activate_call_delay_s: float = 0.0
    wifi_state_reads: int = 0
    next_activation: ActivationPlan = field(default_factory=ActivationPlan)
    checkpoints_created: list[dict[str, Any]] = field(default_factory=list)
    checkpoints_destroyed: list[str] = field(default_factory=list)
    checkpoints_rolled_back: list[str] = field(default_factory=list)
    auto_rolled_back: list[str] = field(default_factory=list)
    method_log: list[tuple[str, str]] = field(default_factory=list)

    _seq: int = 0

    def next_id(self) -> int:
        self._seq += 1
        return self._seq


# --- D-Bus annotation helpers (clean under ty and ruff) --------------------------


def _dbus_method(
    dbus_service: Any,
    *,
    name: str,
    annotations: dict[str, str],
) -> Callable[[Callable[..., Any]], Any]:
    def decorator(fn: Callable[..., Any]) -> Any:
        fn.__annotations__ = dict(annotations)
        return dbus_service.method(name=name)(fn)

    return decorator


def _dbus_prop(
    dbus_service: Any,
    *,
    name: str,
    sig: str,
    access: Any,
) -> Callable[[Callable[..., Any]], Any]:
    def decorator(fn: Callable[..., Any]) -> Any:
        fn.__annotations__ = {"return": sig}
        return dbus_service.dbus_property(access=access, name=name)(fn)

    return decorator


def _dbus_signal(
    dbus_service: Any,
    *,
    name: str,
    annotations: dict[str, str],
) -> Callable[[Callable[..., Any]], Any]:
    def decorator(fn: Callable[..., Any]) -> Any:
        fn.__annotations__ = dict(annotations)
        return dbus_service.signal(name=name)(fn)

    return decorator


def _validate_nm_settings(
    settings: Mapping[str, Mapping[str, Any]],
    dbus_errors: Any,
) -> tuple[str, dict[str, dict[str, Any]], str | None]:
    """Validate NM 1.52 ``a{sa{sv}}`` settings strictly; return ``(uuid, public, psk)``."""
    if not isinstance(settings, Mapping):
        raise dbus_errors.DBusError(
            "org.freedesktop.NetworkManager.Settings.InvalidConnection",
            "Connection settings must be a{sa{sv}}",
        )
    conn_sec = settings.get("connection")
    if not isinstance(conn_sec, Mapping):
        raise dbus_errors.DBusError(
            "org.freedesktop.NetworkManager.Settings.InvalidConnection",
            "Missing 'connection' section",
        )

    public: dict[str, dict[str, Any]] = {}
    psk: str | None = None

    for section, props in settings.items():
        if not isinstance(props, Mapping):
            raise dbus_errors.DBusError(
                "org.freedesktop.NetworkManager.Settings.InvalidProperty",
                f"Section {section!r} must be a dict",
            )
        clean_sec: dict[str, Any] = {}
        for key, variant in props.items():
            sig = getattr(variant, "signature", None)
            if sig is None:
                raise dbus_errors.DBusError(
                    "org.freedesktop.NetworkManager.Settings.InvalidProperty",
                    f"{section}.{key} must be a D-Bus Variant",
                )
            expected_sig = NM_1_52_SETTING_SIGNATURES.get((section, key))
            if expected_sig is None:
                raise dbus_errors.DBusError(
                    "org.freedesktop.NetworkManager.Settings.InvalidProperty",
                    f"Unknown NetworkManager setting property: {section}.{key}",
                )
            if sig != expected_sig:
                raise dbus_errors.DBusError(
                    "org.freedesktop.NetworkManager.Settings.InvalidProperty",
                    f"{section}.{key} expects signature '{expected_sig}', got '{sig}'",
                )
            if section == "802-11-wireless-security" and key == "psk":
                psk = str(variant.value)
                continue  # GetSettings never exposes secrets (real NM behaviour)
            clean_sec[key] = variant
        public[section] = clean_sec

    if "802-1x" in public:
        sec_sec = public.get("802-11-wireless-security", {})
        km_var = sec_sec.get("key-mgmt")
        if km_var is None or str(km_var.value) != "wpa-eap":
            raise dbus_errors.DBusError(
                "org.freedesktop.NetworkManager.Settings.InvalidConnection",
                "802-1x section is invalid without key-mgmt=wpa-eap",
            )
    uuid_var = public.get("connection", {}).get("uuid")
    if uuid_var is None or not str(uuid_var.value):
        raise dbus_errors.DBusError(
            "org.freedesktop.NetworkManager.Settings.InvalidProperty",
            "connection.uuid is required",
        )
    return str(uuid_var.value), public, psk


# --- Stand-in D-Bus service ------------------------------------------------------


class NetworkManagerStandin:
    """Faithful NetworkManager 1.52 D-Bus stand-in exported on a private bus."""

    ETH_DEV_PATH: Final = "/org/freedesktop/NetworkManager/Devices/1"
    WIFI_DEV_PATH: Final = "/org/freedesktop/NetworkManager/Devices/2"
    ETH_IP4_PATH: Final = "/org/freedesktop/NetworkManager/IP4Config/1"
    WIFI_IP4_PATH: Final = "/org/freedesktop/NetworkManager/IP4Config/2"
    ETH_ACTIVE_PATH: Final = "/org/freedesktop/NetworkManager/ActiveConnection/1"
    WIFI_ACTIVE_PATH: Final = "/org/freedesktop/NetworkManager/ActiveConnection/2"
    AP_ACTIVE_PATH: Final = "/org/freedesktop/NetworkManager/ActiveConnection/3"

    def __init__(self, bus_address: str, state: StandinState | None = None) -> None:
        self.bus_address = bus_address
        self.state = state if state is not None else StandinState()
        self._bus: Any | None = None
        self._exported_paths: set[str] = set()
        self._nm_iface: Any | None = None
        self._settings_iface: Any | None = None
        self._wifi_dev_iface: Any | None = None
        self._wifi_wireless_iface: Any | None = None
        self._wifi_active_iface: Any | None = None
        self._wifi_active_wrong_state_iface: Any | None = None
        self._conn_ifaces: dict[str, Any] = {}
        self._checkpoint_ifaces: dict[str, Any] = {}
        self._activation_tasks: set[asyncio.Task[None]] = set()
        self._dbus_fast, self._dbus_aio, self._dbus_service, self._dbus_errors = load_dbus_fast()

    # --- Seeding helpers (used by tests to arrange host state) -------------------

    def seed_wifi_profile(
        self,
        *,
        profile_uuid: str | None = None,
        ssid: str,
        password: str | None = None,
        hidden: bool = False,
        priority: int = 0,
        timestamp: int = 0,
        autoconnect: bool = True,
        active: bool = False,
        activating: bool = False,
        ipv4: str | None = "192.0.2.55",
        extra_settings: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        """Seed a Wi-Fi client profile with exact NM 1.52 Variant types."""
        variant = self._dbus_fast.Variant
        pid = profile_uuid or str(uuid.uuid4())
        path = f"/org/freedesktop/NetworkManager/Settings/{self.state.next_id()}"
        settings: dict[str, dict[str, Any]] = {
            "connection": {
                "id": variant("s", ssid),
                "uuid": variant("s", pid),
                "type": variant("s", "802-11-wireless"),
                "autoconnect": variant("b", autoconnect),
                "autoconnect-priority": variant("i", priority),
                "timestamp": variant("t", timestamp),
            },
            "802-11-wireless": {
                "ssid": variant("ay", ssid.encode("utf-8")),
                "mode": variant("s", "infrastructure"),
                "hidden": variant("b", hidden),
            },
            "ipv4": {"method": variant("s", "auto")},
            "ipv6": {"method": variant("s", "auto")},
        }
        if password is not None:
            settings["802-11-wireless-security"] = {
                "key-mgmt": variant("s", "wpa-psk"),
                "psk-flags": variant("u", 0),
            }
        if extra_settings:
            for sec, vals in extra_settings.items():
                settings.setdefault(sec, {}).update(vals)
        rec = ProfileRecord(path=path, uuid=pid, settings=settings, psk=password)
        self.state.profiles[path] = rec
        if active:
            self.state.wireless_enabled = True
            self.state.active_wifi_uuid = pid
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_ACTIVATED
            self.state.wifi_state = NM_DEVICE_STATE_ACTIVATED
            self.state.wifi_state_reason = (NM_DEVICE_STATE_ACTIVATED, 0)
            self.state.wifi_ipv4 = ipv4 if ipv4 else None
        elif activating:
            self.state.wireless_enabled = True
            self.state.active_wifi_uuid = pid
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_ACTIVATING
            self.state.wifi_state = NM_DEVICE_STATE_PREPARE
            self.state.wifi_state_reason = (NM_DEVICE_STATE_PREPARE, 0)
            self.state.wifi_ipv4 = None
        if self._bus is not None:
            self._export_connection(rec)
        return pid

    def make_silent(self) -> None:
        """Keep owning ``org.freedesktop.NetworkManager`` while dropping every D-Bus reply."""
        assert self._bus is not None
        self._bus.add_message_handler(lambda _msg: True)

    def set_wrong_active_wifi_state_type(self, enabled: bool) -> None:
        """Swap Wi-Fi ActiveConnection.State between valid ``u`` and wrong-type ``s`` ('oops')."""
        assert self._bus is not None
        assert self._wifi_active_iface is not None
        assert self._wifi_active_wrong_state_iface is not None
        current = self._wifi_active_iface if enabled else self._wifi_active_wrong_state_iface
        replacement = self._wifi_active_wrong_state_iface if enabled else self._wifi_active_iface
        with contextlib.suppress(Exception):
            self._bus.unexport(self.WIFI_ACTIVE_PATH, current)
        self._bus.export(self.WIFI_ACTIVE_PATH, replacement)

    def trigger_checkpoint_rollback(self, cp_path: str | None = None) -> None:
        """Fire checkpoint rollback immediately (deterministic alternative to wall-clock timers)."""
        targets = [cp_path] if cp_path is not None else list(self.state.checkpoints.keys())
        assert targets, "No active checkpoint to roll back"
        for path in targets:
            rec = self.state.checkpoints.pop(path, None)
            if rec is None:
                continue
            if rec.timer_task is not None and not rec.timer_task.done():
                rec.timer_task.cancel()
            self._unexport_checkpoint(path)
            self._apply_rollback(rec, auto=True)

    def emit_wifi_state_changed(
        self,
        new_state: int,
        old_state: int,
        reason: int = 0,
    ) -> None:
        """Emit a ``Device.StateChanged`` signal on the Wi-Fi device."""
        assert self._wifi_dev_iface is not None
        self._wifi_dev_iface.state_changed(new_state, old_state, reason)

    def complete_activation(
        self,
        profile_uuid: str,
        *,
        ipv4_address: str = "192.0.2.55",
        has_default_route: bool = True,
        gateway: str | None = None,
    ) -> None:
        """Complete a hanging Wi-Fi activation immediately (deterministic)."""
        old_state = self.state.wifi_state
        self.state.active_wifi_uuid = profile_uuid
        self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_ACTIVATED
        self.state.wifi_ipv4 = ipv4_address or None
        self.state.wifi_has_default_route = has_default_route
        self.state.wifi_gateway = gateway
        self.state.wifi_state = NM_DEVICE_STATE_ACTIVATED
        self.state.wifi_state_reason = (NM_DEVICE_STATE_ACTIVATED, 0)
        if self._wifi_dev_iface is not None:
            self._wifi_dev_iface.state_changed(NM_DEVICE_STATE_ACTIVATED, old_state, 0)

    def simulate_nm_restart_losing_checkpoints(
        self,
        *,
        reconnect_uuid: str | None = None,
        ipv4_address: str = "192.0.2.55",
    ) -> None:
        """Simulate NetworkManager restarting: in-memory checkpoints vanish, profiles stay."""
        for cp_path, rec in list(self.state.checkpoints.items()):
            if rec.timer_task is not None and not rec.timer_task.done():
                rec.timer_task.cancel()
            self._unexport_checkpoint(cp_path)
        self.state.checkpoints.clear()
        old_state = self.state.wifi_state
        if reconnect_uuid is not None:
            self.state.active_wifi_uuid = reconnect_uuid
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_ACTIVATED
            self.state.wifi_ipv4 = ipv4_address
            self.state.wifi_state = NM_DEVICE_STATE_ACTIVATED
            self.state.wifi_state_reason = (NM_DEVICE_STATE_ACTIVATED, 0)
            if self._wifi_dev_iface is not None:
                self._wifi_dev_iface.state_changed(NM_DEVICE_STATE_ACTIVATED, old_state, 0)
        else:
            self.state.active_wifi_uuid = None
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_UNKNOWN
            self.state.wifi_ipv4 = None
            self.state.wifi_state = NM_DEVICE_STATE_DISCONNECTED
            self.state.wifi_state_reason = (NM_DEVICE_STATE_DISCONNECTED, 0)
            if self._wifi_dev_iface is not None:
                self._wifi_dev_iface.state_changed(NM_DEVICE_STATE_DISCONNECTED, old_state, 0)

    def seed_wifi_checkpoint(
        self,
        *,
        rollback_timeout_s: int = 2,
        delete_new_connections: bool = True,
    ) -> str:
        """Seed a live NetworkManager Wi-Fi checkpoint with an optional rollback timer."""
        cp_path = f"/org/freedesktop/NetworkManager/Checkpoint/{self.state.next_id()}"
        flags = NM_CHECKPOINT_FLAG_DELETE_NEW_CONNECTIONS if delete_new_connections else 0
        rec = CheckpointRecord(
            path=cp_path,
            devices=[self.WIFI_DEV_PATH],
            rollback_timeout_s=rollback_timeout_s,
            flags=flags,
            previous_wifi_enabled=self.state.wireless_enabled,
            previous_active_wifi_uuid=self.state.active_wifi_uuid,
            previous_wifi_state=self.state.wifi_state,
            existing_profile_uuids=frozenset(p.uuid for p in self.state.profiles.values()),
        )
        self.state.checkpoints[cp_path] = rec
        if self._bus is not None:
            self._export_checkpoint(rec)
        if rollback_timeout_s > 0:
            rec.timer_task = asyncio.create_task(
                self._checkpoint_timer(cp_path, float(rollback_timeout_s))
            )
        return cp_path

    def fail_next_property_read(
        self,
        interface_name: str,
        property_name: str,
        *,
        error_name: str = "org.freedesktop.DBus.Error.LimitsExceeded",
        skip_first: int = 0,
    ) -> None:
        """Fail a future D-Bus property read on ``(interface_name, property_name)``."""
        queue = self.state.fail_next_property_reads.setdefault((interface_name, property_name), [])
        queue.extend([None] * skip_first)
        queue.append(error_name)

    def _maybe_fail_property(self, interface_name: str, property_name: str) -> None:
        queue = self.state.fail_next_property_reads.get((interface_name, property_name))
        if not queue:
            return
        err = queue.pop(0)
        if err is not None:
            raise self._dbus_errors.DBusError(
                err,
                f"Injected transient error on {interface_name}.{property_name}",
            )

    def seed_foreign_checkpoint(self, *, devices: list[str] | None = None) -> str:
        """Seed a foreign NetworkManager checkpoint (e.g. on Ethernet only)."""
        cp_path = f"/org/freedesktop/NetworkManager/Checkpoint/{self.state.next_id()}"
        rec = CheckpointRecord(
            path=cp_path,
            devices=list(devices) if devices is not None else [self.ETH_DEV_PATH],
            rollback_timeout_s=0,
            flags=0,
            previous_wifi_enabled=self.state.wireless_enabled,
            previous_active_wifi_uuid=self.state.active_wifi_uuid,
            previous_wifi_state=self.state.wifi_state,
            existing_profile_uuids=frozenset(p.uuid for p in self.state.profiles.values()),
        )
        self.state.checkpoints[cp_path] = rec
        if self._bus is not None:
            self._export_checkpoint(rec)
        return cp_path

    def seed_non_wifi_profile(
        self,
        *,
        profile_uuid: str,
        connection_type: str = "802-3-ethernet",
        mode: str = "",
        ssid: str = "",
    ) -> str:
        """Seed an Ethernet, VPN, bridge, or setup AP profile."""
        variant = self._dbus_fast.Variant
        path = f"/org/freedesktop/NetworkManager/Settings/{self.state.next_id()}"
        settings: dict[str, dict[str, Any]] = {
            "connection": {
                "id": variant("s", ssid or profile_uuid),
                "uuid": variant("s", profile_uuid),
                "type": variant("s", connection_type),
                "autoconnect": variant("b", True),
            },
        }
        if connection_type == "802-11-wireless":
            settings["802-11-wireless"] = {
                "ssid": variant("ay", ssid.encode("utf-8")),
                "mode": variant("s", mode or "ap"),
            }
        rec = ProfileRecord(path=path, uuid=profile_uuid, settings=settings)
        self.state.profiles[path] = rec
        if self._bus is not None:
            self._export_connection(rec)
        return profile_uuid

    def seed_access_point(
        self,
        *,
        ssid: bytes,
        strength: int,
        frequency: int = 5180,
        flags: int = NM_802_11_AP_FLAGS_PRIVACY,
        wpa_flags: int = NM_802_11_AP_SEC_KEY_MGMT_PSK,
        rsn_flags: int = 0,
        active: bool = False,
    ) -> str:
        """Add an access point to the Wi-Fi device."""
        path = f"/org/freedesktop/NetworkManager/AccessPoint/{self.state.next_id()}"
        ap = AccessPointState(
            path=path,
            ssid=ssid,
            strength=strength,
            frequency=frequency,
            flags=flags,
            wpa_flags=wpa_flags,
            rsn_flags=rsn_flags,
        )
        self.state.access_points.append(ap)
        if active:
            self.state.wifi_active_ap = path
        if self._bus is not None:
            self._export_ap(ap)
        return path

    def seed_vanished_access_point(self, *, ssid: bytes = b"vanished-ap") -> str:
        """Add an AP path to ``GetAllAccessPoints`` without exporting its D-Bus object."""
        path = f"/org/freedesktop/NetworkManager/AccessPoint/{self.state.next_id()}"
        ap = AccessPointState(path=path, ssid=ssid, strength=10, frequency=2412)
        self.state.access_points.append(ap)
        return path

    def seed_vanished_active_connection(self) -> str:
        """Add an active-connection path to ``ActiveConnections`` without exporting it."""
        path = f"/org/freedesktop/NetworkManager/ActiveConnection/{900 + self.state.next_id()}"
        self.state.vanished_active_connections.append(path)
        return path

    def seed_vanished_profile(self) -> str:
        """Add a profile path to ``ListConnections`` without exporting its D-Bus object."""
        path = f"/org/freedesktop/NetworkManager/Settings/{900 + self.state.next_id()}"
        self.state.vanished_profiles.append(path)
        return path

    def find_profile_by_uuid(self, profile_uuid: str) -> ProfileRecord | None:
        """Look up a stored profile record by UUID."""
        for rec in self.state.profiles.values():
            if rec.uuid == profile_uuid:
                return rec
        return None

    # --- Bus lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        """Connect to the private bus, export all objects, and acquire NM_BUS_NAME."""
        if self._bus is not None:
            return
        bus = await self._dbus_aio.MessageBus(bus_address=self.bus_address).connect()
        self._bus = bus
        self._exported_paths.clear()
        self._conn_ifaces.clear()
        self._checkpoint_ifaces.clear()

        self._export_root_objects()
        for rec in list(self.state.profiles.values()):
            self._export_connection(rec)
        for ap in list(self.state.access_points):
            self._export_ap(ap)
        for cp in list(self.state.checkpoints.values()):
            self._export_checkpoint(cp)

        await bus.request_name(NM_BUS_NAME)

    async def stop(self) -> None:
        """Drop the bus connection (simulating NetworkManager stopping/restarting)."""
        for task in list(self._activation_tasks):
            task.cancel()
        if self._activation_tasks:
            await asyncio.gather(*self._activation_tasks, return_exceptions=True)
        self._activation_tasks.clear()

        for cp in list(self.state.checkpoints.values()):
            if cp.timer_task is not None and not cp.timer_task.done():
                cp.timer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cp.timer_task

        if self._bus is not None:
            self._bus.disconnect()
            with contextlib.suppress(Exception):
                await self._bus.wait_for_disconnect()
            self._bus = None
        self._exported_paths.clear()
        self._conn_ifaces.clear()
        self._checkpoint_ifaces.clear()

    # --- Export helpers ----------------------------------------------------------

    def _export(self, path: str, iface: Any) -> None:
        assert self._bus is not None
        self._bus.export(path, iface)
        self._exported_paths.add(path)

    def _unexport(self, path: str, iface: Any) -> None:
        if self._bus is None:
            return
        with contextlib.suppress(Exception):
            self._bus.unexport(path, iface)

    def _active_connection_paths(self) -> list[str]:
        paths: list[str] = []
        if self.state.ethernet_up:
            paths.append(self.ETH_ACTIVE_PATH)
        if (
            self.state.wireless_enabled
            and self.state.active_wifi_uuid is not None
            and self.find_profile_by_uuid(self.state.active_wifi_uuid) is not None
        ):
            paths.append(self.WIFI_ACTIVE_PATH)
        if (
            self.state.wireless_enabled
            and self.state.active_ap_uuid is not None
            and self.find_profile_by_uuid(self.state.active_ap_uuid) is not None
        ):
            paths.append(self.AP_ACTIVE_PATH)
        paths.extend(self.state.vanished_active_connections)
        return paths

    def _export_root_objects(self) -> None:
        standin = self
        st = self.state
        dbus_service = self._dbus_service
        dbus_errors = self._dbus_errors
        variant = self._dbus_fast.Variant
        prop_access = self._dbus_fast.PropertyAccess

        class NMRootIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_IFACE)

            @_dbus_prop(
                dbus_service,
                name="WirelessEnabled",
                sig="b",
                access=prop_access.READWRITE,
            )
            def wireless_enabled(self) -> Any:
                if st.wireless_stale_reads_left > 0:
                    st.wireless_stale_reads_left -= 1
                    return not st.wireless_enabled
                return st.wireless_enabled

            @wireless_enabled.setter
            def wireless_enabled(self, value: Any) -> None:
                if bool(value) != st.wireless_enabled:
                    st.wireless_stale_reads_left = st.wireless_lag_reads
                st.wireless_enabled = bool(value)
                if not st.wireless_enabled:
                    st.active_wifi_uuid = None
                    st.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_UNKNOWN
                    st.wifi_ipv4 = None
                    st.wifi_state = NM_DEVICE_STATE_UNAVAILABLE
                    st.wifi_state_reason = (NM_DEVICE_STATE_UNAVAILABLE, 0)
                elif st.wifi_state == NM_DEVICE_STATE_UNAVAILABLE:
                    st.wifi_state = NM_DEVICE_STATE_DISCONNECTED
                    st.wifi_state_reason = (NM_DEVICE_STATE_DISCONNECTED, 0)
                self.emit_properties_changed({"WirelessEnabled": st.wireless_enabled})

            @_dbus_prop(
                dbus_service,
                name="ActiveConnections",
                sig="ao",
                access=prop_access.READ,
            )
            def active_connections(self) -> Any:
                return standin._active_connection_paths()

            @_dbus_prop(
                dbus_service,
                name="Checkpoints",
                sig="ao",
                access=prop_access.READ,
            )
            def checkpoints(self) -> Any:
                return list(st.checkpoints.keys())

            @_dbus_prop(
                dbus_service,
                name="Metered",
                sig="u",
                access=prop_access.READ,
            )
            def metered(self) -> Any:
                return st.metered

            @_dbus_method(dbus_service, name="GetDevices", annotations={"return": "ao"})
            def get_devices(self) -> Any:
                st.method_log.append((NM_OBJECT_PATH, "GetDevices"))
                devs = [standin.ETH_DEV_PATH]
                if st.has_wifi_device:
                    devs.append(standin.WIFI_DEV_PATH)
                return devs

            @_dbus_method(
                dbus_service,
                name="CheckpointCreate",
                annotations={
                    "devices": "ao",
                    "rollback_timeout": "u",
                    "flags": "u",
                    "return": "o",
                },
            )
            def checkpoint_create(self, devices: Any, rollback_timeout: Any, flags: Any) -> Any:
                st.method_log.append((NM_OBJECT_PATH, "CheckpointCreate"))
                valid_devs = {standin.ETH_DEV_PATH}
                if st.has_wifi_device:
                    valid_devs.add(standin.WIFI_DEV_PATH)
                for dev in devices:
                    if dev not in valid_devs:
                        raise dbus_errors.DBusError(
                            "org.freedesktop.NetworkManager.InvalidArguments",
                            f"Unknown device path: {dev}",
                        )
                # Real NM refuses overlapping active checkpoints on the same device
                for existing in st.checkpoints.values():
                    if set(existing.devices) & set(devices):
                        raise dbus_errors.DBusError(
                            "org.freedesktop.NetworkManager.InvalidArguments",
                            "A checkpoint already exists for this device",
                        )
                cp_path = f"/org/freedesktop/NetworkManager/Checkpoint/{st.next_id()}"
                rec = CheckpointRecord(
                    path=cp_path,
                    devices=list(devices),
                    rollback_timeout_s=int(rollback_timeout),
                    flags=int(flags),
                    previous_wifi_enabled=st.wireless_enabled,
                    previous_active_wifi_uuid=st.active_wifi_uuid,
                    previous_wifi_state=st.wifi_state,
                    existing_profile_uuids=frozenset(p.uuid for p in st.profiles.values()),
                    previous_wifi_has_default_route=st.wifi_has_default_route,
                    previous_wifi_gateway=st.wifi_gateway,
                )
                st.checkpoints[cp_path] = rec
                standin._export_checkpoint(rec)
                st.checkpoints_created.append(
                    {
                        "path": cp_path,
                        "devices": list(devices),
                        "rollback_timeout_s": int(rollback_timeout),
                        "flags": int(flags),
                    }
                )
                if rec.rollback_timeout_s > 0:
                    rec.timer_task = asyncio.create_task(
                        standin._checkpoint_timer(cp_path, float(rec.rollback_timeout_s))
                    )
                return cp_path

            @_dbus_method(
                dbus_service,
                name="CheckpointDestroy",
                annotations={"checkpoint": "o"},
            )
            def checkpoint_destroy(self, checkpoint: Any) -> None:
                st.method_log.append((NM_OBJECT_PATH, "CheckpointDestroy"))
                rec = st.checkpoints.pop(str(checkpoint), None)
                if rec is not None and st.fail_next_checkpoint_destroy_with_rollback:
                    st.fail_next_checkpoint_destroy_with_rollback = False
                    standin._unexport_checkpoint(rec.path)
                    if rec.timer_task is not None and not rec.timer_task.done():
                        rec.timer_task.cancel()
                    standin._apply_rollback(rec, auto=True)
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.InvalidArguments",
                        f"Checkpoint already expired: {checkpoint}",
                    )
                if rec is None:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.InvalidArguments",
                        f"Unknown checkpoint: {checkpoint}",
                    )
                standin._unexport_checkpoint(rec.path)
                if rec.timer_task is not None and not rec.timer_task.done():
                    rec.timer_task.cancel()
                st.checkpoints_destroyed.append(str(checkpoint))

            @_dbus_method(
                dbus_service,
                name="CheckpointRollback",
                annotations={"checkpoint": "o", "return": "a{su}"},
            )
            def checkpoint_rollback(self, checkpoint: Any) -> Any:
                st.method_log.append((NM_OBJECT_PATH, "CheckpointRollback"))
                rec = st.checkpoints.pop(str(checkpoint), None)
                if rec is None:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.InvalidArguments",
                        f"Unknown checkpoint: {checkpoint}",
                    )
                standin._unexport_checkpoint(rec.path)
                if rec.timer_task is not None and not rec.timer_task.done():
                    rec.timer_task.cancel()
                return standin._apply_rollback(rec, auto=False)

            @_dbus_method(
                dbus_service,
                name="ActivateConnection",
                annotations={
                    "connection": "o",
                    "device": "o",
                    "specific_object": "o",
                    "return": "o",
                },
            )
            async def activate_connection(
                self, connection: Any, device: Any, specific_object: Any
            ) -> Any:
                st.method_log.append((NM_OBJECT_PATH, "ActivateConnection"))
                if st.activate_call_delay_s > 0:
                    await asyncio.sleep(st.activate_call_delay_s)
                if st.fail_activate_call:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.UnknownConnection",
                        f"Injected ActivateConnection failure for {connection}",
                    )
                rec = st.profiles.get(str(connection))
                if rec is None:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.UnknownConnection",
                        f"Unknown connection path: {connection}",
                    )
                if str(device) != standin.WIFI_DEV_PATH:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.UnknownDevice",
                        f"Unsupported device: {device}",
                    )
                st.wireless_enabled = True
                old_state = st.wifi_state
                rec.modified_since_activation = False
                # Real NetworkManager 1.52 lists the activating connection immediately
                # in ActiveConnections with State=1 (ACTIVATING) and no IPv4 yet.
                st.active_wifi_uuid = rec.uuid
                st.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_ACTIVATING
                st.wifi_ipv4 = None
                st.wifi_state = NM_DEVICE_STATE_PREPARE
                st.wifi_state_reason = (NM_DEVICE_STATE_PREPARE, 0)
                if standin._wifi_dev_iface is not None:
                    standin._wifi_dev_iface.state_changed(NM_DEVICE_STATE_PREPARE, old_state, 0)
                plan = st.next_activation
                task = asyncio.create_task(standin._run_activation(rec.uuid, plan))
                standin._activation_tasks.add(task)
                task.add_done_callback(standin._activation_tasks.discard)
                return standin.WIFI_ACTIVE_PATH

            @_dbus_signal(dbus_service, name="CheckPermissions", annotations={})
            def check_permissions(self) -> None:
                return None

        class NMSettingsIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_SETTINGS_IFACE)

            @_dbus_method(dbus_service, name="ListConnections", annotations={"return": "ao"})
            def list_connections(self) -> Any:
                st.method_log.append((NM_SETTINGS_PATH, "ListConnections"))
                return [*st.profiles.keys(), *st.vanished_profiles]

            @_dbus_method(
                dbus_service,
                name="AddConnection",
                annotations={"connection": "a{sa{sv}}", "return": "o"},
            )
            def add_connection(self, connection: Any) -> Any:
                st.method_log.append((NM_SETTINGS_PATH, "AddConnection"))
                if st.fail_add_connection:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.Settings.Failed",
                        "Injected AddConnection failure",
                    )
                prof_uuid, public_settings, psk = _validate_nm_settings(connection, dbus_errors)
                path = f"/org/freedesktop/NetworkManager/Settings/{st.next_id()}"
                rec = ProfileRecord(path=path, uuid=prof_uuid, settings=public_settings, psk=psk)
                st.profiles[path] = rec
                standin._export_connection(rec)
                self.new_connection(path)
                return path

            @_dbus_signal(
                dbus_service,
                name="NewConnection",
                annotations={"connection": "o", "return": "o"},
            )
            def new_connection(self, connection: Any) -> Any:
                return connection

            @_dbus_signal(
                dbus_service,
                name="ConnectionRemoved",
                annotations={"connection": "o", "return": "o"},
            )
            def connection_removed(self, connection: Any) -> Any:
                return connection

        class EthDeviceIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_DEVICE_IFACE)

            @_dbus_prop(dbus_service, name="DeviceType", sig="u", access=prop_access.READ)
            def device_type(self) -> Any:
                return NM_DEVICE_TYPE_ETHERNET

            @_dbus_prop(dbus_service, name="State", sig="u", access=prop_access.READ)
            def state(self) -> Any:
                return NM_DEVICE_STATE_ACTIVATED if st.ethernet_up else NM_DEVICE_STATE_DISCONNECTED

            @_dbus_prop(dbus_service, name="StateReason", sig="(uu)", access=prop_access.READ)
            def state_reason(self) -> Any:
                cur = NM_DEVICE_STATE_ACTIVATED if st.ethernet_up else NM_DEVICE_STATE_DISCONNECTED
                return [cur, 0]

            @_dbus_prop(dbus_service, name="Ip4Config", sig="o", access=prop_access.READ)
            def ip4_config(self) -> Any:
                return standin.ETH_IP4_PATH if st.ethernet_up else "/"

            @_dbus_prop(dbus_service, name="Metered", sig="u", access=prop_access.READ)
            def metered(self) -> Any:
                return st.ethernet_metered

            @_dbus_signal(
                dbus_service,
                name="StateChanged",
                annotations={
                    "new_state": "u",
                    "old_state": "u",
                    "reason": "u",
                    "return": "uuu",
                },
            )
            def state_changed(self, new_state: Any, old_state: Any, reason: Any) -> Any:
                return [new_state, old_state, reason]

        class WifiDeviceIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_DEVICE_IFACE)

            @_dbus_prop(dbus_service, name="DeviceType", sig="u", access=prop_access.READ)
            def device_type(self) -> Any:
                standin._maybe_fail_property(NM_DEVICE_IFACE, "DeviceType")
                return NM_DEVICE_TYPE_WIFI

            @_dbus_prop(dbus_service, name="State", sig="u", access=prop_access.READ)
            def state(self) -> Any:
                st.wifi_state_reads += 1
                return st.wifi_state

            @_dbus_prop(dbus_service, name="StateReason", sig="(uu)", access=prop_access.READ)
            def state_reason(self) -> Any:
                return [st.wifi_state_reason[0], st.wifi_state_reason[1]]

            @_dbus_prop(dbus_service, name="Ip4Config", sig="o", access=prop_access.READ)
            def ip4_config(self) -> Any:
                return standin.WIFI_IP4_PATH if st.wifi_ipv4 is not None else "/"

            @_dbus_prop(dbus_service, name="Metered", sig="u", access=prop_access.READ)
            def metered(self) -> Any:
                return st.wifi_metered

            @_dbus_signal(
                dbus_service,
                name="StateChanged",
                annotations={
                    "new_state": "u",
                    "old_state": "u",
                    "reason": "u",
                    "return": "uuu",
                },
            )
            def state_changed(self, new_state: Any, old_state: Any, reason: Any) -> Any:
                return [new_state, old_state, reason]

        class WifiWirelessIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_DEVICE_WIRELESS_IFACE)

            @_dbus_method(
                dbus_service,
                name="RequestScan",
                annotations={"options": "a{sv}"},
            )
            def request_scan(self, options: Any) -> None:
                st.method_log.append((standin.WIFI_DEV_PATH, "RequestScan"))
                if st.fail_scan:
                    raise dbus_errors.DBusError(
                        "org.freedesktop.NetworkManager.Device.NotAllowed",
                        "Scanning not allowed right now",
                    )

            @_dbus_method(
                dbus_service,
                name="GetAllAccessPoints",
                annotations={"return": "ao"},
            )
            def get_all_access_points(self) -> Any:
                st.method_log.append((standin.WIFI_DEV_PATH, "GetAllAccessPoints"))
                return [ap.path for ap in st.access_points]

            @_dbus_prop(dbus_service, name="Bitrate", sig="u", access=prop_access.READ)
            def bitrate(self) -> Any:
                return st.wifi_bitrate_kbps

            @_dbus_prop(dbus_service, name="ActiveAccessPoint", sig="o", access=prop_access.READ)
            def active_access_point(self) -> Any:
                return st.wifi_active_ap

            @_dbus_prop(dbus_service, name="LastScan", sig="x", access=prop_access.READ)
            def last_scan(self) -> Any:
                return 1000

        class ActiveConnIface(dbus_service.ServiceInterface):
            def __init__(self, *, kind: str) -> None:
                super().__init__(NM_ACTIVE_CONN_IFACE)
                self._kind = kind

            @_dbus_prop(dbus_service, name="Type", sig="s", access=prop_access.READ)
            def conn_type(self) -> Any:
                if self._kind == "wifi":
                    standin._maybe_fail_property(NM_ACTIVE_CONN_IFACE, "Type")
                return "802-3-ethernet" if self._kind == "eth" else "802-11-wireless"

            @_dbus_prop(dbus_service, name="Default", sig="b", access=prop_access.READ)
            def default(self) -> Any:
                if self._kind == "wifi":
                    standin._maybe_fail_property(NM_ACTIVE_CONN_IFACE, "Default")
                if self._kind == "eth":
                    return st.ethernet_up
                if self._kind == "ap":
                    return False
                return (
                    (not st.ethernet_up)
                    and st.active_wifi_uuid is not None
                    and st.wifi_has_default_route
                )

            @_dbus_prop(dbus_service, name="Uuid", sig="s", access=prop_access.READ)
            def conn_uuid(self) -> Any:
                if self._kind == "eth":
                    for rec in st.profiles.values():
                        if rec.settings["connection"]["type"].value == "802-3-ethernet":
                            return rec.uuid
                    return "eth0-uuid"
                if self._kind == "ap":
                    return st.active_ap_uuid or ""
                return st.active_wifi_uuid or ""

            @_dbus_prop(dbus_service, name="Id", sig="s", access=prop_access.READ)
            def conn_id(self) -> Any:
                if self._kind == "eth":
                    return "eth0"
                target_uuid = st.active_ap_uuid if self._kind == "ap" else st.active_wifi_uuid
                rec = standin.find_profile_by_uuid(target_uuid or "")
                if rec is not None:
                    return str(rec.settings["connection"]["id"].value)
                return ""

            @_dbus_prop(dbus_service, name="Connection", sig="o", access=prop_access.READ)
            def connection(self) -> Any:
                if self._kind == "eth":
                    for rec in st.profiles.values():
                        if rec.settings["connection"]["type"].value == "802-3-ethernet":
                            return rec.path
                    return "/"
                target_uuid = st.active_ap_uuid if self._kind == "ap" else st.active_wifi_uuid
                rec = standin.find_profile_by_uuid(target_uuid or "")
                return rec.path if rec is not None else "/"

            @_dbus_prop(dbus_service, name="Devices", sig="ao", access=prop_access.READ)
            def devices(self) -> Any:
                if self._kind == "eth":
                    return [standin.ETH_DEV_PATH]
                return [standin.WIFI_DEV_PATH]

            @_dbus_prop(dbus_service, name="Ip4Config", sig="o", access=prop_access.READ)
            def ip4_config(self) -> Any:
                if self._kind == "eth":
                    return standin.ETH_IP4_PATH if st.ethernet_up else "/"
                if self._kind == "ap":
                    return "/"
                return standin.WIFI_IP4_PATH if st.wifi_ipv4 is not None else "/"

            @_dbus_prop(dbus_service, name="State", sig="u", access=prop_access.READ)
            def state(self) -> Any:
                if self._kind == "wifi":
                    return st.active_wifi_state
                return NM_ACTIVE_CONNECTION_STATE_ACTIVATED

        class ActiveConnWrongStateIface(ActiveConnIface):
            @_dbus_prop(dbus_service, name="State", sig="s", access=prop_access.READ)
            def state(self) -> Any:
                return "oops"

        class Ip4ConfigIface(dbus_service.ServiceInterface):
            def __init__(self, *, kind: str) -> None:
                super().__init__(NM_IP4_CONFIG_IFACE)
                self._kind = kind

            @_dbus_prop(dbus_service, name="AddressData", sig="aa{sv}", access=prop_access.READ)
            def address_data(self) -> Any:
                if self._kind == "wifi":
                    standin._maybe_fail_property(NM_IP4_CONFIG_IFACE, "AddressData")
                addr = st.ethernet_ipv4 if self._kind == "eth" else st.wifi_ipv4
                stale = st.stale_ip4_config
                if self._kind == "wifi" and stale is not None and time.monotonic() < stale[2]:
                    addr = stale[0]
                if not addr:
                    return []
                return [{"address": variant("s", addr), "prefix": variant("u", 24)}]

            @_dbus_prop(dbus_service, name="Gateway", sig="s", access=prop_access.READ)
            def gateway(self) -> Any:
                if self._kind == "eth":
                    return st.ethernet_gateway
                standin._maybe_fail_property(NM_IP4_CONFIG_IFACE, "Gateway")
                stale = st.stale_ip4_config
                if stale is not None and time.monotonic() < stale[2]:
                    return stale[1]
                if st.wifi_gateway is not None:
                    return st.wifi_gateway
                return "192.0.2.1" if st.wifi_has_default_route else ""

        self._nm_iface = NMRootIface()
        self._settings_iface = NMSettingsIface()
        self._wifi_dev_iface = WifiDeviceIface()
        self._wifi_wireless_iface = WifiWirelessIface()

        self._export(NM_OBJECT_PATH, self._nm_iface)
        self._export(NM_SETTINGS_PATH, self._settings_iface)
        self._export(self.ETH_DEV_PATH, EthDeviceIface())
        self._export(self.WIFI_DEV_PATH, self._wifi_dev_iface)
        self._export(self.WIFI_DEV_PATH, self._wifi_wireless_iface)
        self._wifi_active_iface = ActiveConnIface(kind="wifi")
        self._wifi_active_wrong_state_iface = ActiveConnWrongStateIface(kind="wifi")
        self._export(self.ETH_ACTIVE_PATH, ActiveConnIface(kind="eth"))
        self._export(self.WIFI_ACTIVE_PATH, self._wifi_active_iface)
        self._export(self.AP_ACTIVE_PATH, ActiveConnIface(kind="ap"))
        self._export(self.ETH_IP4_PATH, Ip4ConfigIface(kind="eth"))
        self._export(self.WIFI_IP4_PATH, Ip4ConfigIface(kind="wifi"))

    def _export_connection(self, rec: ProfileRecord) -> None:
        standin = self
        st = self.state
        dbus_service = self._dbus_service
        dbus_errors = self._dbus_errors

        class ConnectionIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_CONNECTION_IFACE)

            @_dbus_method(dbus_service, name="GetSettings", annotations={"return": "a{sa{sv}}"})
            def get_settings(self) -> Any:
                st.method_log.append((rec.path, "GetSettings"))
                return {sec: dict(vals) for sec, vals in rec.settings.items()}

            @_dbus_method(
                dbus_service,
                name="GetSecrets",
                annotations={"setting_name": "s", "return": "a{sa{sv}}"},
            )
            def get_secrets(self, setting_name: Any) -> Any:
                st.method_log.append((rec.path, "GetSecrets"))
                return {}

            @_dbus_method(
                dbus_service,
                name="Update",
                annotations={"properties": "a{sa{sv}}"},
            )
            def update(self, properties: Any) -> None:
                st.method_log.append((rec.path, "Update"))
                new_uuid, public_settings, new_psk = _validate_nm_settings(properties, dbus_errors)
                rec.uuid = new_uuid
                rec.settings = public_settings
                if "802-11-wireless-security" not in public_settings:
                    rec.psk = None
                elif new_psk is not None:
                    rec.psk = new_psk
                rec.modified_since_activation = True
                self.updated()

            @_dbus_method(dbus_service, name="Delete", annotations={})
            def delete(self) -> None:
                st.method_log.append((rec.path, "Delete"))
                standin._delete_profile(rec)

            @_dbus_signal(dbus_service, name="Updated", annotations={})
            def updated(self) -> None:
                return None

            @_dbus_signal(dbus_service, name="Removed", annotations={})
            def removed(self) -> None:
                return None

        iface = ConnectionIface()
        self._conn_ifaces[rec.path] = iface
        self._export(rec.path, iface)

    def _export_checkpoint(self, rec: CheckpointRecord) -> None:
        if self._bus is None:
            return
        standin = self
        dbus_service = self._dbus_service
        prop_access = self._dbus_fast.PropertyAccess

        class CheckpointIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_CHECKPOINT_IFACE)

            @_dbus_prop(dbus_service, name="Devices", sig="ao", access=prop_access.READ)
            def devices(self) -> Any:
                standin._maybe_fail_property(NM_CHECKPOINT_IFACE, "Devices")
                return list(rec.devices)

            @_dbus_prop(dbus_service, name="RollbackTimeout", sig="u", access=prop_access.READ)
            def rollback_timeout(self) -> Any:
                return rec.rollback_timeout_s

        iface = CheckpointIface()
        self._checkpoint_ifaces[rec.path] = iface
        self._export(rec.path, iface)

    def _unexport_checkpoint(self, path: str) -> None:
        iface = self._checkpoint_ifaces.pop(path, None)
        if iface is not None:
            self._unexport(path, iface)

    def _delete_profile(self, rec: ProfileRecord) -> None:
        self.state.profiles.pop(rec.path, None)
        if self.state.active_wifi_uuid == rec.uuid:
            self.state.active_wifi_uuid = None
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_UNKNOWN
            self.state.wifi_ipv4 = None
            self.state.wifi_state = NM_DEVICE_STATE_DISCONNECTED
            self.state.wifi_state_reason = (NM_DEVICE_STATE_DISCONNECTED, 0)
        iface = self._conn_ifaces.pop(rec.path, None)
        if iface is not None:
            with contextlib.suppress(Exception):
                iface.removed()
            self._unexport(rec.path, iface)
        if self._settings_iface is not None:
            with contextlib.suppress(Exception):
                self._settings_iface.connection_removed(rec.path)

    def _export_ap(self, ap: AccessPointState) -> None:
        dbus_service = self._dbus_service
        prop_access = self._dbus_fast.PropertyAccess

        class APIface(dbus_service.ServiceInterface):
            def __init__(self) -> None:
                super().__init__(NM_AP_IFACE)

            @_dbus_prop(dbus_service, name="Ssid", sig="ay", access=prop_access.READ)
            def ssid(self) -> Any:
                return ap.ssid

            @_dbus_prop(dbus_service, name="Strength", sig="y", access=prop_access.READ)
            def strength(self) -> Any:
                return ap.strength

            @_dbus_prop(dbus_service, name="Frequency", sig="u", access=prop_access.READ)
            def frequency(self) -> Any:
                return ap.frequency

            @_dbus_prop(dbus_service, name="Flags", sig="u", access=prop_access.READ)
            def flags(self) -> Any:
                return ap.flags

            @_dbus_prop(dbus_service, name="WpaFlags", sig="u", access=prop_access.READ)
            def wpa_flags(self) -> Any:
                return ap.wpa_flags

            @_dbus_prop(dbus_service, name="RsnFlags", sig="u", access=prop_access.READ)
            def rsn_flags(self) -> Any:
                return ap.rsn_flags

        self._export(ap.path, APIface())

    async def _run_activation(self, profile_uuid: str, plan: ActivationPlan) -> None:
        if plan.delay_s > 0:
            await asyncio.sleep(plan.delay_s)
        if plan.hang:
            return
        old_state = self.state.wifi_state
        if plan.succeed:
            self.state.active_wifi_uuid = profile_uuid
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_ACTIVATED
            self.state.wifi_ipv4 = plan.ipv4_address or None
            self.state.wifi_has_default_route = plan.has_default_route
            self.state.wifi_gateway = plan.gateway
            if plan.previous_ip4_config is not None:
                self.state.stale_ip4_config = (
                    *plan.previous_ip4_config,
                    time.monotonic() + plan.ip4_config_lag_s,
                )
            self.state.wifi_state = NM_DEVICE_STATE_ACTIVATED
            self.state.wifi_state_reason = (NM_DEVICE_STATE_ACTIVATED, 0)
            if self._wifi_dev_iface is not None:
                self._wifi_dev_iface.state_changed(NM_DEVICE_STATE_ACTIVATED, old_state, 0)
        else:
            self.state.active_wifi_uuid = None
            self.state.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_UNKNOWN
            self.state.wifi_ipv4 = None
            self.state.wifi_state = NM_DEVICE_STATE_FAILED
            self.state.wifi_state_reason = (NM_DEVICE_STATE_FAILED, plan.fail_reason)
            if self._wifi_dev_iface is not None:
                self._wifi_dev_iface.state_changed(
                    NM_DEVICE_STATE_FAILED, old_state, plan.fail_reason
                )
            # Real NetworkManager 1.52 leaves FAILED (120) for DISCONNECTED (30) almost at once.
            await asyncio.sleep(0.02)
            if self.state.wifi_state == NM_DEVICE_STATE_FAILED:
                self.state.wifi_state = NM_DEVICE_STATE_DISCONNECTED
                self.state.wifi_state_reason = (
                    NM_DEVICE_STATE_DISCONNECTED,
                    NM_DEVICE_STATE_REASON_NONE,
                )
                if self._wifi_dev_iface is not None:
                    self._wifi_dev_iface.state_changed(
                        NM_DEVICE_STATE_DISCONNECTED,
                        NM_DEVICE_STATE_FAILED,
                        NM_DEVICE_STATE_REASON_NONE,
                    )

    async def _checkpoint_timer(self, cp_path: str, delay_s: float) -> None:
        await asyncio.sleep(delay_s)
        rec = self.state.checkpoints.pop(cp_path, None)
        if rec is not None:
            self._unexport_checkpoint(cp_path)
            self._apply_rollback(rec, auto=True)

    def _apply_rollback(self, rec: CheckpointRecord, *, auto: bool) -> dict[str, int]:
        st = self.state
        previous = next(
            (p for p in st.profiles.values() if p.uuid == rec.previous_active_wifi_uuid), None
        )
        if self.WIFI_DEV_PATH in rec.devices:
            st.wireless_enabled = rec.previous_wifi_enabled
            switched = st.active_wifi_uuid != rec.previous_active_wifi_uuid
            st.active_wifi_uuid = rec.previous_active_wifi_uuid
            st.active_wifi_state = (
                NM_ACTIVE_CONNECTION_STATE_ACTIVATED
                if rec.previous_active_wifi_uuid is not None
                else NM_ACTIVE_CONNECTION_STATE_UNKNOWN
            )
            st.wifi_state = rec.previous_wifi_state
            st.wifi_state_reason = (rec.previous_wifi_state, 0)
            st.wifi_has_default_route = rec.previous_wifi_has_default_route
            st.wifi_gateway = rec.previous_wifi_gateway
            if st.active_wifi_uuid is not None and st.wifi_ipv4 is None:
                st.wifi_ipv4 = "192.0.2.55"
            elif st.active_wifi_uuid is None:
                st.wifi_ipv4 = None
            if switched and previous is not None and previous.modified_since_activation:
                # Real NetworkManager 1.52 restores what was active with the settings of that
                # activation, finds the stored profile changed ("The connection was modified
                # since activation"), fails with no-secrets and does not try again by itself.
                st.active_wifi_uuid = None
                st.active_wifi_state = NM_ACTIVE_CONNECTION_STATE_UNKNOWN
                st.wifi_ipv4 = None
                st.wifi_state = NM_DEVICE_STATE_DISCONNECTED
                st.wifi_state_reason = (NM_DEVICE_STATE_DISCONNECTED, NM_DEVICE_STATE_REASON_NONE)
        if rec.flags & NM_CHECKPOINT_FLAG_DELETE_NEW_CONNECTIONS:
            for prof in list(st.profiles.values()):
                if prof.uuid not in rec.existing_profile_uuids:
                    self._delete_profile(prof)
        st.checkpoints_rolled_back.append(rec.path)
        if auto:
            st.auto_rolled_back.append(rec.path)
        return dict.fromkeys(rec.devices, 0)
