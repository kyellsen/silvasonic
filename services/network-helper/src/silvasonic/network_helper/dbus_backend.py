"""D-Bus NetworkManager backend for the host network helper (ADR-0048).

Talks directly to NetworkManager over the system D-Bus — never via ``nmcli``
subprocesses — so Wi-Fi passwords never appear in ``/proc`` or command lines.
All secrets are written as system-owned (``psk-flags = 0``) and never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any, Final, Literal, Protocol

import structlog
from pydantic import SecretStr
from silvasonic.core.paths import network_helper_dir
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import (
    BackendInternalError,
    NetworkManagerUnavailableError,
    ProfileNotFoundError,
    RadioState,
    TrialFailureReason,
    TrialResult,
)

log = structlog.get_logger()

# --- NetworkManager D-Bus coordinates --------------------------------------------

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

# --- NetworkManager enum / bitflag constants -------------------------------------

NM_DEVICE_TYPE_ETHERNET: Final = 1
NM_DEVICE_TYPE_WIFI: Final = 2

NM_ACTIVE_CONNECTION_STATE_ACTIVATING: Final = 1
NM_ACTIVE_CONNECTION_STATE_ACTIVATED: Final = 2

NM_DEVICE_STATE_ACTIVATED: Final = 100
NM_DEVICE_STATE_FAILED: Final = 120
NM_DEVICE_STATE_DISCONNECTED: Final = 30

NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE: Final = 5
NM_DEVICE_STATE_REASON_NO_SECRETS: Final = 7
NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT: Final = 8
NM_DEVICE_STATE_REASON_DHCP_START_FAILED: Final = 15
NM_DEVICE_STATE_REASON_DHCP_ERROR: Final = 16
NM_DEVICE_STATE_REASON_DHCP_FAILED: Final = 17
NM_DEVICE_STATE_REASON_SSID_NOT_FOUND: Final = 53

NM_CHECKPOINT_CREATE_FLAG_NONE: Final = 0x00
NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS: Final = 0x02

NM_METERED_YES: Final = 1
NM_METERED_GUESS_YES: Final = 3

NM_802_11_AP_FLAGS_PRIVACY: Final = 0x01
NM_802_11_AP_SEC_KEY_MGMT_PSK: Final = 0x100
NM_802_11_AP_SEC_KEY_MGMT_802_1X: Final = 0x200
NM_802_11_AP_SEC_KEY_MGMT_SAE: Final = 0x400

_COUNTRY_RE: Final = re.compile(r"^[A-Z]{2}$")
_POLL_INTERVAL_S: Final = 0.5
#: How long a gateway has to stand in ``IP4Config`` before it counts as the new network's. The
#: object belongs to the device and shows the network before for up to 0.3 s after ``ACTIVATED``.
_IP4_CONFIG_SETTLE_S: Final = 1.0
#: Maximum time to wait for any single NetworkManager D-Bus call (seconds).
DEFAULT_DBUS_CALL_TIMEOUT_S: Final[float] = 10.0

#: Exact NetworkManager 1.52 D-Bus Variant signatures for profile settings.
_NM_SETTING_SIGNATURES: Final[dict[tuple[str, str], str]] = {
    ("connection", "id"): "s",
    ("connection", "uuid"): "s",
    ("connection", "type"): "s",
    ("connection", "autoconnect"): "b",
    ("connection", "autoconnect-priority"): "i",
    ("connection", "timestamp"): "t",
    ("802-11-wireless", "ssid"): "ay",
    ("802-11-wireless", "mode"): "s",
    ("802-11-wireless", "hidden"): "b",
    ("802-11-wireless-security", "key-mgmt"): "s",
    ("802-11-wireless-security", "psk"): "s",
    ("802-11-wireless-security", "psk-flags"): "u",
    ("ipv4", "method"): "s",
    ("ipv6", "method"): "s",
}

_UNAVAILABLE_DBUS_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
        "org.freedesktop.DBus.Error.NoReply",
        "org.freedesktop.DBus.Error.Disconnected",
    }
)

_VANISHED_DBUS_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "org.freedesktop.DBus.Error.UnknownObject",
        "org.freedesktop.DBus.Error.UnknownInterface",
        "org.freedesktop.DBus.Error.UnknownMethod",
        "org.freedesktop.DBus.Error.UnknownProperty",
    }
)


def _is_vanished_object_error(exc: Exception) -> bool:
    """Return True iff ``exc`` indicates a D-Bus object or interface no longer exists."""
    if type(exc).__name__ == "InterfaceNotFoundError":
        return True
    err_type = getattr(exc, "type", None)
    return isinstance(err_type, str) and err_type in _VANISHED_DBUS_ERRORS


def _is_dbus_variant(value: object) -> bool:
    """Return True if ``value`` looks like a ``dbus_fast.Variant``."""
    return hasattr(value, "value") and hasattr(value, "signature")


def unwrap_dbus_value(value: Any) -> Any:
    """Recursively unwrap ``dbus_fast.Variant`` containers to plain Python values."""
    if _is_dbus_variant(value):
        return unwrap_dbus_value(value.value)
    if isinstance(value, dict):
        return {k: unwrap_dbus_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap_dbus_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(unwrap_dbus_value(item) for item in value)
    return value


def _infer_variant_signature(section: str, key: str, value: Any) -> str:
    """Return the NetworkManager 1.52 D-Bus signature for ``(section, key)``."""
    explicit = _NM_SETTING_SIGNATURES.get((section, key))
    if explicit is not None:
        return explicit
    if isinstance(value, bool):
        return "b"
    if isinstance(value, int):
        return "i"
    if isinstance(value, (bytes, bytearray)):
        return "ay"
    if isinstance(value, str):
        return "s"
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return "as"
    msg = f"Cannot infer D-Bus Variant signature for {section}.{key} ({type(value).__name__})"
    raise TypeError(msg)


def marshal_nm_settings(
    settings: Mapping[str, Mapping[str, Any]],
    variant_cls: Any,
) -> dict[str, dict[str, Any]]:
    """Convert a NetworkManager settings dict into ``a{sa{sv}}`` using ``variant_cls``.

    Values that are already ``Variant`` instances (for example, untouched
    properties preserved from ``GetSettings``) are kept verbatim so their
    original D-Bus signatures are never altered.
    """
    marshalled: dict[str, dict[str, Any]] = {}
    for section, values in settings.items():
        sec_out: dict[str, Any] = {}
        for key, raw_val in values.items():
            if _is_dbus_variant(raw_val):
                sec_out[key] = raw_val
            else:
                sig = _infer_variant_signature(section, key, raw_val)
                val = bytes(raw_val) if sig == "ay" and isinstance(raw_val, bytearray) else raw_val
                sec_out[key] = variant_cls(sig, val)
        marshalled[section] = sec_out
    return marshalled


# --- Pure translation helpers (100 % unit-testable) ------------------------------


def decode_ssid(raw: bytes | bytearray | Sequence[int] | str) -> str:
    """Decode a NetworkManager SSID byte array to UTF-8, replacing invalid bytes with U+FFFD."""
    if isinstance(raw, str):
        return raw
    data = bytes(raw)
    return data.decode("utf-8", errors="replace")


def frequency_to_band(freq_mhz: int) -> str:
    """Map an 802.11 channel frequency in MHz to the contract's ``WifiBand`` enum."""
    if 2400 <= freq_mhz <= 2500:
        return "2.4ghz"
    if 4900 <= freq_mhz <= 5900:
        return "5ghz"
    if 5925 <= freq_mhz <= 7125:
        return "6ghz"
    return "5ghz" if freq_mhz > 2500 else "2.4ghz"


