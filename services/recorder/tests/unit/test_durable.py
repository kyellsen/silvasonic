"""Unit tests for silvasonic.recorder.durable: order, bounds and failure paths."""

from __future__ import annotations

import errno
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from silvasonic.recorder import durable
from silvasonic.recorder.durable import (
    SYNC_DEFERRED,
    SYNC_FAILED,
    SYNC_PENDING,
    SYNC_TIMEOUT,
    SYNC_UNAVAILABLE,
    TARGET_XATTR,
    DurableMover,
    fsync_path,
    recorded_target,
)

# For syncs that hang: short enough to keep the tests fast.  A test whose
# syncs return at once uses the default timeout, which costs nothing then and
# leaves the helper thread time to be scheduled on a loaded runner.
_TIMEOUT_S = 0.2


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    buffer_dir = tmp_path / ".buffer" / "raw"
    data_dir = tmp_path / "data" / "raw"
    buffer_dir.mkdir(parents=True)
    data_dir.mkdir(parents=True)
    return buffer_dir, data_dir


def _segment(buffer_dir: Path, name: str = "a1b2c3d4_00000001.wav") -> Path:
    path = buffer_dir / name
    path.write_bytes(b"RIFF" + b"\x00" * 60)
    return path


class _Blocking:
    """An fsync that hangs until released, like a card that does not answer."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls: list[Path] = []
        self.entered = 0.0  # monotonic time the first sync began

    def __call__(self, path: Path, *, directory: bool) -> None:
        if not self.calls:
            self.entered = time.monotonic()
        self.calls.append(path)
        self.release.wait(timeout=10)


@pytest.fixture
def blocking() -> Iterator[_Blocking]:
    fsync = _Blocking()
    yield fsync
    fsync.release.set()  # let the helper thread end with the test


def _fsync_threads(name: str) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == f"fsync-{name}" and t.is_alive()]


@pytest.fixture(autouse=True)
def _no_helper_thread_left() -> Iterator[None]:
    """Every test ends its movers' helper threads before the next one starts.

    A helper thread a test leaves running logs into the ``durable.log`` the
    next test patches: a sync that ends after a ``blocking`` test's teardown
    released it is reported as ``segment.sync_late`` in a test that counts
    those (gate run 40). Torn down after ``blocking``, which releases them.
    Threads another module left in this worker are not this test's to judge.
    """
    before = {t for t in threading.enumerate() if t.name.startswith("fsync-")}
    yield
    deadline = time.monotonic() + 5
    left = [t for t in threading.enumerate() if t.name.startswith("fsync-") and t not in before]
    for thread in left:
        thread.join(max(0.0, deadline - time.monotonic()))
    assert not [t.name for t in left if t.is_alive()], "a helper thread outlived its test"


@pytest.mark.unit
class TestOrder:
    """The file is synced before the move, its new directory after."""

    def test_file_before_replace_directory_after(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        dst = data_dir / "promoted.wav"
        seen: list[tuple[Path, bool, bool, bool]] = []

        def record(path: Path, *, directory: bool) -> None:
            seen.append((path, directory, src.exists(), dst.exists()))

        result = DurableMover("raw", fsync=record).move(src, dst)

        assert seen == [(src, False, True, False), (data_dir, True, False, True)]
        assert result.durable
        assert result.reason is None
        assert dst.read_bytes().startswith(b"RIFF")

    def test_real_fsync_of_file_and_directory(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)

        fsync_path(src, directory=False)
        fsync_path(data_dir, directory=True)
        result = DurableMover("raw").move(src, data_dir / "promoted.wav")

        assert result.durable
        assert result.sync_s >= 0.0


@pytest.mark.unit
class TestFailurePaths:
    """A sync that fails still moves the file; a failed move moves nothing."""

    def test_failing_file_sync_moves_without_directory_sync(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        dst = data_dir / "promoted.wav"
        calls: list[bool] = []

        def fail(path: Path, *, directory: bool) -> None:
            calls.append(directory)
            raise OSError(5, "Input/output error")

        with patch.object(durable, "log") as mock_log:
            result = DurableMover("raw", fsync=fail).move(src, dst)

        assert calls == [False]  # the directory is not synced after a failed file
        assert dst.exists() and not src.exists()
        assert (result.durable, result.reason) == (False, SYNC_FAILED)
        assert mock_log.error.call_args.args[0] == "segment.sync_failed"
        assert mock_log.warning.call_args.args[0] == "segment.not_durable"

    def test_failing_directory_sync_is_not_durable(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        dst = data_dir / "promoted.wav"

        def fail_directory(path: Path, *, directory: bool) -> None:
            if directory:
                raise OSError(5, "Input/output error")

        with patch.object(durable, "log"):
            result = DurableMover("raw", fsync=fail_directory).move(src, dst)

        assert dst.exists()
        assert (result.durable, result.reason) == (False, SYNC_FAILED)

    def test_failed_replace_leaves_the_file_in_the_buffer(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        mover = DurableMover("raw", fsync=lambda p, *, directory: None)

        with pytest.raises(OSError):
            mover.move(src, data_dir / "missing" / "promoted.wav")

        assert src.exists()


@pytest.mark.unit
class TestHangingDisk:
    """A sync that hangs costs durability, never promotion, and nothing piles up."""

    def test_hanging_sync_moves_the_file_within_the_wait(
        self, tmp_path: Path, blocking: _Blocking
    ) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        dst = data_dir / "promoted.wav"
        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=blocking)

        started = time.monotonic()
        with patch.object(durable, "log"):
            result = mover.move(src, dst)

        assert time.monotonic() - started < _TIMEOUT_S + 1.0
        assert dst.exists() and not src.exists()
        assert (result.durable, result.reason) == (False, SYNC_TIMEOUT)
        assert mover.sync_pending

    def test_while_a_sync_hangs_the_next_segments_skip_it(
        self, tmp_path: Path, blocking: _Blocking
    ) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("skipping", timeout_s=_TIMEOUT_S, fsync=blocking)

        with patch.object(durable, "log"):
            mover.move(_segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav")
            started = time.monotonic()
            results = [
                mover.move(_segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav")
                for n in range(2, 12)
            ]

        assert time.monotonic() - started < 1.0  # no wait at all while skipping
        assert {(r.durable, r.reason) for r in results} == {(False, SYNC_PENDING)}
        assert len(blocking.calls) == 1  # one sync outstanding, never a second
        assert len(_fsync_threads("skipping")) == 1
        assert sorted(p.name for p in data_dir.iterdir()) == sorted(
            f"{n}.wav" for n in range(1, 12)
        )

    def test_durable_again_once_the_sync_returns(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        release = threading.Event()
        calls: list[Path] = []

        def fsync(path: Path, *, directory: bool) -> None:
            calls.append(path)
            if len(calls) == 1:  # only the first sync hangs
                release.wait(timeout=10)

        mover = DurableMover("raw", fsync=fsync)
        with patch.object(durable, "log") as mock_log:
            mover.move(
                _segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav", wait_s=_TIMEOUT_S
            )
            release.set()
            _wait_for(lambda: not mover.sync_pending)
            result = mover.move(_segment(buffer_dir, "s_00000002.wav"), data_dir / "2.wav")

        assert result.durable
        again = [c for c in mock_log.info.call_args_list if c.args[0] == "segment.durable_again"]
        assert [c.kwargs for c in again] == [{"stream": "raw", "after": 1}]


@pytest.mark.unit
class TestReporting:
    """What a stream's promotions cost shows in the log without a line per segment."""

    def test_not_durable_is_logged_at_powers_of_two(
        self, tmp_path: Path, blocking: _Blocking
    ) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=blocking)

        with patch.object(durable, "log") as mock_log:
            for n in range(1, 10):
                mover.move(_segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav")

        streaks = [c.kwargs["in_a_row"] for c in mock_log.warning.call_args_list]
        assert streaks == [1, 2, 4, 8]

    def test_slow_durable_sync_is_logged_with_its_duration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        monkeypatch.setattr(durable, "SYNC_SLOW_S", 0.0)
        mover = DurableMover("raw", fsync=lambda p, *, directory: None)

        with patch.object(durable, "log") as mock_log:
            result = mover.move(_segment(buffer_dir), data_dir / "promoted.wav")

        assert result.durable
        call = mock_log.warning.call_args
        assert call.args[0] == "segment.sync_slow"
        assert call.kwargs["sync_s"] == round(result.sync_s, 3)


def _late(mock_log: MagicMock, stream: str) -> list[dict[str, Any]]:
    """The ``segment.sync_late`` reports of one stream."""
    return [
        c.kwargs
        for c in mock_log.info.call_args_list
        if c.args[0] == "segment.sync_late" and c.kwargs["stream"] == stream
    ]


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)


