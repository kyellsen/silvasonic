"""Unit tests for query building, paging and the computations behind the routes."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
import structlog
from silvasonic.api.pagination import SortOrder, decode_cursor, encode_cursor
from silvasonic.api.problems import ApiError
from silvasonic.api.routes import detections, microphones, recordings, species, station, stats
from silvasonic.api.routes import storage as storage_route
from silvasonic.core.database.models import Detection, MicrophoneProfile, Recording
from silvasonic.core.database.rollups import HOUR_US
from silvasonic.core.database.types import to_epoch_us
from silvasonic.core.ids import uuid7
from silvasonic.core.schemas.settings import StorageSettings
from sqlalchemy import Integer, column
from sqlalchemy.dialects import sqlite


def _sql(statement: Any) -> str:
    compiled = statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
    return " ".join(str(compiled).split())


ORDER = SortOrder("-x", (column("x", Integer), column("id", Integer)), (True, False), (int, int))


@pytest.mark.unit
class TestKeysetPaging:
    """The cursor and the condition that continues after it."""

    def test_cursor_round_trip(self) -> None:
        """A cursor decodes to the key it was made from, ids included."""
        order = SortOrder("-t", (column("t"), column("id")), (True, True), (int, uuid.UUID))
        key = (1_700_000_000_000_000, uuid.UUID(int=5))
        assert decode_cursor(encode_cursor(order, key), order) == key

    def test_float_key_accepts_an_integral_value(self) -> None:
        """JSON writes 1.0 as 1; a confidence of 1 still decodes as float."""
        order = SortOrder("-c", (column("c"), column("id")), (True, True), (float, str))
        assert decode_cursor(encode_cursor(order, (1, "a")), order) == (1.0, "a")

    @pytest.mark.parametrize(
        "cursor",
        [
            "not base64 at all!",
            encode_cursor(SortOrder("other", ORDER.columns, ORDER.descending, ORDER.types), (1, 2)),
            encode_cursor(ORDER, (1,)),
            encode_cursor(ORDER, (True, 2)),
            encode_cursor(ORDER, ("1", 2)),
        ],
    )
    def test_foreign_or_broken_cursor_is_refused(self, cursor: str) -> None:
        """A cursor of another sort, of the wrong shape or tampered with is a 422."""
        with pytest.raises(ApiError) as raised:
            decode_cursor(cursor, ORDER)
        assert raised.value.errors[0].pointer == "cursor"
        assert raised.value.errors[0].code == "invalid_cursor"

    def test_after_expands_mixed_directions(self) -> None:
        """``x DESC, id ASC`` continues with ``x < :x OR (x = :x AND id > :id)``."""
        assert _sql(ORDER.after((10, 3))) == "x < 10 OR x = 10 AND id > 3"

    def test_order_by(self) -> None:
        """Each column carries its direction."""
        assert [_sql(clause) for clause in ORDER.order_by()] == ["x DESC", "id ASC"]


@pytest.mark.unit
class TestRecordingQueries:
    """Recordings: sort keys and the analysis map."""

    def test_sort_key_by_start_and_deletion(self) -> None:
        """``-deleted_at`` puts recordings still on disk last (-1)."""
        start = datetime(2026, 11, 10, 6, tzinfo=UTC)
        recording = Recording(id=uuid.UUID(int=1), started_at=start, deleted_at=None)
        assert recordings.sort_key("-started_at", recording) == (to_epoch_us(start), recording.id)
        assert recordings.sort_key("-deleted_at", recording) == (-1, recording.id)
        recording.deleted_at = start
        assert recordings.sort_key("-deleted_at", recording) == (to_epoch_us(start), recording.id)

    def test_sort_orders_compile(self) -> None:
        """Every sort order the contract allows has a key over integers and the id."""
        assert set(recordings.SORT_ORDERS) == {"started_at", "-started_at", "-deleted_at"}
        assert "coalesce(recordings.deleted_at, -1) DESC" in _sql(
            recordings.SORT_ORDERS["-deleted_at"].order_by()[0]
        )

    def test_analysis_states(self) -> None:
        """Results pass through; claims and missing entries become pending."""
        finished = "2026-11-10T06:30:00Z"
        stored = {
            "birdnet": {"state": "done", "finished_at": finished, "detection_count": 2},
            "bats": {"state": "running", "claimed_at": finished},
            "old": {"state": "done", "finished_at": finished},
        }
        result = recordings.analysis_of(stored, {"birdnet", "bats", "weather"}, deleted=False)
        assert set(result) == {"birdnet", "bats", "weather"}  # "old" is not enabled
        assert result["birdnet"].state == "done"
        assert result["birdnet"].detection_count == 2
        assert result["bats"].state == "pending"
        assert result["weather"].state == "pending"

    def test_activity(self) -> None:
        """Only a finished analysis of an analyzer with a trigger says whether it fired."""
        finished = "2026-11-10T06:30:00Z"
        bats = {"state": "done", "finished_at": finished, "detection_count": 0}
        stored = {
            "birdnet": {"state": "done", "finished_at": finished, "ultrasonic_activity": True},
            "bats": bats | {"ultrasonic_activity": True, "activity_db": 21.5},
        }
        result = recordings.analysis_of(stored, {"birdnet", "bats"}, deleted=False)
        assert (result["bats"].activity, result["birdnet"].activity) == (True, None)
        quiet = {"bats": bats | {"ultrasonic_activity": False}}
        assert recordings.analysis_of(quiet, {"bats"}, False)["bats"].activity is False
        odd = {"bats": bats | {"ultrasonic_activity": "yes"}}
        assert recordings.analysis_of(odd, {"bats"}, False)["bats"].activity is None
        failed = {"bats": {"state": "failed", "finished_at": finished, "ultrasonic_activity": True}}
        assert recordings.analysis_of(failed, {"bats"}, False)["bats"].activity is None

    def test_model_that_gave_up(self) -> None:
        """Only an entry given up names its model; an older one without it shows none."""
        finished = "2026-11-10T06:30:00Z"
        given_up = {"state": "failed", "reason": "attempts_exhausted", "finished_at": finished}
        stored = {
            "birdnet": given_up | {"model": "birdnet-2.4"},
            "bats": given_up,  # written before the analyzer named its model
        }
        result = recordings.analysis_of(stored, {"birdnet", "bats"}, deleted=False)
        assert (result["birdnet"].model, result["bats"].model) == ("birdnet-2.4", None)
        error = {"birdnet": given_up | {"reason": "error", "model": "birdnet-2.4"}}
        assert recordings.analysis_of(error, {"birdnet"}, False)["birdnet"].model is None
        done = {"state": "done", "finished_at": finished, "model": "birdnet-2.4"}
        assert (
            recordings.analysis_of({"birdnet": done}, {"birdnet"}, False)["birdnet"].model is None
        )

    def test_activity_filter_paths(self) -> None:
        """Only analyzers with a trigger become JSON paths; none at all matches nothing."""
        sql = _sql(recordings.activity_found(["bats", "$.x') OR 1=1 --"]))
        assert "ultrasonic_activity" in sql
        assert "OR 1=1" not in sql
        assert _sql(recordings.activity_found(["birdnet"])) == "0"  # SQLite's false

    def test_analysis_of_a_deleted_recording_without_entry_is_skipped(self) -> None:
        """Audio that is gone is never analysed: skipped, file_missing."""
        result = recordings.analysis_of({}, {"birdnet"}, deleted=True)
        assert result["birdnet"].state == "skipped"
        assert result["birdnet"].reason == "file_missing"

    def test_unreadable_entry_is_left_out(self) -> None:
        """A stored entry the schema refuses is logged and not shown."""
        assert recordings.analysis_of({"birdnet": {"state": "odd"}}, {"birdnet"}, False) == {}


@pytest.mark.unit
class TestDetectionQueries:
    """Detections: the joined statement and sort keys."""

    def test_statement_requires_a_species(self) -> None:
        """An inner join to species leaves out detections without one."""
        sql = _sql(detections.statement())
        assert "JOIN species ON species.id = detections.species_id" in sql
        assert "JOIN recordings ON recordings.id = detections.recording_id" in sql

    def test_sort_key(self) -> None:
        """Confidence sorts by the float, time sorts by epoch microseconds."""
        start = datetime(2026, 11, 10, 6, tzinfo=UTC)
        detection = Detection(id=uuid.UUID(int=2), started_at=start, confidence=0.75)
        assert detections.sort_key("-confidence", detection) == (0.75, detection.id)
        assert detections.sort_key("started_at", detection) == (to_epoch_us(start), detection.id)


@pytest.mark.unit
class TestSpeciesQueries:
    """Species: statistics subqueries, name order and keys."""

    def test_counted_detections_exclude_rejected(self) -> None:
        """Statistics count detections with a species that were not rejected."""
        sql = _sql(species.window_stats(None, None, 0.5))
        assert "detections.species_id IS NOT NULL" in sql
        assert "detections.review_state != 'rejected'" in sql
        assert "detections.confidence >= 0.5" in sql

    def test_name_order_follows_the_languages(self) -> None:
        """Sort by name: the client's languages, the station's, then the scientific name."""
        order = species.sort_order("name", species.window_stats(None, None, None), ["de"])
        assert order.name == "name:de,en"
        sql = _sql(order.order_by()[0])
        assert "json_extract(species.common_names, '$.\"de\"')" in sql
        assert sql.endswith("species.scientific_name) ASC")

    def test_sort_keys(self) -> None:
        """A species never detected sorts last; by name it uses the stored name."""
        row = SimpleNamespace(
            Species=SimpleNamespace(
                id="turdus-merula",
                scientific_name="Turdus merula",
                common_names={"de": "Amsel", "en": "Blackbird"},
            ),
            detection_count=None,
            last_us=None,
            first_us=7,
        )
        assert species.sort_key("-detection_count", row, []) == (0, "turdus-merula")
        never = (species.NEVER_DETECTED, "turdus-merula")
        assert species.sort_key("detection_count", row, []) == never
        assert species.sort_key("-last_detected_at", row, []) == (-1, "turdus-merula")
        assert species.sort_key("-first_detected_at", row, []) == (7, "turdus-merula")
        assert species.sort_key("name", row, ["de"]) == ("Amsel", "turdus-merula")
        assert species.sort_key("name", row, ["fr"]) == ("Blackbird", "turdus-merula")
        row.Species.common_names = {}
        assert species.sort_key("name", row, []) == ("Turdus merula", "turdus-merula")
        row.detection_count = 3
        assert species.sort_key("detection_count", row, []) == (3, "turdus-merula")

    def test_rarest_first_order(self) -> None:
        """Fewest detections first, ascending; the never detected sort above any count."""
        order = species.sort_order("detection_count", species.window_stats(None, None, None), [])
        count, ident = (_sql(clause) for clause in order.order_by())
        assert count == f"coalesce(window_stats.detection_count, {species.NEVER_DETECTED}) ASC"
        assert ident == "species.id ASC"

    def test_first_ever_reads_the_page_species_only(self) -> None:
        """The first detection ever is asked for the given species, never for the whole table."""
        sql = _sql(species.first_ever(["turdus-merula", "erithacus-rubecula"], 0.5))
        assert "detections.species_id IN ('turdus-merula', 'erithacus-rubecula')" in sql
        assert "detections.review_state != 'rejected'" in sql
        assert "detections.confidence >= 0.5" in sql
        window_only = _sql(species.statement(species.window_stats(None, None, None)))
        assert window_only.count("FROM detections") == 1


@pytest.mark.unit
class TestStatistics:
    """What the hourly rollups can and cannot answer."""

    def test_min_confidence_in_whole_tenths(self) -> None:
        """A whole tenth sums the bands from it upward; 0.0 and none filter nothing."""
        assert stats.confidence_floor(None) == []
        assert stats.confidence_floor(0.0) == []
        [condition] = stats.confidence_floor(0.7)
        compiled = condition.compile()
        assert str(compiled) == "detection_rollups.confidence_band >= :confidence_band_1"
        assert compiled.params == {"confidence_band_1": 7}
        [top] = stats.confidence_floor(0.9)
        assert top.compile().params == {"confidence_band_1": 9}

    @pytest.mark.parametrize("value", [0.75, 0.05, 0.95, 1.0])
    def test_min_confidence_inside_a_band_is_refused(self, value: float) -> None:
        """A band cannot be split; 1.0 lies inside band 9."""
        with pytest.raises(ApiError) as raised:
            stats.confidence_floor(value)
        assert raised.value.errors[0].code == "not_supported"
        assert raised.value.errors[0].pointer == "min_confidence"

    def test_from_and_to_must_be_on_the_hour(self) -> None:
        """A window edge inside an hour cannot be cut out of an hourly counter."""
        assert stats.hour_aligned("from", None) is None
        on_hour = datetime(2026, 11, 10, 6, tzinfo=UTC)
        assert stats.hour_aligned("from", on_hour) == to_epoch_us(on_hour)
        with pytest.raises(ApiError) as raised:
            stats.hour_aligned("to", on_hour + timedelta(minutes=30))
        assert raised.value.errors[0].pointer == "to"
        assert raised.value.errors[0].code == "not_on_hour"

    def test_rollup_filters(self) -> None:
        """An analyzer filter goes through the model that counted the row, not the species."""
        conditions = stats.rollup_conditions(
            0, HOUR_US, ["turdus-merula"], ["birdnet"], [], models=["m-1"]
        )
        analyzer, model = _sql(conditions[3]), _sql(conditions[4])
        assert "detection_rollups.model_id IN (SELECT analysis_models.id" in analyzer
        assert "WHERE analysis_models.analyzer IN ('birdnet')" in analyzer
        assert model == "detection_rollups.model_id IN ('m-1')"

    def test_rollup_category_goes_through_the_species(self) -> None:
        """A category selects the rollup rows of the species of that category."""
        [condition] = stats.rollup_conditions(None, None, [], [], [], categories=["bird", "bat"])
        sql = _sql(condition)
        assert "detection_rollups.species_id IN (SELECT species.id" in sql
        assert "WHERE species.category IN ('bird', 'bat')" in sql

    def test_confidence_bands_are_all_ten(self) -> None:
        """Counts add up per band; a band without detections is there with 0."""
        bands = stats.confidence_bands([(9, 2), (3, 1), (9, 4)])
        assert [band.detection_count for band in bands] == [0, 0, 0, 1, 0, 0, 0, 0, 0, 6]
        assert (bands[0].confidence_from, bands[0].confidence_to) == (0.0, 0.1)
        assert (bands[-1].confidence_from, bands[-1].confidence_to) == (0.9, 1.0)
        assert [band.detection_count for band in stats.confidence_bands([])] == [0] * 10

    def test_half_hour_time_zone_is_refused(self) -> None:
        """India is 5:30 from UTC: its local hours are not UTC hours."""
        with pytest.raises(ApiError) as raised:
            stats.local_hour(0, ZoneInfo("Asia/Kolkata"))
        assert raised.value.errors[0].pointer == "timezone"

    @pytest.mark.parametrize(
        ("bucket", "expected"),
        [
            ("hour", datetime(2026, 3, 29, 1, tzinfo=UTC)),  # 03:00 CEST
            ("day", datetime(2026, 3, 28, 23, tzinfo=UTC)),  # midnight CET
            ("week", datetime(2026, 3, 22, 23, tzinfo=UTC)),  # Monday 23 March
            ("month", datetime(2026, 2, 28, 23, tzinfo=UTC)),  # 1 March
        ],
    )
    def test_bucket_start_in_local_time(self, bucket: str, expected: datetime) -> None:
        """Buckets start at local boundaries, across the switch to summer time."""
        zone = ZoneInfo("Europe/Berlin")
        local = stats.local_hour(to_epoch_us(datetime(2026, 3, 29, 1, tzinfo=UTC)), zone)
        assert stats.bucket_start(local, bucket, zone) == expected

    def test_timeline_counts_distinct_species_per_bucket(self) -> None:
        """Counts add up; a species seen in two hours of a day counts once."""
        hour = to_epoch_us(datetime(2026, 11, 10, 6, tzinfo=UTC))
        rows = [
            (hour, "turdus-merula", 2),
            (hour + HOUR_US, "turdus-merula", 1),
            (hour + HOUR_US, "erithacus-rubecula", 4),
            (hour + 24 * HOUR_US, "turdus-merula", 1),
        ]
        items = stats.timeline(rows, "day", ZoneInfo("UTC"))
        assert [(i.start.day, i.detection_count, i.species_count) for i in items] == [
            (10, 7, 2),
            (11, 1, 1),
        ]

    def test_heatmap_uses_local_hours(self) -> None:
        """06:00 UTC in November is 07:00 in Berlin."""
        hour = to_epoch_us(datetime(2026, 11, 10, 6, tzinfo=UTC))
        cells = stats.heatmap([(hour, 3)], ZoneInfo("Europe/Berlin"))
        assert [(c.date, c.hour, c.detection_count) for c in cells] == [("2026-11-10", 7, 3)]


@pytest.mark.unit
class TestStorage:
    """Retention level and forecast."""

    @pytest.mark.parametrize(
        ("used", "level"),
        [(69.9, "normal"), (70.0, "warning"), (80.0, "critical"), (95.0, "emergency")],
    )
    def test_retention_level_follows_the_janitor(self, used: float, level: str) -> None:
        """A threshold reached is the level (``>=``, as the Janitor's modes)."""
        assert storage_route.retention_level(used, StorageSettings()) == level

    async def test_thresholds_refused_field_costs_only_itself(self) -> None:
        """A stored value outside the bounds takes its default; /storage still answers."""
        row = SimpleNamespace(value={"warning_percent": 60.0, "detection_max_age_days": -1})
        session = AsyncMock()
        session.get.return_value = row

        with patch.object(storage_route, "logger") as mock_logger:
            thresholds = await storage_route.thresholds_of(session)

        assert thresholds.warning_percent == 60.0
        assert thresholds.detection_max_age_days is None
        mock_logger.warning.assert_called_once_with(
            "api.storage_settings_invalid", fields=["detection_max_age_days"]
        )

    async def test_thresholds_default_without_row(self) -> None:
        """Before the Controller seeds the section, the defaults apply."""
        session = AsyncMock()
        session.get.return_value = None

        assert await storage_route.thresholds_of(session) == StorageSettings()

    def test_growth_per_day(self) -> None:
        """Each microphone's rate while recording, summed, over a whole day."""
        day = 24 * 3600
        assert storage_route.growth_per_day([]) is None
        assert storage_route.growth_per_day([(0, 0.0)]) is None
        # 10 bytes a second while recording, however long it recorded
        assert storage_route.growth_per_day([(36_000, 3600.0)]) == 10 * day
        assert storage_route.growth_per_day([(6000, 600.0)]) == 10 * day
        # two microphones fill the disk together
        assert storage_route.growth_per_day([(36_000, 3600.0), (3600, 3600.0)]) == 11 * day

    def test_usage_is_a_share_of_the_writable_space(self) -> None:
        """Root's reserve left out: 88 % of the total is the Janitor's 92.6 %, Panic."""
        usage = SimpleNamespace(total=1000, used=880, free=70)
        current = storage_route.usage_of(usage, StorageSettings())
        assert (current.total_bytes, current.used_bytes, current.free_bytes) == (1000, 880, 70)
        assert current.used_percent == 92.63
        assert current.retention_level == "emergency"

    def test_days_until_cleanup(self) -> None:
        """Remaining room to the warning threshold divided by the growth."""
        assert storage_route.days_until_cleanup("normal", 1000, 500, 70.0, 100.0) == 2.0
        assert storage_route.days_until_cleanup("warning", 1000, 800, 70.0, 100.0) is None
        assert storage_route.days_until_cleanup("normal", 1000, 500, 70.0, None) is None
        assert storage_route.days_until_cleanup("normal", 1000, 500, 70.0, 0.0) is None


@pytest.mark.unit
class TestStationAndMicrophones:
    """Station identity and microphone state from the database."""

    def test_created_at_is_the_time_inside_the_uuid7(self) -> None:
        """The station id was generated at setup; its timestamp is that moment."""
        before = datetime.now(UTC)
        moment = station.created_at(uuid7(), datetime(2000, 1, 1, tzinfo=UTC))
        assert abs(moment - before) < timedelta(seconds=1)
        fallback = datetime(2000, 1, 1, tzinfo=UTC)
        assert station.created_at(uuid.uuid4(), fallback) == fallback

    def test_read_hardware_from_a_device_tree(self, tmp_path: Path) -> None:
        """A Raspberry Pi names model and serial in its device tree."""
        (tmp_path / "model").write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\x00")
        (tmp_path / "serial-number").write_bytes(b"10000000abcdef\x00")
        hardware = station.read_hardware.__wrapped__(tmp_path)
        assert hardware.model == "Raspberry Pi 5 Model B Rev 1.0"
        assert hardware.serial_number == "10000000abcdef"
        assert station.read_hardware.__wrapped__(tmp_path / "absent").model is None

    def test_capture_from_the_profile(self) -> None:
        """The profile's audio and stream settings; an unreadable profile gives none."""
        stored = MicrophoneProfile(
            slug="ultramic_384_evo",
            name="UltraMic",
            config={"audio": {"sample_rate_hz": 384000}, "stream": {"segment_duration_s": 15}},
        )
        capture = microphones.capture_of(stored)
        assert capture is not None
        assert (capture.sample_rate_hz, capture.segment_duration_s) == (384000, 15)
        assert microphones.capture_of(None) is None
        broken = MicrophoneProfile(slug="x", name="X", config={"audio": {"sample_rate_hz": -1}})
        with structlog.testing.capture_logs() as logs:
            assert microphones.capture_of(broken) is None
        assert [(entry["event"], entry["fields"]) for entry in logs] == [
            ("api.profile_unreadable", ["audio.sample_rate_hz"])
        ]
        assert "-1" not in str(logs)
