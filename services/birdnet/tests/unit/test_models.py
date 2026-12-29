"""The worker's models are pinned by content (ADR-0046)."""

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest
from silvasonic.birdnet.models import (
    BIRDNET_PLUS_V3_0_10K_BNL,
    BIRDNET_PLUS_V3_0_12K,
    BIRDNET_PLUS_V3_0_12K_FP16,
    MODELS,
    PINNED,
    BirdnetModel,
    ModelFileError,
    PinnedFile,
    PinnedModel,
    verify_files,
)
from silvasonic.core.schemas.birdnet_models import (
    AUTO,
    BY_QUALITY,
    RunnableModelKey,
    fallback_chain,
)
from silvasonic.core.schemas.settings import BirdnetModelKey

WEIGHTS = b"weights of the acoustic model"
GEO_WEIGHTS = b"weights of the range model"
LABELS = b"ix,scientific_name,common_name,taxon_group\n0,Turdus merula,Common Blackbird,Aves\n"


def _pin(role: str, name: str, content: bytes) -> PinnedFile:
    return PinnedFile(
        role=role,  # ty: ignore[invalid-argument-type]
        name=name,
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
    )


@pytest.fixture
def model() -> BirdnetModel:
    """A model whose three files are the byte strings above."""
    labels = _pin("labels", "labels.csv", LABELS)
    acoustic = PinnedModel(
        name="Test",
        version="1.0",
        license="CC0-1.0",
        label_set="test-1",
        source_url="https://example.org/model",
        weights=_pin("weights", "model.onnx", WEIGHTS),
        labels=labels,
    )
    geo = replace(acoustic, name="Test Range", weights=_pin("weights", "geo.onnx", GEO_WEIGHTS))
    return BirdnetModel(
        key="test",
        acoustic=acoustic,
        geo=geo,
        geo_index="geo_ix",
        sample_rate_hz=32_000,
        window_s=3.0,
    )


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    """A directory holding exactly the pinned files."""
    (tmp_path / "model.onnx").write_bytes(WEIGHTS)
    (tmp_path / "geo.onnx").write_bytes(GEO_WEIGHTS)
    (tmp_path / "labels.csv").write_bytes(LABELS)
    return tmp_path


@pytest.mark.unit
class TestVerifyFiles:
    """Only the pinned files are run."""

    def test_pinned_files_pass(self, model: BirdnetModel, model_dir: Path) -> None:
        verify_files(model, model_dir)

    @pytest.mark.parametrize("name", ["model.onnx", "geo.onnx", "labels.csv"])
    def test_missing_file(self, model: BirdnetModel, model_dir: Path, name: str) -> None:
        (model_dir / name).unlink()

        with pytest.raises(ModelFileError, match=f"missing.*{name}"):
            verify_files(model, model_dir)

    def test_other_size(self, model: BirdnetModel, model_dir: Path) -> None:
        (model_dir / "model.onnx").write_bytes(WEIGHTS + b"!")

        with pytest.raises(ModelFileError, match="bytes"):
            verify_files(model, model_dir)

    @pytest.mark.parametrize("name", ["model.onnx", "geo.onnx", "labels.csv"])
    def test_same_size_other_content(self, model: BirdnetModel, model_dir: Path, name: str) -> None:
        """One flipped byte is another file, whatever its name and size say."""
        path = model_dir / name
        content = bytearray(path.read_bytes())
        content[0] ^= 0x01
        path.write_bytes(bytes(content))

        with pytest.raises(ModelFileError, match="SHA-256"):
            verify_files(model, model_dir)

    def test_a_directory_is_not_the_file(self, model: BirdnetModel, model_dir: Path) -> None:
        (model_dir / "geo.onnx").unlink()
        (model_dir / "geo.onnx").mkdir()

        with pytest.raises(ModelFileError, match="missing"):
            verify_files(model, model_dir)


