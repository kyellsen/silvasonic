"""Unit tests for pure trial-state persistence logic (ADR-0048).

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
from silvasonic.network_helper.service import TrialStateStore


@pytest.mark.unit
class TestTrialStateStore:
    """Pure on-disk persistence and crash recovery of ``last_trial.json``."""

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

    def test_state_store_handles_absent_and_corrupt_file(self, tmp_path: Path) -> None:
        state_path = tmp_path / "last_trial.json"
        store = TrialStateStore(state_path)
        assert store.load() is None

        state_path.write_text("{not-json", encoding="utf-8")
        assert store.load() is None
