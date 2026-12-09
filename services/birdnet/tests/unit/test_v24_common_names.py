"""Unit tests: BirdNET V2.4's common names in 37 languages (ADR-0046).

V2.4's own label file is English.  BirdNET-Analyzer v2.4.0 publishes one
more file per language, each line ``<scientific>_<common>`` in the order of
the model's output; the image fetches them from a pinned commit and the
worker reads them beside the English one.  A file that is missing or does
not fit the model is left out, loudly, and never stops the worker.

The lines in ``REAL`` are copied from the published German and Portuguese
(Portugal) files; the Portuguese one repeats the English name of the
jackdaw, as the files do where a language has no name.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from silvasonic.birdnet.labels import (
    name_pins,
    read_common_names,
    read_label_table,
    v24_language_tag,
)
from silvasonic.birdnet.models import BIRDNET_V2_4, V24_COMMON_NAMES_COMMIT
from silvasonic.birdnet.species import v24_non_birds
from structlog.testing import capture_logs

SERVICE = Path(__file__).resolve().parents[2]
PREFIX = "BirdNET_GLOBAL_6K_V2.4_Labels_"

ENGLISH = [
    "Turdus merula_Eurasian Blackbird",
    "Erithacus rubecula_European Robin",
    "Strix aluco_Tawny Owl",
    "Corvus monedula_Eurasian Jackdaw",
]
SCIENTIFIC = [line.split("_")[0] for line in ENGLISH]
REAL = {
    "de": ["Turdus merula_Amsel", "Erithacus rubecula_Rotkehlchen", "Strix aluco_Waldkauz",
           "Corvus monedula_Dohle"],
    "pt_PT": ["Turdus merula_Melro", "Erithacus rubecula_Pisco-de-peito-ruivo",
              "Strix aluco_Coruja-do-mato", "Corvus monedula_Eurasian Jackdaw"],
}  # fmt: skip


def _write(directory: Path, suffix: str, lines: Sequence[str]) -> tuple[str, str]:
    """Write a label file; its name and SHA-256, as the pin list holds them."""
    name = f"{PREFIX}{suffix}.txt"
    data = ("\n".join(lines) + "\n").encode("utf-8")
    (directory / name).write_bytes(data)
    return name, hashlib.sha256(data).hexdigest()


def _pins(directory: Path, files: Mapping[str, Sequence[str]]) -> dict[str, str]:
    return dict(_write(directory, suffix, lines) for suffix, lines in files.items())


def _events(logs: list[Any], event: str) -> list[Any]:
    return [e for e in logs if e["event"] == event]


@pytest.mark.unit
class TestLanguageTags:
    """A file's suffix becomes the tag the API matches against Accept-Language."""

    @pytest.mark.parametrize(
        ("suffix", "tag"),
        [("de", "de"), ("pt_PT", "pt-PT"), ("pt_BR", "pt-BR"), ("en_uk", "en-GB"),
         ("in", "id"), ("zh", "zh")],
    )  # fmt: skip
    def test_tag(self, suffix: str, tag: str) -> None:
        assert v24_language_tag(f"{PREFIX}{suffix}.txt") == tag


