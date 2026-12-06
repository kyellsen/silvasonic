"""Unit tests for MicrophoneStateEvaluator, ReconciliationLoop, and NudgeSubscriber.

Covers device eligibility evaluation, reconciliation triggering, and Redis
pub/sub message handling.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import ScanResult
from silvasonic.controller.reconciler import (
    UNHEALTHY_AFTER_FAILED_CYCLES,
    CycleAbortedError,
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from sqlalchemy.exc import OperationalError


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------
def _make_spec(**overrides: Any) -> Tier2ServiceSpec:
    """Create a minimal Tier2ServiceSpec for testing."""
    defaults: dict[str, Any] = {
        "image": "localhost/silvasonic_recorder:latest",
        "name": "silvasonic-recorder-test",
        "network": "silvasonic-net",
        "memory_limit": "512m",
        "cpu_limit": 1.0,
        "oom_score_adj": -999,
        "labels": {
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": "recorder",
        },
    }
    defaults.update(overrides)
    return Tier2ServiceSpec(**defaults)


class FakeEvaluator(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    """Fake evaluator to replace heavy mocking, per testing.md."""

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        return super().__new__(cls)

    def __init__(
        self,
        specs: list[Tier2ServiceSpec] | None = None,
        error: Exception | None = None,
        failed: set[str] | None = None,
    ) -> None:
        """Initialize with static specs, an error to raise, or failed hardware ids."""
        self.specs = specs or []
        self.error = error
        self.failed_hardware_ids = frozenset(failed or ())

    async def evaluate(self, session: Any) -> list[Tier2ServiceSpec]:
        if self.error:
            raise self.error
        return self.specs


# ===================================================================
# MicrophoneStateEvaluator
# ===================================================================


class FakeResult:
    def __init__(self, items: list[Any]) -> None:
        """Initialize FakeResult with static items."""
        self._items = items

    def scalars(self) -> FakeResult:
        return self

    def all(self) -> list[Any]:
        return self._items


class FakeSession:
    """Structural double of AsyncSession, no subclass, hence evaluate()'s `ty: ignore`."""

    def __init__(self, microphones: list[Any], profile: Any = None) -> None:
        """Initialize FakeSession with static microphones and profile."""
        self._microphones = microphones
        self._profile = profile

    async def execute(self, stmt: Any) -> FakeResult:
        return FakeResult(self._microphones)

    async def get(self, model: Any, ident: Any) -> Any:
        return self._profile


