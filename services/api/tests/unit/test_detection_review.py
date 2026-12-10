"""Unit tests for detection review merge-patch planning (``PATCH /detections/{detection_id}``)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from silvasonic.api.routes.detections import StoredReview, plan_review
from silvasonic.apikit.problems import ApiError
from silvasonic.core.schemas import api as v1

T0 = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=5)
USER_ID = uuid.UUID("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f")


def _stored(
    *,
    review_state: str = "unreviewed",
    corrected_species_id: str | None = None,
    review_note: str | None = None,
    reviewed_at: datetime | None = None,
    reviewed_by: uuid.UUID | None = None,
) -> StoredReview:
    return StoredReview(
        review_state=review_state,
        corrected_species_id=corrected_species_id,
        review_note=review_note,
        reviewed_at=reviewed_at,
        reviewed_by=reviewed_by,
    )


@pytest.mark.unit
class TestDetectionUpdateSchema:
    """``DetectionUpdate`` strictly validates the merge-patch payload."""

    def test_minimal_confirm_only_sets_state(self) -> None:
        update = v1.DetectionUpdate.model_validate({"review": {"state": "confirmed"}})
        assert update.review.state == "confirmed"
        assert update.review.model_fields_set == {"state"}

    def test_explicit_nulls_stay_in_fields_set(self) -> None:
        update = v1.DetectionUpdate.model_validate(
            {"review": {"state": "rejected", "corrected_species_id": None, "note": None}}
        )
        assert update.review.model_fields_set == {"state", "corrected_species_id", "note"}
        assert update.review.corrected_species_id is None
        assert update.review.note is None

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"review": {}},
            {"review": {"state": "unknown"}},
            {"review": {"state": None}},
            {"review": {"state": "rejected", "corrected_species_id": "Not A Slug"}},
            {"review": {"state": "rejected", "corrected_species_id": "a" * 101}},
            {"review": {"state": "rejected", "corrected_species_id": 42}},
            {"review": {"state": "rejected", "note": "x" * 1001}},
            {"review": {"state": "rejected", "note": 123}},
            {"review": {"state": "confirmed", "extra": "nope"}},
            {"review": {"state": "confirmed"}, "confidence": 0.9},
        ],
    )
    def test_invalid_payloads_are_rejected(self, payload: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            v1.DetectionUpdate.model_validate(payload)


@pytest.mark.unit
class TestPlanReview:
    """State transitions, merge-patch semantics, idempotency and refusals."""

    def test_confirm_from_unreviewed_sets_timestamp_and_reviewer(self) -> None:
        review = v1.DetectionReview.model_validate({"state": "confirmed"})
        changes = plan_review(_stored(), review, now=T0, reviewer_id=USER_ID)
        assert changes == {
            "review_state": "confirmed",
            "reviewed_at": T0,
            "reviewed_by": USER_ID,
        }

    def test_confirm_without_sign_in_leaves_reviewed_by_none(self) -> None:
        review = v1.DetectionReview.model_validate({"state": "confirmed", "note": "Clear song"})
        changes = plan_review(_stored(), review, now=T0, reviewer_id=None)
        assert changes == {
            "review_state": "confirmed",
            "review_note": "Clear song",
            "reviewed_at": T0,
        }

    def test_reject_with_correction_and_note(self) -> None:
        review = v1.DetectionReview.model_validate(
            {
                "state": "rejected",
                "corrected_species_id": "erithacus-rubecula",
                "note": "European robin, not blackbird",
            }
        )
        changes = plan_review(_stored(), review, now=T0)
        assert changes == {
            "review_state": "rejected",
            "corrected_species_id": "erithacus-rubecula",
            "review_note": "European robin, not blackbird",
            "reviewed_at": T0,
        }

    def test_merge_patch_keeps_omitted_fields_and_null_clears_them(self) -> None:
        stored = _stored(
            review_state="rejected",
            corrected_species_id="erithacus-rubecula",
            review_note="First note",
            reviewed_at=T0,
        )
        # Updating only the note preserves corrected_species_id.
        changes = plan_review(
            stored,
            v1.DetectionReview.model_validate({"state": "rejected", "note": "Updated note"}),
            now=T1,
        )
        assert changes == {"review_note": "Updated note", "reviewed_at": T1}

        # Explicit null clears corrected_species_id while preserving note.
        cleared = plan_review(
            stored,
            v1.DetectionReview.model_validate({"state": "rejected", "corrected_species_id": None}),
            now=T1,
        )
        assert cleared == {"corrected_species_id": None, "reviewed_at": T1}

    def test_back_to_unreviewed_clears_all_review_fields(self) -> None:
        stored = _stored(
            review_state="rejected",
            corrected_species_id="erithacus-rubecula",
            review_note="Power supply",
            reviewed_at=T0,
            reviewed_by=USER_ID,
        )
        changes = plan_review(
            stored,
            v1.DetectionReview.model_validate({"state": "unreviewed"}),
            now=T1,
            reviewer_id=USER_ID,
        )
        assert changes == {
            "review_state": "unreviewed",
            "corrected_species_id": None,
            "review_note": None,
            "reviewed_at": None,
            "reviewed_by": None,
        }

    def test_same_patch_twice_changes_nothing(self) -> None:
        stored = _stored(
            review_state="rejected",
            corrected_species_id="erithacus-rubecula",
            review_note="Power supply",
            reviewed_at=T0,
        )
        review = v1.DetectionReview.model_validate(
            {
                "state": "rejected",
                "corrected_species_id": "erithacus-rubecula",
                "note": "Power supply",
            }
        )
        assert plan_review(stored, review, now=T1) == {}

    def test_unreviewed_on_unreviewed_changes_nothing(self) -> None:
        review = v1.DetectionReview.model_validate({"state": "unreviewed"})
        assert plan_review(_stored(), review, now=T0) == {}

    def test_confirmed_with_corrected_species_is_refused(self) -> None:
        review = v1.DetectionReview.model_validate(
            {"state": "confirmed", "corrected_species_id": "erithacus-rubecula"}
        )
        with pytest.raises(ApiError) as exc_info:
            plan_review(_stored(), review, now=T0)
        assert exc_info.value.status == 422
        assert exc_info.value.code == "validation_failed"
        assert exc_info.value.errors[0].pointer == "/review/corrected_species_id"
        assert exc_info.value.errors[0].code == "not_allowed"

    def test_confirmed_preserving_stored_corrected_species_is_refused(self) -> None:
        stored = _stored(
            review_state="rejected",
            corrected_species_id="erithacus-rubecula",
            reviewed_at=T0,
        )
        review = v1.DetectionReview.model_validate({"state": "confirmed"})
        with pytest.raises(ApiError) as exc_info:
            plan_review(stored, review, now=T1)
        assert exc_info.value.status == 422
        assert exc_info.value.errors[0].pointer == "/review/corrected_species_id"
        assert exc_info.value.errors[0].code == "not_allowed"

    def test_confirmed_clearing_stored_corrected_species_succeeds(self) -> None:
        stored = _stored(
            review_state="rejected",
            corrected_species_id="erithacus-rubecula",
            reviewed_at=T0,
        )
        review = v1.DetectionReview.model_validate(
            {"state": "confirmed", "corrected_species_id": None}
        )
        changes = plan_review(stored, review, now=T1)
        assert changes == {
            "review_state": "confirmed",
            "corrected_species_id": None,
            "reviewed_at": T1,
        }

    @pytest.mark.parametrize(
        ("body", "pointer"),
        [
            (
                {"state": "unreviewed", "corrected_species_id": "erithacus-rubecula"},
                "/review/corrected_species_id",
            ),
            ({"state": "unreviewed", "note": "still here"}, "/review/note"),
            ({"state": "confirmed", "reviewed_at": "2026-11-10T06:00:00Z"}, "/review/reviewed_at"),
            ({"state": "confirmed", "reviewed_at": None}, "/review/reviewed_at"),
            ({"state": "confirmed", "reviewed_by": str(USER_ID)}, "/review/reviewed_by"),
            ({"state": "confirmed", "reviewed_by": None}, "/review/reviewed_by"),
        ],
    )
    def test_disallowed_field_combinations_are_refused(
        self, body: dict[str, object], pointer: str
    ) -> None:
        review = v1.DetectionReview.model_validate(body)
        with pytest.raises(ApiError) as exc_info:
            plan_review(_stored(), review, now=T0)
        assert exc_info.value.status == 422
        assert exc_info.value.code == "validation_failed"
        assert exc_info.value.errors[0].pointer == pointer
        assert exc_info.value.errors[0].code == "not_allowed"
