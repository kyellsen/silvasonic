"""The classes of a model, read from its own label files (ADR-0046).

``tests/fixtures/labels/`` holds extracts of BirdNET+ V3.0's tables under
their real names and with their real columns: robin, human, blackbird and
one sound class of each taxon group, renumbered from 0.  The 14K range
model's extract lists the three species in another order, as the real table
does.
"""

from __future__ import annotations

import csv
from pathlib import Path

import numpy as np
import pytest
from silvasonic.birdnet.labels import (
    NO_GEO_INDEX,
    LabelTable,
    LabelTableError,
    common_names,
    read_label_table,
    v30_category,
    v30_record_type,
)
from silvasonic.birdnet.models import (
    BIRDNET_PLUS_V3_0_10K_BNL,
    BIRDNET_PLUS_V3_0_12K,
    BirdnetModel,
)
from silvasonic.birdnet.species import ModelLabel

FIXTURES = Path(__file__).parent.parent / "fixtures" / "labels"

ROBIN = "Erithacus rubecula_European Robin"
HUMAN = "Homo sapiens_Human"
BLACKBIRD = "Turdus merula_Common Blackbird"
SOUND_CLASSES = ["Gun_Gun", "Fire_Fire", "Music_Music"]


def _copy_with(tmp_path: Path, name: str, change: dict[int, dict[str, str]]) -> Path:
    """A copy of a fixture table in ``tmp_path`` with some cells changed, by row."""
    with (FIXTURES / name).open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    for position, cells in change.items():
        rows[position].update(cells)
    with (tmp_path / name).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return tmp_path


@pytest.mark.unit
class TestV30Classes:
    """Both V3.0 builds describe the same classes; only the range model's index differs."""

    @pytest.mark.parametrize("model", [BIRDNET_PLUS_V3_0_12K, BIRDNET_PLUS_V3_0_10K_BNL])
    def test_labels_in_the_order_of_the_output(self, model: BirdnetModel) -> None:
        """Position i of the table is output i of the model."""
        table = read_label_table(model, FIXTURES)
        assert table.names == [ROBIN, HUMAN, BLACKBIRD, *SOUND_CLASSES]

    @pytest.mark.parametrize("model", [BIRDNET_PLUS_V3_0_12K, BIRDNET_PLUS_V3_0_10K_BNL])
    def test_categories_and_record_types(self, model: BirdnetModel) -> None:
        """Birds are birds, the human voice is human, sound classes are no species."""
        table = read_label_table(model, FIXTURES)
        assert [label.category for label in table.labels] == [
            "bird",
            "human",
            "bird",
            "environment",
            "environment",
            "environment",
        ]
        assert [label.record_type for label in table.labels] == [
            "species",
            "sound_class",
            "species",
            "sound_class",
            "sound_class",
            "sound_class",
        ]

    def test_12k_finds_the_range_model_position_by_birdnet_id(self) -> None:
        """The 12K build's range model has a table of its own, in another order.

        Robin, human and blackbird are at 2, 0 and 1 there; the sound classes
        are not in it and are never filtered by place.
        """
        table = read_label_table(BIRDNET_PLUS_V3_0_12K, FIXTURES)
        assert table.geo_index.tolist() == [2, 0, 1, -1, -1, -1]

    def test_bnl_states_the_range_model_position(self) -> None:
        """The BNL build writes ``geo_ix`` into its own table; empty for a sound class."""
        table = read_label_table(BIRDNET_PLUS_V3_0_10K_BNL, FIXTURES)
        assert table.geo_index.tolist() == [3504, 4462, 9646, -1, -1, -1]

    def test_common_names_in_every_language_of_the_table(self) -> None:
        """36 languages for the blackbird, tagged ``pt-PT`` and ``zh-CN``, not ``pt_PT``."""
        blackbird = read_label_table(BIRDNET_PLUS_V3_0_12K, FIXTURES).by_name()[BLACKBIRD]
        names = blackbird.common_names
        assert len(names) == 36
        assert names["en"] == "Common Blackbird"
        assert names["de"] == "Amsel"
        assert names["pt-PT"] == "Melro"
        assert names["zh-CN"] == "欧乌鸫"
        assert not any("_" in tag for tag in names)

    def test_a_missing_name_is_left_out(self) -> None:
        """The human has no Portuguese (Portugal) name: the tag is absent, not empty."""
        human = read_label_table(BIRDNET_PLUS_V3_0_12K, FIXTURES).by_name()[HUMAN]
        assert "pt-PT" not in human.common_names
        assert len(human.common_names) == 31

    def test_a_table_out_of_order_is_refused(self, tmp_path: Path) -> None:
        """A row whose ``ix`` is not its position would name the wrong class."""
        name = BIRDNET_PLUS_V3_0_12K.acoustic.labels.name
        model_dir = _copy_with(tmp_path, name, {0: {"ix": "1"}, 1: {"ix": "0"}})
        with pytest.raises(LabelTableError, match="row 0 has ix '1'"):
            read_label_table(BIRDNET_PLUS_V3_0_12K, model_dir)

    def test_an_unknown_record_type_is_refused(self, tmp_path: Path) -> None:
        """A record type the schema has no value for stops the table, it is not guessed."""
        name = BIRDNET_PLUS_V3_0_10K_BNL.acoustic.labels.name
        model_dir = _copy_with(tmp_path, name, {3: {"record_type": "noise"}})
        with pytest.raises(LabelTableError, match="unknown record_type 'noise'"):
            read_label_table(BIRDNET_PLUS_V3_0_10K_BNL, model_dir)


