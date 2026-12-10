"""Register the classes BirdNET detects as species (ADR-0033, ADR-0046).

A class of a label set becomes a ``species`` row the first time it is
detected; existing rows (curated names, descriptions, the ``watched`` flag)
are never changed, except that a common name in a language the row lacks is
added when a model is loaded (:func:`add_missing_common_names`), from any
model with a class of that scientific name.  The row names the label set it
was made from.

Its ``category`` is the taxon group of the class and comes from the label
set's taxonomy, never from the shape of the label.  BirdNET V2.4 publishes no
taxonomy: its classes are birds, except those listed in
``taxonomy/birdnet_2_4.csv``.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from typing import Any

from silvasonic.core.database.models.species import Species
from silvasonic.core.database.session import get_read_session, get_session
from silvasonic.core.schemas.species import (
    SPECIES_CATEGORIES,
    SpeciesCategory,
    SpeciesRecordType,
    record_type_of,
    species_id,
)
from sqlalchemy import JSON, bindparam, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

ANALYZER = "birdnet"
#: Rows that gain names per write transaction: the station's write lock is
#: held for short slices, never for a whole label set (ADR-0037).
NAMES_PER_TRANSACTION = 250


@dataclass(frozen=True)
class ModelLabel:
    """One class of a label set, as the model's own files describe it."""

    #: What a detection stores: ``"<scientific name>_<English common name>"``.
    label: str
    scientific_name: str
    category: SpeciesCategory
    #: The common name by language tag, as far as the label set gives one.
    common_names: Mapping[str, str] = field(default_factory=dict)
    #: As the label set states it; ``None`` where it states none (V2.4).
    stated_record_type: SpeciesRecordType | None = None

    @property
    def species_id(self) -> str:
        """The ``species.id`` this class stands for."""
        return species_id(self.scientific_name)

    @property
    def record_type(self) -> SpeciesRecordType:
        """Taxon or sound class: as stated, else from the category."""
        return self.stated_record_type or record_type_of(self.category)


def split_label(label: str) -> tuple[str, str]:
    """Split a BirdNET label into scientific and common name (``""`` if absent)."""
    parts = label.split("_")
    return parts[0], parts[1] if len(parts) > 1 else ""


def label_species_id(label: str) -> str:
    """The ``species.id`` a BirdNET label stands for."""
    return species_id(split_label(label)[0])


@cache
def v24_non_birds() -> Mapping[str, SpeciesCategory]:
    """The classes of BirdNET V2.4 that are not birds, by scientific name."""
    table: dict[str, SpeciesCategory] = {}
    source = resources.files("silvasonic.birdnet") / "taxonomy" / "birdnet_2_4.csv"
    for row in csv.DictReader(source.read_text(encoding="utf-8").splitlines()):
        category = row["category"]
        if category not in SPECIES_CATEGORIES:
            msg = f"taxonomy/birdnet_2_4.csv: unknown category {category!r}"
            raise ValueError(msg)
        table[row["scientific_name"]] = category  # ty: ignore[invalid-assignment]
    return table


def v24_label(label: str) -> ModelLabel:
    """Describe a class of BirdNET V2.4 from its label and the taxonomy table."""
    scientific, common = split_label(label)
    return ModelLabel(
        label=label,
        scientific_name=scientific,
        category=v24_non_birds().get(scientific, "bird"),
        common_names={"en": common} if common else {},
    )


def species_row(model_label: ModelLabel, label_set: str) -> dict[str, Any]:
    """Build the minimal ``species`` row for a class of ``label_set``."""
    return {
        "id": model_label.species_id,
        "analyzer": ANALYZER,
        "label_set": label_set,
        "label": model_label.label,
        "scientific_name": model_label.scientific_name,
        "common_names": dict(model_label.common_names),
        "descriptions": {},
        "category": model_label.category,
        "record_type": model_label.record_type,
    }


async def ensure_species(
    session: AsyncSession, labels: Iterable[ModelLabel], label_set: str
) -> None:
    """Insert a ``species`` row for each class not yet known (ON CONFLICT DO NOTHING)."""
    by_id = {model_label.species_id: model_label for model_label in labels}
    rows = [species_row(by_id[key], label_set) for key in sorted(by_id)]
    if rows:
        await session.execute(insert(Species).values(rows).on_conflict_do_nothing())


async def common_names_to_add(
    session: AsyncSession, labels: Iterable[ModelLabel]
) -> dict[str, dict[str, str]]:
    """The names each BirdNET row of a class lacks, by row id; rows that lack none are left out.

    A row is matched by its ``species_id``, the slug of the scientific name,
    whatever label set made it: a station's rows from V2.4 gain V3.0's
    languages when V3.0 loads.  Where two classes of the label set share a
    scientific name, the first one's names count.

    Only reads: run it in a :func:`get_read_session`, which takes no write lock.
    """
    by_id: dict[str, ModelLabel] = {}
    for model_label in labels:
        by_id.setdefault(model_label.species_id, model_label)
    stored = await session.execute(
        select(Species.id, Species.common_names).where(Species.analyzer == ANALYZER)
    )
    missing: dict[str, dict[str, str]] = {}
    for row_id, names in stored.all():
        model_label = by_id.get(row_id)
        if model_label is None:
            continue
        current = names or {}
        lacking = {
            tag: name for tag, name in model_label.common_names.items() if tag not in current
        }
        if lacking:
            missing[row_id] = lacking
    return missing


async def write_common_names(session: AsyncSession, names: Mapping[str, Mapping[str, str]]) -> None:
    """Give each row its names in one statement; a name the row has by now wins.

    The merge is SQLite's ``json_patch(new, stored)``: the stored object is
    the patch, so every key it has stays, curated or written since the read.
    Nothing else of the row is written.
    """
    if not names:
        return
    statement = (
        update(Species)
        .where(Species.id == bindparam("row_id"))
        .values(
            common_names=func.json_patch(
                bindparam("names", type_=JSON), func.coalesce(Species.common_names, "{}")
            )
        )
    )
    # On the connection, so the list runs as one executemany of this
    # statement, not as the ORM's bulk update by primary key
    connection = await session.connection()
    await connection.execute(
        statement, [{"row_id": row_id, "names": dict(added)} for row_id, added in names.items()]
    )


async def add_missing_common_names(labels: Iterable[ModelLabel]) -> int:
    """Add to each BirdNET row of a class the common names of languages it lacks.

    Reads without the write lock; writes only the rows that gain a name, in
    transactions of :data:`NAMES_PER_TRANSACTION` rows, so a second run
    opens no write transaction at all.

    Returns:
        The number of rows that gained a name.
    """
    async with get_read_session() as session:
        missing = sorted((await common_names_to_add(session, labels)).items())
    for start in range(0, len(missing), NAMES_PER_TRANSACTION):
        async with get_session() as session:
            await write_common_names(session, dict(missing[start : start + NAMES_PER_TRANSACTION]))
            await session.commit()
    return len(missing)


async def register_species(labels: Iterable[ModelLabel], label_set: str) -> None:
    """Run :func:`ensure_species` in a short transaction of its own.

    Kept apart from the detection insert: the species rows are committed
    before the detections that reference them, and each transaction stays
    short (ADR-0037).
    """
    async with get_session() as session:
        await ensure_species(session, labels, label_set)
        await session.commit()
