"""Integration test: the write stall holds a real container's fsync, and only that.

A throwaway container from the Redis image (busybox ``sh``, ``dd``, ``sync``)
writes into a bind-mounted directory under ``/var/tmp`` (``/tmp`` may be RAM).
Its promoter path, ``fsync`` of a file, rename, ``fsync`` of the directory as
in the Recorder's ``durable.py``, is timed before, during and after a stall
of ``HOLD`` seconds; a buffered write during the stall is timed as well.  The
container is named ``silvasonic-write-stall-test-<random>`` and removed in
``finally``.  Without io delegation the test fails with the missing step.
"""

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

#: The same amount, buffered only.
BUFFERED = "dd if=/dev/zero of=/data/{name}.raw bs=4k count=4 2>/dev/null"


@pytest.fixture
def writer() -> Iterator[tuple[str, Path]]:
    """A running container with a host directory on disk mounted at /data."""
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
    """Page-cache writes return at once: the limit the helper's docstring states."""
    container, directory = writer
    with write_stall(container, directory):
        assert _timed(container, BUFFERED.format(name="buffered")) < UNHELD
