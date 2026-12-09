"""Integration tests: /sync/target CRUD, secret redaction, encryption, test probe and audit log."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.crypto import decrypt_value, generate_key
from silvasonic.core.database.models import AuditLog, SettingsSection
from silvasonic.core.database.session import create_station_engine
from silvasonic.core.schemas import api as v1
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ._factories import Station


@pytest.fixture
async def sync_write_client(
    station: Station, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, str], dict[str, str], str]]:
    """API client with writes enabled and a fresh Fernet key in SILVASONIC_ENCRYPTION_KEY."""
    key = generate_key()
    monkeypatch.setenv("SILVASONIC_ENCRYPTION_KEY", key)
    admin_headers = await station.bearer_headers("admin")
    viewer_headers = await station.bearer_headers("viewer")
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(API_STORAGE_PATH=tmp_path, API_WRITES_ENABLED=True)
    app = create_app(settings, engine=reader, writer=station.engine)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://station") as http:
        yield http, admin_headers, viewer_headers, key
    await reader.dispose()


@pytest.mark.integration
class TestSyncTargetCrudAndTest:
    """GET / PUT / DELETE /sync/target and POST /sync/target/test."""

    async def test_put_get_preserve_secret_and_delete(
        self,
        sync_write_client: tuple[httpx.AsyncClient, dict[str, str], dict[str, str], str],
        station: Station,
    ) -> None:
        """Secrets are encrypted at rest, never returned or logged, preserved when omitted."""
        http, admin, _viewer, key = sync_write_client

        # Seed existing non-target sync settings to verify they are preserved
        await station.add(SettingsSection(section="sync", value={"poll_interval_s": 45}))

        # Initially unconfigured -> 404
        assert (await http.get("/api/v1/sync/target", headers=admin)).status_code == 404

        # PUT with secret
        secret_value = "super-secret-webdav-pass-42"
        saved = await http.put(
            "/api/v1/sync/target",
            json={
                "type": "webdav",
                "url": "https://user:leaked@cloud.example/remote.php/dav/files/silva",
                "path": "recordings/nord",
                "username": "silva",
                "secret": secret_value,
                "options": {"vendor": "nextcloud"},
            },
            headers=admin,
        )
        assert saved.status_code == 200, saved.text
        assert secret_value not in saved.text
        body = saved.json()
        assert body["type"] == "webdav"
        assert body["url"] == "https://***@cloud.example/remote.php/dav/files/silva"
        assert body["path"] == "recordings/nord"
        assert body["username"] == "silva"
        assert body["has_secret"] is True
        assert body["options"] == {"vendor": "nextcloud"}

        # Stored row in SQLite has encrypted secret and preserved poll_interval_s
        async with AsyncSession(station.engine) as db:
            row = await db.get(SettingsSection, "sync")
            assert row is not None
            assert row.value["poll_interval_s"] == 45
            stored_pass = row.value["remote_config"]["pass"]
            assert stored_pass.startswith("enc:")
            assert decrypt_value(stored_pass, key.encode("utf-8")) == secret_value

        # GET /sync/target returns the same redacted target
        fetched = await http.get("/api/v1/sync/target", headers=admin)
        assert fetched.status_code == 200
        assert fetched.json() == body
        assert secret_value not in fetched.text

        # Subsequent PUT omitting `secret` preserves the stored encrypted secret
        updated = await http.put(
            "/api/v1/sync/target",
            json={
                "type": "webdav",
                "url": "https://cloud.example/remote.php/dav/files/silva",
                "path": "recordings/sud",
                "username": "silva",
                "options": {"vendor": "nextcloud"},
            },
            headers=admin,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["path"] == "recordings/sud"
        assert updated.json()["has_secret"] is True

        async with AsyncSession(station.engine) as db:
            row = await db.get(SettingsSection, "sync")
            assert row is not None
            assert (
                decrypt_value(row.value["remote_config"]["pass"], key.encode("utf-8"))
                == secret_value
            )

        # DELETE removes target and secret while keeping poll_interval_s
        removed = await http.delete("/api/v1/sync/target", headers=admin)
        assert removed.status_code == 204
        assert (await http.get("/api/v1/sync/target", headers=admin)).status_code == 404

        async with AsyncSession(station.engine) as db:
            row = await db.get(SettingsSection, "sync")
            assert row is not None
            assert row.value["poll_interval_s"] == 45
            assert row.value["remote_type"] is None
            assert row.value["remote_config"] == {}
            audit_rows = list(
                (await db.execute(select(AuditLog).order_by(AuditLog.occurred_at))).scalars()
            )
        assert [entry.action for entry in audit_rows] == [
            "sync.target.updated",
            "sync.target.updated",
            "sync.target.deleted",
        ]
        # Secret never appears in any audit_log row
        for entry in audit_rows:
            assert secret_value not in str(entry.changes)

    async def test_validation_encryption_key_and_roles(
        self,
        sync_write_client: tuple[httpx.AsyncClient, dict[str, str], dict[str, str], str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Secrets in options -> 422; missing encryption key -> 503; viewer -> 403."""
        http, admin, viewer, _key = sync_write_client

        # Viewer is forbidden on all /sync/target endpoints
        assert (await http.get("/api/v1/sync/target", headers=viewer)).status_code == 403
        assert (
            await http.put("/api/v1/sync/target", json={"type": "webdav"}, headers=viewer)
        ).status_code == 403
        assert (await http.delete("/api/v1/sync/target", headers=viewer)).status_code == 403
        assert (await http.post("/api/v1/sync/target/test", headers=viewer)).status_code == 403

        # Secret key inside options -> 422
        bad_opt = await http.put(
            "/api/v1/sync/target",
            json={"type": "s3", "options": {"secret_access_key": "oops"}},
            headers=admin,
        )
        assert bad_opt.status_code == 422

        # Missing SILVASONIC_ENCRYPTION_KEY when secret supplied -> 503
        monkeypatch.delenv("SILVASONIC_ENCRYPTION_KEY", raising=False)
        no_key = await http.put(
            "/api/v1/sync/target",
            json={"type": "webdav", "url": "https://cloud.example", "secret": "s3cr3t"},
            headers=admin,
        )
        assert no_key.status_code == 503
        assert no_key.json()["code"] == "encryption_key_missing"

    async def test_sync_target_test_stored_and_ad_hoc(
        self,
        sync_write_client: tuple[httpx.AsyncClient, dict[str, str], dict[str, str], str],
        station: Station,
    ) -> None:
        """POST /sync/target/test tests stored or supplied config without mutating state."""
        http, admin, _viewer, _key = sync_write_client

        # Unconfigured and no body -> 200 ok=False
        empty = await http.post("/api/v1/sync/target/test", headers=admin)
        assert empty.status_code == 200
        assert empty.json()["ok"] is False

        # Ad-hoc body delegates to probe_sync_target and does not persist anything
        fake_probe = AsyncMock(
            return_value=v1.SyncTestResult(ok=True, duration_ms=42, message="Target is reachable.")
        )
        with patch("silvasonic.api.routes.sync.probe_sync_target", fake_probe):
            res = await http.post(
                "/api/v1/sync/target/test",
                json={
                    "type": "s3",
                    "url": "https://s3.example",
                    "username": "AKIAEXAMPLE",
                    "secret": "temporary-secret",
                    "options": {"region": "eu-central-1"},
                },
                headers=admin,
            )
        assert res.status_code == 200
        assert res.json() == {"ok": True, "duration_ms": 42, "message": "Target is reachable."}
        fake_probe.assert_awaited_once()
        assert (await http.get("/api/v1/sync/target", headers=admin)).status_code == 404

        # Audit log recorded the test without the secret
        async with AsyncSession(station.engine) as db:
            entries = list(
                (
                    await db.execute(
                        select(AuditLog).where(AuditLog.action == "sync.target.tested")
                    )
                ).scalars()
            )
        assert len(entries) == 1
        assert entries[0].outcome == "success"
        assert "temporary-secret" not in str(entries[0].changes)
