"""Hardware-dependent recording tests — require real USB microphone.

Tests the full recording pipeline with real audio hardware (ADR-0051 native Rust
Recorder + FLAC-first storage):
- Device validation (ALSA query + native Rust Recorder capture check)
- Live audio capture via native ``silvasonic-recorder`` → lossless FLAC verification
- Full lifecycle: Plug → Scan → DB → Container with /dev/snd → FLAC output

These tests are **never** included in CI or ``just ci``.
Run manually with:

    just test-hw

All tests in this module are fully automated (no ``input()`` prompts).
They require a connected USB microphone but no manual interaction.

Skip conditions:
- No USB-Audio device detected → all tests skipped
- Primary mic not connected → respective tests skipped
- Podman socket not available → container tests skipped
- Recorder image not built → container tests skipped
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import cast

import pytest
import soundfile as sf
import structlog
from silvasonic.controller.container_manager import ContainerManager
from silvasonic.controller.container_spec import (
    MountSpec,
    RestartPolicy,
    Tier2ServiceSpec,
)
from silvasonic.controller.device_scanner import DeviceInfo
from silvasonic.controller.podman_client import SilvasonicPodmanClient
from silvasonic.controller.profile_matcher import ProfileMatcher
from silvasonic.controller.reconciler import MicrophoneStateEvaluator
from silvasonic.recorder.ffmpeg_pipeline import (
    PROCESSED_SAMPLE_RATE,
    FFmpegConfig,
    FFmpegPipeline,
    probe_alsa_channel_option,
)
from silvasonic.recorder.workspace import ensure_workspace
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ._hw_helpers import (
    has_usb_audio_device,
    require_recorder_binary,
    verify_flac_integrity,
)
from ._system_helpers import (
    PODMAN_CLI_TIMEOUT_S,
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
    RECORDER_IMAGE,
    SOCKET_AVAILABLE,
    TEST_RUN_ID,
    require_primary_mic,
    require_recorder_image,
)

log = structlog.get_logger()

pytestmark = [
    pytest.mark.system_hw_auto,
]


_USB_PRESENT = has_usb_audio_device()


# ---------------------------------------------------------------------------
# Polling helpers (replace fixed time.sleep)
# ---------------------------------------------------------------------------


def _ffprobe_wav(path: Path) -> tuple[int, int, str]:
    """Return (sample_rate, channels, codec) via ffprobe."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=sample_rate,channels,codec_name",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, f"ffprobe failed on {path.name}: {result.stderr}"
    parts = result.stdout.strip().split(",")
    assert len(parts) >= 3, f"Unexpected ffprobe output: {result.stdout}"
    return int(parts[1]), int(parts[2]), parts[0]


def _inspect_audio_segment(path: Path) -> tuple[int, int, str]:
    """Return ``(sample_rate, channels, format_name)`` via libsndfile and verify FLAC integrity."""
    info = sf.info(str(path))
    assert info.frames > 0, f"Audio segment {path.name} has 0 frames"
    if path.suffix.lower() == ".flac":
        verify_flac_integrity(path)
    return info.samplerate, info.channels, info.format


def _dump_container_logs(container_name: str) -> None:
    """Log container stdout/stderr via structlog for debugging."""
    try:
        result = subprocess.run(
            ["podman", "logs", container_name],
            capture_output=True,
            text=True,
            timeout=PODMAN_CLI_TIMEOUT_S,
        )
        log.warning(
            "test.container_logs",
            container=container_name,
            stdout=result.stdout[-500:] if result.stdout else "",
            stderr=result.stderr[-500:] if result.stderr else "",
        )
    except Exception as exc:
        log.warning("test.container_logs_failed", container=container_name, error=str(exc))


