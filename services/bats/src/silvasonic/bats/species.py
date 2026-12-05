"""Register the bat model's species (ADR-0033).

The model reports a class by its scientific name. The first time a species is
detected a ``species`` row of the label set ``LABEL_SET`` is inserted with the
names below; an existing row
(curated names, descriptions, the ``watched`` flag, or the same species
reported earlier by another analyzer) is never touched.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import get_session
from silvasonic.core.schemas.species import species_id
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

ANALYZER = "bats"
#: The model's list of classes as ``species.label_set`` and
#: ``analysis_models.label_set`` name it: the 21 species of BSG-BAT v0.21.
LABEL_SET = "bsg-bat-0-21"

#: English and German common names of the species BSG-BAT v0.21 reports.
COMMON_NAMES: dict[str, dict[str, str]] = {
    "Barbastella barbastellus": {"en": "Western barbastelle", "de": "Mopsfledermaus"},
    "Eptesicus nilssonii": {"en": "Northern bat", "de": "Nordfledermaus"},
    "Eptesicus serotinus": {"en": "Serotine bat", "de": "Breitflügelfledermaus"},
    "Hypsugo savii": {"en": "Savi's pipistrelle", "de": "Alpenfledermaus"},
    "Miniopterus schreibersii": {"en": "Common bent-wing bat", "de": "Langflügelfledermaus"},
    "Myotis alcathoe": {"en": "Alcathoe bat", "de": "Nymphenfledermaus"},
    "Myotis crypticus": {"en": "Cryptic myotis", "de": "Kryptische Fransenfledermaus"},
    "Myotis daubentonii": {"en": "Daubenton's bat", "de": "Wasserfledermaus"},
    "Nyctalus leisleri": {"en": "Lesser noctule", "de": "Kleiner Abendsegler"},
    "Nyctalus noctula": {"en": "Common noctule", "de": "Großer Abendsegler"},
    "Pipistrellus kuhlii": {"en": "Kuhl's pipistrelle", "de": "Weißrandfledermaus"},
    "Pipistrellus nathusii": {"en": "Nathusius' pipistrelle", "de": "Rauhautfledermaus"},
    "Pipistrellus pipistrellus": {"en": "Common pipistrelle", "de": "Zwergfledermaus"},
    "Pipistrellus pygmaeus": {"en": "Soprano pipistrelle", "de": "Mückenfledermaus"},
    "Plecotus auritus": {"en": "Brown long-eared bat", "de": "Braunes Langohr"},
    "Plecotus austriacus": {"en": "Grey long-eared bat", "de": "Graues Langohr"},
    "Rhinolophus euryale": {
        "en": "Mediterranean horseshoe bat",
        "de": "Mittelmeer-Hufeisennase",
    },
    "Rhinolophus ferrumequinum": {"en": "Greater horseshoe bat", "de": "Große Hufeisennase"},
    "Rhinolophus hipposideros": {"en": "Lesser horseshoe bat", "de": "Kleine Hufeisennase"},
    "Tadarida teniotis": {"en": "European free-tailed bat", "de": "Bulldoggfledermaus"},
    "Vespertilio murinus": {"en": "Parti-coloured bat", "de": "Zweifarbfledermaus"},
}


def label_species_id(label: str) -> str:
    """Return the ``species.id`` a label of the model stands for."""
    return species_id(label)


def species_row(label: str) -> dict[str, Any]:
    """Build the ``species`` row for a label of the model."""
    return {
        "id": label_species_id(label),
        "analyzer": ANALYZER,
        "label_set": LABEL_SET,
        "label": label,
        "scientific_name": label,
        "common_names": dict(COMMON_NAMES.get(label, {})),
        "descriptions": {},
        "category": "bat",
        # Every class but ``Background`` is a species, and that one is never stored
        "record_type": "species",
    }


async def ensure_species(session: AsyncSession, labels: Iterable[str]) -> None:
    """Insert a ``species`` row for each label not yet known (ON CONFLICT DO NOTHING)."""
    rows = [species_row(label) for label in sorted(set(labels))]
    if rows:
        await session.execute(insert(Species).values(rows).on_conflict_do_nothing())


async def register_species(labels: Iterable[str]) -> None:
    """Run :func:`ensure_species` in a short transaction of its own.

    Kept apart from the detection insert: the species rows are committed
    before the detections that reference them, and each transaction stays
    short (ADR-0037).
    """
    async with get_session() as session:
        await ensure_species(session, labels)
        await session.commit()
