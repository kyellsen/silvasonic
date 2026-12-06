"""Hold back a Tier 2 container that keeps ending soon after its start.

The reconciler starts every desired container that is not running, once a
second (``RECONCILE_INTERVAL_S``).  A worker the kernel kills while it loads
its model (out of memory) would come back every second without end, each
time reading its model files from the disk the Recorder writes to.  Podman's
own ``on-failure`` restarts never get their turn: the reconciler replaces
the exited container first, and the new container starts Podman's count
again.

:class:`StartBackoff` remembers, per container name, when the reconciler last
started it.  A container that is gone again within ``SHORT_RUN_S`` had a
short run; the next start of a worker then waits, 10 s after the first short
run and twice as long after each further one, up to 600 s.  A run of
``SHORT_RUN_S`` or longer, or a new ``config_hash`` (another model, other
settings, a new image), starts the count again.

**A Recorder is never held.**  Its start is cheap and any delay costs
recording (Data Capture Integrity); its short runs are only counted, so that
they are logged and show in the health component.  Which containers are
exempt follows from the spec's ``io.silvasonic.service`` label, not from a
pattern of names.

The state lives in memory only: a restart of the Controller starts every
count again.  The class does no I/O; the reconciler logs what it returns.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from silvasonic.controller.container_spec import Tier2ServiceSpec

#: A container gone again within this many seconds of its start had a short run.
SHORT_RUN_S = 120.0
#: The wait before the start after the first short run.
FIRST_DELAY_S = 10.0
#: The longest wait; each further short run doubles it up to this.
MAX_DELAY_S = 600.0
#: ``io.silvasonic.service`` values whose containers are never held.
NEVER_HELD_SERVICES = frozenset({"recorder"})

_SERVICE_LABEL = "io.silvasonic.service"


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


def _service(spec: Tier2ServiceSpec) -> str:
    return spec.labels.get(_SERVICE_LABEL, "")


class StartBackoff:
    """Per-container count of short runs, and the wait it imposes on a start.

    Args:
        short_run_s: A run shorter than this is a short run.
        first_delay_s: The wait after the first short run.
        max_delay_s: The longest wait.
    """

    def __init__(
        self,
        *,
        short_run_s: float = SHORT_RUN_S,
        first_delay_s: float = FIRST_DELAY_S,
        max_delay_s: float = MAX_DELAY_S,
    ) -> None:
        """Start with no history: every container counts as never started."""
        self._short_run_s = short_run_s
        self._first_delay_s = first_delay_s
        self._max_delay_s = max_delay_s
        self._tracks: dict[str, _Track] = {}

    def _delay(self, short_runs: int) -> float:
        return min(self._first_delay_s * 2 ** (short_runs - 1), self._max_delay_s)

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

            if name in running:
                if track is None or track.config_hash != config_hash:
                    # Adopted at the Controller's start, or about to be
                    # recreated for a drifted config: no history to go by.
                    # An adopted container counts as one that has run long.
                    started = now if track is not None else now - self._short_run_s
                    self._tracks[name] = _Track(config_hash, started)
                elif now - track.started_at >= self._short_run_s:
                    track.short_runs = 0
                admitted.append(spec)
                continue

            if track is None or track.config_hash != config_hash:
                self._tracks[name] = _Track(config_hash, now)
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
                never_held = _service(spec) in NEVER_HELD_SERVICES
                delay_s = 0.0 if never_held else self._delay(track.short_runs)
                short_runs.append(ShortRun(name, _service(spec), track.short_runs, ran_s, delay_s))
                if never_held:
                    track.started_at = now
                    admitted.append(spec)
                    continue
                track.retry_at = now + delay_s

            if now < track.retry_at:
                held.append(HeldStart(name, track.short_runs, track.retry_at - now))
                continue
            track.retry_at = None
            track.started_at = now
            admitted.append(spec)

        # A container no longer desired starts afresh when it is again
        for name in set(self._tracks) - seen:
            del self._tracks[name]
        return Admission(admitted, short_runs, held)

    def short_runs(self) -> dict[str, int]:
        """Short runs in a row per container, for those with at least one."""
        return {name: t.short_runs for name, t in self._tracks.items() if t.short_runs}
