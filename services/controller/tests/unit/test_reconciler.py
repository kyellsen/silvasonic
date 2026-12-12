"""Unit tests for MicrophoneStateEvaluator, ReconciliationLoop, and NudgeSubscriber.

Covers device eligibility evaluation, reconciliation triggering, and Redis
pub/sub message handling.
"""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.device_scanner import ScanResult
from silvasonic.controller.reconciler import (
    UNHEALTHY_AFTER_FAILED_CYCLES,
    CycleAbortedError,
    MicrophoneStateEvaluator,
    ReconciliationLoop,
)
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.worker_evaluator import SystemWorkerEvaluator
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from sqlalchemy.exc import OperationalError


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------
def _make_spec(**overrides: Any) -> Tier2ServiceSpec:
    """Create a minimal worker Tier2ServiceSpec for testing."""
    defaults: dict[str, Any] = {
        "image": "localhost/silvasonic_birdnet:latest",
        "name": "silvasonic-birdnet",
        "network": "silvasonic-net",
        "memory_limit": "512m",
        "cpu_limit": 1.0,
        "oom_score_adj": 500,
        "labels": {
            "io.silvasonic.tier": "2",
            "io.silvasonic.owner": "controller",
            "io.silvasonic.service": "birdnet",
        },
    }
    defaults.update(overrides)
    return Tier2ServiceSpec(**defaults)


def _make_recorder_config(
    instance_id: str = "0869-0389-00000000CAFE",
    *,
    workspace_name: str = "test",
    profile_slug: str = "ultramic_384_evo",
) -> RecorderConfig:
    """Create a minimal native RecorderConfig for testing."""
    return RecorderConfig(
        contract_version=1,
        revision=1,
        instance_id=instance_id,
        profile_slug=profile_slug,
        workspace_name=workspace_name,
        device=AlsaDeviceSelector(kind="alsa", alsa_device="hw:1,0"),
        audio=RecorderAudioConfig(sample_rate_hz=48_000, channels=1, sample_format="S16LE"),
        output_format="flac",
    )


