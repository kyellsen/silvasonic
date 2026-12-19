"""Integration tests: GET /stats/recordings/coverage."""

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from silvasonic.api import coverage
from silvasonic.core.database.models import Microphone, Recording
from silvasonic.core.database.types import to_epoch_us
from sqlalchemy.ext.asyncio import AsyncSession

from ._factories import T0, Station, microphone, recording

URL = "/api/v1/stats/recordings/coverage"


def segments(mic: Microphone, start: datetime, end: datetime, **values: Any) -> list[Recording]:
    """Contiguous 10-second segments from ``start`` to ``end``."""
    count = int((end - start).total_seconds() // 10)
    return [recording(mic, start + timedelta(seconds=10 * i), **values) for i in range(count)]


@pytest.mark.integration
class TestRecordingCoverage:
    """Recorded and expected seconds and gaps per microphone and bucket."""

    async def test_hours_with_a_gap(self, client: httpx.AsyncClient, station: Station) -> None:
        """A ten-minute dropout is one gap; an hour without recordings is all gap."""
        mic = microphone()
        await station.add(mic)
        before = segments(mic, T0, T0 + timedelta(minutes=30))
        # A segment named one second late (start times are whole seconds): no gap.
        before[5].started_at += timedelta(seconds=1)
        after = segments(
            mic,
            T0 + timedelta(minutes=40),
            T0 + timedelta(hours=1),
            deleted_at=T0 + timedelta(days=1),
            deletion_reason="retention",
        )
        await station.add(*before, *after)

        params = {"bucket": "hour", "from": "2026-11-09T06:00:00Z", "to": "2026-11-09T08:00:00Z"}
        response = await client.get(URL, params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["bucket"], body["timezone"]) == ("hour", "UTC")
        assert body["items"] == [
            {
                "start": "2026-11-09T06:00:00Z",
                "microphone_id": str(mic.id),
                "recorded_s": 3000.0,
                "expected_s": 3600.0,
                "gap_count": 1,
            },
            {
                "start": "2026-11-09T07:00:00Z",
                "microphone_id": str(mic.id),
                "recorded_s": 0.0,
                "expected_s": 3600.0,
                "gap_count": 1,
            },
        ]

    async def test_days_in_a_local_time_zone(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A local day starts at local midnight; a part day counts from ``from``."""
        mic = microphone(first_seen_at=T0)
        await station.add(mic)
        await station.add(*segments(mic, T0, T0 + timedelta(hours=1)))
        params = {
            "bucket": "day",
            "timezone": "Europe/Berlin",
            "from": "2026-11-08T23:00:00Z",
            "to": "2026-11-09T23:00:00Z",
        }
        body = (await client.get(URL, params=params)).json()
        assert body["timezone"] == "Europe/Berlin"
        [item] = body["items"]
        assert item["start"] == "2026-11-08T23:00:00Z"
        assert item["recorded_s"] == 3600.0
        # Expected from first_seen_at (06:00 UTC) to the end of the local day.
        assert item["expected_s"] == 17 * 3600.0
        assert item["gap_count"] == 1

    async def test_station_off_is_a_gap(self, client: httpx.AsyncClient, station: Station) -> None:
        """Days the station was off count as expected, connected or not: one gap each.

        Nothing is expected before the microphone was first seen.
        """
        mic = microphone(first_seen_at=T0 - timedelta(days=1), connection_state="disconnected")
        await station.add(mic)
        await station.add(*segments(mic, T0 - timedelta(days=1), T0 - timedelta(hours=23)))
        params = {"bucket": "day", "from": "2026-11-07T00:00:00Z", "to": "2026-11-10T00:00:00Z"}
        body = (await client.get(URL, params=params)).json()
        assert [
            (item["start"], item["recorded_s"], item["expected_s"], item["gap_count"])
            for item in body["items"]
        ] == [
            # First seen at 06:00, recorded one hour, then the station was off.
            ("2026-11-08T00:00:00Z", 3600.0, 18 * 3600.0, 1),
            ("2026-11-09T00:00:00Z", 0.0, 86400.0, 1),
        ]

    async def test_recorded_before_the_window(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """A recording before ``from`` makes the microphone expected from the window's start.

        Even where ``first_seen_at`` is later (a clock set after the first
        recordings): it was there, so the hours without recordings are gaps.
        """
        mic = microphone(first_seen_at=T0 + timedelta(hours=1))
        await station.add(mic)
        await station.add(
            *segments(mic, T0 - timedelta(hours=3), T0 - timedelta(hours=3, seconds=-10))
        )
        params = {"bucket": "hour", "from": "2026-11-09T06:00:00Z", "to": "2026-11-09T08:00:00Z"}
        body = (await client.get(URL, params=params)).json()
        assert [
            (item["start"], item["expected_s"], item["gap_count"]) for item in body["items"]
        ] == [
            ("2026-11-09T06:00:00Z", 3600.0, 1),
            ("2026-11-09T07:00:00Z", 3600.0, 1),
        ]

    async def test_who_is_expected(self, client: httpx.AsyncClient, station: Station) -> None:
        """A switched-off or pending microphone is not expected; its recordings still count."""
        off = microphone(enabled=False)
        pending = microphone(enrollment_state="pending")
        await station.add(off, pending)
        await station.add(*segments(off, T0, T0 + timedelta(minutes=1)))
        params = {"bucket": "hour", "from": "2026-11-09T06:00:00Z", "to": "2026-11-09T07:00:00Z"}
        body = (await client.get(URL, params=params)).json()
        assert body["items"] == [
            {
                "start": "2026-11-09T06:00:00Z",
                "microphone_id": str(off.id),
                "recorded_s": 60.0,
                "expected_s": 0.0,
                "gap_count": 0,
            }
        ]

    async def test_microphone_filter_and_default_window(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """``microphone_id`` selects; without ``from`` the window starts at first sight."""
        first, second = microphone(), microphone()
        await station.add(first, second)
        await station.add(*segments(second, T0, T0 + timedelta(minutes=10)))

        params = {"bucket": "day", "microphone_id": str(second.id)}
        body = (await client.get(URL, params=params)).json()
        assert {item["microphone_id"] for item in body["items"]} == {str(second.id)}
        assert body["items"][0]["start"] == "2026-11-08T00:00:00Z"  # first_seen_at T0 - 1 day
        assert sum(item["recorded_s"] for item in body["items"]) == 600.0

    async def test_default_window_asks_nothing_before_it(
        self, client: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``from`` the window starts at the first recording: none is older to look for."""

        async def unexpected(*_: Any, **__: Any) -> Any:
            raise AssertionError("asked for recordings before a window that starts at the first")

        monkeypatch.setattr(coverage, "recorded_before", unexpected)
        early = microphone(first_seen_at=T0 - timedelta(days=2))
        late = microphone(first_seen_at=T0)
        await station.add(early, late)
        await station.add(*segments(late, T0, T0 + timedelta(minutes=10)))
        response = await client.get(URL, params={"bucket": "day"})
        assert response.status_code == 200
        assert sum(item["recorded_s"] for item in response.json()["items"]) == 600.0

    async def test_first_recorded_of_several_microphones(self, station: Station) -> None:
        """The earliest recording before the end among the chosen microphones only."""
        early, late, other = microphone(), microphone(), microphone()
        await station.add(early, late, other)
        await station.add(
            recording(other, T0 - timedelta(hours=5)),
            recording(late, T0 - timedelta(hours=1)),
            recording(early, T0 - timedelta(hours=2)),
            recording(early, T0 + timedelta(hours=1)),
        )
        end_us = to_epoch_us(T0)
        async with AsyncSession(station.engine) as session:
            chosen = [late.id, early.id]
            assert await coverage.first_recorded(session, end_us, chosen) == to_epoch_us(
                T0 - timedelta(hours=2)
            )
            assert await coverage.first_recorded(session, end_us, []) == to_epoch_us(
                T0 - timedelta(hours=5)
            )
            # The end is exclusive, and a microphone without recordings has none.
            assert (
                await coverage.first_recorded(
                    session, to_epoch_us(T0 - timedelta(hours=2)), [early.id]
                )
                is None
            )
            assert await coverage.first_recorded(session, end_us, [microphone().id]) is None

    async def test_empty_and_future(self, client: httpx.AsyncClient, station: Station) -> None:
        """No microphone gives no items; a window in the future is not judged."""
        assert (await client.get(URL, params={"bucket": "hour"})).json()["items"] == []
        await station.add(microphone())
        params = {"bucket": "hour", "from": "2099-01-01T00:00:00Z"}
        assert (await client.get(URL, params=params)).json()["items"] == []

    async def test_refusals(self, client: httpx.AsyncClient) -> None:
        """Too many buckets, an unknown bucket, a bad time zone or id are 422."""
        cases = [
            ({"bucket": "hour", "from": "2020-01-01T00:00:00Z"}, "from", "range_too_large"),
            ({"bucket": "week"}, "bucket", "not_allowed"),
            ({"bucket": "day", "timezone": "Mars/Olympus"}, "timezone", "unknown_timezone"),
            ({"bucket": "day", "microphone_id": "teich"}, "microphone_id", "invalid_format"),
        ]
        for params, pointer, code in cases:
            response = await client.get(URL, params=params)
            assert response.status_code == 422, params
            assert response.json()["errors"][0]["pointer"] == pointer
            assert response.json()["errors"][0]["code"] == code

    async def test_too_long_is_refused_before_the_islands_are_read(
        self, client: httpx.AsyncClient, station: Station, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A window over the limit, given or from first sight, never reaches the island scan."""

        async def unexpected(*_: Any, **__: Any) -> Any:
            raise AssertionError("islands read for a window that is refused")

        monkeypatch.setattr(coverage, "islands_by_microphone", unexpected)
        mic = microphone(first_seen_at=T0 - timedelta(days=800))
        await station.add(mic)
        await station.add(*segments(mic, T0, T0 + timedelta(minutes=1)))
        for params in (
            {"bucket": "hour", "from": "2020-01-01T00:00:00Z"},
            {"bucket": "hour"},  # from first sight, 800 days back
        ):
            response = await client.get(URL, params=params)
            assert response.status_code == 422, params
            assert response.json()["errors"][0]["code"] == "range_too_large"

    async def test_coverage_uses_corrected_times_and_orders_run_by_sequence(
        self, client: httpx.AsyncClient, station: Station
    ) -> None:
        """Corrected post-power-cut segments report one gap and exact recorded seconds."""
        mic = microphone(first_seen_at=T0)
        await station.add(mic)

        # Run A: 06:00:00 .. 06:01:00 (6 x 10s, synced)
        run_a = [
            recording(
                mic,
                T0 + timedelta(seconds=10 * i),
                run_id="46207b52",
                sequence=i,
                clock_synced=True,
                time_quality="synced",
            )
            for i in range(6)
        ]
        # Power cut of 33.4 s. Run B seq 0..2 were corrected by +167.876 s (original overlapped
        # Run A), and seq 3..5 were synced.
        b_start = T0 + timedelta(seconds=93, microseconds=400_000)
        run_b_corrected = [
            recording(
                mic,
                b_start + timedelta(seconds=10 * i),
                original_started_at=b_start + timedelta(seconds=10 * i - 167.876),
                run_id="145e560c",
                sequence=i,
                clock_synced=False,
                time_quality="corrected",
            )
            for i in range(3)
        ]
        run_b_synced = [
            recording(
                mic,
                b_start + timedelta(seconds=10 * i),
                run_id="145e560c",
                sequence=i,
                clock_synced=True,
                time_quality="synced",
            )
            for i in range(3, 6)
        ]
        await station.add(*run_a, *run_b_corrected, *run_b_synced)

        params = {
            "bucket": "hour",
            "from": "2026-11-09T06:00:00Z",
            "to": "2026-11-09T06:03:00Z",
        }
        response = await client.get(URL, params=params)
        assert response.status_code == 200, response.text
        [item] = response.json()["items"]
        assert item["recorded_s"] == pytest.approx(120.0, abs=0.01)
        assert item["expected_s"] == pytest.approx(180.0, abs=0.01)
        # Gap 1: 06:01:00 .. 06:01:33.4 (power cut), Gap 2: 06:02:33.4 .. 06:03:00 (window tail)
        assert item["gap_count"] == 2

    async def test_islands_order_within_run_by_sequence_across_backward_step(
        self, station: Station
    ) -> None:
        """Within a run, segments are ordered by sequence rather than wall clock."""
        mic = microphone(first_seen_at=T0)
        await station.add(mic)
        # Run A: continuous 30 s (seq 0..2: 06:00:00..06:00:30).
        # Run B: a short unsynced segment (2 s at 06:00:11..06:00:13) overlapping Run A.
        # Under wall-clock LAG(ended) without run partitioning, Run B's end (06:00:13)
        # becomes previous_end_us for Run A seq 2 (06:00:20), producing a false 7 s gap!
        await station.add(
            recording(mic, T0, run_id="aaaa1111", sequence=0, duration_s=10.0),
            recording(
                mic, T0 + timedelta(seconds=10), run_id="aaaa1111", sequence=1, duration_s=10.0
            ),
            recording(
                mic, T0 + timedelta(seconds=20), run_id="aaaa1111", sequence=2, duration_s=10.0
            ),
            recording(
                mic,
                T0 + timedelta(seconds=11),
                run_id="bbbb2222",
                sequence=0,
                duration_s=2.0,
                clock_synced=False,
                time_quality="unsynced",
            ),
        )
        async with AsyncSession(station.engine) as session:
            islands = await coverage.islands_by_microphone(
                session, to_epoch_us(T0), to_epoch_us(T0 + timedelta(minutes=1)), [mic.id]
            )
        mic_islands = islands[mic.id]
        # Must remain ONE continuous island [06:00:00..06:00:30], not split at 06:00:20
        assert len(mic_islands) == 1
        assert (mic_islands[0].start_us, mic_islands[0].end_us) == (
            to_epoch_us(T0),
            to_epoch_us(T0 + timedelta(seconds=30)),
        )
