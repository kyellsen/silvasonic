"""Unit tests: a module's activity from its worker's heartbeat."""

import pytest
from silvasonic.api.modules import analyzer_activity, category_of


@pytest.mark.unit
class TestModules:
    """Counters read defensively; categories of known modules only."""

    def test_activity_without_counters(self) -> None:
        """No ``meta.analysis``, or values of the wrong type: unknown, not zero."""
        empty = analyzer_activity({}, None)
        assert empty.model_dump(exclude_none=True) == {}
        odd = analyzer_activity({"analysis": {"total_analyzed": "many", "total_errors": 1}}, 4)
        assert (odd.pending_count, odd.processed_count, odd.error_count) == (4, None, 1)
        assert odd.average_duration_ms is None

    def test_no_average_before_the_first_analysis(self) -> None:
        """An average of nothing is not an average."""
        meta = {"analysis": {"total_analyzed": 0, "avg_inference_ms": 0.0}}
        assert analyzer_activity(meta, 0).average_duration_ms is None

    def test_categories(self) -> None:
        """The contract's modules have one; an unknown module has none."""
        assert category_of("birdnet") == "analysis"
        assert category_of("cloud_sync") == "sync"
        assert category_of("future_thing") is None
