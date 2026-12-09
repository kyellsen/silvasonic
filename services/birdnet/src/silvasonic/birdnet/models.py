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

#: How a class of the acoustic model finds its value in the range model's
#: output: the same position (V2.4), the label table's ``geo_ix`` column
#: (BNL), or the range model's own label table, matched by ``birdnet_id``.
GeoIndex = Literal["same_order", "geo_ix", "birdnet_id"]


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
    geo_index: GeoIndex
    #: Whether the model's output already holds probabilities; else logits.
    sigmoid_in_graph: bool
    #: What the acoustic model takes: mono audio at this rate ...
    sample_rate_hz: int
    #: ... in windows of this length.
    window_s: float
    #: The package resource that pins the label files with the common names
    #: in other languages (``sha256sum`` format), where the label table has
    #: English only (V2.4); ``None`` where the table holds them (V3.0).
    common_name_pins: str | None = None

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

#: The commit of BirdNET-Analyzer (tag v2.4.0) whose label files give V2.4's
#: common names in 37 languages, each line in the order of the model's
#: output.  They come with the models, under the models' licence
#: (CC BY-NC-SA 4.0); the Containerfile fetches them from this commit and
#: checks them against ``v24_common_names.sha256``.
V24_COMMON_NAMES_COMMIT = "63871af6de567e1f12b86d2b7dec9f2d31aad90f"
V24_COMMON_NAMES_SOURCE = (
    "https://github.com/birdnet-team/BirdNET-Analyzer/tree/"
    f"{V24_COMMON_NAMES_COMMIT}/birdnet_analyzer/labels/V2.4"
)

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
    geo_index="same_order",
    sigmoid_in_graph=False,
    sample_rate_hz=48_000,
    window_s=3.0,
    common_name_pins="v24_common_names.sha256",
)

# --- BirdNET+ V3.0 (Apache-2.0) ---------------------------------------------
# The files of Zenodo record 24362980 (DOI 10.5281/zenodo.24362980, v3.0.1);
# the range model and the BNL build are pinned as their archives unpack.

_V3_SOURCE = "https://doi.org/10.5281/zenodo.24362980"
_V3_LICENSE = PinnedFile(
    role="license",
    name="MODEL_LICENSE.txt",
    sha256="42ee5f54ac7992463b34c9b4676923f955a3ce86c187fcf35ec8f009cc278dbc",
    size_bytes=11_836,
)

_12K_LABELS = PinnedFile(
    role="labels",
    name="BirdNET+_V3.0_Global_12K_Labels.csv",
    sha256="88d976477fac81127ac8ac4c215c37749d0a6537944112ea606d321317cb7640",
    size_bytes=8_007_144,
)

# The range model of both 12K builds: its own list of 14 057 species in its
# own order, matched by birdnet_id.
_GEO_14K = PinnedModel(
    name="BirdNET+ Geomodel Global 14K",
    version="3.0.5",
    license="Apache-2.0",
    label_set="birdnet-plus-geomodel-3-0-5-global-14k",
    source_url=_V3_SOURCE,
    weights=PinnedFile(
        role="weights",
        name="BirdNET+_Geomodel_V3.0.5_Global_14K_FP32.onnx",
        sha256="d10a2e3194a7ad36776dc15128f6301ff3ea6dc7b2b880769aa2fd51c4904cc3",
        size_bytes=15_280_275,
    ),
    labels=PinnedFile(
        role="labels",
        name="BirdNET+_Geomodel_V3.0.5_Global_14K_Labels.csv",
        sha256="7c397572a08e2dd2b4f3cd3931395fb278eab064d6107d443c2ce60fa8b36f39",
        size_bytes=9_020_177,
    ),
    license_files=(_V3_LICENSE,),
)

#: The full model, the one the authors' WABAD figure (AP 0.552) is for.
BIRDNET_PLUS_V3_0_12K = BirdnetModel(
    key="birdnet-plus-3.0-12k",
    acoustic=PinnedModel(
        name="BirdNET+ Global 12K",
        version="3.0",
        license="Apache-2.0",
        label_set="birdnet-plus-3-0-global-12k",
        source_url=_V3_SOURCE,
        weights=PinnedFile(
            role="weights",
            name="BirdNET+_V3.0_Global_12K_FP32.onnx",
            sha256="1486452fd754cbddca267f1ef6f15bd244178f117fd1461a4fbc0b14a8dca223",
            size_bytes=345_363_389,
        ),
        labels=_12K_LABELS,
        license_files=(_V3_LICENSE,),
    ),
    geo=_GEO_14K,
    runtime="onnx",
    labels_format="csv",
    geo_index="birdnet_id",
    sigmoid_in_graph=True,
    sample_rate_hz=32_000,
    window_s=3.0,
)

