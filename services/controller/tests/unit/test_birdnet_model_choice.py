"""Unit tests: Controller checks BirdNET's model against the native unit limit (ADR-0020, ADR-0046).

``choose(setting, limit_mib=...)`` is pure and applies the exact same rule as
the BirdNET worker:

- ``auto`` (and unknown settings) picks the best V3.0 build whose ``limit_mib``
  fits ``limit_mib``, or returns a fault with BNL's non-zero numbers.
- A named build picks the first build in its fallback chain whose ``peak_mib``
  fits ``limit_mib``, and returns a fault only where even BNL's peak exceeds
  ``limit_mib``.
"""

from __future__ import annotations

import pytest
from silvasonic.controller.birdnet_model import (
    NATIVE_BIRDNET_LARGE_LIMIT_MIB,
    NATIVE_BIRDNET_SMALL_LIMIT_MIB,
    choose,
    native_unit_memory_limit_mib,
)
from silvasonic.controller.worker_registry import SYSTEM_WORKERS
from silvasonic.core.schemas.birdnet_models import (
    SMALLEST,
    RunnableModelKey,
    memory_of,
)
from structlog.testing import capture_logs

TWELVE_K: RunnableModelKey = "birdnet-plus-3.0-12k"
FP16: RunnableModelKey = "birdnet-plus-3.0-12k-fp16"
BNL: RunnableModelKey = "birdnet-plus-3.0-10k-bnl"


@pytest.mark.unit
class TestNativeUnitLimit:
    """Native unit MemoryMax follows ``silvasonic-memory-class.service`` (``> 4096 MiB``)."""

    @pytest.mark.parametrize(
        ("host_mib", "expected_limit"),
        [
            (2048, NATIVE_BIRDNET_SMALL_LIMIT_MIB),
            (4030, NATIVE_BIRDNET_SMALL_LIMIT_MIB),  # 4 GB Pi 5 -> 768 MiB
            (4096, NATIVE_BIRDNET_SMALL_LIMIT_MIB),  # exact 4 GiB -> small class
            (4097, NATIVE_BIRDNET_LARGE_LIMIT_MIB),
            (8062, NATIVE_BIRDNET_LARGE_LIMIT_MIB),  # 8 GB Pi 5 -> 1152 MiB
        ],
    )
    def test_host_memory_class(self, host_mib: int, expected_limit: int) -> None:
        assert native_unit_memory_limit_mib(host_mib) == expected_limit


@pytest.mark.unit
class TestChoose:
    """Table-driven pure ``choose()`` across ``auto``, named builds, and hold limits (R3, L1)."""

    @pytest.mark.parametrize(
        ("setting", "limit_mib", "expected_model", "expected_limit_str", "fits", "needed_mib"),
        [
            # auto: picks by build limit_mib (12K 1088, BNL 768)
            ("auto", 1152, TWELVE_K, "1088m", True, None),  # 8 GB native unit
            ("auto", 1088, TWELVE_K, "1088m", True, None),
            ("auto", 1024, BNL, "768m", True, None),
            ("auto", 768, BNL, "768m", True, None),  # 4 GB native unit
            ("auto", 767, BNL, "768m", False, 768),
            ("auto", 512, BNL, "768m", False, 768),
            # Named 12K: picks first build in chain fitting by peak_mib (700, 716, 479)
            (TWELVE_K, 1152, TWELVE_K, "1088m", True, None),
            (TWELVE_K, 768, TWELVE_K, "1088m", True, None),
            (TWELVE_K, 640, BNL, "768m", True, None),
            (TWELVE_K, 479, BNL, "768m", True, None),
            (TWELVE_K, 478, BNL, "768m", False, 479),
            # Named FP16: peak 716, steps down to BNL (peak 479)
            (FP16, 1152, FP16, "1088m", True, None),
            (FP16, 768, FP16, "1088m", True, None),
            (FP16, 700, BNL, "768m", True, None),
            (FP16, 400, BNL, "768m", False, 479),
            # Named BNL: peak 479
            (BNL, 768, BNL, "768m", True, None),
            (BNL, 512, BNL, "768m", True, None),
            (BNL, 479, BNL, "768m", True, None),
            (BNL, 400, BNL, "768m", False, 479),
        ],
    )
    def test_choice_table(
        self,
        setting: str,
        limit_mib: int,
        expected_model: RunnableModelKey,
        expected_limit_str: str,
        fits: bool,
        needed_mib: int | None,
    ) -> None:
        with capture_logs() as logs:
            choice = choose(setting, limit_mib=limit_mib)

        assert logs == [], "choose() must stay pure and never log directly (L5)"
        assert (choice.model, choice.memory_limit, choice.fits) == (
            expected_model,
            expected_limit_str,
            fits,
        )
        assert choice.limit_mib == limit_mib
        assert choice.needed_mib == needed_mib
        if fits:
            assert choice.fault is None
        else:
            assert choice.model == SMALLEST
            assert choice.memory_limit == memory_of(SMALLEST).memory_limit
            assert choice.fault is not None
            assert f"{limit_mib} MiB" in choice.fault
            assert f"{needed_mib} MiB" in choice.fault

    def test_unknown_setting_runs_as_auto(self) -> None:
        choice = choose("birdnet-9", limit_mib=1152)
        assert choice.model == TWELVE_K
        assert choice.setting == "birdnet-9 (as auto)"
        assert choice.fits is True


@pytest.mark.unit
def test_the_registrys_limit_matches_4gb_template() -> None:
    """``compose.yml``'s template keeps the legacy container 4 GB station budget limit."""
    birdnet = next(w for w in SYSTEM_WORKERS if w.name == "birdnet")
    assert birdnet.memory_limit == "512m"
