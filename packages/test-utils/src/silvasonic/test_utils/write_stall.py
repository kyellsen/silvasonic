"""Hold one container's writes to disk, as a slow or hanging disk would: rootless.

:func:`write_stall` sets the ``io.max`` of the container's cgroup to one write
operation and 4 KiB per second on the disk a host directory lies on, and sets
it back to ``max`` on the way out, also when the body raises.  The limit is
on that container alone, but on btrfs not its effect: a commit that any
process starts during the stall waits for the held writes, and every
``fsync`` on the same file system that waits for that commit is held until
the stall ends, the host's and Podman's own included (measured 2026-12-07:
a host ``fsync`` on ``/var/tmp`` took 9 s after a ``sync -f`` there, 0.01 s
before it).  Two stalls on one file system must not overlap.  No root is
needed, but the user session must have the ``io`` controller delegated to it:
without that :func:`write_stall` raises :class:`WriteStallUnavailableError`, which
names the missing step.  It never skips.

What it holds, measured on a laptop with btrfs on dm-crypt (2026-12-06) and
pinned by its own test (``packages/test-utils/tests/integration/``):

- **held:** ``fsync`` and the rename made durable by an ``fsync`` of its
  directory, the path the Recorder's promoter takes (``durable.py``).  They
  return within moments of the stall's end, not before.
- **not held:** buffered writes into the page cache without ``fsync``.  They
  return at once, so this does not starve a process that only writes buffered.
  The failure of v0.9.0-rc.1 on the Pi, FFmpeg not reading the microphone for
  0.7 s, is therefore **not** reproduced on btrfs: that needs a disk that holds
  the page cache's writeback as well.

Usage::

    with write_stall(container_id, workspace):
        ...  # the container's fsyncs on workspace's disk wait here
"""

import os
import stat
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

#: The cgroup v2 hierarchy; ``podman inspect`` gives a container's path in it.
CGROUP_ROOT = Path("/sys/fs/cgroup")

#: Every block device by ``major:minor``, linked to its node in ``/sys/devices``.
SYS_DEV_BLOCK = Path("/sys/dev/block")

#: One write operation and 4 KiB per second.  A pure ``wbps`` limit held
#: nothing on btrfs on dm-crypt; ``wiops=1`` holds an ``fsync``.
STALL_LIMITS = "wbps=4096 wiops=1"

#: No write limit: what ``io.max`` returns to.
NO_LIMITS = "wbps=max wiops=max"

#: The step that gives a user session its own ``io`` controller.
DELEGATION_STEP = (
    "delegate the io controller to the user session: a drop-in "
    "/etc/systemd/system/user@.service.d/delegate.conf with "
    "'[Service]' and 'Delegate=cpu cpuset io memory pids', "
    "then 'systemctl daemon-reload' and a new login"
)


class WriteStallUnavailableError(RuntimeError):
    """This host cannot stall the container's writes; the message names why."""


def whole_disk(major: int, minor: int, sys_dev_block: Path = SYS_DEV_BLOCK) -> str:
    """Return ``major:minor`` of the whole disk a block device belongs to.

    ``io.max`` takes whole disks only: a partition is replaced by its disk.  A
    device-mapper device (dm-crypt, LVM) is a disk of its own and stays.
    """
    node = (sys_dev_block / f"{major}:{minor}").resolve()
    if (node / "partition").exists():
        return (node.parent / "dev").read_text(encoding="utf-8").strip()
    return f"{major}:{minor}"


