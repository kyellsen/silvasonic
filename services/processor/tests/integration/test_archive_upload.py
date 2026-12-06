"""Integration tests for what the Upload Worker archives (ADR-0040).

A real database, real files and the real FLAC encoder; only the transfer to
the remote is faked.  Covers what goes up for a station with an ultrasonic
and a 48 kHz microphone, the opt-in that leaves out silent ultrasonic
files and its wait for the bat analysis, the budget that only reports, a
full target, a partial upload, and that the Janitor deletes a released
recording like an uploaded one.
"""

from __future__ import annotations

import json
import uuid
import wave
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.health import HealthMonitor
from silvasonic.core.schemas.settings import ArchiveSettings, SyncSettings
from silvasonic.processor.janitor import RetentionMode, find_deletable
from silvasonic.processor.modules.path_builder import station_folder
from silvasonic.processor.modules.rclone_client import RcloneResult
from silvasonic.processor.upload_worker import UploadWorker
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = [pytest.mark.integration]

Factory = async_sessionmaker[Any]
TEST_KEY = b"Kaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa="

#: A night long past: no wait applies.
NIGHT = datetime(2026, 11, 5, 22, 3, 5, tzinfo=UTC)
#: The bat worker's verdict on a silent file.
SILENT = {"state": "done", "ultrasonic_activity": False, "detection_count": 0}
#: The station's archive folder, built as the Upload Worker builds it.
HAUS_NORD = station_folder("Haus Nord", uuid.UUID("01938a6e-7b2c-7d4e-8f00-0123456789ab"))


def _wav(path: Path, rate: int, channels: int = 1) -> None:
    """A tenth of a second of silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * channels * (rate // 10))


class Station:
    """A station database with an UltraMic and a RØDE, and their files."""

    def __init__(self, factory: Factory, root: Path) -> None:
        """Bind the station to its database and its recordings directory."""
        self.factory = factory
        self.root = root

    async def microphones(self) -> None:
        async with self.factory() as session:
            await session.execute(
                text(
                    "INSERT INTO microphone_profiles (slug, name, built_in, config) "
                    "VALUES ('ultramic_384_evo', 'UltraMic', 1, '{}')"
                )
            )
            for hw, slug in (("ultra", "ultramic_384_evo"), ("rode", None)):
                await session.execute(
                    text(
                        "INSERT INTO microphones (hardware_id, name, serial_number, model, "
                        "hardware, workspace_name, profile_slug) "
                        "VALUES (:hw, :hw, :hw, 'm', '{}', :hw, :slug)"
                    ),
                    {"hw": hw, "slug": slug},
                )
            await session.commit()

    async def recording(
        self,
        mic: str,
        started_at: datetime,
        *,
        bats: dict[str, Any] | None = None,
        analysis: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        """A recording of ``mic`` with its files on disk; returns its id."""
        name = f"{started_at:%Y-%m-%dT%H-%M-%SZ}_10s_x_00000000.wav"
        ultrasonic = mic == "ultra"
        raw = f"{mic}/data/raw/{name}"
        processed = f"{mic}/data/processed/{name}" if ultrasonic else None
        _wav(self.root / raw, 384_000 if ultrasonic else 48_000, 1 if ultrasonic else 2)
        if processed:
            _wav(self.root / processed, 48_000)
        state = json.dumps(analysis if analysis is not None else {"bats": bats} if bats else {})
        rec_id = uuid.uuid4()
        async with self.factory() as session:
            await session.execute(
                text(
                    "INSERT INTO recordings (id, started_at, microphone_id, raw_path, "
                    "processed_path, duration_s, sample_rate_hz, channels, raw_size_bytes, "
                    "processed_size_bytes, analysis_state) "
                    "SELECT :id, :started, id, :raw, :processed, 10.0, :rate, 1, 1000, 100, "
                    ":state FROM microphones WHERE hardware_id = :mic"
                ),
                {
                    "id": rec_id.hex,
                    "started": to_epoch_us(started_at),
                    "raw": raw,
                    "processed": processed,
                    "rate": 384_000 if ultrasonic else 48_000,
                    "state": state,
                    "mic": mic,
                },
            )
            await session.commit()
        return rec_id

    async def bats_module(self, enabled: bool) -> None:
        """Switch the bat module."""
        await self.module("bats", enabled)

    async def module(self, module_id: str, enabled: bool) -> None:
        """Switch a module on or off, whether its row exists or not."""
        async with self.factory() as session:
            await session.execute(
                text(
                    "INSERT INTO modules (id, enabled) VALUES (:id, :on) "
                    "ON CONFLICT (id) DO UPDATE SET enabled = excluded.enabled"
                ),
                {"id": module_id, "on": enabled},
            )
            await session.commit()

    async def uploads(self, rec_id: uuid.UUID) -> list[tuple[str, str, int]]:
        """``(stream, remote_path, success)`` of a recording's attempts."""
        async with self.factory() as session:
            rows = await session.execute(
                text(
                    "SELECT stream, remote_path, success FROM uploads "
                    "WHERE recording_id = :id ORDER BY attempted_at"
                ),
                {"id": rec_id.hex},
            )
            return [tuple(r) for r in rows.all()]

    async def settled(self, rec_id: uuid.UUID) -> bool:
        async with self.factory() as session:
            row = await session.execute(
                text("SELECT uploaded_at IS NOT NULL FROM recordings WHERE id = :id"),
                {"id": rec_id.hex},
            )
            return bool(row.scalar_one())


