"""Unit tests for the clip path guard (bug hunt S-03)."""

from __future__ import annotations

from pathlib import Path

import pytest
from silvasonic.processor.clips import resolve_clip

pytestmark = [pytest.mark.unit]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A ``/data`` with BirdNET's clips, a recorder workspace and the database."""
    (tmp_path / "birdnet" / "clips").mkdir(parents=True)
    (tmp_path / "birdnet" / "clips" / "a.wav").write_bytes(b"RIFF")
    (tmp_path / "recorder" / "mic" / "data" / "raw").mkdir(parents=True)
    (tmp_path / "recorder" / "mic" / "data" / "raw" / "seg.wav").write_bytes(b"RIFF")
    (tmp_path / "database").mkdir()
    (tmp_path / "database" / "silvasonic.db").write_bytes(b"SQLite")
    return tmp_path


class TestResolveClip:
    """A clip is unlinked only inside its own analyzer's workspace."""

    def test_clip_in_its_workspace_is_accepted(self, root: Path) -> None:
        """``birdnet`` + ``clips/a.wav`` → ``/data/birdnet/clips/a.wav``."""
        assert resolve_clip(root, "birdnet", "clips/a.wav") == root / "birdnet" / "clips" / "a.wav"

    @pytest.mark.parametrize(
        "clip_path",
        [
            "../recorder/mic/data/raw/seg.wav",
            "clips/../../database/silvasonic.db",
            "../database/silvasonic.db",
            "/etc/passwd",
            ".",
            "",
        ],
    )
    def test_path_leaving_the_workspace_is_refused(self, root: Path, clip_path: str) -> None:
        """A recording, the database, anything outside ``/data/birdnet`` is refused."""
        assert resolve_clip(root, "birdnet", clip_path) is None

    @pytest.mark.parametrize("analyzer", ["recorder", "database", "../recorder", "", "."])
    def test_unknown_analyzer_is_refused(self, root: Path, analyzer: str) -> None:
        """Only an analyzer of ``ANALYZER_MODULES`` has a clip workspace."""
        assert resolve_clip(root, analyzer, "mic/data/raw/seg.wav") is None

    def test_symlink_out_of_the_workspace_is_refused(self, root: Path) -> None:
        """A link inside the workspace that points out of it is followed and refused."""
        link = root / "birdnet" / "clips" / "link.wav"
        link.symlink_to(root / "recorder" / "mic" / "data" / "raw" / "seg.wav")

        assert resolve_clip(root, "birdnet", "clips/link.wav") is None
