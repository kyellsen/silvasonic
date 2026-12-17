"""Unit tests for environmental read helpers, bucketing and reductions (ADR-0053 §2.4)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from silvasonic.api.environment import (
    MAX_WINDOW_BY_BUCKET,
    bucket_boundaries_us,
    compute_age_s,
    effective_reduction,
    reduce_values,
    worst_quality,
)
from silvasonic.core.database.types import from_epoch_us, to_epoch_us
from silvasonic.core.schemas.quantities import QUANTITY_CATALOGUE


@pytest.mark.unit
class TestReductionRules:
    """Series aggregation and catalogue natural reduction rules."""

    def test_series_aggregation_fixes_max_min_sum(self) -> None:
        """max/min/sum series keep their own aggregation regardless of quantity default."""
        assert effective_reduction("max", "air_temperature") == "max"
        assert effective_reduction("min", "air_temperature") == "min"
        assert effective_reduction("sum", "air_temperature") == "sum"
        assert effective_reduction("max", "wind_direction") == "max"

    def test_instant_and_mean_delegate_to_catalogue_natural_rule(self) -> None:
        """``instant`` and ``mean`` series use the quantity's natural reduction from core."""
        for entry in QUANTITY_CATALOGUE:
            assert effective_reduction("instant", entry.key) == entry.reduction
            assert effective_reduction("mean", entry.key) == entry.reduction

    def test_reduce_values_all_five_classes(self) -> None:
        """Every reduction class gives its distinct expected result."""
        assert reduce_values([10.0, 14.0, 18.0], "mean") == pytest.approx(14.0)
        assert reduce_values([1.2, 2.3, 0.5], "sum") == pytest.approx(4.0)
        assert reduce_values([3.5, 1.2, 4.8], "min") == pytest.approx(1.2)
        assert reduce_values([8.0, 15.5, 11.0], "max") == pytest.approx(15.5)

    @pytest.mark.parametrize(
        ("angles", "expected"),
        [
            pytest.param([350.0, 10.0], 0.0, id="symmetric-around-north"),
            pytest.param([355.0, 5.0], 0.0, id="tight-around-north"),
            pytest.param([350.0, 20.0], 5.0, id="east-of-north"),
            pytest.param([350.0, 0.0], 355.0, id="west-of-north"),
            pytest.param([170.0, 190.0], 180.0, id="around-south"),
            pytest.param([360.0], 0.0, id="single-360-normalised"),
            pytest.param([0.0], 0.0, id="single-zero"),
            pytest.param([270.0], 270.0, id="single-west"),
        ],
    )
    def test_circular_mean_angles(self, angles: list[float], expected: float) -> None:
        """Circular mean wraps cleanly across 0/360 and never returns 360.0 or negative."""
        result = reduce_values(angles, "circular_mean")
        assert 0.0 <= result < 360.0
        assert result == pytest.approx(expected, abs=1e-9)

    def test_circular_mean_opposite_cancellation_is_finite_and_deterministic(self) -> None:
        """Exactly opposing directions produce a finite angle in [0, 360), never NaN."""
        result = reduce_values([0.0, 180.0], "circular_mean")
        assert math.isfinite(result)
        assert 0.0 <= result < 360.0
        assert result == pytest.approx(180.0, abs=1e-9)


@pytest.mark.unit
class TestQualityAndAge:
    """Worst quality precedence and age computation."""

    def test_worst_quality_precedence(self) -> None:
        """Quality severity orders ``suspect`` > ``unchecked`` > ``checked``."""
        assert worst_quality(["checked", "checked"]) == "checked"
        assert worst_quality(["checked", "unchecked", "checked"]) == "unchecked"
        assert worst_quality(["checked", "unchecked", "suspect"]) == "suspect"
        assert worst_quality(["suspect", "checked"]) == "suspect"

    def test_compute_age_s_clamps_future_timestamps_to_zero(self) -> None:
        """Past observations return exact seconds; slight future clock skew clamps to 0.0."""
        now = datetime(2026, 6, 1, 12, 15, tzinfo=UTC)
        assert compute_age_s(now, datetime(2026, 6, 1, 12, 10, tzinfo=UTC)) == pytest.approx(300.0)
        assert compute_age_s(now, now) == 0.0
        assert compute_age_s(now, now + timedelta(seconds=5)) == 0.0