@pytest.fixture
async def station(station_db: Path, tmp_path: Path) -> AsyncIterator[Station]:
    engine = create_station_engine(station_db)
    factory: Factory = async_sessionmaker(engine, expire_on_commit=False)
    station = Station(factory, tmp_path / "recorder")
    await station.microphones()
    yield station
    await engine.dispose()


@pytest.fixture
def remote(mocker: Any) -> Any:
    """The transfer to the remote, faked: success with the file's size."""

    async def upload(_self: Any, local: Path, _remote: str) -> RcloneResult:
        return RcloneResult(
            success=True,
            bytes_transferred=local.stat().st_size,
            error_message=None,
            duration_s=0.01,
            is_connection_error=False,
        )

    return mocker.patch(
        "silvasonic.processor.modules.rclone_client.RcloneClient.upload_file",
        side_effect=upload,
        autospec=True,
    )


def _settings(**archive: Any) -> SyncSettings:
    return SyncSettings(
        remote_type="sftp",
        remote_config={"host": "nas", "user": "u", "pass": "p"},
        archive=ArchiveSettings(**archive),
    )


def _worker(station: Station) -> UploadWorker:
    return UploadWorker(
        station.factory, HealthMonitor(), station.root, temp_dir=station.root.parent / "upload"
    )


async def _run(station: Station, settings: SyncSettings) -> UploadWorker:
    worker = _worker(station)
    assert await worker._process_batch(HAUS_NORD, settings, TEST_KEY) is True
    return worker


def _streams(rows: list[tuple[str, str, int]]) -> list[str]:
    return sorted(stream for stream, _path, ok in rows if ok)


class TestWhatGoesUp:
    """By default every stream of every microphone goes up."""

    async def test_both_microphones_send_every_stream(self, station: Station, remote: Any) -> None:
        """The UltraMic sends raw and processed, the RØDE its raw file, each on its own."""
        ultra = await station.recording("ultra", NIGHT, bats=SILENT)
        rode = await station.recording("rode", NIGHT)

        await _run(station, _settings())

        assert _streams(await station.uploads(ultra)) == ["processed", "raw"]
        [(stream, path, ok)] = await station.uploads(rode)
        assert (stream, ok) == ("raw", 1)
        assert path.startswith("silvasonic/haus-nord-0123456789ab/unprofiled-rode/raw/2026-11-05/")
        assert await station.settled(ultra) and await station.settled(rode)

    async def test_no_wait_without_the_opt_in(self, station: Station, remote: Any) -> None:
        """With the bat module on, a fresh recording still goes up at once."""
        await station.bats_module(True)
        rec = await station.recording("ultra", datetime.now(UTC) - timedelta(hours=1))

        await _run(station, _settings())

        assert _streams(await station.uploads(rec)) == ["processed", "raw"]


