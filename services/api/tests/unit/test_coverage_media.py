"""Unit tests: coverage arithmetic (buckets, gaps, spreading) and serving files."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from silvasonic.api import coverage
from silvasonic.api.coverage import (
    Island,
    bucket_starts,
    expected_since,
    gaps_of,
    spread,
)
from silvasonic.api.media import (
    OpenFile,
    analyzer_workspace,
    audio_extension,
    clip_download_name,
    inline_disposition,
    requested_range,
    resolve,
    stored_basename,
)
from silvasonic.apikit.problems import ApiError
from silvasonic.core.database.models import Microphone, Recording
from silvasonic.core.database.schema import migrate
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.ids import uuid7
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

S = 1_000_000  # one second in µs
BERLIN = ZoneInfo("Europe/Berlin")


def utc(*parts: int) -> datetime:
    """A UTC moment."""
    return datetime(*parts, tzinfo=UTC)


@pytest.mark.unit
class TestBuckets:
    """Local hours and days, as UTC starts."""

    def test_days_across_the_clock_change(self) -> None:
        """The day of the autumn switch is 25 hours; each day starts at local midnight."""
        starts = bucket_starts(utc(2026, 10, 24, 22), utc(2026, 10, 26, 23), "day", BERLIN)
        assert starts == [utc(2026, 10, 24, 22), utc(2026, 10, 25, 23)]

    def test_hours_across_the_clock_change(self) -> None:
        """The repeated local hour is two buckets, not one."""
        starts = bucket_starts(utc(2026, 10, 25, 0), utc(2026, 10, 25, 3), "hour", BERLIN)
        assert starts == [utc(2026, 10, 25, 0), utc(2026, 10, 25, 1), utc(2026, 10, 25, 2)]

    def test_half_hour_zone(self) -> None:
        """A zone half an hour off UTC starts its hours at half past."""
        [start] = bucket_starts(
            utc(2026, 11, 9, 6, 10), utc(2026, 11, 9, 6, 20), "hour", ZoneInfo("Asia/Kolkata")
        )
        assert start == utc(2026, 11, 9, 5, 30)


@pytest.mark.unit
class TestGapsAndSpreading:
    """Islands of recordings, spread over buckets."""

    ISLANDS = (
        Island(0, 10 * S, 10 * S),
        Island(11 * S, 20 * S, 9 * S),
        Island(30 * S, 40 * S, 10 * S),
    )

    def test_gaps(self) -> None:
        """A pause within the tolerance is none; the stretch after the last island is one."""
        assert gaps_of(self.ISLANDS, 0, 50 * S) == [(20 * S, 30 * S), (40 * S, 50 * S)]
        assert gaps_of(self.ISLANDS, -10 * S, 15 * S) == [(-10 * S, 0)]
        assert gaps_of((), 0, S) == []  # shorter than the tolerance
        assert gaps_of((), 0, 10 * S) == [(0, 10 * S)]

    def test_spread(self) -> None:
        """Seconds are clipped to each bucket; a gap counts in every bucket it touches."""
        result = spread(self.ISLANDS, (0, 50 * S), [(0, 25 * S), (25 * S, 50 * S)])
        assert result == [(19.0, 25.0, 1), (10.0, 25.0, 2)]

    def test_unexpected_microphone(self) -> None:
        """A microphone that was not expected records seconds but has no gaps."""
        assert spread(self.ISLANDS, None, [(0, 50 * S)]) == [(29.0, 0.0, 0)]

    def test_density(self) -> None:
        """An island with a short segment inside counts what it recorded, not its span."""
        sparse = (Island(0, 100 * S, 50 * S),)
        assert spread(sparse, (0, 100 * S), [(0, 50 * S)]) == [(25.0, 50.0, 0)]
        assert Island(0, 0, 0).density == 1.0

    def test_expected_since(self) -> None:
        """An enabled, enrolled microphone is expected from first sight or first recording."""
        first_seen = utc(2026, 11, 9, 6)
        mic = Microphone(enabled=True, enrollment_state="enrolled", first_seen_at=first_seen)
        assert expected_since(mic, None) == int(first_seen.timestamp() * S)
        assert expected_since(mic, 0) == 0
        mic.enabled = False
        assert expected_since(mic, 0) is None

    def test_bucket_starts_stop_past_the_limit(self) -> None:
        """A window far too long is told by one start beyond the limit, not counted out."""
        zone = ZoneInfo("UTC")
        starts = bucket_starts(utc(1970, 1, 1), utc(2026, 1, 1), "hour", zone, limit=24)
        assert len(starts) == 25
        assert len(bucket_starts(utc(2026, 1, 1), utc(2026, 1, 2), "hour", zone, limit=24)) == 24

    @pytest.mark.parametrize("ppm_key", ["178", "-178"])
    async def test_rate_tracked_178_ppm_runs_have_no_false_gaps(
        self, tmp_path: Path, ppm_key: str
    ) -> None:
        """R10: 6 h of real Recorder ±178 ppm starts form one island with zero gaps."""
        assert coverage.GAP_TOLERANCE.total_seconds() == 2.0
        fixture_path = (
            Path(__file__).resolve().parents[4]
            / "tests"
            / "fixtures"
            / "clk1_r10_starts_178ppm.json"
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        offsets_us: list[int] = fixture["runs"][ppm_key]
        assert len(offsets_us) == 2_160

        db_path = tmp_path / f"coverage_{ppm_key}.db"
        conn = sqlite3.connect(db_path, isolation_level=None)
        migrate(conn)
        conn.close()

        t0 = datetime.fromtimestamp(fixture["wall_origin_us"] / 1_000_000, tz=UTC)
        mic = Microphone(
            id=uuid7(),
            hardware_id=f"hw-clk1-{ppm_key}",
            name="Rate-Tracked Mic",
            serial_number=f"SN-CLK1-{ppm_key}",
            model="UltraMic 384K EVO",
            connection_state="connected",
            enrollment_state="enrolled",
            enabled=True,
            first_seen_at=t0,
            last_seen_at=t0 + timedelta(hours=6),
            hardware={},
        )
        run_id = "c1a70001"
        recordings = [
            Recording(
                id=uuid7(),
                microphone_id=mic.id,
                run_id=run_id,
                sequence=k,
                started_at=t0 + timedelta(microseconds=offset_us),
                duration_s=10.0,
                sample_rate_hz=384_000,
                channels=1,
                raw_path=f"{mic.hardware_id}/data/raw/seg_{k:08d}.flac",
                raw_size_bytes=3_900_000,
                clock_synced=True,
                time_quality="synced",
                analysis_state={},
            )
            for k, offset_us in enumerate(offsets_us)
        ]

        engine = create_station_engine(db_path)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                session.add(mic)
                await session.flush()
                session.add_all(recordings)
                await session.commit()

            # Judge the interior 5 full hours (well before the run end and LIVE_LAG).
            window_end = t0 + timedelta(hours=5)
            async with AsyncSession(engine) as session:
                islands = await coverage.islands_by_microphone(
                    session, to_epoch_us(t0), to_epoch_us(window_end), [mic.id]
                )
                buckets = await coverage.recording_coverage(
                    session,
                    bucket="hour",
                    start=t0,
                    end=window_end,
                    zone=ZoneInfo("UTC"),
                    microphone_ids=[mic.id],
                    now=t0 + timedelta(hours=8),
                )

            assert len(islands[mic.id]) == 1
            assert buckets is not None
            assert len(buckets) == 5
            assert all(b.gap_count == 0 for b in buckets)
        finally:
            await engine.dispose()


def _request(**headers: str) -> Request:
    raw = [
        (name.replace("_", "-").lower().encode(), value.encode()) for name, value in headers.items()
    ]
    return Request({"type": "http", "method": "GET", "headers": raw})


FILE = OpenFile(handle=cast(Any, None), size=100, etag='"64-1"')


@pytest.mark.unit
class TestMediaFiles:
    """Paths stay inside their workspace; one byte range is served."""

    @pytest.mark.parametrize(
        ("headers", "span"),
        [
            ({}, None),
            ({"range": "bytes=0-9"}, (0, 10)),
            ({"range": "bytes=90-"}, (90, 100)),
            ({"range": "bytes=90-500"}, (90, 100)),
            ({"range": "bytes=-10"}, (90, 100)),
            ({"range": "bytes=-500"}, (0, 100)),
            ({"range": "bytes=-0"}, None),
            ({"range": "bytes=9-1"}, None),
            ({"range": "bytes=0-1,5-9"}, None),
            ({"range": "items=0-9"}, None),
            ({"range": "bytes=0-9", "if_range": '"64-1"'}, (0, 10)),
            ({"range": "bytes=0-9", "if_range": '"old"'}, None),
        ],
    )
    def test_range(self, headers: dict[str, str], span: tuple[int, int] | None) -> None:
        """A single, current range is served; anything else gets the whole file."""
        assert requested_range(_request(**headers), FILE) == span

    def test_range_past_the_end(self) -> None:
        """A range that starts past the end is a 416 naming the size."""
        with pytest.raises(ApiError) as caught:
            requested_range(_request(range="bytes=100-"), FILE)
        assert caught.value.status == 416
        assert caught.value.headers == {"Content-Range": "bytes */100"}

    def test_resolve(self, tmp_path: Path) -> None:
        """Relative paths inside the workspace resolve; climbing out, absolute or links don't."""
        base = tmp_path / "recorder"
        (base / "data").mkdir(parents=True)
        (tmp_path / "secret.wav").write_bytes(b"x")
        (base / "data" / "link.wav").symlink_to(tmp_path / "secret.wav")
        assert resolve(base, "data/a.wav") == base.resolve() / "data" / "a.wav"
        for odd in ("../secret.wav", "/etc/hostname", "data/../../secret.wav", "", "data/link.wav"):
            assert resolve(base, odd) is None, odd

    def test_analyzer_workspace(self, tmp_path: Path) -> None:
        """Only a plain module name is a workspace directory."""
        assert analyzer_workspace(tmp_path, "birdnet") == tmp_path / "birdnet"
        for odd in ("../recorder", "BirdNET", "bird/net", ""):
            assert analyzer_workspace(tmp_path, odd) is None, odd

    def test_inline_disposition_accepts_safe_basenames_and_falls_back(self) -> None:
        """Only strict ASCII basenames up to 200 chars reach Content-Disposition."""
        fallback = "0193f1c2_raw.flac"
        for good in (
            "a",
            "2026-12-05T17-38-44Z_10s_run1_0001.flac",
            "A" * 200,
        ):
            assert inline_disposition(good, fallback=fallback) == f'inline; filename="{good}"'

        for bad in (
            None,
            "",
            "A" * 201,
            ".hidden.flac",
            "_leading.flac",
            "-leading.flac",
            "dir/seg.flac",
            r"dir\seg.flac",
            'bad"name.flac',
            "bad\nname.flac",
            "seg.flac\n",
            "bad\rname.flac",
            "vögel.flac",
            "space name.flac",
            "semi;colon.flac",
        ):
            assert inline_disposition(bad, fallback=fallback) == f'inline; filename="{fallback}"', (
                repr(bad)
            )

    def test_stored_basename_and_clip_download_name(self) -> None:
        """Basename extraction drops directories and clip naming guards unsafe stems."""
        assert stored_basename("mic/data/raw/seg.flac") == "seg.flac"
        assert stored_basename("mic/data/raw/") is None
        assert stored_basename("") is None
        assert stored_basename(None) is None

        assert (
            clip_download_name(
                "mic/data/raw/2026-12-05T17-38-44Z_10s_r1_0001.flac", 500, 3500, ".flac"
            )
            == "2026-12-05T17-38-44Z_10s_r1_0001_clip_500-3500.flac"
        )
        assert clip_download_name('mic/data/raw/bad"name.flac', 0, 1000, ".flac") is None
        assert clip_download_name("mic/data/raw/", 0, 1000, ".flac") is None
        # A valid 190-char stem whose clip suffix exceeds 200 chars falls back via disposition.
        long_raw = f"mic/data/raw/{'a' * 190}.flac"
        candidate = clip_download_name(long_raw, 1000, 4000, ".flac")
        assert candidate is not None and len(candidate) > 200
        assert inline_disposition(candidate, fallback="det.flac") == 'inline; filename="det.flac"'

    def test_audio_extension_restricts_to_known_audio_types(self) -> None:
        """Only canonical audio suffixes pass through; unsafe or unknown ones become ``.wav``."""
        assert audio_extension(Path("seg.flac")) == ".flac"
        assert audio_extension(Path("seg.FLAC")) == ".flac"
        assert audio_extension(Path("seg.wav")) == ".wav"
        assert audio_extension(Path("seg")) == ".wav"
        assert audio_extension(Path('seg.w"av')) == ".wav"
        assert audio_extension(Path("seg.wav\n")) == ".wav"
