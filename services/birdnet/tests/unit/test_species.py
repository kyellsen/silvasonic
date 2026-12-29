"""BirdNET classes become species rows (ADR-0033, ADR-0046)."""

import pytest
from silvasonic.birdnet.species import (
    ModelLabel,
    label_species_id,
    species_row,
    split_label,
)

LABEL_SET = "birdnet-plus-3-0-global-12k"


@pytest.mark.unit
class TestLabelParsing:
    """A BirdNET label is ``<scientific name>_<common name>``."""

    def test_split_label(self) -> None:
        assert split_label("Turdus merula_Common Blackbird") == (
            "Turdus merula",
            "Common Blackbird",
        )

    def test_split_label_without_common_name(self) -> None:
        assert split_label("Noise") == ("Noise", "")

    def test_species_id_is_slug_of_scientific_name(self) -> None:
        assert label_species_id("Turdus merula_Common Blackbird") == "turdus-merula"

    def test_species_id_collapses_non_alphanumerics(self) -> None:
        assert label_species_id("Human vocal_Human vocal") == "human-vocal"
        assert label_species_id("Poecile  (atricapillus)_Chickadee") == "poecile-atricapillus"


@pytest.mark.unit
class TestSpeciesRow:
    """The minimal row inserted the first time a class is detected."""

    def test_bird_row(self) -> None:
        blackbird = ModelLabel(
            label="Turdus merula_Common Blackbird",
            scientific_name="Turdus merula",
            category="bird",
            common_names={"en": "Common Blackbird"},
            stated_record_type="species",
        )
        assert species_row(blackbird, LABEL_SET) == {
            "id": "turdus-merula",
            "analyzer": "birdnet",
            "label_set": LABEL_SET,
            "label": "Turdus merula_Common Blackbird",
            "scientific_name": "Turdus merula",
            "common_names": {"en": "Common Blackbird"},
            "descriptions": {},
            "category": "bird",
            "record_type": "species",
        }

    def test_environment_without_stated_record_type_is_a_sound_class(self) -> None:
        """A class of a non-species category without a stated record_type is a sound class."""
        engine = ModelLabel(
            label="Engine_Engine",
            scientific_name="Engine",
            category="environment",
            common_names={"en": "Engine"},
        )
        assert species_row(engine, LABEL_SET)["record_type"] == "sound_class"

    def test_contradicting_stated_record_type_is_refused(self) -> None:
        """A class's record_type always equals record_type_of(category) (D2)."""
        with pytest.raises(ValueError, match="contradicts"):
            ModelLabel(
                label="Strix aluco_Tawny Owl (call)",
                scientific_name="Strix aluco",
                category="other",
                stated_record_type="species",
            )
        with pytest.raises(ValueError, match="contradicts"):
            ModelLabel(
                label="Homo sapiens_Human",
                scientific_name="Homo sapiens",
                category="human",
                stated_record_type="species",
            )

    def test_row_takes_every_language_and_the_group_of_the_class(self) -> None:
        """A label set with a taxonomy of its own fills the row from it."""
        frog = ModelLabel(
            label="Hyla arborea_European Tree Frog",
            scientific_name="Hyla arborea",
            category="amphibian",
            common_names={"en": "European Tree Frog", "de": "Europäischer Laubfrosch"},
        )

        row = species_row(frog, LABEL_SET)

        assert row["id"] == "hyla-arborea"
        assert row["label_set"] == LABEL_SET
        assert row["category"] == "amphibian"
        assert row["common_names"] == {
            "en": "European Tree Frog",
            "de": "Europäischer Laubfrosch",
        }
