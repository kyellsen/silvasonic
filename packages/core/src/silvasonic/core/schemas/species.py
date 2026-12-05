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

SPECIES_CATEGORIES: frozenset[str] = frozenset(get_args(SpeciesCategory))

#: Categories whose classes are not a species with an article and a picture.
NON_SPECIES_CATEGORIES: frozenset[str] = frozenset({"human", "environment", "other"})

#: Whether a class is a taxon (``species``) or a sound that is none
#: (``sound_class``: an engine, a human voice, a gunshot).  A sound class is
#: not counted as a species.  BirdNET+ V3.0 states it per class
#: (``record_type`` in its label file); for a label set that does not,
#: :func:`record_type_of` derives it from the category.
SpeciesRecordType = Literal["species", "sound_class"]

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

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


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
    """The record type of a class whose label set states none, from its category.

    >>> record_type_of("bird")
    'species'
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
