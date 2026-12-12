"""Integration tests: audio, clips and pictures, read from the read-only workspaces."""

import asyncio
from pathlib import Path

import httpx
import pytest
from silvasonic.api.app import create_app
from silvasonic.api.settings import ApiSettings
from silvasonic.core.database.models import Recording
from silvasonic.core.database.session import create_station_engine
from sqlalchemy.pool import QueuePool
from starlette.types import Message, Scope

from ._factories import (
    T0,
    StaticStatus,
    Station,
    detection,
    microphone,
    recording,
    species,
    write_wav,
)

PROBLEM = "application/problem+json"


async def stored_recording(station: Station, workspace: Path, **values: object) -> Recording:
    """A recording whose two files are in the Recorder workspace."""
    mic = microphone()
    rec = recording(mic, T0, **values)
    await station.add(mic)
    await station.add(rec)
    write_wav(workspace / "recorder" / rec.raw_path, rate=384_000)
    if rec.processed_path:
        write_wav(workspace / "recorder" / rec.processed_path)
    return rec


@pytest.mark.integration
class TestRecordingAudio:
    """``GET /recordings/{id}/audio``: whole, ranged, cached, gone."""

    async def test_whole_file_of_each_stream(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """``processed`` by default, ``raw`` on request; immutable and rangeable."""
        rec = await stored_recording(station, workspace)
        processed = (workspace / "recorder" / str(rec.processed_path)).read_bytes()
        raw = (workspace / "recorder" / rec.raw_path).read_bytes()

        response = await client.get(f"/api/v1/recordings/{rec.id}/audio")
        assert response.status_code == 200
        assert response.content == processed
        assert response.headers["content-type"] == "audio/wav"
        assert response.headers["content-length"] == str(len(processed))
        assert response.headers["accept-ranges"] == "bytes"
        assert "immutable" in response.headers["cache-control"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-disposition"] == f'inline; filename="{rec.id}.wav"'

        response = await client.get(f"/api/v1/recordings/{rec.id}/audio", params={"stream": "raw"})
        assert response.content == raw

    async def test_flac_recording_and_clip_served_as_audio_flac(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """FLAC recordings and clips are served with ``audio/flac``, ranges, and .flac filename."""
        import numpy as np
        import soundfile as sf

        mic = microphone()
        rec = recording(
            mic,
            T0,
            raw_path="mic/data/raw/seg.flac",
            processed_path="mic/data/processed/seg.flac",
        )
        bird = species("Turdus merula", {"en": "Common Blackbird"})
        await station.add(mic)
        await station.add(rec)
        await station.add(bird)
        det = detection(rec, bird, 1.0, clip_path="clips/c.flac")
        await station.detect(det)

        for rel, rate in ((rec.raw_path, 384_000), (str(rec.processed_path), 48_000)):
            dest = workspace / "recorder" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(dest), np.zeros(rate // 10, dtype=np.int16), rate, format="FLAC")
        clip_dest = workspace / "birdnet" / "clips" / "c.flac"
        clip_dest.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(clip_dest), np.zeros(4_800, dtype=np.int16), 48_000, format="FLAC")

        audio_resp = await client.get(f"/api/v1/recordings/{rec.id}/audio")
        assert audio_resp.status_code == 200
        assert audio_resp.headers["content-type"] == "audio/flac"
        assert audio_resp.headers["content-disposition"] == 'inline; filename="seg.flac"'
        assert audio_resp.content.startswith(b"fLaC")

        ranged = await client.get(
            f"/api/v1/recordings/{rec.id}/audio", headers={"Range": "bytes=0-3"}
        )
        assert ranged.status_code == 206
        assert ranged.content == b"fLaC"

        spec_resp = await client.get(
            f"/api/v1/recordings/{rec.id}/spectrogram", params={"width": 100, "height": 50}
        )
        assert spec_resp.status_code == 200
        assert spec_resp.headers["content-type"] == "image/png"
        assert spec_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

        clip_resp = await client.get(f"/api/v1/detections/{det.id}/clip")
        assert clip_resp.status_code == 200
        assert clip_resp.headers["content-type"] == "audio/flac"
        assert (
            clip_resp.headers["content-disposition"] == 'inline; filename="seg_clip_1000-4000.flac"'
        )

    async def test_ranges(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """One range is a 206; a suffix range counts from the end; past the end is 416."""
        rec = await stored_recording(station, workspace)
        data = (workspace / "recorder" / str(rec.processed_path)).read_bytes()
        url = f"/api/v1/recordings/{rec.id}/audio"

        response = await client.get(url, headers={"Range": "bytes=0-99"})
        assert response.status_code == 206
        assert response.content == data[:100]
        assert response.headers["content-range"] == f"bytes 0-99/{len(data)}"

        response = await client.get(url, headers={"Range": "bytes=100-"})
        assert (response.status_code, response.content) == (206, data[100:])

        response = await client.get(url, headers={"Range": "bytes=-10"})
        assert (response.status_code, response.content) == (206, data[-10:])

        response = await client.get(url, headers={"Range": f"bytes=0-{len(data) * 2}"})
        assert (response.status_code, response.content) == (206, data)

        response = await client.get(url, headers={"Range": f"bytes={len(data)}-"})
        assert response.status_code == 416
        assert response.headers["content-type"] == PROBLEM
        assert response.json()["code"] == "range_not_satisfiable"
        assert response.headers["content-range"] == f"bytes */{len(data)}"

    async def test_ignored_ranges(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """Malformed, multiple or outdated (If-Range) ranges get the whole file."""
        rec = await stored_recording(station, workspace)
        url = f"/api/v1/recordings/{rec.id}/audio"
        size = (workspace / "recorder" / str(rec.processed_path)).stat().st_size
        for headers in (
            {"Range": "items=0-1"},
            {"Range": "bytes=0-1,5-9"},
            {"Range": "bytes=9-1"},
            {"Range": "bytes=-0"},
            {"Range": "bytes=0-9", "If-Range": '"another-version"'},
        ):
            response = await client.get(url, headers=headers)
            assert response.status_code == 200, headers
            assert len(response.content) == size

    async def test_not_modified_and_head(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """A client with the current version gets a 304; HEAD sends no body."""
        rec = await stored_recording(station, workspace)
        url = f"/api/v1/recordings/{rec.id}/audio"
        etag = (await client.get(url)).headers["etag"]

        response = await client.get(url, headers={"If-None-Match": etag})
        assert (response.status_code, response.content) == (304, b"")
        response = await client.get(url, headers={"Range": "bytes=0-9", "If-Range": etag})
        assert response.status_code == 206

        response = await client.head(url)
        assert response.status_code == 200
        assert response.content == b""
        assert int(response.headers["content-length"]) > 0

    async def test_missing_audio(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """Deleted or vanished audio is 410; a stream the recording lacks, or none at all, 404."""
        deleted = await stored_recording(station, workspace, deleted_at=T0)
        response = await client.get(f"/api/v1/recordings/{deleted.id}/audio")
        assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

        raw_only = await stored_recording(station, workspace, processed_path=None)
        response = await client.get(f"/api/v1/recordings/{raw_only.id}/audio")
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

        vanished = await stored_recording(station, workspace)
        (workspace / "recorder" / vanished.raw_path).unlink()
        response = await client.get(f"/api/v1/recordings/{vanished.id}/audio?stream=raw")
        assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

        for stream in ("raw", "processed"):
            empty = await stored_recording(station, workspace)
            path = empty.raw_path if stream == "raw" else empty.processed_path
            assert path is not None
            (workspace / "recorder" / path).write_bytes(b"")
            response = await client.get(f"/api/v1/recordings/{empty.id}/audio?stream={stream}")
            assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

        unknown = "0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e5f"
        response = await client.get(f"/api/v1/recordings/{unknown}/audio")
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

        response = await client.get(f"/api/v1/recordings/{unknown}/audio?stream=wav")
        assert response.status_code == 422

    async def test_paths_stay_inside_the_workspace(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """A stored path that climbs out of the workspace is never followed."""
        secret = workspace / "secret.wav"
        write_wav(secret)
        mic = microphone()
        rec = recording(mic, T0, raw_path="../secret.wav", processed_path="/etc/hostname")
        await station.add(mic)
        await station.add(rec)
        for stream in ("raw", "processed"):
            response = await client.get(f"/api/v1/recordings/{rec.id}/audio?stream={stream}")
            assert response.status_code == 410, stream

    async def test_stored_basename_in_content_disposition(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """Both raw and processed streams carry only the stored file's basename."""
        mic = microphone()
        raw_name = "2026-12-05T17-38-44Z_10s_run1_0001.flac"
        processed_name = "2026-12-05T17-38-44Z_10s_run1_0001_proc.flac"
        rec = recording(
            mic,
            T0,
            raw_path=f"mic-north/data/raw/{raw_name}",
            processed_path=f"mic-north/data/processed/{processed_name}",
        )
        await station.add(mic)
        await station.add(rec)
        write_wav(workspace / "recorder" / rec.raw_path, rate=384_000)
        write_wav(workspace / "recorder" / str(rec.processed_path))

        for stream, expected_name in (("raw", raw_name), ("processed", processed_name)):
            for method in ("GET", "HEAD"):
                response = await client.request(
                    method, f"/api/v1/recordings/{rec.id}/audio", params={"stream": stream}
                )
                assert response.status_code == 200
                assert (
                    response.headers["content-disposition"] == f'inline; filename="{expected_name}"'
                )
                for header_name, header_value in response.headers.items():
                    assert "mic-north" not in header_name
                    assert "mic-north" not in header_value
                    assert f"data/{stream}" not in header_value

    @pytest.mark.parametrize(
        ("case", "bad_name"),
        [
            ("quote", 'bad"name.wav'),
            ("slash", r"bad\name.wav"),
            ("newline", "bad\nname.wav"),
            ("non_ascii", "vögel.wav"),
            ("unsafe_ext_quote", 'seg.w"av'),
        ],
    )
    async def test_unsafe_stored_name_falls_back_to_id(
        self,
        client: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        case: str,
        bad_name: str,
    ) -> None:
        """Stored names failing the strict ASCII basename pattern fall back to the ID name."""
        mic = microphone()
        rec = recording(mic, T0, raw_path=f"mic-north/data/raw/{bad_name}", processed_path=None)
        await station.add(mic)
        await station.add(rec)
        write_wav(workspace / "recorder" / rec.raw_path, rate=384_000)

        response = await client.get(f"/api/v1/recordings/{rec.id}/audio", params={"stream": "raw"})
        assert response.status_code == 200, case
        assert response.headers["content-disposition"] == f'inline; filename="{rec.id}_raw.wav"'
        for header_name, header_value in response.headers.items():
            assert bad_name not in header_name, (case, header_name)
            assert bad_name not in header_value, (case, header_name, header_value)


@pytest.mark.integration
async def test_stream_holds_no_database_connection(
    station: Station, status: StaticStatus, workspace: Path, tmp_path: Path
) -> None:
    """A file still being sent (a paused player) holds no snapshot and no pooled connection."""
    rec = await stored_recording(station, workspace)
    write_wav(workspace / "recorder" / str(rec.processed_path), seconds=2.0)  # several chunks
    reader = create_station_engine(tmp_path / "silvasonic.db", read_only=True)
    settings = ApiSettings(
        API_STORAGE_PATH=tmp_path,
        API_RECORDINGS_PATH=workspace / "recorder",
        API_ANALYZER_WORKSPACES_PATH=workspace,
    )
    app = create_app(settings, engine=reader, status_source=status)
    pool = reader.sync_engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []
    requested = False

    async def receive() -> Message:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()  # the client stays connected
        raise AssertionError("unreachable")

    async def send(message: Message) -> None:
        if message["type"] == "http.response.body" and message.get("more_body"):
            # The client has the first chunk and the rest is still to come.
            held.append(pool.checkedout())

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/api/v1/recordings/{rec.id}/audio",
        "raw_path": f"/api/v1/recordings/{rec.id}/audio".encode(),
        "query_string": b"",
        "headers": [(b"host", b"station")],
        "client": ("127.0.0.1", 1),
        "server": ("station", 80),
        "root_path": "",
    }
    try:
        await app(scope, receive, send)
    finally:
        await reader.dispose()
    assert held, "the file was sent in one chunk; the test needs several"
    assert set(held) == {0}


@pytest.mark.integration
class TestDetectionClip:
    """``GET /detections/{id}/clip`` from the analyzer's workspace."""

    async def test_clip(self, client: httpx.AsyncClient, station: Station, workspace: Path) -> None:
        """A stored clip is served; none or a vanished one are 404 and 410."""
        rec = await stored_recording(station, workspace)
        bird = species("Turdus merula", {"en": "Common Blackbird"})
        await station.add(bird)
        with_clip = detection(rec, bird, 1.0, clip_path="clips/a.wav")
        without = detection(rec, bird, 4.0)
        vanished = detection(rec, bird, 7.0, clip_path="clips/gone.wav")
        await station.detect(with_clip, without, vanished)
        clip = write_wav(workspace / "birdnet" / "clips" / "a.wav", seconds=0.5)

        response = await client.get(f"/api/v1/detections/{with_clip.id}/clip")
        assert response.status_code == 200
        assert response.content == clip
        assert response.headers["content-type"] == "audio/wav"

        response = await client.get(
            f"/api/v1/detections/{with_clip.id}/clip", headers={"Range": "bytes=0-43"}
        )
        assert (response.status_code, len(response.content)) == (206, 44)

        response = await client.get(f"/api/v1/detections/{without.id}/clip")
        assert (response.status_code, response.json()["code"]) == (404, "not_found")
        response = await client.get(f"/api/v1/detections/{vanished.id}/clip")
        assert (response.status_code, response.json()["code"]) == (410, "media_unavailable")

    async def test_odd_analyzer_name(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """An analyzer name that is no plain directory name is not followed."""
        rec = await stored_recording(station, workspace)
        odd = species("Odd odd", {"en": "Odd"}, analyzer="../recorder")
        await station.add(odd)
        found = detection(rec, odd, clip_path=str(rec.raw_path))
        await station.detect(found)
        response = await client.get(f"/api/v1/detections/{found.id}/clip")
        assert response.status_code == 410

    async def test_clip_stored_name_in_content_disposition(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """A clip carries ``<recording stem>_clip_<start ms>-<end ms><ext>``, never a directory."""
        mic = microphone()
        stem = "2026-12-05T17-38-44Z_10s_run1_0001"
        rec = recording(
            mic,
            T0,
            raw_path=f"mic-north/data/raw/{stem}.flac",
            processed_path=f"mic-north/data/processed/{stem}.flac",
        )
        bird = species("Turdus merula", {"en": "Common Blackbird"})
        await station.add(mic, bird)
        await station.add(rec)
        found = detection(rec, bird, 1.5, clip_path="clips/opaque-id.wav")
        await station.detect(found)
        write_wav(workspace / "birdnet" / "clips" / "opaque-id.wav", seconds=0.5)

        for method in ("GET", "HEAD"):
            response = await client.request(method, f"/api/v1/detections/{found.id}/clip")
            assert response.status_code == 200
            assert (
                response.headers["content-disposition"]
                == f'inline; filename="{stem}_clip_1500-4500.wav"'
            )
            for header_name, header_value in response.headers.items():
                assert "mic-north" not in header_name
                assert "mic-north" not in header_value
                assert "clips/" not in header_value

    @pytest.mark.parametrize(
        ("case", "bad_raw_path", "raw_fragment"),
        [
            ("quote", 'mic-north/data/raw/bad"name.flac', 'bad"name'),
            ("backslash", r"mic-north/data/raw/bad\name.flac", r"bad\name"),
            ("trailing_slash", "mic-north/data/raw/bad/", "bad/"),
            ("newline", "mic-north/data/raw/bad\nname.flac", "bad\nname"),
            ("non_ascii", "mic-north/data/raw/vögel.flac", "vögel"),
        ],
    )
    async def test_unsafe_recording_name_falls_back_to_detection_id(
        self,
        client: httpx.AsyncClient,
        station: Station,
        workspace: Path,
        case: str,
        bad_raw_path: str,
        raw_fragment: str,
    ) -> None:
        """An unsafe recording basename falls back to ``{detection_id}{ext}`` with no leak."""
        mic = microphone()
        rec = recording(mic, T0, raw_path=bad_raw_path, processed_path=None)
        bird = species("Turdus merula", {"en": "Common Blackbird"})
        await station.add(mic, bird)
        await station.add(rec)
        found = detection(rec, bird, 1.0, clip_path="clips/c.wav")
        await station.detect(found)
        write_wav(workspace / "birdnet" / "clips" / "c.wav", seconds=0.5)

        response = await client.get(f"/api/v1/detections/{found.id}/clip")
        assert response.status_code == 200, case
        assert response.headers["content-disposition"] == f'inline; filename="{found.id}.wav"'
        for header_name, header_value in response.headers.items():
            assert raw_fragment not in header_name, (case, header_name)
            assert raw_fragment not in header_value, (case, header_name, header_value)
            assert bad_raw_path not in header_value, (case, header_name, header_value)


@pytest.mark.integration
class TestSpeciesImage:
    """``GET /species/{id}/image``: the picture stored by the analyzer."""

    async def test_picture(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """The stored picture with its type; it may change, so it is revalidated."""
        picture = workspace / "birdnet" / "wiki" / "img" / "turdus-merula.jpg"
        picture.parent.mkdir(parents=True)
        picture.write_bytes(b"\xff\xd8\xff\xe0JFIF")
        await station.add(
            species(
                "Turdus merula", {"en": "Common Blackbird"}, image_path="wiki/img/turdus-merula.jpg"
            )
        )
        response = await client.get("/api/v1/species/turdus-merula/image")
        assert response.status_code == 200
        assert response.content == picture.read_bytes()
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "private, max-age=86400"

    async def test_bat_picture_from_the_bat_workspace(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """A bat's picture is where the bat worker stores it, with the attribution of a bird's."""
        picture = workspace / "bats" / "wiki" / "img" / "pipistrellus-pipistrellus.jpg"
        picture.parent.mkdir(parents=True)
        picture.write_bytes(b"\xff\xd8\xff\xe0JFIF")
        await station.add(
            species(
                "Pipistrellus pipistrellus",
                {"en": "Common pipistrelle", "de": "Zwergfledermaus"},
                analyzer="bats",
                category="bat",
                image_path="wiki/img/pipistrellus-pipistrellus.jpg",
                image_source="https://commons.wikimedia.org/wiki/File:Pipistrelle.jpg",
                image_author="Mnolf",
                image_license="CC BY-SA 3.0",
            )
        )
        response = await client.get("/api/v1/species/pipistrellus-pipistrellus/image")
        assert response.status_code == 200
        assert response.content == picture.read_bytes()

        portrait = (await client.get("/api/v1/species/pipistrellus-pipistrellus")).json()
        assert portrait["image_url"] == "/api/v1/species/pipistrellus-pipistrellus/image"
        assert portrait["image_attribution"] == (
            "Mnolf, CC BY-SA 3.0, https://commons.wikimedia.org/wiki/File:Pipistrelle.jpg"
        )

    async def test_no_picture(
        self, client: httpx.AsyncClient, station: Station, workspace: Path
    ) -> None:
        """No picture, an odd type, a vanished file or an unknown species: 404."""
        (workspace / "birdnet" / "wiki").mkdir()
        (workspace / "birdnet" / "wiki" / "x.svg").write_text("<svg/>")
        await station.add(
            species("Erithacus rubecula", {"en": "European Robin"}),
            species("Parus major", {"en": "Great Tit"}, image_path="wiki/x.svg"),
            species("Sitta europaea", {"en": "Nuthatch"}, image_path="wiki/gone.png"),
        )
        for species_id in ("erithacus-rubecula", "parus-major", "sitta-europaea", "no-bird"):
            response = await client.get(f"/api/v1/species/{species_id}/image")
            assert (response.status_code, response.json()["code"]) == (404, "not_found"), species_id
        response = await client.get("/api/v1/species/Not A Slug/image")
        assert response.status_code == 422