#: The same model in half precision, half the size; its scores differ from
#: FP32 by at most 0.005 on the authors' example soundscape.  The same
#: classes, so the same label set and species rows; its own weights, so its
#: own ``analysis_models`` row.
BIRDNET_PLUS_V3_0_12K_FP16 = BirdnetModel(
    key="birdnet-plus-3.0-12k-fp16",
    acoustic=PinnedModel(
        name="BirdNET+ Global 12K FP16",
        version="3.0",
        license="Apache-2.0",
        label_set="birdnet-plus-3-0-global-12k",
        source_url=_V3_SOURCE,
        weights=PinnedFile(
            role="weights",
            name="BirdNET+_V3.0_Global_12K_FP16.onnx",
            sha256="ae9c42ae50e39f4d70fb1e5a90549456f8357a183450b60afb88d3f1061f8928",
            size_bytes=173_871_766,
        ),
        labels=_12K_LABELS,
        license_files=(_V3_LICENSE,),
    ),
    geo=_GEO_14K,
    runtime="onnx",
    labels_format="csv",
    geo_index="birdnet_id",
    sigmoid_in_graph=True,
    sample_rate_hz=32_000,
    window_s=3.0,
)

# The BirdNET Live build: half-precision convolutions, 10 064 classes, one
# label table for both models (its ``geo_ix`` column), from
# ``BirdNET+_V3.0_Global_10K_BNL.zip``.
_BNL_LABELS = PinnedFile(
    role="labels",
    name="BirdNET+_V3.0_Global_10K_Labels.csv",
    sha256="ea7bda5fc9c0cba7c2869b27317b77bca1e43d480c9e4e8cc0b94705d4001c98",
    size_bytes=7_359_202,
)

BIRDNET_PLUS_V3_0_10K_BNL = BirdnetModel(
    key="birdnet-plus-3.0-10k-bnl",
    acoustic=PinnedModel(
        name="BirdNET+ Global 10K BNL",
        version="3.0",
        license="Apache-2.0",
        label_set="birdnet-plus-3-0-global-10k",
        source_url=_V3_SOURCE,
        weights=PinnedFile(
            role="weights",
            name="BirdNET+_V3.0_Global_10K_FP16_BNL.onnx",
            sha256="fa5611f56f8f84c0f36d6a40aed1e21e3abcf67340779dca084f4cccab8d1231",
            size_bytes=68_058_418,
        ),
        labels=_BNL_LABELS,
        license_files=(_V3_LICENSE,),
    ),
    geo=PinnedModel(
        name="BirdNET+ Geomodel Global 10K BNL",
        version="3.0.5",
        license="Apache-2.0",
        label_set="birdnet-plus-geomodel-3-0-5-global-10k",
        source_url=_V3_SOURCE,
        weights=PinnedFile(
            role="weights",
            name="BirdNET+_Geomodel_V3.0.5_Global_10K_FP16_BNL.onnx",
            sha256="86a074fe542207e10a01bc073265dbf6338c8da04d31682c7821874430e0678e",
            size_bytes=6_944_132,
        ),
        labels=_BNL_LABELS,
        license_files=(_V3_LICENSE,),
    ),
    runtime="onnx",
    labels_format="csv",
    geo_index="geo_ix",
    sigmoid_in_graph=True,
    sample_rate_hz=32_000,
    window_s=3.0,
)

#: Every model whose files are pinned here, by key.
PINNED: dict[str, BirdnetModel] = {
    model.key: model
    for model in (
        BIRDNET_V2_4,
        BIRDNET_PLUS_V3_0_12K,
        BIRDNET_PLUS_V3_0_12K_FP16,
        BIRDNET_PLUS_V3_0_10K_BNL,
    )
}

#: The models a station may run, by key: every pinned one.  Which of them
#: runs, and in how much memory, the Controller decides
#: (``silvasonic.core.schemas.birdnet_models``).
MODELS: dict[str, BirdnetModel] = PINNED