@pytest.mark.unit
class TestMicrophoneStateEvaluator:
    """Tests for MicrophoneStateEvaluator edge cases using FakeSession doubles."""

    async def test_evaluate_no_eligible_microphones(self) -> None:
        """evaluate() returns empty list when no microphones match criteria."""
        session = FakeSession(microphones=[])

        evaluator = MicrophoneStateEvaluator()
        specs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert len(specs) == 0

    async def test_evaluate_missing_profile(self) -> None:
        """evaluate() skips device when linked profile is missing."""
        device = MagicMock()
        device.hardware_id = "mic-02"
        device.profile_slug = "nonexistent"
        device.hardware = {}

        session = FakeSession(microphones=[device], profile=None)

        evaluator = MicrophoneStateEvaluator()
        specs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert len(specs) == 0

    async def test_evaluate_missing_profile_rate_limited(self) -> None:
        """Second call for same device+slug logs debug instead of warning."""
        device = MagicMock()
        device.hardware_id = "mic-02"
        device.profile_slug = "nonexistent"
        device.hardware = {}

        session = FakeSession(microphones=[device], profile=None)

        evaluator = MicrophoneStateEvaluator()

        # First call — should log warning
        with patch("silvasonic.controller.reconciler.log") as mock_log:
            await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]
            mock_log.warning.assert_called_once()
            mock_log.debug.assert_called_once()  # reconciler.evaluated

        # Second call — same device+slug → debug only, no new warning
        with patch("silvasonic.controller.reconciler.log") as mock_log:
            await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]
            mock_log.warning.assert_not_called()
            # 2 debug calls: missing_profile (rate-limited) + reconciler.evaluated
            assert mock_log.debug.call_count == 2

    async def test_spec_build_failed_skips_device(self) -> None:
        """Evaluator skips microphones where build_recorder_spec raises."""
        device = MagicMock()
        device.hardware_id = "broken-mic"
        device.connection_state = "connected"
        device.enabled = True
        device.enrollment_state = "enrolled"
        device.profile_slug = "broken_profile"

        profile = MagicMock()
        profile.slug = "broken_profile"

        session = FakeSession(microphones=[device], profile=profile)

        evaluator = MicrophoneStateEvaluator()

        with patch(
            "silvasonic.controller.reconciler.build_recorder_spec",
            side_effect=ValueError("invalid config"),
        ):
            specs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert len(specs) == 0
        # K-01: the reconciler keeps this microphone's running Recorder
        assert evaluator.failed_hardware_ids == {"broken-mic"}

    async def test_spec_build_failure_is_forgotten_once_the_spec_builds(self) -> None:
        """failed_hardware_ids holds only the failures of the latest evaluate()."""
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.profile_slug = "fixed_profile"
        profile = MagicMock()
        profile.slug = "fixed_profile"
        session = FakeSession(microphones=[device], profile=profile)
        evaluator = MicrophoneStateEvaluator()
        spec = _make_spec()

        with patch(
            "silvasonic.controller.reconciler.build_recorder_spec",
            side_effect=[ValueError("invalid config"), spec],
        ):
            await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]
            assert evaluator.failed_hardware_ids == {"mic-01"}
            specs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert specs == [spec]
        assert evaluator.failed_hardware_ids == frozenset()


# ===================================================================
# ReconciliationLoop
# ===================================================================


