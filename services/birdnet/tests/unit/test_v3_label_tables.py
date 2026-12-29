"""Every class of every pinned BirdNET+ V3.0 build arrives in its category (R1, R2, R7).

Committed fixtures under ``tests/fixtures/label_tables/`` hold every non-bird
class of each pinned label table along with its SHA-256, pinned bird (``Aves``)
class count, origin/licence line and reviewed list of non-bat Mammalia genera.
Without the real model CSVs, this test walks every non-bird row of each build's
fixture and validates the ``Aves`` path on a representative bird row combined
with the pinned ``bird_count``; when the real label CSVs exist in the BirdNET
model directory, :meth:`TestV3LabelTableFixtures.test_fixture_matches_real_label_file_when_present`
compares every row (birds and non-birds) against the fixtures.

*   Every build in :data:`silvasonic.birdnet.models.MODELS` must have a fixture
    matching its pinned label SHA-256.
*   Every class resolves to a contract category (never ``other``), a
    ``record_type`` equal to ``record_type_of(category)``, a non-empty display
    name, a valid ``species_id`` slug and a place in the web interface.
*   Every Mammalia genus (except *Homo sapiens*) must be either in
    :data:`CHIROPTERA_GENERA` or in the fixture's reviewed list of other
    mammals, so a new bat cannot slip in as ``mammal``.
"""

from __future__ import annotations

import csv
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from silvasonic.birdnet.labels import HUMAN, read_label_table, v30_label
from silvasonic.birdnet.models import MODELS, BirdnetModel
from silvasonic.core.paths import models_dir
from silvasonic.core.schemas.analysis_models import sha256_of_file
from silvasonic.core.schemas.species import (
    CATEGORY_VALIDATIONS,
    CHIROPTERA_GENERA,
    SPECIES_CATEGORIES,
    genus_of,
    record_type_of,
    validation_of,
)

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "label_tables"
REPO_ROOT = Path(__file__).resolve().parents[4]
SLUG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")

#: Expected class counts per category and build (milestone v0.16.0 Phase 4, R2).
EXPECTED_COUNTS: dict[str, dict[str, int]] = {
    "birdnet-plus-3.0-12k": {
        "bird": 9788,
        "insect": 802,
        "amphibian": 649,
        "mammal": 382,
        "bat": 36,
        "human": 1,
        "fish": 35,
        "reptile": 15,
        "arachnid": 1,
        "environment": 16,
    },
    "birdnet-plus-3.0-12k-fp16": {
        "bird": 9788,
        "insect": 802,
        "amphibian": 649,
        "mammal": 382,
        "bat": 36,
        "human": 1,
        "fish": 35,
        "reptile": 15,
        "arachnid": 1,
        "environment": 16,
    },
    "birdnet-plus-3.0-10k-bnl": {
        "bird": 8984,
        "amphibian": 422,
        "insect": 329,
        "mammal": 291,
        "bat": 21,
        "human": 1,
        "environment": 16,
    },
}


def _load_fixtures_by_sha256() -> dict[str, dict[str, Any]]:
    fixtures: dict[str, dict[str, Any]] = {}
    for path in sorted(FIXTURE_DIR.glob("*.json")):
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        sha = data["sha256"]
        assert sha not in fixtures, f"duplicate fixture for sha256 {sha}"
        fixtures[sha] = data
    return fixtures


