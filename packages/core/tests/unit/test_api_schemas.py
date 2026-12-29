"""Unit tests for the Station API response shapes (silvasonic.core.schemas.api)."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from silvasonic.core.schemas import api
from silvasonic.core.schemas import environment as env_schemas


@pytest.mark.unit
class TestApiSchemas:
    """The shapes serialise into the contract's JSON."""

    def test_page_carries_items_and_a_null_cursor(self) -> None:
        """A list is ``{items, next_cursor}``; the last page has ``null``."""
        page = api.Page[api.HeatmapCell](
            items=[api.HeatmapCell(date="2026-11-10", hour=6, detection_count=3)],
            next_cursor=None,
        )
        assert json.loads(page.model_dump_json()) == {
            "items": [{"date": "2026-11-10", "hour": 6, "detection_count": 3}],
            "next_cursor": None,
        }

    def test_timestamps_are_utc_with_z(self) -> None:
        """An aware datetime serialises as RFC 3339 in UTC."""
        bucket = api.TimelineBucket(
            start=datetime(2026, 11, 10, 6, tzinfo=UTC), detection_count=1, species_count=1
        )
        assert json.loads(bucket.model_dump_json())["start"] == "2026-11-10T06:00:00Z"

    def test_timeline_bucket_categories_distinguishes_absent_empty_and_present(self) -> None:
        """Absent categories omit the key; an empty list stays []; populated items serialise."""
        start = datetime(2026, 11, 10, 0, tzinfo=UTC)
        absent = api.TimelineBucket(start=start, detection_count=3, species_count=1)
        assert "categories" not in json.loads(absent.model_dump_json())

        empty = api.TimelineBucket(start=start, detection_count=0, species_count=0, categories=[])
        assert json.loads(empty.model_dump_json())["categories"] == []

        populated = api.TimelineBucket(
            start=start,
            detection_count=5,
            species_count=2,
            categories=[
                api.TimelineCategoryCount(
                    category="bird",
                    record_type="species",
                    detection_count=3,
                    species_count=2,
                ),
                api.TimelineCategoryCount(
                    category="human",
                    record_type="sound_class",
                    detection_count=2,
                    species_count=1,
                ),
            ],
        )
        assert json.loads(populated.model_dump_json())["categories"] == [
            {
                "category": "bird",
                "record_type": "species",
                "detection_count": 3,
                "species_count": 2,
            },
            {
                "category": "human",
                "record_type": "sound_class",
                "detection_count": 2,
                "species_count": 1,
            },
        ]

    def test_naive_timestamp_is_refused(self) -> None:
        """A time without zone cannot reach a response."""
        with pytest.raises(ValidationError):
            api.TimelineBucket(start=datetime(2026, 11, 10, 6), detection_count=1, species_count=1)

    def test_summary_serialises_from_by_its_contract_name(self) -> None:
        """``from`` is a Python keyword; the field still leaves as ``from``."""
        summary = api.StatsSummary(
            from_=datetime(2026, 11, 1, tzinfo=UTC),
            to=None,
            recording_count=0,
            recorded_duration_s=0.0,
            detection_count=0,
            species_count=0,
            new_species_count=0,
        )
        data = json.loads(summary.model_dump_json(by_alias=True))
        assert data["from"] == "2026-11-01T00:00:00Z"
        assert "from_" not in data

    def test_category_stats_list_serialises_all_required_fields(self) -> None:
        """``CategoryStatsList`` carries each category's counts, record_type and validation."""
        body = api.CategoryStatsList(
            items=[
                api.CategoryStats(
                    category="bird",
                    record_type="species",
                    detection_count=4,
                    species_count=2,
                    validation="benchmarked",
                )
            ]
        )
        assert json.loads(body.model_dump_json()) == {
            "items": [
                {
                    "category": "bird",
                    "record_type": "species",
                    "detection_count": 4,
                    "species_count": 2,
                    "validation": "benchmarked",
                }
            ]
        }

    def test_problem_leaves_out_what_it_does_not_know(self) -> None:
        """A problem document dumped without ``None`` fields keeps the required four."""
        problem = api.Problem(type="about:blank", title="Not Found", status=404, code="not_found")
        assert problem.model_dump(exclude_none=True) == {
            "type": "about:blank",
            "title": "Not Found",
            "status": 404,
            "code": "not_found",
        }

    def test_uuid_serialises_with_hyphens(self) -> None:
        """Identifiers leave in the canonical form, not as stored (32 hex digits)."""
        review = api.DetectionReview(
            state="confirmed",
            corrected_species_id=None,
            note=None,
            reviewed_at=None,
            reviewed_by=uuid.UUID(int=1),
        )
        assert json.loads(review.model_dump_json())["reviewed_by"] == str(uuid.UUID(int=1))