def classify_ap_security(flags: int, wpa_flags: int, rsn_flags: int) -> str:
    """Classify an access point's security flags into ``WifiSecurity``."""
    combined = wpa_flags | rsn_flags
    if combined & NM_802_11_AP_SEC_KEY_MGMT_802_1X:
        return "enterprise"
    if combined & (NM_802_11_AP_SEC_KEY_MGMT_PSK | NM_802_11_AP_SEC_KEY_MGMT_SAE):
        return "personal"
    if (flags & NM_802_11_AP_FLAGS_PRIVACY) or combined:
        return "other"
    return "open"


def is_valid_ipv4_gateway(raw: object) -> bool:
    """Return True iff ``raw`` is a non-zero IPv4 gateway address string."""
    if not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not cleaned:
        return False
    try:
        addr = IPv4Address(cleaned)
    except ValueError:
        return False
    return not addr.is_unspecified


def is_device_metered(value: object) -> bool:
    """Return True iff NetworkManager's ``Device.Metered`` is YES (1) or GUESS_YES (3)."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value in (NM_METERED_YES, NM_METERED_GUESS_YES)
    )


def normalize_country(raw: str | None) -> str | None:
    """Normalize an OS regulatory country code; ``"00"`` or blank becomes ``None``."""
    if raw is None:
        return None
    cleaned = raw.strip().upper()
    if not cleaned or cleaned == "00":
        return None
    return cleaned if _COUNTRY_RE.fullmatch(cleaned) else None


def is_wifi_client_profile(settings: Mapping[str, Mapping[str, Any]]) -> bool:
    """Return True iff ``settings`` represents a Wi-Fi client (infrastructure) profile.

    Refuses Ethernet, VPN, bridge, and setup AP (``mode="ap"``) profiles.
    """
    conn = settings.get("connection")
    if not isinstance(conn, Mapping) or unwrap_dbus_value(conn.get("type")) != "802-11-wireless":
        return False
    wireless = settings.get("802-11-wireless")
    if not isinstance(wireless, Mapping):
        return False
    mode = unwrap_dbus_value(wireless.get("mode"))
    return mode in (None, "", "infrastructure")


def profile_has_password(settings: Mapping[str, Mapping[str, Any]]) -> bool:
    """Return True iff the NetworkManager profile carries a Wi-Fi security section."""
    sec = settings.get("802-11-wireless-security")
    if not isinstance(sec, Mapping):
        return False
    key_mgmt = unwrap_dbus_value(sec.get("key-mgmt"))
    return bool(key_mgmt) and key_mgmt != "none"


def build_wifi_profile_settings(
    *,
    ssid: str,
    password: SecretStr | None,
    hidden: bool,
    priority: int,
    profile_uuid: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build a NetworkManager ``a{sa{sv}}`` settings dictionary for a Wi-Fi client profile.

    When ``password`` is provided, it is placed in ``802-11-wireless-security``
    with ``key-mgmt = "wpa-psk"`` and ``psk-flags = 0`` (system-owned secret
    stored in NetworkManager's root-only keyfile, ADR-0048 §2.3).
    """
    conn_uuid = profile_uuid or str(uuid.uuid4())
    settings: dict[str, dict[str, Any]] = {
        "connection": {
            "id": ssid,
            "uuid": conn_uuid,
            "type": "802-11-wireless",
            "autoconnect": True,
            "autoconnect-priority": priority,
        },
        "802-11-wireless": {
            "ssid": ssid.encode("utf-8"),
            "mode": "infrastructure",
            "hidden": hidden,
        },
        "ipv4": {"method": "auto"},
        "ipv6": {"method": "auto"},
    }
    if password is not None:
        settings["802-11-wireless-security"] = {
            "key-mgmt": "wpa-psk",
            "psk": password.get_secret_value(),
            "psk-flags": 0,
        }
    return settings


def build_replacement_wifi_profile_settings(
    source_settings: Mapping[str, Mapping[str, Any]],
    *,
    profile_uuid: str,
    password: SecretStr | None,
    hidden: bool | None,
    priority: int | None,
) -> dict[str, dict[str, Any]]:
    """Build replacement settings copied from ``source_settings`` for a password-change trial.

    Preserves every stored setting (and untouched D-Bus ``Variant`` types), assigns
    a new UUID, replaces or removes ``802-11-wireless-security``, applies explicit
    ``priority``/``hidden`` overrides, and removes NetworkManager-managed metadata
    (``connection.timestamp``, ``802-11-wireless.seen-bssids``) and ``802-1x``.
    """
    copied: dict[str, dict[str, Any]] = {
        section: dict(values) for section, values in source_settings.items()
    }
    conn = copied.setdefault("connection", {})
    conn["uuid"] = profile_uuid
    conn.pop("timestamp", None)
    if priority is not None:
        conn["autoconnect-priority"] = priority

    wireless = copied.setdefault("802-11-wireless", {})
    wireless.pop("seen-bssids", None)
    if hidden is not None:
        wireless["hidden"] = hidden

    copied.pop("802-1x", None)
    if password is None:
        copied.pop("802-11-wireless-security", None)
    else:
        copied["802-11-wireless-security"] = {
            "key-mgmt": "wpa-psk",
            "psk": password.get_secret_value(),
            "psk-flags": 0,
        }
    return copied