@pytest.mark.unit
class TestReconciliationLoop:
    """Tests for the ReconciliationLoop class."""

    def test_trigger_sets_event(self) -> None:
        """trigger() sets the asyncio Event for immediate reconciliation."""
        mgr = MagicMock()
        loop = ReconciliationLoop(mgr, interval=1.0)

        assert not loop._trigger_event.is_set()
        loop.trigger()
        assert loop._trigger_event.is_set()

    async def test_reconcile_once_passes_desired_and_actual_to_sync(self) -> None:
        """Contract: _reconcile_once feeds evaluated specs and running containers to sync_state.

        This is the core reconciliation contract (ADR-0017):
        desired state (from DB evaluation) + actual state (from Podman)
        → sync_state(desired, actual) to converge the system.
        """
        mgr = MagicMock()
        mgr.list_managed.return_value = [{"name": "existing"}]
        mock_spec = _make_spec()

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([mock_spec]),
            sys_evaluator=FakeEvaluator([]),
            interval=1.0,
        )

        with patch("silvasonic.controller.reconciler.get_session") as mock_session:
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        # Core contract: sync_state receives desired specs and actual containers
        mgr.sync_state.assert_called_once()
        desired, actual = mgr.sync_state.call_args[0]
        assert desired == [mock_spec]
        assert actual == [{"name": "existing"}]

    async def test_reconcile_once_with_scanner_calls_rescan(self) -> None:
        """_reconcile_once() calls _rescan_hardware when scanner is present."""
        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state = MagicMock()

        scanner = MagicMock()
        matcher = MagicMock()
        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=matcher,
            hardware_evaluator=FakeEvaluator([]),
            sys_evaluator=FakeEvaluator([]),
            interval=1.0,
        )

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch.object(loop, "_rescan_hardware", new_callable=AsyncMock) as mock_rescan,
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()
            await loop._reconcile_once()

        mock_rescan.assert_awaited_once()

    async def test_rescan_hardware_upserts_devices_with_matcher(self) -> None:
        """_rescan_hardware upserts detected devices with profile matching."""
        from silvasonic.controller.device_scanner import DeviceInfo
        from silvasonic.controller.profile_matcher import MatchResult

        mgr = MagicMock()
        scanner = MagicMock()
        matcher = MagicMock()

        device_info = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic 384K",
            alsa_device="hw:2,0",
            usb_vendor_id="16d0",
            usb_product_id="0b40",
            usb_serial="ABC",
        )
        scanner.scan.return_value = ScanResult(devices=[device_info])

        match_result = MatchResult(
            profile_slug="ultramic_384",
            score=100,
            auto_enroll=True,
        )
        matcher.match = AsyncMock(return_value=match_result)

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=matcher,
            interval=1.0,
        )

        mock_session = AsyncMock()
        # Mock connected microphones query for disconnect-marking
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        with (
            patch(
                "silvasonic.controller.reconciler.get_session",
            ) as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=MagicMock(hardware={}),
            ) as mock_upsert,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()
            await loop._rescan_hardware()

        mock_upsert.assert_awaited_once()
        # Should have been called with profile_slug from matcher
        call_kwargs = mock_upsert.call_args
        assert call_kwargs.kwargs["profile_slug"] == "ultramic_384"
        assert call_kwargs.kwargs["enrollment_state"] == "enrolled"

    async def test_rescan_hardware_sets_workspace_name(self) -> None:
        """_rescan_hardware persists workspace_name on enrolled microphones.

        Regression test for Bug #1: The Controller must compute and store
        ``microphones.workspace_name`` during enrollment. The Processor Indexer
        uses this column to resolve filesystem paths to the device's identity.

        If this test fails, the cross-service contract is broken and the
        Indexer will silently skip all recordings (``device_not_registered``).

        See: Log Analysis Report 2026-03-30 — Bug #1 (Name-Mismatch).
        """
        from silvasonic.controller.device_scanner import DeviceInfo
        from silvasonic.controller.profile_matcher import MatchResult

        mgr = MagicMock()
        scanner = MagicMock()
        matcher = MagicMock()

        device_info = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic 384K EVO",
            alsa_device="hw:2,0",
            usb_vendor_id="0869",
            usb_product_id="0389",
            usb_serial="00000000034F",
        )
        scanner.scan.return_value = ScanResult(devices=[device_info])

        match_result = MatchResult(
            profile_slug="ultramic_384_evo",
            score=100,
            auto_enroll=True,
        )
        matcher.match = AsyncMock(return_value=match_result)

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=matcher,
            interval=1.0,
        )

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        # Mock device returned by upsert — starts without workspace_name
        mock_device = MagicMock()
        mock_device.hardware_id = "0869-0389-00000000034F"
        mock_device.hardware = {
            "usb_serial": "00000000034F",
            "usb_vendor_id": "0869",
            "usb_product_id": "0389",
        }
        mock_device.workspace_name = None
        mock_device.profile_slug = "ultramic_384_evo"

        with (
            patch(
                "silvasonic.controller.reconciler.get_session",
            ) as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=mock_device,
            ),
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()
            await loop._rescan_hardware()

        # Critical assertion: workspace_name must be set
        assert mock_device.workspace_name == "ultramic-384-evo-034f", (
            f"Contract violation: Reconciler did not set workspace_name. "
            f"Microphone '{mock_device.hardware_id}' has workspace_name="
            f"{mock_device.workspace_name!r} instead of 'ultramic-384-evo-034f'."
        )

    async def test_rescan_hardware_respects_manual_enrollment_workspace_name(self) -> None:
        """_rescan_hardware persists workspace_name on manually enrolled microphones.

        Regression test: When auto_enroll is False, but the device object loaded
        from DB already contains a profile_slug, generate_workspace_name must still
        run to ensure cross-service processor contract is fulfilled.
        """
        from silvasonic.controller.device_scanner import DeviceInfo
        from silvasonic.controller.profile_matcher import MatchResult

        mgr = MagicMock()
        scanner = MagicMock()
        matcher = MagicMock()

        device_info = DeviceInfo(
            alsa_card_index=2,
            alsa_name="UltraMic 384K EVO",
            alsa_device="hw:2,0",
            usb_vendor_id="0869",
            usb_product_id="0389",
            usb_serial="00000000034F",
        )
        scanner.scan.return_value = ScanResult(devices=[device_info])

        # auto_enroll is FALSE here (manual UI assignment scenario)
        match_result = MatchResult(
            profile_slug=None,
            score=0,
            auto_enroll=False,
        )
        matcher.match = AsyncMock(return_value=match_result)

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=matcher,
            interval=1.0,
        )

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        # Mock device returned by upsert — starts without workspace_name, but HAS a profile_slug!
        mock_device = MagicMock()
        mock_device.hardware_id = "0869-0389-00000000034F"
        mock_device.hardware = {
            "usb_serial": "00000000034F",
            "usb_vendor_id": "0869",
            "usb_product_id": "0389",
        }
        mock_device.workspace_name = None
        mock_device.profile_slug = "ultramic_384_evo"  # Simulates persistent manual assignment

        with (
            patch(
                "silvasonic.controller.reconciler.get_session",
            ) as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=mock_device,
            ),
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()
            await loop._rescan_hardware()

        # Critical assertion: workspace_name must be set, because mock_device.profile_slug is truthy
        assert mock_device.workspace_name == "ultramic-384-evo-034f", (
            f"Contract violation: Reconciler did not set workspace_name for manually "
            f"enrolled device. Microphone '{mock_device.hardware_id}' has workspace_name="
            f"{mock_device.workspace_name!r} instead of 'ultramic-384-evo-034f'."
        )

    async def test_rescan_hardware_without_matcher(self) -> None:
        """_rescan_hardware upserts microphones with pending state when no matcher."""
        from silvasonic.controller.device_scanner import DeviceInfo

        mgr = MagicMock()
        scanner = MagicMock()

        device_info = DeviceInfo(
            alsa_card_index=0,
            alsa_name="Generic USB",
            alsa_device="hw:0,0",
        )
        scanner.scan.return_value = ScanResult(devices=[device_info])

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=None,
            interval=1.0,
        )

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        # Provide a mock device to avoid AsyncMock fallbacks for device.profile_slug
        mock_device = MagicMock()
        mock_device.profile_slug = None

        with (
            patch(
                "silvasonic.controller.reconciler.get_session",
            ) as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=mock_device,
            ) as mock_upsert,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()
            await loop._rescan_hardware()

        call_kwargs = mock_upsert.call_args
        assert call_kwargs.kwargs["profile_slug"] is None
        assert call_kwargs.kwargs["enrollment_state"] == "pending"

    async def test_rescan_hardware_ignores_missing_within_grace_period(self) -> None:
        """_rescan_hardware does not mark microphones disconnected if within grace period."""
        mgr = MagicMock()
        scanner = MagicMock()
        scanner.scan.return_value = ScanResult(devices=[])  # No devices found

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=None,
            interval=1.0,
            grace_period_s=3.0,
        )

        mock_device = MagicMock()
        mock_device.hardware_id = "old-device-001"
        mock_device.connection_state = "connected"

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_device]
        mock_session.execute = AsyncMock(return_value=mock_result)

        with (
            patch(
                "silvasonic.controller.reconciler.get_session",
            ) as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
            patch("time.monotonic", return_value=100.0),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()

            # Initial scan, device missing -> records time but keeps connected
            await loop._rescan_hardware()
            assert mock_device.connection_state == "connected"
            assert "old-device-001" in loop._missing_microphones
            assert loop._missing_microphones["old-device-001"] == 100.0

            # Second scan 2 seconds later -> still connected
            with patch("time.monotonic", return_value=102.0):
                await loop._rescan_hardware()
            assert mock_device.connection_state == "connected"

    async def test_rescan_hardware_marks_disconnected_after_grace_period(self) -> None:
        """_rescan_hardware marks microphones disconnected after grace period expires."""
        mgr = MagicMock()
        scanner = MagicMock()
        scanner.scan.return_value = ScanResult(devices=[])

        loop = ReconciliationLoop(
            mgr,
            device_scanner=scanner,
            profile_matcher=None,
            interval=1.0,
            grace_period_s=3.0,
        )
        # Device already missing since t=100.0
        loop._missing_microphones["old-device-001"] = 100.0

        mock_device = MagicMock()
        mock_device.hardware_id = "old-device-001"
        mock_device.connection_state = "connected"

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_device]
        mock_session.execute = AsyncMock(return_value=mock_result)

        with (
            patch(
                "silvasonic.controller.reconciler.get_session",
            ) as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
            patch("time.monotonic", return_value=103.1),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()

            await loop._rescan_hardware()

        assert mock_device.connection_state == "disconnected"
        mock_session.commit.assert_awaited_once()
        assert "old-device-001" not in loop._missing_microphones

    async def test_rescan_hardware_clears_tracker_if_reconnected(self) -> None:
        """_rescan_hardware removes device from missing tracker if it reconnects during grace."""
        mgr = MagicMock()
        scanner = MagicMock()

        loop = ReconciliationLoop(mgr, device_scanner=scanner, interval=1.0)
        loop._missing_microphones["old-device-001"] = 100.0

        mock_device = MagicMock()
        mock_device.stable_device_id = "old-device-001"

        scanner.scan.return_value = ScanResult(devices=[mock_device])
        mock_session = AsyncMock()

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        mock_upserted_device = MagicMock()
        mock_upserted_device.profile_slug = None

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=mock_upserted_device,
            ),
            patch(
                "silvasonic.controller.reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()

            await loop._rescan_hardware()

        assert "old-device-001" not in loop._missing_microphones

    async def test_rescan_hardware_no_scanner(self) -> None:
        """_rescan_hardware is a no-op when scanner is None."""
        mgr = MagicMock()
        loop = ReconciliationLoop(mgr, device_scanner=None, interval=1.0)

        # Should return immediately without errors
        await loop._rescan_hardware()

    async def test_reconcile_once_hardware_eval_failure_leaves_containers_untouched(
        self,
    ) -> None:
        """K-01: a failed microphone evaluation aborts the cycle before sync_state.

        The desired state is then unknown, not empty: syncing against an empty
        list would stop every running Recorder as orphaned. The next cycle
        retries.
        """
        mgr = MagicMock()
        mgr.list_managed.return_value = [
            {"name": "silvasonic-recorder-mic", "labels": {"io.silvasonic.device_id": "mic-01"}}
        ]
        recorder = _make_spec(name="silvasonic-recorder-mic")
        worker = _make_spec(name="worker1")
        hardware = FakeEvaluator(
            error=OperationalError("SELECT ...", {}, Exception("database is locked"))
        )

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=hardware,
            sys_evaluator=FakeEvaluator([worker]),
            interval=1.0,
        )

        with patch("silvasonic.controller.reconciler.get_session") as mock_session:
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            # A real session context does not swallow the exception
            mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

            mgr.sync_state.assert_not_called()
            mgr.stop_and_remove.assert_not_called()
            mgr.start.assert_not_called()

            # The next cycle retries and reconciles as usual
            hardware.error = None
            hardware.specs = [recorder]
            await loop._reconcile_once()

        mgr.sync_state.assert_called_once()
        desired, _actual = mgr.sync_state.call_args[0]
        assert desired == [recorder, worker]

    async def test_reconcile_once_keeps_recorder_whose_spec_failed(self) -> None:
        """K-01: a microphone whose spec fails to build keeps its running Recorder.

        Without a spec it is not desired; it must still not count as orphaned.
        A Recorder whose microphone is no longer eligible is stopped as before.
        """
        kept = {
            "name": "silvasonic-recorder-broken",
            "labels": {"io.silvasonic.device_id": "mic-broken"},
        }
        orphan = {
            "name": "silvasonic-recorder-gone",
            "labels": {"io.silvasonic.device_id": "mic-gone"},
        }
        mgr = ContainerManager(MagicMock())

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator(failed={"mic-broken"}),
            sys_evaluator=FakeEvaluator([]),
            interval=1.0,
        )

        with (
            patch("silvasonic.controller.reconciler.get_session") as mock_session,
            patch.object(mgr, "list_managed", return_value=[kept, orphan]),
            patch.object(mgr, "stop_and_remove", return_value=True) as stop,
            patch.object(mgr, "start") as start,
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        stop.assert_called_once_with("silvasonic-recorder-gone")
        start.assert_not_called()

    async def test_reconcile_once_worker_eval_failure_leaves_containers_untouched(self) -> None:
        """A failed worker evaluation aborts the cycle like a failed microphone one.

        Without the worker specs every running worker would count as orphaned,
        be stopped and leave its claim behind.
        """
        mgr = MagicMock()
        mgr.list_managed.return_value = [{"name": "worker1", "labels": {}}]
        spec = _make_spec(name="recorder1")

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([spec]),
            sys_evaluator=FakeEvaluator(error=Exception("DB dead")),
            interval=1.0,
        )

        with patch("silvasonic.controller.reconciler.get_session") as mock_session:
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            # A real session context does not swallow the exception
            mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

        mgr.sync_state.assert_not_called()
        mgr.stop_and_remove.assert_not_called()