@pytest.mark.unit
class TestAuthSchemas:
    """Sign-in, user, session, token (B1-F12) and audit log schemas."""

    def test_api_token_create_supports_optional_read_scope(self) -> None:
        """Personal tokens accept full-role (None) or read-only (['read']) scope (B1-F12)."""
        full = api.ApiTokenCreate(name="Automation", role="operator")
        assert full.scopes is None

        read_only = api.ApiTokenCreate(name="Monitoring", role="admin", scopes=["read"])
        assert read_only.scopes == ["read"]

    @pytest.mark.parametrize("bad_scopes", [[], ["write"], ["admin"], ["read", "write"]])
    def test_api_token_create_rejects_invalid_scopes(self, bad_scopes: list[str]) -> None:
        """Unknown or empty scope lists are rejected by ApiTokenCreate (B1-F12)."""
        with pytest.raises(ValidationError):
            api.ApiTokenCreate.model_validate(
                {"name": "Bad Token", "role": "operator", "scopes": bad_scopes}
            )

    def test_api_token_and_created_expose_scopes(self) -> None:
        """ApiToken and ApiTokenCreated carry the token's scope restriction."""
        now = datetime(2026, 12, 10, 12, tzinfo=UTC)
        created = api.ApiTokenCreated(
            id=uuid.UUID(int=1),
            name="Reader",
            role="operator",
            token_prefix="sst_abcd",
            owner_id=uuid.UUID(int=2),
            scopes=["read"],
            created_at=now,
            token="sst_" + "0" * 64,
        )
        dumped = json.loads(created.model_dump_json())
        assert dumped["scopes"] == ["read"]
        assert dumped["token"].startswith("sst_")

    def test_setup_login_user_session_and_audit_schemas_round_trip(self) -> None:
        """Core sign-in schemas validate and serialize UTC timestamps and roles."""
        now = datetime(2026, 12, 10, 12, tzinfo=UTC)
        setup = api.SetupRequest(
            setup_code="ABCD-EFGH-JKLM-NPQR-STUV",
            admin=api.SetupAdmin(username="admin", password="a-fake-test-password-123"),
            station=api.StationUpdate(name="Meadow"),
        )
        assert setup.admin.username == "admin"

        user = api.User(
            id=uuid.UUID(int=1),
            username="admin",
            role="admin",
            active=True,
            created_at=now,
        )
        session = api.Session(
            id=uuid.UUID(int=2),
            user=user,
            auth_method="password",
            created_at=now,
            expires_at=now,
            current=True,
        )
        assert session.user.role == "admin"

        entry = api.AuditEntry(
            id=uuid.UUID(int=3),
            time=now,
            actor=api.AuditActor(type="user", id=str(user.id), name="admin"),
            action="auth.login",
            outcome="success",
        )
        assert entry.actor.type == "user"


