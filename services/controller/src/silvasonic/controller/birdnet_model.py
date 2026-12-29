"""The BirdNET worker's model and native memory-limit check (ADR-0020, ADR-0046).

On a native systemd station, ``silvasonic-birdnet.service`` carries the 4 GB
memory limit (``MemoryMax=768M``) and ``silvasonic-memory-class.service``
raises it to ``1152M`` on hosts above ``4096 MiB``.  The Controller evaluates
the database ``model`` setting against that unit ceiling using the exact same
rule as the BirdNET worker:

- ``auto`` (and any unknown setting value) picks the best V3.0 build whose
  ``limit_mib`` fits the ceiling (``BNL`` on 4 GB, ``12K`` above 4 GB), or
  returns a fault when even ``BNL``'s limit exceeds the ceiling.
- A named V3.0 build runs the first build in its fallback chain whose
  ``peak_mib`` fits the ceiling, and returns a fault only when no build in that
  chain fits by its peak (the exact condition under which the worker holds).

``choose()`` is pure: it returns the choice and any fault without logging or
touching health monitors; the caller logs and reports in one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import psutil
from silvasonic.core.schemas.birdnet_models import (
    AUTO,
    MIB,
    SMALLEST,
    RunnableModelKey,
    best_fitting,
    fallback_chain,
    memory_of,
    runnable,
)

#: Host RAM threshold in ``deploy/native/stage2/systemd/silvasonic-memory-class.service``
#: (``ConditionMemory=>4096M``).  Pinned by ``tests/unit/test_birdnet_native_budget_agreement.py``.
NATIVE_MEMORY_CLASS_THRESHOLD_MIB: Final = 4096
#: Base ``MemoryMax=`` in ``deploy/native/stage2/systemd/silvasonic-birdnet.service`` (<= 4 GB).
NATIVE_BIRDNET_SMALL_LIMIT_MIB: Final = 768
#: Large-RAM ``MemoryMax=`` applied by ``silvasonic-memory-class.service`` (> 4 GB).
NATIVE_BIRDNET_LARGE_LIMIT_MIB: Final = 1152


@dataclass(frozen=True)
class BirdnetChoice:
    """What the BirdNET worker runs under ``limit_mib``, and whether it fits."""

    #: The value of the ``model`` setting (or ``"<raw> (as auto)"`` if unknown).
    setting: str
    #: The build that runs (or ``SMALLEST`` when ``fits`` is ``False``).
    model: RunnableModelKey
    #: Non-zero memory limit string for the build (e.g. ``"768m"``), never zero.
    memory_limit: str
    #: The memory ceiling (MiB) the choice was checked against.
    limit_mib: int
    #: ``False`` when no build fits ``limit_mib`` and the worker would hold.
    fits: bool = True
    #: Fault message when ``fits`` is ``False``; ``None`` otherwise.
    fault: str | None = None
    #: Memory (MiB) required by ``SMALLEST`` under this rule (``limit_mib`` for
    #: ``auto``, ``peak_mib`` for a named build); ``None`` when ``fits`` is ``True``.
    needed_mib: int | None = None


def host_memory_mib() -> int:
    """The host's memory in MiB."""
    return psutil.virtual_memory().total // MIB


def native_unit_memory_limit_mib(host_mib: int) -> int:
    """The ``MemoryMax`` (MiB) systemd enforces on ``silvasonic-birdnet.service``."""
    return (
        NATIVE_BIRDNET_LARGE_LIMIT_MIB
        if host_mib > NATIVE_MEMORY_CLASS_THRESHOLD_MIB
        else NATIVE_BIRDNET_SMALL_LIMIT_MIB
    )


def choose(setting: str, *, limit_mib: int) -> BirdnetChoice:
    """Resolve ``setting`` against ``limit_mib`` using the same rule as the worker.

    - ``auto`` (and any unknown setting value) picks the best build whose
      ``limit_mib`` fits ``limit_mib``; returns a fault if even ``SMALLEST``'s
      limit does not fit.
    - A named runnable build picks the first build in its fallback chain whose
      ``peak_mib`` fits ``limit_mib``; returns a fault only if even ``SMALLEST``'s
      peak does not fit (matching the worker's hold condition).

    Pure function: neither logs nor touches health monitors.
    """
    smallest = memory_of(SMALLEST)
    if runnable(setting):
        chain = fallback_chain(setting)
        fitting = [key for key in chain if memory_of(key).peak_mib <= limit_mib]
        if fitting:
            chosen = fitting[0]
            return BirdnetChoice(
                setting=setting,
                model=chosen,
                memory_limit=memory_of(chosen).memory_limit,
                limit_mib=limit_mib,
            )
        return BirdnetChoice(
            setting=setting,
            model=smallest.key,
            memory_limit=smallest.memory_limit,
            limit_mib=limit_mib,
            fits=False,
            fault=(
                f"no BirdNET model fits {limit_mib} MiB limit "
                f"({smallest.key} needs {smallest.peak_mib} MiB)"
            ),
            needed_mib=smallest.peak_mib,
        )

    label = setting if setting == AUTO else f"{setting} (as {AUTO})"
    fitted = best_fitting(limit_mib)
    if fitted is not None:
        return BirdnetChoice(
            setting=label,
            model=fitted,
            memory_limit=memory_of(fitted).memory_limit,
            limit_mib=limit_mib,
        )
    return BirdnetChoice(
        setting=label,
        model=smallest.key,
        memory_limit=smallest.memory_limit,
        limit_mib=limit_mib,
        fits=False,
        fault=(
            f"no BirdNET model fits {limit_mib} MiB limit "
            f"({smallest.key} needs {smallest.limit_mib} MiB)"
        ),
        needed_mib=smallest.limit_mib,
    )
