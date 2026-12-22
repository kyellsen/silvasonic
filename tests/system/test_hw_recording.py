"""Hardware-dependent recording tests — require real USB microphone.

Tests the full recording pipeline with real audio hardware (ADR-0042 / ADR-0051
native Rust Recorder + FLAC-first storage):
- Device validation (ALSA query + native Rust Recorder capture check)
- Live audio capture via native ``silvasonic-recorder run`` → lossless FLAC verification
- Full lifecycle: Plug → Scan → DB → Controller config file → native binary → FLAC
- Full E2E: real USB mic → native binary → typed status.json + Processor container indexing

These tests are **never** included in CI or ``just ci``.
Run manually with:

    just test-hw

All tests in this module are fully automated (no ``input()`` prompts).
They require a connected USB microphone but no manual interaction.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
from pathlib import Path

import pytest
import soundfile as sf
import structlog
from silvasonic.api.heartbeats import FileStatusSource
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.microphone_repository import upsert_microphone
from silvasonic.controller.native_reconciler import MicrophoneStateEvaluator
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.recorder_config import RecorderConfigStore
from silvasonic.controller.recorder_health import RecorderHealthMonitor
from silvasonic.core.schemas.recorder import AlsaDeviceSelector
from silvasonic.test_utils.recorder_binary import (
    NativeRecorderProcess,
    make_test_recorder_config,
    write_recorder_config,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._hw_helpers import (
    has_usb_audio_device,
    require_recorder_binary,
    verify_flac_integrity,
)
from ._system_helpers import (
    PROCESSOR_IMAGE,
    active_database,
    create_test_database,
    db_query,
    list_audio_segments,
    make_processor_env,
    podman_logs,
    podman_run,
    podman_stop_rm,
    require_processor_image,
    seed_test_microphones,
    wait_for_db_rows,
    wait_for_segments,
)
from .conftest import (
    PODMAN_SOCKET,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    require_primary_mic,
)

log = structlog.get_logger()

pytestmark = [
    pytest.mark.system_hw_auto,
]


_USB_PRESENT = has_usb_audio_device()
PROCESSED_SAMPLE_RATE = 48_000


def _inspect_audio_segment(path: Path) -> tuple[int, int, str]:
    """Return ``(sample_rate, channels, format_name)`` via libsndfile and verify FLAC integrity."""
    info = sf.info(str(path))
    assert info.frames > 0, f"Audio segment {path.name} has 0 frames"
    if path.suffix.lower() == ".flac":
        verify_flac_integrity(path)
    return info.samplerate, info.channels, info.format


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestDeviceValidation:
    """Validate ALSA device accessibility and native Rust Recorder capture compatibility."""

    def test_alsa_device_queryable(self, primary_device: DeviceInfo) -> None:
        """Primary mic's ALSA device can be queried via arecord."""
        alsa_device = primary_device.alsa_device
        result = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5)
        card_num = alsa_device.split(":")[1].split(",")[0] if ":" in alsa_device else alsa_device
        card_marker = f"card {card_num}:"
        assert card_marker in result.stdout, f"Device {alsa_device} not found in arecord -l output"

        card_line = ""
        for line in result.stdout.splitlines():
            if card_marker in line:
                card_line = line.strip()
                break
        log.info("test.alsa_queryable", device=alsa_device, card_info=card_line)

    def test_rust_recorder_opens_device(self, primary_device: DeviceInfo, tmp_path: Path) -> None:
        """Native Rust ``silvasonic-recorder run`` opens the ALSA device and writes 1 FLAC."""
        recorder_bin = require_recorder_binary()
        mic = require_primary_mic()
        alsa_device = primary_device.alsa_device
        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        instance_id = primary_device.stable_device_id
        workspace_name = "open-check"
        cfg = make_test_recorder_config(
            instance_id=instance_id,
            workspace_name=workspace_name,
            profile_slug=mic.slug,
            device=AlsaDeviceSelector(kind="alsa", alsa_device=alsa_device),
            sample_rate_hz=mic.sample_rate_hz,
            channels=mic.capture_channels,
            processed_enabled=False,
            segment_duration_s=1,
            output_format="flac",
        )
        cfg_path = write_recorder_config(data_root, cfg)
        env = {
            **os.environ,
            "SILVASONIC_DATA_ROOT": str(data_root),
            "SILVASONIC_RUNTIME_PATH": str(runtime_root),
            "SILVASONIC_DEVELOPMENT_MODE": "false",
            "SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS": "1",
            "SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS": "100",
        }
        result = subprocess.run(
            [str(recorder_bin), "run", "--instance", instance_id, "--config", str(cfg_path)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, (
            f"silvasonic-recorder failed on {alsa_device} at {mic.sample_rate_hz} Hz:\n"
            f"stdout={result.stdout}\nstderr={result.stderr}"
        )
        raw_flacs = list((data_root / "recorder" / workspace_name / "data" / "raw").glob("*.flac"))
        assert len(raw_flacs) == 1, f"Expected 1 FLAC segment, found {raw_flacs}"
        sr, ch, fmt = _inspect_audio_segment(raw_flacs[0])
        assert sr == mic.sample_rate_hz
        assert ch == mic.capture_channels
        assert fmt == "FLAC"
        log.info(
            "test.rust_recorder_accepted",
            device=alsa_device,
            sample_rate=sr,
            channels=ch,
            format=fmt,
        )


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestRealAudioCapture:
    """Verify live dual-stream FLAC capture with real hardware via native Rust Recorder."""

    _RUST_SEGMENT_S = 2

    def test_rust_pipeline_captures_valid_audio(
        self,
        primary_device: DeviceInfo,
        tmp_path: Path,
    ) -> None:
        """Native Rust Recorder with real USB mic produces valid dual-stream FLAC files.

        Verifies:
        1. At least 1 raw and 1 processed FLAC file created via oneshot target.
        2. Raw FLAC matches native sample rate and capture channel count.
        3. Processed FLAC has 48 kHz rate and passes ``flac -t``.
        4. ``.buffer/`` is empty after clean exit.
        """
        recorder_bin = require_recorder_binary()
        mic = require_primary_mic()
        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        instance_id = primary_device.stable_device_id
        workspace_name = "capture-test"
        cfg = make_test_recorder_config(
            instance_id=instance_id,
            workspace_name=workspace_name,
            profile_slug=mic.slug,
            device=AlsaDeviceSelector(kind="alsa", alsa_device=primary_device.alsa_device),
            sample_rate_hz=mic.sample_rate_hz,
            channels=mic.capture_channels,
            gain_db=0.0,
            processed_enabled=True,
            segment_duration_s=self._RUST_SEGMENT_S,
            output_format="flac",
        )
        cfg_path = write_recorder_config(data_root, cfg)
        env = {
            **os.environ,
            "SILVASONIC_DATA_ROOT": str(data_root),
            "SILVASONIC_RUNTIME_PATH": str(runtime_root),
            "SILVASONIC_DEVELOPMENT_MODE": "false",
            "SILVASONIC_RECORDER_TEST_ONESHOT_SEGMENTS": "1",
            "SILVASONIC_RECORDER_TEST_POLL_INTERVAL_MS": "100",
        }
        result = subprocess.run(
            [str(recorder_bin), "run", "--instance", instance_id, "--config", str(cfg_path)],
            env=env,
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert result.returncode == 0, (
            f"silvasonic-recorder failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        )

        workspace = data_root / "recorder" / workspace_name
        data_dir = workspace / "data" / "raw"
        raw_files = list_audio_segments(data_dir)
        assert len(raw_files) >= 1, (
            f"Expected at least 1 raw FLAC in {data_dir}, found {len(raw_files)}. "
            f"Buffer dir contents: {list((workspace / '.buffer' / 'raw').glob('*'))}"
        )

        proc_dir = workspace / "data" / "processed"
        proc_files = list_audio_segments(proc_dir)
        assert len(proc_files) >= 1, (
            f"Expected at least 1 processed FLAC in {proc_dir}, found {len(proc_files)}"
        )

        for stream in ("raw", "processed"):
            left = list((workspace / ".buffer" / stream).glob("*"))
            assert left == [], f".buffer/{stream} not empty after clean exit: {left}"

        raw_sr, raw_ch, raw_fmt = _inspect_audio_segment(raw_files[0])
        assert raw_sr == mic.sample_rate_hz
        assert raw_ch == mic.capture_channels
        assert raw_fmt == "FLAC"

        proc_sr, proc_ch, proc_fmt = _inspect_audio_segment(proc_files[0])
        assert proc_sr == PROCESSED_SAMPLE_RATE, (
            f"Processed SR {proc_sr} != {PROCESSED_SAMPLE_RATE}"
        )
        assert proc_ch == mic.capture_channels
        assert proc_fmt == "FLAC"


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestFullHardwareLifecycle:
    """End-to-end: device detection → DB → Controller config file → native binary → FLAC."""

    async def test_plug_to_flac(
        self,
        primary_device: DeviceInfo,
        seeded_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """Full lifecycle: Plug → Scan → Match → DB → Config File → Native Binary → FLAC."""
        recorder_bin = require_recorder_binary()
        session_factory = seeded_db

        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(primary_device, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({primary_device.alsa_name}) did not match "
                f"profile '{require_primary_mic().slug}' (score={match_result.score})"
            )

        async with session_factory() as session:
            await upsert_microphone(
                primary_device,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            configs = await evaluator.evaluate(session)

        matching = [c for c in configs if c.instance_id == primary_device.stable_device_id]
        assert len(matching) == 1
        cfg = matching[0]

        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        store = RecorderConfigStore(data_root / "config" / "recorder")
        store.sync(matching)
        cfg_path = data_root / "config" / "recorder" / f"{cfg.instance_id}.json"

        proc = NativeRecorderProcess(
            binary=recorder_bin,
            instance_id=cfg.instance_id,
            data_root=data_root,
            runtime_root=runtime_root,
            config_path=cfg_path,
            workspace_name=cfg.workspace_name,
            mock_source=False,
            oneshot_segments=1,
        )
        with proc:
            proc.wait_for_state("recording", timeout=15.0)
            wait_for_segments(proc.raw_dir, min_count=1, timeout=40.0)
            assert proc.stop(timeout=20.0) == 0, proc.logs()

        raw_segs = list_audio_segments(proc.raw_dir)
        assert len(raw_segs) >= 1, f"No raw FLAC segments in {proc.raw_dir}"
        for seg in raw_segs:
            _inspect_audio_segment(seg)


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestFullPipelineE2E:
    """E2E with real USB hardware: Controller config → native binary → status.json / Processor."""

    async def test_full_pipeline_with_status_file(
        self,
        primary_device: DeviceInfo,
        seeded_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """Scan → Match → DB → Controller config → native binary → FLAC + typed status.json."""
        recorder_bin = require_recorder_binary()
        session_factory = seeded_db

        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(primary_device, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({primary_device.alsa_name}) did not match "
                f"profile '{require_primary_mic().slug}' (score={match_result.score})"
            )

        async with session_factory() as session:
            await upsert_microphone(
                primary_device,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            configs = await evaluator.evaluate(session)

        matching = [c for c in configs if c.instance_id == primary_device.stable_device_id]
        assert len(matching) == 1
        cfg = matching[0]

        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        RecorderConfigStore(data_root / "config" / "recorder").sync(matching)
        cfg_path = data_root / "config" / "recorder" / f"{cfg.instance_id}.json"

        proc = NativeRecorderProcess(
            binary=recorder_bin,
            instance_id=cfg.instance_id,
            data_root=data_root,
            runtime_root=runtime_root,
            config_path=cfg_path,
            workspace_name=cfg.workspace_name,
            mock_source=False,
        )
        with proc:
            beat = proc.wait_for_state("recording", timeout=15.0)
            assert beat.service == "recorder"
            assert beat.health["status"] == "ok"
            assert beat.recorder is not None
            assert beat.recorder.state == "recording"

            # Verify both Controller health monitor and API FileStatusSource read it live
            obs = RecorderHealthMonitor(runtime_root).check([cfg.instance_id])[cfg.instance_id]
            assert obs.healthy is True
            api_beats = await FileStatusSource(runtime_root).read()
            assert api_beats.available
            assert cfg.instance_id in api_beats.by_instance

            raw_segs = wait_for_segments(proc.raw_dir, min_count=1, timeout=40.0)
            assert proc.stop(timeout=20.0) == 0, proc.logs()

        raw_sr, raw_ch, raw_fmt = _inspect_audio_segment(raw_segs[0])
        assert raw_ch >= 1
        assert raw_sr == require_primary_mic().sample_rate_hz
        assert raw_fmt == "FLAC"

    @pytest.mark.skipif(not SOCKET_AVAILABLE, reason=f"Podman socket not found at {PODMAN_SOCKET}")
    @pytest.mark.timeout(120)
    async def test_hw_recorder_to_processor_pipeline(
        self,
        primary_device: DeviceInfo,
        seeded_db: async_sessionmaker[AsyncSession],
        hw_redis: tuple[str, int, str],
        tmp_path: Path,
    ) -> None:
        """Real USB mic → native Recorder → FLAC → Processor container → recordings in DB."""
        recorder_bin = require_recorder_binary()
        require_processor_image()

        _redis_host, _redis_port, hw_network = hw_redis
        session_factory = seeded_db

        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(primary_device, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({primary_device.alsa_name}) did not match "
                f"profile '{require_primary_mic().slug}' (score={match_result.score})"
            )

        async with session_factory() as session:
            await upsert_microphone(
                primary_device,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            configs = await evaluator.evaluate(session)

        matching = [c for c in configs if c.instance_id == primary_device.stable_device_id]
        assert len(matching) == 1
        cfg = matching[0]

        db_dir = tmp_path / "database"
        db_name = str(db_dir)
        processor_name = f"silvasonic-processor-hw-{TEST_RUN_ID}"

        data_root = tmp_path / "data"
        runtime_root = tmp_path / "runtime"
        # Use hardware_id as workspace_name so seed_test_microphones maps it directly.
        hw_cfg = cfg.model_copy(update={"workspace_name": primary_device.stable_device_id})
        cfg_path = write_recorder_config(data_root, hw_cfg)
        recordings_root = data_root / "recorder"

        cleanup = contextlib.ExitStack()
        proc = NativeRecorderProcess(
            binary=recorder_bin,
            instance_id=hw_cfg.instance_id,
            data_root=data_root,
            runtime_root=runtime_root,
            config_path=cfg_path,
            workspace_name=hw_cfg.workspace_name,
            mock_source=False,
        )
        try:
            await asyncio.to_thread(create_test_database, db_dir)
            cleanup.enter_context(active_database(db_dir))
            seed_test_microphones(db_name, [primary_device.stable_device_id])

            proc.start()
            proc.wait_for_state("recording", timeout=15.0)
            wait_for_segments(proc.raw_dir, min_count=1, timeout=40.0)

            podman_run(
                processor_name,
                PROCESSOR_IMAGE,
                env={
                    **make_processor_env(),
                    "SILVASONIC_REDIS_URL": "redis://silvasonic-redis:6379/0",
                },
                volumes=[f"{recordings_root}:/data/recorder:z"],
                network=hw_network,
            )

            count = wait_for_db_rows(
                db_name,
                "SELECT COUNT(*) FROM recordings",
                min_count=1,
                timeout=20,
            )
            if count == 0:
                log.warning(
                    "test.indexer_no_rows",
                    processor_logs=podman_logs(processor_name),
                )
            assert count >= 1

            rows_str = db_query(
                db_name,
                "SELECT m.hardware_id, r.raw_path, r.duration_s, r.sample_rate_hz "
                "FROM recordings r JOIN microphones m ON m.id = r.microphone_id LIMIT 5",
            )
            for line in rows_str.splitlines():
                parts = line.split("|")
                if len(parts) < 4:
                    continue
                assert parts[0].strip() == primary_device.stable_device_id
                assert parts[1].strip().endswith(".flac")
                assert float(parts[2].strip()) > 0
                assert int(parts[3].strip()) == require_primary_mic().sample_rate_hz
        finally:
            proc.stop(timeout=20.0)
            podman_stop_rm(processor_name)
            cleanup.close()