# ===================================================================
# ReconciliationLoop + ControllerStats Integration
# ===================================================================


@pytest.mark.unit
class TestReconciliationLoopStats:
    """Tests for stats tracking in ReconciliationLoop."""

    def test_set_stats_wires_instance(self) -> None:
        """set_stats() stores the ControllerStats reference."""
        from silvasonic.controller.controller_stats import ControllerStats

        mgr = MagicMock()
        loop = ReconciliationLoop(mgr, interval=1.0)

        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=300.0)
        loop.set_stats(stats)

        assert loop._stats is stats

    async def test_reconcile_cycle_records_stats(self) -> None:
        """Successful reconciliation cycle records in stats."""
        from silvasonic.controller.controller_stats import ControllerStats

        mgr = MagicMock()
        loop = ReconciliationLoop(mgr, interval=0.01)
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        loop.set_stats(stats)

        with patch.object(loop, "_reconcile_once", new_callable=AsyncMock):
            await loop._run_cycle_once()
            await loop._run_cycle_once()

        assert stats._total_reconcile_cycles == 2

    async def test_reconcile_error_records_stats(self) -> None:
        """Failed reconciliation cycle records error in stats."""
        from silvasonic.controller.controller_stats import ControllerStats

        mgr = MagicMock()
        loop = ReconciliationLoop(mgr, interval=0.01)
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        loop.set_stats(stats)

        async def failing_reconcile() -> None:
            raise RuntimeError("DB down")

        with patch.object(loop, "_reconcile_once", side_effect=failing_reconcile):
            await loop._run_cycle_once()

        assert stats._total_reconcile_errors == 1

    async def test_aborted_cycle_counts_as_error(self) -> None:
        """K-01: a cycle aborted on an evaluator failure is a failed cycle, not a success."""
        from silvasonic.controller.controller_stats import ControllerStats

        loop = ReconciliationLoop(MagicMock(), interval=0.01)
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        loop.set_stats(stats)

        with patch.object(loop, "_reconcile_once", side_effect=CycleAbortedError):
            await loop._run_cycle_once()

        assert stats._total_reconcile_errors == 1
        assert stats._total_reconcile_cycles == 0

    async def test_reconciler_health_turns_unhealthy_after_failed_cycles(self) -> None:
        """K-01: a reconciler that keeps failing shows up in health, and recovers."""
        from silvasonic.core.health import HealthMonitor

        loop = ReconciliationLoop(MagicMock(), interval=0.01)
        health = HealthMonitor()
        loop.set_health(health)

        def component() -> dict[str, Any]:
            return health.get_status()["components"]["reconciler"]

        assert component()["healthy"] is True
        assert component()["required"] is False

        with patch.object(loop, "_reconcile_once", side_effect=CycleAbortedError):
            for _ in range(UNHEALTHY_AFTER_FAILED_CYCLES - 1):
                await loop._run_cycle_once()
            assert component()["healthy"] is True
            await loop._run_cycle_once()
        assert component()["healthy"] is False

        with patch.object(loop, "_reconcile_once", new_callable=AsyncMock):
            await loop._run_cycle_once()
        assert component()["healthy"] is True

    async def test_reconcile_once_tracks_container_start(self) -> None:
        """_reconcile_once records container starts when desired > actual."""
        from unittest.mock import patch as _patch

        from silvasonic.controller.controller_stats import ControllerStats

        mgr = MagicMock()
        mgr.list_managed.return_value = []  # No containers running
        mgr.sync_state = MagicMock()

        spec = _make_spec(name="silvasonic-recorder-new-mic")
        reconciler = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([spec]),  # One desired container
            sys_evaluator=FakeEvaluator([]),
            interval=1.0,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        reconciler.set_stats(stats)

        with (
            _patch("silvasonic.controller.reconciler.get_session") as mock_session,
            _patch("silvasonic.controller.controller_stats.log"),
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()
            await reconciler._reconcile_once()

        assert stats._total_containers_started == 1

    async def test_reconcile_once_tracks_container_stop(self) -> None:
        """_reconcile_once records container stops when actual > desired."""
        from unittest.mock import patch as _patch

        from silvasonic.controller.controller_stats import ControllerStats

        mgr = MagicMock()
        mgr.list_managed.return_value = [
            {"name": "silvasonic-recorder-orphaned", "status": "running"}
        ]
        mgr.sync_state = MagicMock()

        reconciler = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([]),  # No desired containers
            sys_evaluator=FakeEvaluator([]),
            interval=1.0,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        reconciler.set_stats(stats)

        with (
            _patch("silvasonic.controller.reconciler.get_session") as mock_session,
            _patch("silvasonic.controller.controller_stats.log"),
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()
            await reconciler._reconcile_once()

        assert stats._total_containers_stopped == 1

    async def test_reconcile_once_tracks_config_drift(self) -> None:
        """_reconcile_once tracks container restarts due to config drift."""
        from unittest.mock import patch as _patch

        from silvasonic.controller.controller_stats import ControllerStats

        mgr = MagicMock()
        # Actual running container has an OLD config hash label
        mgr.list_managed.return_value = [
            {
                "name": "silvasonic-recorder-drift",
                "status": "running",
                "labels": {"io.silvasonic.config_hash": "old_hash_123"},
            }
        ]
        mgr.sync_state = MagicMock()

        # Desired spec has a NEW config hash (simulating config drift)
        spec = _make_spec(
            name="silvasonic-recorder-drift",
            labels={"io.silvasonic.config_hash": "new_hash_456"},
        )

        reconciler = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([spec]),
            sys_evaluator=FakeEvaluator([]),
            interval=1.0,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        reconciler.set_stats(stats)

        from unittest.mock import PropertyMock

        with (
            _patch(
                "silvasonic.controller.container_spec.Tier2ServiceSpec.config_hash",
                new_callable=PropertyMock,
                return_value="new_hash_456",
            ),
            _patch("silvasonic.controller.reconciler.get_session") as mock_session,
            _patch("silvasonic.controller.controller_stats.log"),
        ):
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()
            await reconciler._reconcile_once()

        # Both a stop and a start should be tracked due to the drift restart
        assert stats._total_containers_stopped == 1
        assert stats._total_containers_started == 1
