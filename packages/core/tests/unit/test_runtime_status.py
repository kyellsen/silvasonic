"""Unit tests for silvasonic.core.runtime_status (ADR-0041 §5)."""

import os
from pathlib import Path

import pytest
from silvasonic.core import runtime_status
from silvasonic.core.runtime_status import (
    MAX_STATUS_BYTES,
    STATUS_FILE,
    Freshness,
    RuntimeSettings,
    StatusFile,
    StatusFileWriter,
    read_status_files,
    status_dir_name,
)
from silvasonic.core.schemas.status import (
    HEARTBEAT_TTL_MIN_S,
    HeartbeatPayload,
)


def _payload(interval_s: float | None) -> HeartbeatPayload:
    return HeartbeatPayload(
        service="recorder",
        instance_id="mic-01",
        timestamp=0.0,
        health={},
        activity="idle",
        meta={},
        interval_s=interval_s,
    )


@pytest.mark.unit
class TestStaleAfter:
    """When a status counts as gone."""

    def test_default_interval_gives_the_minimum(self) -> None:
        """A writer without ``interval_s`` is judged by the default interval."""
        assert _payload(None).stale_after_s == HEARTBEAT_TTL_MIN_S

    def test_long_interval_scales(self) -> None:
        """Three missed intervals of 20 s are 60 s."""
        assert _payload(20.0).stale_after_s == 60.0

    def test_short_interval_keeps_the_minimum(self) -> None:
        """A fast writer is not judged stale sooner than the minimum."""
        assert _payload(1.0).stale_after_s == HEARTBEAT_TTL_MIN_S

    def test_interval_must_be_positive(self) -> None:
        """Zero is no interval."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            _payload(0.0)


@pytest.mark.unit
class TestStatusDirName:
    """Which instance ids can name a directory."""

    @pytest.mark.parametrize(
        "instance_id",
        ["recorder", "fleet-agent", "1234-5678-ABC.d_e", "alsa-card2", "usb-1d6b-0003-port3"],
    )
    def test_safe_names_pass_unchanged(self, instance_id: str) -> None:
        """Ids the station hands out today are used as they are."""
        assert status_dir_name(instance_id) == instance_id

    @pytest.mark.parametrize("instance_id", ["", ".", "..", ".hidden", "a/b", "a b", "x" * 129])
    def test_unsafe_names_are_refused(self, instance_id: str) -> None:
        """No separator, no leading dot, no space, no overlong name."""
        assert status_dir_name(instance_id) is None


@pytest.mark.unit
class TestRuntimeSettings:
    """Where the runtime directory is, from the environment."""

    def test_unset_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without the variable, nothing is written or read."""
        monkeypatch.delenv("SILVASONIC_RUNTIME_PATH", raising=False)
        assert RuntimeSettings().SILVASONIC_RUNTIME_PATH is None

    def test_read_from_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The variable names the directory."""
        monkeypatch.setenv("SILVASONIC_RUNTIME_PATH", "/run/silvasonic")
        assert Path("/run/silvasonic") == RuntimeSettings().SILVASONIC_RUNTIME_PATH


@pytest.mark.unit
class TestStatusFileWriter:
    """Writing one instance's status file."""

    def test_for_instance_without_runtime_path(self) -> None:
        """No runtime path, no writer."""
        assert StatusFileWriter.for_instance(None, "recorder") is None

    def test_for_instance_with_unsafe_id(self, tmp_path: Path) -> None:
        """An id that cannot be a directory name gets no writer."""
        assert StatusFileWriter.for_instance(tmp_path, "../escape") is None

    def test_writes_into_the_instance_directory(self, tmp_path: Path) -> None:
        """The file lands at ``<runtime>/<instance>/status.json``; no temporary is left."""
        writer = StatusFileWriter.for_instance(tmp_path, "recorder")
        assert writer is not None
        assert writer.write('{"a": 1}') is True
        assert (tmp_path / "recorder" / STATUS_FILE).read_text() == '{"a": 1}'
        assert sorted(p.name for p in (tmp_path / "recorder").iterdir()) == [STATUS_FILE]

    def test_replaces_the_previous_document(self, tmp_path: Path) -> None:
        """A second write replaces the first whole."""
        writer = StatusFileWriter(tmp_path / "api")
        writer.write('{"long": "first document"}')
        writer.write("{}")
        assert writer.path.read_text() == "{}"

    def test_never_creates_the_runtime_directory(self, tmp_path: Path) -> None:
        """A missing runtime directory is a failure, not a private copy."""
        writer = StatusFileWriter(tmp_path / "missing-runtime" / "api")
        assert writer.write("{}") is False
        assert not (tmp_path / "missing-runtime").exists()

    def test_failure_is_reported_not_raised_and_recovers(self, tmp_path: Path) -> None:
        """An unwritable directory returns False; a later write succeeds again."""
        directory = tmp_path / "api"
        directory.mkdir()
        directory.chmod(0o500)
        writer = StatusFileWriter(directory)
        try:
            if os.access(directory, os.W_OK):
                pytest.skip("running with permissions that ignore the mode")
            assert writer.write("{}") is False
            assert writer.write("{}") is False
        finally:
            directory.chmod(0o700)
        assert writer.write("{}") is True

    def test_a_document_over_the_readers_limit_is_logged_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """L-f: a reader drops such a file, so the writer says so, once until it fits again."""
        warnings: list[tuple[str, dict[str, object]]] = []
        monkeypatch.setattr(
            runtime_status.logger,
            "warning",
            lambda event, **kw: warnings.append((event, kw)),
        )
        writer = StatusFileWriter(tmp_path / "api")
        (tmp_path / "api").mkdir()
        large = '{"x": "' + "a" * MAX_STATUS_BYTES + '"}'
        assert writer.write(large) is True
        assert writer.write(large) is True
        assert [event for event, _ in warnings] == ["status_file_too_large"]
        assert warnings[0][1]["limit"] == MAX_STATUS_BYTES
        assert writer.write("{}") is True
        assert writer.write(large) is True
        assert [event for event, _ in warnings].count("status_file_too_large") == 2


