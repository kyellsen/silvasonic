"""The bat model check's trigger (prototypes/bat-model-check) against the worker's.

The prototype holds the bat worker's front end and activity trigger in NumPy
alone, so that it evaluates recordings without the repository's environment.
Its README says a change in one belongs in the other; these tests hold them
to the same constants and the same levels (review of rule 3, finding L5).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from silvasonic.bats import spectrogram, trigger
from silvasonic.bats.analysis import read_mono
from silvasonic.core.schemas.bats import BatsSettings

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "services/bats/tests/fixtures"


@pytest.fixture(scope="module")
def prototype() -> ModuleType:
    """The prototype's ``frontend.py``, loaded by path."""
    path = ROOT / "prototypes/bat-model-check/frontend.py"
    spec = importlib.util.spec_from_file_location("bat_model_check_frontend", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _noise(seconds: float, level: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(seconds * spectrogram.SAMPLE_RATE)) * level).astype(np.float32)


def _train(rate_hz: float, pulse_s: float) -> np.ndarray:
    """Pulses at 37 kHz 46 dB above a station's noise, as electronics emit them."""
    samples = _noise(4.0, 0.0005, 13)
    n = int(pulse_s * spectrogram.SAMPLE_RATE)
    t = np.arange(n) / spectrogram.SAMPLE_RATE
    pulse = (0.1 * np.sin(2 * np.pi * 37_000.0 * t) * np.hanning(n)).astype(np.float32)
    for at in np.arange(0.0, 4.0 - pulse_s, 1.0 / rate_hz):
        start = int(at * spectrogram.SAMPLE_RATE)
        samples[start : start + n] += pulse
    return samples


def _dropouts() -> np.ndarray:
    samples = _noise(4.0, 0.01, 6)
    samples[: int(0.025 * len(samples))] = 0.0
    return samples


SIGNALS = {
    "room_train": lambda: read_mono(FIXTURES / "quiet_room_pulse_train_2000ms.flac"),
    "room_idle": lambda: read_mono(FIXTURES / "quiet_room_idle_1500ms.flac"),
    "horseshoe": lambda: read_mono(FIXTURES / "rhinolophus_ferrumequinum_xc1195934_1100ms.flac"),
    "noise": lambda: _noise(4.0, 0.01, 3),
    "train_100_hz": lambda: _train(100.0, 0.002),
    "train_240_hz": lambda: _train(240.0, 0.002),
    "dropouts": _dropouts,
}


@pytest.mark.unit
class TestBatPrototypeTrigger:
    """The prototype computes what the worker computes."""

    def test_settings_are_the_workers_defaults(self, prototype: ModuleType) -> None:
        settings = BatsSettings()
        assert settings.trigger_threshold_db == prototype.TRIGGER_THRESHOLD_DB
        assert settings.trigger_min_frequency_hz == prototype.TRIGGER_MIN_FREQUENCY_HZ

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("FLOOR_QUANTILE", trigger.FLOOR_QUANTILE),
            ("GAP_QUANTILE", trigger.GAP_QUANTILE),
            ("GAP_RISE_DB", trigger.GAP_RISE_DB),
            ("FLOOR_BLOCK_FRAMES", trigger.FLOOR_BLOCK_FRAMES),
            ("AVERAGED_RISE_DB", trigger.AVERAGED_RISE_DB),
            ("PERIOD_FRAMES", trigger.PERIOD_FRAMES),
            ("PERIODICITY_MIN", trigger.PERIODICITY_MIN),
            ("SUSTAINED_FRAMES", trigger.SUSTAINED_FRAMES),
            ("MIN_BINS", trigger.MIN_BINS),
            ("MIN_FRAMES", trigger.MIN_FRAMES),
            ("LEVEL_FLOOR_DB", trigger.LEVEL_FLOOR_DB),
            ("SILENT_POWER", trigger.SILENT_POWER),
        ],
    )
    def test_constants_are_the_workers(
        self, prototype: ModuleType, name: str, value: object
    ) -> None:
        assert getattr(prototype, f"TRIGGER_{name}") == value

    @pytest.mark.parametrize("signal", sorted(SIGNALS))
    def test_levels_are_the_workers(self, prototype: ModuleType, signal: str) -> None:
        mel = spectrogram.mel_power(SIGNALS[signal]())
        starts = spectrogram.window_starts(len(mel))
        worker = trigger.window_levels(trigger.frame_levels(mel, spectrogram.F_MIN), starts)
        ported = prototype.window_levels(prototype.frame_levels(mel, prototype.F_MIN), starts)
        assert ported == pytest.approx(worker, abs=1e-4)
