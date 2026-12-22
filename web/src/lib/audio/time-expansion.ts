// Time expansion for ultrasonic audio (> 96 kHz): decodes WAV and FLAC samples
// without browser resampling, maps them into an AudioBuffer at one tenth of the
// source rate (40 kHz -> 4 kHz), and limits long recordings to a <= 10 s window
// fetched with HTTP Range requests so memory stays well below 60 MB.
import type { Schemas } from "#lib/api/client.ts";
import {
  decodeFlacFrames,
  type FlacHeader,
  flacByteRangeForFrames,
  isFlacSignature,
  parseFlacHeader,
} from "./flac.ts";
import {
  decodeWavPcm,
  isWavSignature,
  parseWavHeader,
  type WavHeader,
  wavByteRangeForFrames,
  wavHeaderNeedsMoreBytes,
} from "./wav.ts";

/** Fixed slowdown factor: 10x time expansion (384 kHz -> 38.4 kHz, 40 kHz -> 4 kHz). */
export const TIME_EXPANSION_FACTOR = 10;

/** Strict lower bound in Hz: time expansion is offered only above 96 kHz. */
export const TIME_EXPANSION_MIN_SAMPLE_RATE_HZ = 96_000;

/** Maximum real-time audio decoded in one playback window, in seconds. */
export const TIME_EXPANSION_MAX_WINDOW_S = 10;

/**
 * Maximum Float32 PCM payload per decoded copy, in bytes (18 MB).
 * Together with the AudioBuffer copy (<= 18 MB) and the fetched byte slice
 * (<= 18 MB), total peak memory stays strictly below 60 MB (<= 54 MB) across
 * mono, stereo, multi-channel, and very high sample-rate streams while still
 * allowing the full 10 s window for 384 kHz mono recordings (15.36 MB/copy).
 */
export const TIME_EXPANSION_MAX_PCM_BYTES = 18_000_000;

/**
 * Maximum bytes ever read in a single audio fetch (including `200 OK`
 * fallbacks when a proxy strips `Range`), keeping total peak memory < 60 MB.
 */
export const TIME_EXPANSION_MAX_FETCH_BYTES = 18_000_000;

/** Initial header probe size for quick sample-rate detection on clips. */
const PROBE_PREFIX_BYTES = 4096;

/** Initial header + metadata fetch size when starting playback (covers STREAMINFO + SEEKTABLE). */
const PLAY_PREFIX_BYTES = 65_536;

/** Maximum metadata prefix size ever read before giving up on a malformed header. */
const MAX_HEADER_BYTES = 2 * 1024 * 1024;

export type AudioHeader = WavHeader | FlacHeader;

export interface TimeExpansionWindow {
  readonly startS: number;
  readonly endS: number;
  readonly realDurationS: number;
  readonly expandedDurationS: number;
  readonly startFrame: number;
  readonly endFrame: number;
  readonly frameCount: number;
  readonly windowed: boolean;
  readonly totalDurationS: number;
}

export interface DecodedTimeExpansion {
  readonly channels: Float32Array[];
  readonly sourceSampleRateHz: number;
  readonly expandedSampleRateHz: number;
  readonly window: TimeExpansionWindow;
  readonly format: "wav" | "flac";
}

/** Whether `sampleRateHz` is strictly above 96 kHz and qualifies for time expansion. */
export function isUltrasonicRate(sampleRateHz: number | null | undefined): boolean {
  return (
    typeof sampleRateHz === "number" &&
    Number.isFinite(sampleRateHz) &&
    sampleRateHz > TIME_EXPANSION_MIN_SAMPLE_RATE_HZ
  );
}

/** Output AudioBuffer sample rate for 10x time expansion without resampling. */
export function expandedSampleRate(sampleRateHz: number): number {
  return sampleRateHz / TIME_EXPANSION_FACTOR;
}

/**
 * Computes the playback window (`<= 10 s` real time, PCM strictly `< 60 MB`)
 * centered around `focusS` when the recording exceeds the window cap.
 */
