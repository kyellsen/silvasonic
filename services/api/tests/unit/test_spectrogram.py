"""Unit tests: the spectrogram's mapping, its PNG and its one-at-a-time renderer."""

import threading
import wave
import zlib
from pathlib import Path

import anyio
import numpy as np
import pytest
from silvasonic.api import spectrogram
from silvasonic.api.spectrogram import SpectrogramRenderer, encode_png, etag, fft_size, render
from silvasonic.apikit.problems import ApiError


def write(path: Path, signal: np.ndarray, rate: int, width: int = 2) -> Path:
    """``signal`` (±1) as a mono PCM WAV of ``width`` bytes per sample."""
    scale = float(1 << (8 * width - 1)) - 1
    values = np.rint(np.clip(signal, -1, 1) * scale).astype(np.int64)
    if width == 1:
        data = (values + 128).astype(np.uint8).tobytes()
    elif width == 3:
        data = values.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
    else:
        data = values.astype(f"<i{width}").tobytes()
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(data)
    return path


def tone(rate: int, seconds: float, hz: float, dbfs: float) -> np.ndarray:
    """A sine of ``hz`` at ``dbfs`` (peak)."""
    t = np.arange(int(rate * seconds)) / rate
    return 10 ** (dbfs / 20) * np.sin(2 * np.pi * hz * t)