def map_failure_reason(nm_reason: int) -> str:
    """Map a NetworkManager device state reason code to a ``WifiTrial.reason`` value."""
    if nm_reason in (
        NM_DEVICE_STATE_REASON_NO_SECRETS,
        NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT,
    ):
        return "wrong_password"
    if nm_reason == NM_DEVICE_STATE_REASON_SSID_NOT_FOUND:
        return "not_in_reach"
    if nm_reason in (
        NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE,
        NM_DEVICE_STATE_REASON_DHCP_START_FAILED,
        NM_DEVICE_STATE_REASON_DHCP_ERROR,
        NM_DEVICE_STATE_REASON_DHCP_FAILED,
    ):
        return "no_address"
    return "timeout"


# --- Regulatory country storage abstraction --------------------------------------


class CountryStore(Protocol):
    """Reads and writes the host's Wi-Fi regulatory country outside NetworkManager."""

    async def get_country(self) -> str | None:
        """Read the current regulatory country, or ``None`` if unset (``00``)."""
        ...

    async def set_country(self, country: str) -> None:
        """Persist the regulatory country (ISO 3166-1 alpha-2)."""
        ...


@dataclass(slots=True)
class FileCountryStore:
    """Simple file-backed regulatory country store (e.g. ``/etc/silvasonic/wifi-country``)."""

    path: Path = field(default_factory=lambda: network_helper_dir() / "wifi-country")

    async def get_country(self) -> str | None:
        """Read the country code from disk if present."""
        if not self.path.exists():
            return None
        try:
            return normalize_country(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            log.warning("network_helper.country_load_failed", error=type(exc).__name__)
            return None

    async def set_country(self, country: str) -> None:
        """Write the normalized country code atomically to disk."""
        normalized = normalize_country(country)
        if normalized is None:
            raise BackendInternalError("Invalid regulatory country code")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(f"{normalized}\n", encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise


# --- Async D-Bus transport protocol ----------------------------------------------


class AsyncDBusClient(Protocol):
    """Minimal async D-Bus transport used by :class:`DBusNetworkManagerBackend`."""

    async def call_method(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        method: str,
        *args: Any,
    ) -> Any:
        """Invoke a D-Bus method and return its unpacked result."""
        ...

    async def get_property(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        prop: str,
    ) -> Any:
        """Read a single D-Bus property."""
        ...

    async def set_property(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        prop: str,
        value: Any,
    ) -> None:
        """Write a single D-Bus property."""
        ...

    async def get_all_properties(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
    ) -> dict[str, Any]:
        """Read all properties on ``interface``."""
        ...


class SystemDBusClient:
    """Runtime adapter for the host system D-Bus using ``dbus_fast`` if installed.

    Silvasonic's core workspace does not require a D-Bus wheel on developer
    machines.  On a station host, ``dbus-fast`` is installed in the host
    environment; when absent, every call raises
    :class:`NetworkManagerUnavailableError` cleanly.
    """

    def __init__(self, *, call_timeout_s: float = DEFAULT_DBUS_CALL_TIMEOUT_S) -> None:
        """Initialize a lazily connected system bus client."""
        self._bus: Any | None = None
        self._call_timeout_s = call_timeout_s

    async def _connect(self) -> Any:
        if self._bus is not None and getattr(self._bus, "connected", True):
            return self._bus
        self._bus = None
        try:
            aio = importlib.import_module("dbus_fast.aio")
            constants = importlib.import_module("dbus_fast.constants")
            async with asyncio.timeout(self._call_timeout_s):
                self._bus = await aio.MessageBus(bus_type=constants.BusType.SYSTEM).connect()
            return self._bus
        except Exception as exc:
            raise NetworkManagerUnavailableError(
                "System D-Bus is not available on this host"
            ) from exc

    def _handle_bus_error(self, exc: Exception) -> None:
        if self._bus is not None and not getattr(self._bus, "connected", True):
            self._bus = None
        err_type = getattr(exc, "type", None)
        if (
            isinstance(exc, (EOFError, OSError, TimeoutError))
            or err_type in _UNAVAILABLE_DBUS_ERRORS
        ):
            raise NetworkManagerUnavailableError() from exc

    async def _interface(self, bus_name: str, object_path: str, interface: str) -> Any:
        bus = await self._connect()
        try:
            async with asyncio.timeout(self._call_timeout_s):
                introspection = await bus.introspect(bus_name, object_path)
            proxy = bus.get_proxy_object(bus_name, object_path, introspection)
            return proxy.get_interface(interface)
        except Exception as exc:
            self._handle_bus_error(exc)
            raise

    async def call_method(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        method: str,
        *args: Any,
    ) -> Any:
        """Invoke a NetworkManager D-Bus method."""
        call_args = list(args)
        if (
            call_args
            and isinstance(call_args[0], Mapping)
            and (
                (interface == NM_SETTINGS_IFACE and method == "AddConnection")
                or (interface == NM_CONNECTION_IFACE and method == "Update")
            )
        ):
            dbus_fast = importlib.import_module("dbus_fast")
            call_args[0] = marshal_nm_settings(call_args[0], dbus_fast.Variant)

        iface = await self._interface(bus_name, object_path, interface)
        fn_name = _dbus_to_snake(method)
        fn = getattr(iface, f"call_{fn_name}")
        try:
            async with asyncio.timeout(self._call_timeout_s):
                return await fn(*call_args)
        except Exception as exc:
            self._handle_bus_error(exc)
            raise

    async def get_property(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        prop: str,
    ) -> Any:
        """Read a NetworkManager D-Bus property."""
        iface = await self._interface(bus_name, object_path, interface)
        getter = getattr(iface, f"get_{_dbus_to_snake(prop)}")
        try:
            async with asyncio.timeout(self._call_timeout_s):
                return unwrap_dbus_value(await getter())
        except Exception as exc:
            self._handle_bus_error(exc)
            raise

    async def set_property(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        prop: str,
        value: Any,
    ) -> None:
        """Write a NetworkManager D-Bus property."""
        iface = await self._interface(bus_name, object_path, interface)
        setter = getattr(iface, f"set_{_dbus_to_snake(prop)}")
        try:
            async with asyncio.timeout(self._call_timeout_s):
                await setter(value)
        except Exception as exc:
            self._handle_bus_error(exc)
            raise

    async def get_all_properties(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
    ) -> dict[str, Any]:
        """Read all properties on a D-Bus interface, recursively unwrapping Variants."""
        props_iface = await self._interface(
            bus_name, object_path, "org.freedesktop.DBus.Properties"
        )
        try:
            async with asyncio.timeout(self._call_timeout_s):
                raw: dict[str, Any] = await props_iface.call_get_all(interface)
        except Exception as exc:
            self._handle_bus_error(exc)
            raise
        return {k: unwrap_dbus_value(v) for k, v in raw.items()}

    async def subscribe_signal(
        self,
        bus_name: str,
        object_path: str,
        interface: str,
        signal_name: str,
        callback: Callable[..., None],
    ) -> Callable[[], None]:
        """Subscribe to a D-Bus signal and return an idempotent unsubscribe callback."""
        iface = await self._interface(bus_name, object_path, interface)
        snake = _dbus_to_snake(signal_name)
        on_fn = getattr(iface, f"on_{snake}")
        off_fn = getattr(iface, f"off_{snake}")
        on_fn(callback)
        unsubscribed = False

        def _unsubscribe() -> None:
            nonlocal unsubscribed
            if unsubscribed:
                return
            unsubscribed = True
            with contextlib.suppress(Exception):
                off_fn(callback)

        return _unsubscribe


def _dbus_to_snake(name: str) -> str:
    """Convert D-Bus PascalCase method/property names to snake_case."""
    step1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step1).lower()


# --- Concrete NetworkManager D-Bus backend ---------------------------------------


class DBusNetworkManagerBackend:
    """NetworkManager backend talking over D-Bus via :class:`AsyncDBusClient`."""

    def __init__(
        self,
        dbus: AsyncDBusClient | None = None,
        country_store: CountryStore | None = None,
        *,
        call_timeout_s: float = DEFAULT_DBUS_CALL_TIMEOUT_S,
    ) -> None:
        """Create a D-Bus NetworkManager backend."""
        self._dbus: AsyncDBusClient = (
            dbus if dbus is not None else SystemDBusClient(call_timeout_s=call_timeout_s)
        )
        self._country_store: CountryStore = (
            country_store if country_store is not None else FileCountryStore()
        )
        self._state_events: list[tuple[int, int, int]] = []
        self._state_wake: asyncio.Event | None = None
        self._state_unsub: Callable[[], None] | None = None

    def _clear_state_listener(self) -> None:
        if self._state_unsub is not None:
            self._state_unsub()
            self._state_unsub = None
        self._state_wake = None
        self._state_events.clear()

    async def _attach_state_listener(self, wifi_dev: str) -> None:
        subscribe = getattr(self._dbus, "subscribe_signal", None)
        if subscribe is None:
            return
        wake = asyncio.Event()
        events: list[tuple[int, int, int]] = []

        def _on_state_changed(new_state: int, old_state: int, reason: int) -> None:
            events.append((int(new_state), int(old_state), int(reason)))
            wake.set()

        try:
            unsub = await subscribe(
                NM_BUS_NAME, wifi_dev, NM_DEVICE_IFACE, "StateChanged", _on_state_changed
            )
        except Exception:
            return
        self._state_events = events
        self._state_wake = wake
        self._state_unsub = unsub

    async def _find_wifi_device(self) -> str | None:
        """Return the D-Bus object path of the first Wi-Fi device, or ``None``."""
        try:
            devices: list[str] = await self._dbus.call_method(
                NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "GetDevices"
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise NetworkManagerUnavailableError() from exc

        for dev_path in devices:
            try:
                dev_type = await self._dbus.get_property(
                    NM_BUS_NAME, dev_path, NM_DEVICE_IFACE, "DeviceType"
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Device vanished between GetDevices and read
                raise
            if dev_type == NM_DEVICE_TYPE_WIFI:
                return dev_path
        return None

    async def _find_connection_path(self, network_id: str) -> tuple[str, dict[str, dict[str, Any]]]:
        """Find the D-Bus path and settings of a Wi-Fi client profile by UUID."""
        try:
            paths: list[str] = await self._dbus.call_method(
                NM_BUS_NAME, NM_SETTINGS_PATH, NM_SETTINGS_IFACE, "ListConnections"
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise NetworkManagerUnavailableError() from exc

        for path in paths:
            try:
                settings: dict[str, dict[str, Any]] = await self._dbus.call_method(
                    NM_BUS_NAME, path, NM_CONNECTION_IFACE, "GetSettings"
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Profile vanished between ListConnections and GetSettings
                raise
            if not is_wifi_client_profile(settings):
                continue
            if unwrap_dbus_value(settings.get("connection", {}).get("uuid")) == network_id:
                return path, settings
        raise ProfileNotFoundError()

    async def _active_wifi_connection(
        self, network_id: str | None = None
    ) -> tuple[str, bool, str] | None:
        """Return ``(uuid, is_default, ip4_config_path)`` of an activated Wi-Fi connection."""
        active_paths: list[str] = await self._dbus.get_property(
            NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "ActiveConnections"
        )
        for active_path in active_paths:
            try:
                props = await self._dbus.get_all_properties(
                    NM_BUS_NAME, active_path, NM_ACTIVE_CONN_IFACE
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Active connection vanished between ActiveConnections and read
                raise
            if props.get("Type") != "802-11-wireless":
                continue
            state = props.get("State", NM_ACTIVE_CONNECTION_STATE_ACTIVATED)
            if int(state) != NM_ACTIVE_CONNECTION_STATE_ACTIVATED:
                continue
            conn_uuid = props.get("Uuid")
            if not isinstance(conn_uuid, str) or not conn_uuid:
                continue
            if network_id is not None and conn_uuid != network_id:
                continue
            return (
                conn_uuid,
                bool(props.get("Default", False)),
                str(props.get("Ip4Config", "/")),
            )
        return None

    async def _active_wifi_uuid(self) -> str | None:
        """Return the UUID of the currently activated Wi-Fi client connection, if any."""
        active = await self._active_wifi_connection()
        return active[0] if active is not None else None

    async def get_radio_state(self) -> RadioState:
        """Read uplink, Wi-Fi radio, active Wi-Fi link, and Ethernet link status."""
        try:
            nm_props = await self._dbus.get_all_properties(NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE)
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise NetworkManagerUnavailableError() from exc

        wifi_enabled = bool(nm_props.get("WirelessEnabled", False))
        country = await self._country_store.get_country()
        active_paths: list[str] = list(nm_props.get("ActiveConnections", []))

        uplink: network.NetworkUplink | None = None
        wifi_link: network.WifiLink | None = None
        ethernet_up = False
        access_point_open = False
        wifi_connected_or_connecting = False

        for active_path in active_paths:
            try:
                props = await self._dbus.get_all_properties(
                    NM_BUS_NAME, active_path, NM_ACTIVE_CONN_IFACE
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Active connection vanished while reading status
                raise
            conn_state = int(props.get("State", NM_ACTIVE_CONNECTION_STATE_ACTIVATED))
            conn_type = str(props.get("Type", ""))

            if conn_type == "802-11-wireless" and conn_state in (
                NM_ACTIVE_CONNECTION_STATE_ACTIVATING,
                NM_ACTIVE_CONNECTION_STATE_ACTIVATED,
            ):
                conn_path = str(props.get("Connection", "/"))
                mode = await self._read_connection_mode(conn_path)
                if mode == "ap":
                    if conn_state == NM_ACTIVE_CONNECTION_STATE_ACTIVATED:
                        access_point_open = True
                    continue
                wifi_connected_or_connecting = True
                if conn_state != NM_ACTIVE_CONNECTION_STATE_ACTIVATED:
                    continue
                is_default = bool(props.get("Default", False))
                conn_uuid = str(props.get("Uuid", ""))
                ip4_path = str(props.get("Ip4Config", "/"))
                device_paths = list(props.get("Devices", []))
                ipv4 = await self._read_ipv4(ip4_path)
                ssid, signal_pct, band, bitrate = await self._read_wifi_link_metrics(device_paths)
                wifi_link = network.WifiLink(
                    network_id=conn_uuid,
                    ssid=ssid or str(props.get("Id", "")),
                    connected_at=None,
                    signal_percent=signal_pct,
                    band=band,
                    link_rate_bits_per_s=bitrate,
                )
                if is_default:
                    metered = await self._read_devices_metered(device_paths)
                    uplink = network.NetworkUplink(
                        type="wifi",
                        connected_at=None,
                        ipv4_address=ipv4,
                        metered=metered,
                    )
            elif (
                conn_type == "802-3-ethernet" and conn_state == NM_ACTIVE_CONNECTION_STATE_ACTIVATED
            ):
                ethernet_up = True
                is_default = bool(props.get("Default", False))
                if is_default:
                    ip4_path = str(props.get("Ip4Config", "/"))
                    ipv4 = await self._read_ipv4(ip4_path)
                    metered = await self._read_devices_metered(list(props.get("Devices", [])))
                    uplink = network.NetworkUplink(
                        type="ethernet",
                        connected_at=None,
                        ipv4_address=ipv4,
                        metered=metered,
                    )

        radio = network.WifiRadio(
            enabled=wifi_enabled,
            country=country,
            access_point_open=access_point_open,
            link=wifi_link if wifi_enabled else None,
        )
        return RadioState(
            uplink=uplink,
            wifi=radio,
            ethernet_up=ethernet_up,
            wifi_connected_or_connecting=wifi_enabled and wifi_connected_or_connecting,
        )

    async def _read_ipv4_and_gateway(self, ip4_path: str) -> tuple[IPv4Address | None, bool]:
        if not ip4_path or ip4_path == "/":
            return None, False
        try:
            props = await self._dbus.get_all_properties(NM_BUS_NAME, ip4_path, NM_IP4_CONFIG_IFACE)
        except Exception as exc:
            if _is_vanished_object_error(exc):
                return None, False
            raise
        addr: IPv4Address | None = None
        addr_data = props.get("AddressData", [])
        if isinstance(addr_data, list) and addr_data:
            first = addr_data[0]
            if isinstance(first, Mapping) and isinstance(first.get("address"), str):
                with contextlib.suppress(ValueError):
                    addr = IPv4Address(first["address"])
        has_gateway = is_valid_ipv4_gateway(props.get("Gateway"))
        return addr, has_gateway

    async def _read_ipv4(self, ip4_path: str) -> IPv4Address | None:
        addr, _ = await self._read_ipv4_and_gateway(ip4_path)
        return addr

    async def _read_devices_metered(self, device_paths: Sequence[str]) -> bool:
        """Return True iff any device in ``device_paths`` reports metered yes/guess-yes."""
        for dev_path in device_paths:
            try:
                metered = await self._dbus.get_property(
                    NM_BUS_NAME, dev_path, NM_DEVICE_IFACE, "Metered"
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue
                raise
            if is_device_metered(metered):
                return True
        return False

    async def _read_connection_mode(self, conn_path: str) -> str:
        if not conn_path or conn_path == "/":
            return "infrastructure"
        try:
            settings: dict[str, dict[str, Any]] = await self._dbus.call_method(
                NM_BUS_NAME, conn_path, NM_CONNECTION_IFACE, "GetSettings"
            )
        except Exception as exc:
            if _is_vanished_object_error(exc):
                return "infrastructure"
            raise
        raw_mode = unwrap_dbus_value(settings.get("802-11-wireless", {}).get("mode"))
        return str(raw_mode) if raw_mode is not None else "infrastructure"

    async def _read_wifi_link_metrics(
        self, device_paths: Sequence[str]
    ) -> tuple[str, int | None, str | None, int | None]:
        for dev_path in device_paths:
            try:
                props = await self._dbus.get_all_properties(
                    NM_BUS_NAME, dev_path, NM_DEVICE_WIRELESS_IFACE
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue
                raise
            bitrate_kbps = props.get("Bitrate")
            bitrate_bps = int(bitrate_kbps) * 1000 if isinstance(bitrate_kbps, int) else None
            ap_path = str(props.get("ActiveAccessPoint", "/"))
            if ap_path and ap_path != "/":
                try:
                    ap_props = await self._dbus.get_all_properties(
                        NM_BUS_NAME, ap_path, NM_AP_IFACE
                    )
                except Exception as exc:
                    if _is_vanished_object_error(exc):
                        return "", None, None, bitrate_bps
                    raise
                ssid = decode_ssid(ap_props.get("Ssid", b""))
                strength = ap_props.get("Strength")
                signal_pct = max(0, min(100, int(strength))) if isinstance(strength, int) else None
                freq = ap_props.get("Frequency")
                band = frequency_to_band(int(freq)) if isinstance(freq, int) else None
                return ssid, signal_pct, band, bitrate_bps
            return "", None, None, bitrate_bps
        return "", None, None, None

    async def set_wifi_enabled(self, enabled: bool) -> None:
        """Toggle ``WirelessEnabled`` on NetworkManager."""
        try:
            await self._dbus.set_property(
                NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "WirelessEnabled", enabled
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise NetworkManagerUnavailableError() from exc

    async def set_wifi_country(self, country: str) -> None:
        """Persist the Wi-Fi regulatory country."""
        await self._country_store.set_country(country)

    async def scan_wifi(self) -> list[network.VisibleWifiNetwork]:
        """Request a scan on the Wi-Fi device and return visible non-hidden APs."""
        wifi_dev = await self._find_wifi_device()
        if wifi_dev is None:
            raise BackendInternalError("No Wi-Fi device available")
        try:
            await self._dbus.call_method(
                NM_BUS_NAME, wifi_dev, NM_DEVICE_WIRELESS_IFACE, "RequestScan", {}
            )
            ap_paths: list[str] = await self._dbus.call_method(
                NM_BUS_NAME, wifi_dev, NM_DEVICE_WIRELESS_IFACE, "GetAllAccessPoints"
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("The scan did not finish") from exc

        known_ssids = {p.ssid for p in await self.list_wifi_profiles()}
        best_by_ssid: dict[str, network.VisibleWifiNetwork] = {}
        for ap_path in ap_paths:
            try:
                ap = await self._dbus.get_all_properties(NM_BUS_NAME, ap_path, NM_AP_IFACE)
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Access point vanished between GetAllAccessPoints and read
                raise
            ssid = decode_ssid(ap.get("Ssid", b""))
            if not ssid:
                continue  # hidden AP omitted (ADR-0048)
            strength = max(0, min(100, int(ap.get("Strength", 0))))
            freq = int(ap.get("Frequency", 2412))
            sec = classify_ap_security(
                int(ap.get("Flags", 0)),
                int(ap.get("WpaFlags", 0)),
                int(ap.get("RsnFlags", 0)),
            )
            candidate = network.VisibleWifiNetwork(
                ssid=ssid,
                signal_percent=strength,
                band=frequency_to_band(freq),
                security=sec,
                known=ssid in known_ssids,
            )
            prev = best_by_ssid.get(ssid)
            if prev is None or candidate.signal_percent > prev.signal_percent:
                best_by_ssid[ssid] = candidate
        return sorted(best_by_ssid.values(), key=lambda item: item.signal_percent, reverse=True)

    async def _wifi_client_settings(self) -> list[dict[str, dict[str, Any]]]:
        """Read the stored settings of every Wi-Fi client profile."""
        try:
            paths: list[str] = await self._dbus.call_method(
                NM_BUS_NAME, NM_SETTINGS_PATH, NM_SETTINGS_IFACE, "ListConnections"
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise NetworkManagerUnavailableError() from exc

        found: list[dict[str, dict[str, Any]]] = []
        for path in paths:
            try:
                settings: dict[str, dict[str, Any]] = await self._dbus.call_method(
                    NM_BUS_NAME, path, NM_CONNECTION_IFACE, "GetSettings"
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Profile vanished between ListConnections and GetSettings
                raise
            if is_wifi_client_profile(settings):
                found.append(settings)
        return found

    async def active_wifi_profile(self) -> str | None:
        """Return the UUID of the activated Wi-Fi client profile, if any."""
        return await self._active_wifi_uuid()

    async def last_used_wifi_profile(self, *, exclude: str) -> str | None:
        """Return the Wi-Fi client profile connected last, by NetworkManager's timestamp."""
        last: tuple[int, str] | None = None
        for settings in await self._wifi_client_settings():
            conn = unwrap_dbus_value(settings["connection"])
            row = (int(conn.get("timestamp", 0)), str(conn.get("uuid", "")))
            if row[0] > 0 and row[1] != exclude and (last is None or row > last):
                last = row
        return last[1] if last is not None else None

    async def list_wifi_profiles(self) -> list[network.KnownWifiNetwork]:
        """List all Wi-Fi client profiles ordered by priority desc, then timestamp desc."""
        active_uuid = await self._active_wifi_uuid()
        rows: list[tuple[int, int, network.KnownWifiNetwork]] = []
        for settings in await self._wifi_client_settings():
            conn = unwrap_dbus_value(settings["connection"])
            wireless = unwrap_dbus_value(settings["802-11-wireless"])
            pid = str(conn.get("uuid", ""))
            priority = int(conn.get("autoconnect-priority", 0))
            timestamp = int(conn.get("timestamp", 0))
            item = network.KnownWifiNetwork(
                id=pid,
                ssid=decode_ssid(wireless.get("ssid", b"")),
                hidden=bool(wireless.get("hidden", False)),
                priority=max(-999, min(999, priority)),
                has_password=profile_has_password(settings),
                active=(pid == active_uuid),
            )
            rows.append((priority, timestamp, item))
        rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [row[2] for row in rows]

    async def get_wifi_profile(self, network_id: str) -> network.KnownWifiNetwork:
        """Return a single Wi-Fi client profile by UUID."""
        _, settings = await self._find_connection_path(network_id)
        active_uuid = await self._active_wifi_uuid()
        conn = unwrap_dbus_value(settings["connection"])
        wireless = unwrap_dbus_value(settings["802-11-wireless"])
        return network.KnownWifiNetwork(
            id=network_id,
            ssid=decode_ssid(wireless.get("ssid", b"")),
            hidden=bool(wireless.get("hidden", False)),
            priority=max(-999, min(999, int(conn.get("autoconnect-priority", 0)))),
            has_password=profile_has_password(settings),
            active=(network_id == active_uuid),
        )

    async def add_wifi_profile(
        self,
        *,
        ssid: str,
        password: SecretStr | None,
        hidden: bool,
        priority: int,
    ) -> network.KnownWifiNetwork:
        """Create a new Wi-Fi client profile in NetworkManager without activating it."""
        profile_uuid = str(uuid.uuid4())
        settings = build_wifi_profile_settings(
            ssid=ssid,
            password=password,
            hidden=hidden,
            priority=priority,
            profile_uuid=profile_uuid,
        )
        try:
            await self._dbus.call_method(
                NM_BUS_NAME, NM_SETTINGS_PATH, NM_SETTINGS_IFACE, "AddConnection", settings
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not store Wi-Fi profile") from exc
        return network.KnownWifiNetwork(
            id=profile_uuid,
            ssid=ssid,
            hidden=hidden,
            priority=priority,
            has_password=password is not None,
            active=False,
        )

    async def clone_wifi_profile(
        self,
        source_network_id: str,
        *,
        password: SecretStr | None,
        hidden: bool | None,
        priority: int | None,
    ) -> network.KnownWifiNetwork:
        """Create a replacement Wi-Fi profile copied from ``source_network_id``."""
        _, source_settings = await self._find_connection_path(source_network_id)
        profile_uuid = str(uuid.uuid4())
        replacement_settings = build_replacement_wifi_profile_settings(
            source_settings,
            profile_uuid=profile_uuid,
            password=password,
            hidden=hidden,
            priority=priority,
        )
        try:
            await self._dbus.call_method(
                NM_BUS_NAME,
                NM_SETTINGS_PATH,
                NM_SETTINGS_IFACE,
                "AddConnection",
                replacement_settings,
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not store Wi-Fi profile") from exc
        conn = unwrap_dbus_value(replacement_settings["connection"])
        wireless = unwrap_dbus_value(replacement_settings["802-11-wireless"])
        return network.KnownWifiNetwork(
            id=profile_uuid,
            ssid=decode_ssid(wireless.get("ssid", b"")),
            hidden=bool(wireless.get("hidden", False)),
            priority=max(-999, min(999, int(conn.get("autoconnect-priority", 0)))),
            has_password=password is not None,
            active=False,
        )

    async def update_wifi_profile(
        self,
        network_id: str,
        *,
        update_password: bool,
        password: SecretStr | None,
        hidden: bool | None,
        priority: int | None,
    ) -> network.KnownWifiNetwork:
        """Update an existing Wi-Fi client profile in place."""
        conn_path, settings = await self._find_connection_path(network_id)
        updated: dict[str, dict[str, Any]] = {
            section: dict(values) for section, values in settings.items()
        }
        if hidden is not None:
            updated.setdefault("802-11-wireless", {})["hidden"] = hidden
        if priority is not None:
            updated.setdefault("connection", {})["autoconnect-priority"] = priority
        if update_password:
            if password is None:
                updated.pop("802-11-wireless-security", None)
            else:
                updated["802-11-wireless-security"] = {
                    "key-mgmt": "wpa-psk",
                    "psk": password.get_secret_value(),
                    "psk-flags": 0,
                }
        try:
            await self._dbus.call_method(
                NM_BUS_NAME, conn_path, NM_CONNECTION_IFACE, "Update", updated
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not update Wi-Fi profile") from exc
        active_uuid = await self._active_wifi_uuid()
        conn = unwrap_dbus_value(updated["connection"])
        wireless = unwrap_dbus_value(updated["802-11-wireless"])
        return network.KnownWifiNetwork(
            id=network_id,
            ssid=decode_ssid(wireless.get("ssid", b"")),
            hidden=bool(wireless.get("hidden", False)),
            priority=max(-999, min(999, int(conn.get("autoconnect-priority", 0)))),
            has_password=profile_has_password(updated),
            active=(network_id == active_uuid),
        )

    async def remove_wifi_profile(self, network_id: str) -> None:
        """Delete a Wi-Fi client profile from NetworkManager."""
        conn_path, _ = await self._find_connection_path(network_id)
        try:
            await self._dbus.call_method(NM_BUS_NAME, conn_path, NM_CONNECTION_IFACE, "Delete")
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not delete Wi-Fi profile") from exc

    async def create_wifi_checkpoint(
        self,
        *,
        rollback_timeout_s: int,
        delete_new_connections: bool = True,
    ) -> str:
        """Create a NetworkManager checkpoint for the Wi-Fi device only."""
        wifi_dev = await self._find_wifi_device()
        if wifi_dev is None:
            raise BackendInternalError("No Wi-Fi device available")
        flags = (
            NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS
            if delete_new_connections
            else NM_CHECKPOINT_CREATE_FLAG_NONE
        )
        try:
            checkpoint_path: str = await self._dbus.call_method(
                NM_BUS_NAME,
                NM_OBJECT_PATH,
                NM_IFACE,
                "CheckpointCreate",
                [wifi_dev],
                rollback_timeout_s,
                flags,
            )
            return checkpoint_path
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not create NetworkManager checkpoint") from exc

    async def destroy_checkpoint(self, checkpoint_id: str) -> None:
        """Destroy (commit) a NetworkManager checkpoint."""
        try:
            await self._dbus.call_method(
                NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "CheckpointDestroy", checkpoint_id
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not destroy NetworkManager checkpoint") from exc

    async def rollback_checkpoint(self, checkpoint_id: str) -> None:
        """Explicitly roll back a NetworkManager checkpoint."""
        try:
            await self._dbus.call_method(
                NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "CheckpointRollback", checkpoint_id
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise BackendInternalError("Could not roll back NetworkManager checkpoint") from exc

    async def list_active_checkpoints(self) -> list[str]:
        """Return active NetworkManager checkpoints that include the Wi-Fi device."""
        wifi_dev = await self._find_wifi_device()
        if wifi_dev is None:
            return []
        try:
            raw = await self._dbus.get_property(
                NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "Checkpoints"
            )
        except NetworkManagerUnavailableError:
            raise
        except Exception as exc:
            raise NetworkManagerUnavailableError() from exc
        if not isinstance(raw, Sequence):
            return []
        wifi_checkpoints: list[str] = []
        for path in raw:
            cp_path = str(path)
            try:
                devices = await self._dbus.get_property(
                    NM_BUS_NAME, cp_path, NM_CHECKPOINT_IFACE, "Devices"
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue  # Checkpoint genuinely vanished (committed or rolled back)
                raise
            if isinstance(devices, Sequence) and wifi_dev in [str(d) for d in devices]:
                wifi_checkpoints.append(cp_path)
        return wifi_checkpoints

    async def _check_wifi_connected(
        self, network_id: str, wifi_dev: str, dev_props: Mapping[str, Any]
    ) -> bool:
        """Return True iff Wi-Fi is activated on ``network_id`` with IPv4 and a default route.

        ``ActiveConnection.Default`` belongs to the connection and counts at once. A gateway
        alone counts when a second look after ``_IP4_CONFIG_SETTLE_S`` still finds a route.
        """
        route = await self._wifi_route(network_id, dev_props)
        if route != "gateway":
            return route == "default"
        await asyncio.sleep(_IP4_CONFIG_SETTLE_S)
        settled = await self._dbus.get_all_properties(NM_BUS_NAME, wifi_dev, NM_DEVICE_IFACE)
        return await self._wifi_route(network_id, settled) is not None

    async def _wifi_route(
        self, network_id: str, dev_props: Mapping[str, Any]
    ) -> Literal["default", "gateway"] | None:
        """Return what shows a default route of ``network_id`` in one look, or None."""
        if int(dev_props.get("State", 0)) != NM_DEVICE_STATE_ACTIVATED:
            return None
        active = await self._active_wifi_connection(network_id)
        if active is None:
            return None
        _conn_uuid, is_default, active_ip4_path = active
        dev_ip4_path = str(dev_props.get("Ip4Config", "/"))
        ip4_path = dev_ip4_path if dev_ip4_path and dev_ip4_path != "/" else active_ip4_path
        ipv4, has_gateway = await self._read_ipv4_and_gateway(ip4_path)
        if ipv4 is None:
            return None
        if is_default:
            return "default"
        return "gateway" if has_gateway else None

    async def is_wifi_profile_connected(self, network_id: str) -> bool:
        """Return True iff Wi-Fi is ``ACTIVATED`` on ``network_id`` with IPv4 and default route."""
        wifi_dev = await self._find_wifi_device()
        if wifi_dev is None:
            return False
        props = await self._dbus.get_all_properties(NM_BUS_NAME, wifi_dev, NM_DEVICE_IFACE)
        return await self._check_wifi_connected(network_id, wifi_dev, props)

    async def is_wifi_profile_active_or_activating(self, network_id: str) -> bool:
        """Return True iff ``network_id`` is currently activating (1) or activated (2)."""
        active_paths: list[str] = await self._dbus.get_property(
            NM_BUS_NAME, NM_OBJECT_PATH, NM_IFACE, "ActiveConnections"
        )
        for active_path in active_paths:
            try:
                props = await self._dbus.get_all_properties(
                    NM_BUS_NAME, active_path, NM_ACTIVE_CONN_IFACE
                )
            except Exception as exc:
                if _is_vanished_object_error(exc):
                    continue
                raise
            if props.get("Type") != "802-11-wireless":
                continue
            state = int(props.get("State", 0))
            if state not in (
                NM_ACTIVE_CONNECTION_STATE_ACTIVATING,
                NM_ACTIVE_CONNECTION_STATE_ACTIVATED,
            ):
                continue
            if props.get("Uuid") == network_id:
                return True
        return False

    async def activate_wifi_profile(self, network_id: str) -> None:
        """Activate a Wi-Fi client profile on the Wi-Fi device.

        Subscribes to ``Device.StateChanged`` *before* calling
        ``ActivateConnection`` so transient ``FAILED`` (120) -> ``DISCONNECTED``
        (30) transitions are never missed by polling.
        """
        wifi_dev = await self._find_wifi_device()
        if wifi_dev is None:
            raise BackendInternalError("No Wi-Fi device available")
        conn_path, _ = await self._find_connection_path(network_id)
        self._clear_state_listener()
        await self._attach_state_listener(wifi_dev)
        try:
            await self._dbus.call_method(
                NM_BUS_NAME,
                NM_OBJECT_PATH,
                NM_IFACE,
                "ActivateConnection",
                conn_path,
                wifi_dev,
                "/",
            )
        except NetworkManagerUnavailableError:
            self._clear_state_listener()
            raise
        except Exception as exc:
            self._clear_state_listener()
            raise BackendInternalError("Could not activate Wi-Fi profile") from exc

    @staticmethod
    def _trial_failure_from_reason(reason_code: int) -> TrialResult:
        mapped = map_failure_reason(reason_code)
        reason: TrialFailureReason = (
            mapped
            if mapped in ("wrong_password", "not_in_reach", "no_address", "timeout")
            else "timeout"
        )
        return TrialResult(connected=False, reason=reason)

    def _pop_failed_signal(self) -> TrialResult | None:
        while self._state_events:
            new_state, _old_state, reason_code = self._state_events.pop(0)
            if new_state == NM_DEVICE_STATE_FAILED:
                return self._trial_failure_from_reason(reason_code)
        return None

    async def wait_for_wifi_activation(
        self,
        network_id: str,
        *,
        timeout_s: float,
    ) -> TrialResult:
        """Watch ``StateChanged`` and poll until activated with IPv4 and a route, or failed."""
        wifi_dev: str | None = None
        deadline = time.monotonic() + timeout_s
        try:
            while time.monotonic() < deadline:
                failed = self._pop_failed_signal()
                if failed is not None:
                    return failed

                if wifi_dev is None:
                    try:
                        async with asyncio.timeout(max(0.05, deadline - time.monotonic())):
                            wifi_dev = await self._find_wifi_device()
                    except Exception:
                        log.debug("network_helper.trial_poll_device_lookup_failed", exc_info=True)
                    else:
                        if wifi_dev is None:
                            return TrialResult(connected=False, reason="not_in_reach")
                        if self._state_unsub is None:
                            await self._attach_state_listener(wifi_dev)

                if wifi_dev is not None:
                    try:
                        async with asyncio.timeout(max(0.05, deadline - time.monotonic())):
                            props = await self._dbus.get_all_properties(
                                NM_BUS_NAME, wifi_dev, NM_DEVICE_IFACE
                            )
                            state = int(props.get("State", 0))
                            if state == NM_DEVICE_STATE_ACTIVATED and (
                                await self._check_wifi_connected(network_id, wifi_dev, props)
                            ):
                                return TrialResult(connected=True, reason=None)
                            if state == NM_DEVICE_STATE_FAILED:
                                state_reason = props.get("StateReason", (state, 0))
                                reason_code = (
                                    int(state_reason[1])
                                    if isinstance(state_reason, Sequence) and len(state_reason) >= 2
                                    else 0
                                )
                                return self._trial_failure_from_reason(reason_code)
                    except Exception:
                        log.debug("network_helper.trial_poll_read_failed", exc_info=True)

                failed_after = self._pop_failed_signal()
                if failed_after is not None:
                    return failed_after

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_s = min(_POLL_INTERVAL_S, remaining)
                if self._state_wake is not None:
                    self._state_wake.clear()
                    if self._state_events:
                        continue
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._state_wake.wait(), timeout=wait_s)
                else:
                    await asyncio.sleep(wait_s)
            return TrialResult(connected=False, reason="timeout")
        finally:
            self._clear_state_listener()
