"""Unit tests for the Station API response shapes (silvasonic.core.schemas.api)."""

import json
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from silvasonic.core.schemas import api


@pytest.mark.unit
class TestApiSchemas:
    """The shapes serialise into the contract's JSON."""

    def test_page_carries_items_and_a_null_cursor(self) -> None:
        """A list is ``{items, next_cursor}``; the last page has ``null``."""
        page = api.Page[api.HeatmapCell](
            items=[api.HeatmapCell(date="2026-11-10", hour=6, detection_count=3)],
            next_cursor=None,
        )
        assert json.loads(page.model_dump_json()) == {
            "items": [{"date": "2026-11-10", "hour": 6, "detection_count": 3}],
            "next_cursor": None,
        }

    def test_timestamps_are_utc_with_z(self) -> None:
        """An aware datetime serialises as RFC 3339 in UTC."""
        bucket = api.TimelineBucket(
            start=datetime(2026, 11, 10, 6, tzinfo=UTC), detection_count=1, species_count=1
        )
        assert json.loads(bucket.model_dump_json())["start"] == "2026-11-10T06:00:00Z"

    def test_naive_timestamp_is_refused(self) -> None:
        """A time without zone cannot reach a response."""
        with pytest.raises(ValidationError):
            api.TimelineBucket(start=datetime(2026, 11, 10, 6), detection_count=1, species_count=1)

    def test_summary_serialises_from_by_its_contract_name(self) -> None:
        """``from`` is a Python keyword; the field still leaves as ``from``."""
        summary = api.StatsSummary(
            from_=datetime(2026, 11, 1, tzinfo=UTC),
            to=None,
            recording_count=0,
            recorded_duration_s=0.0,
            detection_count=0,
            species_count=0,
            new_species_count=0,
        )
        data = json.loads(summary.model_dump_json(by_alias=True))
        assert data["from"] == "2026-11-01T00:00:00Z"
        assert "from_" not in data

    def test_problem_leaves_out_what_it_does_not_know(self) -> None:
        """A problem document dumped without ``None`` fields keeps the required four."""
        problem = api.Problem(type="about:blank", title="Not Found", status=404, code="not_found")
        assert problem.model_dump(exclude_none=True) == {
            "type": "about:blank",
            "title": "Not Found",
            "status": 404,
            "code": "not_found",
        }

    def test_uuid_serialises_with_hyphens(self) -> None:
        """Identifiers leave in the canonical form, not as stored (32 hex digits)."""
        review = api.DetectionReview(
            state="confirmed",
            corrected_species_id=None,
            note=None,
            reviewed_at=None,
            reviewed_by=uuid.UUID(int=1),
        )
        assert json.loads(review.model_dump_json())["reviewed_by"] == str(uuid.UUID(int=1))
