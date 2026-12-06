"""Unit tests for silvasonic.recorder.ffmpeg_pipeline module.

Tests FFmpegConfig, SegmentPromoter, and FFmpegPipeline with mocked
FFmpeg subprocess — no real audio hardware or FFmpeg binary needed.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import wave
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest
from silvasonic.recorder.ffmpeg_pipeline import (
    _ALSA_FORMAT_MAP,
    MUX_QUEUE_PACKETS,
    PACKET_S,
    PROCESSED_SAMPLE_RATE,
    WRITE_STALL_BUFFER_S,
    FFmpegConfig,
    FFmpegPipeline,
    SegmentPromoter,
    SegmentStamp,
    TimestampRegistry,
    alsa_capture_params,
    probe_alsa_channel_option,
    segment_start_time,
    wav_duration_s,
)

# What ``ffmpeg -hide_banner -h demuxer=alsa`` prints, by FFmpeg version:
# 5.1.9 (Debian bookworm), 7.1.6 (Debian trixie), 9.0.2 (Fedora 45).
_ALSA_HELP_FFMPEG_5 = (
    "Demuxer alsa [ALSA audio input]:\n"
    "ALSA indev AVOptions:\n"
    "  -sample_rate       <int>        .D.........  (from 1 to INT_MAX) (default 48000)\n"
    "  -channels          <int>        .D.........  (from 1 to INT_MAX) (default 2)\n"
)
_ALSA_HELP_FFMPEG_7 = (
    "Demuxer alsa [ALSA audio input]:\n"
    "ALSA indev AVOptions:\n"
    "  -sample_rate       <int>        .D.........  (from 1 to INT_MAX) (default 48000)\n"
    "  -channels          <int>        .D.........  (from 1 to INT_MAX) (default 2)\n"
    "\n"
)
_ALSA_HELP_FFMPEG_9 = (
    "Demuxer alsa [ALSA audio input]:\n"
    "ALSA indev AVOptions:\n"
    "  -sample_rate       <int>        .D.........  (from 1 to INT_MAX) (default 48000)\n"
    '  -ch_layout         <channel_layout> .D.........  (default "2C")\n'
)


def _probe_result(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    """Build the result of an ALSA option probe."""
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _write_wav(path: Path, duration_s: float, sample_rate: int = 8000) -> None:
    """Write a mono 16-bit WAV file of silence."""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * int(duration_s * sample_rate))


def _set_mtime(path: Path, moment: datetime) -> None:
    """Set a file's mtime to ``moment``."""
    ts = moment.timestamp()
    os.utime(path, (ts, ts))


# ===================================================================
# FFmpegConfig
# ===================================================================


