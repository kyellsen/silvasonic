"""Integration tests: microphone profiles CRUD, role enforcement, audit log and events."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.models import AuditLog, MicrophoneProfile
from silvasonic.core.database.session import create_station_engine
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ._factories import Station, microphone


def _profile_payload(
    slug: str = "custom-mic-48k",
    name: str = "Custom 48k",
    sample_rate_hz: int = 48_000,
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "slug": slug,
        "name": name,
        "description": "Custom test profile",
        "audio": {
            "sample_rate_hz": sample_rate_hz,
            "channels": 1,
            "sample_format": "S16LE",
        },
        "processing": {"gain_db": 0.0, "chunk_frames": 4096},
        "stream": {
            "raw_enabled": True,
            "processed_enabled": True,
            "live_stream_enabled": False,
            "segment_duration_s": 10,
        },
    }
    payload.update(overrides)
    return payload


@pytest.fixture
async def write_client(
    station: Station, tmp_path: Path
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, str], dict[str, str]]]:
    """API client with writes enabled, returning (client, admin_headers, viewer_headers)."""
    admin_headers = await station.bearer_headers("admin")
    viewer_headers = await station.bearer_headers("viewer")
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(API_STORAGE_PATH=tmp_path, API_WRITES_ENABLED=True)
    app = create_app(settings, engine=reader, writer=station.engine)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http, admin_headers, viewer_headers
    await reader.dispose()


@pytest.mark.integration
class TestMicrophoneProfileCrud:
    """POST / GET / PUT / DELETE on /microphone-profiles."""

    async def test_create_get_replace_delete_lifecycle(
        self,
        write_client: tuple[httpx.AsyncClient, dict[str, str], dict[str, str]],
        station: Station,
    ) -> None:
        """Full custom profile CRUD lifecycle writes audit_log entries and events."""
        http, admin, viewer = write_client

        # Create (POST 201)
        created = await http.post(
            "/api/v1/microphone-profiles", json=_profile_payload(), headers=admin
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["slug"] == "custom-mic-48k"
        assert body["name"] == "Custom 48k"
        assert body["built_in"] is False
        assert body["in_use"] is False

        # Read single (GET 200 as viewer)
        fetched = await http.get("/api/v1/microphone-profiles/custom-mic-48k", headers=viewer)
        assert fetched.status_code == 200
        assert fetched.json() == body

        # Replace (PUT 200)
        replaced = await http.put(
            "/api/v1/microphone-profiles/custom-mic-48k",
            json=_profile_payload(name="Renamed 48k", description="Updated"),
            headers=admin,
        )
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["name"] == "Renamed 48k"
        assert replaced.json()["description"] == "Updated"

        # Delete (DELETE 204)
        deleted = await http.delete("/api/v1/microphone-profiles/custom-mic-48k", headers=admin)
        assert deleted.status_code == 204

        # Gone (GET 404)
        missing = await http.get("/api/v1/microphone-profiles/custom-mic-48k", headers=viewer)
        assert missing.status_code == 404

        # Audit log recorded all three mutations
        async with AsyncSession(station.engine) as db:
            actions = list(
                (await db.execute(select(AuditLog.action).order_by(AuditLog.occurred_at))).scalars()
            )
        assert actions == [
            "microphone_profile.created",
            "microphone_profile.updated",
            "microphone_profile.deleted",
        ]

        # Events feed captured the mutations
        events = await http.get(
            "/api/v1/events", params={"type": "microphone_profile."}, headers=viewer
        )
        assert events.status_code == 200
        event_types = [item["type"] for item in events.json()["items"]]
        assert event_types == [
            "microphone_profile.deleted",
            "microphone_profile.updated",
            "microphone_profile.created",
        ]

    async def test_duplicate_built_in_and_in_use_conflicts(
        self,
        write_client: tuple[httpx.AsyncClient, dict[str, str], dict[str, str]],
        station: Station,
    ) -> None:
        """Duplicate slug, built-in edits/deletes, and deleting an in-use profile are 409."""
        http, admin, viewer = write_client

        await station.add(
            MicrophoneProfile(
                slug="builtin-48k",
                name="Built-in",
                description=None,
                config={
                    "schema_version": "2.0",
                    "audio": {"sample_rate_hz": 48_000, "channels": 1, "sample_format": "S16LE"},
                    "processing": {"gain_db": 0.0, "chunk_frames": 4096},
                    "stream": {"raw_enabled": True, "processed_enabled": True},
                },
                built_in=True,
            ),
            MicrophoneProfile(
                slug="assigned-48k",
                name="Assigned",
                description=None,
                config={
                    "schema_version": "2.0",
                    "audio": {"sample_rate_hz": 48_000, "channels": 1, "sample_format": "S16LE"},
                    "processing": {"gain_db": 0.0, "chunk_frames": 4096},
                    "stream": {"raw_enabled": True, "processed_enabled": True},
                },
                built_in=False,
            ),
        )
        await station.add(microphone(profile_slug="assigned-48k"))

        # Duplicate POST -> 409
        dup = await http.post(
            "/api/v1/microphone-profiles",
            json=_profile_payload(slug="builtin-48k"),
            headers=admin,
        )
        assert dup.status_code == 409

        # Built-in PUT and DELETE -> 409
        put_builtin = await http.put(
            "/api/v1/microphone-profiles/builtin-48k",
            json=_profile_payload(slug="builtin-48k"),
            headers=admin,
        )
        assert put_builtin.status_code == 409
        del_builtin = await http.delete("/api/v1/microphone-profiles/builtin-48k", headers=admin)
        assert del_builtin.status_code == 409

        # In-use profile shows in_use=True and refuses DELETE -> 409
        got = await http.get("/api/v1/microphone-profiles/assigned-48k", headers=viewer)
        assert got.status_code == 200
        assert got.json()["in_use"] is True
        del_in_use = await http.delete("/api/v1/microphone-profiles/assigned-48k", headers=admin)
        assert del_in_use.status_code == 409

    async def test_validation_and_role_enforcement(
        self,
        write_client: tuple[httpx.AsyncClient, dict[str, str], dict[str, str]],
        client: httpx.AsyncClient,
    ) -> None:
        """Invalid slugs/payloads return 422; non-admin gets 403; writes_disabled gets 403."""
        http, admin, viewer = write_client

        # Viewer cannot create, replace or delete
        assert (
            await http.post("/api/v1/microphone-profiles", json=_profile_payload(), headers=viewer)
        ).status_code == 403
        assert (
            await http.put(
                "/api/v1/microphone-profiles/custom-mic-48k",
                json=_profile_payload(),
                headers=viewer,
            )
        ).status_code == 403
        assert (
            await http.delete("/api/v1/microphone-profiles/custom-mic-48k", headers=viewer)
        ).status_code == 403

        # Invalid slug -> 422
        bad_slug = await http.post(
            "/api/v1/microphone-profiles",
            json=_profile_payload(slug="Bad Slug!"),
            headers=admin,
        )
        assert bad_slug.status_code == 422

        # Slug mismatch on PUT -> 422
        mismatch = await http.put(
            "/api/v1/microphone-profiles/other-slug",
            json=_profile_payload(slug="custom-mic-48k"),
            headers=admin,
        )
        assert mismatch.status_code == 422

        # Unknown slug on PUT / DELETE -> 404
        assert (
            await http.put(
                "/api/v1/microphone-profiles/does-not-exist",
                json=_profile_payload(slug="does-not-exist"),
                headers=admin,
            )
        ).status_code == 404
        assert (
            await http.delete("/api/v1/microphone-profiles/does-not-exist", headers=admin)
        ).status_code == 404

        # API_WRITES_ENABLED=False (default `client` fixture) -> 403 writes_disabled
        disabled = await client.post("/api/v1/microphone-profiles", json=_profile_payload())
        assert disabled.status_code == 403
        assert disabled.json()["code"] == "writes_disabled"
