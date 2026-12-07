"""Which BirdNET model a station runs, and in how much memory (ADR-0020, ADR-0046).

The Controller decides and the worker follows: the Controller gives the
worker its memory limit when it creates the container, so it also chooses
the model that has to fit in it, and passes the choice on in
:data:`MODEL_VARIABLE`.  The worker checks it against its own limit once
more and steps down the chain (:func:`fallback_chain`) where a model does
not fit or does not load.

Every model has two numbers here: the peak it needs to run at all, and the
limit its worker gets, 1.5 times the peak (ADR-0020's margin), rounded up to
64 MiB.  Only V2.4's are measured on the Pi; the others are **estimates**
from x86_64 until the measurement on the Pi replaces them
(``scripts/measure_birdnet_models.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, TypeIs, get_args

#: A model the worker can run, by the key its files are pinned under
#: (``silvasonic.birdnet.models``).
RunnableModelKey = Literal[
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
    "birdnet-2.4",
]

#: The value of the ``model`` setting that lets the station choose by its memory.
AUTO: Final = "auto"

#: The variable that tells the worker the model the Controller chose.
MODEL_VARIABLE: Final = "SILVASONIC_BIRDNET_MODEL"

MIB: Final = 1024 * 1024


@dataclass(frozen=True)
class ModelMemory:
    """The memory one model needs, and the limit its worker gets."""

    key: RunnableModelKey
    #: Below this the model does not run; the worker steps down instead.
    peak_mib: int
    #: The worker's memory limit with this model: 1.5 times the peak.
    limit_mib: int
    #: False while the numbers are estimates, not a measurement on the Pi.
    measured: bool
    #: Where the numbers come from.
    basis: str

    @property
    def memory_limit(self) -> str:
        """The limit as Podman takes it."""
        return f"{self.limit_mib}m"


#: Every model, best first: the order ``auto`` tries and the order of the
#: chain a model falls back along.  Quality first (Kyell, 2026-12-07): the
#: full 12K model is the one the authors' WABAD figure is for; FP16 differs
#: from it by at most 0.005; BNL is pruned to one of three heads and differs
#: by up to about 0.14, without a published figure; V2.4 is the old model.
BY_QUALITY: Final[tuple[ModelMemory, ...]] = (
    ModelMemory(
        "birdnet-plus-3.0-12k",
        peak_mib=700,
        limit_mib=1088,
        measured=False,
        basis="estimate: about 700 MiB in the worker on x86_64 (2026-12-05)",
    ),
    # Not smaller than FP32 under ONNX Runtime on the CPU: a probe on x86_64
    # (2026-12-07) peaked at 663 MiB against FP32's 647, and was slower.  It
    # gets FP32's numbers, so ``auto`` never prefers it, until the Pi shows
    # whether ARM's FP16 kernels change that.
    ModelMemory(
        "birdnet-plus-3.0-12k-fp16",
        peak_mib=716,
        limit_mib=1088,
        measured=False,
        basis="estimate: FP32's peak plus 16 MiB, as a probe on x86_64 showed (2026-12-07)",
    ),
    ModelMemory(
        "birdnet-plus-3.0-10k-bnl",
        peak_mib=479,
        limit_mib=768,
        measured=False,
        basis="estimate: 479 MB in the worker on x86_64 (2026-12-05)",
    ),
    ModelMemory(
        "birdnet-2.4",
        peak_mib=180,
        limit_mib=512,
        measured=True,
        basis="measured: at most 180 MiB private on the Pi 5 (2026-12-05); the limit predates it",
    ),
)

#: The models ``auto`` chooses from, best first.  V2.4 is not among them:
#: it is the floor while it is in the image (:data:`FLOOR`), not a choice.
AUTO_CHOICES: Final[tuple[RunnableModelKey, ...]] = tuple(
    memory.key for memory in BY_QUALITY if memory.key != "birdnet-2.4"
)

#: The last model of every chain, and what ``auto`` runs where nothing better fits.
FLOOR: Final[RunnableModelKey] = "birdnet-2.4"

_BY_KEY: Final = {memory.key: memory for memory in BY_QUALITY}


def runnable(value: str) -> TypeIs[RunnableModelKey]:
    """Whether ``value`` names a model, not ``auto``."""
    return value in get_args(RunnableModelKey)


def memory_of(key: RunnableModelKey) -> ModelMemory:
    """The numbers of one model."""
    return _BY_KEY[key]


def fallback_chain(wanted: str) -> tuple[RunnableModelKey, ...]:
    """``wanted`` and every smaller model after it, in the order to try them.

    ``auto`` is every model, best first.

    Raises:
        ValueError: For a value that is neither a model nor ``auto``.
    """
    keys: tuple[RunnableModelKey, ...] = tuple(memory.key for memory in BY_QUALITY)
    if wanted == AUTO:
        return keys
    if wanted not in keys:
        raise ValueError(f"no BirdNET model {wanted!r}")
    return keys[keys.index(wanted) :]


def best_fitting(budget_mib: int) -> RunnableModelKey:
    """The best model of :data:`AUTO_CHOICES` whose limit fits ``budget_mib``; else the floor."""
    for key in AUTO_CHOICES:
        if memory_of(key).limit_mib <= budget_mib:
            return key
    return FLOOR
