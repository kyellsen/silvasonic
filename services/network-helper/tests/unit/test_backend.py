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
