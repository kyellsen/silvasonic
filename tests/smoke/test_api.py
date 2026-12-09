"""Smoke tests: the Station API image on a real database, Redis and workspaces.

What only the image can get wrong: the contract it carries (``planned``
operations), ``numpy`` for spectrograms, read-only workspace mounts, the
heartbeats read from a real Redis, and what the gateway does to a stream and
to a download.
"""

import csv
import io
import re
import time
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from silvasonic.api.export import CSV_COLUMNS
from silvasonic.core.database.models import Microphone, Recording
from silvasonic.core.ids import uuid7
from silvasonic.test_utils.stack import AuthCredentials
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from testcontainers.core.container import DockerContainer


def _url(container: DockerContainer, path: str) -> str:
    host = container.get_container_host_ip()
    return f"http://{host}:{container.get_exposed_port(8000)}{path}"


def _stored_recording(database_dir: Path, workspace: Path) -> Recording:
    """A recording of a switched-off microphone, its raw file in the workspace.

    Switched off, so the Controller starts no Recorder for it.
    """
    mic = Microphone(
        id=uuid7(),
        hardware_id="smoke-api-0001",
        name="Smoke",
        serial_number="SMOKE0001",
        model="UltraMic 384K EVO",
        connection_state="disconnected",
        enrollment_state="enrolled",
        enabled=False,
        first_seen_at=datetime.now(UTC),
        last_seen_at=datetime.now(UTC),
        hardware={},
    )
    rid = uuid7()
    raw_path = f"{mic.hardware_id}/data/raw/{rid}.wav"
    file = workspace / "recorder" / raw_path
    file.parent.mkdir(parents=True)
    with wave.open(str(file), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(384_000)
        out.writeframes(b"\x00\x10" * 384_000)
    rec = Recording(
        id=rid,
        started_at=datetime.now(UTC),
        microphone_id=mic.id,
        raw_path=raw_path,
        duration_s=1.0,
        sample_rate_hz=384_000,
        channels=1,
        raw_size_bytes=file.stat().st_size,
        analysis_state={},
        clock_synced=True,
    )
    engine = create_engine(f"sqlite:///{database_dir / 'silvasonic.db'}")
    with Session(engine, expire_on_commit=False) as session:
        session.add(mic)
        session.flush()
        session.add(rec)
        session.commit()
    engine.dispose()
    return rec


@pytest.mark.smoke
class TestApi:
    """The API container answers from the station it runs on."""

    def test_unauthenticated_station_request_is_rejected(
        self, api_container: DockerContainer
    ) -> None:
        """Direct API requests without a session or Bearer token answer 401 unauthenticated."""
        response = httpx.get(_url(api_container, "/api/v1/station"), timeout=10)
        assert response.status_code == 401, response.text
        assert response.json()["code"] == "unauthenticated"

    def test_station_status_from_real_heartbeats(
        self, api_container: DockerContainer, api_auth: AuthCredentials
    ) -> None:
        """The Controller's heartbeat in Redis shows up as a running component."""
        headers = {"Authorization": f"Bearer {api_auth.api_token}"}
        deadline = time.monotonic() + 45
        components: dict[str, str] = {}
        body: dict[str, Any] = {}
        while time.monotonic() < deadline:
            response = httpx.get(
                _url(api_container, "/api/v1/station/status"), headers=headers, timeout=10
            )
            assert response.status_code == 200, response.text
            body = response.json()
            components = {item["id"]: item["state"] for item in body["components"]}
            if components.get("controller") == "running":
                break
            time.sleep(2)
        assert components.get("controller") == "running", components
        assert body["resources"]["cpu_count"] >= 1
        assert body["resources"]["memory_total_bytes"] > 0

    def test_planned_operation_is_module_unavailable(self, api_container: DockerContainer) -> None:
        """The image carries the contract: a planned operation is not a wrong address."""
        response = httpx.get(_url(api_container, "/api/v1/station/metrics"), timeout=10)
        assert (response.status_code, response.json()["code"]) == (404, "module_unavailable")
        response = httpx.get(_url(api_container, "/api/v1/no-such-thing"), timeout=10)
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

    def test_audio_and_spectrogram(
        self,
        api_container: DockerContainer,
        api_auth: AuthCredentials,
        database_dir: Path,
        api_workspace: Path,
    ) -> None:
        """Audio from the read-only workspace, and a spectrogram rendered with numpy."""
        headers = {"Authorization": f"Bearer {api_auth.api_token}"}
        rec = _stored_recording(database_dir, api_workspace)
        stored = (api_workspace / "recorder" / rec.raw_path).read_bytes()

        response = httpx.get(
            _url(api_container, f"/api/v1/recordings/{rec.id}/audio?stream=raw"),
            headers=headers,
            timeout=10,
        )
        assert response.status_code == 200, response.text
        assert response.content == stored

        response = httpx.get(
            _url(api_container, f"/api/v1/recordings/{rec.id}/spectrogram?width=300&height=100"),
            headers=headers,
            timeout=30,
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/png"
        png = response.content
        assert (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) == (300, 100)

    def test_log_stream_passes_the_gateway_unbuffered(
        self,
        api_container: DockerContainer,
        api_auth: AuthCredentials,
        gateway_container: DockerContainer,
        gateway_credentials: tuple[str, str],
    ) -> None:
        """Through Caddy and its login, the stream's first comment arrives while it stays open.

        A stream never ends by itself: a proxy that buffered it would deliver
        nothing, and the read would time out.
        """
        _ = api_container
        host = gateway_container.get_container_host_ip()
        port = int(gateway_container.get_exposed_port(80))
        url = f"http://{host}:{port}/api/v1/logs/stream"
        cookies = {"silvasonic_session": api_auth.session_token}

        assert httpx.get(url, timeout=10).status_code == 401

        deadline = time.monotonic() + 45
        first = b""
        while time.monotonic() < deadline:
            with httpx.stream(
                "GET",
                url,
                auth=gateway_credentials,
                cookies=cookies,
                timeout=httpx.Timeout(10, read=5),
            ) as response:
                if response.status_code == 503:  # the API is still subscribing to Redis
                    time.sleep(1)
                    continue
                assert response.status_code == 200, response.read()
                assert response.headers["content-type"].startswith("text/event-stream")
                first = next(response.iter_raw())
            break
        assert first.startswith(b": stream open"), first

    def test_detections_export_passes_the_gateway_as_a_download(
        self,
        api_container: DockerContainer,
        api_auth: AuthCredentials,
        gateway_container: DockerContainer,
        gateway_credentials: tuple[str, str],
    ) -> None:
        """Through Caddy and its login, the CSV export arrives as a file and ends.

        An export that fails while it streams ends without the terminating
        chunk, and reading it raises: a body read to its end is a whole file.
        On a database without detections that file is the header row; a row
        another test left behind has as many cells as the header.
        """
        _ = api_container
        host = gateway_container.get_container_host_ip()
        port = int(gateway_container.get_exposed_port(80))
        url = f"http://{host}:{port}/api/v1/detections/export?format=csv"
        cookies = {"silvasonic_session": api_auth.session_token}

        assert httpx.get(url, timeout=10).status_code == 401

        response = httpx.get(url, auth=gateway_credentials, cookies=cookies, timeout=30)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/csv")
        assert re.fullmatch(
            r'attachment; filename="silvasonic-detections-\d{8}T\d{6}Z\.csv"',
            response.headers["content-disposition"],
        ), response.headers["content-disposition"]

        body = response.content
        assert body.startswith(",".join(CSV_COLUMNS).encode() + b"\r\n"), body[:200]
        assert body.endswith(b"\r\n")
        rows = list(csv.reader(io.StringIO(body.decode(), newline="")))
        assert all(len(row) == len(CSV_COLUMNS) for row in rows), rows