@pytest.mark.unit
class TestReadStatusFiles:
    """Listing every instance's status file."""

    def test_reads_each_instance(self, tmp_path: Path) -> None:
        """Every directory with a status file is one entry."""
        for name, body in [("api", b"{}"), ("controller", b'{"x": 1}')]:
            (tmp_path / name).mkdir()
            (tmp_path / name / STATUS_FILE).write_bytes(body)
        found = {s.instance: s.document for s in read_status_files(tmp_path)}
        assert found == {"api": b"{}", "controller": b'{"x": 1}'}

    def test_skips_what_is_not_a_status(self, tmp_path: Path) -> None:
        """A loose file, a directory without status, a hidden or linked entry are left out."""
        (tmp_path / "loose.json").write_text("{}")
        (tmp_path / "empty").mkdir()
        (tmp_path / ".hidden").mkdir()
        (tmp_path / ".hidden" / STATUS_FILE).write_text("{}")
        (tmp_path / "real").mkdir()
        (tmp_path / "real" / STATUS_FILE).write_text("{}")
        (tmp_path / "link").symlink_to(tmp_path / "real")
        assert [s.instance for s in read_status_files(tmp_path)] == ["real"]

    def test_missing_runtime_directory_raises(self, tmp_path: Path) -> None:
        """A reader must tell "no directory" from "no services"."""
        with pytest.raises(OSError):
            read_status_files(tmp_path / "missing")

    def test_records_the_modification_time(self, tmp_path: Path) -> None:
        """The entry carries the file's mtime in nanoseconds."""
        (tmp_path / "api").mkdir()
        path = tmp_path / "api" / STATUS_FILE
        path.write_text("{}")
        os.utime(path, ns=(1_000_000_000, 2_000_000_000))
        (status,) = read_status_files(tmp_path)
        assert status.mtime_ns == 2_000_000_000


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.mark.unit
class TestFreshness:
    """Ages measured on the reader's own monotonic clock."""

    def test_first_seen_is_aged_by_wall_clock(self) -> None:
        """A file seen first is as old as its mtime says, never negative."""
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        ages = freshness.ages(
            [StatusFile("old", b"", int(950e9)), StatusFile("future", b"", int(2_000e9))]
        )
        assert ages == {"old": pytest.approx(50.0), "future": 0.0}

    def test_unchanged_file_ages_with_the_monotonic_clock(self) -> None:
        """A wall-clock jump does not age a file; monotonic time does."""
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        status = StatusFile("api", b"", int(1_000e9))
        freshness.ages([status])
        wall.now += 86_400.0  # first time sync: a day ahead
        mono.now += 5.0
        assert freshness.ages([status]) == {"api": pytest.approx(5.0)}

    def test_changed_file_is_as_old_as_its_mtime(self) -> None:
        """A file written just before this look is fresh."""
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        freshness.ages([StatusFile("api", b"", int(990e9))])
        mono.now += 60.0
        wall.now += 60.0
        assert freshness.ages([StatusFile("api", b"", int(1_058e9))]) == {"api": pytest.approx(2.0)}

    def test_after_a_long_gap_a_dead_writer_is_stale(self) -> None:
        """Written once after the last look, then dead: a look 300 s later sees it old.

        The API looks only when asked; a Recorder that wrote a last beat
        just after one request and then died must not look alive at the next.
        """
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        freshness.ages([StatusFile("mic", b"", int(995e9))])
        mono.now += 300.0
        wall.now += 300.0
        ages = freshness.ages([StatusFile("mic", b"", int(1_005e9))])  # last beat, then dead
        assert ages["mic"] == pytest.approx(295.0)

    def test_a_wall_clock_jump_ages_a_change_no_more_than_the_gap(self) -> None:
        """A first time sync puts the clock a day ahead: a change is at most as old as the gap."""
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        freshness.ages([StatusFile("api", b"", int(999e9))])
        mono.now += 5.0
        wall.now += 86_400.0
        ages = freshness.ages([StatusFile("api", b"", int(1_004e9))])  # before the jump
        assert ages["api"] == pytest.approx(5.0)

    def test_an_mtime_in_the_future_is_fresh(self) -> None:
        """A wall clock set back makes a new mtime look ahead: age 0, never negative."""
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        freshness.ages([StatusFile("api", b"", int(990e9))])
        mono.now += 10.0
        assert freshness.ages([StatusFile("api", b"", int(5_000e9))]) == {"api": 0.0}

    def test_gone_instance_is_forgotten(self) -> None:
        """An instance that reappears is aged as first seen again."""
        mono, wall = _Clock(100.0), _Clock(1_000.0)
        freshness = Freshness(monotonic=mono, wall=wall)
        status = StatusFile("api", b"", int(1_000e9))
        freshness.ages([status])
        freshness.ages([])
        mono.now += 40.0
        wall.now += 40.0
        assert freshness.ages([status]) == {"api": pytest.approx(40.0)}


