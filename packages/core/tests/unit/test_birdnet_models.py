"""Unit tests: the BirdNET+ V3.0 builds' memory and fallback chain (ADR-0020, ADR-0046)."""

from __future__ import annotations

import math
from typing import get_args

import pytest
from silvasonic.core.schemas.birdnet_models import (
    AUTO,
    BY_QUALITY,
    SMALLEST,
    ModelMemory,
    RunnableModelKey,
    best_fitting,
    fallback_chain,
    memory_of,
    runnable,
)
from silvasonic.core.schemas.settings import BirdnetModelKey, BirdnetSettings

TWELVE_K, FP16, BNL = (
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
)


@pytest.mark.unit
class TestTheTable:
    """One row per V3.0 build, best first, each limit ADR-0020's margin over its peak."""

    def test_every_model_once_quality_first(self) -> None:
        assert [m.key for m in BY_QUALITY] == [TWELVE_K, FP16, BNL]
        assert set(get_args(RunnableModelKey)) == {m.key for m in BY_QUALITY}
        assert SMALLEST == BNL

    @pytest.mark.parametrize("memory", BY_QUALITY, ids=lambda m: m.key)
    def test_an_estimate_is_one_and_a_half_peaks_in_64_mib_steps(self, memory: ModelMemory) -> None:
        assert memory.limit_mib == math.ceil(1.5 * memory.peak_mib / 64) * 64

    def test_all_v3_builds_are_estimates_until_measured(self) -> None:
        """All three builds remain estimates until measured on the Pi."""
        assert all(not m.measured for m in BY_QUALITY)
        assert all(m.basis.startswith("estimate") for m in BY_QUALITY)

    def test_fp16_is_never_preferred_to_fp32_before_a_measurement(self) -> None:
        """Not smaller under ONNX Runtime on the CPU (x86_64 probe, 2026-12-07)."""
        assert memory_of(FP16).limit_mib >= memory_of(TWELVE_K).limit_mib


@pytest.mark.unit
class TestTheChain:
    """From a build down to BNL; ``auto`` is all three."""

    @pytest.mark.parametrize(
        ("wanted", "chain"),
        [
            (TWELVE_K, (TWELVE_K, FP16, BNL)),
            (FP16, (FP16, BNL)),
            (BNL, (BNL,)),
            (AUTO, (TWELVE_K, FP16, BNL)),
        ],
    )
    def test_chain(self, wanted: str, chain: tuple[str, ...]) -> None:
        assert fallback_chain(wanted) == chain

    def test_an_unknown_value_raises(self) -> None:
        with pytest.raises(ValueError, match="birdnet-9"):
            fallback_chain("birdnet-9")

    def test_auto_and_unknown_values_are_not_runnable(self) -> None:
        assert runnable(BNL)
        assert not runnable(AUTO)
        assert not runnable("birdnet-9")


@pytest.mark.unit
class TestBestFitting:
    """The best build whose limit fits; ``None`` where none does."""

    @pytest.mark.parametrize(
        ("budget", "model"),
        [(5000, TWELVE_K), (1088, TWELVE_K), (1087, BNL), (768, BNL), (767, None), (0, None)],
    )
    def test_budget(self, budget: int, model: str | None) -> None:
        assert best_fitting(budget) == model


@pytest.mark.unit
class TestTheSetting:
    """``model`` takes a V3.0 build or ``auto``; a fresh station defaults to ``auto``."""

    def test_values(self) -> None:
        assert set(get_args(BirdnetModelKey)) == {AUTO, *get_args(RunnableModelKey)}

    def test_default_is_auto(self) -> None:
        assert BirdnetSettings().model == AUTO
