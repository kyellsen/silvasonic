"""Unit tests: the image fetches V3.0's files against the pins the worker checks (ADR-0046).

The Containerfile downloads the files of Zenodo record 24362980 against
``v3_downloads.sha256`` and keeps from the two archives the files in
``v3_unpacked.sha256``; the worker checks every file against
``silvasonic.birdnet.models`` before it loads a model.  The three must agree,
or the image builds and the worker then refuses its own files.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from silvasonic.birdnet.labels import name_pins
from silvasonic.birdnet.models import PINNED

SERVICE = Path(__file__).resolve().parents[2]
CONTAINERFILE = SERVICE / "Containerfile"
ARCHIVES = {"BirdNET+_Geomodel_V3.0.5_Global_14K.zip", "BirdNET+_V3.0_Global_10K_BNL.zip"}


def _v3_pins() -> dict[str, str]:
    """Every pinned file of a V3.0 model, by name."""
    return {
        file.name: file.sha256
        for model in PINNED.values()
        if model.runtime == "onnx"
        for pinned in model.models
        for file in pinned.files
    }


@pytest.mark.unit
class TestTheLists:
    """Each pinned V3.0 file comes either as a download or out of an archive."""

    def test_downloads_and_unpacked_files_are_the_pins(self) -> None:
        downloads = name_pins("v3_downloads.sha256")
        unpacked = name_pins("v3_unpacked.sha256")

        direct = {name: digest for name, digest in downloads.items() if name not in ARCHIVES}
        assert set(downloads) - set(direct) == ARCHIVES
        assert not set(direct) & set(unpacked), "a file comes one way only"
        assert {**direct, **unpacked} == _v3_pins()

    def test_both_lists_are_read_by_the_containerfile(self) -> None:
        text = CONTAINERFILE.read_text(encoding="utf-8")

        assert "v3_downloads.sha256" in text
        assert "v3_unpacked.sha256" in text
        assert text.count("sha256sum --check --strict") == 3, "V2.4 names, downloads, unpacked"
        (record,) = re.findall(r"ARG BIRDNET_V3_RECORD=(\d+)", text)
        v3 = [model for model in PINNED.values() if model.runtime == "onnx"]
        assert all(model.acoustic.source_url.endswith(f"zenodo.{record}") for model in v3)


@pytest.mark.unit
class TestTheImage:
    """Dependencies from the lock, V2.4 from a pinned wheel, every model checked at build."""

    def test_installs_from_the_lock(self) -> None:
        text = CONTAINERFILE.read_text(encoding="utf-8")
        assert "uv sync --frozen" in text
        assert "uv pip install --no-cache --system" not in text

    def test_v24_from_the_wheel_its_pins_name(self) -> None:
        text = CONTAINERFILE.read_text(encoding="utf-8")
        models = (SERVICE / "src" / "silvasonic" / "birdnet" / "models.py").read_text("utf-8")

        (version,) = re.findall(r"ARG BIRDNETLIB_VERSION=(\S+)", text)
        assert f"birdnetlib {version}" in models

    def test_the_build_checks_every_pinned_model(self) -> None:
        text = CONTAINERFILE.read_text(encoding="utf-8")
        assert "verify_files(model, Path('/app/models')) for model in PINNED.values()" in text
