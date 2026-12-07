"""The classes of a model, as its own label files describe them (ADR-0046).

One :class:`LabelTable` per acoustic model: a :class:`ModelLabel` for each
position of the model's output, and for each one the position of its value
in the range model's output.

*   **BirdNET V2.4** writes one ``<scientific>_<common>`` label per line.  Its
    range model reports the same classes in the same order.  The English
    file is the model's; 37 more, one per language, give the common names in
    the same order (``v24_common_names.sha256``).  A file that is missing or
    does not fit the model's classes is left out, loudly: names never stop
    the worker.
*   **BirdNET+ V3.0** writes a table: scientific and English name, taxon
    group, and common names in 36 languages.  The BNL build adds
    ``record_type`` and ``geo_ix``, the position in its range model's output;
    the 12K build has neither, and its range model has a table of its own,
    matched by ``birdnet_id``.  A class the range model does not know (a sound
    class) has no position there and is never filtered by location.
"""

from __future__ import annotations

import csv
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path

import numpy as np
import structlog
from silvasonic.birdnet.models import BirdnetModel
from silvasonic.birdnet.species import ModelLabel, split_label, v24_label
from silvasonic.core.schemas.species import (
    SpeciesCategory,
    SpeciesRecordType,
    category_of_taxon_group,
)

#: The taxon groups of V3.0's sound classes: no animal, no species.
SOUND_CLASS_GROUPS = frozenset({"Anthropogenic", "Geophony", "Music"})

#: V3.0 has a class for human voices, *Homo sapiens*, a species of its
#: taxonomy.  It is sorted with the human sounds, not counted as an animal:
#: BirdNET's own description gives its purpose as flagging human voices.
HUMAN = "Homo sapiens"

_COMMON_NAME = "common_name_"

#: The position of a class that has none in the range model's output.
NO_GEO_INDEX = -1

_V24_NAMES_PREFIX = "BirdNET_GLOBAL_6K_V2.4_Labels_"
#: Suffixes of V2.4's label files that are no BCP 47 language tag.
_V24_TAGS = {"en_uk": "en-GB", "in": "id"}

log = structlog.get_logger()


class LabelTableError(ValueError):
    """A label file does not describe the model's output as expected."""


@dataclass(frozen=True)
class LabelTable:
    """The classes of an acoustic model, in the order of its output."""

    labels: tuple[ModelLabel, ...]
    #: For each class, its position in the range model's output, or
    #: :data:`NO_GEO_INDEX`.
    geo_index: np.ndarray

    def __post_init__(self) -> None:
        """The two lists describe the same classes."""
        if len(self.geo_index) != len(self.labels):
            msg = f"{len(self.labels)} labels but {len(self.geo_index)} range model positions"
            raise LabelTableError(msg)

    @property
    def names(self) -> list[str]:
        """What a detection stores for each class: ``<scientific>_<common>``."""
        return [label.label for label in self.labels]

    def by_name(self) -> dict[str, ModelLabel]:
        """Each class by the label a detection stores."""
        return {label.label: label for label in self.labels}


def common_names(row: dict[str, str]) -> dict[str, str]:
    """The common names of a V3.0 row by language tag; a locale ``pt_PT`` becomes ``pt-PT``.

    The English name stands under ``en`` also where the language columns lack it.
    """
    names = {"en": row["common_name"]} if row.get("common_name") else {}
    for column, value in row.items():
        if column.startswith(_COMMON_NAME) and value:
            names[column.removeprefix(_COMMON_NAME).replace("_", "-")] = value
    return names


def v30_category(row: dict[str, str]) -> SpeciesCategory:
    """The category of a V3.0 class: from its taxon group, human voices apart."""
    if row["scientific_name"] == HUMAN:
        return "human"
    return category_of_taxon_group(row["taxon_group"]) or "other"


def v30_record_type(row: dict[str, str]) -> SpeciesRecordType:
    """Species or sound class: as the row says, or by the 12K build's taxon group."""
    stated = row.get("record_type")
    if stated in ("species", "sound_class"):
        return stated
    if stated:
        msg = f"unknown record_type {stated!r} for {row['scientific_name']!r}"
        raise LabelTableError(msg)
    return "sound_class" if row["taxon_group"] in SOUND_CLASS_GROUPS else "species"


def v30_label(row: dict[str, str]) -> ModelLabel:
    """Describe one row of a V3.0 label table."""
    return ModelLabel(
        label=f"{row['scientific_name']}_{row['common_name']}",
        scientific_name=row["scientific_name"],
        category=v30_category(row),
        common_names=common_names(row),
        stated_record_type=v30_record_type(row),
    )


