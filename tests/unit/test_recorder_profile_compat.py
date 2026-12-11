"""Cross-cutting compatibility checks between shipped profiles and the FFmpeg Recorder.

While the Python/FFmpeg Recorder still serves the station (before ``rc2``),
every shipped YAML profile under ``config/profiles/`` must feed the FFmpeg
Recorder an ALSA capture channel count matching ``effective_capture_channels``
and keep ``main``'s 10 s segment duration unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from silvasonic.core.schemas.microphones import MicrophoneProfile
from silvasonic.core.schemas.recorder import RecorderRuntimeConfig
from silvasonic.recorder.ffmpeg_pipeline import FFmpegConfig

_PROFILES_DIR = Path(__file__).resolve().parents[2] / "config" / "profiles"


def _profile_paths() -> list[Path]:
    return sorted(_PROFILES_DIR.glob("*.yml"))


@pytest.mark.unit
class TestShippedProfilesFFmpegCompat:
    """Every shipped microphone profile stays compatible with the live FFmpeg Recorder."""

    @pytest.mark.parametrize(
        "profile_path",
        _profile_paths(),
        ids=lambda p: p.stem,
    )
    def test_ffmpeg_alsa_channels_match_effective_capture_channels(
        self, profile_path: Path
    ) -> None:
        """FFmpegConfig must open ALSA with ``effective_capture_channels`` for every profile."""
        raw = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        profile = MicrophoneProfile(**raw)
        runtime = RecorderRuntimeConfig(
            audio=profile.audio,
            processing=profile.processing,
            stream=profile.stream,
        )
        ffmpeg_cfg = FFmpegConfig.from_injected_config(runtime)

        assert ffmpeg_cfg.channels == profile.audio.effective_capture_channels, (
            f"{profile_path.name}: FFmpegConfig opens ALSA with {ffmpeg_cfg.channels} ch, "
            f"but hardware capture requires {profile.audio.effective_capture_channels} ch"
        )
        assert ffmpeg_cfg.alsa_channel_args("-channels") == [
            "-channels",
            str(profile.audio.effective_capture_channels),
        ]

    @pytest.mark.parametrize(
        "profile_path",
        _profile_paths(),
        ids=lambda p: p.stem,
    )
    def test_shipped_profiles_keep_10s_segment_duration_for_ffmpeg_recorder(
        self, profile_path: Path
    ) -> None:
        """Shipped profiles keep 10 s segments until ``rc2`` switches the Recorder."""
        raw = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        profile = MicrophoneProfile(**raw)
        runtime = RecorderRuntimeConfig(
            audio=profile.audio,
            processing=profile.processing,
            stream=profile.stream,
        )
        ffmpeg_cfg = FFmpegConfig.from_injected_config(runtime)

        assert ffmpeg_cfg.segment_duration_s == 10, (
            f"{profile_path.name}: segment_duration_s changed to "
            f"{ffmpeg_cfg.segment_duration_s} while FFmpeg Recorder still runs"
        )