class TestReleaseSilent:
    """An opted-in microphone leaves out raw ultrasonic files judged silent."""

    async def test_silent_raw_file_stays_home(self, station: Station, remote: Any) -> None:
        silent = await station.recording("ultra", NIGHT, bats=SILENT)
        active = await station.recording(
            "ultra", NIGHT + timedelta(seconds=10), bats={**SILENT, "ultrasonic_activity": True}
        )
        failed = await station.recording(
            "ultra", NIGHT + timedelta(seconds=20), bats={"state": "failed"}
        )

        await _run(station, _settings(release_silent=["ultra"]))

        assert _streams(await station.uploads(silent)) == ["processed"]
        assert _streams(await station.uploads(active)) == ["processed", "raw"]
        assert _streams(await station.uploads(failed)) == ["processed", "raw"]
        assert await station.settled(silent)

    async def test_young_recording_waits_for_the_analysis(
        self, station: Station, remote: Any
    ) -> None:
        await station.bats_module(True)
        rec = await station.recording("ultra", datetime.now(UTC) - timedelta(hours=1))
        rode = await station.recording("rode", datetime.now(UTC) - timedelta(hours=1))

        await _run(station, _settings(release_silent=["ultra"]))

        assert await station.uploads(rec) == []
        assert not await station.settled(rec)
        assert await station.settled(rode)  # not opted in: no wait

    async def test_past_the_wait_it_goes_up_whatever_the_analysis(
        self, station: Station, remote: Any
    ) -> None:
        """No bat result after the wait: the worker is down, the activity unknown."""
        await station.bats_module(True)
        rec = await station.recording("ultra", datetime.now(UTC) - timedelta(hours=25))

        await _run(station, _settings(release_silent=["ultra"]))

        assert _streams(await station.uploads(rec)) == ["processed", "raw"]
        assert await station.settled(rec)

    async def test_no_wait_with_the_bat_module_off(self, station: Station, remote: Any) -> None:
        await station.bats_module(False)
        rec = await station.recording("ultra", datetime.now(UTC) - timedelta(hours=1))

        await _run(station, _settings(release_silent=["ultra"]))

        assert _streams(await station.uploads(rec)) == ["processed", "raw"]


class TestLateProcessedFile:
    """A processed file the Indexer adds after the raw file still goes up (ADR-0040)."""

    async def _add_processed(self, station: Station, rec: uuid.UUID, *, reopen: bool) -> None:
        """What the Indexer does when the late file arrives (``indexer._complete``)."""
        async with station.factory() as session:
            raw = (
                await session.execute(
                    text("SELECT raw_path FROM recordings WHERE id = :id"), {"id": rec.hex}
                )
            ).scalar_one()
            processed = raw.replace("/raw/", "/processed/")
            _wav(station.root / processed, 48_000)
            await session.execute(
                text(
                    "UPDATE recordings SET processed_path = :p, processed_size_bytes = 100"
                    + (", uploaded_at = NULL" if reopen else "")
                    + " WHERE id = :id"
                ),
                {"p": processed, "id": rec.hex},
            )
            await session.commit()

    async def _raw_only(self, station: Station) -> uuid.UUID:
        rec = await station.recording("ultra", NIGHT)
        async with station.factory() as session:
            await session.execute(
                text("UPDATE recordings SET processed_path = NULL WHERE id = :id"), {"id": rec.hex}
            )
            await session.commit()
        return rec

    async def test_after_settling_it_reopens_the_row(self, station: Station, remote: Any) -> None:
        rec = await self._raw_only(station)
        await _run(station, _settings())
        assert await station.settled(rec)

        await self._add_processed(station, rec, reopen=True)
        await _run(station, _settings())

        assert [s for s, _p, ok in await station.uploads(rec) if ok] == ["raw", "processed"]
        assert await station.settled(rec)

    async def test_during_the_batch_the_row_stays_open(self, station: Station, mocker: Any) -> None:
        """The file arrives while the raw file is uploading: the batch must not settle the row."""
        rec = await self._raw_only(station)
        arrived = False

        async def upload(_self: Any, local: Path, _remote: str) -> RcloneResult:
            nonlocal arrived
            if not arrived:
                arrived = True
                await self._add_processed(station, rec, reopen=True)
            return RcloneResult(True, local.stat().st_size, None, 0.0, False)

        mocker.patch(
            "silvasonic.processor.modules.rclone_client.RcloneClient.upload_file",
            side_effect=upload,
            autospec=True,
        )
        await _run(station, _settings())
        assert not await station.settled(rec)

        await _run(station, _settings())
        assert _streams(await station.uploads(rec)) == ["processed", "raw"]
        assert await station.settled(rec)


