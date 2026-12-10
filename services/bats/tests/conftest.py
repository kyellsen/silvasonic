"""Shared fixtures for all tests of the bat worker.

The tests never load the real model: ``FakeClassifier`` answers every window
with fixed probabilities and counts the windows it was asked about. Audio is
synthetic: white noise at 384 kHz, with short frequency-modulated sweeps
where a test needs ultrasonic activity. No test reaches Wikipedia:
``enrichment_io`` fakes the species enrichment's ways out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
import soundfile as sf
from silvasonic.bats.model import LABELS
from silvasonic.bats.species import ANALYZER, LABEL_SET
from silvasonic.bats.spectrogram import SAMPLE_RATE, FloatArray
from silvasonic.core.enrichment.wiki_enricher import WikiEnrichmentResult
from silvasonic.core.schemas.analysis_models import AnalysisModelInfo


@pytest.fixture(autouse=True)
def enrichment_io() -> Iterator[SimpleNamespace]:
    """The background enrichment task reaches neither database nor network.

    Every test that runs the worker's loop starts the real task; only its two
    ways out are faked: ``seed`` (the read of the ``species`` table) finds
    nothing, ``lookup`` (``enrich_if_needed``) settles every label at once.
    A test changes ``side_effect`` / ``return_value`` to script them, or
    patches the real functions back in to test the lookup itself.
    """
    with (
        patch(
            "silvasonic.core.enrichment.enrichment_task.labels_to_enrich",
            new=AsyncMock(return_value=[]),
        ) as seed,
        patch(
            "silvasonic.core.enrichment.enrichment_task.enrich_if_needed",
            new=AsyncMock(return_value=WikiEnrichmentResult(settled=True)),
        ) as lookup,
    ):
        yield SimpleNamespace(seed=seed, lookup=lookup)


class FakeClassifier:
    """A classifier with fixed answers.

    Args:
        species: Probability reported for each named species in every window;
            all other classes get 0.01.
    """

    def __init__(self, species: Mapping[str, float] | None = None) -> None:
        """Set the answers and a model row no real model has: ``fake-bat-0-0-abababab``."""
        self.provenance = AnalysisModelInfo(
            analyzer=ANALYZER,
            name="FAKE-BAT",
            version="0.0",
            weights_sha256="ab" * 32,
            license="CC0-1.0",
            label_set=LABEL_SET,
        )
        self.species = dict(species or {})
        #: Windows the classifier was asked about.
        self.windows = 0

    def probabilities(self, segments: FloatArray) -> FloatArray:
        self.windows += len(segments)
        out = np.full((len(segments), len(LABELS)), 0.01, dtype=np.float32)
        for label, probability in self.species.items():
            out[:, LABELS.index(label)] = probability
        return out


class Synth:
    """Synthetic 384 kHz audio."""

    @staticmethod
    def noise(seconds: float, seed: int = 0, level: float = 0.01) -> FloatArray:
        """White noise, the stand-in for a recording without a bat."""
        rng = np.random.default_rng(seed)
        return (rng.standard_normal(int(seconds * SAMPLE_RATE)) * level).astype(np.float32)

    @staticmethod
    def sweep(
        duration_s: float = 0.005,
        start_hz: float = 45_000.0,
        end_hz: float = 25_000.0,
        level: float = 0.1,
    ) -> FloatArray:
        """One frequency-modulated sweep, the stand-in for a bat call.

        At the default level, 20 dB above the noise, two such calls give a
        window a trigger level of about 33 dB, 10 dB above the default
        threshold.
        """
        n = int(duration_s * SAMPLE_RATE)
        frequency = np.linspace(start_hz, end_hz, n)
        phase = 2.0 * np.pi * np.cumsum(frequency) / SAMPLE_RATE
        return (level * np.sin(phase) * np.hanning(n)).astype(np.float32)

    @classmethod
    def with_calls(
        cls, seconds: float, call_times_s: list[float], seed: int = 0, level: float = 0.1
    ) -> FloatArray:
        """Noise with a sweep at each of ``call_times_s``."""
        samples = cls.noise(seconds, seed)
        call = cls.sweep(level=level)
        for moment in call_times_s:
            start = int(moment * SAMPLE_RATE)
            samples[start : start + len(call)] += call
        return samples

    @staticmethod
    def write_wav(
        path: Path, samples: FloatArray, sample_rate: int = SAMPLE_RATE, subtype: str = "PCM_16"
    ) -> Path:
        """Write samples as the Recorder writes a segment: 16-bit PCM."""
        path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(path), samples, sample_rate, subtype=subtype)
        return path


@pytest.fixture
def fake_classifier() -> Callable[..., FakeClassifier]:
    """The ``FakeClassifier`` class, to build one with the species a test needs."""
    return FakeClassifier


@pytest.fixture
def synth() -> type[Synth]:
    """Synthetic audio helpers."""
    return Synth
