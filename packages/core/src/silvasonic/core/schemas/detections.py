"""Pydantic schemas for Detection JSONB payloads."""

from pydantic import BaseModel, Field


class BirdnetDetectionDetails(BaseModel):
    """Data contract for the ``details`` JSONB field of a BirdNET detection.

    The settings the detection was made with.  The model itself is not
    repeated here: ``detections.model_id`` names it (ADR-0046).
    """

    sensitivity: float
    overlap_s: float
    min_confidence: float
    location_filter_active: bool
    #: The ``analysis_models.id`` of the range model that decided which
    #: species are plausible at the location; set while the filter is active.
    geo_model_id: str | None = Field(default=None, min_length=1)
    lat: float | None = None
    lon: float | None = None
    week: int | None = None