@pytest.mark.unit
class TestFFmpegConfig:
    """Tests for FFmpegConfig — validated capture parameters."""

    def test_defaults(self) -> None:
        """Default config matches ADR-0011 processed target."""
        cfg = FFmpegConfig()
        assert cfg.sample_rate_hz == 48000
        assert cfg.channels == 1
        assert cfg.sample_format == "S16LE"
        assert cfg.segment_duration_s == 10
        assert cfg.gain_db == 0.0
        assert cfg.raw_enabled is True
        assert cfg.processed_enabled is True

    def test_from_injected_config(self) -> None:
        """from_injected_config extracts all fields from an RecorderRuntimeConfig."""
        config = MagicMock()
        config.audio.sample_rate_hz = 384000
        config.audio.channels = 1
        config.audio.sample_format = "S24LE"
        config.processing.gain_db = 6.0
        config.stream.segment_duration_s = 30
        config.stream.raw_enabled = True
        config.stream.processed_enabled = False

        cfg = FFmpegConfig.from_injected_config(config)
        assert cfg.sample_rate_hz == 384000
        assert cfg.channels == 1
        assert cfg.sample_format == "S24LE"
        assert cfg.gain_db == 6.0
        assert cfg.segment_duration_s == 30
        assert cfg.raw_enabled is True
        assert cfg.processed_enabled is False

    def test_ffmpeg_codec_s16le(self) -> None:
        """S16LE maps to pcm_s16le."""
        cfg = FFmpegConfig(sample_format="S16LE")
        assert cfg.ffmpeg_codec == "pcm_s16le"

    def test_ffmpeg_codec_s24le(self) -> None:
        """S24LE maps to pcm_s24le."""
        cfg = FFmpegConfig(sample_format="S24LE")
        assert cfg.ffmpeg_codec == "pcm_s24le"

    def test_ffmpeg_codec_s32le(self) -> None:
        """S32LE maps to pcm_s32le."""
        cfg = FFmpegConfig(sample_format="S32LE")
        assert cfg.ffmpeg_codec == "pcm_s32le"

    def test_alsa_format(self) -> None:
        """ALSA format map is consistent."""
        for fmt, expected in _ALSA_FORMAT_MAP.items():
            cfg = FFmpegConfig.model_validate({"sample_format": fmt})
            assert cfg.alsa_format == expected

    def test_volume_filter_zero_gain(self) -> None:
        """Zero gain returns None (no filter needed)."""
        cfg = FFmpegConfig(gain_db=0.0)
        assert cfg.ffmpeg_volume_filter is None

    def test_volume_filter_nonzero_gain(self) -> None:
        """Non-zero gain returns the volume filter string."""
        cfg = FFmpegConfig(gain_db=6.0)
        assert cfg.ffmpeg_volume_filter == "volume=6.0dB"

    def test_build_ffmpeg_args_mock_source(self) -> None:
        """Mock source uses lavfi sine generator."""
        cfg = FFmpegConfig(sample_rate_hz=48000, channels=1, sample_format="S16LE")
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/app/ws"), run_id="123", mock_source=True)

        assert "-f" in args
        assert "lavfi" in args
        assert any("sine=" in a for a in args)
        assert "-re" in args  # Force real-time processing
        assert "-f" in args
        assert "alsa" not in args

    def test_a_mock_file_is_read_in_real_time(self) -> None:
        """A looped file comes at the rate a microphone would deliver (gate run 32)."""
        cfg = FFmpegConfig(sample_rate_hz=48000, channels=1, sample_format="S16LE")
        args = cfg.build_ffmpeg_args(
            "hw:1,0", Path("/app/ws"), run_id="123", mock_source=True, mock_file=Path("/f.wav")
        )

        assert args.index("-re") < args.index("-stream_loop") < args.index("-i")
        assert args[args.index("-i") + 1] == "/f.wav"

    def test_build_ffmpeg_args_alsa_source(self) -> None:
        """ALSA source uses the device string."""
        cfg = FFmpegConfig(sample_rate_hz=384000, channels=1, sample_format="S24LE")
        args = cfg.build_ffmpeg_args("hw:2,0", Path("/app/ws"), run_id="123", mock_source=False)

        assert "alsa" in args
        assert "hw:2,0" in args
        assert "384000" in args

    def test_build_ffmpeg_args_alsa_channels_default(self) -> None:
        """Without a probed option the channel count goes in as ``-channels``."""
        cfg = FFmpegConfig(sample_rate_hz=384000, channels=1)
        args = cfg.build_ffmpeg_args("hw:2,0", Path("/app/ws"), run_id="123")

        assert args[args.index("-channels") + 1] == "1"
        assert "-ch_layout" not in args
        assert args.index("-channels") < args.index("-i")

    def test_build_ffmpeg_args_alsa_ch_layout(self) -> None:
        """An FFmpeg that only knows ``-ch_layout`` gets the count as ``<n>C``."""
        cfg = FFmpegConfig(sample_rate_hz=48000, channels=2)
        args = cfg.build_ffmpeg_args(
            "hw:2,0", Path("/app/ws"), run_id="123", alsa_channel_option="-ch_layout"
        )

        assert args[args.index("-ch_layout") + 1] == "2C"
        assert "-channels" not in args
        assert args.index("-ch_layout") < args.index("-i")

    def test_build_ffmpeg_args_mock_source_has_no_alsa_channel_option(self) -> None:
        """The mock source is not an ALSA input and takes neither option."""
        cfg = FFmpegConfig()
        args = cfg.build_ffmpeg_args(
            "hw:1,0",
            Path("/ws"),
            run_id="123",
            mock_source=True,
            alsa_channel_option="-ch_layout",
        )

        assert "-ch_layout" not in args
        assert "-channels" not in args

    def test_build_ffmpeg_args_dual_stream(self) -> None:
        """Dual stream produces two -map 0:a outputs."""
        cfg = FFmpegConfig(raw_enabled=True, processed_enabled=True)
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        map_count = args.count("-map")
        assert map_count == 2, f"Expected 2 -map flags, got {map_count}"

    def test_build_ffmpeg_args_raw_only(self) -> None:
        """Raw-only produces one -map 0:a output."""
        cfg = FFmpegConfig(raw_enabled=True, processed_enabled=False)
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        map_count = args.count("-map")
        assert map_count == 1

    def test_build_ffmpeg_args_processed_only(self) -> None:
        """Processed-only produces one -map 0:a output with -ar 48000."""
        cfg = FFmpegConfig(raw_enabled=False, processed_enabled=True)
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        map_count = args.count("-map")
        assert map_count == 1
        assert str(PROCESSED_SAMPLE_RATE) in args

    @pytest.mark.parametrize("raw_enabled", [True, False])
    def test_build_ffmpeg_args_with_gain(self, raw_enabled: bool) -> None:
        """Gain filters only the Processed output; Raw stays bit-perfect (N-04).

        ``-af`` is an output option and binds to the next output only, so it
        must sit inside each block, between its ``-map`` and its path.  Raw
        carries only the packet filter, which changes no sample.
        """
        cfg = FFmpegConfig(gain_db=12.0, raw_enabled=raw_enabled, processed_enabled=True)
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        # Split the outputs: each block runs from its -map to its output path.
        map_indices = [i for i, a in enumerate(args) if a == "-map"]
        blocks = [
            args[start : (map_indices[n + 1] if n + 1 < len(map_indices) else len(args))]
            for n, start in enumerate(map_indices)
        ]
        raw_blocks = [b for b in blocks if "/.buffer/raw/" in b[-1]]
        proc_blocks = [b for b in blocks if "/.buffer/processed/" in b[-1]]
        assert len(raw_blocks) == (1 if raw_enabled else 0)
        assert len(proc_blocks) == 1

        # No filter before the first output: it would bind to whichever comes first.
        assert "-af" not in args[: map_indices[0]]
        for raw_block in raw_blocks:
            assert raw_block.count("-af") == 1
            assert raw_block[raw_block.index("-af") + 1] == cfg.packet_filter
        proc_block = proc_blocks[0]
        assert proc_block.count("-af") == 1
        assert proc_block[proc_block.index("-af") + 1] == f"{cfg.packet_filter},volume=12.0dB"

    def test_build_ffmpeg_args_gain_raw_only(self) -> None:
        """With Processed disabled, a non-zero gain never filters Raw (N-04)."""
        cfg = FFmpegConfig(gain_db=12.0, raw_enabled=True, processed_enabled=False)
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        assert args.count("-map") == 1
        assert "/.buffer/raw/" in args[-1]
        assert args[args.index("-af") + 1] == cfg.packet_filter
        assert not [a for a in args if "volume" in a]

    def test_build_ffmpeg_args_no_gain(self) -> None:
        """Zero gain adds no volume filter: both outputs only regroup packets."""
        cfg = FFmpegConfig(gain_db=0.0)
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        filters = [args[i + 1] for i, a in enumerate(args) if a == "-af"]
        assert filters == [cfg.packet_filter, cfg.packet_filter]

    def test_build_ffmpeg_args_segment_options(self) -> None:
        """Segment muxer options use run_id and sequence natively."""
        cfg = FFmpegConfig(segment_duration_s=15)
        # Passing run_id is now required to generate safe filenames.
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), mock_source=True, run_id="1a2b3c4d")

        assert "-f" in args
        assert "segment" in args
        assert "-segment_time" in args
        seg_idx = args.index("-segment_time")
        assert args[seg_idx + 1] == "15"

        # Must retain internal pts/dts resets for standard audio playback length!
        assert "-reset_timestamps" in args
        assert args[args.index("-reset_timestamps") + 1] == "1"

        # Naming MUST NOT use strftime anymore!
        assert "-strftime" not in args
        # Output must be run_id separated with integer format
        assert any("1a2b3c4d_%08d.wav" in a for a in args)

    def test_build_ffmpeg_args_no_segment_list(self) -> None:
        """No -segment_list arguments are generated (CSV removed)."""
        cfg = FFmpegConfig()
        args = cfg.build_ffmpeg_args("hw:1,0", Path("/ws"), run_id="123", mock_source=True)

        assert "-segment_list" not in args
        assert "-segment_list_type" not in args

    def test_build_ffmpeg_args_custom_binary(self) -> None:
        """Custom FFmpeg binary path is used."""
        cfg = FFmpegConfig()
        args = cfg.build_ffmpeg_args(
            "hw:1,0",
            Path("/ws"),
            run_id="123",
            mock_source=True,
            ffmpeg_binary="/usr/local/bin/ffmpeg",
        )
        assert args[0] == "/usr/local/bin/ffmpeg"


# ===================================================================
# probe_alsa_channel_option
# ===================================================================


@pytest.mark.unit
class TestProbeAlsaChannelOption:
    """Tests for probe_alsa_channel_option — the option name by FFmpeg version."""

    _RUN = "silvasonic.recorder.ffmpeg_pipeline.subprocess.run"

    @pytest.mark.parametrize(
        "help_text",
        [_ALSA_HELP_FFMPEG_5, _ALSA_HELP_FFMPEG_7],
        ids=["ffmpeg-5.1.9", "ffmpeg-7.1.6"],
    )
    def test_ffmpeg_5_and_7_offer_channels(self, help_text: str) -> None:
        """FFmpeg 5.1 and 7.1 take ``-channels``.

        7.1 accepts ``-ch_layout`` on the command line too, but its ALSA
        demuxer does not list it and the capture then fails to open.
        """
        with patch(self._RUN, return_value=_probe_result(help_text)) as run:
            assert probe_alsa_channel_option("/opt/ffmpeg") == "-channels"

        assert run.call_args.args[0] == ["/opt/ffmpeg", "-hide_banner", "-h", "demuxer=alsa"]

    def test_ffmpeg_9_offers_ch_layout(self) -> None:
        """FFmpeg 9 takes ``-ch_layout``."""
        with patch(self._RUN, return_value=_probe_result(_ALSA_HELP_FFMPEG_9)):
            assert probe_alsa_channel_option() == "-ch_layout"

    def test_both_offered_prefers_ch_layout(self) -> None:
        """Where both exist, ``-channels`` is the deprecated one."""
        both = _ALSA_HELP_FFMPEG_5 + "  -ch_layout         <channel_layout> .D.........\n"
        with patch(self._RUN, return_value=_probe_result(both)):
            assert probe_alsa_channel_option() == "-ch_layout"

    @pytest.mark.parametrize(
        "error",
        [
            FileNotFoundError("ffmpeg"),
            subprocess.TimeoutExpired(cmd="ffmpeg", timeout=5),
        ],
    )
    def test_probe_failure_falls_back_to_channels(self, error: Exception) -> None:
        """A probe that cannot run leaves the shipped option in place."""
        with patch(self._RUN, side_effect=error):
            assert probe_alsa_channel_option() == "-channels"

    def test_unreadable_help_falls_back_to_channels(self) -> None:
        """Help without either option leaves the shipped option in place."""
        with patch(self._RUN, return_value=_probe_result("Unknown format 'alsa'.\n", 1)):
            assert probe_alsa_channel_option() == "-channels"


