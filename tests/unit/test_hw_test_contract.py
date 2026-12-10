"""Unit tests for the hardware test contract (A2-F5 / R8).

An explicitly requested hardware test (``just test-hw`` / ``just test-hw-manual``)
must FAIL — never silently skip — when the native Rust ``silvasonic-recorder``
binary is missing, and ``flac -t`` MD5 verification must not silently disappear
when the ``flac`` CLI is absent.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf

_ROOT = Path(__file__).resolve().parents[2]
_HW_RECORDING = _ROOT / "tests" / "system" / "test_hw_recording.py"
_MANUAL_HOTPLUG = _ROOT / "tests" / "system" / "test_zz_manual_hotplug.py"


def _import_system_module(name: str) -> Any:
    root_str = str(_ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    return importlib.import_module(f"tests.system.{name}")


@pytest.mark.unit
class TestHardwareTestContract:
    """Verify hardware tests fail loudly on missing recorder binary or ``flac`` CLI."""

    def test_missing_rust_binary_fails_instead_of_skipping_in_hw_recording(
        self, tmp_path: Path
    ) -> None:
        mod = _import_system_module("test_hw_recording")
        dummy_device = MagicMock(alsa_device="hw:99,0")

        with (
            patch("tests.system._hw_helpers.find_recorder_binary", return_value=None),
            patch.object(mod, "find_recorder_binary", return_value=None, create=True),
        ):
            for fn in (
                lambda: mod.TestDeviceValidation().test_rust_recorder_opens_device(
                    dummy_device, tmp_path
                ),
                lambda: mod.TestRealAudioCapture().test_pipeline_captures_valid_audio(
                    dummy_device, tmp_path
                ),
            ):
                try:
                    with pytest.raises(pytest.fail.Exception):
                        fn()
                except pytest.skip.Exception as exc:
                    raise AssertionError(
                        f"Hardware test skipped instead of failing: {exc}"
                    ) from None

    def test_missing_rust_binary_fails_instead_of_skipping_in_manual_hotplug(
        self, tmp_path: Path
    ) -> None:
        mod = _import_system_module("test_zz_manual_hotplug")
        dummy_mic = MagicMock(sample_rate_hz=48_000, channels=1, capture_channels=1)

        with (
            patch("tests.system._hw_helpers.find_recorder_binary", return_value=None),
            patch.object(mod, "find_recorder_binary", return_value=None, create=True),
            patch.object(mod, "PRIMARY_MIC", dummy_mic),
        ):
            try:
                with pytest.raises(pytest.fail.Exception):
                    mod.TestLiveRecorderHotPlug().test_rust_recorder_recovers_across_usb_unplug_and_replug(
                        tmp_path
                    )
            except pytest.skip.Exception as exc:
                raise AssertionError(
                    f"Manual hotplug test skipped instead of failing: {exc}"
                ) from None

    def test_flac_integrity_check_fails_when_flac_cli_missing(self, tmp_path: Path) -> None:
        mod = _import_system_module("test_hw_recording")
        flac_path = tmp_path / "sample.flac"
        sf.write(str(flac_path), np.zeros(4800, dtype=np.int16), 48_000, format="FLAC")

        with (
            patch("shutil.which", return_value=None),
            pytest.raises(pytest.fail.Exception),
        ):
            mod._inspect_audio_segment(flac_path)

        # Manual hot-plug test must not make `flac -t` conditional on `shutil.which("flac")`.
        hotplug_src = _MANUAL_HOTPLUG.read_text(encoding="utf-8")
        assert 'if shutil.which("flac"):' not in hotplug_src

    def test_pipeline_capture_docstring_matches_assertion(self) -> None:
        src = _HW_RECORDING.read_text(encoding="utf-8")
        assert "Exact 1 raw and 1 processed" not in src
