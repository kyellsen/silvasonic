"""NetworkManager backend protocol, domain errors, and in-memory backend (ADR-0048).

The backend abstraction separates the helper's protocol and safety logic from
NetworkManager's D-Bus API.  All passwords are passed as :class:`SecretStr`
and are never logged or returned.
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from ipaddress import IPv4Address
from typing import Any, Literal, Protocol

from pydantic import SecretStr
from silvasonic.core.schemas import network

#: Default NetworkManager checkpoint rollback timeout in seconds (ADR-0048 §2.4).
DEFAULT_TRIAL_TIMEOUT_S: int = 90

#: Allowed connection trial failure reasons (``WifiTrial.reason``).
TrialFailureReason = Literal["wrong_password", "not_in_reach", "no_address", "timeout"]


class HelperDomainError(Exception):
    """Base error mapped to a helper wire error envelope."""

    def __init__(
        self,
        code: str,
        detail: str,
        errors: list[network.HelperFieldError] | None = None,
    ) -> None:
        """Create a domain error with a wire error code and human-readable detail."""
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.errors = errors


class NetworkManagerUnavailableError(HelperDomainError):
    """NetworkManager is unreachable on D-Bus."""

    def __init__(self, detail: str = "NetworkManager does not answer on D-Bus") -> None:
        """Initialize a ``networkmanager_unavailable`` error."""
        super().__init__("networkmanager_unavailable", detail)


class ProfileNotFoundError(HelperDomainError):
    """Target profile does not exist or is not a Wi-Fi client profile."""

    def __init__(self, detail: str = "No Wi-Fi client profile with this id") -> None:
        """Initialize a ``not_found`` error."""
        super().__init__("not_found", detail)


class LastUplinkError(HelperDomainError):
    """Requested change would cut the station's only uplink without confirmation."""

    def __init__(self, detail: str = "Wi-Fi carries the station's only uplink") -> None:
        """Initialize a ``last_uplink`` error."""
        super().__init__("last_uplink", detail)


class TrialRunningError(HelperDomainError):
    """A network connection trial is currently running."""

    def __init__(self, detail: str = "A trial of a network is running") -> None:
        """Initialize a ``trial_running`` error."""
        super().__init__("trial_running", detail)


class BackendInternalError(HelperDomainError):
    """An internal backend operation failed (e.g. scan did not finish)."""

    def __init__(self, detail: str = "Internal network backend failure") -> None:
        """Initialize an ``internal`` error."""
        super().__init__("internal", detail)


@dataclass(frozen=True, slots=True)
class TrialResult:
    """Outcome reported by the backend when a connection trial finishes."""

    connected: bool
    reason: TrialFailureReason | None = None


@dataclass(frozen=True, slots=True)
class RadioState:
    """Current host network state without ``last_trial`` (owned by the service)."""

    uplink: network.NetworkUplink | None
    wifi: network.WifiRadio
    ethernet_up: bool
    wifi_connected_or_connecting: bool = False