def disk_of(directory: Path, sys_dev_block: Path = SYS_DEV_BLOCK) -> str:
    """Return ``major:minor`` of the whole disk the file system under ``directory`` uses.

    Asks ``findmnt`` for the mount's device.  ext4 or xfs report their block
    device there (``/dev/root`` on a cloud image need not exist as a node).
    btrfs reports an anonymous device (major 0), as ``st_dev`` does; its block
    device is then the node the mount's source names.

    Raises:
        WriteStallUnavailableError: if the file system has no block device (tmpfs,
            overlay, a network mount), where writes reach no disk to hold.
    """
    found = subprocess.run(
        [
            "findmnt",
            "--noheadings",
            "--raw",
            "--output",
            "MAJ:MIN,SOURCE",
            "--target",
            str(directory),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split(maxsplit=1)
    major, minor = (int(number) for number in found[0].split(":"))
    source = found[1].strip() if len(found) > 1 else ""
    if major != 0:
        return whole_disk(major, minor, sys_dev_block)
    device = source.split("[", 1)[0]  # btrfs adds the subvolume: /dev/dm-0[/var]
    try:
        mode = os.stat(device)
    except OSError:
        mode = None
    if mode is None or not stat.S_ISBLK(mode.st_mode):
        raise WriteStallUnavailableError(
            f"{directory} lies on {source!r}, which is no block device: its writes reach "
            "no disk to hold. Use a directory on a disk-backed file system, e.g. /var/tmp."
        )
    return whole_disk(os.major(mode.st_rdev), os.minor(mode.st_rdev), sys_dev_block)


def cgroup_of(container: str) -> Path:
    """Return the cgroup directory of a running container, by name or ID."""
    path = subprocess.run(
        ["podman", "inspect", "--format", "{{.State.CgroupPath}}", container],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not path:
        raise WriteStallUnavailableError(f"container {container} has no cgroup: is it running?")
    return CGROUP_ROOT / path.lstrip("/")


def io_max_of(cgroup: Path) -> Path:
    """Return the writable ``io.max`` of a cgroup.

    Raises:
        WriteStallUnavailableError: if the ``io`` controller is not delegated there.
    """
    io_max = cgroup / "io.max"
    if io_max.exists() and os.access(io_max, os.W_OK):
        return io_max
    controllers_file = cgroup / "cgroup.controllers"
    controllers = (
        controllers_file.read_text(encoding="utf-8").split() if controllers_file.exists() else []
    )
    raise WriteStallUnavailableError(
        f"{cgroup} has no writable io.max (its controllers: {' '.join(controllers) or 'none'}): "
        f"{DELEGATION_STEP}"
    )


def _limits(io_max: Path, device: str) -> dict[str, str]:
    """Read the limits ``io.max`` holds for one device; empty when it has none."""
    for line in io_max.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if fields and fields[0] == device:
            return dict(field.split("=", 1) for field in fields[1:])
    return {}


def _set(io_max: Path, device: str, limits: str) -> None:
    """Write limits for one device and check that they hold."""
    try:
        io_max.write_text(f"{device} {limits}\n", encoding="utf-8")
    except OSError as exc:
        raise WriteStallUnavailableError(
            f"cannot write '{device} {limits}' to {io_max}: {exc}"
        ) from exc
    wanted = dict(limit.split("=", 1) for limit in limits.split())
    held = _limits(io_max, device)
    # The kernel drops a line whose limits are all max.
    if any(held.get(key, "max") != value for key, value in wanted.items()):
        raise WriteStallUnavailableError(f"{io_max} holds {held or 'no limits'} for {device}")


@contextmanager
def write_stall(container: str, directory: Path) -> Generator[str]:
    """Hold a container's ``fsync`` on the disk of ``directory`` until the block ends.

    Everything is resolved before the stall starts, so a host that cannot
    stall fails here, with the reason, before the body runs.

    Args:
        container: Name or ID of a running Podman container.
        directory: A host directory the container writes to (a bind mount),
            on a disk-backed file system.

    Yields:
        ``major:minor`` of the disk that is held.

    Raises:
        WriteStallUnavailableError: if the stall cannot be set or reset.
    """
    device = disk_of(directory)
    io_max = io_max_of(cgroup_of(container))
    _set(io_max, device, STALL_LIMITS)
    try:
        yield device
    finally:
        _set(io_max, device, NO_LIMITS)
