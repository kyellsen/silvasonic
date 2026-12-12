"""The BirdNET worker's model and its memory limit, chosen together (ADR-0020, ADR-0046).

The ``model`` setting names a model or ``auto``.  The Controller resolves it
here, before it creates the worker: the limit has to fit the model, and
``auto`` has to fit the station.  The chosen model goes to the worker in
``SILVASONIC_BIRDNET_MODEL``, the limit into the container; both are part of
the container's ``config_hash``, so another choice recreates the worker.

``auto`` takes the best model whose limit fits what the default station's
budget leaves for BirdNET on this host: its memory, less the reserve for the
kernel, systemd, Podman and the page cache, Tier 1's limits, two Recorders'
and the other analysis workers that are switched on.  The models' limits are
estimates until measured on the Pi (``silvasonic.core.schemas.birdnet_models``),
and so is every threshold that follows from them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

import psutil
import structlog
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from silvasonic.core.schemas.birdnet_models import (
    AUTO,
    MIB,
    MODEL_VARIABLE,
    RunnableModelKey,
    best_fitting,
    memory_of,
    runnable,
)

log = structlog.get_logger()

#: Left for the kernel, systemd, the Podman service, conmon and the page
#: cache: a 4 GB Pi 5 shows about 4030 MiB, of which the default station's
#: limits may take 2560 (ADR-0020 §2.1, ``tests/unit/test_compose_limits.py``).
HOST_RESERVE_MIB: Final = 4030 - 2560
#: Tier 1's limits on a station as shipped (ADR-0020 §2.1).  A unit test
#: sums them from ``compose.yml``.
TIER1_LIMITS_MIB: Final = 928
#: Microphones of a default station: one at 48 kHz, one ultrasonic.  Fixed,
#: so plugging in a microphone never changes the model.
RECORDERS_ON_A_DEFAULT_STATION: Final = 2
#: Native Recorder systemd unit memory cap (``MemoryMax=256M`` in
#: ``deploy/native/systemd/silvasonic-recorder@.service``; ADR-0020, Decision 8).
#: A unit test (``tests/unit/test_compose_limits.py``) pins this constant to the unit file.
RECORDER_MEMORY_LIMIT_MIB: Final = 256

# What SILVASONIC_BIRDNET_MEMORY_LIMIT accepts: whole MiB or GiB, from what
# V2.4 needs on the Pi (180 MiB) to four times the largest estimate.
_MEMORY_LIMIT_RE: Final = re.compile(r"[0-9]+[mMgG]")
_FLOOR_MIB: Final = 256
_CEILING_MIB: Final = 4096
#: Invalid values already logged: the variable is read in every cycle.
_REPORTED_INVALID: set[str] = set()


def mib(limit: str) -> int:
    """A limit such as ``512m`` or ``1g`` in MiB."""
    number, unit = int(limit[:-1]), limit[-1].lower()
    return number * 1024 if unit == "g" else number


class BirdnetEnvConfig(BaseSettings):
    """The station's override of the BirdNET worker's memory limit."""

    model_config = SettingsConfigDict(env_prefix="SILVASONIC_")

    #: Unset: the limit of the chosen model.  Set: this limit, whatever the
    #: model, and ``auto`` chooses the best model whose limit fits in it.
    BIRDNET_MEMORY_LIMIT: str | None = None

    @field_validator("BIRDNET_MEMORY_LIMIT")
    @classmethod
    def _a_limit_podman_takes(cls, value: str | None) -> str | None:
        """Drop a value no worker should start with, logged once as an error.

        The override is typed by hand; ``1024`` (bytes) or ``1 g`` would fail
        the worker's create.  A start never fails for this variable: the
        model's own limit applies instead.
        """
        if value is None or value == "":
            return None
        if _MEMORY_LIMIT_RE.fullmatch(value) and _FLOOR_MIB <= mib(value) <= _CEILING_MIB:
            return value
        if value not in _REPORTED_INVALID:
            _REPORTED_INVALID.add(value)
            log.error(
                "birdnet.memory_limit_invalid",
                value=value,
                expected=f"whole MiB or GiB such as 1024m, {_FLOOR_MIB}m to {_CEILING_MIB}m",
                consequence="the chosen model's own limit applies",
            )
        return None


@dataclass(frozen=True)
class BirdnetChoice:
    """What the worker runs, and in how much memory."""

    #: The value of the ``model`` setting.
    setting: str
    model: RunnableModelKey
    memory_limit: str
    #: What ``auto`` had to fit in; None for a model named in the setting.
    budget_mib: int | None = None
    #: Whether the limit is the station's override.
    overridden: bool = False


def host_memory_mib() -> int:
    """The host's memory; a container sees the host's ``/proc/meminfo``."""
    return psutil.virtual_memory().total // MIB


def birdnet_budget_mib(host_mib: int, recorder_limit_mib: int, other_workers_mib: int) -> int:
    """What the default station's limits leave for the BirdNET worker on this host."""
    recorders = RECORDERS_ON_A_DEFAULT_STATION * recorder_limit_mib
    return host_mib - HOST_RESERVE_MIB - TIER1_LIMITS_MIB - recorders - other_workers_mib


def choose(
    setting: str,
    *,
    host_mib: int,
    recorder_limit_mib: int,
    other_workers_mib: int,
    override: str | None = None,
) -> BirdnetChoice:
    """Resolve the ``model`` setting to a model and the limit that goes with it.

    A value that is neither a model nor ``auto`` (a setting a later release
    dropped) runs as ``auto``.
    """
    if runnable(setting):
        return BirdnetChoice(
            setting,
            setting,
            override or memory_of(setting).memory_limit,
            overridden=override is not None,
        )
    budget = (
        mib(override)
        if override is not None
        else birdnet_budget_mib(host_mib, recorder_limit_mib, other_workers_mib)
    )
    model = best_fitting(budget)
    return BirdnetChoice(
        setting if setting == AUTO else f"{setting} (as {AUTO})",
        model,
        override or memory_of(model).memory_limit,
        budget_mib=budget,
        overridden=override is not None,
    )


def worker_environment(choice: BirdnetChoice) -> Mapping[str, str]:
    """The variables that tell the worker the chosen model."""
    return {MODEL_VARIABLE: choice.model}