@pytest.mark.unit
class TestThePins:
    """One list pins the files, for the image build and the worker alike."""

    def test_37_languages_each_with_a_tag_of_its_own(self) -> None:
        pins = name_pins("v24_common_names.sha256")

        assert len(pins) == 37
        assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in pins.values())
        tags = [v24_language_tag(name) for name in pins]
        assert len(set(tags)) == 37
        assert {"de", "en-GB", "pt-PT", "pt-BR", "id"} <= set(tags)

    def test_the_image_fetches_them_from_the_pinned_commit(self) -> None:
        containerfile = (SERVICE / "Containerfile").read_text(encoding="utf-8")

        (commit,) = re.findall(r"ARG BIRDNET_ANALYZER_COMMIT=(\S+)", containerfile)
        assert commit == V24_COMMON_NAMES_COMMIT
        assert "v24_common_names.sha256" in containerfile
        assert "sha256sum --check --strict" in containerfile

    def test_a_stalled_download_fails_the_build_instead_of_hanging_it(self) -> None:
        containerfile = (SERVICE / "Containerfile").read_text(encoding="utf-8")

        curls = re.findall(r"curl -[^\n]*", containerfile)
        assert curls
        for curl in curls:
            assert "--connect-timeout" in curl
            assert "--retry-all-errors" in curl
            assert "--max-time" in curl or "--speed-limit" in curl

    def test_the_image_carries_their_licence_and_attribution(self) -> None:
        containerfile = (SERVICE / "Containerfile").read_text(encoding="utf-8")
        notice = (SERVICE / "notices" / "BirdNET_GLOBAL_6K_V2.4_NOTICE.txt").read_text(
            encoding="utf-8"
        )

        assert "notices/BirdNET_GLOBAL_6K_V2.4_NOTICE.txt /app/models/" in containerfile
        assert "https://creativecommons.org/licenses/by-nc-sa/4.0/" in notice
        assert V24_COMMON_NAMES_COMMIT in notice

    @pytest.mark.parametrize("content", [None, "0123abcd\n", b"\xff\xfe"])
    def test_a_broken_pin_list_costs_the_names_never_the_model(
        self, tmp_path: Path, content: str | bytes | None
    ) -> None:
        """A packaging mistake: the list missing, a line without a name, not UTF-8."""
        if isinstance(content, str):
            (tmp_path / "v24_common_names.sha256").write_text(content, encoding="utf-8")
        elif content is not None:
            (tmp_path / "v24_common_names.sha256").write_bytes(content)
        (tmp_path / BIRDNET_V2_4.acoustic.labels.name).write_text(
            "\n".join(ENGLISH) + "\n", encoding="utf-8"
        )

        v24_non_birds()  # cached before the package's resources are patched away
        with (
            patch("silvasonic.birdnet.labels.resources.files", return_value=tmp_path),
            capture_logs() as logs,
        ):
            assert name_pins("v24_common_names.sha256") == {}
            table = read_label_table(BIRDNET_V2_4, tmp_path)

        assert table.labels[0].common_names == {"en": "Eurasian Blackbird"}
        assert _events(logs, "birdnet.common_names_skipped")

    def test_only_v24_reads_them(self) -> None:
        assert BIRDNET_V2_4.common_name_pins == "v24_common_names.sha256"


@pytest.mark.unit
class TestReading:
    """Each language a list of names in the order of the model's output."""

    def test_real_names_in_the_order_of_the_output(self, tmp_path: Path) -> None:
        pins = _pins(tmp_path, REAL)

        with capture_logs() as logs:
            names = read_common_names(pins, tmp_path, SCIENTIFIC)

        assert names == {
            "de": ["Amsel", "Rotkehlchen", "Waldkauz", "Dohle"],
            "pt-PT": ["Melro", "Pisco-de-peito-ruivo", "Coruja-do-mato", "Eurasian Jackdaw"],
        }  # fmt: skip
        assert [e for e in logs if e["log_level"] in ("warning", "error")] == []

    def test_a_label_table_with_its_english_and_the_other_names(self, tmp_path: Path) -> None:
        (tmp_path / BIRDNET_V2_4.acoustic.labels.name).write_text(
            "\n".join(ENGLISH) + "\n", encoding="utf-8"
        )
        pins = _pins(tmp_path, REAL)

        table = read_label_table_with(tmp_path, pins)

        by_name = table.by_name()
        blackbird = by_name["Turdus merula_Eurasian Blackbird"]
        assert blackbird.common_names == {
            "en": "Eurasian Blackbird",
            "de": "Amsel",
            "pt-PT": "Melro",
        }
        jackdaw = by_name["Corvus monedula_Eurasian Jackdaw"]
        assert jackdaw.common_names == {"en": "Eurasian Jackdaw", "de": "Dohle"}
        assert table.names == ENGLISH, "the labels a detection stores do not change"

    def test_the_english_name_repeated_is_no_translation(self, tmp_path: Path) -> None:
        """Where a language has no name, its file repeats the English one."""
        (tmp_path / BIRDNET_V2_4.acoustic.labels.name).write_text(
            "\n".join(ENGLISH) + "\n", encoding="utf-8"
        )
        pins = _pins(tmp_path, {"in": ENGLISH, "de": REAL["de"]})

        table = read_label_table_with(tmp_path, pins)

        assert table.labels[0].common_names == {"en": "Eurasian Blackbird", "de": "Amsel"}
        assert all("id" not in label.common_names for label in table.labels)


