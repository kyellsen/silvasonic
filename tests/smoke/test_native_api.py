"""Native smoke tests — Station API on native Controller, Processor, SQLite, and fake journalctl.

Replaces the containerised ``tests/smoke/test_api.py`` using
:class:`~silvasonic.test_utils.process_harness.NativeStationHarness` with zero
Podman and zero Redis.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
import wave
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import numpy as np
import pytest
import soundfile as sf
from silvasonic.api.export import CSV_COLUMNS
from silvasonic.core.database.models import Microphone, Recording
from silvasonic.core.ids import uuid7
from silvasonic.test_utils.process_harness import (
    NativeStationHarness,
    require_caddy_binary,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def _stored_recording(
    harness: NativeStationHarness,
    *,
    hardware_id: str,
    serial_number: str,
    suffix: str = ".wav",
) -> Recording:
    """Insert a switched-off microphone and one raw audio file into the harness workspace."""
    mic = Microphone(
        id=uuid7(),
        hardware_id=hardware_id,
        name="Smoke",
        serial_number=serial_number,
        model="UltraMic 384K EVO",
        connection_state="disconnected",
        enrollment_state="enrolled",
        enabled=False,
        first_seen_at=datetime.now(UTC),
        last_seen_at=datetime.now(UTC),
        hardware={},
    )
    rid = uuid7()
    raw_path = f"{mic.hardware_id}/data/raw/{rid}{suffix}"
    file_path = harness.data_root / "recorder" / raw_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    if suffix == ".flac":
        sf.write(
            file_path,
            np.full(384_000, 0x1000, dtype=np.int16),
            384_000,
            format="FLAC",
            subtype="PCM_16",
        )
    else:
        with wave.open(str(file_path), "wb") as out:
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
        raw_size_bytes=file_path.stat().st_size,
        analysis_state={},
        clock_synced=True,
    )
    engine = create_engine(f"sqlite:///{harness.database_path}")
    with Session(engine, expire_on_commit=False) as session:
        session.add(mic)
        session.flush()
        session.add(rec)
        session.commit()
    engine.dispose()
    return rec


@pytest.fixture(scope="module")
def native_api_stack(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[NativeStationHarness]:
    """Start native Controller + Processor + Station API once for this smoke module."""
    failed_before = request.session.testsfailed
    root = tmp_path_factory.mktemp("native-api-smoke") / "station"
    harness = NativeStationHarness(root, basetemp=tmp_path_factory.getbasetemp())
    try:
        harness.migrate_database()
        harness.start_service("controller")
        harness.start_service("processor")
        harness.start_service("api")
        yield harness
    finally:
        failed = request.session.testsfailed > failed_before
        harness.close(keep_logs=failed, print_logs=failed)


@pytest.mark.smoke
class TestNativeApi:
    """Station API served natively against real Controller, Processor, SQLite, and journald."""

    def test_health_and_info(self, native_api_stack: NativeStationHarness) -> None:
        with native_api_stack.http_client(timeout=5.0) as http:
            health = http.get("/api/v1/health")
            assert health.status_code == 200, health.text
            assert health.json()["status"] == "ok"

            info = http.get("/api/v1/info")
            assert info.status_code == 200, info.text
            body = info.json()
            assert body["writes_enabled"] is False
            assert {"birdnet", "bats"} <= set(body["capabilities"])

    def test_station_status_from_real_status_files(
        self, native_api_stack: NativeStationHarness
    ) -> None:
        """API reads real status files written by Controller and Processor."""
        deadline = time.monotonic() + 20.0
        components: dict[str, str] = {}
        body: dict[str, Any] = {}
        with native_api_stack.http_client(timeout=10.0) as http:
            while time.monotonic() < deadline:
                response = http.get("/api/v1/station/status")
                assert response.status_code == 200, response.text
                body = response.json()
                components = {item["id"]: item["state"] for item in body["components"]}
                if (
                    components.get("controller") == "running"
                    and components.get("retention") == "running"
                    and components.get("indexing") in {"idle", "running"}
                ):
                    break
                time.sleep(0.25)

        assert components.get("controller") == "running", components
        assert components.get("retention") == "running", components
        assert components.get("indexing") in {"idle", "running"}, components
        assert body["resources"]["cpu_count"] >= 1
        assert body["resources"]["memory_total_bytes"] > 0

    def test_logs_and_log_stream_via_fake_journalctl(
        self, native_api_stack: NativeStationHarness
    ) -> None:
        """``GET /api/v1/logs`` and ``/logs/stream`` receive real service logs via journald."""
        deadline = time.monotonic() + 20.0
        items: list[dict[str, Any]] = []
        with native_api_stack.http_client(timeout=5.0) as http:
            while time.monotonic() < deadline:
                response = http.get("/api/v1/logs", params={"limit": 100})
                if response.status_code == 200:
                    items = response.json()["items"]
                    components = {item["component_id"] for item in items}
                    if "controller" in components and "processor" in components:
                        break
                time.sleep(0.2)

        components = {item["component_id"] for item in items}
        assert "controller" in components, f"controller missing from /logs: {components}"
        assert "processor" in components, f"processor missing from /logs: {components}"

        with httpx.stream(
            "GET",
            f"{native_api_stack.api_url}/api/v1/logs/stream",
            timeout=httpx.Timeout(10.0, read=5.0),
            trust_env=False,
        ) as stream:
            assert stream.status_code == 200, stream.read()
            assert stream.headers["content-type"].startswith("text/event-stream")
            first = next(stream.iter_raw())
        assert first.startswith(b": stream open"), first

    def test_microphones_and_recordings_list(self, native_api_stack: NativeStationHarness) -> None:
        """``/api/v1/microphones`` and ``/api/v1/recordings`` serve seeded and stored rows."""
        rec = _stored_recording(
            native_api_stack,
            hardware_id="smoke-native-list-0001",
            serial_number="SNLIST0001",
            suffix=".wav",
        )

        with native_api_stack.http_client(timeout=10.0) as http:
            mics = http.get("/api/v1/microphones")
            assert mics.status_code == 200, mics.text
            mic_ids = {item["hardware_id"] for item in mics.json()["items"]}
            assert "smoke-native-list-0001" in mic_ids

            recs = http.get("/api/v1/recordings")
            assert recs.status_code == 200, recs.text
            rec_ids = {item["id"] for item in recs.json()["items"]}
            assert str(rec.id) in rec_ids

    def test_planned_operation_is_module_unavailable(
        self, native_api_stack: NativeStationHarness
    ) -> None:
        """API loads the OpenAPI contract: planned endpoints answer ``module_unavailable``."""
        with native_api_stack.http_client(timeout=10.0) as http:
            planned = http.get("/api/v1/station/metrics")
            assert (planned.status_code, planned.json()["code"]) == (404, "module_unavailable")

            unknown = http.get("/api/v1/no-such-thing")
            assert (unknown.status_code, unknown.json()["code"]) == (404, "not_found")

    def test_wav_audio_and_spectrogram(self, native_api_stack: NativeStationHarness) -> None:
        """WAV audio and PNG spectrogram render cleanly from the temp workspace."""
        rec = _stored_recording(
            native_api_stack,
            hardware_id="smoke-native-wav-0001",
            serial_number="SNWAV0001",
            suffix=".wav",
        )
        stored = (native_api_stack.data_root / "recorder" / rec.raw_path).read_bytes()

        with native_api_stack.http_client(timeout=30.0) as http:
            audio = http.get(f"/api/v1/recordings/{rec.id}/audio?stream=raw")
            assert audio.status_code == 200, audio.text
            assert audio.content == stored

            spec = http.get(f"/api/v1/recordings/{rec.id}/spectrogram?width=300&height=100")
            assert spec.status_code == 200, spec.text
            assert spec.headers["content-type"] == "image/png"
            png = spec.content
            assert (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) == (
                300,
                100,
            )

    def test_flac_audio_and_spectrogram(self, native_api_stack: NativeStationHarness) -> None:
        """FLAC audio and PNG spectrogram render cleanly via ``libsndfile``."""
        rec = _stored_recording(
            native_api_stack,
            hardware_id="smoke-native-flac-0001",
            serial_number="SNFLAC0001",
            suffix=".flac",
        )
        stored = (native_api_stack.data_root / "recorder" / rec.raw_path).read_bytes()

        with native_api_stack.http_client(timeout=30.0) as http:
            audio = http.get(f"/api/v1/recordings/{rec.id}/audio?stream=raw")
            assert audio.status_code == 200, audio.text
            assert audio.headers["content-type"] == "audio/flac"
            assert audio.content == stored

            spec = http.get(f"/api/v1/recordings/{rec.id}/spectrogram?width=300&height=100")
            assert spec.status_code == 200, spec.text
            assert spec.headers["content-type"] == "image/png"
            png = spec.content
            assert (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) == (
                300,
                100,
            )

    def test_detections_csv_export(self, native_api_stack: NativeStationHarness) -> None:
        """CSV export streams the contract header row and valid RFC 4180 records."""
        with native_api_stack.http_client(timeout=30.0) as http:
            response = http.get("/api/v1/detections/export?format=csv")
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

    def test_services_emit_pure_json_stdout(self, native_api_stack: NativeStationHarness) -> None:
        """Controller, Processor, and API emit strictly structured JSON lines on stdout."""
        for service in ("controller", "processor", "api"):
            proc = native_api_stack.processes[service]
            lines = [line for line in proc.stdout_text().splitlines() if line.strip()]
            assert lines, f"{service} emitted zero stdout lines"
            for idx, line in enumerate(lines, start=1):
                parsed = json.loads(line)
                assert isinstance(parsed, dict), f"{service} line #{idx} is not a JSON object"

    def test_log_stream_and_export_through_native_caddy(
        self, native_api_stack: NativeStationHarness
    ) -> None:
        """Through native Caddy and its per-run login, SSE streams unbuffered and CSV downloads."""
        require_caddy_binary()
        if "caddy" not in native_api_stack.processes:
            native_api_stack.start_caddy()

        stream_url = f"{native_api_stack.caddy_url}/api/v1/logs/stream"
        assert httpx.get(stream_url, timeout=10.0, trust_env=False).status_code == 401

        with httpx.stream(
            "GET",
            stream_url,
            auth=native_api_stack.gateway_auth,
            timeout=httpx.Timeout(10.0, read=5.0),
            trust_env=False,
        ) as response:
            assert response.status_code == 200, response.read()
            assert response.headers["content-type"].startswith("text/event-stream")
            first = next(response.iter_raw())
        assert first.startswith(b": stream open"), first

        export_url = f"{native_api_stack.caddy_url}/api/v1/detections/export?format=csv"
        assert httpx.get(export_url, timeout=10.0, trust_env=False).status_code == 401
        export_resp = httpx.get(
            export_url,
            auth=native_api_stack.gateway_auth,
            timeout=30.0,
            trust_env=False,
        )
        assert export_resp.status_code == 200, export_resp.text
        assert export_resp.headers["content-type"].startswith("text/csv")
        assert re.fullmatch(
            r'attachment; filename="silvasonic-detections-\d{8}T\d{6}Z\.csv"',
            export_resp.headers["content-disposition"],
        ), export_resp.headers["content-disposition"]

        body = export_resp.content
        assert body.startswith(",".join(CSV_COLUMNS).encode() + b"\r\n"), body[:200]
        assert body.endswith(b"\r\n")
        rows = list(csv.reader(io.StringIO(body.decode(), newline="")))
        assert all(len(row) == len(CSV_COLUMNS) for row in rows), rows