class FakeEvaluator(MicrophoneStateEvaluator, SystemWorkerEvaluator):
    """Fake evaluator to replace heavy mocking, per testing.md."""

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        return super().__new__(cls)

    def __init__(
        self,
        specs: list[Any] | None = None,
        error: Exception | None = None,
        failed: set[str] | None = None,
    ) -> None:
        """Initialize with static items, an error to raise, or failed hardware ids."""
        self.specs = specs or []
        self.error = error
        self.failed_hardware_ids = frozenset(failed or ())
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[Any]:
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

    async def test_evaluate_missing_profile_preserves_existing_config_via_failed_hardware_ids(
        self,
    ) -> None:
        """A missing profile row keeps hardware_id in failed_hardware_ids (K-01, L4)."""
        device = MagicMock()
        device.hardware_id = "mic-02"
        device.profile_slug = "nonexistent"
        device.hardware = {}

        session = FakeSession(microphones=[device], profile=None)

        evaluator = MicrophoneStateEvaluator()
        specs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert specs == []
        assert evaluator.failed_hardware_ids == {"mic-02"}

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
        """Evaluator skips microphones where build_recorder_config raises."""
        device = MagicMock()
        device.hardware_id = "broken-mic"
        device.connection_state = "connected"
        device.enabled = True
        device.enrollment_state = "enrolled"
        device.profile_slug = "broken_profile"
        device.workspace_name = "broken-ws"

        profile = MagicMock()
        profile.slug = "broken_profile"

        session = FakeSession(microphones=[device], profile=profile)

        evaluator = MicrophoneStateEvaluator()

        with patch(
            "silvasonic.controller.reconciler.build_recorder_config",
            side_effect=ValueError("invalid config"),
        ):
            configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert len(configs) == 0
        # K-01: the reconciler preserves this microphone's existing config file
        assert evaluator.failed_hardware_ids == {"broken-mic"}

    async def test_only_a_missing_name_is_held(self) -> None:
        """No config before the scan stored a name; a stored name of another profile is used."""
        profile = MagicMock()
        profile.slug = "p"
        evaluator = MicrophoneStateEvaluator()

        for stored, held in ((None, True), ("old-profile-tea", False)):
            device = MagicMock()
            device.hardware_id = "mic-01"
            device.profile_slug = "p"
            device.workspace_name = stored
            session = FakeSession(microphones=[device], profile=profile)
            with patch(
                "silvasonic.controller.reconciler.build_recorder_config",
                return_value=_make_recorder_config("mic-01", workspace_name=stored or "test"),
            ):
                configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

            assert (configs == []) is held
            assert evaluator.failed_hardware_ids == ({"mic-01"} if held else set())

    async def test_each_hold_warns_once_it_outlasts_a_scan(self) -> None:
        """Info on entry, a warning after a few cycles, and again after a release (M2, L5)."""
        from silvasonic.controller.reconciler import HELD_WARN_CYCLES

        profile = MagicMock()
        profile.slug = "p"
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.profile_slug = "p"
        evaluator = MicrophoneStateEvaluator()

        async def cycle(stored: str | None) -> None:
            device.workspace_name = stored
            session = FakeSession(microphones=[device], profile=profile)
            with patch(
                "silvasonic.controller.reconciler.build_recorder_config",
                return_value=_make_recorder_config("mic-01", workspace_name=stored or "p-tea"),
            ):
                await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        with patch("silvasonic.controller.reconciler.log") as log:
            for stored in [None] * (HELD_WARN_CYCLES + 2) + ["p-tea"] + [None] * HELD_WARN_CYCLES:
                await cycle(stored)

        def calls(level: MagicMock, event: str) -> list[int]:
            return [c.kwargs["cycles"] for c in level.call_args_list if c.args[0] == event]

        unclaimed = "reconciler.workspace_name_unclaimed"
        assert calls(log.warning, unclaimed) == [HELD_WARN_CYCLES, HELD_WARN_CYCLES]
        assert calls(log.info, unclaimed) == [1, 1]
        released = [
            c for c in log.info.call_args_list if c.args[0] == "reconciler.microphone_released"
        ]
        assert len(released) == 1

    async def test_a_profile_changed_during_the_hold_keeps_the_hold(self) -> None:
        """Review L1: a second profile change before the claim is the same hold."""
        from silvasonic.controller.reconciler import HELD_WARN_CYCLES

        profile = MagicMock()
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.workspace_name = None
        evaluator = MicrophoneStateEvaluator()

        with patch("silvasonic.controller.reconciler.log") as log:
            for slug in ["p", "q"] + ["q"] * (HELD_WARN_CYCLES - 2):
                device.profile_slug = profile.slug = slug
                session = FakeSession(microphones=[device], profile=profile)
                await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        unclaimed = "reconciler.workspace_name_unclaimed"
        assert [c.kwargs["cycles"] for c in log.warning.call_args_list] == [HELD_WARN_CYCLES]
        assert log.warning.call_args.kwargs["profile_slug"] == "q"
        assert [c.args[0] for c in log.info.call_args_list] == [unclaimed]

    async def test_a_microphone_that_leaves_ends_its_hold_unreleased(self) -> None:
        """Review L2: "released" reads as recording; a disabled microphone is not."""
        profile = MagicMock()
        profile.slug = "p"
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.profile_slug = "p"
        device.workspace_name = None
        evaluator = MicrophoneStateEvaluator()

        with patch("silvasonic.controller.reconciler.log") as log:
            for microphones in ([device], []):  # held, then out of the query
                session = FakeSession(microphones=microphones, profile=profile)
                await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        events = [c.args[0] for c in log.info.call_args_list]
        assert events == ["reconciler.workspace_name_unclaimed", "reconciler.microphone_hold_ended"]
        assert log.info.call_args.kwargs["reason"] == "workspace_name_unclaimed"

    async def test_two_specs_of_one_name_are_never_merged(self) -> None:
        """A workspace name claimed twice holds both microphones; neither replaces the other."""
        first, second = MagicMock(), MagicMock()
        first.hardware_id, second.hardware_id = "mic-a", "mic-b"
        for mic in (first, second):
            mic.profile_slug = "p"
            mic.workspace_name = "test"
        profile = MagicMock()
        profile.slug = "p"
        session = FakeSession(microphones=[first, second], profile=profile)
        evaluator = MicrophoneStateEvaluator()

        with (
            patch(
                "silvasonic.controller.reconciler.build_recorder_config",
                side_effect=[
                    _make_recorder_config("mic-a", workspace_name="test"),
                    _make_recorder_config("mic-b", workspace_name="test"),
                ],
            ),
            patch("silvasonic.controller.reconciler.log") as log,
        ):
            configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert configs == []
        assert evaluator.failed_hardware_ids == {"mic-a", "mic-b"}
        events = [c.args[0] for c in log.warning.call_args_list]
        assert events == ["reconciler.workspace_name_claimed_twice"] * 2

    async def test_spec_build_failure_is_forgotten_once_the_spec_builds(self) -> None:
        """failed_hardware_ids holds only the failures of the latest evaluate()."""
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.profile_slug = "fixed_profile"
        device.workspace_name = "test"  # the name the scan stored
        profile = MagicMock()
        profile.slug = "fixed_profile"
        session = FakeSession(microphones=[device], profile=profile)
        evaluator = MicrophoneStateEvaluator()
        cfg = _make_recorder_config("mic-01", workspace_name="test")

        with patch(
            "silvasonic.controller.reconciler.build_recorder_config",
            side_effect=[ValueError("invalid config"), cfg],
        ):
            await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]
            assert evaluator.failed_hardware_ids == {"mic-01"}
            configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert configs == [cfg]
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

    async def test_reconcile_once_passes_desired_and_actual_to_sync(self, tmp_path: Path) -> None:
        """Contract: _reconcile_once writes recorder configs and syncs workers via Podman."""
        mgr = MagicMock()
        mgr.list_managed.return_value = [{"name": "existing"}]
        worker_spec = _make_spec()
        recorder_cfg = _make_recorder_config()
        config_dir = tmp_path / "config" / "recorder"

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([recorder_cfg]),
            sys_evaluator=FakeEvaluator([worker_spec]),
            recorder_config_dir=config_dir,
            interval=1.0,
        )

        with patch("silvasonic.controller.reconciler.get_session") as mock_session:
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        # Native Recorder config written; only workers go to Podman sync_state
        assert (config_dir / f"{recorder_cfg.instance_id}.json").is_file()
        mgr.sync_state.assert_called_once()
        desired, actual = mgr.sync_state.call_args[0]
        assert desired == [worker_spec]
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
        self, tmp_path: Path
    ) -> None:
        """K-01: a failed microphone evaluation aborts before syncing config files or workers."""
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        recorder = _make_recorder_config("mic-01", workspace_name="mic-ws")
        store.write_if_changed(recorder)

        mgr = MagicMock()
        mgr.list_managed.return_value = [{"name": "worker1", "labels": {}}]
        worker = _make_spec(name="worker1")
        hardware = FakeEvaluator(
            error=OperationalError("SELECT ...", {}, Exception("database is locked"))
        )

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=hardware,
            sys_evaluator=FakeEvaluator([worker]),
            recorder_config_store=store,
            interval=1.0,
        )

        with patch("silvasonic.controller.reconciler.get_session") as mock_session:
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            # A real session context does not swallow the exception
            mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

            assert (config_dir / "mic-01.json").is_file()
            mgr.sync_state.assert_not_called()
            mgr.stop_and_remove.assert_not_called()
            mgr.start.assert_not_called()

            # The next cycle retries and reconciles as usual
            hardware.error = None
            hardware.specs = [recorder]
            await loop._reconcile_once()

        assert (config_dir / "mic-01.json").is_file()
        mgr.sync_state.assert_called_once()
        desired, _actual = mgr.sync_state.call_args[0]
        assert desired == [worker]

    async def test_reconcile_once_keeps_recorder_whose_spec_failed(self, tmp_path: Path) -> None:
        """K-01: a microphone whose config fails to build keeps its existing config file.

        Without a desired config it must still not be deleted as orphaned.
        An orphaned microphone's config file is removed as usual.
        """
        config_dir = tmp_path / "config" / "recorder"
        store = RecorderConfigStore(config_dir)
        store.write_if_changed(_make_recorder_config("mic-broken", workspace_name="broken-ws"))
        store.write_if_changed(_make_recorder_config("mic-gone", workspace_name="gone-ws"))

        mgr = MagicMock()
        mgr.list_managed.return_value = []
        mgr.sync_state.return_value = set()

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator(failed={"mic-broken"}),
            sys_evaluator=FakeEvaluator([]),
            recorder_config_store=store,
            interval=1.0,
        )

        with patch("silvasonic.controller.reconciler.get_session") as mock_session:
            mock_ctx = AsyncMock()
            mock_session.return_value.__aenter__ = AsyncMock(return_value=mock_ctx)
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        assert (config_dir / "mic-broken.json").is_file()
        assert not (config_dir / "mic-gone.json").exists()
        mgr.stop_and_remove.assert_not_called()
        mgr.start.assert_not_called()

    async def test_reconcile_once_worker_eval_failure_leaves_containers_untouched(
        self, tmp_path: Path
    ) -> None:
        """A failed worker evaluation aborts the cycle like a failed microphone one."""
        mgr = MagicMock()
        mgr.list_managed.return_value = [{"name": "worker1", "labels": {}}]
        cfg = _make_recorder_config("mic-01")

        loop = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([cfg]),
            sys_evaluator=FakeEvaluator(error=Exception("DB dead")),
            recorder_config_dir=tmp_path / "config" / "recorder",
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

        spec = _make_spec(name="silvasonic-birdnet")
        reconciler = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([]),
            sys_evaluator=FakeEvaluator([spec]),  # One desired worker container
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
                "name": "silvasonic-birdnet",
                "status": "running",
                "labels": {"io.silvasonic.config_hash": "old_hash_123"},
            }
        ]
        mgr.sync_state = MagicMock()

        # Desired spec has a NEW config hash (simulating config drift)
        spec = _make_spec(
            name="silvasonic-birdnet",
            labels={"io.silvasonic.config_hash": "new_hash_456"},
        )

        reconciler = ReconciliationLoop(
            mgr,
            hardware_evaluator=FakeEvaluator([]),
            sys_evaluator=FakeEvaluator([spec]),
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