@pytest.fixture(autouse=True)
def _clock_synced() -> Iterator[None]:
    """Name segments as if the clock were synchronised, whatever the host's state."""
    with patch("silvasonic.recorder.ffmpeg_pipeline.clock_synchronized", return_value=True):
        yield


# ===================================================================
# TimestampRegistry
# ===================================================================


@pytest.mark.unit
class TestTimestampRegistry:
    """Tests for TimestampRegistry (Tuple Key & Eviction)."""

    def test_tuple_key_deterministic_time(self) -> None:
        """Registry guarantees exact same timestamp for (run_id, seq)."""
        registry = TimestampRegistry()
        key1 = ("1a2b3c4d", 0)

        start = datetime(2026, 3, 30, 10, 30, 0, 400_000, tzinfo=UTC)

        # First query fixes the time, rounded to the second
        ts1 = registry.get_stamp(key1, start).timestamp
        # Second query fetches the same time, whatever start it passes
        ts2 = registry.get_stamp(key1, start + timedelta(seconds=5)).timestamp
        assert ts1 == ts2 == "2026-03-30T10-30-00Z"

        # A different seq gets its own start
        ts3 = registry.get_stamp(
            ("1a2b3c4d", 1), start + timedelta(seconds=10, milliseconds=200)
        ).timestamp
        assert ts3 == "2026-03-30T10-30-11Z"

    def test_clock_marker_fixed_on_first_use(self) -> None:
        """Both streams get the clock state the first promoter saw (Issue 002)."""
        registry = TimestampRegistry()
        start = datetime(2026, 3, 30, 10, 30, tzinfo=UTC)

        assert registry.get_stamp(("r", 0), start, clock_synced=False).unsynced is True
        # NTP takes hold before the second stream's promoter reaches the segment
        assert registry.get_stamp(("r", 0), start, clock_synced=True).unsynced is True
        # An unknown state does not mark the segment
        assert registry.get_stamp(("r", 1), start, clock_synced=None).unsynced is False

    def test_evicts_old_entries(self) -> None:
        """Registry clears oldest elements when exceeding 128 elements."""
        registry = TimestampRegistry()
        start = datetime(2026, 3, 30, tzinfo=UTC)
        for i in range(130):
            registry.get_stamp(("run_x", i), start)

        # Size should be clamped to 128
        assert len(registry._stamps) == 128
        # Sequence 0 and 1 should be gone
        assert ("run_x", 0) not in registry._stamps
        assert ("run_x", 1) not in registry._stamps


# ===================================================================
# Segment start time
# ===================================================================