class TestLateRawFile:
    """The mirror case: a row registered with its processed file alone gets its raw file."""

    async def test_during_the_batch_the_row_stays_open(self, station: Station, mocker: Any) -> None:
        """The raw file is on disk, the Indexer registers it while the batch uploads."""
        rec = await station.recording("ultra", NIGHT)
        async with station.factory() as session:
            await session.execute(
                text("UPDATE recordings SET raw_size_bytes = 0 WHERE id = :id"), {"id": rec.hex}
            )
            await session.commit()
        registered = False

        async def upload(_self: Any, local: Path, _remote: str) -> RcloneResult:
            nonlocal registered
            if not registered:
                registered = True
                async with station.factory() as session:  # what indexer._complete writes
                    await session.execute(
                        text(
                            "UPDATE recordings SET raw_size_bytes = 1000, uploaded_at = NULL "
                            "WHERE id = :id"
                        ),
                        {"id": rec.hex},
                    )
                    await session.commit()
            return RcloneResult(True, local.stat().st_size, None, 0.0, False)

        mocker.patch(
            "silvasonic.processor.modules.rclone_client.RcloneClient.upload_file",
            side_effect=upload,
            autospec=True,
        )
        await _run(station, _settings())
        assert not await station.settled(rec)

        await _run(station, _settings())
        assert _streams(await station.uploads(rec)) == ["processed", "raw"]
        assert await station.settled(rec)


class TestBudget:
    """The budget counts what went up and warns; it never holds anything back."""

    async def test_exhausted_budget_still_uploads(self, station: Station, remote: Any) -> None:
        # A day either side: UTC midnight between this line and the worker's
        # clock must not end the period (phase "ended" instead of "exhausted")
        today = datetime.now(UTC).date()
        settings = _settings(
            budget_bytes=1,
            budget_start=today - timedelta(days=1),
            budget_end=today + timedelta(days=1),
        )
        await station.recording("rode", datetime.now(UTC) - timedelta(minutes=5))
        worker = await _run(station, settings)

        later = await station.recording("rode", datetime.now(UTC) - timedelta(minutes=4))
        assert await worker._process_batch(HAUS_NORD, settings, TEST_KEY)

        assert _streams(await station.uploads(later)) == ["raw"]
        assert worker.budget is not None
        assert worker.budget.phase == "exhausted"

    async def test_outside_the_period_still_uploads(self, station: Station, remote: Any) -> None:
        rode = await station.recording("rode", NIGHT)
        worker = await _run(
            station,
            _settings(
                budget_bytes=10**12, budget_start=date(2030, 1, 1), budget_end=date(2030, 3, 31)
            ),
        )
        assert _streams(await station.uploads(rode)) == ["raw"]
        assert worker.budget is not None
        assert worker.budget.phase == "not_started"


async def test_full_target_does_not_count_against_the_recording(
    station: Station, mocker: Any
) -> None:
    """A target without room ends the batch; the recording keeps all its retries."""
    recs = [await station.recording("rode", NIGHT + timedelta(seconds=n)) for n in range(3)]

    async def full(_self: Any, local: Path, remote_path: str) -> RcloneResult:
        return RcloneResult(False, 0, "507 Insufficient Storage", 0.0, False, is_target_full=True)

    mocker.patch(
        "silvasonic.processor.modules.rclone_client.RcloneClient.upload_file",
        side_effect=full,
        autospec=True,
    )
    worker = _worker(station)
    for _ in range(4):  # more than max_retries
        assert await worker._process_batch(HAUS_NORD, _settings(), TEST_KEY) is False
    assert worker.abort_reason == "target_full"

    async with station.factory() as session:
        kinds = await session.execute(
            text("SELECT DISTINCT json_extract(error_message, '$.kind') FROM uploads")
        )
        assert [k for (k,) in kinds.all()] == ["target_full"]
    # Only the oldest recording was tried, and it is still pending.
    assert len(await station.uploads(recs[0])) == 4
    assert await station.uploads(recs[1]) == []
    assert not await station.settled(recs[0])