@pytest.mark.unit
class TestReaderTrustsNoFileType:
    """Another container writes these directories: only plain, small files are read."""

    def test_symlinked_status_is_not_followed(self, tmp_path: Path) -> None:
        """A link to anything in the reader's view is left out."""
        secret = tmp_path / "secret"
        secret.write_text("{}")
        (tmp_path / "rt" / "mic").mkdir(parents=True)
        (tmp_path / "rt" / "mic" / STATUS_FILE).symlink_to(secret)
        assert read_status_files(tmp_path / "rt") == []

    def test_fifo_is_not_waited_on(self, tmp_path: Path) -> None:
        """A FIFO without a writer would block a read forever."""
        (tmp_path / "mic").mkdir()
        os.mkfifo(tmp_path / "mic" / STATUS_FILE)
        assert read_status_files(tmp_path) == []

    def test_oversized_file_is_left_out(self, tmp_path: Path) -> None:
        """A file past the limit is not read into memory."""
        (tmp_path / "mic").mkdir()
        (tmp_path / "mic" / STATUS_FILE).write_bytes(b"x" * (MAX_STATUS_BYTES + 1))
        (tmp_path / "api").mkdir()
        (tmp_path / "api" / STATUS_FILE).write_bytes(b"x" * MAX_STATUS_BYTES)
        assert [s.instance for s in read_status_files(tmp_path)] == ["api"]