@pytest.mark.unit
class TestCatalogue:
    """What the pinned V3.0 models say about themselves."""

    def test_ids_name_model_and_weights(self) -> None:
        assert BIRDNET_PLUS_V3_0_12K.acoustic.id == "birdnet-global-12k-3-0-1486452f"
        assert BIRDNET_PLUS_V3_0_12K.geo.id == "birdnet-geomodel-global-14k-3-0-5-d10a2e31"

    def test_info_lists_every_file_weights_first(self) -> None:
        info = BIRDNET_PLUS_V3_0_12K.acoustic.info

        assert [file.role for file in info.files] == ["weights", "labels", "license"]
        assert info.files[0].sha256 == info.weights_sha256
        assert info.files[1].name == "BirdNET+_V3.0_Global_12K_Labels.csv"
        assert info.files[2].name == "MODEL_LICENSE.txt"

    def test_every_model_is_selectable_by_its_key(self) -> None:
        assert MODELS, "the catalogue is empty"
        for key, entry in MODELS.items():
            assert entry.key == key
            assert entry.acoustic.id != entry.geo.id

    def test_the_setting_offers_every_model_and_auto(self) -> None:
        """A value of ``model`` the worker cannot run is refused by the settings model."""
        assert set(MODELS) == set(get_args(RunnableModelKey))
        assert set(get_args(BirdnetModelKey)) == {*MODELS, AUTO}

    def test_every_model_has_its_memory(self) -> None:
        """The Controller sets the limit from these numbers; none may be missing."""
        assert [memory.key for memory in BY_QUALITY] == list(fallback_chain(AUTO))
        assert {memory.key for memory in BY_QUALITY} == set(MODELS)

    def test_the_fp16_build_is_the_12k_model_at_half_the_size(self) -> None:
        """Same classes, same range model; its own weights, so its own row."""
        fp32, fp16 = BIRDNET_PLUS_V3_0_12K, BIRDNET_PLUS_V3_0_12K_FP16
        assert fp16.acoustic.labels == fp32.acoustic.labels
        assert fp16.acoustic.label_set == fp32.acoustic.label_set
        assert fp16.geo is fp32.geo
        assert fp16.acoustic.id != fp32.acoustic.id
        assert fp16.acoustic.weights.size_bytes < fp32.acoustic.weights.size_bytes / 1.9

    @pytest.mark.parametrize(
        "entry", [BIRDNET_PLUS_V3_0_12K, BIRDNET_PLUS_V3_0_12K_FP16, BIRDNET_PLUS_V3_0_10K_BNL]
    )
    def test_v30_runs_at_32_khz_under_apache(self, entry: BirdnetModel) -> None:
        """Every V3.0 build: 3 s at 32 kHz, Apache-2.0 licence pinned."""
        assert (entry.sample_rate_hz, entry.window_s) == (32_000, 3.0)
        for pinned in entry.models:
            assert pinned.info.license == "Apache-2.0"
            assert [f.role for f in pinned.info.files] == ["weights", "labels", "license"]

    def test_bnl_shares_one_label_table_the_12k_does_not(self) -> None:
        """BNL's range model is indexed by the table's geo_ix; the 12K's has a table of its own."""
        assert BIRDNET_PLUS_V3_0_10K_BNL.acoustic.labels == BIRDNET_PLUS_V3_0_10K_BNL.geo.labels
        assert BIRDNET_PLUS_V3_0_10K_BNL.geo_index == "geo_ix"
        assert BIRDNET_PLUS_V3_0_12K.acoustic.labels != BIRDNET_PLUS_V3_0_12K.geo.labels
        assert BIRDNET_PLUS_V3_0_12K.geo_index == "birdnet_id"

    def test_no_two_models_share_an_id(self) -> None:
        """Two builds may share a range model (the 12K's); different weights never share an id."""
        pinned = {id(p): p for entry in PINNED.values() for p in entry.models}.values()
        ids = [p.id for p in pinned]
        assert len(ids) == len(set(ids))
