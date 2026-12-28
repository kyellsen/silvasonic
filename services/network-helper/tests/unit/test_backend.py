"""Unit tests for trial-state persistence and startup recovery logic (ADR-0048).

Behavioural safety guarantees (profile filtering, last-uplink protection, and
checkpoint trial orchestration) are tested end-to-end through the real helper
process and private D-Bus NetworkManager 1.52 stand-in in
``tests/integration/test_helper_blackbox.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import (
    InMemoryNetworkManagerBackend,
    NetworkManagerUnavailableError,
)
from silvasonic.network_helper.service import NetworkHelperService, TrialStateStore


@pytest.mark.unit
class TestTrialStateStoreAndStartupRecovery:
    """On-disk persistence of ``last_trial.json`` and ``reconcile_startup_trial``."""

    async def test_startup_reconciliation_recovers_orphaned_running_trial(
        self, tmp_path: Path
    ) -> None:
        state_path = tmp_path / "last_trial.json"
        store = TrialStateStore(state_path)
        running = network.WifiTrial(
            network_id="n1",
            ssid="household",
            outcome="running",
            reason=None,
            started_at=datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
            finished_at=None,
        )
        store.save(running)

        now = datetime(2026, 12, 6, 10, 5, tzinfo=UTC)
        service = NetworkHelperService(
            InMemoryNetworkManagerBackend(),
            state_path=state_path,
            clock=lambda: now,
        )
        await service.reconcile_startup_trial()
        await service.wait_for_trial_completion()
        assert service.last_trial is not None
        assert service.last_trial.outcome == "rolled_back"
        assert service.last_trial.reason == "timeout"
        assert service.last_trial.finished_at == now

        # Re-reading from disk sees the persisted rolled_back outcome
        persisted = store.load()
        assert persisted is not None
        assert persisted.outcome == "rolled_back"
        assert persisted.reason == "timeout"

    def test_state_store_handles_absent_and_corrupt_file(self, tmp_path: Path) -> None:
        state_path = tmp_path / "last_trial.json"
        store = TrialStateStore(state_path)
        assert store.load() is None

        state_path.write_text("{not-json", encoding="utf-8")
        assert store.load() is None

    async def test_recovery_retries_transient_read_error_after_empty_checkpoints(
        self, tmp_path: Path
    ) -> None:
        """Finding 1 Scenario C: a read error right after empty Checkpoints must retry."""

        class _FlakyRecoveryBackend(InMemoryNetworkManagerBackend):
            def __init__(self) -> None:
                super().__init__()
                self.connected_checks = 0
                self.removed_ids: list[str] = []

            async def list_active_checkpoints(self) -> list[str]:
                return []

            async def is_wifi_profile_connected(self, network_id: str) -> bool:
                self.connected_checks += 1
                if self.connected_checks == 1:
                    raise NetworkManagerUnavailableError("transient read error")
                return network_id == "new-id"

            async def remove_wifi_profile(self, network_id: str) -> None:
                self.removed_ids.append(network_id)

        state_path = tmp_path / "last_trial.json"
        store = TrialStateStore(state_path)
        store.save(
            network.WifiTrial(
                network_id="new-id",
                replaces_network_id="old-id",
                ssid="household",
                outcome="running",
                reason=None,
                started_at=datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
                finished_at=None,
            )
        )

        backend = _FlakyRecoveryBackend()
        service = NetworkHelperService(
            backend,
            state_path=state_path,
            trial_timeout_s=5,
        )
        await service.reconcile_startup_trial()
        await service.wait_for_trial_completion()
        assert service.last_trial is not None
        assert service.last_trial.outcome == "connected"
        assert service.last_trial.reason is None
        assert backend.connected_checks >= 2
        assert backend.removed_ids == ["old-id"]

    async def test_in_memory_trial_and_recovery_require_default_route_or_gateway(
        self, tmp_path: Path
    ) -> None:
        """InMemoryNetworkManagerBackend enforces the same default-route rule as D-Bus."""
        from ipaddress import IPv4Address

        # 1. No Ethernet, no default route, no gateway -> connect rolls back with timeout
        backend = InMemoryNetworkManagerBackend(
            ethernet_up=False,
            wifi_has_default_route=False,
            wifi_gateway=None,
        )
        pid = backend.seed_wifi_profile(ssid="no-route-net")
        service = NetworkHelperService(backend, state_path=tmp_path / "t1.json")
        await service.connect(network.ConnectArgs(network_id=pid))
        await service.wait_for_trial_completion()
        assert service.last_trial is not None
        assert service.last_trial.outcome == "rolled_back"
        assert service.last_trial.reason == "timeout"

        # 2. Ethernet up, Wi-Fi has gateway -> connect succeeds
        backend_eth_gw = InMemoryNetworkManagerBackend(
            ethernet_up=True,
            wifi_has_default_route=False,
            wifi_gateway=IPv4Address("192.0.2.1"),
        )
        pid2 = backend_eth_gw.seed_wifi_profile(ssid="eth-up-gw-net")
        service2 = NetworkHelperService(backend_eth_gw, state_path=tmp_path / "t2.json")
        await service2.connect(network.ConnectArgs(network_id=pid2))
        await service2.wait_for_trial_completion()
        assert service2.last_trial is not None
        assert service2.last_trial.outcome == "connected"
        assert await backend_eth_gw.is_wifi_profile_connected(pid2) is True

        # 3. Ethernet up, Wi-Fi has no gateway -> connect rolls back
        backend_eth_no_gw = InMemoryNetworkManagerBackend(
            ethernet_up=True,
            wifi_has_default_route=False,
            wifi_gateway=None,
        )
        pid3 = backend_eth_no_gw.seed_wifi_profile(ssid="eth-up-no-gw-net")
        service3 = NetworkHelperService(backend_eth_no_gw, state_path=tmp_path / "t3.json")
        await service3.connect(network.ConnectArgs(network_id=pid3))
        await service3.wait_for_trial_completion()
        assert service3.last_trial is not None
        assert service3.last_trial.outcome == "rolled_back"
        assert service3.last_trial.reason == "timeout"

        # 4. No Ethernet, active connection is default without gateway -> connected
        backend_def = InMemoryNetworkManagerBackend(
            ethernet_up=False,
            wifi_has_default_route=True,
            wifi_gateway=None,
        )
        pid4 = backend_def.seed_wifi_profile(ssid="default-no-gw-net", active=True)
        assert await backend_def.is_wifi_profile_connected(pid4) is True

        # 5. Recovery check (is_wifi_profile_connected): active profile without route is False,
        # both with Ethernet down and with Ethernet up (no Wi-Fi gateway).
        backend_noroute = InMemoryNetworkManagerBackend(
            ethernet_up=False,
            wifi_has_default_route=False,
            wifi_gateway=None,
        )
        old_id = backend_noroute.seed_wifi_profile(ssid="stable-net", active=False)
        pid5 = backend_noroute.seed_wifi_profile(ssid="active-no-route", active=True)
        assert await backend_noroute.is_wifi_profile_connected(pid5) is False

        backend_noroute.ethernet_up = True
        assert await backend_noroute.is_wifi_profile_connected(pid5) is False
        # Even with wifi_has_default_route=True, Ethernet is default so Wi-Fi needs a gateway.
        backend_noroute.wifi_has_default_route = True
        assert await backend_noroute.is_wifi_profile_connected(pid5) is False

        # Full startup recovery with active routeless replacement does not commit or delete old.
        backend_noroute.ethernet_up = False
        backend_noroute.wifi_has_default_route = False
        state_path = tmp_path / "t5_recovery.json"
        TrialStateStore(state_path).save(
            network.WifiTrial(
                network_id=pid5,
                replaces_network_id=old_id,
                ssid="active-no-route",
                outcome="running",
                reason=None,
                started_at=datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
                finished_at=None,
            )
        )
        service5 = NetworkHelperService(backend_noroute, state_path=state_path)
        await service5.reconcile_startup_trial()
        await service5.wait_for_trial_completion()
        assert service5.last_trial is not None
        assert service5.last_trial.outcome == "rolled_back"
        assert service5.last_trial.reason == "timeout"
        assert old_id in backend_noroute.profiles

    async def test_in_memory_active_password_change_copies_settings_and_drops_nm_metadata(
        self, tmp_path: Path
    ) -> None:
        """InMemoryNetworkManagerBackend copies extra settings and drops NM metadata/802-1x."""
        from pydantic import SecretStr

        backend = InMemoryNetworkManagerBackend()
        old_id = backend.seed_wifi_profile(
            ssid="static-inmem",
            password="old-password-1",
            hidden=True,
            priority=10,
            autoconnect=False,
            extra_settings={
                "connection": {"timestamp": 1_700_000_000, "interface-name": "wlan0"},
                "802-11-wireless": {"seen-bssids": ["02:00:00:00:00:01"]},
                "802-1x": {"eap": ["peap"], "identity": "station-user"},
                "ipv4": {"method": "manual", "gateway": "192.0.2.1"},
                "user": {"data": {"note": "keep-me"}},
            },
            active=True,
        )
        service = NetworkHelperService(backend, state_path=tmp_path / "r2.json")
        res = await service.update_network(
            network.UpdateNetworkArgs(network_id=old_id, password=SecretStr("new-password-2"))
        )
        assert res.trial is not None
        new_id = res.trial.network_id
        await service.wait_for_trial_completion()
        assert service.last_trial is not None
        assert service.last_trial.outcome == "connected"
        assert old_id not in backend.profiles
        cloned = backend.profiles[new_id]
        assert cloned.autoconnect is False
        assert cloned.hidden is True
        assert cloned.priority == 10
        assert cloned.extra_settings["connection"]["interface-name"] == "wlan0"
        assert "timestamp" not in cloned.extra_settings.get("connection", {})
        assert "seen-bssids" not in cloned.extra_settings.get("802-11-wireless", {})
        assert "802-1x" not in cloned.extra_settings
        assert cloned.extra_settings["ipv4"] == {"method": "manual", "gateway": "192.0.2.1"}
        assert cloned.extra_settings["user"] == {"data": {"note": "keep-me"}}

    async def test_in_memory_last_uplink_without_default_route_and_while_activating(
        self, tmp_path: Path
    ) -> None:
        """InMemoryNetworkManagerBackend enforces R3 without default route and while activating."""
        from silvasonic.network_helper.backend import LastUplinkError

        # 1. Connected without default route, Ethernet down
        backend = InMemoryNetworkManagerBackend(
            ethernet_up=False,
            wifi_has_default_route=False,
            wifi_gateway=None,
        )
        pid = backend.seed_wifi_profile(ssid="no-route-inmem", active=True)
        service = NetworkHelperService(backend, state_path=tmp_path / "r3a.json")
        with pytest.raises(LastUplinkError):
            await service.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
        with pytest.raises(LastUplinkError):
            await service.remove_network(network.RemoveNetworkArgs(network_id=pid, confirm=False))

        # 2. Activating (being connected), Ethernet down
        backend2 = InMemoryNetworkManagerBackend(ethernet_up=False)
        pid2 = backend2.seed_wifi_profile(ssid="activating-inmem", activating=True)
        service2 = NetworkHelperService(backend2, state_path=tmp_path / "r3b.json")
        with pytest.raises(LastUplinkError):
            await service2.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
        with pytest.raises(LastUplinkError):
            await service2.remove_network(network.RemoveNetworkArgs(network_id=pid2, confirm=False))

        # With Ethernet up, both go through without confirm
        backend2.ethernet_up = True
        await service2.remove_network(network.RemoveNetworkArgs(network_id=pid2, confirm=False))
        assert pid2 not in backend2.profiles

        # With confirm=True, switching off while activating goes through without Ethernet
        backend2.ethernet_up = False
        backend2.seed_wifi_profile(ssid="activating-inmem-2", activating=True)
        radio = await service2.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=True))
        assert radio.enabled is False

    async def test_in_memory_metered_and_null_connected_at(self) -> None:
        """InMemoryNetworkManagerBackend reports metered and keeps connected_at null by default."""
        backend = InMemoryNetworkManagerBackend(ethernet_up=True, ethernet_metered=True)
        pid = backend.seed_wifi_profile(ssid="metered-inmem", active=True)
        st_eth = await backend.get_radio_state()
        assert st_eth.uplink is not None
        assert st_eth.uplink.type == "ethernet"
        assert st_eth.uplink.metered is True
        assert st_eth.uplink.connected_at is None
        assert st_eth.wifi.link is not None
        assert st_eth.wifi.link.network_id == pid
        assert st_eth.wifi.link.connected_at is None

        backend.ethernet_up = False
        backend.wifi_metered = True
        st_wifi = await backend.get_radio_state()
        assert st_wifi.uplink is not None
        assert st_wifi.uplink.type == "wifi"
        assert st_wifi.uplink.metered is True
        assert st_wifi.uplink.connected_at is None
