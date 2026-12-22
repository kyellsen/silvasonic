"""Unit tests for MicrophoneStateEvaluator and NativeReconciliationLoop.

Covers device eligibility evaluation, hardware rescanning, disconnect
grace-period hysteresis, K-01 preservation, and cycle stats/health tracking.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from silvasonic.controller.device_scanner import ScanResult
from silvasonic.controller.native_reconciler import (
    HELD_WARN_CYCLES,
    UNHEALTHY_AFTER_FAILED_CYCLES,
    CycleAbortedError,
    MicrophoneStateEvaluator,
    NativeReconciliationLoop,
)
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.worker_markers import WORKER_MODULES, WorkerMarkerStore
from silvasonic.core.database.models.system import Module
from silvasonic.core.schemas.recorder import (
    AlsaDeviceSelector,
    RecorderAudioConfig,
    RecorderConfig,
)
from sqlalchemy.exc import OperationalError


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


class FakeEvaluator(MicrophoneStateEvaluator):
    """Fake evaluator to replace heavy mocking, per testing.md."""

    def __init__(
        self,
        configs: list[RecorderConfig] | None = None,
        error: Exception | None = None,
        failed: set[str] | None = None,
    ) -> None:
        """Initialize with static items, an error to raise, or failed hardware ids."""
        super().__init__()
        self.configs = configs or []
        self.error = error
        self.failed_hardware_ids = frozenset(failed or ())
        self.awaiting_workspace_ids = frozenset()

    async def evaluate(self, session: Any) -> list[RecorderConfig]:
        if self.error:
            raise self.error
        return self.configs


def _modules_session(
    enabled: list[str] | None = None,
    *,
    modules_error: Exception | None = None,
) -> AsyncMock:
    session = AsyncMock()
    enabled_set = set(enabled or [])

    async def fake_execute(stmt: Any) -> MagicMock:
        res = MagicMock()
        if "modules" in str(stmt):
            if modules_error is not None:
                raise modules_error
            res.scalars.return_value.all.return_value = [
                Module(id=w, enabled=(w in enabled_set)) for w in WORKER_MODULES
            ]
        else:
            res.scalars.return_value.all.return_value = []
        return res

    session.execute = AsyncMock(side_effect=fake_execute)
    return session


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
        with patch("silvasonic.controller.native_reconciler.log") as mock_log:
            await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]
            mock_log.warning.assert_called_once()
            mock_log.debug.assert_called_once()  # reconciler.evaluated

        # Second call — same device+slug → debug only, no new warning
        with patch("silvasonic.controller.native_reconciler.log") as mock_log:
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
            "silvasonic.controller.native_reconciler.build_recorder_config",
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
                "silvasonic.controller.native_reconciler.build_recorder_config",
                return_value=_make_recorder_config("mic-01", workspace_name=stored or "test"),
            ):
                configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

            assert (configs == []) is held
            assert evaluator.failed_hardware_ids == ({"mic-01"} if held else set())

    async def test_each_hold_warns_once_it_outlasts_a_scan(self) -> None:
        """Info on entry, a warning after a few cycles, and again after a release (M2, L5)."""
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
                "silvasonic.controller.native_reconciler.build_recorder_config",
                return_value=_make_recorder_config("mic-01", workspace_name=stored or "p-tea"),
            ):
                await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        with patch("silvasonic.controller.native_reconciler.log") as mock_log:
            for stored in [None] * (HELD_WARN_CYCLES + 2) + ["p-tea"] + [None] * HELD_WARN_CYCLES:
                await cycle(stored)

        def calls(level: MagicMock, event: str) -> list[int]:
            return [c.kwargs["cycles"] for c in level.call_args_list if c.args[0] == event]

        unclaimed = "reconciler.workspace_name_unclaimed"
        assert calls(mock_log.warning, unclaimed) == [HELD_WARN_CYCLES, HELD_WARN_CYCLES]
        assert calls(mock_log.info, unclaimed) == [1, 1]
        released = [
            c for c in mock_log.info.call_args_list if c.args[0] == "reconciler.microphone_released"
        ]
        assert len(released) == 1

    async def test_a_profile_changed_during_the_hold_keeps_the_hold(self) -> None:
        """Review L1: a second profile change before the claim is the same hold."""
        profile = MagicMock()
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.workspace_name = None
        evaluator = MicrophoneStateEvaluator()

        with patch("silvasonic.controller.native_reconciler.log") as mock_log:
            for slug in ["p", "q"] + ["q"] * (HELD_WARN_CYCLES - 2):
                device.profile_slug = profile.slug = slug
                session = FakeSession(microphones=[device], profile=profile)
                await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        unclaimed = "reconciler.workspace_name_unclaimed"
        assert [c.kwargs["cycles"] for c in mock_log.warning.call_args_list] == [HELD_WARN_CYCLES]
        assert mock_log.warning.call_args.kwargs["profile_slug"] == "q"
        assert [c.args[0] for c in mock_log.info.call_args_list] == [unclaimed]

    async def test_a_microphone_that_leaves_ends_its_hold_unreleased(self) -> None:
        """Review L2: "released" reads as recording; a disabled microphone is not."""
        profile = MagicMock()
        profile.slug = "p"
        device = MagicMock()
        device.hardware_id = "mic-01"
        device.profile_slug = "p"
        device.workspace_name = None
        evaluator = MicrophoneStateEvaluator()

        with patch("silvasonic.controller.native_reconciler.log") as mock_log:
            for microphones in ([device], []):  # held, then out of the query
                session = FakeSession(microphones=microphones, profile=profile)
                await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        events = [c.args[0] for c in mock_log.info.call_args_list]
        assert events == ["reconciler.workspace_name_unclaimed", "reconciler.microphone_hold_ended"]
        assert mock_log.info.call_args.kwargs["reason"] == "workspace_name_unclaimed"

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
                "silvasonic.controller.native_reconciler.build_recorder_config",
                side_effect=[
                    _make_recorder_config("mic-a", workspace_name="test"),
                    _make_recorder_config("mic-b", workspace_name="test"),
                ],
            ),
            patch("silvasonic.controller.native_reconciler.log") as mock_log,
        ):
            configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert configs == []
        assert evaluator.failed_hardware_ids == {"mic-a", "mic-b"}
        events = [c.args[0] for c in mock_log.warning.call_args_list]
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
            "silvasonic.controller.native_reconciler.build_recorder_config",
            side_effect=[ValueError("invalid config"), cfg],
        ):
            await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]
            assert evaluator.failed_hardware_ids == {"mic-01"}
            configs = await evaluator.evaluate(session)  # ty: ignore[invalid-argument-type]

        assert configs == [cfg]
        assert evaluator.failed_hardware_ids == frozenset()


# ===================================================================
# NativeReconciliationLoop
# ===================================================================


@pytest.mark.unit
class TestReconciliationLoop:
    """Tests for NativeReconciliationLoop device scan, grace period, and K-01 holds."""

    def test_trigger_sets_event(self, tmp_path: Path) -> None:
        """trigger() sets the asyncio Event for immediate reconciliation."""
        loop = NativeReconciliationLoop(
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
        )

        assert not loop._trigger_event.is_set()
        loop.trigger()
        assert loop._trigger_event.is_set()

    async def test_reconcile_once_writes_recorder_config_and_worker_marker(
        self, tmp_path: Path
    ) -> None:
        """Contract: _reconcile_once writes recorder configs and worker activation markers."""
        recorder_cfg = _make_recorder_config()
        config_dir = tmp_path / "config" / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()

        loop = NativeReconciliationLoop(
            hardware_evaluator=FakeEvaluator([recorder_cfg]),
            recorder_config_dir=config_dir,
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=markers_dir,
            runtime_path=runtime_dir,
            interval=1.0,
        )

        session = _modules_session(["birdnet"])
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_session:
            mock_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        assert (config_dir / f"{recorder_cfg.instance_id}.json").is_file()
        assert (markers_dir / "birdnet.enabled").is_file()
        assert not (markers_dir / "bats.enabled").exists()

    async def test_reconcile_once_with_scanner_calls_rescan(self, tmp_path: Path) -> None:
        """_reconcile_once() calls _rescan_hardware when scanner is present."""
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        scanner = MagicMock()
        matcher = MagicMock()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            profile_matcher=matcher,
            hardware_evaluator=FakeEvaluator([]),
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=runtime_dir,
            interval=1.0,
        )

        session = _modules_session([])
        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_session,
            patch.object(loop, "_rescan_hardware", new_callable=AsyncMock) as mock_rescan,
        ):
            mock_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_session.return_value.__aexit__ = AsyncMock()
            await loop._reconcile_once()

        mock_rescan.assert_awaited_once()

    async def test_rescan_hardware_upserts_devices_with_matcher(self, tmp_path: Path) -> None:
        """_rescan_hardware upserts detected devices with profile matching."""
        from silvasonic.controller.device_scanner import DeviceInfo
        from silvasonic.controller.profile_matcher import MatchResult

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

        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            profile_matcher=matcher,
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
        )

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.native_reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=MagicMock(hardware={}),
            ) as mock_upsert,
            patch(
                "silvasonic.controller.native_reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()
            await loop._rescan_hardware()

        mock_upsert.assert_awaited_once()
        call_kwargs = mock_upsert.call_args
        assert call_kwargs.kwargs["profile_slug"] == "ultramic_384"
        assert call_kwargs.kwargs["enrollment_state"] == "enrolled"

    async def test_rescan_hardware_without_matcher(self, tmp_path: Path) -> None:
        """_rescan_hardware upserts microphones with pending state when no matcher."""
        from silvasonic.controller.device_scanner import DeviceInfo

        scanner = MagicMock()
        device_info = DeviceInfo(
            alsa_card_index=0,
            alsa_name="Generic USB",
            alsa_device="hw:0,0",
        )
        scanner.scan.return_value = ScanResult(devices=[device_info])

        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            profile_matcher=None,
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
        )

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_session.execute = AsyncMock(return_value=mock_result)

        mock_device = MagicMock()
        mock_device.profile_slug = None

        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.native_reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=mock_device,
            ) as mock_upsert,
            patch(
                "silvasonic.controller.native_reconciler.asyncio.to_thread",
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

    async def test_rescan_hardware_ignores_missing_within_grace_period(
        self, tmp_path: Path
    ) -> None:
        """_rescan_hardware does not mark microphones disconnected if within grace period."""
        scanner = MagicMock()
        scanner.scan.return_value = ScanResult(devices=[])

        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            profile_matcher=None,
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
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
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.native_reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
            patch("silvasonic.controller.native_reconciler.time.monotonic", return_value=100.0),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()

            await loop._rescan_hardware()
            assert mock_device.connection_state == "connected"
            assert "old-device-001" in loop._missing_microphones
            assert loop._missing_microphones["old-device-001"] == 100.0

            with patch(
                "silvasonic.controller.native_reconciler.time.monotonic", return_value=102.0
            ):
                await loop._rescan_hardware()
            assert mock_device.connection_state == "connected"

    async def test_rescan_hardware_marks_disconnected_after_grace_period(
        self, tmp_path: Path
    ) -> None:
        """_rescan_hardware marks microphones disconnected after grace period expires."""
        scanner = MagicMock()
        scanner.scan.return_value = ScanResult(devices=[])

        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            profile_matcher=None,
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
            grace_period_s=3.0,
        )
        loop._missing_microphones["old-device-001"] = 100.0

        mock_device = MagicMock()
        mock_device.hardware_id = "old-device-001"
        mock_device.connection_state = "connected"

        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_device]
        mock_session.execute = AsyncMock(return_value=mock_result)

        with (
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.native_reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
            patch("silvasonic.controller.native_reconciler.time.monotonic", return_value=103.1),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()

            await loop._rescan_hardware()

        assert mock_device.connection_state == "disconnected"
        mock_session.commit.assert_awaited_once()
        assert "old-device-001" not in loop._missing_microphones

    async def test_rescan_hardware_clears_tracker_if_reconnected(self, tmp_path: Path) -> None:
        """_rescan_hardware removes device from missing tracker if it reconnects during grace."""
        scanner = MagicMock()
        loop = NativeReconciliationLoop(
            device_scanner=scanner,
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
        )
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
            patch("silvasonic.controller.native_reconciler.get_session") as mock_get_session,
            patch(
                "silvasonic.controller.native_reconciler.upsert_microphone",
                new_callable=AsyncMock,
                return_value=mock_upserted_device,
            ),
            patch(
                "silvasonic.controller.native_reconciler.asyncio.to_thread",
                new_callable=AsyncMock,
                side_effect=lambda fn, *a, **kw: fn(*a, **kw),
            ),
        ):
            mock_get_session.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_get_session.return_value.__aexit__ = AsyncMock()

            await loop._rescan_hardware()

        assert "old-device-001" not in loop._missing_microphones

    async def test_rescan_hardware_no_scanner(self, tmp_path: Path) -> None:
        """_rescan_hardware is a no-op when scanner is None."""
        loop = NativeReconciliationLoop(
            device_scanner=None,
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
        )
        await loop._rescan_hardware()

    async def test_reconcile_once_hardware_eval_failure_leaves_configs_and_markers_untouched(
        self, tmp_path: Path
    ) -> None:
        """K-01: a failed microphone evaluation aborts before syncing config files or markers."""
        config_dir = tmp_path / "config" / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        recorder = _make_recorder_config("mic-01", workspace_name="mic-ws")
        store.write_if_changed(recorder)
        marker_store = WorkerMarkerStore(markers_dir)
        marker_store.sync(["birdnet"])

        hardware = FakeEvaluator(
            error=OperationalError("SELECT ...", {}, Exception("database is locked"))
        )
        loop = NativeReconciliationLoop(
            hardware_evaluator=hardware,
            recorder_config_store=store,
            worker_marker_store=marker_store,
            runtime_path=runtime_dir,
            interval=1.0,
        )

        session = _modules_session(["birdnet"])
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_session:
            mock_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

            assert (config_dir / "mic-01.json").is_file()
            assert (markers_dir / "birdnet.enabled").is_file()

            # The next cycle retries and reconciles as usual
            hardware.error = None
            hardware.configs = [recorder]
            await loop._reconcile_once()

        assert (config_dir / "mic-01.json").is_file()
        assert (markers_dir / "birdnet.enabled").is_file()

    async def test_reconcile_once_keeps_recorder_whose_spec_failed(self, tmp_path: Path) -> None:
        """K-01: a microphone whose config fails to build keeps its existing config file."""
        config_dir = tmp_path / "config" / "recorder"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        store = RecorderConfigStore(config_dir, recorder_dir=tmp_path / "recorder")
        store.write_if_changed(_make_recorder_config("mic-broken", workspace_name="broken-ws"))
        store.write_if_changed(_make_recorder_config("mic-gone", workspace_name="gone-ws"))

        loop = NativeReconciliationLoop(
            hardware_evaluator=FakeEvaluator(failed={"mic-broken"}),
            recorder_config_store=store,
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=runtime_dir,
            interval=1.0,
        )

        session = _modules_session([])
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_session:
            mock_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_session.return_value.__aexit__ = AsyncMock()

            await loop._reconcile_once()

        assert (config_dir / "mic-broken.json").is_file()
        assert not (config_dir / "mic-gone.json").exists()

    async def test_reconcile_once_modules_eval_failure_preserves_markers_and_aborts(
        self, tmp_path: Path
    ) -> None:
        """A failed modules query keeps existing markers untouched and aborts the cycle."""
        config_dir = tmp_path / "config" / "recorder"
        markers_dir = tmp_path / "config" / "modules"
        runtime_dir = tmp_path / "runtime"
        runtime_dir.mkdir()
        marker_store = WorkerMarkerStore(markers_dir)
        marker_store.sync(["birdnet"])
        cfg = _make_recorder_config("mic-01")

        loop = NativeReconciliationLoop(
            hardware_evaluator=FakeEvaluator([cfg]),
            recorder_config_dir=config_dir,
            recorder_dir=tmp_path / "recorder",
            worker_marker_store=marker_store,
            runtime_path=runtime_dir,
            interval=1.0,
        )

        session = _modules_session(modules_error=RuntimeError("DB dead"))
        with patch("silvasonic.controller.native_reconciler.get_session") as mock_session:
            mock_session.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_session.return_value.__aexit__ = AsyncMock(return_value=False)

            with pytest.raises(CycleAbortedError):
                await loop._reconcile_once()

        assert (config_dir / "mic-01.json").is_file()
        assert (markers_dir / "birdnet.enabled").is_file()


# ===================================================================
# NativeReconciliationLoop + ControllerStats Integration
# ===================================================================


@pytest.mark.unit
class TestReconciliationLoopStats:
    """Tests for stats tracking and health reporting in NativeReconciliationLoop."""

    def test_set_stats_wires_instance(self, tmp_path: Path) -> None:
        """set_stats() stores the ControllerStats reference."""
        from silvasonic.controller.controller_stats import ControllerStats

        loop = NativeReconciliationLoop(
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=1.0,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=300.0)
        loop.set_stats(stats)

        assert loop._stats is stats

    async def test_reconcile_cycle_records_stats(self, tmp_path: Path) -> None:
        """Successful reconciliation cycle records in stats."""
        from silvasonic.controller.controller_stats import ControllerStats

        loop = NativeReconciliationLoop(
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=0.01,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        loop.set_stats(stats)

        with patch.object(loop, "_reconcile_once", new_callable=AsyncMock):
            await loop._run_cycle_once()
            await loop._run_cycle_once()

        assert stats._total_reconcile_cycles == 2

    async def test_reconcile_error_records_stats(self, tmp_path: Path) -> None:
        """Failed reconciliation cycle records error in stats."""
        from silvasonic.controller.controller_stats import ControllerStats

        loop = NativeReconciliationLoop(
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=0.01,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        loop.set_stats(stats)

        async def failing_reconcile() -> None:
            raise RuntimeError("DB down")

        with patch.object(loop, "_reconcile_once", side_effect=failing_reconcile):
            await loop._run_cycle_once()

        assert stats._total_reconcile_errors == 1

    async def test_aborted_cycle_counts_as_error(self, tmp_path: Path) -> None:
        """K-01: a cycle aborted on an evaluator failure is a failed cycle, not a success."""
        from silvasonic.controller.controller_stats import ControllerStats

        loop = NativeReconciliationLoop(
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=0.01,
        )
        stats = ControllerStats(startup_duration_s=0.0, summary_interval_s=9999.0)
        loop.set_stats(stats)

        with patch.object(loop, "_reconcile_once", side_effect=CycleAbortedError):
            await loop._run_cycle_once()

        assert stats._total_reconcile_errors == 1
        assert stats._total_reconcile_cycles == 0

    async def test_reconciler_health_turns_unhealthy_after_failed_cycles(
        self, tmp_path: Path
    ) -> None:
        """K-01: a reconciler that keeps failing shows up in health, and recovers."""
        from silvasonic.core.health import HealthMonitor

        loop = NativeReconciliationLoop(
            recorder_config_dir=tmp_path / "config" / "recorder",
            recorder_dir=tmp_path / "recorder",
            worker_markers_dir=tmp_path / "config" / "modules",
            runtime_path=tmp_path / "runtime",
            interval=0.01,
        )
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