@pytest.mark.unit
class TestSegmentStartTime:
    """The filename timestamp is the segment's first sample, not its promotion."""

    def test_wav_duration_from_header(self, tmp_path: Path) -> None:
        """Duration comes from the frame count in the WAV header."""
        seg = tmp_path / "seg.wav"
        _write_wav(seg, 3.25)
        assert wav_duration_s(seg) == pytest.approx(3.25)

    def test_wav_duration_unreadable_header(self, tmp_path: Path) -> None:
        """A file that is not a WAV yields None."""
        seg = tmp_path / "seg.wav"
        seg.write_text("not a wav")
        assert wav_duration_s(seg) is None

    def test_start_is_mtime_minus_duration(self, tmp_path: Path) -> None:
        """A segment closed at 10:30:10 holding 10 s of audio started at 10:30:00."""
        seg = tmp_path / "seg.wav"
        _write_wav(seg, 10.0)
        _set_mtime(seg, datetime(2026, 3, 30, 10, 30, 10, tzinfo=UTC))

        assert segment_start_time(seg, 10) == datetime(2026, 3, 30, 10, 30, 0, tzinfo=UTC)

    def test_short_final_segment_uses_real_duration(self, tmp_path: Path) -> None:
        """The last segment of a run is shorter than nominal; its header says how much."""
        seg = tmp_path / "seg.wav"
        _write_wav(seg, 4.0)
        _set_mtime(seg, datetime(2026, 3, 30, 10, 30, 10, tzinfo=UTC))

        assert segment_start_time(seg, 10) == datetime(2026, 3, 30, 10, 30, 6, tzinfo=UTC)

    def test_falls_back_to_nominal_duration(self, tmp_path: Path) -> None:
        """Without a readable header the configured duration is used."""
        seg = tmp_path / "seg.wav"
        seg.write_text("not a wav")
        _set_mtime(seg, datetime(2026, 3, 30, 10, 30, 10, tzinfo=UTC))

        assert segment_start_time(seg, 10) == datetime(2026, 3, 30, 10, 30, 0, tzinfo=UTC)

    def test_promoted_name_carries_segment_start(self, tmp_path: Path) -> None:
        """Promotion long after the segment closed still names it by its start."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        seg = buffer_dir / "1a2b3c4d_00000000.wav"
        _write_wav(seg, 10.0)
        _set_mtime(seg, datetime(2026, 3, 30, 10, 30, 10, tzinfo=UTC))
        (buffer_dir / "1a2b3c4d_00000001.wav").write_bytes(b"")

        SegmentPromoter(buffer_dir, data_dir, segment_duration_s=10)._poll_and_promote()

        assert (data_dir / "2026-03-30T10-30-00Z_10s_1a2b3c4d_00000000.wav").exists()


# ===================================================================
# SegmentPromoter
# ===================================================================


@pytest.mark.unit
class TestSegmentPromoter:
    """Tests for SegmentPromoter — filesystem poll + atomic promotion."""

    def test_promotes_completed_segment_with_registry(self, tmp_path: Path) -> None:
        """Older file is promoted and renamed securely via registry."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        # Fake raw outputs generated by FFmpeg using the new run_id_%08d schema
        seg1 = buffer_dir / "1a2b3c4d_00000000.wav"
        seg2 = buffer_dir / "1a2b3c4d_00000001.wav"
        seg1.write_text("complete segment")
        seg2.write_text("active segment")

        mock_registry = MagicMock()
        mock_registry.get_stamp.return_value = SegmentStamp("2026-03-30T10-30-00Z", False)

        promoter = SegmentPromoter(
            buffer_dir, data_dir, stream_name="raw", segment_duration_s=10, registry=mock_registry
        )
        promoter._poll_and_promote()

        assert not seg1.exists(), "Completed segment should be moved"
        assert seg2.exists(), "Active segment should remain"

        # Target must now combine stamp, stream details and origin IDs
        expected_target = data_dir / "2026-03-30T10-30-00Z_10s_1a2b3c4d_00000000.wav"
        assert expected_target.exists()
        assert promoter.segments_promoted == 1

        mock_registry.get_stamp.assert_called_once_with(("1a2b3c4d", 0), ANY, True)

    def test_skips_single_file(self, tmp_path: Path) -> None:
        """When only 1 file exists, nothing is promoted (still active)."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        active = buffer_dir / "seg1.wav"
        active.write_text("being written")

        promoter = SegmentPromoter(buffer_dir, data_dir)
        promoter._poll_and_promote()

        assert active.exists(), "Active segment must not be promoted"
        assert promoter.segments_promoted == 0

    def test_empty_buffer_is_safe(self, tmp_path: Path) -> None:
        """Empty buffer directory is a no-op."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        promoter = SegmentPromoter(buffer_dir, data_dir)
        promoter._poll_and_promote()

        assert promoter.segments_promoted == 0

    def test_incremental_promotion(self, tmp_path: Path) -> None:
        """New segments are promoted incrementally as they appear."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        # First round: 2 files → promote oldest
        seg1 = buffer_dir / "seg1.wav"
        seg2 = buffer_dir / "seg2.wav"
        seg1.write_text("data1")
        seg2.write_text("data2")

        promoter = SegmentPromoter(buffer_dir, data_dir)
        promoter._poll_and_promote()
        assert promoter.segments_promoted == 1
        assert (data_dir / "seg1.wav").exists()

        # Second round: seg3 appears → seg2 can be promoted
        seg3 = buffer_dir / "seg3.wav"
        seg3.write_text("data3")

        promoter._poll_and_promote()
        assert promoter.segments_promoted == 2
        assert (data_dir / "seg2.wav").exists()
        assert seg3.exists(), "Newest file (active) should remain"

    def test_promotes_multiple_at_once(self, tmp_path: Path) -> None:
        """When multiple completed segments accumulate, all are promoted."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        # 4 files: 3 complete + 1 active
        for i in range(4):
            (buffer_dir / f"seg{i:02d}.wav").write_text(f"data{i}")

        promoter = SegmentPromoter(buffer_dir, data_dir)
        promoter._poll_and_promote()

        assert promoter.segments_promoted == 3
        assert (buffer_dir / "seg03.wav").exists(), "Newest must remain"

    def test_final_pass_promotes_all(self, tmp_path: Path) -> None:
        """After FFmpeg exits, _promote_all() promotes all remaining files properly."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        seg1 = buffer_dir / "1a2b3c4d_00000000.wav"
        seg2 = buffer_dir / "1a2b3c4d_00000001.wav"
        seg1.write_text("data1")
        seg2.write_text("data2")

        mock_registry = MagicMock()
        mock_registry.get_stamp.side_effect = [
            SegmentStamp("2026-03-30T10-30-00Z", False),
            SegmentStamp("2026-03-30T10-30-10Z", False),
        ]

        promoter = SegmentPromoter(buffer_dir, data_dir, stream_name="raw", registry=mock_registry)
        promoter._promote_all()

        assert promoter.segments_promoted == 2
        assert not seg1.exists()
        assert not seg2.exists()
        assert (data_dir / "2026-03-30T10-30-00Z_10s_1a2b3c4d_00000000.wav").exists()
        assert (data_dir / "2026-03-30T10-30-10Z_10s_1a2b3c4d_00000001.wav").exists()

    def test_only_the_final_pass_defers_its_syncs(self, tmp_path: Path) -> None:
        """A normal pass's spent budget is no stop: only the final pass says defer (M1)."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        for n in range(3):
            (buffer_dir / f"1a2b3c4d_{n:08d}.wav").write_text("data")
        promoter = SegmentPromoter(buffer_dir, data_dir, run_id="1a2b3c4d")

        with patch.object(promoter._mover, "move", wraps=promoter._mover.move) as move:
            promoter._poll_and_promote()
            assert [c.kwargs["defer"] for c in move.call_args_list] == [False, False]
            move.reset_mock()
            promoter._promote_all()
            assert [c.kwargs["defer"] for c in move.call_args_list] == [True]

    def test_dual_stream_pairing(self, tmp_path: Path) -> None:
        """Raw and Processed promoters generate identically stamped files for same seq."""
        raw_buffer = tmp_path / ".buffer" / "raw"
        raw_data = tmp_path / "data" / "raw"
        processed_buffer = tmp_path / ".buffer" / "processed"
        processed_data = tmp_path / "data" / "processed"

        for d in (raw_buffer, raw_data, processed_buffer, processed_data):
            d.mkdir(parents=True)

        (raw_buffer / "1a2b3c4d_00000000.wav").write_text("raw1")
        (raw_buffer / "1a2b3c4d_00000001.wav").write_text("raw2")

        (processed_buffer / "1a2b3c4d_00000000.wav").write_text("proc1")
        (processed_buffer / "1a2b3c4d_00000001.wav").write_text("proc2")

        # The real registry shares state between threads
        registry = TimestampRegistry()

        # Both promoters share the same registry reference
        prom_raw = SegmentPromoter(raw_buffer, raw_data, stream_name="raw", registry=registry)
        prom_proc = SegmentPromoter(
            processed_buffer, processed_data, stream_name="processed", registry=registry
        )

        prom_raw._promote_all()
        prom_proc._promote_all()

        assert prom_raw.segments_promoted == 2
        assert prom_proc.segments_promoted == 2

        # We must find perfectly identical file names in both data directories
        raw_files = sorted(f.name for f in raw_data.iterdir())
        proc_files = sorted(f.name for f in processed_data.iterdir())

        assert raw_files == proc_files, "Dual-stream filenames must be 100% identical"
        assert len(raw_files) == 2
        assert "_1a2b3c4d_00000000.wav" in raw_files[0]

    def test_unsynced_clock_marks_both_streams(self, tmp_path: Path) -> None:
        """A segment named before NTP sync carries the marker in both streams."""
        dirs = {}
        for stream in ("raw", "processed"):
            buffer_dir = tmp_path / ".buffer" / stream
            data_dir = tmp_path / "data" / stream
            buffer_dir.mkdir(parents=True)
            data_dir.mkdir(parents=True)
            (buffer_dir / "1a2b3c4d_00000000.wav").write_text(stream)
            dirs[stream] = (buffer_dir, data_dir)

        registry = TimestampRegistry()
        # The raw promoter sees the clock unsynchronised; by the time the
        # processed promoter runs, NTP has taken hold.
        SegmentPromoter(
            *dirs["raw"], stream_name="raw", registry=registry, clock_state=lambda: False
        )._promote_all()
        SegmentPromoter(
            *dirs["processed"],
            stream_name="processed",
            registry=registry,
            clock_state=lambda: True,
        )._promote_all()

        raw_names = [f.name for f in dirs["raw"][1].iterdir()]
        proc_names = [f.name for f in dirs["processed"][1].iterdir()]
        assert raw_names == proc_names
        assert raw_names[0].endswith("_1a2b3c4d_00000000_unsynced.wav")

    def test_thread_lifecycle(self, tmp_path: Path) -> None:
        """Promoter thread starts, runs, and stops cleanly."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        promoter = SegmentPromoter(buffer_dir, data_dir, poll_interval=0.1)
        promoter.start()
        assert promoter.is_alive()

        promoter.stop()
        promoter.join(timeout=2)
        assert not promoter.is_alive()

    def test_promotes_invalid_filename_as_is(self, tmp_path: Path) -> None:
        """Files with unparseable names are promoted without renaming."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        # Invalid name: no underscore separator → ValueError in split/int()
        invalid = buffer_dir / "000_noseparator.wav"
        valid_active = buffer_dir / "1a2b3c4d_00000001.wav"
        invalid.write_text("orphan data")
        valid_active.write_text("active")

        promoter = SegmentPromoter(buffer_dir, data_dir, stream_name="raw")
        promoter._poll_and_promote()

        # Invalid file promoted as-is (no renaming)
        assert (data_dir / "000_noseparator.wav").exists()
        assert not invalid.exists()
        assert valid_active.exists(), "Active file must stay in buffer"
        assert promoter.segments_promoted == 1

    def test_promotion_calls_stats_record(self, tmp_path: Path) -> None:
        """SegmentPromoter calls stats.record_promotion on successful promote."""
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)

        seg1 = buffer_dir / "1a2b3c4d_00000000.wav"
        seg2 = buffer_dir / "1a2b3c4d_00000001.wav"
        seg1.write_text("complete segment data")
        seg2.write_text("active")

        mock_stats = MagicMock()
        mock_registry = MagicMock()
        mock_registry.get_stamp.return_value = SegmentStamp("2026-03-30T10-30-00Z", False)

        promoter = SegmentPromoter(
            buffer_dir,
            data_dir,
            stream_name="raw",
            registry=mock_registry,
            stats=mock_stats,
        )
        promoter._poll_and_promote()

        mock_stats.record_promotion.assert_called_once()
        call_args = mock_stats.record_promotion.call_args
        assert call_args[0][0] == "raw"  # stream name
        assert "1a2b3c4d_00000000.wav" in call_args[0][1]  # filename
        assert call_args[0][2] > 0  # file_size_bytes > 0