class NetworkManagerBackend(Protocol):
    """Narrow interface between the network helper service and NetworkManager.

    Implementations MUST enforce strict Wi-Fi client profile filtering:
    Ethernet, VPN, bridge, and setup AP profiles are invisible to
    :meth:`list_wifi_profiles` and rejected with :class:`ProfileNotFoundError`
    by every profile-mutating or connecting method.
    """

    async def get_radio_state(self) -> RadioState:
        """Read current uplink, Wi-Fi radio state, Wi-Fi link, and Ethernet link status."""
        ...

    async def set_wifi_enabled(self, enabled: bool) -> None:
        """Switch the Wi-Fi radio on or off (``WirelessEnabled``)."""
        ...

    async def set_wifi_country(self, country: str) -> None:
        """Set the operating system's Wi-Fi regulatory country (ISO 3166-1 alpha-2)."""
        ...

    async def scan_wifi(self) -> list[network.VisibleWifiNetwork]:
        """Trigger a Wi-Fi scan and return visible networks (hidden SSIDs omitted)."""
        ...

    async def list_wifi_profiles(self) -> list[network.KnownWifiNetwork]:
        """List known Wi-Fi client profiles ordered by priority descending."""
        ...

    async def get_wifi_profile(self, network_id: str) -> network.KnownWifiNetwork:
        """Return one Wi-Fi client profile or raise :class:`ProfileNotFoundError`."""
        ...

    async def add_wifi_profile(
        self,
        *,
        ssid: str,
        password: SecretStr | None,
        hidden: bool,
        priority: int,
    ) -> network.KnownWifiNetwork:
        """Store a new Wi-Fi client profile without activating it."""
        ...

    async def clone_wifi_profile(
        self,
        source_network_id: str,
        *,
        password: SecretStr | None,
        hidden: bool | None,
        priority: int | None,
    ) -> network.KnownWifiNetwork:
        """Create a replacement Wi-Fi profile copied from ``source_network_id``."""
        ...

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
        ...

    async def remove_wifi_profile(self, network_id: str) -> None:
        """Delete a Wi-Fi client profile."""
        ...

    async def create_wifi_checkpoint(
        self,
        *,
        rollback_timeout_s: int,
        delete_new_connections: bool = True,
    ) -> str:
        """Create a NetworkManager checkpoint scoped to the Wi-Fi device only."""
        ...

    async def destroy_checkpoint(self, checkpoint_id: str) -> None:
        """Commit a checkpoint so the new Wi-Fi state stays."""
        ...

    async def rollback_checkpoint(self, checkpoint_id: str) -> None:
        """Roll back a checkpoint explicitly on trial failure."""
        ...

    async def list_active_checkpoints(self) -> list[str]:
        """Return D-Bus object paths of active checkpoints covering the Wi-Fi device."""
        ...

    async def is_wifi_profile_connected(self, network_id: str) -> bool:
        """Return True iff ``network_id`` is activated on Wi-Fi with IPv4 and a default route."""
        ...

    async def is_wifi_profile_active_or_activating(self, network_id: str) -> bool:
        """Return True iff ``network_id`` is currently activating or activated on Wi-Fi."""
        ...

    async def active_wifi_profile(self) -> str | None:
        """Return the id of the Wi-Fi client profile that is activated, if any."""
        ...

    async def last_used_wifi_profile(self, *, exclude: str) -> str | None:
        """Return the id of the Wi-Fi client profile connected last, other than ``exclude``."""
        ...

    async def activate_wifi_profile(self, network_id: str) -> None:
        """Activate a Wi-Fi client profile on the Wi-Fi device."""
        ...

    async def wait_for_wifi_activation(
        self,
        network_id: str,
        *,
        timeout_s: float,
    ) -> TrialResult:
        """Wait until ``network_id`` reaches activated state with IPv4 + default route."""
        ...


# --- In-memory backend for unit and integration tests ----------------------------


@dataclass
class _StoredProfile:
    """Internal profile record inside :class:`InMemoryNetworkManagerBackend`."""

    id: str
    connection_type: str  # "802-11-wireless", "802-3-ethernet", "vpn", ...
    mode: str = "infrastructure"  # "infrastructure" or "ap" for wireless
    ssid: str = ""
    password: SecretStr | None = None
    hidden: bool = False
    priority: int = 0
    autoconnect: bool = True
    extra_settings: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_used: int = 0

    @property
    def is_wifi_client(self) -> bool:
        """True only for Wi-Fi client profiles (excludes Ethernet, VPN, AP)."""
        return self.connection_type == "802-11-wireless" and self.mode in ("", "infrastructure")

    def to_known(self, *, active: bool) -> network.KnownWifiNetwork:
        """Convert to the public :class:`KnownWifiNetwork` schema without password."""
        return network.KnownWifiNetwork(
            id=self.id,
            ssid=self.ssid,
            hidden=self.hidden,
            priority=self.priority,
            has_password=self.password is not None,
            active=active,
        )