async def test_refusal_streak_does_not_count_against_the_recordings(
    station: Station, mocker: Any
) -> None:
    """A target refusing everything unnamed ("Failure") holds no recording back."""
    from silvasonic.processor.modules.work_poller import find_pending_uploads
    from silvasonic.processor.upload_worker import TARGET_FAILURE_STREAK

    recs = [
        await station.recording("rode", NIGHT + timedelta(seconds=n))
        for n in range(TARGET_FAILURE_STREAK + 2)
    ]

    async def refuse(_self: Any, local: Path, remote_path: str) -> RcloneResult:
        return RcloneResult(False, 0, "sftp: Failure", 0.0, False)

    mocker.patch(
        "silvasonic.processor.modules.rclone_client.RcloneClient.upload_file",
        side_effect=refuse,
        autospec=True,
    )
    worker = _worker(station)
    for _ in range(4):  # more than max_retries
        assert await worker._process_batch(HAUS_NORD, _settings(), TEST_KEY) is False
    assert worker.abort_reason == "target_failing"

    async with station.factory() as session:
        kinds = await session.execute(
            text("SELECT DISTINCT json_extract(error_message, '$.kind') FROM uploads")
        )
        assert [k for (k,) in kinds.all()] == ["target_failing"]
        pending = await find_pending_uploads(session, station.root)
    assert [p.recording_id for p in pending] == recs  # none in the cooldown


async def test_a_bat_entry_without_its_fields_is_not_silent(station: Station, remote: Any) -> None:
    """``done`` alone (an older worker) is unknown, and unknown is not silent."""
    rec = await station.recording("ultra", NIGHT, bats={"state": "done"})

    await _run(station, _settings(release_silent=["ultra"]))

    assert _streams(await station.uploads(rec)) == ["processed", "raw"]


async def test_partial_upload_is_retried_for_the_missing_file_only(
    station: Station, mocker: Any
) -> None:
    """The raw file went up, the processed file failed: the next batch sends only that."""
    rec = await station.recording("ultra", NIGHT, bats={"state": "done", "detection_count": 1})
    calls: list[str] = []

    async def upload(_self: Any, local: Path, remote_path: str) -> RcloneResult:
        calls.append(remote_path)
        ok = "/raw/" in remote_path or len(calls) > 2
        return RcloneResult(
            ok, local.stat().st_size if ok else 0, None if ok else "403", 0.0, False
        )

    mocker.patch(
        "silvasonic.processor.modules.rclone_client.RcloneClient.upload_file",
        side_effect=upload,
        autospec=True,
    )

    await _run(station, _settings())
    assert not await station.settled(rec)
    await _run(station, _settings())

    assert ["/raw/" in c for c in calls] == [True, False, False]
    assert await station.settled(rec)
    assert [(s, ok) for s, _p, ok in await station.uploads(rec)] == [
        ("raw", 1),
        ("processed", 0),
        ("processed", 1),
    ]


async def test_janitor_deletes_a_settled_recording_and_keeps_a_waiting_one(
    station: Station, remote: Any
) -> None:
    """Defensive with the archive on: the settled segment is deletable, the waiting one not."""
    settled = await station.recording("ultra", NIGHT, bats=SILENT)
    waiting = await station.recording("ultra", datetime.now(UTC) - timedelta(hours=1))
    await station.bats_module(True)

    await _run(station, _settings(release_silent=["ultra"]))

    async with station.factory() as session:
        deletable = await find_deletable(
            session, RetentionMode.DEFENSIVE, 50, cloud_sync_active=True
        )
    assert [uuid.UUID(d.id) for d in deletable] == [settled]
    assert not await station.settled(waiting)


def _bats_done(*, windows_active: int, detection_count: int) -> dict[str, Any]:
    """A ``done`` entry as the bat worker writes it (``BatsAnalysisState.analysed``)."""
    from silvasonic.core.schemas.bats import BatsAnalysisState

    return BatsAnalysisState.analysed(
        detection_count=detection_count,
        activity_db=21.4 if windows_active else 6.3,
        windows=10,
        windows_active=windows_active,
        trigger_min_frequency_hz=9000.0,
    ).to_json()