def decode_png(data: bytes) -> np.ndarray:
    """The pixels of an unfiltered 8-bit greyscale PNG, checking every chunk."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    position, chunks = 8, {}
    while position < len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        kind = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        crc = int.from_bytes(data[position + 8 + length : position + 12 + length], "big")
        assert zlib.crc32(kind + body) == crc
        chunks[kind] = body
        position += 12 + length
    width = int.from_bytes(chunks[b"IHDR"][:4], "big")
    height = int.from_bytes(chunks[b"IHDR"][4:8], "big")
    assert chunks[b"IHDR"][8:10] == b"\x08\x00"  # 8 bit, greyscale, no palette
    assert b"PLTE" not in chunks
    rows = np.frombuffer(zlib.decompress(chunks[b"IDAT"]), dtype=np.uint8).reshape(height, -1)
    assert rows.shape[1] == width + 1
    assert (rows[:, 0] == 0).all()
    return rows[:, 1:]


def row_of(hz: float, top: float, height: int, bottom: float = 0) -> int:
    """The row (0 at the top) that holds ``hz``."""
    return int((top - hz) / (top - bottom) * height)


@pytest.mark.unit
class TestMapping:
    """Time, frequency and level as the contract defines them."""

    def test_level_and_frequency(self, tmp_path: Path) -> None:
        """A -20 dBFS tone is grey 212 in its own row; far from it the image is dark."""
        rate, height = 48_000, 240
        path = write(tmp_path / "a.wav", tone(rate, 1, 6_000, -20), rate)
        image = render(path, 200, height, 0, None)
        assert image.shape == (height, 200)
        row = row_of(6_000, 24_000, height)
        assert abs(int(image[row - 1 : row + 2, 100].max()) - 212) <= 2
        assert image[: row - 10, 100].max() < 100
        assert image[row + 10 :, 100].max() < 100

    @pytest.mark.parametrize("width", [1, 2, 3, 4])
    def test_sample_widths(self, tmp_path: Path, width: int) -> None:
        """8-, 16-, 24- and 32-bit files give the same level."""
        rate = 48_000
        path = write(tmp_path / "a.wav", tone(rate, 0.5, 3_000, -6), rate, width)
        image = render(path, 100, 100, 0, None)
        assert abs(int(image[:, 50].max()) - 242) <= 2  # 255 * 114 / 120

    def test_band_and_nyquist(self, tmp_path: Path) -> None:
        """A band zooms in; rows above the Nyquist frequency stay 0."""
        rate = 48_000
        path = write(tmp_path / "a.wav", tone(rate, 1, 15_000, -20), rate)
        image = render(path, 100, 100, 10_000, 20_000)
        assert image[row_of(15_000, 20_000, 100, 10_000) - 1 :][:3, 50].max() > 200
        image = render(path, 100, 100, 0, 48_000)
        assert image[:49].max() == 0  # 24 to 48 kHz: above Nyquist
        assert image[row_of(15_000, 48_000, 100) - 1 :][:3, 50].max() > 200

    def test_a_short_call_survives(self, tmp_path: Path) -> None:
        """Two milliseconds of a 50 kHz call in ten seconds stay visible in their column."""
        rate, seconds = 384_000, 10
        signal = np.zeros(rate * seconds)
        start = int(7.5 * rate)
        signal[start : start + int(0.002 * rate)] = tone(rate, 0.002, 50_000, -6)
        path = write(tmp_path / "bat.wav", signal, rate)
        image = render(path, 1000, 200, 9_000, 150_000)
        column = int(image.max(axis=0).argmax())
        assert abs(column - 750) <= 1
        assert abs(int(image[:, column].argmax()) - row_of(50_000, 150_000, 200, 9_000)) <= 1
        assert image[:, :740].max() == 0

    def test_more_columns_than_frames(self, tmp_path: Path) -> None:
        """A short file fills every column."""
        path = write(tmp_path / "a.wav", tone(48_000, 0.05, 1_000, -20), 48_000)
        image = render(path, 4000, 50, 0, None)
        assert (image.max(axis=0) > 100).all()

    def test_fft_size(self) -> None:
        """Every row gets a bin; the transform stays within its bounds."""
        assert fft_size(384_000, 400, 0, 192_000) == 1024
        assert fft_size(384_000, 400, 9_000, 150_000) == 2048
        assert fft_size(48_000, 50, 0, 24_000) == 256
        assert fft_size(384_000, 2000, 0, 1_000) == 4096

    def test_etag(self) -> None:
        """Strong, stable, and different for every parameter."""
        first = etag("r", "raw", 1200, 400, (0, None))
        assert first == etag("r", "raw", 1200, 400, (0, None))
        assert first.startswith('"') and not first.startswith("W/")
        assert first != etag("r", "raw", 1200, 401, (0, None))
        assert first != etag("r", "processed", 1200, 400, (0, None))


@pytest.mark.unit
class TestPng:
    """The PNG is a plain greyscale image of the array."""

    def test_round_trip(self) -> None:
        """Decoding gives the pixels back, top row first."""
        image = np.arange(50 * 120, dtype=np.uint32).reshape(50, 120).astype(np.uint8)
        assert (decode_png(encode_png(image)) == image).all()

    def test_rendered(self, tmp_path: Path) -> None:
        """A rendered spectrogram encodes at exactly its size."""
        path = write(tmp_path / "a.wav", tone(48_000, 0.2, 1_000, -20), 48_000)
        assert decode_png(spectrogram.render_png(path, 300, 70, 0, None)).shape == (70, 300)


@pytest.mark.unit
class TestRenderer:
    """One rendering at a time; a short queue; then 503."""

    @pytest.fixture
    def gate(self, monkeypatch: pytest.MonkeyPatch) -> threading.Event:
        """Renderings that block until the test opens the gate."""
        opened = threading.Event()

        def slow(*_: object) -> bytes:
            opened.wait(5)
            return b"png"

        monkeypatch.setattr(spectrogram, "render_png", slow)
        return opened

    async def test_busy_without_a_queue(self, gate: threading.Event) -> None:
        """With nobody allowed to wait, a second request is 503 with Retry-After."""
        renderer = SpectrogramRenderer(max_waiting=0, wait_s=1)
        results: list[bytes] = []

        async def first() -> None:
            results.append(await renderer.png(Path("x"), 1, 1, 0, None))

        async with anyio.create_task_group() as group:
            group.start_soon(first)
            await anyio.sleep(0.05)
            with pytest.raises(ApiError) as caught:
                await renderer.png(Path("x"), 1, 1, 0, None)
            gate.set()
            assert (caught.value.status, caught.value.code) == (503, "busy")
            assert caught.value.headers["Retry-After"] == str(spectrogram.RETRY_AFTER_S)
        assert results == [b"png"]

    async def test_waiting_times_out(self, gate: threading.Event) -> None:
        """A waiting request gives up after the wait."""
        renderer = SpectrogramRenderer(max_waiting=1, wait_s=0.05)
        async with anyio.create_task_group() as group:
            group.start_soon(renderer.png, Path("x"), 1, 1, 0, None)
            await anyio.sleep(0.02)
            with pytest.raises(ApiError):
                await renderer.png(Path("x"), 1, 1, 0, None)
            gate.set()

    async def test_queued_request_runs_after(self, gate: threading.Event) -> None:
        """A request in the queue is served once the first is done."""
        renderer = SpectrogramRenderer(max_waiting=1, wait_s=2)
        results: list[bytes] = []

        async def ask() -> None:
            results.append(await renderer.png(Path("x"), 1, 1, 0, None))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            group.start_soon(ask)
            await anyio.sleep(0.05)
            gate.set()
        assert results == [b"png", b"png"]


@pytest.mark.unit
@pytest.mark.parametrize("rate", [48_000, 384_000])
def test_render_flac_recording(tmp_path: Path, rate: int) -> None:
    """Spectrograms render cleanly from 48 kHz and 384 kHz lossless FLAC files (ADR-0051)."""
    import soundfile as sf

    path = tmp_path / f"tone_{rate}.flac"
    t = np.arange(rate // 5, dtype=np.float32) / rate
    freq = 4_000.0 if rate == 48_000 else 50_000.0
    samples = (np.sin(2.0 * np.pi * freq * t) * 0.5).astype(np.float32)
    sf.write(str(path), samples, rate, format="FLAC", subtype="PCM_16")

    image = spectrogram.render(path, width=100, height=50, min_hz=0, max_hz=None)
    assert image.shape == (50, 100)
    assert image.max() > 150
    png = spectrogram.encode_png(image)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