@pytest.mark.unit
class TestV30Rows:
    """One row at a time."""

    def test_contradicting_stated_record_type_is_refused(self) -> None:
        """A stated record_type that contradicts the category's record_type is refused (D2)."""
        sound_as_species = {
            "scientific_name": "Gun",
            "taxon_group": "Anthropogenic",
            "record_type": "species",
        }
        with pytest.raises(LabelTableError, match="contradicts"):
            v30_record_type(sound_as_species)

        animal_as_sound = {
            "scientific_name": "Acheta domesticus",
            "taxon_group": "Insecta",
            "record_type": "sound_class",
        }
        with pytest.raises(LabelTableError, match="contradicts"):
            v30_record_type(animal_as_sound)

    def test_human_is_sound_class_even_when_table_states_species(self) -> None:
        """*Homo sapiens* is always a sound class, whether record_type is absent or 'species'."""
        assert (
            v30_record_type({"scientific_name": "Homo sapiens", "taxon_group": "Mammalia"})
            == "sound_class"
        )
        assert (
            v30_record_type(
                {
                    "scientific_name": "Homo sapiens",
                    "taxon_group": "Mammalia",
                    "record_type": "species",
                }
            )
            == "sound_class"
        )
        assert (
            v30_record_type(
                {
                    "scientific_name": "Homo sapiens",
                    "taxon_group": "Mammalia",
                    "record_type": "sound_class",
                }
            )
            == "sound_class"
        )
        with pytest.raises(LabelTableError, match="unknown record_type"):
            v30_record_type(
                {
                    "scientific_name": "Homo sapiens",
                    "taxon_group": "Mammalia",
                    "record_type": "noise",
                }
            )

    @pytest.mark.parametrize(
        ("group", "expected"),
        [("Anthropogenic", "sound_class"), ("Geophony", "sound_class"), ("Music", "sound_class")],
    )
    def test_without_a_record_type_the_group_decides(self, group: str, expected: str) -> None:
        """The 12K table states none: a sound-class group makes a sound class."""
        assert v30_record_type({"scientific_name": "X", "taxon_group": group}) == expected

    def test_an_animal_without_a_record_type_is_a_species(self) -> None:
        """Every other group is a species."""
        assert v30_record_type({"scientific_name": "X", "taxon_group": "Insecta"}) == "species"

    def test_an_unknown_group_is_refused(self) -> None:
        """A taxon group this code does not know raises LabelTableError naming the group (D3)."""
        with pytest.raises(LabelTableError, match="Fungi"):
            v30_category({"scientific_name": "Amanita muscaria", "taxon_group": "Fungi"})

    def test_mammalia_bat_genus_is_bat_never_by_word_bat(self) -> None:
        """Chiroptera genera in Mammalia become 'bat'; 'bat' in a name never decides (D1)."""
        assert (
            v30_category(
                {
                    "scientific_name": "Myotis myotis",
                    "common_name": "Greater Mouse-eared Bat",
                    "taxon_group": "Mammalia",
                }
            )
            == "bat"
        )
        assert (
            v30_category(
                {
                    "scientific_name": "Pteropus poliocephalus",
                    "common_name": "Grey-headed Flying Fox",
                    "taxon_group": "Mammalia",
                }
            )
            == "bat"
        )
        assert (
            v30_category(
                {
                    "scientific_name": "Vombatus ursinus",
                    "common_name": "Bare-nosed Wombat",
                    "taxon_group": "Mammalia",
                }
            )
            == "mammal"
        )
        assert (
            v30_category(
                {
                    "scientific_name": "Falco rufigularis",
                    "common_name": "Bat Falcon",
                    "taxon_group": "Aves",
                }
            )
            == "bird"
        )

    def test_human_is_human_whatever_the_group(self) -> None:
        """*Homo sapiens* is a mammal in the table, and a human voice in the app."""
        row = {"scientific_name": "Homo sapiens", "taxon_group": "Mammalia"}
        assert v30_category(row) == "human"

    def test_english_from_common_name_where_no_column_has_it(self) -> None:
        """``common_name`` stands under ``en`` also without a ``common_name_en`` column."""
        assert common_names({"common_name": "Gun", "common_name_de": "Feuerwaffe"}) == {
            "en": "Gun",
            "de": "Feuerwaffe",
        }


@pytest.mark.unit
class TestLabelTable:
    """The table keeps its two lists the same length."""

    def test_lists_of_different_length_are_refused(self) -> None:
        """A range model position for every class, no more, no less."""
        label = ModelLabel(label="A_a", scientific_name="A", category="bird")
        with pytest.raises(LabelTableError, match="1 labels but 2"):
            LabelTable(labels=(label,), geo_index=np.array([0, NO_GEO_INDEX]))
