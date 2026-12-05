"""Unit tests for the path builder."""

from datetime import UTC, datetime

import pytest
from silvasonic.processor.modules.path_builder import build_remote_path, slugify


@pytest.mark.unit
def test_station_name_slugified() -> None:
    """Test the slugifier handles complex names according to spec."""
    assert slugify("Silvasonic Müller-Station") == "silvasonic-mueller-station"
    assert slugify("  My Awesome Station_01  ") == "my-awesome-station-01"
    assert slugify("Täst_Ø/Sß") == "taest-oesss"


@pytest.mark.unit
def test_builds_correct_remote_path() -> None:
    """Test construction of the target cloud path, with the stream (ADR-0040)."""
    dt = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)

    # Base case
    path = build_remote_path("Test Station", "test_profile", "mic_1", dt, "file1.flac", "raw")
    assert path == "silvasonic/test-station/test-profile-mic_1/raw/2024-01-01/file1.flac"

    # Ensures .flac extension
    path2 = build_remote_path("Test Station", "test_profile", "mic_1", dt, "file2.wav", "processed")
    assert path2 == "silvasonic/test-station/test-profile-mic_1/processed/2024-01-01/file2.flac"


@pytest.mark.unit
def test_microphone_without_profile_is_filed_as_unprofiled() -> None:
    """``microphones.profile_slug`` is nullable: the hardware ID keeps it apart."""
    dt = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)

    path = build_remote_path("Test Station", None, "mic_1", dt, "file1.wav", "raw")

    assert path == "silvasonic/test-station/unprofiled-mic_1/raw/2024-01-01/file1.flac"