# ---------------------------------------------------------------------------
# Test: Device Validation (ALSA query + sample rate)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestDeviceValidation:
    """Validate ALSA device accessibility and profile sample rate compatibility.

    These tests verify that the configured microphone's ALSA device is
    queryable by arecord and that the profile's sample rate is accepted.
    """

    def test_alsa_device_queryable(self, primary_device: DeviceInfo) -> None:
        """Primary mic's ALSA device can be queried via arecord.

        Verifies that ``arecord -l`` lists the expected card number.
        """
        alsa_device = primary_device.alsa_device
        result = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5)
        # Extract card number from device string (e.g. "hw:2,0" → "2")
        card_num = alsa_device.split(":")[1].split(",")[0] if ":" in alsa_device else alsa_device
        card_marker = f"card {card_num}:"
        assert card_marker in result.stdout, f"Device {alsa_device} not found in arecord -l output"

        card_line = ""
        for line in result.stdout.splitlines():
            if card_marker in line:
                card_line = line.strip()
                break
        log.info("test.alsa_queryable", device=alsa_device, card_info=card_line)

    def test_ffmpeg_accepts_device(self, primary_device: DeviceInfo) -> None:
        """FFmpeg can open the ALSA device for a brief capture.

        This is the host's FFmpeg, not the Recorder image's, so the channel
        option is the one the Recorder would pick for it.
        """
        mic = require_primary_mic()
        alsa_device = primary_device.alsa_device
        sample_rate = mic.sample_rate_hz
        channel_args = FFmpegConfig(channels=1).alsa_channel_args(probe_alsa_channel_option())

        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-f",
                "alsa",
                "-sample_rate",
                str(sample_rate),
                *channel_args,
                "-i",
                alsa_device,
                "-t",
                "0.5",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, (
            f"FFmpeg failed to open {alsa_device} at {sample_rate} Hz: {result.stderr}"
        )
        log.info("test.ffmpeg_accepted", device=alsa_device, sample_rate=sample_rate)

    @pytest.mark.skip(
        reason=(
            "blocked on rc2: calls retired pre-R2a CLI (--oneshot-segments) "
            "and awaits rc2 native hardware harness"
        )
    )
    def test_rust_recorder_opens_device(self, primary_device: DeviceInfo, tmp_path: Path) -> None:
        """Native Rust ``silvasonic-recorder`` opens the ALSA device and writes 1 FLAC segment."""
        recorder_bin = require_recorder_binary()
        mic = require_primary_mic()
        alsa_device = primary_device.alsa_device
        workspace = tmp_path / "open_check"
        workspace.mkdir(parents=True, exist_ok=True)
        cfg_json = json.dumps(
            {
                "audio": {
                    "sample_rate_hz": mic.sample_rate_hz,
                    "channels": mic.channels,
                    "capture_channels": mic.capture_channels,
                    "sample_format": "S16LE",
                },
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": False,
                    "segment_duration_s": 1,
                },
            }
        )
        env = {
            **os.environ,
            "SILVASONIC_RECORDER_DEVICE": alsa_device,
            "SILVASONIC_RECORDER_WORKSPACE": str(workspace),
            "SILVASONIC_RECORDER_PORT": "0",
            "SILVASONIC_REDIS_URL": "",
            "SILVASONIC_RECORDER_CONFIG_JSON": cfg_json,
        }
        result = subprocess.run(
            [str(recorder_bin), "--oneshot-segments", "1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, (
            f"silvasonic-recorder failed on {alsa_device} at {mic.sample_rate_hz} Hz:\n"
            f"stdout={result.stdout}\nstderr={result.stderr}"
        )
        raw_flacs = list((workspace / "data" / "raw").glob("*.flac"))
        assert len(raw_flacs) == 1, f"Expected 1 FLAC segment, found {raw_flacs}"
        sr, ch, fmt = _inspect_audio_segment(raw_flacs[0])
        assert sr == mic.sample_rate_hz
        assert ch == mic.channels
        assert fmt == "FLAC"
        log.info(
            "test.rust_recorder_accepted",
            device=alsa_device,
            sample_rate=sr,
            channels=ch,
            format=fmt,
        )


# ---------------------------------------------------------------------------
# Test: Real Audio Capture (Native Rust Recorder → FLAC + integrity validation)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
class TestRealAudioCapture:
    """Verify live audio capture with real hardware (FFmpeg on rc1; Rust skipped until rc2)."""

    _SEGMENT_S = 3
    _CAPTURE_S = 3.5
    _RUST_SEGMENT_S = 2

    def _make_pipeline(
        self,
        workspace: Path,
        device: str,
        sample_rate: int,
    ) -> FFmpegPipeline:
        """Create a pipeline with test-friendly short segment duration."""
        ensure_workspace(workspace)
        cfg = FFmpegConfig(
            sample_rate_hz=sample_rate,
            channels=1,
            sample_format="S16LE",
            segment_duration_s=self._SEGMENT_S,
            gain_db=0.0,
        )
        return FFmpegPipeline(config=cfg, workspace=workspace, device=device)

    @staticmethod
    def _run_pipeline(pipeline: FFmpegPipeline, duration_s: float) -> None:
        """Start pipeline, wait for *duration_s*, then stop."""
        pipeline.start()
        time.sleep(duration_s)
        pipeline.stop()

    def test_pipeline_captures_valid_audio(
        self,
        primary_device: DeviceInfo,
        tmp_path: Path,
    ) -> None:
        """FFmpegPipeline with real device produces valid WAV files.

        Verifies:
        1. At least 1 raw and 1 processed WAV file created.
        2. Raw WAV header matches expected sample rate and codec.
        3. Processed WAV has correct downsampled rate.
        """
        workspace = tmp_path / "capture_test"
        pipeline = self._make_pipeline(
            workspace,
            primary_device.alsa_device,
            require_primary_mic().sample_rate_hz,
        )

        self._run_pipeline(pipeline, self._CAPTURE_S)
        assert not pipeline.is_active, "Pipeline should be inactive after stop()"

        data_dir = workspace / "data" / "raw"
        wav_files = list(data_dir.glob("*.wav"))
        assert len(wav_files) >= 1, (
            f"Expected at least 1 WAV file in {data_dir}, "
            f"found {len(wav_files)}. "
            f"Buffer dir contents: {list((workspace / '.buffer' / 'raw').glob('*'))}"
        )

        proc_dir = workspace / "data" / "processed"
        proc_wavs = list(proc_dir.glob("*.wav"))
        assert len(proc_wavs) >= 1, (
            f"Expected at least 1 processed WAV in {proc_dir}, found {len(proc_wavs)}"
        )

        log.info(
            "test.capture_complete",
            raw_count=len(wav_files),
            processed_count=len(proc_wavs),
        )

        raw_sr, raw_ch, raw_codec = _ffprobe_wav(wav_files[0])
        assert raw_ch >= 1
        log.info(
            "test.raw_wav_valid",
            file=wav_files[0].name,
            sample_rate=raw_sr,
            channels=raw_ch,
            codec=raw_codec,
        )

        proc_sr, _proc_ch, _proc_codec = _ffprobe_wav(proc_wavs[0])
        assert proc_sr == PROCESSED_SAMPLE_RATE, (
            f"Processed WAV SR {proc_sr} != {PROCESSED_SAMPLE_RATE}"
        )
        log.info(
            "test.processed_wav_valid",
            file=proc_wavs[0].name,
            sample_rate=proc_sr,
        )

    @pytest.mark.skip(
        reason=(
            "blocked on rc2: calls retired pre-R2a CLI (--oneshot-segments) "
            "and awaits rc2 native hardware harness"
        )
    )
    def test_rust_pipeline_captures_valid_audio(
        self,
        primary_device: DeviceInfo,
        tmp_path: Path,
    ) -> None:
        """Native Rust Recorder with real USB mic produces valid dual-stream FLAC files.

        Verifies:
        1. At least 1 raw and 1 processed FLAC file created via ``--oneshot-segments 1``.
        2. Raw FLAC matches native sample rate and configured output channels (e.g. RØDE 2→1 mono).
        3. Processed FLAC has 48 kHz rate and passes ``flac -t``.
        4. ``.buffer/`` is empty after clean exit.
        """
        recorder_bin = require_recorder_binary()
        mic = require_primary_mic()
        workspace = tmp_path / "capture_test"
        workspace.mkdir(parents=True, exist_ok=True)
        cfg_json = json.dumps(
            {
                "audio": {
                    "sample_rate_hz": mic.sample_rate_hz,
                    "channels": mic.channels,
                    "capture_channels": mic.capture_channels,
                    "sample_format": "S16LE",
                },
                "processing": {"gain_db": 0.0},
                "stream": {
                    "raw_enabled": True,
                    "processed_enabled": True,
                    "segment_duration_s": self._RUST_SEGMENT_S,
                },
            }
        )
        env = {
            **os.environ,
            "SILVASONIC_RECORDER_DEVICE": primary_device.alsa_device,
            "SILVASONIC_RECORDER_WORKSPACE": str(workspace),
            "SILVASONIC_RECORDER_PORT": "0",
            "SILVASONIC_REDIS_URL": "",
            "SILVASONIC_RECORDER_CONFIG_JSON": cfg_json,
        }
        result = subprocess.run(
            [str(recorder_bin), "--oneshot-segments", "1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, (
            f"silvasonic-recorder failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        )

        # Verify raw FLAC files
        data_dir = workspace / "data" / "raw"
        raw_files = list_audio_segments(data_dir)
        assert len(raw_files) >= 1, (
            f"Expected at least 1 raw FLAC in {data_dir}, found {len(raw_files)}. "
            f"Buffer dir contents: {list((workspace / '.buffer' / 'raw').glob('*'))}"
        )

        # Verify processed FLAC files
        proc_dir = workspace / "data" / "processed"
        proc_files = list_audio_segments(proc_dir)
        assert len(proc_files) >= 1, (
            f"Expected at least 1 processed FLAC in {proc_dir}, found {len(proc_files)}"
        )

        for stream in ("raw", "processed"):
            left = list((workspace / ".buffer" / stream).glob("*"))
            assert left == [], f".buffer/{stream} not empty after clean exit: {left}"

        log.info(
            "test.capture_complete",
            raw_count=len(raw_files),
            processed_count=len(proc_files),
        )

        # Validate raw FLAC header + MD5 integrity
        raw_sr, raw_ch, raw_fmt = _inspect_audio_segment(raw_files[0])
        assert raw_sr == mic.sample_rate_hz
        assert raw_ch == mic.channels
        assert raw_fmt == "FLAC"
        log.info(
            "test.raw_segment_valid",
            file=raw_files[0].name,
            sample_rate=raw_sr,
            channels=raw_ch,
            format=raw_fmt,
        )

        # Validate processed FLAC header + MD5 integrity
        proc_sr, proc_ch, proc_fmt = _inspect_audio_segment(proc_files[0])
        assert proc_sr == PROCESSED_SAMPLE_RATE, (
            f"Processed SR {proc_sr} != {PROCESSED_SAMPLE_RATE}"
        )
        assert proc_ch == mic.channels
        assert proc_fmt == "FLAC"
        log.info(
            "test.processed_segment_valid",
            file=proc_files[0].name,
            sample_rate=proc_sr,
        )


# ---------------------------------------------------------------------------
# Test: Full Hardware Lifecycle (Plug → Container → WAV)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
@pytest.mark.skipif(
    not SOCKET_AVAILABLE,
    reason=f"Podman socket not found at {PODMAN_SOCKET}",
)
class TestFullHardwareLifecycle:
    """End-to-end: device detection → DB → container with real /dev/snd → WAV.

    This is the critical test that verifies the ENTIRE production lifecycle
    from USB device detection to actual audio recording inside a
    containerized Recorder with /dev/snd passthrough.
    """

    async def test_plug_to_wav(
        self,
        primary_device: DeviceInfo,
        seeded_db: async_sessionmaker[AsyncSession],
        hw_redis: tuple[str, int, str],
        tmp_path: Path,
    ) -> None:
        """Full lifecycle: Plug → Scan → Match → DB → Container → WAV output.

        Steps:
        1. Use detected primary device (already scanned via fixture).
        2. Match against seeded profiles → auto-enroll.
        3. Evaluate desired state → Tier2ServiceSpec.
        4. Start container with REAL /dev/snd passthrough.
        5. Poll for WAV files (replaces fixed sleep).
        6. Stop container and verify WAV files in workspace.
        """
        require_recorder_image()

        _redis_host, _redis_port, hw_network = hw_redis

        session_factory = seeded_db

        # Step 2: Match profile
        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(primary_device, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({primary_device.alsa_name}) did not match "
                f"profile '{require_primary_mic().slug}' (score={match_result.score})"
            )

        # Step 3: Upsert as enrolled
        from silvasonic.controller.microphone_repository import upsert_microphone

        async with session_factory() as session:
            await upsert_microphone(
                primary_device,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        # Step 4: Evaluate → get spec
        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            specs = await evaluator.evaluate(session)

        matching = [
            s
            for s in specs
            if s.labels.get("io.silvasonic.device_id") == primary_device.stable_device_id
        ]
        assert len(matching) == 1, (
            f"Expected 1 spec for {primary_device.stable_device_id}, got {len(matching)}"
        )
        spec = matching[0]

        # Step 5: Create container with REAL /dev/snd (the key difference!)
        test_name = f"silvasonic-recorder-system-test-hw-lifecycle-{TEST_RUN_ID}"

        workspace = tmp_path / "hw_lifecycle"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        test_spec = Tier2ServiceSpec(
            image=RECORDER_IMAGE,
            name=test_name,
            network=hw_network,
            environment={
                **spec.environment,
                "SILVASONIC_RECORDER_WORKSPACE": "/app/workspace",
            },
            labels={
                **spec.labels,
                "io.silvasonic.test": "system_hw_auto",
                "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
            },
            mounts=[
                MountSpec(
                    source=str(workspace),
                    target="/app/workspace",
                    read_only=False,
                ),
            ],
            devices=["/dev/snd"],
            group_add=["audio"],
            privileged=True,
            restart_policy=RestartPolicy(name="no", max_retry_count=0),
            memory_limit="256m",
            cpu_limit=1.0,
            oom_score_adj=-999,
        )

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            info = mgr.start(test_spec)
            assert info is not None, "Container start failed"
            assert info.get("name") == test_name

            # Step 6: Poll for audio segments (FLAC default per ADR-0051, or WAV)
            data_dir = workspace / "data" / "raw"
            log.info("test.waiting_for_segments", directory=str(data_dir), timeout_s=40)
            wait_for_segments(data_dir, min_count=1, timeout=40)

            # Step 7: Stop container gracefully (promotes final segment)
            mgr.stop(test_name, timeout=10)

            # Step 8: Verify audio segment files exist in the workspace
            buffer_dir = workspace / ".buffer" / "raw"
            segs_in_data = list_audio_segments(data_dir)
            segs_in_buffer = list_audio_segments(buffer_dir)
            total_segs = len(segs_in_data) + len(segs_in_buffer)

            if total_segs < 1:
                _dump_container_logs(test_name)

            assert total_segs >= 1, (
                f"No audio segments found in workspace {workspace}. "
                f"data/raw: {segs_in_data}, .buffer/raw: {segs_in_buffer}. "
                f"Check container logs with: podman logs {test_name}"
            )

            # Verify processed segments
            proc_data_dir = workspace / "data" / "processed"
            proc_buffer_dir = workspace / ".buffer" / "processed"
            proc_in_data = list_audio_segments(proc_data_dir)
            proc_in_buffer = list_audio_segments(proc_buffer_dir)
            total_proc = len(proc_in_data) + len(proc_in_buffer)
            assert total_proc >= 1, (
                f"No processed audio segments found in {workspace}. "
                f"data/processed: {proc_in_data}, .buffer/processed: {proc_in_buffer}"
            )

            log.info(
                "test.lifecycle_verified",
                raw_promoted=len(segs_in_data),
                raw_buffered=len(segs_in_buffer),
                processed_total=total_proc,
            )

            # Cleanup
            mgr.remove(test_name)
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(test_name).remove(force=True)
            client.close()


# ---------------------------------------------------------------------------
# Test: Full Pipeline E2E (DB + Redis + Podman + Real Hardware + WAV + Heartbeat)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _USB_PRESENT, reason="No USB-Audio device connected")
@pytest.mark.skipif(not SOCKET_AVAILABLE, reason="Podman socket not available")
class TestFullPipelineE2E:
    """Ultimate E2E: USB scan → DB → Redis → Container → WAV + Heartbeat.

    This is the comprehensive production-path confidence test for v0.5.0.
    Unlike ``TestFullHardwareLifecycle``, this test also includes:

    - A real Redis on an isolated test network for heartbeat verification.
    - WAV header validation (sample rate, channels, format).
    - Redis heartbeat assertions (service, health, watchdog metadata).
    - Container health-endpoint check.
    - Processor Indexer pipeline (v0.5.0): real WAV → DB registration.
    """

    async def test_full_pipeline_with_heartbeat(
        self,
        primary_device: DeviceInfo,
        seeded_db: async_sessionmaker[AsyncSession],
        hw_redis: tuple[str, int, str],
        tmp_path: Path,
    ) -> None:
        """Full pipeline: Scan → Match → DB → Container → WAV + Redis heartbeat.

        Validates:
        1. Profile matching and device enrollment.
        2. MicrophoneStateEvaluator produces a valid Tier2ServiceSpec.
        3. Container starts with real /dev/snd and produces dual-stream WAV files.
        4. WAV files have valid headers (correct sample rate and channels).
        5. Redis heartbeat contains service, health, recording, and watchdog metadata.
        6. Container health endpoint returns 200.
        """
        require_recorder_image()

        session_factory = seeded_db
        redis_host, redis_port, hw_network = hw_redis

        # ── Step 1: Match profile ──────────────────────────────────
        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(primary_device, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({primary_device.alsa_name}) did not match "
                f"profile '{require_primary_mic().slug}' (score={match_result.score})"
            )

        # ── Step 2: Enroll device in DB ────────────────────────────
        from silvasonic.controller.microphone_repository import upsert_microphone

        async with session_factory() as session:
            await upsert_microphone(
                primary_device,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        # ── Step 3: Evaluate desired state ─────────────────────────
        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            specs = await evaluator.evaluate(session)

        matching_specs = [
            s
            for s in specs
            if s.labels.get("io.silvasonic.device_id") == primary_device.stable_device_id
        ]
        assert len(matching_specs) == 1, (
            f"Expected 1 spec for {primary_device.stable_device_id}, got {len(matching_specs)}"
        )
        spec = matching_specs[0]

        # ── Step 4: Start Recorder container ───────────────────────
        test_name = f"silvasonic-recorder-e2e-pipeline-{TEST_RUN_ID}"
        workspace = tmp_path / "e2e_pipeline"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        test_spec = Tier2ServiceSpec(
            image=RECORDER_IMAGE,
            name=test_name,
            network=hw_network,
            environment={
                **spec.environment,
                "SILVASONIC_RECORDER_WORKSPACE": "/app/workspace",
                # Override Redis URL to point to our test Redis
                "SILVASONIC_REDIS_URL": "redis://silvasonic-redis:6379/0",
            },
            labels={
                **spec.labels,
                "io.silvasonic.test": "system_hw_e2e",
                "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
            },
            mounts=[
                MountSpec(
                    source=str(workspace),
                    target="/app/workspace",
                    read_only=False,
                ),
            ],
            devices=["/dev/snd"],
            group_add=["audio"],
            privileged=True,
            restart_policy=RestartPolicy(name="no", max_retry_count=0),
            memory_limit="256m",
            cpu_limit=1.0,
            oom_score_adj=-999,
        )

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        try:
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")
            info = mgr.start(test_spec)
            assert info is not None, "Container start failed"
            assert info.get("name") == test_name

            # ── Step 5: Poll for audio segments (FLAC default, or WAV) ──
            raw_data = workspace / "data" / "raw"
            proc_data = workspace / "data" / "processed"

            log.info("test.waiting_for_segments", directory=str(raw_data), timeout_s=40)
            raw_segs = wait_for_segments(raw_data, min_count=1, timeout=40)
            proc_segs = wait_for_segments(proc_data, min_count=1, timeout=5)

            if not raw_segs and not proc_segs:
                _dump_container_logs(test_name)

            assert len(raw_segs) >= 1, (
                f"No raw audio segments in {raw_data}. "
                f"Check container logs: podman logs {test_name}"
            )
            assert len(proc_segs) >= 1, (
                f"No processed audio segments in {proc_data}. "
                f"Check container logs: podman logs {test_name}"
            )
            log.info(
                "test.segments_found",
                raw_count=len(raw_segs),
                processed_count=len(proc_segs),
            )

            # ── Step 6: Validate audio headers & FLAC MD5 integrity ──
            raw_sr, raw_ch, raw_fmt = _inspect_audio_segment(raw_segs[0])
            assert raw_ch >= 1
            assert raw_sr == require_primary_mic().sample_rate_hz, (
                f"Raw sample rate {raw_sr} != expected {require_primary_mic().sample_rate_hz}"
            )
            log.info(
                "test.raw_segment_valid",
                sample_rate=raw_sr,
                channels=raw_ch,
                format=raw_fmt,
            )

            proc_sr, proc_ch, proc_fmt = _inspect_audio_segment(proc_segs[0])
            assert proc_ch >= 1
            assert proc_sr == PROCESSED_SAMPLE_RATE, (
                f"Processed sample rate {proc_sr} != expected {PROCESSED_SAMPLE_RATE}"
            )
            log.info(
                "test.processed_segment_valid",
                sample_rate=proc_sr,
                channels=proc_ch,
                format=proc_fmt,
            )

            # ── Step 7: Assert Redis heartbeat ─────────────────────
            import json
            from typing import Any

            from redis import Redis

            redis_client = Redis(
                host=redis_host,
                port=redis_port,
                decode_responses=True,
            )

            # Poll for heartbeat (recorder writes every ~2s)
            heartbeat_raw: str | None = None
            for _ in range(15):
                keys = cast("list[str]", redis_client.keys("silvasonic:status:*"))
                for key in keys:
                    val = redis_client.get(key)
                    if val is not None:
                        try:
                            data = json.loads(str(val))
                            if data.get("service") == "recorder":
                                heartbeat_raw = str(val)
                                break
                        except json.JSONDecodeError, TypeError:
                            continue
                if heartbeat_raw:
                    break
                time.sleep(1)

            assert heartbeat_raw is not None, (
                "No recorder heartbeat found in Redis after 15s. "
                f"Keys present: {redis_client.keys('silvasonic:*')}"
            )

            payload: dict[str, Any] = json.loads(heartbeat_raw)
            assert payload["service"] == "recorder"
            assert payload["health"]["status"] == "ok"
            assert "recording" in payload["meta"]
            assert payload["meta"]["recording"]["active"] is True
            assert payload["meta"]["recording"]["raw_enabled"] is True
            assert payload["meta"]["recording"]["processed_enabled"] is True
            assert "clock_synchronized" in payload["meta"]["recording"]

            assert "watchdog_restarts" in payload["meta"]["recording"], (
                "Watchdog metadata missing from heartbeat"
            )
            assert payload["meta"]["recording"]["watchdog_restarts"] == 0

            log.info(
                "test.heartbeat_verified",
                service=payload["service"],
                health=payload["health"]["status"],
                watchdog_restarts=payload["meta"]["recording"]["watchdog_restarts"],
            )
            redis_client.close()

            # ── Step 8: Health endpoint ────────────────────────────
            health_result = subprocess.run(
                [
                    "podman",
                    "exec",
                    test_name,
                    "curl",
                    "-sf",
                    "http://localhost:9500/healthy",
                ],
                capture_output=True,
                text=True,
                timeout=PODMAN_CLI_TIMEOUT_S,
            )
            assert health_result.returncode == 0, f"Health endpoint failed: {health_result.stderr}"
            log.info("test.health_endpoint_ok", status=200)

            # ── Teardown ───────────────────────────────────────────
            mgr.stop(test_name, timeout=10)
            mgr.remove(test_name)

            log.info("test.e2e_passed", pipeline="USB→DB→Podman→FFmpeg→WAV→Redis→Health")
        finally:
            with contextlib.suppress(Exception):
                client.containers.get(test_name).remove(force=True)
            client.close()

    @pytest.mark.timeout(120)
    async def test_hw_recorder_to_processor_pipeline(
        self,
        primary_device: DeviceInfo,
        seeded_db: async_sessionmaker[AsyncSession],
        hw_redis: tuple[str, int, str],
        tmp_path: Path,
    ) -> None:
        """Real USB mic → Recorder → WAV → Processor Indexer → recordings in DB.

        v0.5.0 HW test that validates the complete production pipeline:

        1. Recorder captures real audio from USB microphone.
        2. WAV files are promoted to device workspace.
        3. A Processor container with its own database picks up those files.
        4. Processor Indexer registers recordings in the DB.
        5. Assert recordings rows have correct metadata.

        This test uses real hardware audio, a real station database file,
        and a real Processor — the full production path.
        """
        require_recorder_image()
        require_processor_image()

        _redis_host, _redis_port, hw_network = hw_redis

        session_factory = seeded_db

        # ── Step 1: Match profile + enroll ──────────────────────────
        matcher = ProfileMatcher()
        async with session_factory() as session:
            match_result = await matcher.match(primary_device, session)

        if match_result.score < 100:
            pytest.skip(
                f"Primary mic ({primary_device.alsa_name}) did not match "
                f"profile '{require_primary_mic().slug}' (score={match_result.score})"
            )

        from silvasonic.controller.microphone_repository import upsert_microphone

        async with session_factory() as session:
            await upsert_microphone(
                primary_device,
                session,
                profile_slug=match_result.profile_slug,
                enrollment_state="enrolled",
            )
            await session.commit()

        # ── Step 2: Evaluate → get spec ─────────────────────────────
        evaluator = MicrophoneStateEvaluator()
        async with session_factory() as session:
            specs = await evaluator.evaluate(session)

        matching_specs = [
            s
            for s in specs
            if s.labels.get("io.silvasonic.device_id") == primary_device.stable_device_id
        ]
        assert len(matching_specs) == 1
        spec = matching_specs[0]

        # ── Step 3: Setup infrastructure ────────────────────────────
        db_dir = tmp_path / "database"
        db_name = str(db_dir)
        processor_name = f"silvasonic-processor-hw-{TEST_RUN_ID}"
        test_name = f"silvasonic-recorder-hw-proc-{TEST_RUN_ID}"

        workspace = tmp_path / "hw_proc_pipeline"
        workspace.mkdir(parents=True, exist_ok=True)
        workspace.chmod(0o777)

        # Recordings root mirrors production layout: {root}/{device_id}/data/processed/
        recordings_root = tmp_path / "recorder_data"
        device_dir = recordings_root / primary_device.stable_device_id
        device_dir.mkdir(parents=True, exist_ok=True)
        recordings_root.chmod(0o777)
        device_dir.chmod(0o777)

        client = SilvasonicPodmanClient(
            socket_path=PODMAN_SOCKET,
            max_retries=2,
            retry_delay=0.5,
        )
        client.connect()

        cleanup = contextlib.ExitStack()
        try:
            # Station database (SQLite): mounted into the Processor by podman_run.
            # create_test_database() starts its own event loop, so it runs in a
            # thread: this test already holds the running one.
            await asyncio.to_thread(create_test_database, db_dir)
            cleanup.enter_context(active_database(db_dir))

            # Seed device so FK constraints are satisfied
            seed_test_microphones(db_name, [primary_device.stable_device_id])

            # ── Step 4: Start Recorder with real /dev/snd ──────────
            mgr = ContainerManager(client, owner_profile=f"controller-test-{TEST_RUN_ID}")

            test_spec = Tier2ServiceSpec(
                image=RECORDER_IMAGE,
                name=test_name,
                network=hw_network,
                environment={
                    **spec.environment,
                    "SILVASONIC_RECORDER_WORKSPACE": "/app/workspace",
                    "SILVASONIC_REDIS_URL": "redis://silvasonic-redis:6379/0",
                },
                labels={
                    **spec.labels,
                    "io.silvasonic.test": "system_hw_proc",
                    "io.silvasonic.owner": f"controller-test-{TEST_RUN_ID}",
                },
                mounts=[
                    MountSpec(
                        source=str(device_dir),
                        target="/app/workspace",
                        read_only=False,
                    ),
                ],
                devices=["/dev/snd"],
                group_add=["audio"],
                privileged=True,
                restart_policy=RestartPolicy(name="no", max_retry_count=0),
                memory_limit="256m",
                cpu_limit=1.0,
                oom_score_adj=-999,
            )

            info = mgr.start(test_spec)
            assert info is not None, "Recorder container start failed"

            # ── Step 5: Poll for audio segments (FLAC default, or WAV) ──
            proc_dir = device_dir / "data" / "processed"
            log.info("test.waiting_for_recorder", directory=str(proc_dir), timeout_s=40)
            proc_segs = wait_for_segments(proc_dir, min_count=1, timeout=40)

            raw_dir = device_dir / "data" / "raw"
            raw_segs = list_audio_segments(raw_dir)

            if not proc_segs:
                _dump_container_logs(test_name)

            assert len(proc_segs) >= 1, (
                f"Recorder did not produce processed audio segments. "
                f"raw: {len(raw_segs)}, processed: {len(proc_segs)}"
            )
            log.info(
                "test.recorder_output",
                raw_count=len(raw_segs),
                processed_count=len(proc_segs),
            )

            # ── Step 6: Start Processor ────────────────────────────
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

            # ── Step 7: Poll for recordings in DB (replaces fixed 15s sleep) ──
            log.info("test.waiting_for_indexer", timeout_s=20)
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

            assert count >= 1, (
                f"Processor did not index any recordings from real hardware. "
                f"Audio segments on disk: {len(proc_segs)}"
            )

            # Verify metadata (duration_s, native sample_rate_hz, microphone)
            rows_str = db_query(
                db_name,
                "SELECT m.hardware_id, r.processed_path, r.duration_s, r.sample_rate_hz "
                "FROM recordings r JOIN microphones m ON m.id = r.microphone_id LIMIT 5",
            )
            for line in rows_str.splitlines():
                parts = line.split("|")
                if len(parts) < 4:
                    continue
                hardware_id = parts[0].strip()
                duration_s = float(parts[2].strip())
                sample_rate_hz = int(parts[3].strip())
                assert hardware_id == primary_device.stable_device_id, (
                    f"hardware_id mismatch: {hardware_id} != {primary_device.stable_device_id}"
                )
                assert duration_s > 0, f"Recording duration must be > 0, got {duration_s}"
                # recordings.sample_rate_hz is the native rate of the microphone
                assert sample_rate_hz == require_primary_mic().sample_rate_hz, (
                    f"Native sample rate {sample_rate_hz} != {require_primary_mic().sample_rate_hz}"
                )

            log.info(
                "test.processor_pipeline_passed",
                recordings_indexed=count,
                segments=len(proc_segs),
                mic=require_primary_mic().name,
            )

            # ── Teardown ──────────────────────────────────────────
            mgr.stop(test_name, timeout=10)
            mgr.remove(test_name)

        finally:
            with contextlib.suppress(Exception):
                client.containers.get(test_name).remove(force=True)
            client.close()
            podman_stop_rm(processor_name)
            cleanup.close()
