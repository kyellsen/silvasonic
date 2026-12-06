"""Disk use as the station's services see it.

``shutil.disk_usage`` reports a filesystem's ``total`` with the blocks ext4
reserves for root (5 % by default), but ``free`` without them: ``free`` is
what an unprivileged writer may still use.  Rootless Podman maps container
root to the host user, so no station service can write the reserve, and the
disk is full for the Recorder at ``used + free``, not at ``total``.  Use is
therefore a share of the writable space, ``used / (used + free)``, the way
``df`` computes ``Use%``.  The Janitor's retention modes and ``GET /storage``
both measure it this way, so the API never shows a level the Janitor does
not act on.
"""

from typing import Protocol


class DiskUsage(Protocol):
    """What ``shutil.disk_usage`` returns, in bytes."""

    @property
    def total(self) -> int: ...  # noqa: D102

    @property
    def used(self) -> int: ...  # noqa: D102

    @property
    def free(self) -> int: ...  # noqa: D102


def writable_bytes(usage: DiskUsage) -> int:
    """The space the services can fill: ``used + free``, the reserve left out."""
    return usage.used + usage.free


def used_percent(usage: DiskUsage) -> float:
    """``used`` as a percentage of the writable space; 0.0 on a filesystem of no size."""
    writable = writable_bytes(usage)
    return usage.used * 100.0 / writable if writable > 0 else 0.0