def _plain(state: str) -> dict[str, Any]:
    """A skipped or failed entry: a plain ``AnalysisState``, without the trigger's fields."""
    from silvasonic.core.schemas.analysis import REASON_SAMPLE_RATE_UNSUPPORTED, AnalysisState

    entry = (
        AnalysisState.skipped(REASON_SAMPLE_RATE_UNSUPPORTED)
        if state == "skipped"
        else AnalysisState.failed()
    )
    return entry.to_json()


def _birdnet_done() -> dict[str, Any]:
    from silvasonic.core.schemas.analysis import AnalysisState

    return AnalysisState.done(0).to_json()


class TestWithTheBatWorker:
    """The archive and the Janitor against the entries the bat worker really writes."""

    async def test_release_silent_reads_the_workers_entries(
        self, station: Station, remote: Any
    ) -> None:
        """Silent (no trigger, 0 detections) stays out; activity, detection, failure go up."""
        await station.bats_module(True)
        recs = {
            name: await station.recording("ultra", NIGHT + timedelta(seconds=10 * n), bats=entry)
            for n, (name, entry) in enumerate(
                {
                    "silent": _bats_done(windows_active=0, detection_count=0),
                    "active": _bats_done(windows_active=2, detection_count=0),
                    "detected": _bats_done(windows_active=1, detection_count=1),
                    "failed": _plain("failed"),
                }.items()
            )
        }
        unanalysed = await station.recording("ultra", NIGHT + timedelta(seconds=50))

        await _run(station, _settings(release_silent=["ultra"]))

        assert _streams(await station.uploads(recs["silent"])) == ["processed"]
        for name in ("active", "detected", "failed"):
            assert _streams(await station.uploads(recs[name])) == ["processed", "raw"], name
        # No entry long past the wait: the worker is behind or down, unknown goes up
        assert _streams(await station.uploads(unanalysed)) == ["processed", "raw"]

    async def test_with_the_module_off_nothing_waits(self, station: Station, remote: Any) -> None:
        """The module ships switched off: an opted-in microphone's files go up at once."""
        await station.bats_module(False)
        rec = await station.recording("ultra", datetime.now(UTC) - timedelta(minutes=5))

        await _run(station, _settings(release_silent=["ultra"]))

        assert _streams(await station.uploads(rec)) == ["processed", "raw"]

    async def _housekeeping(self, station: Station) -> set[uuid.UUID]:
        """What Housekeeping may delete with no archive set up (only the analysis rule)."""
        from silvasonic.processor.janitor import enabled_analyzers

        async with station.factory() as session:
            analyzers = await enabled_analyzers(session)
            rows = await find_deletable(session, RetentionMode.HOUSEKEEPING, 50, False, analyzers)
        return {uuid.UUID(r.id) for r in rows}

    async def test_janitor_ignores_bats_while_the_module_is_off(self, station: Station) -> None:
        await station.module("birdnet", True)
        await station.bats_module(False)
        ultra = await station.recording("ultra", NIGHT, analysis={"birdnet": _birdnet_done()})

        assert await self._housekeeping(station) == {ultra}

    async def test_janitor_waits_for_bats_while_the_module_is_on(self, station: Station) -> None:
        """Every switched-on analyzer must be done or skipped; a backlog and a failure wait."""
        from silvasonic.core.schemas.analysis import AnalysisClaim

        await station.module("birdnet", True)
        await station.bats_module(True)
        birdnet = _birdnet_done()
        t = iter(range(100))

        async def rec(mic: str, bats: dict[str, Any] | None) -> uuid.UUID:
            analysis = {"birdnet": birdnet} | ({"bats": bats} if bats is not None else {})
            return await station.recording(
                mic, NIGHT + timedelta(seconds=10 * next(t)), analysis=analysis
            )

        done = await rec("ultra", _bats_done(windows_active=0, detection_count=0))
        rode_skipped = await rec("rode", _plain("skipped"))
        backlog = await rec("ultra", None)
        running = await rec("ultra", AnalysisClaim.at(datetime.now(UTC)).to_json())
        failed = await rec("ultra", _plain("failed"))

        assert await self._housekeeping(station) == {done, rode_skipped}

        async with station.factory() as session:
            rows = await find_deletable(
                session, RetentionMode.DEFENSIVE, 50, False, ["birdnet", "bats"]
            )
        assert {backlog, running, failed} <= {uuid.UUID(r.id) for r in rows}