def _read_rows(path: Path) -> list[dict[str, str]]:
    """The rows of a V3.0 table, checked to be in the order of the output."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for position, row in enumerate(rows):
        if row.get("ix") != str(position):
            msg = f"{path.name}: row {position} has ix {row.get('ix')!r}"
            raise LabelTableError(msg)
    return rows


def v24_language_tag(file_name: str) -> str:
    """The language tag of a V2.4 label file: ``..._Labels_pt_PT.txt`` is ``pt-PT``."""
    suffix = file_name.removeprefix(_V24_NAMES_PREFIX).removesuffix(".txt")
    return _V24_TAGS.get(suffix, suffix.replace("_", "-"))


def name_pins(resource: str) -> dict[str, str]:
    """The SHA-256 of each label file a package resource in ``sha256sum`` format pins.

    A resource that is missing or malformed (a packaging mistake) costs the
    names, never the model: it is logged, and no file is pinned.
    """
    try:
        text = (resources.files("silvasonic.birdnet") / resource).read_text(encoding="utf-8")
        pins: dict[str, str] = {}
        for line in text.splitlines():
            if line.strip():
                digest, name = line.split(maxsplit=1)
                pins[name.strip()] = digest
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        log.error("birdnet.common_names_skipped", pins=resource, reason=str(exc)[:200])
        return {}
    return pins


def _names_of(path: Path, digest: str, scientific_names: Sequence[str]) -> list[str]:
    """The common names of one label file, one per class, checked against the model."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        msg = "SHA-256 differs from its pin"
        raise LabelTableError(msg)
    lines = [line.strip() for line in data.decode("utf-8").splitlines() if line.strip()]
    if len(lines) != len(scientific_names):
        msg = f"{len(lines)} lines, the model has {len(scientific_names)} classes"
        raise LabelTableError(msg)
    names: list[str] = []
    for position, (line, expected) in enumerate(zip(lines, scientific_names, strict=True)):
        scientific, common = split_label(line)
        if scientific != expected:
            msg = f"line {position + 1} names {scientific!r}, the model {expected!r}"
            raise LabelTableError(msg)
        names.append(common)
    return names


def read_common_names(
    pins: Mapping[str, str], model_dir: Path, scientific_names: Sequence[str]
) -> dict[str, list[str]]:
    """The common names by language tag, one per class in the order of the output.

    A file that is missing is left out with a warning (all of them in one
    line); one that differs from its pin or does not fit the model's classes
    (line count, a scientific name out of place) with an error.
    """
    names: dict[str, list[str]] = {}
    missing: list[str] = []
    for file_name, digest in sorted(pins.items()):
        tag = v24_language_tag(file_name)
        path = model_dir / file_name
        if not path.is_file():
            missing.append(tag)
            continue
        try:
            names[tag] = _names_of(path, digest, scientific_names)
        except (LabelTableError, OSError, UnicodeDecodeError) as exc:
            log.error(
                "birdnet.common_names_skipped", language=tag, file=file_name, reason=str(exc)[:200]
            )
    if missing:
        log.warning("birdnet.common_names_missing", languages=missing, model_dir=str(model_dir))
    return names


def with_common_names(
    labels: Sequence[ModelLabel], names: Mapping[str, Sequence[str]]
) -> tuple[ModelLabel, ...]:
    """Each class with its names in more languages; its own (English) name stays.

    A language file repeats the English name where it has no translation;
    that is no name in the language, so it is left out, and a reader of the
    language gets the English name as for any language without one.
    """
    result: list[ModelLabel] = []
    for i, label in enumerate(labels):
        english = label.common_names.get("en")
        translated = {
            tag: by_class[i]
            for tag, by_class in names.items()
            if by_class[i] and by_class[i] != english
        }
        result.append(replace(label, common_names={**translated, **label.common_names}))
    return tuple(result)


def _geo_ix(row: dict[str, str]) -> int:
    value = row.get("geo_ix", "")
    return int(value) if value else NO_GEO_INDEX


def read_label_table(model: BirdnetModel, model_dir: Path) -> LabelTable:
    """Read the classes of ``model`` from its pinned label files in ``model_dir``.

    Raises:
        LabelTableError: If a table is out of order or names an unknown record type.
    """
    path = model_dir / model.acoustic.labels.name
    if model.labels_format == "lines":
        names = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
        labels = tuple(v24_label(name) for name in names if name)
        if model.common_name_pins is not None:
            scientific = [label.scientific_name for label in labels]
            translated = read_common_names(name_pins(model.common_name_pins), model_dir, scientific)
            labels = with_common_names(labels, translated)
        rows: list[dict[str, str]] = []
    else:
        rows = _read_rows(path)
        labels = tuple(v30_label(row) for row in rows)

    if model.geo_index == "same_order":
        geo_index = np.arange(len(labels))
    elif model.geo_index == "geo_ix":
        geo_index = np.array([_geo_ix(row) for row in rows], dtype=np.int64)
    else:
        geo_rows = _read_rows(model_dir / model.geo.labels.name)
        position = {row["birdnet_id"]: int(row["ix"]) for row in geo_rows}
        geo_index = np.array(
            [position.get(row["birdnet_id"], NO_GEO_INDEX) for row in rows], dtype=np.int64
        )
    return LabelTable(labels=labels, geo_index=geo_index)