@pytest.mark.unit
class TestOnePromoterPerBuffer:
    """Never the segment FFmpeg still writes, never two promoters on one buffer (review H1)."""

    def _dirs(self, tmp_path: Path) -> tuple[Path, Path]:
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        return buffer_dir, data_dir

    def test_the_active_file_is_the_newest_of_the_running_run(self, tmp_path: Path) -> None:
        """An earlier run's file that sorts last by name is complete, not active."""
        buffer_dir, data_dir = self._dirs(tmp_path)
        left_over = buffer_dir / "ffffffff_00000007.wav"  # earlier run, sorts last
        closed = buffer_dir / "1a2b3c4d_00000000.wav"
        writing = buffer_dir / "1a2b3c4d_00000001.wav"
        for path in (left_over, closed, writing):
            path.write_text("audio")

        promoter = SegmentPromoter(buffer_dir, data_dir, run_id="1a2b3c4d")

        assert promoter.complete_segments() == [left_over, closed]
        promoter._poll_and_promote()
        assert writing.exists()
        assert not left_over.exists() and not closed.exists()

    def test_the_final_pass_takes_only_its_own_run(self, tmp_path: Path) -> None:
        """A promoter stopping late never takes the file of the FFmpeg after it."""
        buffer_dir, data_dir = self._dirs(tmp_path)
        own = buffer_dir / "1a2b3c4d_00000003.wav"
        successor = buffer_dir / "0000beef_00000000.wav"
        own.write_text("audio")
        successor.write_text("being written")

        SegmentPromoter(buffer_dir, data_dir, run_id="1a2b3c4d")._promote_all()

        assert not own.exists()
        assert successor.exists()

    def test_a_successor_waits_for_the_buffer_lock(self, tmp_path: Path) -> None:
        """A promoter started while another holds its buffer touches nothing until it ends."""
        import time

        buffer_dir, data_dir = self._dirs(tmp_path)
        earlier = buffer_dir / "ffffffff_00000009.wav"
        earlier.write_text("audio")
        (buffer_dir / "1a2b3c4d_00000000.wav").write_text("audio")
        (buffer_dir / "1a2b3c4d_00000001.wav").write_text("being written")
        lock = threading.Lock()
        lock.acquire()  # the predecessor's run()

        successor = SegmentPromoter(
            buffer_dir, data_dir, run_id="1a2b3c4d", poll_interval=0.05, buffer_lock=lock
        )
        successor.start()
        try:
            time.sleep(0.3)
            assert earlier.exists(), "promoted while the predecessor still ran"
            lock.release()
            deadline = time.monotonic() + 5
            while earlier.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not earlier.exists()
        finally:
            successor.stop()
            successor.join(timeout=5)
        assert not lock.locked(), "the successor kept the buffer after its run"

    def test_two_promoters_of_one_buffer_never_run_together(self, tmp_path: Path) -> None:
        """However many outlive their join, one promoter at a time holds a buffer (N-M3)."""
        import time

        buffer_dir, data_dir = self._dirs(tmp_path)
        lock = threading.Lock()
        holders: list[tuple[SegmentPromoter, int]] = []
        inside = 0
        guard = threading.Lock()

        class Counting(SegmentPromoter):
            def _enter(self) -> None:
                nonlocal inside
                with guard:
                    inside += 1
                    holders.append((self, inside))
                time.sleep(0.03)
                with guard:
                    inside -= 1

            def _poll_and_promote(self) -> None:
                self._enter()

            def _promote_all(self) -> None:
                self._enter()

        promoters = [
            Counting(buffer_dir, data_dir, run_id=f"{i:08x}", poll_interval=0.02, buffer_lock=lock)
            for i in range(3)
        ]
        for promoter in promoters:
            promoter.start()
        time.sleep(0.2)
        first = holders[0][0]
        first.stop()  # its successors take the buffer one at a time
        first.join(timeout=5)
        time.sleep(0.2)
        for promoter in promoters:
            promoter.stop()
            promoter.join(timeout=5)

        assert max(count for _, count in holders) == 1, "two promoters ran together"
        assert len({promoter for promoter, _ in holders}) >= 2, "no successor took the buffer"
        assert not lock.locked()

    def test_a_waiter_stopped_before_its_turn_promotes_nothing(self, tmp_path: Path) -> None:
        """A promoter that never got the buffer leaves its files to the next one."""
        buffer_dir, data_dir = self._dirs(tmp_path)
        closed = buffer_dir / "1a2b3c4d_00000000.wav"
        closed.write_text("audio")
        lock = threading.Lock()
        lock.acquire()

        waiter = SegmentPromoter(
            buffer_dir, data_dir, run_id="1a2b3c4d", poll_interval=0.05, buffer_lock=lock
        )
        waiter.start()
        waiter.stop()
        waiter.join(timeout=5)

        assert not waiter.is_alive()
        assert closed.exists()
        lock.release()

    def test_a_pass_waits_once_for_all_its_files(self, tmp_path: Path) -> None:
        """Three closed files on a slow disk: the pass waits one timeout, not three."""
        import time

        from silvasonic.recorder.durable import DurableMover

        buffer_dir, data_dir = self._dirs(tmp_path)
        for seq in range(4):
            (buffer_dir / f"1a2b3c4d_{seq:08d}.wav").write_text("audio")
        synced: list[Path] = []

        def slow(path: Path, *, directory: bool) -> None:
            time.sleep(0.18)  # each sync below the timeout
            synced.append(path)

        mover = DurableMover("raw", timeout_s=0.2, fsync=slow)
        promoter = SegmentPromoter(buffer_dir, data_dir, run_id="1a2b3c4d", mover=mover)

        started = time.monotonic()
        promoter._poll_and_promote()
        took = time.monotonic() - started

        assert took < 0.2 + 0.15  # six syncs would take 1.1 s
        assert promoter.segments_promoted == 3
        assert mover.wait_idle(5)
        assert len([p for p in synced if p.suffix == ".wav"]) == 3


