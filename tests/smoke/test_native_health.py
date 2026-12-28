"""Native smoke tests — health, status files, signals, and durability without containers.

Launches Stage 2 native processes via
:class:`~silvasonic.test_utils.process_harness.NativeStationHarness`
(zero Podman, zero Redis, zero root privileges).
"""

from __future__ import annotations

import json
import re
import signal
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from silvasonic.core.database.schema import SCHEMA_VERSION
from silvasonic.core.schemas.status import HeartbeatPayload
from silvasonic.test_utils.process_harness import (
    NativeStationHarness,
    allocate_ephemeral_port,
    listening_tcp_endpoints,
    listening_tcp_ports,
    require_caddy_binary,
    require_native_tool_or_skip,
)
from silvasonic.test_utils.process_harness import (
    native_station as native_station,
)
from silvasonic.test_utils.stack import seed_station

# A build asset of the Station app, as index.html links it.
_APP_ASSET = re.compile(r'"(/_app/immutable/[\w./-]+\.js)"')

# Errors a database client logs when SQLite refuses or delays its work.
_DB_ERROR_MARKERS = (
    "IntegrityError",
    "OperationalError",
    "database is locked",
    "database.slow_transaction",
    "SchemaVersionError",
    "database.schema_version_refused",
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _assert_fresh_status(beat: HeartbeatPayload, *, max_age_s: float = 15.0) -> None:
    """Assert *beat* carries a recent epoch timestamp within *max_age_s* of now."""
    assert beat.timestamp > 0, f"non-positive status timestamp: {beat.timestamp!r}"
    age = abs(time.time() - beat.timestamp)
    assert age <= max_age_s, f"stale status.json timestamp: age={age:.2f}s (max {max_age_s}s)"


def _assert_pure_json_stdout(stdout: str, *, service: str) -> list[dict[str, object]]:
    """Assert every non-empty stdout line from *service* is a valid JSON object."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert lines, f"{service} emitted zero stdout log lines"
    parsed: list[dict[str, object]] = []
    for idx, line in enumerate(lines, start=1):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            pytest.fail(f"{service} emitted non-JSON stdout line #{idx}: {line!r} ({exc})")
        assert isinstance(obj, dict), f"{service} stdout line #{idx} is not a JSON object: {obj!r}"
        parsed.append(obj)
    return parsed


@pytest.mark.smoke
class TestNativePythonServices:
    """Every native Python service boots without Podman/Redis, writes status.json, and stops."""

    def test_controller_native_lifecycle(self, native_station: NativeStationHarness) -> None:
        """Controller boots in native mode, seeds SQLite, opens 0 TCP ports, stops cleanly."""
        proc = native_station.start_service("controller")
        beat = proc.wait_for_status(timeout=15.0)

        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "controller"
        assert beat.instance_id == "controller"
        assert beat.health["status"] == "ok"
        assert beat.version == native_station.release_version
        assert "resources" in beat.meta
        assert "host_resources" in beat.meta
        assert listening_tcp_ports(proc.pid) == set()

        con = sqlite3.connect(f"file:{native_station.database_path}?mode=ro", uri=True)
        try:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master")}
            sections = {row[0] for row in con.execute("SELECT section FROM settings")}
            modules = {row[0] for row in con.execute("SELECT id FROM modules")}
        finally:
            con.close()
        assert version == SCHEMA_VERSION
        assert {"recordings", "microphones", "settings", "modules"} <= tables
        assert "station" in sections
        assert {"birdnet", "bats"} <= modules

        rc = proc.stop(timeout=5.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        _assert_pure_json_stdout(proc.stdout_text(), service="controller")

    def test_processor_native_lifecycle(self, native_station: NativeStationHarness) -> None:
        """Processor boots natively with status.json, 0 TCP ports, JSON logs, clean SIGTERM."""
        proc = native_station.start_service("processor")
        beat = proc.wait_for_status(timeout=15.0)

        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "processor"
        assert beat.instance_id == "processor"
        assert beat.health["status"] == "ok"
        assert beat.version == native_station.release_version
        assert "resources" in beat.meta
        assert listening_tcp_ports(proc.pid) == set()

        rc = proc.stop(timeout=5.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        _assert_pure_json_stdout(proc.stdout_text(), service="processor")

    def test_api_native_lifecycle(self, native_station: NativeStationHarness) -> None:
        """Station API binds strictly on loopback, writes status.json, and stops cleanly."""
        proc = native_station.start_service("api")
        beat = proc.wait_for_status(timeout=15.0)

        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "api"
        assert beat.instance_id == "api"
        assert beat.health["status"] == "ok"
        assert beat.version == native_station.release_version
        assert "resources" in beat.meta
        assert listening_tcp_endpoints(proc.pid) == {("127.0.0.1", native_station.api_port)}

        resp = httpx.get(
            f"{native_station.api_url}/api/v1/health",
            timeout=5.0,
            trust_env=False,
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

        rc = proc.stop(timeout=5.0)
        # Uvicorn finishes graceful lifespan shutdown, then re-raises SIGTERM (-15).
        assert rc in (0, -signal.SIGTERM), proc.logs()
        assert proc.has_notified("STOPPING=1")
        events = _assert_pure_json_stdout(proc.stdout_text(), service="api")
        assert any(event.get("event") == "service_stopped" for event in events), proc.logs()

    def test_birdnet_native_idle_lifecycle(self, native_station: NativeStationHarness) -> None:
        """BirdNET stays idle without its marker file, opens 0 TCP ports, and stops cleanly."""
        native_station.disable_worker_marker("birdnet")
        proc = native_station.start_service("birdnet")
        beat = proc.wait_for_status(timeout=15.0)

        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "birdnet"
        assert beat.instance_id == "birdnet"
        assert beat.health["status"] == "ok"
        assert beat.version == native_station.release_version
        assert "resources" in beat.meta
        assert "analysis" in beat.meta
        analysis = beat.meta["analysis"]
        for key in (
            "backlog_pending",
            "total_analyzed",
            "total_detections",
            "total_errors",
            "avg_inference_ms",
        ):
            assert key in analysis
        assert listening_tcp_ports(proc.pid) == set()

        rc = proc.stop(timeout=5.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        _assert_pure_json_stdout(proc.stdout_text(), service="birdnet")

    def test_bats_native_idle_lifecycle(self, native_station: NativeStationHarness) -> None:
        """Bats stays idle without its marker file, opens 0 TCP ports, and stops cleanly."""
        native_station.disable_worker_marker("bats")
        proc = native_station.start_service("bats")
        beat = proc.wait_for_status(timeout=15.0)

        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "bats"
        assert beat.instance_id == "bats"
        assert beat.health["status"] == "ok"
        assert beat.version == native_station.release_version
        assert "resources" in beat.meta
        assert listening_tcp_ports(proc.pid) == set()

        rc = proc.stop(timeout=5.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        _assert_pure_json_stdout(proc.stdout_text(), service="bats")

    def test_fleet_agent_native_lifecycle(self, native_station: NativeStationHarness) -> None:
        """Fleet-Agent stays up unconfigured with degraded fleet component and 0 TCP ports."""
        proc = native_station.start_service("fleet-agent")
        beat = proc.wait_for_status(timeout=15.0)

        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "fleet-agent"
        assert beat.instance_id == "fleet-agent"
        assert beat.health["status"] == "ok"
        assert beat.health["components"]["fleet"]["healthy"] is False
        assert beat.version == native_station.release_version
        assert "resources" in beat.meta
        assert listening_tcp_ports(proc.pid) == set()

        rc = proc.stop(timeout=5.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        _assert_pure_json_stdout(proc.stdout_text(), service="fleet-agent")

    def test_fleet_agent_stays_healthy_when_fleet_server_unreachable(
        self, native_station: NativeStationHarness, tmp_path: Path
    ) -> None:
        """Configured native Fleet-Agent stays healthy (fleet unreachable) when server is down."""
        native_station.migrate_database()
        seed_station(native_station.data_root / "database", "Native Fleet Smoke Test")
        native_station.start_service("api")

        cred_dir = tmp_path / "creds"
        cred_dir.mkdir(mode=0o700)
        token_file = cred_dir / "fleet-token"
        token_file.write_text("sft_smoke-test-token-issued-by-no-server\n", encoding="utf-8")
        token_file.chmod(0o600)

        closed_port = allocate_ephemeral_port()
        proc = native_station.start_service(
            "fleet-agent",
            extra_env={
                "CREDENTIALS_DIRECTORY": str(cred_dir),
                "SILVASONIC_FLEET_URL": f"http://127.0.0.1:{closed_port}",
                "SILVASONIC_FLEET_ALLOW_HTTP": "true",
                "SILVASONIC_HEARTBEAT_INTERVAL_S": "0.5",
            },
        )
        assert proc.has_notified("READY=1")
        assert listening_tcp_ports(proc.pid) == set()

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if "fleet_agent.not_delivered" in proc.stdout_text():
                break
            if (early_rc := proc.returncode) is not None:
                pytest.fail(f"fleet-agent exited early (rc={early_rc}):\n{proc.logs()}")
            time.sleep(0.1)
        assert "fleet_agent.not_delivered" in proc.stdout_text(), proc.logs()

        beat = proc.wait_for_status(
            timeout=15.0,
            predicate=lambda b: (
                b.health.get("components", {}).get("fleet", {}).get("details") == "unreachable"
            ),
        )
        _assert_fresh_status(beat)
        assert beat.service == "fleet-agent"
        assert beat.instance_id == "fleet-agent"
        assert beat.health["status"] == "ok"
        assert beat.health["components"]["fleet"].model_dump() == {
            "healthy": False,
            "details": "unreachable",
            "required": False,
            "state": "failed",
        }
        assert proc.returncode is None

        rc = proc.stop(timeout=5.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        _assert_pure_json_stdout(proc.stdout_text(), service="fleet-agent")


@pytest.mark.smoke
class TestNativeDatabaseIntegrity:
    """SQLite stays consistent with zero client DB error logs across Controller + Processor."""

    def test_no_database_errors_across_controller_and_processor(
        self, native_station: NativeStationHarness
    ) -> None:
        controller = native_station.start_service("controller")
        processor = native_station.start_service("processor")

        controller.wait_for_status(timeout=15.0)
        processor.wait_for_status(timeout=15.0)

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if "controller.database_connected" in controller.stdout_text():
                break
            time.sleep(0.1)
        assert "controller.database_connected" in controller.stdout_text(), controller.logs()

        con = sqlite3.connect(f"file:{native_station.database_path}?mode=ro", uri=True)
        try:
            integrity = con.execute("PRAGMA integrity_check").fetchall()
            fk_violations = con.execute("PRAGMA foreign_key_check").fetchall()
        finally:
            con.close()
        assert integrity == [("ok",)], f"integrity_check: {integrity}"
        assert fk_violations == [], f"foreign_key_check: {fk_violations}"

        problems: list[str] = []
        unread: list[str] = []
        for proc in (controller, processor):
            logs = proc.stdout_text() + proc.stderr_text()
            if not logs.strip():
                unread.append(proc.name)
            problems.extend(
                f"{proc.name}: {line.strip()}"
                for line in logs.splitlines()
                if any(marker in line for marker in _DB_ERROR_MARKERS)
            )
        assert not unread, f"no log lines read from: {', '.join(unread)}"
        assert not problems, "database errors in service logs:\n" + "\n".join(
            dict.fromkeys(problems)
        )


@pytest.mark.smoke
class TestNativeRecorderHealth:
    """Native Rust ``silvasonic-recorder`` satisfies status.json, FLAC, and Ruling S-1."""

    def test_recorder_ready_flac_ruling_s1_and_clean_stop(
        self, native_station: NativeStationHarness
    ) -> None:
        instance_id = "smoke-rec-0001"
        workspace_name = "smoke-rec-0001"
        proc = native_station.start_recorder(
            instance_id=instance_id,
            workspace_name=workspace_name,
            segment_duration_s=2,
        )

        beat = proc.wait_for_status(
            timeout=15.0,
            predicate=lambda b: b.recorder is not None and b.recorder.state == "recording",
        )
        assert proc.has_notified("READY=1")
        _assert_fresh_status(beat)
        assert beat.service == "recorder"
        assert beat.instance_id == instance_id
        assert beat.health["status"] == "ok"
        assert isinstance(beat.version, str) and beat.version.strip()
        assert beat.recorder is not None
        assert beat.recorder.state == "recording"
        assert listening_tcp_ports(proc.pid) == set()

        # Wait for at least one promoted .flac segment.
        workspace_dir = native_station.data_root / "recorder" / workspace_name
        raw_dir = workspace_dir / "data" / "raw"
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if list(raw_dir.glob("*.flac")):
                break
            time.sleep(0.1)
        assert list(raw_dir.glob("*.flac")), f"No .flac segment written:\n{proc.logs()}"

        # Ruling S-1: fsync-before-promote durability status fields, zero pending_sync markers.
        latest = proc.wait_for_status(
            timeout=10.0,
            predicate=lambda b: isinstance(b.meta.get("recording"), dict),
        )
        _assert_fresh_status(latest)
        rec_meta = latest.meta["recording"]
        assert isinstance(rec_meta, dict)
        assert rec_meta["failed_syncs"] == 0
        awaiting = rec_meta["awaiting_promotion"]
        assert isinstance(awaiting, int) and awaiting >= 0
        oldest = rec_meta.get("oldest_awaiting_promotion_s")
        assert oldest is None or (isinstance(oldest, (int, float)) and oldest >= 0)
        assert not (workspace_dir / ".buffer" / "pending_sync").exists()

        rc = proc.stop(timeout=15.0)
        assert rc == 0, proc.logs()
        assert proc.has_notified("STOPPING=1")
        stopped = proc.read_status()
        assert stopped is not None
        assert stopped.recorder is not None
        assert stopped.recorder.state == "stopped"


@pytest.mark.smoke
class TestNativeGatewayHealth:
    """Native Caddy Station Gateway enforces auth across hosts and caches SPA assets."""

    def test_gateway_auth_and_every_host(
        self, native_station: NativeStationHarness, tmp_path: Path
    ) -> None:
        require_caddy_binary()
        web_stub = tmp_path / "web-stub"
        web_stub.mkdir()
        (web_stub / "index.html").write_text(
            "<!doctype html><title>Silvasonic</title><body>ok</body>",
            encoding="utf-8",
        )
        native_station.start_service("api")
        caddy = native_station.start_caddy(web_root=web_stub)
        assert listening_tcp_endpoints(caddy.pid) == {("127.0.0.1", native_station.caddy_port)}

        url = f"{native_station.caddy_url}/"
        for name in ("localhost", "127.0.0.1", "192.0.2.10", "station.example"):
            anonymous = httpx.get(url, timeout=5.0, headers={"Host": name}, trust_env=False)
            assert anonymous.status_code == 401, f"Host {name}: {anonymous.status_code}"
            assert anonymous.headers.get("www-authenticate", "").lower().startswith("basic")
            resp = httpx.get(
                url,
                timeout=5.0,
                headers={"Host": name},
                auth=native_station.gateway_auth,
                trust_env=False,
            )
            assert resp.status_code == 200, f"Host {name}: {resp.status_code}"
            assert "<title>Silvasonic</title>" in resp.text

        assert caddy.stop(timeout=5.0) == 0

    def test_gateway_serves_station_app_and_cache_headers(
        self, native_station: NativeStationHarness
    ) -> None:
        require_caddy_binary()
        web_build = _REPO_ROOT / "web" / "build"
        if not (web_build / "index.html").is_file():
            require_native_tool_or_skip(
                f"Station SPA build missing at {web_build / 'index.html'}; "
                "run `pnpm --dir web run build` first"
            )
        native_station.start_service("api")
        native_station.start_caddy(web_root=web_build)

        base = native_station.caddy_url
        for path in ("/", "/_app/immutable/missing.js"):
            assert httpx.get(f"{base}{path}", timeout=5.0, trust_env=False).status_code == 401, path

        page = httpx.get(f"{base}/", timeout=5.0, auth=native_station.gateway_auth, trust_env=False)
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert "<title>Silvasonic</title>" in page.text
        assets = _APP_ASSET.findall(page.text)
        assert assets, "index.html links no build asset under /_app/immutable/"

        asset = httpx.get(
            f"{base}{assets[0]}",
            timeout=5.0,
            auth=native_station.gateway_auth,
            trust_env=False,
        )
        assert asset.status_code == 200
        assert "javascript" in asset.headers["content-type"]
        assert "immutable" in asset.headers.get("cache-control", "")

        spa_route = httpx.get(
            f"{base}/recordings/today",
            timeout=5.0,
            auth=native_station.gateway_auth,
            trust_env=False,
        )
        assert spa_route.status_code == 200
        assert "<title>Silvasonic</title>" in spa_route.text
        assert spa_route.headers.get("cache-control") == "no-cache"

        missing = httpx.get(
            f"{base}/_app/immutable/missing.js",
            timeout=5.0,
            auth=native_station.gateway_auth,
            trust_env=False,
        )
        assert missing.status_code == 404
        assert "immutable" not in missing.headers.get("cache-control", "")
