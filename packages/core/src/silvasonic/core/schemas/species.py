"""Species identifiers and categories (ADR-0033, ADR-0046).

A species is addressed by a readable slug of its scientific name, the same on
every station, so detections of many stations merge without a lookup table.

Its ``category`` is the taxon group the interface sorts it under.  It comes
from the taxonomy of the model's label set, never from the shape of a label:
a class named the same in both halves of a label can be a species
(``Gryllus assimilis_Gryllus assimilis``), and a class with a common name can
be a frog (bug hunt X-09).
"""

from __future__ import annotations

import re
from typing import Literal, get_args

#: Open enum: a client must accept a value it does not know.
#:
#: The animal groups follow the class of the species, with one exception:
#: ``bat`` is the order Chiroptera, kept apart from ``mammal`` because bats
#: have their own analyzer and their own place in the interface (ADR-0046).
#: ``human`` and ``environment`` are sound classes that are not a species to
#: look up, such as speech or engines; ``other`` is a class no taxonomy places.
SpeciesCategory = Literal[
    "bird",
    "bat",
    "mammal",
    "amphibian",
    "reptile",
    "fish",
    "insect",
    "arachnid",
    "human",
    "environment",
    "other",
]

SPECIES_CATEGORY_ORDER: tuple[str, ...] = get_args(SpeciesCategory)

SPECIES_CATEGORIES: frozenset[str] = frozenset(SPECIES_CATEGORY_ORDER)

#: Categories whose classes are not a species with an article and a picture.
NON_SPECIES_CATEGORIES: frozenset[str] = frozenset({"human", "environment", "other"})

#: Whether a class is a taxon (``species``) or a sound that is none
#: (``sound_class``: an engine, a human voice, a gunshot).  A sound class is
#: not counted as a species.  :func:`record_type_of` decides the record type
#: from the category; where a label set states one (such as BirdNET+ V3.0
#: BNL), the worker checks it against :func:`record_type_of` (*Homo sapiens*
#: excepted, which is always ``sound_class``).
SpeciesRecordType = Literal["species", "sound_class"]

#: Open enum: how well detections of a category are backed by accuracy evidence
#: (milestone v0.16.0).
#:
#: - ``benchmarked``: the authors of a model a station can run publish an
#:   accuracy figure for the group (cited in this repository).
#: - ``validated``: detections of the group have been checked against
#:   recordings from the field.
#: - ``unvalidated``: neither applies; detections should be treated with caution.
CategoryValidation = Literal["benchmarked", "validated", "unvalidated"]

CATEGORY_VALIDATIONS: frozenset[str] = frozenset(get_args(CategoryValidation))

#: Validation level of each known species category.
#:
#: Every ``benchmarked`` entry names the repository document that cites the
#: published accuracy figure.  No entry is ``validated`` today (field validation
#: is milestone v0.16.0 Phase 6).  Unknown categories default to ``unvalidated``
#: in :func:`validation_of`.
_CATEGORY_VALIDATION: dict[str, CategoryValidation] = {
    # BirdNET+ V3.0 (mAP 0.552 on the WABAD benchmark):
    # docs/adr/0046-permissive-analysis-models.md (§5).
    "bird": "benchmarked",
    # BSG-BAT: docs/development/research/prior_art_2026_11.md (§2.1) and
    # docs/development/research/bsg_bat_check_2026_12.md reference Meramo et al.
    # without citing an accuracy figure; stays unvalidated until a figure is
    # recorded in the repository.
    "bat": "unvalidated",
    "mammal": "unvalidated",
    "amphibian": "unvalidated",
    "reptile": "unvalidated",
    "fish": "unvalidated",
    "insect": "unvalidated",
    "arachnid": "unvalidated",
    "human": "unvalidated",
    "environment": "unvalidated",
    "other": "unvalidated",
}

#: The category of a taxon group as a model's taxonomy names it, lower case.
#: Scientific class names and the English words both occur.
_TAXON_GROUP_CATEGORIES: dict[str, SpeciesCategory] = {
    "aves": "bird",
    "bird": "bird",
    "birds": "bird",
    "chiroptera": "bat",
    "bat": "bat",
    "bats": "bat",
    "mammalia": "mammal",
    "mammal": "mammal",
    "mammals": "mammal",
    "amphibia": "amphibian",
    "amphibian": "amphibian",
    "amphibians": "amphibian",
    "reptilia": "reptile",
    "reptile": "reptile",
    "reptiles": "reptile",
    "actinopterygii": "fish",
    "chondrichthyes": "fish",
    "fish": "fish",
    "fishes": "fish",
    "insecta": "insect",
    "insect": "insect",
    "insects": "insect",
    "arachnida": "arachnid",
    "arachnid": "arachnid",
    "arachnids": "arachnid",
    "human": "human",
    "humans": "human",
    "environment": "environment",
    "environmental": "environment",
    # The groups of BirdNET+ V3.0's sound classes: engines, sirens, fire, music
    "anthropogenic": "environment",
    "geophony": "environment",
    "music": "environment",
}

#: Genera of the order Chiroptera present in BirdNET+ V3.0's Mammalia classes
#: (ADR-0046 §6, milestone v0.16.0 Phase 4).  V3.0's label tables name only
#: the class ``Mammalia``; matching by genus keeps bats apart from other
#: mammals without ever matching the word "bat" in a name.
CHIROPTERA_GENERA: frozenset[str] = frozenset(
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

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def genus_of(scientific_name: str) -> str:
    """Return the genus (first whitespace-separated token) of ``scientific_name``.

    >>> genus_of("Myotis myotis")
    'Myotis'
    >>> genus_of("Engine")
    'Engine'
    >>> genus_of("")
    ''
    """
    parts = scientific_name.strip().split(None, 1)
    return parts[0] if parts else ""


def species_id(scientific_name: str) -> str:
    """Return the species slug: lowercase, runs of non-alphanumerics become ``-``.

    >>> species_id("Turdus merula")
    'turdus-merula'
    """
    return _NON_ALNUM.sub("-", scientific_name.lower()).strip("-")


def is_species(category: str) -> bool:
    """Whether a class of this category is a species: something to look up and picture."""
    return category not in NON_SPECIES_CATEGORIES


def record_type_of(category: str) -> SpeciesRecordType:
    """The canonical record type of a class from its category.

    >>> record_type_of("bird")
    'species'
    >>> record_type_of("human")
    'sound_class'
    >>> record_type_of("environment")
    'sound_class'
    """
    return "species" if is_species(category) else "sound_class"


def category_of_taxon_group(taxon_group: str) -> SpeciesCategory | None:
    """Return the category of a taxon group, ``None`` for one this code does not know.

    >>> category_of_taxon_group("Aves")
    'bird'
    >>> category_of_taxon_group("Fungi") is None
    True
    """
    return _TAXON_GROUP_CATEGORIES.get(taxon_group.strip().lower())


def validation_of(category: str) -> CategoryValidation:
    """Return how well ``category`` is backed, ``'unvalidated'`` if unknown.

    >>> validation_of("bird")
    'benchmarked'
    >>> validation_of("insect")
    'unvalidated'
    >>> validation_of("dragon")
    'unvalidated'
    """
    return _CATEGORY_VALIDATION.get(category, "unvalidated")