export function computeTimeExpansionWindow(params: {
  totalDurationS: number;
  sampleRateHz: number;
  channels?: number;
  bytesPerFrame?: number;
  focusS?: number | null;
}): TimeExpansionWindow {
  const totalDurationS = Math.max(0, params.totalDurationS);
  const sampleRateHz = Math.max(1, params.sampleRateHz);
  const channels = Math.max(1, Math.floor(params.channels ?? 1));
  const maxFramesByPcm = Math.max(1, Math.floor(TIME_EXPANSION_MAX_PCM_BYTES / (channels * 4)));
  const maxFramesByFetch =
    typeof params.bytesPerFrame === "number" && params.bytesPerFrame > 0
      ? Math.max(1, Math.floor(TIME_EXPANSION_MAX_FETCH_BYTES / params.bytesPerFrame))
      : Number.POSITIVE_INFINITY;
  const maxFrames = Math.min(maxFramesByPcm, maxFramesByFetch);
  const maxByMemoryS = maxFrames / sampleRateHz;
  const maxWindowS = Math.min(TIME_EXPANSION_MAX_WINDOW_S, maxByMemoryS);

  let startS = 0;
  let endS = totalDurationS;
  let windowed = false;

  if (totalDurationS > maxWindowS && maxWindowS > 0) {
    windowed = true;
    const half = maxWindowS / 2;
    const focus =
      typeof params.focusS === "number" && Number.isFinite(params.focusS) ? params.focusS : null;
    if (focus !== null) {
      startS = Math.max(0, Math.min(totalDurationS - maxWindowS, focus - half));
    }
    endS = Math.min(totalDurationS, startS + maxWindowS);
  }

  const totalFrames = Math.round(totalDurationS * sampleRateHz);
  const startFrame = Math.max(0, Math.min(totalFrames, Math.round(startS * sampleRateHz)));
  const endFrame = Math.min(
    totalFrames,
    startFrame + maxFrames,
    Math.max(startFrame, Math.round(endS * sampleRateHz)),
  );
  const frameCount = Math.max(0, endFrame - startFrame);
  const realDurationS = frameCount / sampleRateHz;
  const expandedDurationS = realDurationS * TIME_EXPANSION_FACTOR;

  return {
    startS: startFrame / sampleRateHz,
    endS: endFrame / sampleRateHz,
    realDurationS,
    expandedDurationS,
    startFrame,
    endFrame,
    frameCount,
    windowed,
    totalDurationS,
  };
}

/**
 * Picks the focus position in seconds for a recording's time-expansion window:
 * explicit user selection first, else midpoint of the first bat detection, else
 * midpoint of the first detection, else `null` (start of recording).
 */
export function recordingFocusSeconds(
  recording: Pick<Schemas["Recording"], "duration_s">,
  detections: readonly Pick<
    Schemas["Detection"],
    "analyzer" | "offset_s" | "started_at" | "ended_at"
  >[],
  selectedPositionS: number | null,
): number | null {
  if (typeof selectedPositionS === "number" && Number.isFinite(selectedPositionS)) {
    return Math.max(0, Math.min(recording.duration_s, selectedPositionS));
  }
  const preferred = detections.find((item) => item.analyzer === "bats") ?? detections[0];
  if (!preferred) return null;
  const spanS = Math.max(
    0,
    (Date.parse(preferred.ended_at) - Date.parse(preferred.started_at)) / 1000,
  );
  return Math.max(0, Math.min(recording.duration_s, preferred.offset_s + spanS / 2));
}

/**
 * Picks the focus position in seconds inside a detection clip when the clip
 * exceeds the 10 s window cap; returns `null` when the whole clip fits.
 */
