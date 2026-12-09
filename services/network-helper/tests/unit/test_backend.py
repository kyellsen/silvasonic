"""Unit tests for ADR-0048 safety rules and checkpoint trial orchestration."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from silvasonic.core.schemas import network
from silvasonic.network_helper.backend import (
    DEFAULT_TRIAL_TIMEOUT_S,
    InMemoryNetworkManagerBackend,
    LastUplinkError,
    ProfileNotFoundError,
    TrialResult,
    TrialRunningError,
)
from silvasonic.network_helper.service import NetworkHelperService, TrialStateStore


@pytest.mark.unit
class TestWifiClientProfileFiltering:
    """Ethernet, VPN, and setup AP profiles are invisible and refused."""

    async def test_non_wifi_client_profiles_are_hidden_and_refused(self) -> None:
        backend = InMemoryNetworkManagerBackend()
        wifi_id = backend.seed_wifi_profile(ssid="home-wifi", password="example-password")
        backend.seed_non_wifi_profile(profile_id="eth-1", connection_type="802-3-ethernet")
        backend.seed_non_wifi_profile(profile_id="vpn-1", connection_type="vpn")
        backend.seed_non_wifi_profile(
            profile_id="ap-1",
            connection_type="802-11-wireless",
            mode="ap",
            ssid="Silvasonic-abcd",
        )
        service = NetworkHelperService(backend)

        listed = await service.list_networks()
        assert [item.id for item in listed.items] == [wifi_id]

        for forbidden_id in ("eth-1", "vpn-1", "ap-1", "does-not-exist"):
            with pytest.raises(ProfileNotFoundError):
                await service.update_network(
                    network.UpdateNetworkArgs(network_id=forbidden_id, priority=1)
                )
            with pytest.raises(ProfileNotFoundError):
                await service.remove_network(
                    network.RemoveNetworkArgs(network_id=forbidden_id, confirm=True)
                )
            with pytest.raises(ProfileNotFoundError):
                await service.connect(network.ConnectArgs(network_id=forbidden_id))


@pytest.mark.unit
class TestLastUplinkProtection:
    """Cutting the only uplink requires explicit confirm=True."""

    async def test_disable_wifi_requires_confirm_when_wifi_is_only_uplink(self) -> None:
        backend = InMemoryNetworkManagerBackend(wifi_enabled=True, ethernet_up=False)
        backend.seed_wifi_profile(ssid="home-wifi", password="example-password", active=True)
        service = NetworkHelperService(backend)

        with pytest.raises(LastUplinkError):
            await service.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
        assert backend.wifi_enabled is True

        radio = await service.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=True))
        assert radio.enabled is False
        assert radio.link is None

    async def test_disable_wifi_allowed_without_confirm_when_ethernet_is_up(self) -> None:
        backend = InMemoryNetworkManagerBackend(wifi_enabled=True, ethernet_up=True)
        backend.seed_wifi_profile(ssid="home-wifi", password="example-password", active=True)
        service = NetworkHelperService(backend)

        radio = await service.update_wifi(network.UpdateWifiArgs(enabled=False, confirm=False))
        assert radio.enabled is False

    async def test_remove_active_wifi_requires_confirm_when_only_uplink(self) -> None:
        backend = InMemoryNetworkManagerBackend(wifi_enabled=True, ethernet_up=False)
        active_id = backend.seed_wifi_profile(
            ssid="home-wifi", password="example-password", active=True
        )
        inactive_id = backend.seed_wifi_profile(ssid="guest-wifi", password=None, active=False)
        service = NetworkHelperService(backend)

        # Inactive profile can always be removed without confirm
        await service.remove_network(
            network.RemoveNetworkArgs(network_id=inactive_id, confirm=False)
        )
        assert inactive_id not in backend.profiles

        # Active sole uplink refused without confirm
        with pytest.raises(LastUplinkError):
            await service.remove_network(
                network.RemoveNetworkArgs(network_id=active_id, confirm=False)
            )
        assert active_id in backend.profiles

        # Allowed with confirm=True
        await service.remove_network(network.RemoveNetworkArgs(network_id=active_id, confirm=True))
        assert active_id not in backend.profiles


@pytest.mark.unit
class TestCheckpointTrials:
    """Checkpoint creation, commit, rollback, write-lock, and active password replacement."""

    async def test_connect_success_destroys_checkpoint_and_records_outcome(
        self, tmp_path: Path
    ) -> None:
        state_path = tmp_path / "last_trial.json"
        backend = InMemoryNetworkManagerBackend(
            trial_delay_s=0.05,
            next_trial_result=TrialResult(connected=True),
        )
        target_id = backend.seed_wifi_profile(ssid="new-wifi", password="example-password")
        service = NetworkHelperService(backend, state_path=state_path)

        trial = await service.connect(network.ConnectArgs(network_id=target_id))
        assert trial.outcome == "running"
        assert trial.finished_at is None
        assert len(backend.checkpoints_created) == 1
        assert backend.checkpoints_created[0]["rollback_timeout_s"] == DEFAULT_TRIAL_TIMEOUT_S
        assert backend.checkpoints_created[0]["delete_new_connections"] is True

        # Reads succeed while trial is running; writes are refused with TrialRunningError
        status_mid = await service.status()
        assert status_mid.last_trial is not None and status_mid.last_trial.outcome == "running"
        await service.list_networks()
        await service.scan()

        with pytest.raises(TrialRunningError):
            await service.add_network(network.AddNetworkArgs(ssid="other"))
        with pytest.raises(TrialRunningError):
            await service.update_wifi(network.UpdateWifiArgs(country="AT"))
        with pytest.raises(TrialRunningError):
            await service.remove_network(network.RemoveNetworkArgs(network_id=target_id))
        with pytest.raises(TrialRunningError):
            await service.connect(network.ConnectArgs(network_id=target_id))

        await service.wait_for_trial_completion()

        assert len(backend.checkpoints_destroyed) == 1
        assert backend.checkpoints_rolled_back == []
        status_after = await service.status()
        assert status_after.last_trial is not None
        assert status_after.last_trial.outcome == "connected"
        assert status_after.last_trial.finished_at is not None

        # Persisted outcome survives a fresh service instance (restart)
        restarted = NetworkHelperService(backend, state_path=state_path)
        assert restarted.last_trial is not None
        assert restarted.last_trial.outcome == "connected"
        assert "example-password" not in state_path.read_text(encoding="utf-8")

    async def test_active_password_update_success_replaces_old_profile(self) -> None:
        backend = InMemoryNetworkManagerBackend(
            next_trial_result=TrialResult(connected=True),
        )
        old_id = backend.seed_wifi_profile(
            ssid="household",
            password="old-password-123",
            priority=10,
            active=True,
        )
        service = NetworkHelperService(backend)

        updated = await service.update_network(
            network.UpdateNetworkArgs(network_id=old_id, password=SecretStr("new-password-456"))
        )
        assert updated.trial is not None
        assert updated.network is None
        assert updated.trial.replaces_network_id == old_id
        new_id = updated.trial.network_id
        assert new_id != old_id
        # Old profile still exists until trial finishes
        assert old_id in backend.profiles

        await service.wait_for_trial_completion()

        assert old_id not in backend.profiles
        assert new_id in backend.profiles
        assert backend.active_wifi_id == new_id
        assert len(backend.checkpoints_destroyed) == 1

    async def test_active_password_update_failure_rolls_back_and_keeps_old_profile(self) -> None:
        backend = InMemoryNetworkManagerBackend(
            next_trial_result=TrialResult(connected=False, reason="wrong_password"),
        )
        old_id = backend.seed_wifi_profile(
            ssid="household",
            password="old-password-123",
            priority=10,
            active=True,
        )
        service = NetworkHelperService(backend)

        updated = await service.update_network(
            network.UpdateNetworkArgs(network_id=old_id, password=SecretStr("wrong-password-999"))
        )
        assert updated.trial is not None
        new_id = updated.trial.network_id

        await service.wait_for_trial_completion()

        assert len(backend.checkpoints_rolled_back) == 1
        assert old_id in backend.profiles
        assert new_id not in backend.profiles  # DELETE_NEW_CONNECTIONS removed it
        assert backend.active_wifi_id == old_id
        assert service.last_trial is not None
        assert service.last_trial.outcome == "rolled_back"
        assert service.last_trial.reason == "wrong_password"

    def test_state_store_recovers_orphaned_running_trial_on_restart(self, tmp_path: Path) -> None:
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
        loaded = store.load(now=now)
        assert loaded is not None
        assert loaded.outcome == "rolled_back"
        assert loaded.reason == "timeout"
        assert loaded.finished_at == now
