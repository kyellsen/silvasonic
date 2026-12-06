"""Unit tests: the clip sum of ``Storage.breakdown`` (``silvasonic.api.clips``)."""

import os
from pathlib import Path

import pytest
from silvasonic.api import clips


def _clip(workspace: Path, analyzer: str, name: str, size: int) -> Path:
    path = workspace / analyzer / "clips" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


@pytest.mark.unit
class TestClipBytesNow:
    """One walk over the analyzers' clip directories."""

    def test_sums_every_analyzer_and_subdirectory(self, tmp_path: Path) -> None:
        """BirdNET's and the bats worker's clips, nested folders included."""
        _clip(tmp_path, "birdnet", "a.wav", 100)
        _clip(tmp_path, "birdnet", "2026-11-10/b.wav", 20)
        _clip(tmp_path, "bats", "c.wav", 3)
        assert clips.clip_bytes_now(tmp_path, tmp_path) == 123

    def test_other_directories_do_not_count(self, tmp_path: Path) -> None:
        """Only ``clips/`` of a known analyzer: not the Recorder, not an unknown name."""
        _clip(tmp_path, "birdnet", "a.wav", 5)
        (tmp_path / "recorder").mkdir()
        (tmp_path / "recorder" / "seg.wav").write_bytes(b"\0" * 1000)
        _clip(tmp_path, "stranger", "x.wav", 1000)
        (tmp_path / "birdnet" / "model.bin").write_bytes(b"\0" * 1000)
        assert clips.clip_bytes_now(tmp_path, tmp_path) == 5

    def test_links_are_not_followed(self, tmp_path: Path) -> None:
        """A link to a big file elsewhere adds nothing."""
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"\0" * 1000)
        _clip(tmp_path, "birdnet", "a.wav", 7)
        (tmp_path / "birdnet" / "clips" / "link.wav").symlink_to(outside)
        (tmp_path / "birdnet" / "clips" / "dir").symlink_to(tmp_path, target_is_directory=True)
        assert clips.clip_bytes_now(tmp_path, tmp_path) == 7

    def test_no_clip_directory_is_zero(self, tmp_path: Path) -> None:
        """A station whose analyzers kept no clip yet holds none."""
        assert clips.clip_bytes_now(tmp_path, tmp_path) == 0

    def test_unmounted_workspaces_are_unknown(self, tmp_path: Path) -> None:
        """Workspaces that do not exist give ``None``, not 0."""
        assert clips.clip_bytes_now(tmp_path / "absent", tmp_path) is None

    def test_another_filesystem_is_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Workspaces on another device than the recordings are not part of their breakdown."""
        storage = tmp_path / "recordings"
        storage.mkdir()
        real_stat = os.stat

        def stat(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> object:
            result = real_stat(path)
            if Path(path) == storage:
                return os.stat_result((*result[:2], result.st_dev + 1, *result[3:]))
            return result

        monkeypatch.setattr(clips.os, "stat", stat)
        _clip(tmp_path, "birdnet", "a.wav", 5)
        assert clips.clip_bytes_now(tmp_path, storage) is None


@pytest.mark.unit
class TestClipSizes:
    """The kept sum: walked again only once it is old."""

    async def test_kept_until_old(self, tmp_path: Path) -> None:
        """Within the time to live a new clip does not show; after it, it does."""
        now = [0.0]
        sizes = clips.ClipSizes(ttl=300, clock=lambda: now[0])
        _clip(tmp_path, "birdnet", "a.wav", 10)
        assert await sizes.get(tmp_path, tmp_path) == 10
        _clip(tmp_path, "birdnet", "b.wav", 5)
        now[0] = 299
        assert await sizes.get(tmp_path, tmp_path) == 10
        now[0] = 300
        assert await sizes.get(tmp_path, tmp_path) == 15

    async def test_other_paths_walk_at_once(self, tmp_path: Path) -> None:
        """A sum of other paths is never served for these."""
        sizes = clips.ClipSizes(ttl=300, clock=lambda: 0.0)
        first, second = tmp_path / "one", tmp_path / "two"
        _clip(first, "birdnet", "a.wav", 1)
        _clip(second, "birdnet", "a.wav", 2)
        assert await sizes.get(first, first) == 1
        assert await sizes.get(second, second) == 2
