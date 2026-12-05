"""Unit tests for the description of an analysis model (ADR-0046)."""

import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError
from silvasonic.core.database.analysis_models import model_row
from silvasonic.core.database.models.analysis import AnalysisModel
from silvasonic.core.schemas.analysis_models import (
    AnalysisModelInfo,
    ModelFile,
    analysis_model_id,
    sha256_of_file,
)
from sqlalchemy import Table

WEIGHTS = "1486452fd754cbddca267f1ef6f15bd244178f117fd1461a4fbc0b14a8dca223"


def _info(**changes: object) -> AnalysisModelInfo:
    values: dict[str, object] = {
        "analyzer": "birdnet",
        "name": "BirdNET+",
        "version": "3.0.1",
        "weights_sha256": WEIGHTS,
        "license": "Apache-2.0",
        "label_set": "birdnet-plus-3-0",
        "source_url": "https://zenodo.org/records/24362980",
        "files": [ModelFile(role="weights", name="model.onnx", sha256=WEIGHTS, size_bytes=7)],
    }
    return AnalysisModelInfo.model_validate({**values, **changes})


@pytest.mark.unit
class TestAnalysisModelId:
    """The id names the model and pins its weights."""

    def test_slugs_and_digest(self) -> None:
        assert analysis_model_id("BirdNET+", "3.0.1", WEIGHTS) == "birdnet-3-0-1-1486452f"
        assert analysis_model_id("BSG-BAT", "1.0", "ab" * 32) == "bsg-bat-1-0-abababab"

    def test_other_weights_give_another_id(self) -> None:
        """Two files published under one version number stay apart."""
        retrained = "0" + WEIGHTS[1:]
        assert analysis_model_id("BirdNET+", "3.0.1", retrained) != analysis_model_id(
            "BirdNET+", "3.0.1", WEIGHTS
        )

    @pytest.mark.parametrize(
        "digest",
        [
            pytest.param(WEIGHTS.upper(), id="upper-case"),
            pytest.param(WEIGHTS[:-1], id="too-short"),
            pytest.param(WEIGHTS + "0", id="too-long"),
            pytest.param("g" + WEIGHTS[1:], id="not-hex"),
            pytest.param("", id="empty"),
        ],
    )
    def test_refuses_what_is_not_a_sha256(self, digest: str) -> None:
        with pytest.raises(ValueError, match="64 lower-case hex digits"):
            analysis_model_id("BirdNET+", "3.0.1", digest)

    def test_info_builds_the_same_id(self) -> None:
        assert _info().id == "birdnet-3-0-1-1486452f"


@pytest.mark.unit
class TestAnalysisModelInfo:
    """What an analyzer must say about a model before it may store results."""

    @pytest.mark.parametrize("field", ["analyzer", "name", "version", "license", "label_set"])
    def test_empty_text_is_refused(self, field: str) -> None:
        with pytest.raises(ValidationError):
            _info(**{field: ""})

    def test_weights_must_be_a_sha256(self) -> None:
        with pytest.raises(ValidationError):
            _info(weights_sha256="1486452f")

    def test_unknown_field_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            _info(licence="Apache-2.0")

    def test_file_role_is_a_closed_list(self) -> None:
        with pytest.raises(ValidationError):
            ModelFile.model_validate(
                {"role": "notes", "name": "x", "sha256": WEIGHTS, "size_bytes": 1}
            )

    def test_row_fills_every_column_but_the_timestamp(self) -> None:
        """``model_row`` and the table agree, so no column is left to a default unseen."""
        table = AnalysisModel.__table__
        assert isinstance(table, Table)

        row = model_row(_info())

        assert set(row) == {column.name for column in table.columns} - {"created_at"}
        assert row["id"] == "birdnet-3-0-1-1486452f"
        assert row["files"] == [
            {"role": "weights", "name": "model.onnx", "sha256": WEIGHTS, "size_bytes": 7}
        ]


@pytest.mark.unit
class TestSha256OfFile:
    """The digest of a file's content, read in chunks."""

    def test_matches_hashlib_across_chunk_borders(self, tmp_path: Path) -> None:
        content = bytes(range(256)) * 9000  # 2.3 MB: more than two read chunks
        path = tmp_path / "weights.bin"
        path.write_bytes(content)

        assert sha256_of_file(path) == hashlib.sha256(content).hexdigest()

    def test_empty_file(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.bin"
        path.touch()

        assert sha256_of_file(path) == hashlib.sha256(b"").hexdigest()