def _fixture_for_sha256(sha256: str, fixtures: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if sha256 not in fixtures:
        msg = f"no label-table fixture found for pinned label SHA-256 {sha256}"
        raise AssertionError(msg)
    return fixtures[sha256]


def _check_mammal_genera(
    non_birds: list[dict[str, Any]],
    reviewed_other_mammals: frozenset[str],
) -> None:
    overlap = CHIROPTERA_GENERA & reviewed_other_mammals
    assert not overlap, f"genera listed as both bat and non-bat mammal: {sorted(overlap)}"
    unknown: list[str] = []
    for entry in non_birds:
        if entry["taxon_group"] != "Mammalia" or entry["scientific_name"] == HUMAN:
            continue
        genus = genus_of(entry["scientific_name"])
        if genus not in CHIROPTERA_GENERA and genus not in reviewed_other_mammals:
            unknown.append(f"{entry['scientific_name']} (genus {genus!r})")
    assert not unknown, (
        "unreviewed Mammalia genus (add to CHIROPTERA_GENERA if a bat, or to the "
        f"fixture's reviewed_non_bat_mammal_genera otherwise): {unknown}"
    )


def _display_name(common_names: dict[str, str], scientific_name: str, lang: str) -> str:
    """Common name in ``lang``, else English, else scientific name."""
    return common_names.get(lang) or common_names.get("en") or scientific_name


def _interface_categories() -> tuple[dict[str, str], dict[str, str], frozenset[str]]:
    en = json.loads((REPO_ROOT / "web" / "messages" / "en.json").read_text(encoding="utf-8"))
    de = json.loads((REPO_ROOT / "web" / "messages" / "de.json").read_text(encoding="utf-8"))
    icons_src = (REPO_ROOT / "web" / "src" / "lib" / "species" / "category-icon.ts").read_text(
        encoding="utf-8"
    )
    match = re.search(
        r"export\s+const\s+CATEGORY_ICONS\s*=\s*\{(?P<body>[^}]*)\}",
        icons_src,
        flags=re.DOTALL,
    )
    assert match is not None, "CATEGORY_ICONS block not found in category-icon.ts"
    body_no_comments = re.sub(r"//[^\n]*|/\*.*?\*/", "", match.group("body"), flags=re.DOTALL)
    icon_keys = frozenset(re.findall(r"(?m)^\s*([a-z_]+)\s*:", body_no_comments))
    return en, de, icon_keys


@pytest.mark.unit
class TestV3LabelTableFixtures:
    """Every class of every build in ``MODELS`` is accounted for and verified."""

    def test_every_model_in_models_has_a_fixture_by_sha256(self) -> None:
        fixtures = _load_fixtures_by_sha256()
        for key, model in MODELS.items():
            fixture = _fixture_for_sha256(model.acoustic.labels.sha256, fixtures)
            assert fixture["label_file"] == model.acoustic.labels.name, key
            assert "Zenodo" in fixture["origin"] and "24362980" in fixture["origin"], key
            assert "Apache-2.0" in fixture["license"], key
            assert isinstance(fixture["bird_count"], int) and fixture["bird_count"] > 0, key

    def test_missing_fixture_sha256_fails(self) -> None:
        fixtures = _load_fixtures_by_sha256()
        with pytest.raises(AssertionError, match="no label-table fixture found"):
            _fixture_for_sha256("0" * 64, fixtures)

    def test_unreviewed_mammal_genus_fails(self) -> None:
        synthetic = [
            {
                "ix": 1,
                "scientific_name": "Pipistrellus pipistrellus",
                "common_name": "Common Pipistrelle",
                "taxon_group": "Mammalia",
                "record_type": "species",
                "has_common_name_de": True,
            }
        ]
        with pytest.raises(AssertionError, match="unreviewed Mammalia genus"):
            _check_mammal_genera(synthetic, frozenset({"Vulpes"}))

    @pytest.mark.parametrize(("model_key", "model"), list(MODELS.items()))
    def test_every_class_of_build(self, model_key: str, model: BirdnetModel) -> None:
        fixtures = _load_fixtures_by_sha256()
        fixture = _fixture_for_sha256(model.acoustic.labels.sha256, fixtures)
        non_birds: list[dict[str, Any]] = fixture["non_birds"]
        bird_count: int = fixture["bird_count"]
        total_classes: int = fixture["total_classes"]

        assert len(non_birds) + bird_count == total_classes
        indices = [entry["ix"] for entry in non_birds]
        assert len(set(indices)) == len(indices)
        assert all(0 <= ix < total_classes for ix in indices)

        reviewed_other_mammals = frozenset(fixture["reviewed_non_bat_mammal_genera"])
        _check_mammal_genera(non_birds, reviewed_other_mammals)

        counts: Counter[str] = Counter()
        # Representative Aves row validates the bird classification path for all bird_count rows.
        bird_sample = v30_label(
            {
                "scientific_name": "Turdus merula",
                "common_name": "Common Blackbird",
                "taxon_group": "Aves",
                "record_type": "species" if model.geo_index == "geo_ix" else "",
                "common_name_de": "Amsel",
            }
        )
        assert bird_sample.category == "bird"
        assert bird_sample.record_type == record_type_of("bird") == "species"
        assert _display_name(dict(bird_sample.common_names), bird_sample.scientific_name, "de")
        assert _display_name(dict(bird_sample.common_names), bird_sample.scientific_name, "en")
        counts["bird"] = bird_count

        sound_and_human_without_de: list[str] = []
        for entry in non_birds:
            row = {
                "scientific_name": entry["scientific_name"],
                "common_name": entry["common_name"],
                "taxon_group": entry["taxon_group"],
                "record_type": entry["record_type"],
            }
            if entry["has_common_name_de"]:
                row["common_name_de"] = f"DE:{entry['common_name']}"

            label = v30_label(row)
            assert label.category in SPECIES_CATEGORIES, entry
            assert label.category != "other", entry
            assert label.record_type == record_type_of(label.category), entry
            assert SLUG_RE.match(label.species_id), (entry, label.species_id)
            assert len(label.species_id) <= 100, label.species_id

            names = dict(label.common_names)
            for lang in ("en", "de", "fr"):
                shown = _display_name(names, label.scientific_name, lang)
                assert shown.strip(), (entry, lang)
            if entry["has_common_name_de"]:
                assert _display_name(names, label.scientific_name, "de").startswith("DE:"), entry

            if label.record_type == "sound_class" and not entry["has_common_name_de"]:
                sound_and_human_without_de.append(entry["scientific_name"])

            counts[label.category] += 1

        assert sound_and_human_without_de == [], (
            f"sound classes / human missing German common name: {sound_and_human_without_de}"
        )
        assert dict(counts) == EXPECTED_COUNTS[model_key]
        assert sum(counts.values()) == total_classes

        en_messages, de_messages, icon_keys = _interface_categories()
        for category in counts:
            assert validation_of(category) in CATEGORY_VALIDATIONS
            assert f"species_category_{category}" in en_messages
            assert f"species_category_{category}" in de_messages
            assert f"discover_group_{category}" in en_messages
            assert f"discover_group_{category}" in de_messages
            assert category in icon_keys

    @pytest.mark.parametrize(("model_key", "model"), list(MODELS.items()))
    def test_fixture_matches_real_label_file_when_present(
        self, model_key: str, model: BirdnetModel
    ) -> None:
        """Compare fixture against the real pinned CSV when present in the model directory."""
        directory = models_dir("birdnet")
        csv_path = directory / model.acoustic.labels.name
        if not csv_path.is_file():
            pytest.skip(f"real label file not present at {csv_path}")

        assert sha256_of_file(csv_path) == model.acoustic.labels.sha256, model_key
        fixtures = _load_fixtures_by_sha256()
        fixture = _fixture_for_sha256(model.acoustic.labels.sha256, fixtures)

        with csv_path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))

        assert len(rows) == fixture["total_classes"]
        bird_rows = [row for row in rows if row["taxon_group"] == "Aves"]
        non_bird_rows = [row for row in rows if row["taxon_group"] != "Aves"]
        assert len(bird_rows) == fixture["bird_count"]

        extracted = [
            {
                "ix": int(row["ix"]),
                "scientific_name": row["scientific_name"],
                "common_name": row["common_name"],
                "taxon_group": row["taxon_group"],
                "record_type": row.get("record_type", ""),
                "has_common_name_de": bool(row.get("common_name_de", "").strip()),
            }
            for row in non_bird_rows
        ]
        assert extracted == fixture["non_birds"]

        # If the geo label table is also present, read the full label table end to end.
        geo_path = directory / model.geo.labels.name
        if geo_path.is_file():
            table = read_label_table(model, directory)
            assert len(table.labels) == fixture["total_classes"]
            for label in table.labels:
                assert label.category in SPECIES_CATEGORIES
                assert label.category != "other"
                assert label.record_type == record_type_of(label.category)
                if label.record_type == "sound_class":
                    assert label.common_names.get("de", "").strip(), label.scientific_name
