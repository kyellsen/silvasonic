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

    def test_raw_mapping_does_not_depend_on_model_field_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reading a raw meta.analysis mapping never indexes AnalysisMeta.model_fields by position."""
        from silvasonic.core.schemas.status import AnalysisMeta

        # Reversing model_fields order must not make analyzer_activity read the wrong counters.
        reversed_fields = dict(reversed(list(AnalysisMeta.model_fields.items())))
        monkeypatch.setattr(AnalysisMeta, "model_fields", reversed_fields)

        meta = {
            "analysis": {
                "total_analyzed": 12,
                "total_errors": 3,
                "avg_inference_ms": 42.5,
            }
        }
        act = analyzer_activity(meta, 5)
        assert (act.pending_count, act.processed_count, act.error_count, act.average_duration_ms) == (
            5,
            12,
            3,
            42.5,
        )

    def test_categories(self) -> None:
        """The contract's modules have one; an unknown module has none."""
        assert category_of("birdnet") == "analysis"
        assert category_of("cloud_sync") == "sync"
        assert category_of("future_thing") is None
