"""Unit tests: the BirdNET models' memory and the chain they fall back along (ADR-0020)."""

from __future__ import annotations

import math
from typing import get_args

import pytest
from silvasonic.core.schemas.birdnet_models import (
    AUTO,
    AUTO_CHOICES,
    BY_QUALITY,
    FLOOR,
    ModelMemory,
    RunnableModelKey,
    best_fitting,
    fallback_chain,
    memory_of,
    runnable,
)
from silvasonic.core.schemas.settings import BirdnetModelKey, BirdnetSettings

TWELVE_K, FP16, BNL, V24 = (
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
    "birdnet-2.4",
)


@pytest.mark.unit
class TestTheTable:
    """One row per model, best first, each limit ADR-0020's margin over its peak."""

    def test_every_model_once_quality_first(self) -> None:
        assert [m.key for m in BY_QUALITY] == [TWELVE_K, FP16, BNL, V24]
        assert set(get_args(RunnableModelKey)) == {m.key for m in BY_QUALITY}

    @pytest.mark.parametrize(
        "memory", [m for m in BY_QUALITY if not m.measured], ids=lambda m: m.key
    )
    def test_an_estimate_is_one_and_a_half_peaks_in_64_mib_steps(self, memory: ModelMemory) -> None:
        assert memory.limit_mib == math.ceil(1.5 * memory.peak_mib / 64) * 64

    def test_only_v24_is_measured(self) -> None:
        """The others are estimates until the Pi measures them, and say so."""
        assert [m.key for m in BY_QUALITY if m.measured] == [V24]
        assert all(m.basis.startswith("estimate") for m in BY_QUALITY if not m.measured)

    def test_v24s_limit_is_the_workers_limit_today(self) -> None:
        assert memory_of(V24).memory_limit == "512m"
        assert memory_of(V24).limit_mib >= 1.5 * memory_of(V24).peak_mib

    def test_fp16_is_never_preferred_to_fp32_before_a_measurement(self) -> None:
        """Not smaller under ONNX Runtime on the CPU (x86_64 probe, 2026-12-07)."""
        assert memory_of(FP16).limit_mib >= memory_of(TWELVE_K).limit_mib


@pytest.mark.unit
class TestTheChain:
    """From a model down to V2.4; ``auto`` is all of them."""

    @pytest.mark.parametrize(
        ("wanted", "chain"),
        [
            (TWELVE_K, (TWELVE_K, FP16, BNL, V24)),
            (FP16, (FP16, BNL, V24)),
            (BNL, (BNL, V24)),
            (V24, (V24,)),
            (AUTO, (TWELVE_K, FP16, BNL, V24)),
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
    """The best model whose limit fits; V2.4 where none does."""

    @pytest.mark.parametrize(
        ("budget", "model"),
        [(5000, TWELVE_K), (1088, TWELVE_K), (1087, BNL), (768, BNL), (767, V24), (0, V24)],
    )
    def test_budget(self, budget: int, model: str) -> None:
        assert best_fitting(budget) == model

    def test_v24_is_the_floor_not_a_choice(self) -> None:
        assert FLOOR == V24
        assert V24 not in AUTO_CHOICES


@pytest.mark.unit
class TestTheSetting:
    """``model`` takes a model or ``auto``; a new station still starts on V2.4."""

    def test_values(self) -> None:
        assert set(get_args(BirdnetModelKey)) == {AUTO, *get_args(RunnableModelKey)}

    def test_the_default_stays_v24_in_stage_one(self) -> None:
        assert BirdnetSettings().model == V24
