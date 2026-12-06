"""Spectrograms of recordings: an 8-bit greyscale intensity map, as PNG.

The browser cannot decode ultrasound, so the station draws what the client
cannot.  The image carries intensity only — no palette, no axes, no text —
and the client colours it from its own design tokens (ADR-0036).  The
contract (``getRecordingSpectrogram``) defines the mapping:

*   **Time:** column ``i`` covers ``[i, i + 1) * duration / width``.
*   **Frequency:** linear, ``max_hz`` at the top edge, ``min_hz`` at the
    bottom; rows above the Nyquist frequency are 0.
*   **Level:** ``g = round(255 * (L + 120) / 120)``, with ``L`` the level in
    dBFS of a Hann-windowed short-time spectrum scaled so a full-scale sine
    reads 0 dBFS.

Every pixel is the *loudest* spectrum value inside its cell (max-pooling),
so a bat call of two milliseconds stays visible in a column of eight.  The
frames overlap by half, so no sample falls between two windows.

**Bounded work.**  The file is read in blocks of short-time frames, so
memory does not grow with the length of the recording; one block is at most
:data:`BLOCK_SAMPLES` samples of frames.  :class:`SpectrogramRenderer` runs one
rendering at a time in a worker thread, lets at most :data:`MAX_WAITING`
requests wait for at most :data:`WAIT_S`, and answers the rest ``503``.
Nothing is written to disk; the client keeps the image (strong ``ETag``,
``immutable``).
"""

from __future__ import annotations

import hashlib
import math
import struct
import wave
import zlib
from pathlib import Path

import anyio
import numpy as np
from anyio import to_thread
from numpy.typing import NDArray
from silvasonic.apikit.problems import ApiError

#: Changes whenever the rendering changes, so cached images are replaced.
RENDER_VERSION = "1"

#: The level that maps to grey value 0; 0 dBFS maps to 255.
LEVEL_FLOOR_DBFS = -120.0

#: Bounds of the short-time transform's length, in samples.
MIN_FFT = 256
MAX_FFT = 4096

#: Samples of windowed frames per block: bounds the memory of one block.
BLOCK_SAMPLES = 1 << 19

#: Requests that may wait for the renderer while it is busy.
MAX_WAITING = 2

#: Seconds a request waits for the renderer before it is answered 503.
WAIT_S = 5.0

#: ``Retry-After`` of a 503, in seconds.
RETRY_AFTER_S = 5

_TINY = np.float32(1e-30)

type Image = NDArray[np.uint8]


def busy() -> ApiError:
    """The renderer is busy (503, ``busy``)."""
    return ApiError(
        503,
        "busy",
        "The station is rendering other spectrograms; try again shortly.",
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )


def fft_size(rate: int, height: int, min_hz: float, max_hz: float) -> int:
    """A transform length that gives every row at least one frequency bin.

    A power of two between :data:`MIN_FFT` and :data:`MAX_FFT`: 1024 for a
    full-band image of 400 rows, shorter windows (sharper in time) where the
    rows allow it.
    """
    wanted = height * rate / max(max_hz - min_hz, 1.0)
    size = 1 << max(math.ceil(math.log2(max(wanted, 1.0))), 0)
    return min(max(size, MIN_FFT), MAX_FFT)


def etag(recording_id: object, stream: str, width: int, height: int, band: object) -> str:
    """A strong ETag: a recording never changes, so its parameters name the image."""
    key = f"{RENDER_VERSION}:{recording_id}:{stream}:{width}:{height}:{band}"
    return f'"spectrogram-{hashlib.sha256(key.encode()).hexdigest()[:24]}"'


def _samples(audio: wave.Wave_read, start: int, count: int) -> NDArray[np.float32]:
    """``count`` samples from ``start`` of the first channel, scaled to ±1; zeros outside."""
    total = audio.getnframes()
    out = np.zeros(count, dtype=np.float32)
    first, last = max(start, 0), min(start + count, total)
    if first >= last:
        return out
    audio.setpos(first)
    raw = audio.readframes(last - first)
    width, channels = audio.getsampwidth(), audio.getnchannels()
    data = np.frombuffer(raw, dtype=np.uint8).reshape(-1, channels, width)[:, 0, :]
    if width == 1:  # unsigned
        values = (data[:, 0].astype(np.float32) - 128) / 128
    elif width == 3:
        joined = (
            data[:, 0].astype(np.int32)
            | (data[:, 1].astype(np.int32) << 8)
            | (data[:, 2].astype(np.int32) << 16)
        )
        values = ((joined << 8) >> 8).astype(np.float32) / float(1 << 23)
    else:
        kind = np.dtype(f"<i{width}")
        values = np.frombuffer(data.tobytes(), dtype=kind).astype(np.float32)
        values /= float(1 << (8 * width - 1))
    out[first - start : last - start] = values
    return out


def grey_values(magnitude: NDArray[np.float32], reference: float) -> Image:
    """Grey values of spectrum magnitudes (overwrites ``magnitude``).

    ``reference`` is the magnitude a full-scale sine reaches (0 dBFS).
    """
    level = np.maximum(magnitude, _TINY, out=magnitude)
    np.log10(level, out=level)
    level *= 20 * 255 / -LEVEL_FLOOR_DBFS
    level += (-LEVEL_FLOOR_DBFS - 20 * math.log10(reference)) * 255 / -LEVEL_FLOOR_DBFS
    np.clip(level, 0, 255, out=level)
    return np.rint(level, out=level).astype(np.uint8)