export function detectionClipFocusSeconds(
  detection: Pick<Schemas["Detection"], "offset_s" | "started_at" | "ended_at" | "details">,
  clipDurationS: number,
): number | null {
  if (clipDurationS <= TIME_EXPANSION_MAX_WINDOW_S) return null;
  const spanS = Math.max(
    0,
    (Date.parse(detection.ended_at) - Date.parse(detection.started_at)) / 1000,
  );
  const detCenter = detection.offset_s + spanS / 2;
  const rawClipStart =
    detection.details && typeof detection.details === "object"
      ? (detection.details as Record<string, unknown>).clip_start_s
      : undefined;
  if (typeof rawClipStart === "number" && Number.isFinite(rawClipStart)) {
    return Math.max(0, Math.min(clipDurationS, detCenter - rawClipStart));
  }
  return clipDurationS / 2;
}

/** Formats seconds for window wording ("3", "30", "2.5" in en / "2,5" in de). */
export function formatWindowSeconds(seconds: number, locale: string): string {
  const rounded = Math.round(Math.max(0, seconds) * 10) / 10;
  return new Intl.NumberFormat(locale, {
    maximumFractionDigits: Number.isInteger(rounded) ? 0 : 1,
  }).format(rounded);
}

/** Sniffs magic bytes (`fLaC` or `RIFF...WAVE`) and parses the container header. */
export function parseAudioHeader(bytes: Uint8Array): AudioHeader | null {
  if (isFlacSignature(bytes)) return parseFlacHeader(bytes);
  if (isWavSignature(bytes)) return parseWavHeader(bytes);
  return null;
}

interface RangeFetchResult {
  readonly bytes: Uint8Array;
  readonly totalBytes: number;
  readonly partial: boolean;
  readonly startByte: number;
}

function parseContentRangeTotal(header: string | null): number | null {
  if (!header) return null;
  const match = /\/(\d+)$/.exec(header.trim());
  return match?.[1] ? Number(match[1]) : null;
}

async function readBoundedBody(
  response: Response,
  maxBytes: number,
  stopAtPrefixBytes?: number,
): Promise<Uint8Array> {
  const contentLength = Number(response.headers.get("Content-Length"));
  if (
    stopAtPrefixBytes === undefined &&
    Number.isFinite(contentLength) &&
    contentLength > maxBytes
  ) {
    await response.body?.cancel?.().catch(() => {});
    throw new Error(
      `Audio response exceeds memory limit (${contentLength} bytes) without Range support.`,
    );
  }

  if (response.body && typeof response.body.getReader === "function") {
    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    let total = 0;
    const targetLimit = stopAtPrefixBytes ?? maxBytes;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        if (stopAtPrefixBytes !== undefined && total + value.byteLength >= stopAtPrefixBytes) {
          const needed = stopAtPrefixBytes - total;
          chunks.push(needed < value.byteLength ? value.subarray(0, needed) : value);
          total += Math.min(needed, value.byteLength);
          await reader.cancel().catch(() => {});
          break;
        }
        total += value.byteLength;
        if (total > targetLimit) {
          await reader.cancel().catch(() => {});
          throw new Error(
            `Audio response exceeds memory limit (${maxBytes} bytes) without Range support.`,
          );
        }
        chunks.push(value);
      }
    } catch (err) {
      await reader.cancel().catch(() => {});
      throw err;
    }
    const merged = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return merged;
  }

  const bytes = new Uint8Array(await response.arrayBuffer());
  if (stopAtPrefixBytes !== undefined && bytes.byteLength > stopAtPrefixBytes) {
    return bytes.subarray(0, stopAtPrefixBytes);
  }
  if (stopAtPrefixBytes === undefined && bytes.byteLength > maxBytes) {
    throw new Error(
      `Audio response exceeds memory limit (${bytes.byteLength} bytes) without Range support.`,
    );
  }
  return bytes;
}

