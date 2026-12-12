"""Cross-cutting compatibility checks between shipped profiles and the native Rust Recorder.

Every shipped YAML profile under ``config/profiles/`` must translate through
``build_recorder_config()`` into a contract-valid ``RecorderConfig`` with
``channels == effective_capture_channels``, ``output_format == "flac"``,
``segment_duration_s == 10``, and (when the Rust binary is built) pass
``silvasonic-recorder check-config``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from silvasonic.controller.recorder_config import build_recorder_config
from silvasonic.core.database.models.profiles import MicrophoneProfile as MicProfileDB
from silvasonic.core.database.models.system import Microphone
from silvasonic.core.schemas.microphones import MicrophoneProfile
from silvasonic.core.schemas.recorder import RecorderConfig

_ROOT = Path(__file__).resolve().parents[2]
_PROFILES_DIR = _ROOT / "config" / "profiles"


def _profile_paths() -> list[Path]:
    return sorted(_PROFILES_DIR.glob("*.yml"))


def _find_native_binary() -> Path | None:
    for rel in ("target/debug/silvasonic-recorder", "target/release/silvasonic-recorder"):
        candidate = _ROOT / rel
        if candidate.is_file():
            return candidate
    return None


def _build_for_profile(profile_path: Path) -> tuple[MicrophoneProfile, RecorderConfig]:
    raw = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    profile = MicrophoneProfile(**raw)
    mic = Microphone(
        hardware_id="0869-0389-00000001",
        hardware={
            "usb_vendor_id": "0869",
            "usb_product_id": "0389",
            "usb_serial": "00000001",
            "alsa_device": "hw:1,0",
        },
        connection_state="connected",
        enrollment_state="enrolled",
        enabled=True,
        profile_slug=profile.slug,
        workspace_name=None,
    )
    db_profile = MicProfileDB(
        slug=profile.slug,
        name=profile.name,
        config={
            "audio": profile.audio.model_dump(mode="json"),
            "processing": profile.processing.model_dump(mode="json"),
            "stream": profile.stream.model_dump(mode="json"),
        },
        built_in=True,
    )
    return profile, build_recorder_config(mic, db_profile)


@pytest.mark.unit
class TestShippedProfilesNativeRecorderCompat:
    """Every shipped microphone profile stays compatible with the native Rust Recorder."""

    @pytest.mark.parametrize(
        "profile_path",
        _profile_paths(),
        ids=lambda p: p.stem,
    )
    def test_native_config_matches_effective_capture_channels_and_flac_defaults(
        self, profile_path: Path
    ) -> None:
        """``build_recorder_config`` emits valid FLAC config with ``effective_capture_channels``."""
        profile, cfg = _build_for_profile(profile_path)
        assert cfg.audio.channels == profile.audio.effective_capture_channels, (
            f"{profile_path.name}: RecorderConfig opens ALSA with {cfg.audio.channels} ch, "
            f"but hardware capture requires {profile.audio.effective_capture_channels} ch"
        )
        assert cfg.audio.sample_rate_hz == profile.audio.sample_rate_hz
        assert cfg.output_format == "flac"
        assert cfg.stream.segment_duration_s == 10

    @pytest.mark.parametrize(
        "profile_path",
        _profile_paths(),
        ids=lambda p: p.stem,
    )
    def test_native_binary_check_config_accepts_every_shipped_profile(
        self, profile_path: Path, tmp_path: Path
    ) -> None:
        """When the Rust binary is built, ``check-config`` accepts every shipped profile."""
        binary = _find_native_binary()
        if binary is None:
            pytest.skip("target/{debug,release}/silvasonic-recorder not built")
        _profile, cfg = _build_for_profile(profile_path)
        cfg_file = tmp_path / f"{profile_path.stem}.json"
        cfg_file.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
        proc = subprocess.run(
            [str(binary), "check-config", "--instance", cfg.instance_id, str(cfg_file)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert proc.returncode == 0, f"{profile_path.name} rejected: {proc.stderr}"