@pytest.mark.unit
class TestEnvironmentApiSchemas:
    """Planned /environment read schemas match the ADR-0053 §2.4 contract."""

    def test_environment_current_and_observations_round_trip(self) -> None:
        """Current readings, sources and observation series serialise cleanly to JSON."""
        now = datetime(2026, 6, 1, 12, 15, tzinfo=UTC)
        observed = datetime(2026, 6, 1, 12, 10, tzinfo=UTC)
        source_id = uuid.UUID(int=10)
        series_id = uuid.UUID(int=11)

        source = api.EnvironmentSource(
            id=source_id,
            kind="provider_station",
            provider="fixture_weather",
            provider_id="FX-0001",
            name="North Sea Buoy",
            location=api.Location(latitude=54.5, longitude=4.5, elevation_m=3.0),
            distance_m=4200.0,
            attribution="Fixture Weather Service (CC BY 4.0)",
            last_observed_at=observed,
            last_fetched_at=now,
        )
        current = api.EnvironmentCurrent(
            time=now,
            items=[
                api.EnvironmentCurrentValue(
                    quantity="wind_speed",
                    labels={"en": "Wind speed", "de": "Windgeschwindigkeit"},
                    unit="m/s",
                    value=4.5,
                    observed_at=observed,
                    age_s=300.0,
                    quality="checked",
                    aggregation="mean",
                    interval_s=600,
                    height_m=10.0,
                    source_id=source_id,
                    source_kind="provider_station",
                )
            ],
            sources=[source],
        )
        dumped_current = json.loads(current.model_dump_json())
        assert dumped_current["items"][0]["labels"] == {
            "en": "Wind speed",
            "de": "Windgeschwindigkeit",
        }
        assert dumped_current["sources"][0]["attribution"] == "Fixture Weather Service (CC BY 4.0)"

        observations = api.EnvironmentObservations(
            bucket="native",
            timezone="UTC",
            sources=[source],
            series=[
                api.EnvironmentSeries(
                    id=series_id,
                    source_id=source_id,
                    quantity="wind_speed",
                    labels={"en": "Wind speed", "de": "Windgeschwindigkeit"},
                    unit="m/s",
                    aggregation="mean",
                    interval_s=600,
                    height_m=10.0,
                    items=[
                        api.EnvironmentObservationPoint(
                            observed_at=observed,
                            value=4.5,
                            quality="checked",
                        )
                    ],
                )
            ],
        )
        dumped_obs = json.loads(observations.model_dump_json())
        assert dumped_obs["series"][0]["items"][0]["observed_at"] == "2026-06-01T12:10:00Z"

    def test_environment_closed_sets_are_reused_from_environment_schemas(self) -> None:
        """API schemas reuse the single-source closed Literal types from schemas.environment."""
        assert api.EnvironmentSourceKind is env_schemas.SourceKind
        assert api.EnvironmentAggregation is env_schemas.Aggregation
        assert api.EnvironmentQuality is env_schemas.ObservationQuality
        assert api.EnvironmentFetchOutcome is env_schemas.FetchOutcome

    def test_environment_contract_bounds_required_fields_and_responses(self) -> None:
        """L3 & P3: required attribution/distance, bounded query, no 404, superseded outcome."""
        openapi_path = Path(__file__).resolve().parents[4] / "docs" / "api" / "openapi.yaml"
        spec = yaml.safe_load(openapi_path.read_text(encoding="utf-8"))

        source_required = set(spec["components"]["schemas"]["EnvironmentSource"]["required"])
        assert {"distance_m", "attribution"} <= source_required
        assert api.EnvironmentSource.model_fields["distance_m"].is_required()
        assert api.EnvironmentSource.model_fields["attribution"].is_required()

        fetch_outcomes = spec["components"]["schemas"]["EnvironmentFetchOutcome"]["enum"]
        assert fetch_outcomes == ["success", "empty", "partial", "failed", "superseded"]

        current_op = spec["paths"]["/environment/current"]["get"]
        assert "404" not in current_op["responses"]

        obs_op = spec["paths"]["/environment/observations"]["get"]
        assert "404" not in obs_op["responses"]
        params = {p["name"]: p for p in obs_op["parameters"] if "name" in p}
        assert params.get("from", {}).get("required") is True
        assert params.get("to", {}).get("required") is True
        assert params["bucket"]["schema"]["enum"] == ["native", "hour", "day"]