@pytest.mark.unit
class TestAFileThatDoesNotFit:
    """Left out with an error; the other languages and the model stay."""

    @pytest.mark.parametrize(
        ("lines", "reason"),
        [
            (REAL["de"][:3], "3 lines, the model has 4 classes"),
            ([REAL["de"][1], REAL["de"][0], *REAL["de"][2:]], "line 1 names 'Erithacus rubecula'"),
        ],
    )
    def test_line_count_or_order(self, tmp_path: Path, lines: list[str], reason: str) -> None:
        pins = _pins(tmp_path, {"de": lines, "pt_PT": REAL["pt_PT"]})

        with capture_logs() as logs:
            names = read_common_names(pins, tmp_path, SCIENTIFIC)

        assert set(names) == {"pt-PT"}
        (event,) = _events(logs, "birdnet.common_names_skipped")
        assert event["log_level"] == "error"
        assert event["language"] == "de"
        assert reason in event["reason"]

    def test_a_file_that_differs_from_its_pin(self, tmp_path: Path) -> None:
        pins = _pins(tmp_path, REAL)
        german = tmp_path / f"{PREFIX}de.txt"
        german.write_text(german.read_text(encoding="utf-8").replace("Amsel", "Drossel"))

        with capture_logs() as logs:
            names = read_common_names(pins, tmp_path, SCIENTIFIC)

        assert set(names) == {"pt-PT"}
        (event,) = _events(logs, "birdnet.common_names_skipped")
        assert "SHA-256" in event["reason"]

    def test_a_file_that_is_no_utf8(self, tmp_path: Path) -> None:
        data = "\n".join(REAL["de"]).encode("latin-1") + b"\xff\n"
        (tmp_path / f"{PREFIX}de.txt").write_bytes(data)
        pins = {f"{PREFIX}de.txt": hashlib.sha256(data).hexdigest()}

        with capture_logs() as logs:
            assert read_common_names(pins, tmp_path, SCIENTIFIC) == {}

        assert _events(logs, "birdnet.common_names_skipped")

    def test_missing_files_are_one_warning(self, tmp_path: Path) -> None:
        pins = _pins(tmp_path, {"de": REAL["de"]})
        pins[f"{PREFIX}fr.txt"] = "0" * 64
        pins[f"{PREFIX}en_uk.txt"] = "0" * 64

        with capture_logs() as logs:
            names = read_common_names(pins, tmp_path, SCIENTIFIC)

        assert set(names) == {"de"}
        (event,) = _events(logs, "birdnet.common_names_missing")
        assert event["log_level"] == "warning"
        assert event["languages"] == ["en-GB", "fr"]

    def test_without_any_file_the_table_is_english(self, tmp_path: Path) -> None:
        """A model directory without them (an old image) still loads the model."""
        (tmp_path / BIRDNET_V2_4.acoustic.labels.name).write_text(
            "\n".join(ENGLISH) + "\n", encoding="utf-8"
        )

        with capture_logs() as logs:
            table = read_label_table(BIRDNET_V2_4, tmp_path)

        assert table.labels[0].common_names == {"en": "Eurasian Blackbird"}
        (event,) = _events(logs, "birdnet.common_names_missing")
        assert len(event["languages"]) == 37


def read_label_table_with(model_dir: Path, pins: dict[str, str]) -> Any:
    """``read_label_table`` for V2.4 with the test's own pins."""
    with patch("silvasonic.birdnet.labels.name_pins", return_value=pins):
        return read_label_table(BIRDNET_V2_4, model_dir)
