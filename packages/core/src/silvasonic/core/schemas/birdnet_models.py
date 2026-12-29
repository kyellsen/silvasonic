"""Which BirdNET+ V3.0 build a station runs, and in how much memory (ADR-0020, ADR-0046).

Systemd sets the worker's cgroup memory limit per device RAM class
(``silvasonic-birdnet.service`` / ``silvasonic-memory-class.service``).  The
worker reads the database ``model`` setting and evaluates it against its own
cgroup ``memory.max`` (``auto`` picks by ``limit_mib``; a named build steps
down :func:`fallback_chain` by ``peak_mib`` and holds if even ``BNL`` does not
fit or load).  The Controller applies the same rule against the shipped unit
memory class.

Every build has two numbers here: the peak it needs to run at all, and the
limit its worker gets, 1.5 times the peak (ADR-0020's margin), rounded up to
64 MiB.  All three are **estimates** from x86_64 until the measurement on the
Pi replaces them (``scripts/measure_birdnet_models.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, TypeIs, get_args

#: A BirdNET+ V3.0 build the worker can run, by the key its files are pinned
#: under (``silvasonic.birdnet.models``).
RunnableModelKey = Literal[
    "birdnet-plus-3.0-12k",
    "birdnet-plus-3.0-12k-fp16",
    "birdnet-plus-3.0-10k-bnl",
]

#: The value of the ``model`` setting that lets the station choose by its memory.
AUTO: Final = "auto"

#: Optional environment variable pinning the build for the worker (no native
#: unit sets it; unset lets the database ``model`` setting decide).
MODEL_VARIABLE: Final = "SILVASONIC_BIRDNET_MODEL"

MIB: Final = 1024 * 1024


@dataclass(frozen=True)
class ModelMemory:
    """The memory one build needs, and the limit its worker gets."""

    key: RunnableModelKey
    #: Below this the build does not run; the worker steps down instead.
    peak_mib: int
    #: The worker's memory limit with this build: 1.5 times the peak.
    limit_mib: int
    #: False while the numbers are estimates, not a measurement on the Pi.
    measured: bool
    #: Where the numbers come from.
    basis: str

    @property
    def memory_limit(self) -> str:
        """The limit in MiB string form (e.g. ``1088m``)."""
        return f"{self.limit_mib}m"


#: Every build, best first: the order ``auto`` tries and the order of the
#: chain a build falls back along.  Quality first (Kyell, 2026-12-07): the
#: full 12K model is the one the authors' WABAD figure is for; FP16 differs
#: from it by at most 0.005; BNL is pruned to one of three heads and differs
#: by up to about 0.14, without a published figure.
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
)

#: The smallest build and the end of every fallback chain.
SMALLEST: Final[RunnableModelKey] = BY_QUALITY[-1].key

_BY_KEY: Final = {memory.key: memory for memory in BY_QUALITY}


def runnable(value: str) -> TypeIs[RunnableModelKey]:
    """Whether ``value`` names a build, not ``auto``."""
    return value in get_args(RunnableModelKey)


def memory_of(key: RunnableModelKey) -> ModelMemory:
    """The numbers of one build."""
    return _BY_KEY[key]


def fallback_chain(wanted: str) -> tuple[RunnableModelKey, ...]:
    """``wanted`` and every smaller build after it, in the order to try them.

    ``auto`` is every build, best first.

    Raises:
        ValueError: For a value that is neither a build nor ``auto``.
    """
    keys: tuple[RunnableModelKey, ...] = tuple(memory.key for memory in BY_QUALITY)
    if wanted == AUTO:
        return keys
    if wanted not in keys:
        raise ValueError(f"no BirdNET model {wanted!r}")
    return keys[keys.index(wanted) :]


def best_fitting(budget_mib: int) -> RunnableModelKey | None:
    """The best build of :data:`BY_QUALITY` whose limit fits ``budget_mib``, or ``None``."""
    for memory in BY_QUALITY:
        if memory.limit_mib <= budget_mib:
            return memory.key
    return None
