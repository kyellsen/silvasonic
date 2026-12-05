"""Unit tests for the species rows of the bat model."""

from __future__ import annotations

import pytest
from silvasonic.bats.model import BACKGROUND, LABELS
from silvasonic.bats.species import ANALYZER, COMMON_NAMES, label_species_id, species_row
from silvasonic.core.schemas.species import SpeciesCategory


@pytest.mark.unit
class TestSpeciesRows:
    """Each class of the model has a species row to offer."""

    def test_analyzer_key(self) -> None:
        assert ANALYZER == "bats"

    def test_every_species_has_names(self) -> None:
        """All 21 species, none for ``Background``."""
        species = [label for i, label in enumerate(LABELS) if i != BACKGROUND]
        assert sorted(COMMON_NAMES) == sorted(species)
        assert len(species) == 21

    def test_names_in_english_and_german(self) -> None:
        for label, names in COMMON_NAMES.items():
            assert set(names) == {"en", "de"}, label
            assert all(name.strip() for name in names.values()), label

    def test_species_id_is_the_slug_of_the_scientific_name(self) -> None:
        assert label_species_id("Pipistrellus pipistrellus") == "pipistrellus-pipistrellus"
        assert label_species_id("Myotis daubentonii") == "myotis-daubentonii"

    def test_species_ids_are_unique(self) -> None:
        ids = [label_species_id(label) for label in COMMON_NAMES]
        assert len(set(ids)) == len(ids)

    def test_row(self) -> None:
        row = species_row("Nyctalus noctula")
        assert row == {
            "id": "nyctalus-noctula",
            "analyzer": "bats",
            "label_set": "bsg-bat-0-21",
            "label": "Nyctalus noctula",
            "scientific_name": "Nyctalus noctula",
            "common_names": {"en": "Common noctule", "de": "Großer Abendsegler"},
            "descriptions": {},
            "category": "bat",
            "record_type": "species",
        }

    def test_category_is_a_known_one(self) -> None:
        category: SpeciesCategory = "bat"
        assert species_row("Nyctalus noctula")["category"] == category

    def test_row_does_not_share_the_names_table(self) -> None:
        row = species_row("Nyctalus noctula")
        row["common_names"]["en"] = "changed"
        assert COMMON_NAMES["Nyctalus noctula"]["en"] == "Common noctule"