@dataclass
class _CheckpointSnapshot:
    """Snapshot saved by :meth:`InMemoryNetworkManagerBackend.create_wifi_checkpoint`."""

    checkpoint_id: str
    rollback_timeout_s: int
    delete_new_connections: bool
    previous_active_wifi_id: str | None
    previous_wifi_activating: bool
    previous_wifi_enabled: bool
    existing_profile_ids: frozenset[str]


@dataclass
class InMemoryNetworkManagerBackend:
    """Full in-memory NetworkManager backend for deterministic unit & integration tests.

    Simulates Wi-Fi client profiles, non-Wi-Fi profiles (Ethernet, VPN, AP),
    radio state, country, scan results, and checkpoint-based trials including
    automatic deletion of newly created profiles on rollback.
    """

    wifi_enabled: bool = True
    country: str | None = "DE"
    access_point_open: bool = False
    ethernet_up: bool = False
    ethernet_ipv4: IPv4Address = field(default_factory=lambda: IPv4Address("192.0.2.40"))
    ethernet_connected_at: datetime | None = None
    ethernet_metered: bool = False

    active_wifi_id: str | None = None
    wifi_activating: bool = False
    wifi_ipv4: IPv4Address | None = field(default_factory=lambda: IPv4Address("192.0.2.55"))
    wifi_has_default_route: bool = True
    wifi_gateway: IPv4Address | None = field(default_factory=lambda: IPv4Address("192.0.2.1"))
    wifi_connected_at: datetime | None = None
    wifi_signal_percent: int | None = 72
    wifi_band: str | None = "5ghz"
    wifi_link_rate_bits_per_s: int | None = 433_000_000
    wifi_metered: bool = False

    profiles: dict[str, _StoredProfile] = field(default_factory=dict)
    visible_networks: list[network.VisibleWifiNetwork] = field(default_factory=list)

    # Test controls for simulating failures and trial outcomes
    unavailable: bool = False
    fail_scan: bool = False
    trial_delay_s: float = 0.0
    next_trial_result: TrialResult = field(default_factory=lambda: TrialResult(connected=True))
    checkpoints_created: list[dict[str, object]] = field(default_factory=list)
    checkpoints_destroyed: list[str] = field(default_factory=list)
    checkpoints_rolled_back: list[str] = field(default_factory=list)

    _active_checkpoints: dict[str, _CheckpointSnapshot] = field(default_factory=dict, repr=False)
    _usage_seq: int = field(default=0, repr=False)

    def seed_wifi_profile(
        self,
        *,
        profile_id: str | None = None,
        ssid: str,
        password: str | None = None,
        hidden: bool = False,
        priority: int = 0,
        autoconnect: bool = True,
        extra_settings: dict[str, dict[str, Any]] | None = None,
        active: bool = False,
        activating: bool = False,
    ) -> str:
        """Seed a Wi-Fi client profile directly (test helper)."""
        pid = profile_id or str(uuid.uuid4())
        self._usage_seq += 1
        self.profiles[pid] = _StoredProfile(
            id=pid,
            connection_type="802-11-wireless",
            mode="infrastructure",
            ssid=ssid,
            password=SecretStr(password) if password is not None else None,
            hidden=hidden,
            priority=priority,
            autoconnect=autoconnect,
            extra_settings=copy.deepcopy(extra_settings) if extra_settings else {},
            last_used=self._usage_seq,
        )
        if active:
            self.active_wifi_id = pid
            self.wifi_activating = False
            self.wifi_connected_at = None
        elif activating:
            self.active_wifi_id = pid
            self.wifi_activating = True
            self.wifi_connected_at = None
        return pid

    def seed_non_wifi_profile(
        self,
        *,
        profile_id: str,
        connection_type: str = "802-3-ethernet",
        mode: str = "",
        ssid: str = "",
    ) -> str:
        """Seed an Ethernet, VPN, or AP profile that the helper MUST ignore/refuse."""
        self.profiles[profile_id] = _StoredProfile(
            id=profile_id,
            connection_type=connection_type,
            mode=mode,
            ssid=ssid,
        )
        return profile_id

    def _require_available(self) -> None:
        if self.unavailable:
            raise NetworkManagerUnavailableError()

    def _require_wifi_client(self, network_id: str) -> _StoredProfile:
        profile = self.profiles.get(network_id)
        if profile is None or not profile.is_wifi_client:
            raise ProfileNotFoundError()
        return profile

    async def get_radio_state(self) -> RadioState:
        """Return current uplink, Wi-Fi radio state, and Ethernet status."""
        self._require_available()
        wifi_link: network.WifiLink | None = None
        wifi_connected_or_connecting = False
        if self.wifi_enabled and self.active_wifi_id is not None:
            active_profile = self.profiles.get(self.active_wifi_id)
            if active_profile is not None and active_profile.is_wifi_client:
                wifi_connected_or_connecting = True
                if not self.wifi_activating:
                    wifi_link = network.WifiLink(
                        network_id=active_profile.id,
                        ssid=active_profile.ssid,
                        connected_at=self.wifi_connected_at,
                        signal_percent=self.wifi_signal_percent,
                        band=self.wifi_band,
                        link_rate_bits_per_s=self.wifi_link_rate_bits_per_s,
                    )

        uplink: network.NetworkUplink | None = None
        if self.ethernet_up:
            uplink = network.NetworkUplink(
                type="ethernet",
                connected_at=self.ethernet_connected_at,
                ipv4_address=self.ethernet_ipv4,
                metered=self.ethernet_metered,
            )
        elif wifi_link is not None and self.wifi_has_default_route:
            uplink = network.NetworkUplink(
                type="wifi",
                connected_at=self.wifi_connected_at,
                ipv4_address=self.wifi_ipv4,
                metered=self.wifi_metered,
            )

        radio = network.WifiRadio(
            enabled=self.wifi_enabled,
            country=self.country,
            access_point_open=self.access_point_open,
            link=wifi_link,
        )
        return RadioState(
            uplink=uplink,
            wifi=radio,
            ethernet_up=self.ethernet_up,
            wifi_connected_or_connecting=wifi_connected_or_connecting,
        )

    async def set_wifi_enabled(self, enabled: bool) -> None:
        """Enable or disable the Wi-Fi radio."""
        self._require_available()
        self.wifi_enabled = enabled
        if not enabled:
            self.active_wifi_id = None
            self.wifi_activating = False
            self.wifi_connected_at = None

    async def set_wifi_country(self, country: str) -> None:
        """Update the Wi-Fi regulatory country."""
        self._require_available()
        self.country = country

    async def scan_wifi(self) -> list[network.VisibleWifiNetwork]:
        """Return visible networks, marking those whose SSID matches a known profile."""
        self._require_available()
        if self.fail_scan:
            raise BackendInternalError("The scan did not finish")
        known_ssids = {p.ssid for p in self.profiles.values() if p.is_wifi_client}
        return [
            network.VisibleWifiNetwork(
                ssid=item.ssid,
                signal_percent=item.signal_percent,
                band=item.band,
                security=item.security,
                known=item.ssid in known_ssids,
            )
            for item in self.visible_networks
            if item.ssid  # hidden APs omitted
        ]

    async def list_wifi_profiles(self) -> list[network.KnownWifiNetwork]:
        """List Wi-Fi client profiles sorted by priority desc, then most recently used."""
        self._require_available()
        clients = [p for p in self.profiles.values() if p.is_wifi_client]
        clients.sort(key=lambda p: (p.priority, p.last_used), reverse=True)
        return [
            p.to_known(active=(p.id == self.active_wifi_id and not self.wifi_activating))
            for p in clients
        ]

    async def get_wifi_profile(self, network_id: str) -> network.KnownWifiNetwork:
        """Return one Wi-Fi client profile or raise ProfileNotFoundError."""
        self._require_available()
        profile = self._require_wifi_client(network_id)
        return profile.to_known(
            active=(profile.id == self.active_wifi_id and not self.wifi_activating)
        )

    async def add_wifi_profile(
        self,
        *,
        ssid: str,
        password: SecretStr | None,
        hidden: bool,
        priority: int,
    ) -> network.KnownWifiNetwork:
        """Add a new Wi-Fi client profile without activating it."""
        self._require_available()
        pid = str(uuid.uuid4())
        self._usage_seq += 1
        profile = _StoredProfile(
            id=pid,
            connection_type="802-11-wireless",
            mode="infrastructure",
            ssid=ssid,
            password=password,
            hidden=hidden,
            priority=priority,
            last_used=self._usage_seq,
        )
        self.profiles[pid] = profile
        return profile.to_known(active=False)

    async def clone_wifi_profile(
        self,
        source_network_id: str,
        *,
        password: SecretStr | None,
        hidden: bool | None,
        priority: int | None,
    ) -> network.KnownWifiNetwork:
        """Copy an existing Wi-Fi client profile with a new UUID and updated security."""
        self._require_available()
        source = self._require_wifi_client(source_network_id)
        pid = str(uuid.uuid4())
        self._usage_seq += 1
        copied_extra = copy.deepcopy(source.extra_settings)
        copied_extra.get("connection", {}).pop("timestamp", None)
        copied_extra.get("802-11-wireless", {}).pop("seen-bssids", None)
        copied_extra.pop("802-1x", None)
        profile = _StoredProfile(
            id=pid,
            connection_type=source.connection_type,
            mode=source.mode,
            ssid=source.ssid,
            password=password,
            hidden=hidden if hidden is not None else source.hidden,
            priority=priority if priority is not None else source.priority,
            autoconnect=source.autoconnect,
            extra_settings=copied_extra,
            last_used=self._usage_seq,
        )
        self.profiles[pid] = profile
        return profile.to_known(active=False)

    async def update_wifi_profile(
        self,
        network_id: str,
        *,
        update_password: bool,
        password: SecretStr | None,
        hidden: bool | None,
        priority: int | None,
    ) -> network.KnownWifiNetwork:
        """Update a Wi-Fi client profile in place."""
        self._require_available()
        profile = self._require_wifi_client(network_id)
        if update_password:
            profile.password = password
        if hidden is not None:
            profile.hidden = hidden
        if priority is not None:
            profile.priority = priority
        return profile.to_known(
            active=(profile.id == self.active_wifi_id and not self.wifi_activating)
        )

    async def remove_wifi_profile(self, network_id: str) -> None:
        """Remove a Wi-Fi client profile."""
        self._require_available()
        self._require_wifi_client(network_id)
        del self.profiles[network_id]
        if self.active_wifi_id == network_id:
            self.active_wifi_id = None
            self.wifi_activating = False
            self.wifi_connected_at = None

    async def create_wifi_checkpoint(
        self,
        *,
        rollback_timeout_s: int,
        delete_new_connections: bool = True,
    ) -> str:
        """Snapshot Wi-Fi device state before a trial."""
        self._require_available()
        checkpoint_id = f"/org/freedesktop/NetworkManager/Checkpoint/{uuid.uuid4().hex[:8]}"
        self._active_checkpoints[checkpoint_id] = _CheckpointSnapshot(
            checkpoint_id=checkpoint_id,
            rollback_timeout_s=rollback_timeout_s,
            delete_new_connections=delete_new_connections,
            previous_active_wifi_id=self.active_wifi_id,
            previous_wifi_activating=self.wifi_activating,
            previous_wifi_enabled=self.wifi_enabled,
            existing_profile_ids=frozenset(self.profiles.keys()),
        )
        self.checkpoints_created.append(
            {
                "checkpoint_id": checkpoint_id,
                "rollback_timeout_s": rollback_timeout_s,
                "delete_new_connections": delete_new_connections,
            }
        )
        return checkpoint_id

    async def destroy_checkpoint(self, checkpoint_id: str) -> None:
        """Commit a checkpoint."""
        self._require_available()
        self._active_checkpoints.pop(checkpoint_id, None)
        self.checkpoints_destroyed.append(checkpoint_id)

    async def rollback_checkpoint(self, checkpoint_id: str) -> None:
        """Roll back Wi-Fi device state and delete new connections if flagged."""
        self._require_available()
        snapshot = self._active_checkpoints.pop(checkpoint_id, None)
        self.checkpoints_rolled_back.append(checkpoint_id)
        if snapshot is None:
            return
        self.wifi_enabled = snapshot.previous_wifi_enabled
        self.active_wifi_id = snapshot.previous_active_wifi_id
        self.wifi_activating = snapshot.previous_wifi_activating
        if snapshot.delete_new_connections:
            for pid in list(self.profiles.keys()):
                if pid not in snapshot.existing_profile_ids:
                    del self.profiles[pid]

    async def list_active_checkpoints(self) -> list[str]:
        """Return currently active Wi-Fi checkpoint IDs."""
        self._require_available()
        return list(self._active_checkpoints.keys())

    def _wifi_has_route(self) -> bool:
        return (not self.ethernet_up and self.wifi_has_default_route) or (
            self.wifi_gateway is not None
        )

    async def is_wifi_profile_connected(self, network_id: str) -> bool:
        """Return True iff ``network_id`` is activated on Wi-Fi with IPv4 and default route."""
        self._require_available()
        return (
            self.wifi_enabled
            and self.active_wifi_id == network_id
            and not self.wifi_activating
            and self.wifi_ipv4 is not None
            and self._wifi_has_route()
        )

    async def is_wifi_profile_active_or_activating(self, network_id: str) -> bool:
        """Return True iff ``network_id`` is activating or activated on Wi-Fi."""
        self._require_available()
        return self.wifi_enabled and self.active_wifi_id == network_id

    async def active_wifi_profile(self) -> str | None:
        """Return the activated Wi-Fi client profile, if any."""
        self._require_available()
        return self.active_wifi_id if self.wifi_enabled and not self.wifi_activating else None

    async def last_used_wifi_profile(self, *, exclude: str) -> str | None:
        """Return the Wi-Fi client profile connected last, other than ``exclude``."""
        self._require_available()
        used = [
            p
            for p in self.profiles.values()
            if p.is_wifi_client and p.last_used and p.id != exclude
        ]
        return max(used, key=lambda p: p.last_used).id if used else None

    async def activate_wifi_profile(self, network_id: str) -> None:
        """Begin activating ``network_id``."""
        self._require_available()
        self._require_wifi_client(network_id)
        self.wifi_enabled = True

    async def wait_for_wifi_activation(
        self,
        network_id: str,
        *,
        timeout_s: float,
    ) -> TrialResult:
        """Simulate waiting for NetworkManager to activate ``network_id``."""
        self._require_available()
        if self.trial_delay_s > 0:
            await asyncio.sleep(min(self.trial_delay_s, timeout_s))
        outcome = self.next_trial_result
        if outcome.connected:
            profile = self._require_wifi_client(network_id)
            if self.wifi_ipv4 is None or not self._wifi_has_route():
                return TrialResult(connected=False, reason="timeout")
            self._usage_seq += 1
            profile.last_used = self._usage_seq
            self.active_wifi_id = network_id
            self.wifi_activating = False
            self.wifi_connected_at = None
        return outcome