def render(path: Path, width: int, height: int, min_hz: float, max_hz: float | None) -> Image:
    """The greyscale image (``height`` by ``width``, top row = ``max_hz``) of a WAV file.

    Raises:
        FileNotFoundError: The file is gone or empty: an empty file, as a
            power cut leaves one, is no audio, as for ``GET .../audio``.
        wave.Error: It is no PCM WAV file.
    """
    if path.stat().st_size == 0:
        raise FileNotFoundError(f"empty audio file: {path}")
    with wave.open(str(path), "rb") as audio:
        rate, total = audio.getframerate(), audio.getnframes()
        nyquist = rate / 2
        top = float(max_hz) if max_hz is not None else nyquist
        n_fft = fft_size(rate, height, min_hz, min(top, nyquist))
        hop = n_fft // 2
        window = np.hanning(n_fft + 1)[:-1].astype(np.float32)  # periodic Hann
        reference = float(window.sum() / 2)  # a full-scale sine's peak magnitude

        # Rows, bottom to top: each takes the bins from its lower edge to the
        # next row's; a row narrower than a bin takes the bin at its edge.
        bin_hz = rate / n_fft
        bins = n_fft // 2 + 1
        edges = min_hz + (top - min_hz) * np.arange(height + 1) / height
        starts = np.clip(np.rint(edges[:-1] / bin_hz).astype(np.intp), 0, bins - 1)
        stop = int(min(max(np.rint(edges[-1] / bin_hz), starts[-1] + 1), bins))
        audible = edges[:-1] < nyquist

        # Frames centred on every hop; frame k covers column k·hop·width/total.
        frame_count = total // hop + 1
        columns = np.minimum(
            (np.arange(frame_count, dtype=np.int64) * hop * width) // max(total, 1), width - 1
        )
        # Grey values are monotonic in the magnitude, so each block is pooled
        # and turned into grey at once; only the 8-bit image outlives a block.
        image = np.zeros((width, height), dtype=np.uint8)
        filled = np.zeros(width, dtype=bool)
        per_block = max(BLOCK_SAMPLES // n_fft, 1)
        for k0 in range(0, frame_count, per_block):
            k1 = min(k0 + per_block, frame_count)
            span = (k1 - k0 - 1) * hop + n_fft
            signal = _samples(audio, k0 * hop - n_fft // 2, span)
            frames = np.lib.stride_tricks.sliding_window_view(signal, n_fft)[::hop] * window
            magnitude = np.abs(np.fft.rfft(frames, axis=1)[:, :stop])
            del frames
            rows = np.maximum.reduceat(magnitude, starts, axis=1)
            del magnitude
            block_columns = columns[k0:k1]
            first = np.flatnonzero(np.diff(block_columns, prepend=-1))
            pooled = grey_values(np.maximum.reduceat(rows, first, axis=0), reference)
            target = block_columns[first]
            image[target] = np.maximum(image[target], pooled)
            filled[target] = True

    # A column no frame starts in (more columns than frames) repeats the one before.
    if not filled.all():
        image = image[np.maximum.accumulate(np.where(filled, np.arange(width), 0))]
    image[:, ~audible] = 0
    return np.ascontiguousarray(image.T[::-1])


def _chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


def encode_png(image: Image) -> bytes:
    """An 8-bit greyscale PNG of ``image`` (rows top to bottom).

    Unfiltered: the noise floor of a spectrogram leaves the PNG filters
    nothing to predict, and unfiltered rows came out smallest.
    """
    height, width = image.shape
    scanlines = np.hstack([np.zeros((height, 1), dtype=np.uint8), image])  # filter type 0
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            _chunk(b"IHDR", header),
            _chunk(b"IDAT", zlib.compress(scanlines.tobytes(), 6)),
            _chunk(b"IEND", b""),
        )
    )


def render_png(path: Path, width: int, height: int, min_hz: float, max_hz: float | None) -> bytes:
    """:func:`render`, encoded."""
    return encode_png(render(path, width, height, min_hz, max_hz))


class SpectrogramRenderer:
    """Renders one spectrogram at a time, off the event loop."""

    def __init__(self, *, max_waiting: int = MAX_WAITING, wait_s: float = WAIT_S) -> None:
        """Let ``max_waiting`` requests wait up to ``wait_s`` seconds each."""
        self._slot = anyio.Semaphore(1)
        self._max_waiting = max_waiting
        self._wait_s = wait_s
        self._waiting = 0

    async def png(
        self, path: Path, width: int, height: int, min_hz: float, max_hz: float | None
    ) -> bytes:
        """The PNG of the file at ``path``.

        Raises:
            ApiError: 503 if the renderer stays busy.
            FileNotFoundError: The file is gone or empty.
            wave.Error: It is no PCM WAV file.
        """
        try:
            self._slot.acquire_nowait()
        except anyio.WouldBlock:
            if self._waiting >= self._max_waiting:
                raise busy() from None
            self._waiting += 1
            try:
                with anyio.fail_after(self._wait_s):
                    await self._slot.acquire()
            except TimeoutError:
                raise busy() from None
            finally:
                self._waiting -= 1
        try:
            # A cancelled request waits for its thread: never two renderings at once.
            return await to_thread.run_sync(render_png, path, width, height, min_hz, max_hz)
        finally:
            self._slot.release()
