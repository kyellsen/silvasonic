"""System lifecycle tests — Controller config lever, native Recorder, and Podman workers.

Tests:
1. ``TestSeedingAndDevicePipeline`` (no Podman needed): seeding + mocked ALSA scan +
   profile matching + DB upsert + ``MicrophoneStateEvaluator`` + ``RecorderConfigStore``.
2. ``TestContainerLifecycle`` (real Podman): ``ContainerManager`` start/stop/sync/shutdown
   against lightweight Tier 2 worker stand-in containers.
3. ``TestRecorderMockCapture`` (no Podman needed): native Rust ``silvasonic-recorder``
   binary with mock audio source producing lossless ``.flac`` segments.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
import soundfile as sf
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.device_scanner import DeviceScanner, UsbInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.reconciler import MicrophoneStateEvaluator
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.seeder import ConfigSeeder, ProfileBootstrapper
from silvasonic.test_utils.recorder_binary import NativeRecorderProcess
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._hw_helpers import verify_flac_integrity
from ._system_helpers import wait_for_segments
from .conftest import (
    PODMAN_SOCKET,
    PRIMARY_MIC,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    make_worker_test_spec,
    seed_test_defaults,
    seed_test_profile,
)

if PRIMARY_MIC is None:
    pytest.skip("PRIMARY_MIC is required for these mock tests", allow_module_level=True)
assert PRIMARY_MIC is not None

pytestmark = [
    pytest.mark.system,
]

_MOCK_ALSA = PRIMARY_MIC.alsa_contains if PRIMARY_MIC else "Mock USB Audio"
_MOCK_VID = PRIMARY_MIC.vid if PRIMARY_MIC else "1234"
_MOCK_PID = PRIMARY_MIC.pid if PRIMARY_MIC else "5678"
_MOCK_NAME = PRIMARY_MIC.name if PRIMARY_MIC else "Mock Mic"
_MOCK_SLUG = PRIMARY_MIC.slug if PRIMARY_MIC else "mock_mic"

MOCK_ALSA_ALIAS = _MOCK_ALSA.replace(" ", "_")[:16]
MOCK_ALSA_FULL_NAME = _MOCK_ALSA
MOCK_ASOUND_CARDS = (
    " 0 [PCH             ]: HDA-Intel - HDA Intel PCH\n"
    "                      HDA Intel PCH at 0xf7200000 irq 32\n"
    f" 2 [{MOCK_ALSA_ALIAS}]: USB-Audio - {MOCK_ALSA_FULL_NAME}\n"
    f"                      {_MOCK_NAME} at usb-0000:00:14-2\n"
)

MOCK_USB_INFO = UsbInfo(
    vendor_id=_MOCK_VID,
    product_id=_MOCK_PID,
    serial="SYSTEM-TEST-001",
    bus_path="1-2",
)

MOCK_STABLE_ID = f"{_MOCK_VID}-{_MOCK_PID}-SYSTEM-TEST-001"


class TestSeedingAndDevicePipeline:
    """Verify seeding + device detection + native Recorder config lever with real DB."""

    async def test_seeder_populates_db(
        self,
        tmp_path: Path,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """ConfigSeeder + ProfileBootstrapper insert factory defaults and profiles."""
        defaults_path = seed_test_defaults(tmp_path)
        profiles_dir = seed_test_profile(tmp_path)

        async with session_factory() as session:
            await ConfigSeeder(defaults_path=defaults_path).seed(session)
            await ProfileBootstrapper(profiles_dir=profiles_dir).seed(session)
            await session.commit()

        from silvasonic.core.database.models.system import SettingsSection

        async with session_factory() as session:
            config = await session.get(SettingsSection, "recording")
            assert config is not None, "recording settings should be seeded"
            assert config.value is not None
            assert isinstance(config.value, dict)
            assert config.value.get("auto_enrollment") is True

        from silvasonic.core.database.models.profiles import MicrophoneProfile

        async with session_factory() as session:
            profile = await session.get(MicrophoneProfile, _MOCK_SLUG)
            assert profile is not None, f"profile '{_MOCK_SLUG}' must be seeded"
            assert profile.name == _MOCK_NAME
            profile_config = profile.config or {}
            assert isinstance(profile_config, dict)
            match_cfg = profile_config.get("audio", {}).get("match", {})
            assert match_cfg.get("usb_vendor_id") == _MOCK_VID

    async def test_device_scan_and_profile_match(
        self,
        tmp_path: Path,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Mocked ALSA scan → USB enrichment → profile match → upsert → RecorderConfig file."""
        defaults_path = seed_test_defaults(tmp_path)
        profiles_dir = seed_test_profile(tmp_path)

        async with session_factory() as session:
            await ConfigSeeder(defaults_path=defaults_path).seed(session)
            await ProfileBootstrapper(profiles_dir=profiles_dir).seed(session)
            await session.commit()

        cards_file = tmp_path / "cards"
        cards_file.write_text(MOCK_ASOUND_CARDS, encoding="utf-8")
        scanner = DeviceScanner(cards_path=cards_file)

        with patch(
            "silvasonic.controller.device_scanner._get_usb_info_for_card",
            return_value=MOCK_USB_INFO,
        ):
            devices = scanner.scan_all()

        assert len(devices) == 1
        info = devices[0]
        assert info.stable_device_id == MOCK_STABLE_ID
        assert _MOCK_ALSA.lower() in info.alsa_name.lower()

        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(info, session)
        assert match_result.score == 100
        assert match_result.auto_enroll is True
        assert match_result.profile_slug == _MOCK_SLUG

        async with session_factory() as session:
            microphone = await upsert_microphone(
                info,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()
            hardware_id = microphone.hardware_id
            connection_state = microphone.connection_state

        assert hardware_id == MOCK_STABLE_ID
        assert connection_state == "connected"

        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            configs = await evaluator.evaluate(session)

        matching = [c for c in configs if c.instance_id == MOCK_STABLE_ID]
        assert len(matching) == 1
        cfg = matching[0]
        assert cfg.output_format == "flac"
        assert cfg.profile_slug == _MOCK_SLUG

        store = RecorderConfigStore(tmp_path / "config" / "recorder")
        sync_res = store.sync(matching)
        assert sync_res.written == frozenset({MOCK_STABLE_ID})
        assert (tmp_path / "config" / "recorder" / f"{MOCK_STABLE_ID}.json").is_file()


@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
@pytest.mark.timeout(60)
class TestContainerLifecycle:
    """Verify real Podman Tier 2 worker container start/stop/reconcile."""

    def test_start_and_stop_worker(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Start a Tier 2 worker container, verify it runs, stop and remove it."""
        container_name = f"silvasonic-birdnet-system-test-lifecycle-{TEST_RUN_ID}"
        workspace = tmp_path / "worker" / "lifecycle"
        workspace.mkdir(parents=True, exist_ok=True)
        spec = make_worker_test_spec(
            container_name,
            "system-test-lifecycle",
            workspace,
            network=system_network,
        )

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            info = mgr.start(spec)
            assert info is not None, "start() must return container info"
            assert info.get("name") == container_name

            running = mgr.get(container_name)
            assert running is not None, "Container must be visible after start"

            managed = mgr.list_managed()
            managed_names = [str(c.get("name", "")) for c in managed]
            assert container_name in managed_names

            assert mgr.stop(container_name) is True
            assert mgr.remove(container_name) is True
            assert mgr.get(container_name) is None
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(container_name).remove(force=True)
            client.close()

    def test_sync_state_starts_and_stops(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """sync_state() starts missing and stops orphaned worker containers."""
        name_desired = f"silvasonic-birdnet-system-test-desired-{TEST_RUN_ID}"
        name_orphan = f"silvasonic-birdnet-system-test-orphan-{TEST_RUN_ID}"

        workspace_d = tmp_path / "worker" / "desired"
        workspace_d.mkdir(parents=True, exist_ok=True)
        workspace_o = tmp_path / "worker" / "orphan"
        workspace_o.mkdir(parents=True, exist_ok=True)

        spec_desired = make_worker_test_spec(
            name_desired,
            "desired-worker",
            workspace_d,
            network=system_network,
        )
        spec_orphan = make_worker_test_spec(
            name_orphan,
            "orphan-worker",
            workspace_o,
            network=system_network,
        )

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            mgr.start(spec_orphan)
            assert mgr.get(name_orphan) is not None

            actual = mgr.list_managed()
            mgr.sync_state(desired=[spec_desired], actual=actual)

            assert mgr.get(name_desired) is not None, "desired must be started"
            assert mgr.get(name_orphan) is None, "orphan must be removed"

            mgr.stop(name_desired)
            mgr.remove(name_desired)
        finally:
            for name in [name_desired, name_orphan]:
                with contextlib.suppress(Exception):
                    client.containers.get(name).remove(force=True)
            client.close()

    def test_graceful_shutdown_stops_all(
        self,
        tmp_path: Path,
        system_network: str,
    ) -> None:
        """Simulated graceful shutdown stops all managed Tier 2 worker containers."""
        names = [
            f"silvasonic-birdnet-system-test-shutdown-a-{TEST_RUN_ID}",
            f"silvasonic-birdnet-system-test-shutdown-b-{TEST_RUN_ID}",
        ]

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            for i, name in enumerate(names):
                workspace = tmp_path / "worker" / f"shutdown-{i}"
                workspace.mkdir(parents=True, exist_ok=True)
                spec = make_worker_test_spec(
                    name,
                    f"shutdown-worker-{i}",
                    workspace,
                    network=system_network,
                )
                mgr.start(spec)

            managed = mgr.list_managed()
            managed_names = [str(c.get("name", "")) for c in managed]
            for name in names:
                assert name in managed_names

            for c in managed:
                cname = str(c.get("name", ""))
                if cname in names:
                    mgr.stop(cname)
                    mgr.remove(cname)

            for name in names:
                assert mgr.get(name) is None
        finally:
            for name in names:
                with contextlib.suppress(Exception):
                    client.containers.get(name).remove(force=True)
            client.close()


@pytest.mark.timeout(60)
class TestRecorderMockCapture:
    """Verify native Rust Recorder produces valid FLAC segments using mock audio source."""

    def test_mock_source_produces_flac(
        self,
        native_recorder: Callable[..., NativeRecorderProcess],
    ) -> None:
        """Native Recorder with mock_source produces valid lossless FLAC segments."""
        recorder = native_recorder(
            instance_id=f"0869-0389-MOCK{TEST_RUN_ID.upper()}",
            workspace_name="mock-capture",
            serial=f"MOCK{TEST_RUN_ID.upper()}",
            sample_rate_hz=48_000,
            channels=1,
            processed_enabled=True,
            segment_duration_s=2,
            output_format="flac",
            fast_mock=True,
            oneshot_segments=2,
        )

        segs_in_data = wait_for_segments(
            recorder.raw_dir, min_count=2, timeout=20.0, poll_interval=0.1
        )
        assert recorder.stop(timeout=15.0) == 0, recorder.logs()

        assert len(segs_in_data) >= 2
        for seg_path in segs_in_data:
            assert seg_path.suffix == ".flac"
            verify_flac_integrity(seg_path)
            info = sf.info(str(seg_path))
            assert info.format == "FLAC"
            assert info.frames > 0
            assert info.samplerate == 48_000
            assert info.channels == 1
