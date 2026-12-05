"""BirdNET classes become species rows (ADR-0033, ADR-0046)."""

import pytest
from silvasonic.birdnet.species import (
    ModelLabel,
    label_species_id,
    species_row,
    split_label,
    v24_label,
    v24_non_birds,
)
from silvasonic.core.schemas.species import SPECIES_CATEGORIES

LABEL_SET = "birdnet-2-4"


@pytest.mark.unit
class TestLabelParsing:
    """A BirdNET label is ``<scientific name>_<common name>``."""

    def test_split_label(self) -> None:
        assert split_label("Turdus merula_Eurasian Blackbird") == (
            "Turdus merula",
            "Eurasian Blackbird",
        )

    def test_split_label_without_common_name(self) -> None:
        assert split_label("Noise") == ("Noise", "")

    def test_species_id_is_slug_of_scientific_name(self) -> None:
        assert label_species_id("Turdus merula_Eurasian Blackbird") == "turdus-merula"

    def test_species_id_collapses_non_alphanumerics(self) -> None:
        assert label_species_id("Human vocal_Human vocal") == "human-vocal"
        assert label_species_id("Poecile  (atricapillus)_Chickadee") == "poecile-atricapillus"


@pytest.mark.unit
class TestV24Taxonomy:
    """The category is the class's taxon group, not the shape of its label (X-09)."""

    def test_bird(self) -> None:
        assert v24_label("Turdus merula_Eurasian Blackbird").category == "bird"

    def test_species_named_twice_keeps_its_group(self) -> None:
        """A cricket whose label repeats the scientific name is an insect, not a sound class."""
        assert v24_label("Gryllus assimilis_Gryllus assimilis").category == "insect"
        assert v24_label("Miogryllus saussurei_Miogryllus saussurei").category == "insect"

    def test_sound_classes(self) -> None:
        assert v24_label("Engine_Engine").category == "environment"
        assert v24_label("Noise_Noise").category == "environment"
        assert v24_label("Human vocal_Human vocal").category == "human"
        assert v24_label("Dog_Dog").category == "mammal"

    def test_class_missing_from_the_table_is_a_bird(self) -> None:
        """V2.4 is a bird model: the table lists the exceptions."""
        assert v24_label("Nomen nescio_Unlisted").category == "bird"

    def test_table_holds_known_categories_only(self) -> None:
        table = v24_non_birds()
        assert table, "the taxonomy table is empty"
        assert set(table.values()) <= SPECIES_CATEGORIES
        assert "bird" not in table.values(), "the table lists what is not a bird"

    def test_names_come_from_the_label(self) -> None:
        robin = v24_label("Erithacus rubecula_European Robin")
        assert robin.scientific_name == "Erithacus rubecula"
        assert robin.common_names == {"en": "European Robin"}
        assert robin.species_id == "erithacus-rubecula"
        assert v24_label("Noise").common_names == {}


@pytest.mark.unit
class TestSpeciesRow:
    """The minimal row inserted the first time a class is detected."""

    def test_bird_row(self) -> None:
        assert species_row(v24_label("Turdus merula_Eurasian Blackbird"), LABEL_SET) == {
            "id": "turdus-merula",
            "analyzer": "birdnet",
            "label_set": LABEL_SET,
            "label": "Turdus merula_Eurasian Blackbird",
            "scientific_name": "Turdus merula",
            "common_names": {"en": "Eurasian Blackbird"},
            "descriptions": {},
            "category": "bird",
            "record_type": "species",
        }

    def test_v24_engine_is_a_sound_class(self) -> None:
        """V2.4 states no record type: a class of a non-species category is a sound class."""
        assert species_row(v24_label("Engine_Engine"), LABEL_SET)["record_type"] == "sound_class"

    def test_stated_record_type_wins_over_the_category(self) -> None:
        """A label set that says what a class is (V3.0 ``record_type``) is taken at its word."""
        call = ModelLabel(
            label="Strix aluco_Tawny Owl (call)",
            scientific_name="Strix aluco",
            category="other",
            stated_record_type="species",
        )

        assert species_row(call, "birdnet-plus-3-0")["record_type"] == "species"

    def test_row_takes_every_language_and_the_group_of_the_class(self) -> None:
        """A label set with a taxonomy of its own fills the row from it."""
        frog = ModelLabel(
            label="Hyla arborea_European Tree Frog",
            scientific_name="Hyla arborea",
            category="amphibian",
            common_names={"en": "European Tree Frog", "de": "Europäischer Laubfrosch"},
        )

        row = species_row(frog, "birdnet-plus-3-0")

        assert row["id"] == "hyla-arborea"
        assert row["label_set"] == "birdnet-plus-3-0"
        assert row["category"] == "amphibian"
        assert row["common_names"] == {
            "en": "European Tree Frog",
            "de": "Europäischer Laubfrosch",
        }