async function fetchByteRange(
  url: string,
  startByte: number,
  endByte: number,
  fetchImpl: typeof fetch,
  signal?: AbortSignal,
  options: { maxBytes?: number; stopAtPrefixBytes?: number } = {},
): Promise<RangeFetchResult> {
  const maxBytes = options.maxBytes ?? TIME_EXPANSION_MAX_FETCH_BYTES;
  const response = await fetchImpl(url, {
    credentials: "same-origin",
    headers: { Range: `bytes=${startByte}-${endByte}` },
    signal,
  });
  if (!response.ok) {
    throw new Error(`Audio request failed (${response.status})`);
  }
  const partial = response.status === 206;
  const stopAtPrefixBytes = partial ? undefined : options.stopAtPrefixBytes;
  const bytes = await readBoundedBody(response, maxBytes, stopAtPrefixBytes);
  if (partial) {
    const total =
      parseContentRangeTotal(response.headers.get("Content-Range")) ?? startByte + bytes.length;
    return { bytes, totalBytes: total, partial: true, startByte };
  }
  const total = Number(response.headers.get("Content-Length")) || bytes.length;
  return { bytes, totalBytes: total, partial: false, startByte: 0 };
}

/**
 * Probes a clip or recording URL with a tiny `Range` prefix to discover its
 * exact format, sample rate, channel count, and duration without downloading
 * the full audio file. Returns `null` on non-OK responses or unrecognized files.
 */
export async function probeAudioHeader(
  url: string,
  options: { signal?: AbortSignal; fetchImpl?: typeof fetch } = {},
): Promise<AudioHeader | null> {
  const fetchImpl = options.fetchImpl ?? fetch;
  try {
    let prefix = await fetchByteRange(url, 0, PROBE_PREFIX_BYTES - 1, fetchImpl, options.signal, {
      stopAtPrefixBytes: PROBE_PREFIX_BYTES,
    });
    if (isWavSignature(prefix.bytes)) {
      const needed = wavHeaderNeedsMoreBytes(prefix.bytes);
      if (needed !== null && needed <= MAX_HEADER_BYTES) {
        prefix = await fetchByteRange(url, 0, needed - 1, fetchImpl, options.signal, {
          stopAtPrefixBytes: needed,
        });
      }
      return parseWavHeader(prefix.bytes);
    }
    if (isFlacSignature(prefix.bytes)) {
      return parseFlacHeader(prefix.bytes);
    }
    return null;
  } catch {
    return null;
  }
}

async function fetchCompleteHeader(
  url: string,
  fetchImpl: typeof fetch,
  signal?: AbortSignal,
): Promise<{ header: AudioHeader; prefix: RangeFetchResult }> {
  let prefix = await fetchByteRange(url, 0, PLAY_PREFIX_BYTES - 1, fetchImpl, signal);

  if (isWavSignature(prefix.bytes)) {
    const needed = wavHeaderNeedsMoreBytes(prefix.bytes);
    if (needed !== null && prefix.partial) {
      if (needed > MAX_HEADER_BYTES) throw new Error("WAV header exceeds size limit.");
      prefix = await fetchByteRange(url, 0, needed - 1, fetchImpl, signal);
    }
    const header = parseWavHeader(prefix.bytes);
    if (!header) throw new Error("Invalid WAV header.");
    return { header, prefix };
  }

  if (isFlacSignature(prefix.bytes)) {
    let header = parseFlacHeader(prefix.bytes);
    if (!header) throw new Error("Invalid FLAC header.");
    while (!header.metadataComplete && prefix.partial) {
      const nextEnd = Math.min(prefix.totalBytes - 1, prefix.bytes.length * 2 - 1);
      if (nextEnd + 1 > MAX_HEADER_BYTES || nextEnd < prefix.bytes.length) break;
      prefix = await fetchByteRange(url, 0, nextEnd, fetchImpl, signal);
      header = parseFlacHeader(prefix.bytes);
      if (!header) throw new Error("Invalid FLAC metadata.");
    }
    if (!header.metadataComplete) throw new Error("Incomplete FLAC metadata.");
    return { header, prefix };
  }

  throw new Error("Unsupported audio format (expected WAV or FLAC).");
}

function bytesContainRange(prefix: RangeFetchResult, startByte: number, endByte: number): boolean {
  return prefix.startByte <= startByte && prefix.startByte + prefix.bytes.length > endByte;
}

