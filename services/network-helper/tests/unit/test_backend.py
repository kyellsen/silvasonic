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
from silvasonic.network_helper.backend import InMemoryNetworkManagerBackend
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
        assert service.last_trial is not None
        assert service.last_trial.outcome == "rolled_back"
        assert service.last_trial.reason == "timeout"
        assert service.last_trial.finished_at == now

        # Re-reading from disk sees the persisted rolled_back outcome
        persisted = store.load_raw()
        assert persisted is not None
        assert persisted.outcome == "rolled_back"
        assert persisted.reason == "timeout"

    def test_state_store_handles_absent_and_corrupt_file(self, tmp_path: Path) -> None:
        state_path = tmp_path / "last_trial.json"
        store = TrialStateStore(state_path)
        assert store.load_raw() is None

        state_path.write_text("{not-json", encoding="utf-8")
        assert store.load_raw() is None
