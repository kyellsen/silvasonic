"""The model behind an analysis result (ADR-0046).

Every detection names the model that produced it: its name, its version, the
SHA-256 of its weights and its licence.  An analyzer describes each model it
runs with :class:`AnalysisModelInfo` and registers it once
(``silvasonic.core.database.analysis_models.register_analysis_model``); the
detections and the hourly rollups then carry the model's ``id``.

The ``id`` is built from the name, the version and the weights, so the same
file has the same id on every station and results of many stations merge
without a lookup table (ADR-0033).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from silvasonic.core.schemas.species import species_id

SHA256_PATTERN = r"^[0-9a-f]{64}$"

#: How many hex digits of the weights' SHA-256 end an ``analysis_models.id``.
ID_DIGEST_LENGTH = 8

_READ_CHUNK_BYTES = 1024 * 1024

#: What a file is to its model.  ``weights`` is the one ``weights_sha256``
#: names; ``labels`` gives the classes their names and taxonomy.
ModelFileRole = Literal["weights", "labels", "license"]


class ModelFile(BaseModel):
    """One file a model's results depend on, pinned by content."""

    model_config = ConfigDict(extra="forbid")

    role: ModelFileRole
    name: str = Field(min_length=1)
    sha256: str = Field(pattern=SHA256_PATTERN)
    size_bytes: int = Field(ge=0)


class AnalysisModelInfo(BaseModel):
    """What an analyzer records about a model it runs (``analysis_models`` row)."""

    model_config = ConfigDict(extra="forbid")

    #: The module that runs the model, as in ``detections.analyzer``.
    analyzer: str = Field(min_length=1)
    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    #: SHA-256 of the weights file: what the scores come from.
    weights_sha256: str = Field(pattern=SHA256_PATTERN)
    #: SPDX identifier of the licence the weights are published under.
    license: str = Field(min_length=1)
    #: The list of classes the model reports (``species.label_set``).
    label_set: str = Field(min_length=1)
    source_url: str | None = None
    files: list[ModelFile] = []

    @property
    def id(self) -> str:
        """The ``analysis_models.id`` of this model."""
        return analysis_model_id(self.name, self.version, self.weights_sha256)


def analysis_model_id(name: str, version: str, weights_sha256: str) -> str:
    """Return the id of a model: slugs of name and version, then 8 hex digits of the weights.

    >>> analysis_model_id("BirdNET+", "3.0.1", "1486452f" + "0" * 56)
    'birdnet-3-0-1-1486452f'
    """
    if not re.fullmatch(SHA256_PATTERN, weights_sha256):
        msg = f"weights_sha256 must be 64 lower-case hex digits, got {weights_sha256!r}"
        raise ValueError(msg)
    return f"{species_id(name)}-{species_id(version)}-{weights_sha256[:ID_DIGEST_LENGTH]}"


def sha256_of_file(path: Path) -> str:
    """Return the SHA-256 of the file at ``path`` as 64 lower-case hex digits."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