@pytest.mark.unit
class TestWriteStallBuffer:
    """Each output queues seconds of audio while its writes hang (overrun finding)."""

    def test_both_outputs_carry_the_queue_and_ffmpeg_tags_levels(self, tmp_path: Path) -> None:
        cmd = FFmpegConfig().build_ffmpeg_args("hw:1,0", tmp_path, "1a2b3c4d")

        assert cmd[cmd.index("-loglevel") + 1] == "repeat+level+warning"
        queues = [i for i, arg in enumerate(cmd) if arg == "-thread_queue_size"]
        assert len(queues) == 2
        assert all(cmd[i + 1] == str(MUX_QUEUE_PACKETS) for i in queues)
        # Output options, not the input's: each sits after `-i` and before its file.
        outputs = [i for i, arg in enumerate(cmd) if arg.endswith("_%08d.wav")]
        assert cmd.index("-i") < queues[0] < outputs[0] < queues[1] < outputs[1]

    def test_one_output_carries_one_queue(self, tmp_path: Path) -> None:
        cmd = FFmpegConfig(processed_enabled=False).build_ffmpeg_args("hw:1,0", tmp_path, "r")
        assert cmd.count("-thread_queue_size") == 1

    def test_the_queue_holds_its_seconds(self) -> None:
        assert pytest.approx(WRITE_STALL_BUFFER_S) == MUX_QUEUE_PACKETS * PACKET_S

    @pytest.mark.parametrize(
        ("rate", "samples"), [(384000, 3840), (256000, 2560), (48000, 480), (44100, 441)]
    )
    def test_packets_are_ten_ms_unpadded(self, rate: int, samples: int) -> None:
        """``p=0``: the last packet stays short, no zero is ever added."""
        assert FFmpegConfig(sample_rate_hz=rate).packet_filter == f"asetnsamples=n={samples}:p=0"


@pytest.mark.unit
class TestAlsaCaptureParams:
    """The period and buffer a device got, read where the kernel shows them."""

    _HW_PARAMS = (
        "access: RW_INTERLEAVED\nformat: S16_LE\nsubformat: STD\nchannels: 1\n"
        "rate: 384000 (384000/1)\nperiod_size: 384\nbuffer_size: 131072\n"
    )

    def _proc(self, tmp_path: Path, text: str, card: int = 2, device: int = 0) -> Path:
        sub = tmp_path / f"card{card}" / f"pcm{device}c" / "sub0"
        sub.mkdir(parents=True)
        (sub / "hw_params").write_text(text)
        return tmp_path

    @pytest.mark.parametrize("device", ["hw:2,0", "hw:2", "plughw:2,0"])
    def test_an_open_device(self, tmp_path: Path, device: str) -> None:
        proc = self._proc(tmp_path, self._HW_PARAMS)
        assert alsa_capture_params(device, proc) == {
            "rate": 384000,
            "period_size": 384,
            "buffer_size": 131072,
        }

    @pytest.mark.parametrize(
        ("device", "text"),
        [("hw:2,0", "closed\n"), ("hw:3,0", "rate: 1"), ("default", "rate: 1"), ("hw:2,0", "")],
    )
    def test_unknown_is_none(self, tmp_path: Path, device: str, text: str) -> None:
        assert alsa_capture_params(device, self._proc(tmp_path, text)) is None

    def test_the_report_names_the_stall_the_queues_hold(self, tmp_path: Path) -> None:
        pipeline = FFmpegPipeline(FFmpegConfig(), tmp_path, device="hw:2,0")
        with (
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params",
                return_value={"rate": 384000, "period_size": 384, "buffer_size": 131072},
            ),
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            pipeline._report_alsa_buffer()

        log.info.assert_called_once()
        assert log.info.call_args.kwargs["alsa_buffer_s"] == 0.341
        assert log.info.call_args.kwargs["write_stall_s"] == 20.34

    def test_a_short_period_is_no_warning(self, tmp_path: Path) -> None:
        """125 µs periods are normal for high-speed USB; the packets are regrouped."""
        pipeline = FFmpegPipeline(FFmpegConfig(), tmp_path, device="hw:2,0")
        with (
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params",
                return_value={"rate": 384000, "period_size": 48, "buffer_size": 131072},
            ),
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            pipeline._report_alsa_buffer()

        log.warning.assert_not_called()
        assert log.info.call_args.kwargs["period_s"] == 0.000125

    def test_a_device_that_opens_late_is_read_again(self, tmp_path: Path) -> None:
        """Review L5: a single read 2 s after the start missed a slow open."""
        pipeline = FFmpegPipeline(FFmpegConfig(), tmp_path, device="hw:2,0")
        with (
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params",
                side_effect=[None, {"rate": 48000, "period_size": 480, "buffer_size": 16384}],
            ),
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            pipeline._watch_alsa_buffer(threading.Event(), waits=(0.0, 0.0, 0.0))

        assert [c.args[0] for c in log.info.call_args_list] == ["pipeline.alsa_buffer"]

    def test_unknown_only_after_the_last_read(self, tmp_path: Path) -> None:
        pipeline = FFmpegPipeline(FFmpegConfig(), tmp_path, device="hw:2,0")
        with (
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params", return_value=None
            ) as read,
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            pipeline._watch_alsa_buffer(threading.Event(), waits=(0.0, 0.0, 0.0))

        assert read.call_count == 3
        log.info.assert_called_once_with("pipeline.alsa_buffer_unknown", device="hw:2,0", reads=3)

    def test_a_stop_ends_the_reads_without_a_report(self, tmp_path: Path) -> None:
        pipeline = FFmpegPipeline(FFmpegConfig(), tmp_path, device="hw:2,0")
        stop = threading.Event()
        stop.set()
        with (
            patch("silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params") as read,
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            pipeline._watch_alsa_buffer(stop, waits=(5.0, 5.0))

        read.assert_not_called()
        log.info.assert_not_called()

    def test_another_device_is_read_once(self, tmp_path: Path) -> None:
        """``default`` has no hw_params to wait for (review N2)."""
        pipeline = FFmpegPipeline(FFmpegConfig(), tmp_path, device="default")
        with (
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params", return_value=None
            ) as read,
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            pipeline._watch_alsa_buffer(threading.Event(), waits=(0.0, 0.0, 0.0))

        assert read.call_count == 1
        log.info.assert_called_once_with("pipeline.alsa_buffer_unknown", device="default", reads=1)

    def test_not_utf8_hw_params_is_unknown(self, tmp_path: Path) -> None:
        sub = tmp_path / "card2" / "pcm0c" / "sub0"
        sub.mkdir(parents=True)
        (sub / "hw_params").write_bytes(b"\xff\xfe rate: 1")
        assert alsa_capture_params("hw:2,0", tmp_path) is None


def _watchers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "alsa-buffer-report"]


@pytest.mark.unit
class TestAlsaReportWiring:
    """start() runs the watcher for a device, stop() ends it (review L7)."""

    def _start(self, tmp_path: Path, *, mock_source: bool) -> FFmpegPipeline:
        ws = tmp_path / "ws"
        ws.mkdir()
        proc = MagicMock()
        proc.pid = 1
        proc.poll.return_value = None
        proc.stderr = iter([])
        pipeline = FFmpegPipeline(FFmpegConfig(), ws, device="hw:2,0", mock_source=mock_source)
        with (
            patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=proc),
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.probe_alsa_channel_option",
                return_value="-channels",
            ),
            patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter"),
        ):
            pipeline.start()
        proc.poll.return_value = 0
        proc.returncode = 0
        return pipeline

    def test_a_stop_ends_the_watcher_before_its_first_read(self, tmp_path: Path) -> None:
        before = set(_watchers())
        with (
            patch("silvasonic.recorder.ffmpeg_pipeline._ALSA_REPORT_WAITS_S", (0.5, 0.5, 0.5)),
            patch("silvasonic.recorder.ffmpeg_pipeline.alsa_capture_params") as read,
        ):
            pipeline = self._start(tmp_path, mock_source=False)
            started = [t for t in _watchers() if t not in before]
            pipeline.stop()
            for thread in started:
                thread.join(5)

        assert len(started) == 1
        assert not started[0].is_alive()
        read.assert_not_called()

    def test_the_mock_source_starts_no_watcher(self, tmp_path: Path) -> None:
        before = set(_watchers())
        pipeline = self._start(tmp_path, mock_source=True)
        started = [t for t in _watchers() if t not in before]
        pipeline.stop()
        assert started == []


