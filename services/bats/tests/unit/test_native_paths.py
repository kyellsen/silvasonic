"""Unit tests for Bats SILVASONIC_DATA_ROOT path resolution and watchdog touch cadence.

Covers S6-4 (ADR-0042 §2.4, §2.10, E-5):
- ``SILVASONIC_DATA_ROOT`` derives ``RECORDINGS_DIR``, ``WORKSPACE_DIR``, and
  ``BATS_MODEL_DIR`` (``<data_root>/models/bats``).
- Legacy ``/data/...`` and ``/app/models`` defaults remain intact when unset (E-5).
- ``BatsService._open_model`` touches ``health.touch()`` before loading weights and
  before running the self-test so ``WATCHDOG=1`` stays well inside ``WatchdogSec=180s``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.bats import service as bats_service
from silvasonic.bats.selftest import SelfTestResult
from silvasonic.bats.service import BatsService
from silvasonic.bats.settings import BatsEnvSettings

_PATH_ENV_KEYS = (
    "SILVASONIC_DATA_ROOT",
    "SILVASONIC_RECORDINGS_DIR",
    "SILVASONIC_WORKSPACE_DIR",
    "SILVASONIC_BATS_DIR",
    "SILVASONIC_MODELS_DIR",
    "SILVASONIC_BATS_MODEL_DIR",
    "SILVASONIC_WORKER_MARKER_REQUIRED",
    "SILVASONIC_WORKER_MARKERS_DIR",
    "SILVASONIC_MARKER_POLL_INTERVAL_S",
)

_PASSED = SelfTestResult(segment_deviation=1e-6, logit_deviation=1e-6, blas_core="TestCore")


@pytest.mark.unit
class TestBatsNativePaths:
    """S6-4: Bats resolves paths via ``SILVASONIC_DATA_ROOT`` with E-5 defaults."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in _PATH_ENV_KEYS:
            monkeypatch.delenv(key, raising=False)

    def test_legacy_container_defaults_when_data_root_unset(self) -> None:
        """E-5: Legacy ``/data/...`` and ``/app/models`` defaults hold when unset."""
        cfg = BatsEnvSettings()
        assert cfg.RECORDINGS_DIR == "/data/recorder"
        assert cfg.WORKSPACE_DIR == "/data/bats"
        assert cfg.BATS_MODEL_DIR == "/app/models"
        assert cfg.WORKER_MARKER_REQUIRED is False
        assert cfg.MARKER_POLL_INTERVAL_S == 2.0

    def test_data_root_resolves_recordings_workspace_and_model_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``SILVASONIC_DATA_ROOT`` derives recorder, bats workspace, and models/bats."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        cfg = BatsEnvSettings()
        assert Path(cfg.RECORDINGS_DIR) == tmp_path / "recorder"
        assert Path(cfg.WORKSPACE_DIR) == tmp_path / "bats"
        assert Path(cfg.BATS_MODEL_DIR) == tmp_path / "models" / "bats"

        svc = BatsService()
        assert svc.recordings_dir == tmp_path / "recorder"
        assert svc.model_dir == tmp_path / "models" / "bats"
        assert svc.clips_dir == tmp_path / "bats" / "clips"

    def test_explicit_overrides_win_and_empty_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit env vars override DATA_ROOT; whitespace/empty falls back cleanly."""
        custom_models = tmp_path / "custom-bats-models"
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        monkeypatch.setenv("SILVASONIC_BATS_MODEL_DIR", str(custom_models))
        monkeypatch.setenv("SILVASONIC_WORKSPACE_DIR", "")
        monkeypatch.setenv("SILVASONIC_RECORDINGS_DIR", "  ")

        cfg = BatsEnvSettings()
        assert Path(cfg.BATS_MODEL_DIR) == custom_models
        assert Path(cfg.WORKSPACE_DIR) == tmp_path / "bats"
        assert Path(cfg.RECORDINGS_DIR) == tmp_path / "recorder"

    @pytest.mark.asyncio
    async def test_open_model_touches_watchdog_before_load_and_selftest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_classifier: Any
    ) -> None:
        """Model load and self-test each touch health.touch() for WatchdogSec=180s."""
        monkeypatch.setenv("SILVASONIC_DATA_ROOT", str(tmp_path))
        svc = BatsService()
        order: list[str] = []

        def open_model(model_dir: Path, threads: int) -> Any:
            order.append(f"load:{model_dir.name}:{threads}")
            return fake_classifier()

        def check(_model: Any) -> SelfTestResult:
            order.append("self_test")
            return _PASSED

        with (
            patch.object(svc.health, "touch", side_effect=lambda: order.append("touch")),
            patch.object(bats_service, "BsgBatModel", side_effect=open_model),
            patch.object(bats_service, "self_test", side_effect=check),
        ):
            await svc._open_model()

        assert order == ["touch", "load:bats:1", "touch", "self_test"]
