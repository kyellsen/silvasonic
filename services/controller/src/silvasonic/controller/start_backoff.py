"""Hold back a Tier 2 container that keeps ending soon after its start.

The reconciler starts every desired container that is not running, once a
second (``RECONCILE_INTERVAL_S``).  A worker the kernel kills while it loads
its model (out of memory) would come back every second without end, each
time reading its model files from the disk the Recorder writes to.  A worker
has no Podman restart policy (``WORKER_RESTART_POLICY``), so the reconciler
is the only one that starts it again; with ``on-failure`` Podman's immediate
restarts would turn every short run into a series that counts as long
(measured 2026-12-06; see the Controller README).

:class:`StartBackoff` remembers, per container name, when the reconciler last
started it.  A container that is gone again within ``SHORT_RUN_S`` had a
short run; the next start of a worker then waits, 10 s after the first short
run and twice as long after each further one, up to 600 s.

What starts the count again:

*   a run of ``SHORT_RUN_S`` or longer;
*   a container that is not desired in one cycle: switching a module off
    and on again clears its hold, which is how an operator retries at once
    after fixing the cause;
*   a new ``config_hash``.  For a worker that is a change of the spec's
    limits, mounts or environment, which come from the code and the worker
    registry.  The model and the worker's settings are in the database and
    the image is the mutable ``:latest`` tag, so switching the model or
    rebuilding the image does **not** change it;
*   a restart of the Controller: the state lives in memory only.

A start that was let through but could not be tried, or whose answer is
unknown (Podman stalled, the inspect failed, a start still in progress), is
not a start: the reconciler reports it with :meth:`StartBackoff.defer`, and
the next cycle lets the container through again without a short run.

**Only a worker is ever held** (``HELD_SERVICES``, the registry's workers).
A Recorder's start is cheap and any delay costs recording (Data Capture
Integrity).  A spec whose ``io.silvasonic.service`` label is missing or names
no worker is never held, so a new or renamed kind of Recorder cannot be held
by mistake; its short runs are only counted, so that they are logged and
show in the health component.

The class does no I/O; the reconciler logs what it returns.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from silvasonic.controller.container_spec import Tier2ServiceSpec
from silvasonic.controller.worker_registry import SYSTEM_WORKERS

#: A container gone again within this many seconds of its start had a short run.
SHORT_RUN_S = 120.0
#: The wait before the start after the first short run.
FIRST_DELAY_S = 10.0
#: The longest wait; each further short run doubles it up to this.
MAX_DELAY_S = 600.0
#: ``io.silvasonic.service`` values whose containers may be held: the workers.
#: Every other value, and a missing label, is never held.
HELD_SERVICES = frozenset(worker.name for worker in SYSTEM_WORKERS)

_SERVICE_LABEL = "io.silvasonic.service"
#: Doublings beyond which the wait is the cap anyway.  Bounds the exponent:
#: ``2 ** 1024`` does not fit a float, which a worker that never starts
#: would reach after 1025 short runs (about seven days at 600 s each).
_MAX_DOUBLINGS = 30


@dataclass(frozen=True)
class ShortRun:
    """A container that was gone again within ``SHORT_RUN_S`` of its start."""

    name: str
    service: str
    #: Short runs in a row, this one included.
    count: int
    #: Seconds from its start to the cycle that found it gone.
    ran_s: float
    #: Seconds its next start waits; ``0.0`` for a service that is never held.
    delay_s: float


@dataclass(frozen=True)
class HeldStart:
    """A worker whose start waits."""

    name: str
    short_runs: int
    retry_in_s: float


@dataclass(frozen=True)
class Admission:
    """What one reconcile cycle may start, and what changed."""

    #: The desired specs with the held ones left out.
    specs: list[Tier2ServiceSpec]
    #: Short runs found in this cycle.
    short_runs: list[ShortRun] = field(default_factory=list)
    #: Every start that waits now, newly held or not.
    held: list[HeldStart] = field(default_factory=list)


@dataclass
class _Track:
    config_hash: str
    #: Monotonic time of the last start the reconciler was let through to.
    started_at: float
    short_runs: int = 0
    #: While held: the monotonic time from which it may start again.
    retry_at: float | None = None
    #: The last start let through was deferred: nothing ran, nothing to count.
    deferred: bool = False


def _service(spec: Tier2ServiceSpec) -> str:
    return spec.labels.get(_SERVICE_LABEL, "")


class StartBackoff:
    """Per-container count of short runs, and the wait it imposes on a start.

    Args:
        short_run_s: A run shorter than this is a short run.
        first_delay_s: The wait after the first short run.
        max_delay_s: The longest wait.
        held_services: The ``io.silvasonic.service`` values that may be held.
    """

    def __init__(
        self,
        *,
        short_run_s: float = SHORT_RUN_S,
        first_delay_s: float = FIRST_DELAY_S,
        max_delay_s: float = MAX_DELAY_S,
        held_services: frozenset[str] = HELD_SERVICES,
    ) -> None:
        """Start with no history: every container counts as never started."""
        self._short_run_s = short_run_s
        self._first_delay_s = first_delay_s
        self._max_delay_s = max_delay_s
        self._held_services = held_services
        self._tracks: dict[str, _Track] = {}

    def _delay(self, short_runs: int) -> float:
        doublings = min(max(short_runs - 1, 0), _MAX_DOUBLINGS)
        return min(self._first_delay_s * 2**doublings, self._max_delay_s)

    def admit(
        self, desired: Iterable[Tier2ServiceSpec], running: set[str], now: float
    ) -> Admission:
        """Leave out the desired specs whose start has to wait.

        Only a spec whose container is not running can be left out: a
        running container stays desired, so it is never stopped as orphaned.

        Args:
            desired: The specs the reconciler wants running.
            running: Names of the containers running now.
            now: The current monotonic time.

        Returns:
            The specs to pass on, the short runs found and the starts held.
        """
        admitted: list[Tier2ServiceSpec] = []
        short_runs: list[ShortRun] = []
        held: list[HeldStart] = []
        seen: set[str] = set()

        for spec in desired:
            name = spec.name
            seen.add(name)
            config_hash = spec.config_hash
            track = self._tracks.get(name)
            service = _service(spec)
            holdable = service in self._held_services

            if name in running:
                if track is None or track.config_hash != config_hash:
                    # Adopted at the Controller's start, or about to be
                    # recreated for a drifted config: no history to go by.
                    # An adopted container counts as one that has run long.
                    started = now if track is not None else now - self._short_run_s
                    self._tracks[name] = _Track(config_hash, started)
                elif track.retry_at is not None:
                    # Started by someone else while held (an operator): the
                    # hold is over, and its run counts from now.
                    track.retry_at = None
                    track.started_at = now
                elif now - track.started_at >= self._short_run_s:
                    track.short_runs = 0
                # Seen running: a start deferred before was done after all,
                # and its next end is a run like any other
                self._tracks[name].deferred = False
                admitted.append(spec)
                continue

            if track is None or track.config_hash != config_hash:
                self._tracks[name] = _Track(config_hash, now)
                admitted.append(spec)
                continue

            if track.deferred:
                # The start let through last time was never tried
                track.deferred = False
                track.started_at = now
                admitted.append(spec)
                continue

            if track.retry_at is None:
                # It was started and is gone again
                ran_s = now - track.started_at
                if ran_s >= self._short_run_s:
                    track.short_runs = 0
                    track.started_at = now
                    admitted.append(spec)
                    continue
                track.short_runs += 1
                delay_s = self._delay(track.short_runs) if holdable else 0.0
                short_runs.append(ShortRun(name, service, track.short_runs, ran_s, delay_s))
                if not holdable:
                    track.started_at = now
                    admitted.append(spec)
                    continue
                track.retry_at = now + delay_s

            # Checked again here: a spec that may not be held is never held,
            # whatever its track says.
            if holdable and now < track.retry_at:
                held.append(HeldStart(name, track.short_runs, track.retry_at - now))
                continue
            track.retry_at = None
            track.started_at = now
            admitted.append(spec)

        # A container no longer desired starts afresh when it is again
        for name in set(self._tracks) - seen:
            del self._tracks[name]
        return Admission(admitted, short_runs, held)

    def defer(self, names: Iterable[str]) -> None:
        """Mark the starts let through for ``names`` as not tried.

        Called after the sync with the names whose start was deferred: their
        next cycle is no short run.  A held start is never released by it.
        """
        for name in names:
            track = self._tracks.get(name)
            if track is not None and track.retry_at is None:
                track.deferred = True

    def short_runs(self) -> dict[str, int]:
        """Short runs in a row per container, for those with at least one."""
        return {name: t.short_runs for name, t in self._tracks.items() if t.short_runs}