@pytest.mark.unit
class TestShortSegments:
    """A segment lacking audio is reported by the Recorder itself (overrun finding)."""

    def _dirs(self, tmp_path: Path) -> tuple[Path, Path]:
        buffer_dir = tmp_path / ".buffer" / "raw"
        data_dir = tmp_path / "data" / "raw"
        buffer_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        return buffer_dir, data_dir

    def _promote(
        self,
        tmp_path: Path,
        durations: list[float],
        *,
        final: bool = False,
        run_id: str = "1a2b3c4d",
    ) -> tuple[MagicMock, MagicMock]:
        buffer_dir, data_dir = self._dirs(tmp_path)
        for seq, duration in enumerate(durations):
            _write_wav(buffer_dir / f"{run_id}_{seq:08d}.wav", duration)
        _write_wav(buffer_dir / f"{run_id}_{len(durations):08d}.wav", 1.0)  # being written
        stats = MagicMock()
        promoter = SegmentPromoter(
            buffer_dir, data_dir, segment_duration_s=10, stats=stats, run_id="1a2b3c4d"
        )
        with patch("silvasonic.recorder.ffmpeg_pipeline.log") as log:
            if final:
                promoter._promote_all()
            else:
                promoter._poll_and_promote()
        return log, stats

    def test_a_short_segment_is_a_warning_and_counted(self, tmp_path: Path) -> None:
        log, stats = self._promote(tmp_path, [10.0, 9.608, 10.002])

        (short,) = [c for c in log.warning.call_args_list if c.args[0] == "segment.short"]
        assert short.kwargs["missing_s"] == 0.392
        assert short.kwargs["actual_s"] == 9.608
        assert short.kwargs["segment"].endswith("_10s_1a2b3c4d_00000001.wav")
        stats.record_short.assert_called_once()
        assert stats.record_short.call_args.args[0] == "raw"

    def test_the_last_segment_of_a_stop_is_not_short(self, tmp_path: Path) -> None:
        log, stats = self._promote(tmp_path, [10.0], final=True)  # then 1.0 s at the stop
        assert not [c for c in log.warning.call_args_list if c.args[0] == "segment.short"]
        stats.record_short.assert_not_called()

    def test_an_earlier_runs_file_is_not_checked(self, tmp_path: Path) -> None:
        _log, stats = self._promote(tmp_path, [3.0], run_id="ffffffff")
        stats.record_short.assert_not_called()

    def test_a_segment_around_a_clock_jump_is_spared(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = self._dirs(tmp_path)
        for seq, duration in enumerate([10.0, 7.0, 6.0, 5.0]):
            _write_wav(buffer_dir / f"1a2b3c4d_{seq:08d}.wav", duration)
        stats = MagicMock()
        promoter = SegmentPromoter(
            buffer_dir, data_dir, segment_duration_s=10, stats=stats, run_id="1a2b3c4d"
        )
        wall = iter([1000.0, 1100.0, 1100.0, 1100.0])  # the clock steps by 100 s
        with (
            patch("silvasonic.recorder.ffmpeg_pipeline.time.time", side_effect=lambda: next(wall)),
            patch("silvasonic.recorder.ffmpeg_pipeline.time.monotonic", return_value=0.0),
            patch("silvasonic.recorder.ffmpeg_pipeline.log") as log,
        ):
            promoter._promote_all()

        spared = [
            c for c in log.info.call_args_list if c.args[0] == "segment.short_after_clock_jump"
        ]
        assert len(spared) == 2  # the jump's segment and the next
        # The last file is the stop's; nothing else is reported as short.
        stats.record_short.assert_not_called()

    @pytest.mark.parametrize(("step_s", "spared"), [(0.3, True), (0.04, False)])
    def test_a_clock_step_below_the_old_threshold_is_spared(
        self, tmp_path: Path, step_s: float, spared: bool
    ) -> None:
        """Review M2: a 0.3 s step once raised a false loss; 0.04 s cannot reach 0.1 s."""
        buffer_dir, data_dir = self._dirs(tmp_path)
        for seq, duration in enumerate([10.0, 9.7, 10.0]):
            _write_wav(buffer_dir / f"1a2b3c4d_{seq:08d}.wav", duration)
        stats = MagicMock()
        promoter = SegmentPromoter(
            buffer_dir, data_dir, segment_duration_s=10, stats=stats, run_id="1a2b3c4d"
        )
        wall = iter([1000.0, 1000.0 + step_s, 1000.0 + step_s])
        with (
            patch("silvasonic.recorder.ffmpeg_pipeline.time.time", side_effect=lambda: next(wall)),
            patch("silvasonic.recorder.ffmpeg_pipeline.time.monotonic", return_value=0.0),
            patch("silvasonic.recorder.ffmpeg_pipeline.log"),
        ):
            promoter._promote_all()

        assert stats.record_short.called is not spared


# ===================================================================
# FFmpegPipeline
# ===================================================================


@pytest.mark.unit
class TestFFmpegPipeline:
    """Tests for FFmpegPipeline — subprocess lifecycle management."""

    def _make_workspace(self, tmp_path: Path) -> Path:
        """Create a minimal workspace structure."""
        for subdir in ("data/raw", "data/processed", ".buffer/raw", ".buffer/processed"):
            (tmp_path / subdir).mkdir(parents=True, exist_ok=True)
        return tmp_path

    def test_initial_state(self, tmp_path: Path) -> None:
        """Pipeline is inactive before start()."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig()
        pipeline = FFmpegPipeline(config, ws)

        assert not pipeline.is_active
        assert pipeline.segments_promoted == 0
        assert pipeline.ffmpeg_pid is None
        assert pipeline.stderr_errors == []

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_start_creates_subprocess(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """start() launches an FFmpeg subprocess."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(segment_duration_s=5)

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.poll.return_value = None  # Process running
        mock_proc.stderr = iter([])  # Empty stderr

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        assert pipeline.is_active
        assert pipeline.ffmpeg_pid == 12345

        # Clean up
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        pipeline.stop()

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_stop_sends_sigint(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """stop() sends SIGINT for clean FFmpeg shutdown."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig()

        mock_proc = MagicMock()
        mock_proc.pid = 99
        mock_proc.poll.side_effect = [None, 0]  # Running, then exited
        mock_proc.returncode = 0
        mock_proc.stderr = iter([])

        import signal

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()
            pipeline.stop()

        mock_proc.send_signal.assert_called_once_with(signal.SIGINT)

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_segments_promoted_property(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """segments_promoted aggregates both streams."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=True, processed_enabled=True)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter([])

        # Configure mock promoters with segments_promoted property
        raw_promoter = MagicMock()
        raw_promoter.segments_promoted = 5
        processed_promoter = MagicMock()
        processed_promoter.segments_promoted = 3
        mock_promoter.side_effect = [raw_promoter, processed_promoter]

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        assert pipeline.segments_promoted == 8

        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        pipeline.stop()

    def test_stderr_monitoring(self, tmp_path: Path) -> None:
        """Stderr lines with error/warning are captured."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)

        stderr_lines = [
            b"[alsa @ 0x1] [warning] ALSA buffer xrun.\n",
            b"[info] normal line\n",
            b"[error] something went wrong\n",
        ]

        mock_proc = MagicMock()
        mock_proc.pid = 42
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter(stderr_lines)
        mock_proc.returncode = 0

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        # Wait for stderr thread to finish processing mock data
        if pipeline._stderr_thread is not None:
            pipeline._stderr_thread.join(timeout=2)

        errors = pipeline.stderr_errors
        assert len(errors) == 2
        assert any("xrun" in e for e in errors)
        assert any("something went wrong" in e for e in errors)

        mock_proc.poll.return_value = 0
        pipeline.stop()

    def test_overruns_are_counted_at_the_default_level(self, tmp_path: Path) -> None:
        """Each overrun or xrun line counts in the summary, without debug logs."""
        from silvasonic.recorder.recording_stats import RecordingStats

        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)
        mock_proc = MagicMock()
        mock_proc.pid = 42
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter(
            [
                b"[alsa @ 0x1] [warning] ALSA buffer xrun.\n",
                b"[alsa @ 0x1] [warning] Overrun detected\n",
                b"[warning] something else\n",
            ]
        )
        mock_proc.returncode = 0
        stats = RecordingStats(startup_duration_s=0.0, summary_interval_s=9999.0)

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True, stats=stats)
            pipeline.start()
        if pipeline._stderr_thread is not None:
            pipeline._stderr_thread.join(timeout=2)

        with patch("silvasonic.recorder.recording_stats.log") as mock_log:
            stats.emit_final_summary()
        (final,) = [c for c in mock_log.info.call_args_list if "total_overruns" in c.kwargs]
        assert final.kwargs["total_overruns"] == 2

        mock_proc.poll.return_value = 0
        pipeline.stop()

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_raw_disabled_no_raw_promoter(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """When raw_enabled=False, no raw promoter is created."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=True)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter([])

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        # Only processed promoter should be created (1 item in _promoters)
        assert len(pipeline._promoters) == 1
        mock_promoter.assert_called_once()
        assert mock_promoter.call_args.kwargs["stream_name"] == "processed"

        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        pipeline.stop()

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_processed_disabled_no_processed_promoter(
        self, mock_promoter: MagicMock, tmp_path: Path
    ) -> None:
        """When processed_enabled=False, no processed promoter is created."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=True, processed_enabled=False)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter([])

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        # Only raw promoter should be created (1 item in _promoters)
        assert len(pipeline._promoters) == 1
        mock_promoter.assert_called_once()
        assert mock_promoter.call_args.kwargs["stream_name"] == "raw"

        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        pipeline.stop()

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_returncode_while_running(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """Returncode returns poll() result while process is running."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None  # Running
        mock_proc.stderr = iter([])

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        # While running, returncode delegates to poll()
        assert pipeline.returncode is None

        # After exit, poll() returns the exit code
        mock_proc.poll.return_value = -9
        assert pipeline.returncode == -9

        mock_proc.returncode = -9
        pipeline.stop()

    def test_returncode_after_stop(self, tmp_path: Path) -> None:
        """Returncode returns _last_returncode after stop() clears _proc."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None  # Running
        mock_proc.stderr = iter([])
        mock_proc.returncode = 42  # Set after wait() in real life

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

        # poll() returns None → stop() enters the cleanup block → sets _last_returncode
        pipeline.stop()

        # After stop, _proc is None, but _last_returncode persists
        assert pipeline._proc is None
        assert pipeline.returncode == 42

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_alsa_start_probes_channel_option_once(
        self, mock_promoter: MagicMock, tmp_path: Path
    ) -> None:
        """An ALSA start uses the probed option; a restart does not probe again."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(sample_rate_hz=384000, channels=1)

        def _proc() -> MagicMock:
            proc = MagicMock()
            proc.pid = 7
            proc.poll.return_value = 0
            proc.returncode = 0
            proc.stderr = iter([])
            return proc

        with (
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.probe_alsa_channel_option",
                return_value="-ch_layout",
            ) as probe,
            patch(
                "silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen",
                side_effect=lambda *_a, **_kw: _proc(),
            ) as popen,
        ):
            pipeline = FFmpegPipeline(config, ws, device="hw:2,0", ffmpeg_binary="/opt/ffmpeg")
            pipeline.start()
            pipeline.stop()
            pipeline.start()
            pipeline.stop()

        probe.assert_called_once_with("/opt/ffmpeg")
        assert popen.call_count == 2
        for call in popen.call_args_list:
            cmd = call.args[0]
            assert cmd[cmd.index("-ch_layout") + 1] == "1C"
            assert "-channels" not in cmd

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_mock_source_start_does_not_probe(
        self, mock_promoter: MagicMock, tmp_path: Path
    ) -> None:
        """The mock source has no ALSA input, so nothing is probed."""
        ws = self._make_workspace(tmp_path)
        mock_proc = MagicMock()
        mock_proc.pid = 7
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.stderr = iter([])

        with (
            patch("silvasonic.recorder.ffmpeg_pipeline.probe_alsa_channel_option") as probe,
            patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc),
        ):
            pipeline = FFmpegPipeline(FFmpegConfig(), ws, mock_source=True)
            pipeline.start()
            pipeline.stop()

        probe.assert_not_called()

    def test_returncode_initial_none(self, tmp_path: Path) -> None:
        """Returncode is None before any process has started."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig()
        pipeline = FFmpegPipeline(config, ws)
        assert pipeline.returncode is None

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_reentrant_start_clears_stderr(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """start() clears previous stderr_errors for re-entrant lifecycle."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter([b"[error] first run problem\n"])
        mock_proc.returncode = 0

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()

            # Wait for stderr thread to process
            if pipeline._stderr_thread is not None:
                pipeline._stderr_thread.join(timeout=2)

            assert len(pipeline.stderr_errors) >= 1

            # Stop and restart
            mock_proc.poll.return_value = 0
            pipeline.stop()

            mock_proc2 = MagicMock()
            mock_proc2.pid = 2
            mock_proc2.poll.return_value = None
            mock_proc2.stderr = iter([])  # Clean run

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc2):
            pipeline.start()

        # After re-start, old errors should be cleared
        assert pipeline.stderr_errors == []

        mock_proc2.poll.return_value = 0
        mock_proc2.returncode = 0
        pipeline.stop()

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_stop_sigterm_fallback(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """stop() escalates to SIGTERM when SIGINT wait times out."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None  # Process running
        mock_proc.stderr = iter([])
        # SIGINT → wait() times out, then SIGTERM → wait() succeeds
        mock_proc.wait.side_effect = [
            subprocess.TimeoutExpired("ffmpeg", 5),  # After SIGINT
            None,  # After SIGTERM
        ]
        mock_proc.returncode = -15

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()
            pipeline.stop()

        mock_proc.send_signal.assert_called_once_with(signal.SIGINT)
        mock_proc.terminate.assert_called_once()

    @patch("silvasonic.recorder.ffmpeg_pipeline.SegmentPromoter")
    def test_stop_sigkill_fallback(self, mock_promoter: MagicMock, tmp_path: Path) -> None:
        """stop() escalates to SIGKILL when both SIGINT and SIGTERM time out."""
        ws = self._make_workspace(tmp_path)
        config = FFmpegConfig(raw_enabled=False, processed_enabled=False)

        mock_proc = MagicMock()
        mock_proc.pid = 1
        mock_proc.poll.return_value = None
        mock_proc.stderr = iter([])
        # SIGINT times out, SIGTERM times out, SIGKILL succeeds
        mock_proc.wait.side_effect = [
            subprocess.TimeoutExpired("ffmpeg", 5),  # After SIGINT
            subprocess.TimeoutExpired("ffmpeg", 3),  # After SIGTERM
            None,  # After SIGKILL
        ]
        mock_proc.returncode = -9

        with patch("silvasonic.recorder.ffmpeg_pipeline.subprocess.Popen", return_value=mock_proc):
            pipeline = FFmpegPipeline(config, ws, mock_source=True)
            pipeline.start()
            pipeline.stop()

        mock_proc.send_signal.assert_called_once_with(signal.SIGINT)
        mock_proc.terminate.assert_called_once()
        mock_proc.kill.assert_called_once()