/**
 * Fetches and decodes at most 10 s of real-time ultrasonic audio (`> 96 kHz`)
 * around `focusS` using HTTP `Range` requests, without resampling in the browser.
 */
export async function fetchAndDecodeWindow(
  url: string,
  options: {
    focusS?: number | null;
    knownDurationS?: number;
    signal?: AbortSignal;
    fetchImpl?: typeof fetch;
  } = {},
): Promise<DecodedTimeExpansion> {
  const fetchImpl = options.fetchImpl ?? fetch;
  const { header, prefix } = await fetchCompleteHeader(url, fetchImpl, options.signal);

  if (!isUltrasonicRate(header.sampleRate)) {
    throw new Error(`Sample rate ${header.sampleRate} Hz is not above 96 kHz.`);
  }

  const totalDurationS =
    header.durationS > 0 ? header.durationS : Math.max(0, options.knownDurationS ?? 0);
  const window = computeTimeExpansionWindow({
    totalDurationS,
    sampleRateHz: header.sampleRate,
    channels: header.channels,
    bytesPerFrame: header.format === "wav" ? header.blockAlign : undefined,
    focusS: options.focusS,
  });

  if (header.format === "wav") {
    const byteRange = wavByteRangeForFrames(header, window.startFrame, window.endFrame);
    let pcmBytes: Uint8Array;
    if (bytesContainRange(prefix, byteRange.startByte, byteRange.endByte)) {
      pcmBytes = prefix.bytes.subarray(
        byteRange.startByte - prefix.startByte,
        byteRange.endByte - prefix.startByte + 1,
      );
    } else {
      const slice = await fetchByteRange(
        url,
        byteRange.startByte,
        byteRange.endByte,
        fetchImpl,
        options.signal,
      );
      pcmBytes = slice.partial
        ? slice.bytes
        : slice.bytes.subarray(byteRange.startByte, byteRange.endByte + 1);
    }
    const channels = decodeWavPcm(pcmBytes, header, window.frameCount);
    const actualFrames = channels[0]?.length ?? 0;
    const actualRealS = actualFrames / header.sampleRate;
    return {
      channels,
      sourceSampleRateHz: header.sampleRate,
      expandedSampleRateHz: expandedSampleRate(header.sampleRate),
      window: {
        ...window,
        frameCount: actualFrames,
        endFrame: window.startFrame + actualFrames,
        endS: window.startS + actualRealS,
        realDurationS: actualRealS,
        expandedDurationS: actualRealS * TIME_EXPANSION_FACTOR,
      },
      format: "wav",
    };
  }

  // FLAC path: decode directly from the initial buffer if the whole file already arrived,
  // otherwise fetch the planned Range (SEEKTABLE or estimated byte window) with bounded retry.
  const wholeFileInPrefix =
    !prefix.partial || prefix.startByte + prefix.bytes.length >= prefix.totalBytes;

  let decoded = wholeFileInPrefix
    ? decodeFlacFrames(prefix.bytes.subarray(header.firstFrameOffset), header, {
        startFrame: window.startFrame,
        endFrame: window.endFrame,
        isPartialSlice: false,
      })
    : null;

  if (!decoded) {
    let range = flacByteRangeForFrames(
      header,
      prefix.totalBytes,
      window.startFrame,
      window.endFrame,
    );
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const slice = await fetchByteRange(
        url,
        range.startByte,
        range.endByte,
        fetchImpl,
        options.signal,
      );
      const streamBytes = slice.partial
        ? slice.bytes
        : slice.bytes.subarray(header.firstFrameOffset);
      const isPartial = slice.partial && range.startByte > header.firstFrameOffset;
      const candidate = decodeFlacFrames(streamBytes, header, {
        startFrame: window.startFrame,
        endFrame: window.endFrame,
        isPartialSlice: isPartial,
      });
      decoded = candidate;

      const missedStart =
        candidate.firstDecodedFrame !== null &&
        candidate.firstDecodedFrame > window.startFrame &&
        range.startByte > header.firstFrameOffset;
      const missedEnd =
        (candidate.lastDecodedFrame === null || candidate.lastDecodedFrame < window.endFrame) &&
        range.endByte < prefix.totalBytes - 1;

      if (!slice.partial || (!missedStart && !missedEnd)) break;
      const span = Math.max(range.endByte - range.startByte + 1, 262_144);
      let nextStart = range.startByte;
      if (missedStart && candidate.firstDecodedFrame !== null && candidate.firstDecodedFrame > 0) {
        const interpolated =
          header.firstFrameOffset +
          Math.floor(
            ((range.startByte - header.firstFrameOffset) * window.startFrame) /
              candidate.firstDecodedFrame,
          );
        nextStart = Math.max(
          header.firstFrameOffset,
          Math.min(range.startByte - span, interpolated - 262_144),
        );
      } else if (
        candidate.firstDecodedFrame === null &&
        range.startByte > header.firstFrameOffset
      ) {
        nextStart = Math.max(header.firstFrameOffset, range.startByte - span);
      }
      let nextEnd = range.endByte;
      if (missedEnd) {
        const decodedSpan =
          candidate.firstDecodedFrame !== null && candidate.lastDecodedFrame !== null
            ? Math.max(1, candidate.lastDecodedFrame - candidate.firstDecodedFrame)
            : 0;
        const missingSamples =
          candidate.lastDecodedFrame !== null
            ? Math.max(0, window.endFrame - candidate.lastDecodedFrame)
            : window.frameCount;
        const extraBytes =
          decodedSpan > 0
            ? Math.max(262_144, Math.ceil((span / decodedSpan) * missingSamples * 1.5))
            : span;
        nextEnd = Math.min(prefix.totalBytes - 1, range.endByte + extraBytes);
      }
      // Keep fetched compressed slice bounded so total memory stays strictly below 60 MB.
      if (nextEnd - nextStart > TIME_EXPANSION_MAX_FETCH_BYTES) break;
      range = { startByte: nextStart, endByte: nextEnd };
    }
  }

  const channels = decoded?.channels ?? [];
  const actualFrames = channels[0]?.length ?? 0;
  if (actualFrames === 0) {
    throw new Error("No decodable FLAC frames in the selected window.");
  }
  const actualStartFrame =
    decoded?.firstDecodedFrame !== null && decoded?.firstDecodedFrame !== undefined
      ? Math.max(window.startFrame, decoded.firstDecodedFrame)
      : window.startFrame;
  const actualRealS = actualFrames / header.sampleRate;
  return {
    channels,
    sourceSampleRateHz: header.sampleRate,
    expandedSampleRateHz: expandedSampleRate(header.sampleRate),
    window: {
      ...window,
      startFrame: actualStartFrame,
      startS: actualStartFrame / header.sampleRate,
      frameCount: actualFrames,
      endFrame: actualStartFrame + actualFrames,
      endS: (actualStartFrame + actualFrames) / header.sampleRate,
      realDurationS: actualRealS,
      expandedDurationS: actualRealS * TIME_EXPANSION_FACTOR,
    },
    format: "flac",
  };
}

/**
 * Copies decoded Float32 channels directly into a Web Audio `AudioBuffer` at
 * one tenth of the source sample rate (exact time expansion, zero resampling).
 */
export function buildExpandedAudioBuffer(
  context: BaseAudioContext,
  decoded: DecodedTimeExpansion,
): AudioBuffer {
  const numChannels = decoded.channels.length;
  const frameCount = decoded.channels[0]?.length ?? 0;
  if (numChannels < 1 || frameCount < 1) {
    throw new Error("Cannot build AudioBuffer from empty decoded audio.");
  }
  const buffer = context.createBuffer(numChannels, frameCount, decoded.expandedSampleRateHz);
  for (let ch = 0; ch < numChannels; ch += 1) {
    const source = decoded.channels[ch];
    if (!source) continue;
    buffer.getChannelData(ch).set(source);
  }
  return buffer;
}
