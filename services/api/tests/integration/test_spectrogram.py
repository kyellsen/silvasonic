"""Integration tests: GET /recordings/{id}/spectrogram."""

from pathlib import Path

import httpx
import pytest
from silvasonic.core.database.models import Recording

from ._factories import T0, Station, microphone, recording, write_wav

PROBLEM = "application/problem+json"


async def stored(station: Station, workspace: Path, **values: object) -> Recording:
    """A recording at 384 kHz whose files are in the Recorder workspace."""
    mic = microphone()
    rec = recording(mic, T0, sample_rate_hz=384_000, **values)
    await station.add(mic)
    await station.add(rec)
    write_wav(workspace / "recorder" / rec.raw_path, seconds=0.2, rate=384_000)
    if rec.processed_path:
        write_wav(workspace / "recorder" / rec.processed_path, seconds=0.2)
    return rec


def size_of(png: bytes) -> tuple[int, int]:
    """``(width, height)`` from a PNG's header."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


@pytest.mark.integration
class TestSpectrogram:
    """A greyscale PNG of a recording, cached by the client."""

    async def test_image_and_caching(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """The raw stream by default, at the asked size; a known version is a 304."""
        rec = await stored(station, workspace)
        url = f"/api/v1/recordings/{rec.id}/spectrogram"

        response = await client.get(url)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/png"
        assert size_of(response.content) == (1200, 400)
        assert "immutable" in response.headers["cache-control"]
        etag = response.headers["etag"]
        assert etag.startswith('"')

        response = await client.get(url, headers={"If-None-Match": etag})
        assert (response.status_code, response.content) == (304, b"")

        params = {"stream": "processed", "width": 300, "height": 60}
        response = await client.get(url, params=params)
        assert size_of(response.content) == (300, 60)
        assert response.headers["etag"] != etag

        params = {"min_frequency_hz": 9_000, "max_frequency_hz": 150_000, "height": 50}
        response = await client.get(url, params=params)
        assert (response.status_code, size_of(response.content)) == (200, (1200, 50))

    async def test_refusals(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """Sizes beyond the contract and an empty band are 422."""
        rec = await stored(station, workspace)
        url = f"/api/v1/recordings/{rec.id}/spectrogram"
        cases = [
            ({"width": 99}, "width"),
            ({"width": 4001}, "width"),
            ({"height": 2001}, "height"),
            ({"min_frequency_hz": 20_000, "max_frequency_hz": 10_000}, "min_frequency_hz"),
            ({"min_frequency_hz": 192_000}, "min_frequency_hz"),  # the raw Nyquist
            ({"stream": "processed", "min_frequency_hz": 24_000}, "min_frequency_hz"),
            ({"max_frequency_hz": 0}, "max_frequency_hz"),
        ]
        for params, pointer in cases:
            response = await client.get(url, params=params)
            assert response.status_code == 422, params
            assert response.headers["content-type"] == PROBLEM
            assert response.json()["errors"][0]["pointer"] == pointer, params

    async def test_missing_audio(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """Deleted, vanished or empty audio is 410; no such recording or stream 404."""
        deleted = await stored(station, workspace, deleted_at=T0)
        response = await client.get(f"/api/v1/recordings/{deleted.id}/spectrogram")
        assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

        vanished = await stored(station, workspace)
        (workspace / "recorder" / vanished.raw_path).unlink()
        response = await client.get(f"/api/v1/recordings/{vanished.id}/spectrogram")
        assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

        for stream in ("raw", "processed"):
            empty = await stored(station, workspace)
            path = empty.raw_path if stream == "raw" else empty.processed_path
            assert path is not None
            (workspace / "recorder" / path).write_bytes(b"")
            response = await client.get(
                f"/api/v1/recordings/{empty.id}/spectrogram", params={"stream": stream}
            )
            assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

        raw_only = await stored(station, workspace, processed_path=None)
        response = await client.get(
            f"/api/v1/recordings/{raw_only.id}/spectrogram", params={"stream": "processed"}
        )
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

        unknown = "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"
        response = await client.get(f"/api/v1/recordings/{unknown}/spectrogram")
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

    async def test_undecodable_audio(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """A file that is no PCM WAV is a problem document, not a crash."""
        rec = await stored(station, workspace)
        (workspace / "recorder" / rec.raw_path).write_bytes(b"not a wav file")
        response = await client.get(f"/api/v1/recordings/{rec.id}/spectrogram")
        assert (response.status_code, response.json()["code"]) == (500, "audio_unreadable")
