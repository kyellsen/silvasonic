"""Unit tests for species categories (ADR-0046, bug hunt X-09)."""

import pytest
from silvasonic.core.schemas.species import (
    NON_SPECIES_CATEGORIES,
    SPECIES_CATEGORIES,
    category_of_taxon_group,
    is_species,
)


@pytest.mark.unit
class TestCategoryOfTaxonGroup:
    """A model's taxon group decides the category."""

    @pytest.mark.parametrize(
        ("taxon_group", "category"),
        [
            ("Aves", "bird"),
            ("Mammalia", "mammal"),
            ("Chiroptera", "bat"),
            ("Amphibia", "amphibian"),
            ("Reptilia", "reptile"),
            ("Insecta", "insect"),
            ("Arachnida", "arachnid"),
            ("Actinopterygii", "fish"),
            ("Human", "human"),
            ("Environment", "environment"),
        ],
    )
    def test_known_groups(self, taxon_group: str, category: str) -> None:
        assert category_of_taxon_group(taxon_group) == category

    def test_case_and_surrounding_blanks_do_not_matter(self) -> None:
        assert category_of_taxon_group("  aves ") == "bird"
        assert category_of_taxon_group("INSECTA") == "insect"

    def test_unknown_group_has_no_category(self) -> None:
        """The caller decides what to do with a group this code has never seen."""
        assert category_of_taxon_group("Fungi") is None
        assert category_of_taxon_group("") is None

    def test_bats_are_their_own_group(self) -> None:
        """Bats are kept apart from the other mammals (ADR-0046)."""
        assert category_of_taxon_group("Chiroptera") != category_of_taxon_group("Mammalia")
        assert "bat" in SPECIES_CATEGORIES


@pytest.mark.unit
class TestIsSpecies:
    """Sound classes are not species to look up."""

    def test_sound_classes_are_not_species(self) -> None:
        assert not is_species("human")
        assert not is_species("environment")
        assert not is_species("other")

    def test_animal_groups_are_species(self) -> None:
        for category in SPECIES_CATEGORIES - NON_SPECIES_CATEGORIES:
            assert is_species(category), category

    def test_non_species_categories_are_categories(self) -> None:
        assert NON_SPECIES_CATEGORIES < SPECIES_CATEGORIES