@pytest.mark.unit
class TestBucketBoundaries:
    """Local hour and day bucket boundaries across time zones and DST transitions."""

    def test_window_limits_are_ordered_and_bounded(self) -> None:
        """Every bucket mode has a finite positive window limit."""
        assert MAX_WINDOW_BY_BUCKET["native"] == timedelta(days=14)
        assert MAX_WINDOW_BY_BUCKET["hour"] == timedelta(days=93)
        assert MAX_WINDOW_BY_BUCKET["day"] == timedelta(days=366)

    def test_day_boundaries_in_europe_berlin_summer(self) -> None:
        """In June (CEST, UTC+2), Berlin days end at 22:00 UTC."""
        zone = ZoneInfo("Europe/Berlin")
        start = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        end = datetime(2026, 6, 3, 0, 0, tzinfo=UTC)
        bounds = [from_epoch_us(us) for us in bucket_boundaries_us(start, end, "day", zone)]
        assert datetime(2026, 5, 31, 22, 0, tzinfo=UTC) in bounds
        assert datetime(2026, 6, 1, 22, 0, tzinfo=UTC) in bounds
        assert datetime(2026, 6, 2, 22, 0, tzinfo=UTC) in bounds
        assert datetime(2026, 6, 3, 22, 0, tzinfo=UTC) in bounds
        assert bounds == sorted(set(bounds))
        assert to_epoch_us(bounds[0]) < to_epoch_us(start)
        assert to_epoch_us(bounds[-1]) >= to_epoch_us(end)

    def test_day_boundaries_across_dst_spring_forward_and_fall_back(self) -> None:
        """Berlin spring-forward day is 23 h and fall-back day is 25 h in UTC."""
        zone = ZoneInfo("Europe/Berlin")

        spring = [
            from_epoch_us(us)
            for us in bucket_boundaries_us(
                datetime(2026, 3, 28, 23, 0, tzinfo=UTC),
                datetime(2026, 3, 30, 0, 0, tzinfo=UTC),
                "day",
                zone,
            )
        ]
        # 2026-03-29 starts 2026-03-28T23:00Z (CET) and ends 2026-03-29T22:00Z (CEST): 23 hours.
        idx = spring.index(datetime(2026, 3, 28, 23, 0, tzinfo=UTC))
        assert spring[idx + 1] - spring[idx] == timedelta(hours=23)

        autumn = [
            from_epoch_us(us)
            for us in bucket_boundaries_us(
                datetime(2026, 10, 24, 22, 0, tzinfo=UTC),
                datetime(2026, 10, 26, 0, 0, tzinfo=UTC),
                "day",
                zone,
            )
        ]
        # 2026-10-25 starts 2026-10-24T22:00Z (CEST) and ends 2026-10-25T23:00Z (CET): 25 hours.
        idx = autumn.index(datetime(2026, 10, 24, 22, 0, tzinfo=UTC))
        assert autumn[idx + 1] - autumn[idx] == timedelta(hours=25)

    def test_hour_boundaries_in_half_hour_zone(self) -> None:
        """Asia/Kolkata (+05:30) produces local hour edges at :30 UTC."""
        zone = ZoneInfo("Asia/Kolkata")
        start = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        end = datetime(2026, 6, 1, 14, 0, tzinfo=UTC)
        bounds = [from_epoch_us(us) for us in bucket_boundaries_us(start, end, "hour", zone)]
        assert datetime(2026, 6, 1, 11, 30, tzinfo=UTC) in bounds
        assert datetime(2026, 6, 1, 12, 30, tzinfo=UTC) in bounds
        assert datetime(2026, 6, 1, 13, 30, tzinfo=UTC) in bounds
        assert datetime(2026, 6, 1, 14, 30, tzinfo=UTC) in bounds
        assert bounds == sorted(set(bounds))