class _Slow:
    """An fsync that answers, but only after ``delay_s``; records overlap."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.synced: list[tuple[Path, bool]] = []
        self.running = 0
        self.max_running = 0
        self._lock = threading.Lock()

    def __call__(self, path: Path, *, directory: bool) -> None:
        with self._lock:
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        time.sleep(self.delay_s)
        with self._lock:
            self.running -= 1
            self.synced.append((path, directory))


@pytest.mark.unit
class TestOneWaitPerMove:
    """A slow disk that answers within the timeout still costs one wait per move."""

    def test_two_syncs_share_one_wait(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        timeout_s = 0.5
        slow = _Slow(0.9 * timeout_s)  # each sync alone is below the timeout
        mover = DurableMover("one-wait", timeout_s=timeout_s, fsync=slow)
        dst = data_dir / "promoted.wav"

        started = time.monotonic()
        with patch.object(durable, "log") as mock_log:
            result = mover.move(_segment(buffer_dir), dst)
            waited = time.monotonic() - started
            assert mover.wait_idle(5)

        # One wait ends at 0.5 s; a wait per sync would end at 0.9 s at the earliest.
        assert waited < 0.8
        assert (result.durable, result.reason) == (False, SYNC_TIMEOUT)
        # The syncs finished after the move stopped waiting, and said so.
        assert slow.synced == [(buffer_dir / "a1b2c3d4_00000001.wav", False), (data_dir, True)]
        late = _late(mock_log, "one-wait")
        assert len(late) == 1
        assert late[0]["cause"] == "slow"

    def test_a_shorter_budget_waits_less(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("raw", timeout_s=0.5, fsync=_Slow(0.5))

        started = time.monotonic()
        with patch.object(durable, "log"):
            result = mover.move(_segment(buffer_dir), data_dir / "promoted.wav", wait_s=0.05)
            waited = time.monotonic() - started
            assert mover.wait_idle(5)

        assert waited < 0.3  # the mover's own 0.5 s would end later
        assert result.reason == SYNC_TIMEOUT

    def test_no_wait_moves_at_once_and_syncs_afterwards(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        slow = _Slow(0.5)
        mover = DurableMover("orphans", timeout_s=_TIMEOUT_S, fsync=slow)
        dst = data_dir / "promoted.wav"

        started = time.monotonic()
        with patch.object(durable, "log") as mock_log:
            result = mover.move(_segment(buffer_dir), dst, defer=True)
            waited = time.monotonic() - started
            assert dst.exists()
            assert mover.wait_idle(5)

        assert waited < 0.25  # waiting for the first sync alone would take 0.5 s
        assert (result.durable, result.reason) == (False, SYNC_DEFERRED)
        assert slow.synced == [(dst, False), (data_dir, True)]
        mock_log.warning.assert_not_called()  # told not to wait: not news


@pytest.mark.unit
class TestOneWorker:
    """However many callers, a mover has at most one sync outstanding."""

    def test_concurrent_moves_never_overlap_syncs(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        slow = _Slow(0.05)
        mover = DurableMover("shared", timeout_s=_TIMEOUT_S, fsync=slow)
        destinations: list[Path] = []

        def caller(tag: str) -> None:
            for n in range(5):
                src = _segment(buffer_dir, f"{tag}_{n:08d}.wav")
                dst = data_dir / f"{tag}_{n}.wav"
                destinations.append(dst)
                mover.move(src, dst)

        with patch.object(durable, "log"):
            threads = [threading.Thread(target=caller, args=(tag,)) for tag in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            assert mover.wait_idle(10)

        assert slow.max_running == 1
        assert len(_fsync_threads("shared")) == 0
        # Every file was synced once, before its move or as debt after it.
        assert len([path for path, directory in slow.synced if not directory]) == 10
        assert (data_dir, True) in slow.synced
        assert all(dst.exists() for dst in destinations)


@pytest.mark.unit
class TestCatchUp:
    """What moved without its syncs is synced once the disk answers again."""

    def test_debt_is_synced_after_the_hang(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        release = threading.Event()
        synced: list[tuple[str, bool]] = []

        def fsync(path: Path, *, directory: bool) -> None:
            if not synced:
                release.wait(timeout=10)
            synced.append((path.name, directory))

        mover = DurableMover("catch-up", timeout_s=_TIMEOUT_S, fsync=fsync)
        with patch.object(durable, "log") as mock_log:
            mover.move(_segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav")
            for n in range(2, 5):
                mover.move(_segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav")
            release.set()
            assert mover.wait_idle(5)

        files = [name for name, directory in synced if not directory]
        assert files == ["s_00000001.wav", "2.wav", "3.wav", "4.wav"]
        assert synced[-1] == ("raw", True)  # the directory after the debt's files
        late = _late(mock_log, "catch-up")
        assert sum(k["files"] for k in late) == 4
        assert {k["cause"] for k in late} == {"slow"}

    def test_a_move_told_not_to_wait_is_caught_up_as_deferred(self, tmp_path: Path) -> None:
        """The final pass of a stop and the rescue: their catch-up is no slow disk."""
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("deferred", timeout_s=_TIMEOUT_S, fsync=lambda p, *, directory: None)

        with patch.object(durable, "log") as mock_log:
            for n in range(1, 3):
                mover.move(
                    _segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav", defer=True
                )
            assert mover.wait_idle(5)

        late = _late(mock_log, "deferred")
        assert sum(k["files"] for k in late) == sum(k["deferred"] for k in late) == 2
        assert {k["cause"] for k in late} == {"deferred"}

    def test_a_pass_that_spent_its_budget_is_slow_not_deferred(self, tmp_path: Path) -> None:
        """A pass's later files move with ``wait_s=0``: a slow card, not a stop (review M1)."""
        buffer_dir, data_dir = _dirs(tmp_path)
        release = threading.Event()
        calls: list[Path] = []

        def fsync(path: Path, *, directory: bool) -> None:
            calls.append(path)
            if len(calls) == 1:  # the first file's sync outlasts the pass's budget
                release.wait(timeout=10)

        mover = DurableMover("budget", timeout_s=_TIMEOUT_S, fsync=fsync)
        with patch.object(durable, "log") as mock_log:
            # One pass of three closed segments, as _poll_and_promote moves them
            first = mover.move(_segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav")
            rest = [
                mover.move(
                    _segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav", wait_s=0.0
                )
                for n in (2, 3)
            ]
            release.set()
            assert mover.wait_idle(5)

        assert first.reason == SYNC_TIMEOUT
        assert {r.reason for r in rest} == {SYNC_PENDING}
        late = _late(mock_log, "budget")
        assert sum(k["files"] for k in late) == 3
        assert {k["cause"] for k in late} == {"slow"}
        not_durable = [
            c.kwargs["in_a_row"]
            for c in mock_log.warning.call_args_list
            if c.args[0] == "segment.not_durable"
        ]
        assert not_durable == [1, 2]  # files 1 and 2 of the pass; 3 is no power of two

    def test_a_spent_budget_with_an_idle_helper_is_a_timeout(self, tmp_path: Path) -> None:
        """The helper ended just inside the budget: the next file is still not news-free."""
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("spent", fsync=lambda p, *, directory: None)

        with patch.object(durable, "log") as mock_log:
            result = mover.move(_segment(buffer_dir), data_dir / "1.wav", wait_s=0.0)
            assert mover.wait_idle(5)

        assert result.reason == SYNC_TIMEOUT
        assert {k["cause"] for k in _late(mock_log, "spent")} == {"slow"}
        assert [c.args[0] for c in mock_log.warning.call_args_list] == ["segment.not_durable"]

    def test_debt_is_bounded(self, tmp_path: Path, blocking: _Blocking) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=blocking, debt_max=3)

        with patch.object(durable, "log") as mock_log:
            mover.move(_segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav")
            for n in range(2, 12):
                mover.move(_segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav")

        dropped = [
            c.kwargs["dropped"]
            for c in mock_log.warning.call_args_list
            if c.args[0] == "segment.sync_debt_full"
        ]
        assert dropped == [1, 2, 4]  # 10 in debt, 3 kept, 7 dropped

    def test_pending_reports_the_age_of_the_hanging_sync(
        self, tmp_path: Path, blocking: _Blocking
    ) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=blocking)

        with patch.object(durable, "log"):
            mover.move(_segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav")
            second_started = time.monotonic()
            result = mover.move(_segment(buffer_dir, "s_00000002.wav"), data_dir / "2.wav")

        assert result.reason == SYNC_PENDING
        # Its age counts from before the hanging sync began, however late that was.
        assert result.sync_s >= second_started - blocking.entered


@pytest.mark.unit
class TestLateResults:
    """A sync that ends after its move stopped waiting is still reported."""

    def test_late_failure_is_logged(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        release = threading.Event()

        def fail_late(path: Path, *, directory: bool) -> None:
            release.wait(timeout=10)
            raise OSError(errno.EIO, "Input/output error")

        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=fail_late)
        with patch.object(durable, "log") as mock_log:
            result = mover.move(_segment(buffer_dir), data_dir / "promoted.wav")
            assert result.reason == SYNC_TIMEOUT
            mock_log.error.assert_not_called()
            release.set()
            assert mover.wait_idle(5)

        (call,) = mock_log.error.call_args_list
        assert call.args[0] == "segment.sync_failed"
        assert "EIO" in call.kwargs["error"] or "Input/output" in call.kwargs["error"]


@pytest.mark.unit
class TestPermanentFailure:
    """A filesystem that refuses every directory sync does not flood the log."""

    def test_errors_are_logged_at_powers_of_two(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)

        def refuse_directory(path: Path, *, directory: bool) -> None:
            if directory:
                raise OSError(errno.EINVAL, "Invalid argument")

        mover = DurableMover("raw", fsync=refuse_directory)
        with patch.object(durable, "log") as mock_log:
            results = [
                mover.move(_segment(buffer_dir, f"s_{n:08d}.wav"), data_dir / f"{n}.wav")
                for n in range(1, 21)
            ]

        assert {r.reason for r in results} == {SYNC_FAILED}
        streaks = [c.kwargs["in_a_row"] for c in mock_log.error.call_args_list]
        assert streaks == [1, 2, 4, 8, 16]


def _xattrs_supported(directory: Path) -> bool:
    probe = directory / ".xattr-probe"
    probe.write_bytes(b"")
    try:
        os.setxattr(probe, TARGET_XATTR, b"x.wav")
    except OSError:
        return False
    finally:
        probe.unlink()
    return True


@pytest.mark.unit
class TestTargetName:
    """A moved file carries its name in data/, for a rescue after an undone move."""

    def test_the_name_travels_with_the_file(self, tmp_path: Path) -> None:
        if not _xattrs_supported(tmp_path):
            pytest.skip("filesystem without user xattrs")
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        dst = data_dir / "2026-12-06T10-00-00Z_10s_a1b2c3d4_00000001_unsynced.wav"

        DurableMover("raw", fsync=lambda p, *, directory: None).move(src, dst)

        assert recorded_target(dst) == dst.name

    @pytest.mark.parametrize(
        "value",
        [
            b"../escape.wav",
            b"2026-12-06T10-00-00Z_10s_a1b2c3d4_00000001.wav\x00",
            b"sub/2026-12-06T10-00-00Z_10s_a1b2c3d4_00000001.wav",
            b"2026-12-06T10-00-00Z_10s_a1b2c3d4_00000001.flac",
            b"2026-12-06T10-00-00Z_10s_A1B2C3D4_00000001.wav",
            b"\xff\xfe.wav",
            b"",
        ],
    )
    def test_an_implausible_name_is_ignored(self, tmp_path: Path, value: bytes) -> None:
        if not _xattrs_supported(tmp_path):
            pytest.skip("filesystem without user xattrs")
        path = tmp_path / "x.wav"
        path.write_bytes(b"")
        os.setxattr(path, TARGET_XATTR, value)

        assert recorded_target(path) is None

    def test_a_refused_xattr_is_logged_once_per_kind(self, tmp_path: Path) -> None:
        """A filesystem without user xattrs: the move goes on, one warning per errno."""
        buffer_dir, data_dir = _dirs(tmp_path)
        mover = DurableMover("raw", fsync=lambda p, *, directory: None)

        def refuse(*args: object) -> None:
            raise OSError(errno.ENOTSUP, "Operation not supported")

        with patch.object(durable.os, "setxattr", refuse), patch.object(durable, "log") as log:
            for n in range(5):
                mover.move(_segment(buffer_dir, f"a1b2c3d4_{n:08d}.wav"), data_dir / f"{n}.wav")

        assert len(list(data_dir.iterdir())) == 5
        warned = [
            c for c in log.warning.call_args_list if c.args[0] == "segment.target_xattr_failed"
        ]
        assert [c.kwargs["errno"] for c in warned] == [errno.ENOTSUP]


@pytest.mark.unit
class TestHelperThread:
    """No failure of the helper thread leaves move() or strands work (N-M1, N-M2)."""

    def test_a_thread_that_cannot_start_costs_durability_only(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        synced: list[Path] = []
        mover = DurableMover("raw", fsync=lambda p, *, directory: synced.append(p))

        with (
            patch.object(durable.threading.Thread, "start", side_effect=RuntimeError("no thread")),
            patch.object(durable, "log") as log,
        ):
            first = mover.move(_segment(buffer_dir, "a1b2c3d4_00000001.wav"), data_dir / "1.wav")
            second = mover.move(
                _segment(buffer_dir, "a1b2c3d4_00000002.wav"), data_dir / "2.wav", wait_s=0.0
            )

        assert (first.durable, first.reason) == (False, SYNC_UNAVAILABLE)
        assert second.reason == SYNC_UNAVAILABLE
        assert sorted(p.name for p in data_dir.iterdir()) == ["1.wav", "2.wav"]
        assert [c.args[0] for c in log.error.call_args_list].count("segment.sync_thread_failed")
        # Not idle: two files still wait for a thread to sync them.
        assert not mover.wait_idle(0.05)

        # Not latched: once a thread starts again, the next move is durable and
        # the moves before it are synced as debt.
        third = mover.move(_segment(buffer_dir, "a1b2c3d4_00000003.wav"), data_dir / "3.wav")
        assert third.durable
        assert mover.wait_idle(5)
        assert {data_dir / "1.wav", data_dir / "2.wav"} <= set(synced)

    def test_debt_added_as_the_worker_ends_is_never_stranded(self, tmp_path: Path) -> None:
        """Many deferred moves racing the worker's exit: every one is synced (N-M1)."""
        buffer_dir, data_dir = _dirs(tmp_path)
        synced: set[Path] = set()
        lock = threading.Lock()

        def record(path: Path, *, directory: bool) -> None:
            if not directory:
                with lock:
                    synced.add(path)

        mover = DurableMover("raw", fsync=record)
        moved: list[Path] = []
        for n in range(200):
            dst = data_dir / f"{n}.wav"
            mover.move(_segment(buffer_dir, f"a1b2c3d4_{n:08d}.wav"), dst, defer=True)
            moved.append(dst)
            if n % 7 == 0:
                time.sleep(0.001)  # let the worker drain and try to exit

        assert mover.wait_idle(10)
        assert set(moved) <= synced
        assert not mover.sync_pending
