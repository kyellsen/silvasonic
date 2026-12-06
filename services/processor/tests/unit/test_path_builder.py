"""Unit tests for the path builder."""

import uuid
from datetime import UTC, datetime

import pytest
from silvasonic.processor.modules.path_builder import (
    build_remote_path,
    short_station_id,
    slugify,
    station_folder,
)

STATION_ID = uuid.UUID("01938a6e-7b2c-7d4e-8f00-0123456789ab")


@pytest.mark.unit
def test_station_name_slugified() -> None:
    """Test the slugifier handles complex names according to spec."""
    assert slugify("Silvasonic Müller-Station") == "silvasonic-mueller-station"
    assert slugify("  My Awesome Station_01  ") == "my-awesome-station-01"
    assert slugify("Täst_Ø/Sß") == "taest-oesss"


@pytest.mark.unit
class TestStationFolder:
    """The station's archive folder carries its name and its ID."""

    def test_name_and_short_id(self) -> None:
        """The slugged name, then the last group of the ID."""
        assert short_station_id(STATION_ID) == "0123456789ab"
        assert station_folder("Haus Nord", STATION_ID) == "haus-nord-0123456789ab"

    def test_two_stations_of_the_same_name_get_two_folders(self) -> None:
        """Two stations left at the default name do not share a folder."""
        other = uuid.UUID("01938a6e-7b2c-7d4e-8f00-ba9876543210")

        assert station_folder("Silvasonic MVP", STATION_ID) != station_folder(
            "Silvasonic MVP", other
        )

    def test_short_id_is_not_the_creation_time(self) -> None:
        """Two UUIDv7s of the same millisecond differ in the short ID.

        The leading digits of a UUIDv7 are its creation time: two stations
        set up together would share them.
        """
        first = uuid.UUID("01938a6e-7b2c-7d4e-8f00-0123456789ab")
        second = uuid.UUID("01938a6e-7b2c-7d4e-8f00-fedcba987654")

        assert short_station_id(first) != short_station_id(second)

    def test_rename_keeps_the_id(self) -> None:
        """A new name starts a new folder that ends in the same ID."""
        before = station_folder("Garten", STATION_ID)
        after = station_folder("Obstwiese", STATION_ID)

        assert before != after
        assert before.endswith("-0123456789ab")
        assert after.endswith("-0123456789ab")

    def test_name_with_nothing_to_slug_gives_the_id_alone(self) -> None:
        """A folder never starts with a hyphen."""
        assert station_folder("", STATION_ID) == "0123456789ab"
        assert station_folder("!!!", STATION_ID) == "0123456789ab"


@pytest.mark.unit
def test_builds_correct_remote_path() -> None:
    """Test construction of the target cloud path, with the stream (ADR-0040)."""
    dt = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)
    station = station_folder("Test Station", STATION_ID)

    # Base case
    path = build_remote_path(station, "test_profile", "mic_1", dt, "file1.flac", "raw")
    assert path == (
        "silvasonic/test-station-0123456789ab/test-profile-mic_1/raw/2024-01-01/file1.flac"
    )

    # Ensures .flac extension
    path2 = build_remote_path(station, "test_profile", "mic_1", dt, "file2.wav", "processed")
    assert path2 == (
        "silvasonic/test-station-0123456789ab/test-profile-mic_1/processed/2024-01-01/file2.flac"
    )


@pytest.mark.unit
def test_microphone_without_profile_is_filed_as_unprofiled() -> None:
    """``microphones.profile_slug`` is nullable: the hardware ID keeps it apart."""
    dt = datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)

    path = build_remote_path("test-station-0123456789ab", None, "mic_1", dt, "file1.wav", "raw")

    assert path == (
        "silvasonic/test-station-0123456789ab/unprofiled-mic_1/raw/2024-01-01/file1.flac"
    )
