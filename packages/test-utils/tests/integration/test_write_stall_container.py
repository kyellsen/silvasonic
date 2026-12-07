"""Integration test: the write stall holds a real container's fsync, and only that.

A throwaway container from the Redis image (busybox ``sh``, ``dd``, ``sync``)
writes into a bind-mounted directory under ``/var/tmp`` (``/tmp`` may be RAM).
Its promoter path, ``fsync`` of a file, rename, ``fsync`` of the directory as
in the Recorder's ``durable.py``, is timed before, during and after a stall
of ``HOLD`` seconds; a buffered write during the stall is timed inside the
container, against the moment the stall ends.  The container is named
``silvasonic-write-stall-test-<random>`` and removed in ``finally``.  Without
io delegation the test fails with the missing step.

The two tests never stall at the same time: each holds ``LOCK`` for its whole
run, across xdist workers and checkouts.  On btrfs a commit that any process
starts during a stall waits for the held writes, and every ``fsync`` on the
file system that waits for that commit is held with it, Podman's own
bookkeeping around ``podman exec`` included.  Gate run 45 (2026-12-07) failed
that way: the buffered ``dd`` took 50 ms, but its ``podman exec`` returned
only when the other test's stall ended, 3.09 s later.
"""

import fcntl
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from silvasonic.test_utils.containers import REDIS_IMAGE
from silvasonic.test_utils.write_stall import write_stall

#: How long the stall lasts.
HOLD = 3.0

#: Upper bound for a write that is not held, ``podman exec`` included.
UNHELD = 1.5

#: fsync of a new file, rename, fsync of the directory: the promoter's path.
PROMOTE = (
    "dd if=/dev/zero of=/data/{name}.part bs=4k count=4 conv=fsync 2>/dev/null"
    " && mv /data/{name}.part /data/{name}.wav && sync /data"
)

#: The same amount, buffered only, between two readings of ``/proc/uptime``:
#: the kernel's boot clock, which the host reads as ``CLOCK_BOOTTIME``.
BUFFERED = (
    "cut -d' ' -f1 /proc/uptime"
    " && dd if=/dev/zero of=/data/{name}.raw bs=4k count=4 2>/dev/null"
    " && cut -d' ' -f1 /proc/uptime"
)

#: Held by each test for its whole run, so that no two stalls overlap.
LOCK = Path("/var/tmp/silvasonic-write-stall-test.lock")

#: Resolution of ``/proc/uptime``: it counts hundredths of a second.
UPTIME_RESOLUTION = 0.01


@pytest.fixture
def writer() -> Iterator[tuple[str, Path]]:
    """A running container with a host directory on disk mounted at /data, under ``LOCK``."""
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield from _container()


def _container() -> Iterator[tuple[str, Path]]:
    """Start the container; remove it and its directory on the way out."""
    directory = Path(tempfile.mkdtemp(prefix="silvasonic-write-stall-", dir="/var/tmp"))
    name = f"silvasonic-write-stall-test-{secrets.token_hex(4)}"
    try:
        subprocess.run(
            [
                "podman", "run", "--detach", "--name", name, "--pull=missing",
                "--volume", f"{directory}:/data:z", REDIS_IMAGE, "sleep", "300",
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
        yield name, directory
    finally:
        subprocess.run(["podman", "rm", "--force", "--time", "0", name], capture_output=True)
        shutil.rmtree(directory, ignore_errors=True)


def _boot_clock() -> float:
    """The kernel's boot clock, which ``/proc/uptime`` reads inside the container."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _stamped(container: str, command: str) -> tuple[float, float]:
    """Run a command that prints two ``/proc/uptime`` readings; return them."""
    out = subprocess.run(
        ["podman", "exec", container, "sh", "-c", command],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return float(out[0]), float(out[1])


def _timed(container: str, command: str) -> float:
    """Run a shell command in the container; return its seconds."""
    start = time.monotonic()
    subprocess.run(["podman", "exec", container, "sh", "-c", command], check=True)
    return time.monotonic() - start


@pytest.mark.integration
def test_holds_the_promoter_path_until_the_stall_ends(writer: tuple[str, Path]) -> None:
    """Fast before, held for the stall's length during it, fast again after it."""
    container, directory = writer
    assert _timed(container, PROMOTE.format(name="before")) < UNHELD

    with ThreadPoolExecutor(max_workers=1) as pool:
        with write_stall(container, directory):
            held = pool.submit(_timed, container, PROMOTE.format(name="during"))
            time.sleep(HOLD)
            assert not held.done(), "the promoter path finished while the disk was held"
        seconds = held.result(timeout=30)

    assert HOLD * 0.9 <= seconds < HOLD + 10
    assert (directory / "during.wav").stat().st_size == 16384
    assert _timed(container, PROMOTE.format(name="after")) < UNHELD


@pytest.mark.integration
def test_does_not_hold_buffered_writes(writer: tuple[str, Path]) -> None:
    """Page-cache writes finish while the stall still holds the disk.

    The write is timed inside the container and compared with the moment the
    stall ends, not with the wall time of ``podman exec``, which other writers
    on the same file system can stretch.  A held write would end after that
    moment.
    """
    container, directory = writer
    with ThreadPoolExecutor(max_workers=1) as pool:
        with write_stall(container, directory):
            started = _boot_clock()
            write = pool.submit(_stamped, container, BUFFERED.format(name="buffered"))
            time.sleep(HOLD)
            ended = _boot_clock()
        begun, done = write.result(timeout=30)

    assert begun >= started - UPTIME_RESOLUTION, "the write ran before the stall began"
    # /proc/uptime rounds down: a write that ended with the stall reads up to
    # one step early, so a write that was not held must end two steps before.
    assert done < ended - 2 * UPTIME_RESOLUTION, (
        f"the buffered write ended {done - ended:+.2f} s from the stall's end: it was held"
    )
    assert (directory / "buffered.raw").stat().st_size == 16384
