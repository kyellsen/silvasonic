"""Unit tests for species categories (ADR-0046, bug hunt X-09)."""

import re
from pathlib import Path
from typing import get_args

import pytest
from silvasonic.core.schemas.species import (
    CHIROPTERA_GENERA,
    NON_SPECIES_CATEGORIES,
    SPECIES_CATEGORIES,
    SPECIES_CATEGORY_ORDER,
    CategoryValidation,
    SpeciesCategory,
    category_of_taxon_group,
    genus_of,
    is_species,
    validation_of,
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
class TestChiropteraGenera:
    """Chiroptera genera kept once beside the other taxonomy code (D1)."""

    def test_exact_v3_chiroptera_genera(self) -> None:
        assert (
            frozenset(
                {
                    "Austronomus",
                    "Chalinolobus",
                    "Cnephaeus",
                    "Desmodus",
                    "Eidolon",
                    "Epomophorus",
                    "Epomops",
                    "Eumops",
                    "Gardnerycteris",
                    "Hipposideros",
                    "Hypsignathus",
                    "Mimon",
                    "Myotis",
                    "Neoeptesicus",
                    "Nyctalus",
                    "Peropteryx",
                    "Pteronotus",
                    "Pteropus",
                    "Rhogeessa",
                    "Rhynchonycteris",
                    "Rousettus",
                    "Saccopteryx",
                    "Vespadelus",
                    "Vespertilio",
                }
            )
            == CHIROPTERA_GENERA
        )

    def test_genus_of_extracts_first_token(self) -> None:
        assert genus_of("Myotis myotis") == "Myotis"
        assert genus_of("  Nyctalus noctula  ") == "Nyctalus"
        assert genus_of("Vombatus ursinus") == "Vombatus"
        assert genus_of("Engine") == "Engine"
        assert genus_of("") == ""

    def test_non_bat_mammals_and_partial_prefixes_are_not_in_chiroptera(self) -> None:
        assert "Vombatus" not in CHIROPTERA_GENERA
        assert "Homo" not in CHIROPTERA_GENERA
        assert "Vulpes" not in CHIROPTERA_GENERA
        assert "Myotismock" not in CHIROPTERA_GENERA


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


@pytest.mark.unit
class TestCategoryValidation:
    """Validation level per category (milestone v0.16.0)."""

    def test_every_species_category_has_an_answer(self) -> None:
        """Every value of SpeciesCategory resolves to a declared CategoryValidation."""
        allowed = set(get_args(CategoryValidation))
        assert allowed == {"benchmarked", "validated", "unvalidated"}
        for category in get_args(SpeciesCategory):
            assert validation_of(category) in allowed, category

    def test_bird_is_benchmarked_and_other_groups_are_unvalidated(self) -> None:
        """Only birds carry a cited published accuracy figure in this repository."""
        assert validation_of("bird") == "benchmarked"
        for category in SPECIES_CATEGORIES - {"bird"}:
            assert validation_of(category) == "unvalidated", category

    def test_sound_class_categories_are_unvalidated(self) -> None:
        """Human voices, environmental sounds and other non-species classes are unvalidated."""
        for category in NON_SPECIES_CATEGORIES:
            assert validation_of(category) == "unvalidated", category

    @pytest.mark.parametrize("unknown", ["dragon", "", "BIRD", "fungi"])
    def test_unknown_category_is_unvalidated(self, unknown: str) -> None:
        """A category outside the table falls back to unvalidated."""
        assert validation_of(unknown) == "unvalidated"

    def test_no_category_is_validated_today(self) -> None:
        """Field validation has not been completed for any category yet."""
        for category in get_args(SpeciesCategory):
            assert validation_of(category) != "validated", category

    def test_web_category_validation_matches_core(self) -> None:
        """The Fleet Console's ``CATEGORY_VALIDATION`` table stays in lockstep with Python."""
        repo_root = Path(__file__).resolve().parents[4]
        groups_ts = (repo_root / "web" / "src" / "lib" / "species" / "groups.ts").read_text(
            encoding="utf-8"
        )
        block_match = re.search(
            r"export const CATEGORY_VALIDATION\s*=\s*\{(?P<body>[^}]+)\}\s*as const",
            groups_ts,
            re.DOTALL,
        )
        assert block_match is not None, "CATEGORY_VALIDATION table not found in groups.ts"
        pairs = re.findall(r'(\w+)\s*:\s*"(\w+)"', block_match.group("body"))
        assert [key for key, _ in pairs] == list(SPECIES_CATEGORY_ORDER)
        assert dict(pairs) == {
            category: validation_of(category) for category in SPECIES_CATEGORY_ORDER
        }
