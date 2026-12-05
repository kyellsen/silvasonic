"""The models this worker runs, each file pinned by its content (ADR-0046).

A result is only as traceable as the bytes it came from, so the worker does
not run whatever lies in its model directory: every file is listed here with
its SHA-256 and its size, the image build checks its downloads against the
same list, and the worker checks again before it loads a model
(:func:`verify_files`).  A file that differs stops the worker.

Each set of weights is one row of ``analysis_models``
(:meth:`PinnedModel.info`).  The acoustic model names the species; the range
model that goes with it decides which species are plausible at the station's
location and is recorded on its own, in the detection's ``details``.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Literal

from silvasonic.core.schemas.analysis_models import (
    AnalysisModelInfo,
    ModelFile,
    ModelFileRole,
    sha256_of_file,
)

ANALYZER = "birdnet"

#: How the list of classes is written: one ``<scientific>_<common>`` label
#: per line, or a table with a taxon group and the names in many languages.
LabelsFormat = Literal["lines", "csv"]

Runtime = Literal["litert", "onnx"]


class ModelFileError(RuntimeError):
    """A model file is missing or is not the file this worker was built for."""


@dataclass(frozen=True)
class PinnedFile:
    """One file a model's results depend on."""

    role: ModelFileRole
    name: str
    sha256: str
    size_bytes: int

    def verify(self, model_dir: Path) -> None:
        """Raise :class:`ModelFileError` unless ``model_dir`` holds exactly this file."""
        path = model_dir / self.name
        if not path.is_file():
            raise ModelFileError(f"model file missing: {path}")
        size = path.stat().st_size
        if size != self.size_bytes:
            raise ModelFileError(f"{path} has {size} bytes, the pinned file has {self.size_bytes}")
        digest = sha256_of_file(path)
        if digest != self.sha256:
            raise ModelFileError(f"{path} has SHA-256 {digest}, the pinned file has {self.sha256}")


@dataclass(frozen=True)
class PinnedModel:
    """One set of weights with the other files its results depend on."""

    name: str
    version: str
    #: SPDX identifier of the licence the weights are published under.
    license: str
    label_set: str
    source_url: str
    weights: PinnedFile
    labels: PinnedFile
    license_files: tuple[PinnedFile, ...] = ()

    @property
    def files(self) -> tuple[PinnedFile, ...]:
        """Every pinned file, the weights first."""
        return (self.weights, self.labels, *self.license_files)

    @cached_property
    def info(self) -> AnalysisModelInfo:
        """The model as its ``analysis_models`` row describes it."""
        return AnalysisModelInfo(
            analyzer=ANALYZER,
            name=self.name,
            version=self.version,
            weights_sha256=self.weights.sha256,
            license=self.license,
            label_set=self.label_set,
            source_url=self.source_url,
            files=[
                ModelFile(
                    role=file.role, name=file.name, sha256=file.sha256, size_bytes=file.size_bytes
                )
                for file in self.files
            ],
        )

    @property
    def id(self) -> str:
        """The ``analysis_models.id`` of this model."""
        return self.info.id


@dataclass(frozen=True)
class BirdnetModel:
    """An acoustic model, the range model that goes with it and how to run them."""

    #: The value of the ``model`` setting that selects it.
    key: str
    acoustic: PinnedModel
    geo: PinnedModel
    runtime: Runtime
    labels_format: LabelsFormat
    #: What the acoustic model takes: mono audio at this rate ...
    sample_rate_hz: int
    #: ... in windows of this length.
    window_s: float

    @property
    def models(self) -> tuple[PinnedModel, PinnedModel]:
        """Both sets of weights."""
        return (self.acoustic, self.geo)


def verify_files(model: BirdnetModel, model_dir: Path) -> None:
    """Check every file of ``model`` in ``model_dir`` against its pin.

    Raises:
        ModelFileError: For the first file that is missing or differs.
    """
    seen: set[str] = set()
    for pinned in model.models:
        for file in pinned.files:
            if file.name not in seen:
                seen.add(file.name)
                file.verify(model_dir)


# --- BirdNET V2.4 (CC BY-NC-SA 4.0) -----------------------------------------
# The files as the wheel birdnetlib 0.18.1 on PyPI carries them.

_V24_LABELS = PinnedFile(
    role="labels",
    name="BirdNET_GLOBAL_6K_V2.4_Labels.txt",
    sha256="b50b77b7c3dfe40cd637e8cccdca0173a0a4ddee8867b830ff3c1a566f477f16",
    size_bytes=259_740,
)

BIRDNET_V2_4 = BirdnetModel(
    key="birdnet-2.4",
    acoustic=PinnedModel(
        name="BirdNET",
        version="2.4",
        license="CC-BY-NC-SA-4.0",
        label_set="birdnet-2-4",
        source_url="https://github.com/birdnet-team/BirdNET-Analyzer",
        weights=PinnedFile(
            role="weights",
            name="BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite",
            sha256="55f3e4055b1a13bfa9a2452731d0d34f6a02d6b775a334362665892794165e4c",
            size_bytes=51_726_412,
        ),
        labels=_V24_LABELS,
    ),
    # Its output has one value per class of the acoustic model, in the same order.
    geo=PinnedModel(
        name="BirdNET Meta Model",
        version="2.4-2",
        license="CC-BY-NC-SA-4.0",
        label_set="birdnet-2-4",
        source_url="https://github.com/birdnet-team/BirdNET-Analyzer",
        weights=PinnedFile(
            role="weights",
            name="BirdNET_GLOBAL_6K_V2.4_MData_Model_V2_FP16.tflite",
            sha256="1226f23fc20362617deb09178f366111b70cf085c2c82893f2814e5acedce6c2",
            size_bytes=14_770_468,
        ),
        labels=_V24_LABELS,
    ),
    runtime="litert",
    labels_format="lines",
    sample_rate_hz=48_000,
    window_s=3.0,
)

#: The models this worker can run, by the value of the ``model`` setting.
MODELS: dict[str, BirdnetModel] = {BIRDNET_V2_4.key: BIRDNET_V2_4}
