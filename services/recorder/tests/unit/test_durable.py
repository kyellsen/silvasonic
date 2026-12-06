"""Unit tests for silvasonic.recorder.durable: order, bounds and failure paths."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from silvasonic.recorder import durable
from silvasonic.recorder.durable import (
    SYNC_FAILED,
    SYNC_PENDING,
    SYNC_TIMEOUT,
    DurableMover,
    fsync_path,
)

# Short enough to keep the tests fast, long enough for a sync on a loaded runner.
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

    def __call__(self, path: Path, *, directory: bool) -> None:
        self.calls.append(path)
        self.release.wait(timeout=10)


@pytest.fixture
def blocking() -> Iterator[_Blocking]:
    fsync = _Blocking()
    yield fsync
    fsync.release.set()  # let the helper thread end with the test


def _fsync_threads(name: str) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == f"fsync-{name}" and t.is_alive()]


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

        result = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=record).move(src, dst)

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
            result = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=fail).move(src, dst)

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
            result = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=fail_directory).move(src, dst)

        assert dst.exists()
        assert (result.durable, result.reason) == (False, SYNC_FAILED)

    def test_failed_replace_leaves_the_file_in_the_buffer(self, tmp_path: Path) -> None:
        buffer_dir, data_dir = _dirs(tmp_path)
        src = _segment(buffer_dir)
        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=lambda p, *, directory: None)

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

        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=fsync)
        with patch.object(durable, "log") as mock_log:
            mover.move(_segment(buffer_dir, "s_00000001.wav"), data_dir / "1.wav")
            release.set()
            _wait_for(lambda: not mover.sync_pending)
            result = mover.move(_segment(buffer_dir, "s_00000002.wav"), data_dir / "2.wav")

        assert result.durable
        mock_log.info.assert_called_once_with("segment.durable_again", stream="raw", after=1)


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
        mover = DurableMover("raw", timeout_s=_TIMEOUT_S, fsync=lambda p, *, directory: None)

        with patch.object(durable, "log") as mock_log:
            result = mover.move(_segment(buffer_dir), data_dir / "promoted.wav")

        assert result.durable
        call = mock_log.warning.call_args
        assert call.args[0] == "segment.sync_slow"
        assert call.kwargs["sync_s"] == round(result.sync_s, 3)


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)
