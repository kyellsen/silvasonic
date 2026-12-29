import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { defaultBand, presetsFor } from "#lib/spectrogram/band.ts";
import { audioOf } from "#lib/timeline/audio.ts";
import { decodeFlacFrames, flacByteRangeForFrames, parseFlacHeader } from "./flac.ts";
import {
  buildExpandedAudioBuffer,
  computeTimeExpansionWindow,
  detectionClipFocusSeconds,
  expandedSampleRate,
  fetchAndDecodeWindow,
  formatWindowSeconds,
  isUltrasonicRate,
  parseAudioHeader,
  probeAudioHeader,
  recordingFocusSeconds,
  TIME_EXPANSION_FACTOR,
  TIME_EXPANSION_MAX_WINDOW_S,
  TIME_EXPANSION_MIN_SAMPLE_RATE_HZ,
} from "./time-expansion.ts";
import { decodeWavPcm, parseWavHeader, wavByteRangeForFrames } from "./wav.ts";

/** Goertzel DFT power in dBFS at `targetHz` for a mono Float32 signal at `sampleRateHz`. */
function toneDbfs(samples: Float32Array, sampleRateHz: number, targetHz: number): number {
  const n = samples.length;
  const k = Math.round((targetHz * n) / sampleRateHz);
  const omega = (2 * Math.PI * k) / n;
  const coeff = 2 * Math.cos(omega);
  let s1 = 0;
  let s2 = 0;
  for (let i = 0; i < n; i += 1) {
    const s0 = (samples[i] ?? 0) + coeff * s1 - s2;
    s2 = s1;
    s1 = s0;
  }
  const real = s1 - s2 * Math.cos(omega);
  const imag = s2 * Math.sin(omega);
  const peakAmplitude = (2 * Math.hypot(real, imag)) / n;
  return 20 * Math.log10(Math.max(peakAmplitude, 1e-12));
}

/** Synthesizes the 2026-12-06 probe signal: 40 kHz at -8 dBFS + 3 kHz at -14 dBFS. */
function makeUltrasoundToneInt16(frameCount: number, sampleRateHz: number): Int16Array {
  const amp40k = 10 ** (-8 / 20);
  const amp3k = 10 ** (-14 / 20);
  const pcm = new Int16Array(frameCount);
  for (let i = 0; i < frameCount; i += 1) {
    const t = i / sampleRateHz;
    const value =
      amp40k * Math.sin(2 * Math.PI * 40_000 * t) + amp3k * Math.sin(2 * Math.PI * 3_000 * t);
    pcm[i] = Math.round(Math.max(-1, Math.min(1, value)) * 32767);
  }
  return pcm;
}

/** Builds a RIFF/WAVE file (16-bit or 24-bit PCM, or 32-bit float) with optional JUNK chunk. */
function encodeWav(
  channels: Int32Array[] | Float32Array[],
  sampleRateHz: number,
  options: { bitsPerSample?: 16 | 24 | 32; isFloat?: boolean; junkBytes?: number } = {},
): Uint8Array {
  const bitsPerSample = options.bitsPerSample ?? 16;
  const isFloat = options.isFloat ?? false;
  const numChannels = channels.length;
  const frameCount = channels[0]?.length ?? 0;
  const bytesPerSample = bitsPerSample / 8;
  const blockAlign = numChannels * bytesPerSample;
  const dataSize = frameCount * blockAlign;
  const junkChunkSize = options.junkBytes ? 8 + options.junkBytes + (options.junkBytes % 2) : 0;
  const totalSize = 12 + junkChunkSize + 24 + 8 + dataSize;
  const out = new Uint8Array(totalSize);
  const view = new DataView(out.buffer);
  let pos = 0;

  const writeStr = (text: string): void => {
    for (let i = 0; i < text.length; i += 1) {
      out[pos] = text.charCodeAt(i);
      pos += 1;
    }
  };

  writeStr("RIFF");
  view.setUint32(pos, totalSize - 8, true);
  pos += 4;
  writeStr("WAVE");

  if (options.junkBytes) {
    writeStr("JUNK");
    view.setUint32(pos, options.junkBytes, true);
    pos += 4;
    pos += options.junkBytes + (options.junkBytes % 2);
  }

  writeStr("fmt ");
  view.setUint32(pos, 16, true);
  pos += 4;
  view.setUint16(pos, isFloat ? 3 : 1, true);
  pos += 2;
  view.setUint16(pos, numChannels, true);
  pos += 2;
  view.setUint32(pos, sampleRateHz, true);
  pos += 4;
  view.setUint32(pos, sampleRateHz * blockAlign, true);
  pos += 4;
  view.setUint16(pos, blockAlign, true);
  pos += 2;
  view.setUint16(pos, bitsPerSample, true);
  pos += 2;

  writeStr("data");
  view.setUint32(pos, dataSize, true);
  pos += 4;

  for (let f = 0; f < frameCount; f += 1) {
    for (let c = 0; c < numChannels; c += 1) {
      const sample = channels[c]?.[f] ?? 0;
      if (isFloat) {
        view.setFloat32(pos, sample, true);
        pos += 4;
      } else if (bitsPerSample === 16) {
        view.setInt16(pos, sample, true);
        pos += 2;
      } else if (bitsPerSample === 24) {
        out[pos] = sample & 0xff;
        out[pos + 1] = (sample >> 8) & 0xff;
        out[pos + 2] = (sample >> 16) & 0xff;
        pos += 3;
      } else {
        view.setInt32(pos, sample, true);
        pos += 4;
      }
    }
  }
  return out;
}

/** Minimal bit writer used to synthesize RFC 9639 FLAC streams in unit tests. */
class BitWriter {
  #bytes: number[] = [];
  #current = 0;
  #bits = 0;

  writeBits(value: number, count: number): void {
    for (let i = count - 1; i >= 0; i -= 1) {
      this.#current = (this.#current << 1) | ((value >>> i) & 1);
      this.#bits += 1;
      if (this.#bits === 8) {
        this.#bytes.push(this.#current);
        this.#current = 0;
        this.#bits = 0;
      }
    }
  }

  writeSigned(value: number, count: number): void {
    const mask = count === 32 ? 0xffffffff : (1 << count) - 1;
    this.writeBits(value & mask, count);
  }

  writeUnary(zeros: number): void {
    for (let i = 0; i < zeros; i += 1) this.writeBits(0, 1);
    this.writeBits(1, 1);
  }

  writeUtf8(value: number): void {
    if (value < 0x80) {
      this.writeBits(value, 8);
    } else if (value < 0x800) {
      this.writeBits(0xc0 | (value >>> 6), 8);
      this.writeBits(0x80 | (value & 0x3f), 8);
    } else if (value < 0x10000) {
      this.writeBits(0xe0 | (value >>> 12), 8);
      this.writeBits(0x80 | ((value >>> 6) & 0x3f), 8);
      this.writeBits(0x80 | (value & 0x3f), 8);
    } else {
      this.writeBits(0xf0 | (value >>> 18), 8);
      this.writeBits(0x80 | ((value >>> 12) & 0x3f), 8);
      this.writeBits(0x80 | ((value >>> 6) & 0x3f), 8);
      this.writeBits(0x80 | (value & 0x3f), 8);
    }
  }

  align(): void {
    if (this.#bits > 0) this.writeBits(0, 8 - this.#bits);
  }

  toUint8Array(): Uint8Array {
    this.align();
    return Uint8Array.from(this.#bytes);
  }
}

function crc8(bytes: Uint8Array): number {
  let crc = 0;
  for (let i = 0; i < bytes.length; i += 1) {
    crc ^= bytes[i] ?? 0;
    for (let b = 0; b < 8; b += 1) {
      crc = (crc & 0x80) !== 0 ? ((crc << 1) ^ 0x07) & 0xff : (crc << 1) & 0xff;
    }
  }
  return crc;
}

function crc16(bytes: Uint8Array): number {
  let crc = 0;
  for (let i = 0; i < bytes.length; i += 1) {
    crc ^= (bytes[i] ?? 0) << 8;
    for (let b = 0; b < 8; b += 1) {
      crc = (crc & 0x8000) !== 0 ? ((crc << 1) ^ 0x8005) & 0xffff : (crc << 1) & 0xffff;
    }
  }
  return crc;
}

type TestSubframeMode = "verbatim" | "constant" | "fixed1" | "lpc2";

/**
 * Encodes a valid RFC 9639 FLAC stream with exact CRC-8 / CRC-16 and optional
 * SEEKTABLE so unit tests exercise every FLAC subframe type and Range seeking.
 */
function encodeFlac(
  channels: Int32Array[],
  sampleRateHz: number,
  options: {
    bitsPerSample?: 16 | 24;
    blockSize?: number;
    mode?: TestSubframeMode;
    stereoMode?: "independent" | "left-side" | "mid-side";
    includeSeekTable?: boolean;
  } = {},
): Uint8Array {
  const bitsPerSample = options.bitsPerSample ?? 16;
  const blockSize = options.blockSize ?? 1024;
  const mode = options.mode ?? "fixed1";
  const numChannels = channels.length;
  const totalSamples = channels[0]?.length ?? 0;
  const stereoMode = numChannels === 2 ? (options.stereoMode ?? "independent") : "independent";

  const frames: Uint8Array[] = [];
  const frameSampleStarts: number[] = [];

  for (
    let offset = 0, frameIndex = 0;
    offset < totalSamples;
    offset += blockSize, frameIndex += 1
  ) {
    const n = Math.min(blockSize, totalSamples - offset);
    frameSampleStarts.push(offset);
    const headerWriter = new BitWriter();
    // Sync 0x3FFE (14 bits), reserved 0 (1 bit), fixed blocksize 0 (1 bit).
    headerWriter.writeBits(0x3ffe, 14);
    headerWriter.writeBits(0, 1);
    headerWriter.writeBits(0, 1);
    // Block size code: 7 = 16-bit (n - 1) at end of header; sample rate 0 = STREAMINFO.
    headerWriter.writeBits(7, 4);
    headerWriter.writeBits(0, 4);
    // Channel assignment.
    const chCode =
      stereoMode === "left-side" ? 8 : stereoMode === "mid-side" ? 10 : numChannels - 1;
    headerWriter.writeBits(chCode, 4);
    // Sample size code: 4 = 16-bit, 6 = 24-bit.
    headerWriter.writeBits(bitsPerSample === 24 ? 6 : 4, 3);
    headerWriter.writeBits(0, 1);
    headerWriter.writeUtf8(frameIndex);
    headerWriter.writeBits(n - 1, 16);
    const headerBytes = headerWriter.toUint8Array();
    const headerCrc = crc8(headerBytes);

    const body = new BitWriter();
    for (let i = 0; i < headerBytes.length; i += 1) body.writeBits(headerBytes[i] ?? 0, 8);
    body.writeBits(headerCrc, 8);

    const chSlices: Int32Array[] = [];
    if (stereoMode === "left-side") {
      const left = (channels[0] ?? new Int32Array(0)).subarray(offset, offset + n);
      const right = (channels[1] ?? new Int32Array(0)).subarray(offset, offset + n);
      const side = new Int32Array(n);
      for (let i = 0; i < n; i += 1) side[i] = (left[i] ?? 0) - (right[i] ?? 0);
      chSlices.push(left, side);
    } else if (stereoMode === "mid-side") {
      const left = (channels[0] ?? new Int32Array(0)).subarray(offset, offset + n);
      const right = (channels[1] ?? new Int32Array(0)).subarray(offset, offset + n);
      const mid = new Int32Array(n);
      const side = new Int32Array(n);
      for (let i = 0; i < n; i += 1) {
        const l = left[i] ?? 0;
        const r = right[i] ?? 0;
        mid[i] = (l + r) >> 1;
        side[i] = l - r;
      }
      chSlices.push(mid, side);
    } else {
      for (let c = 0; c < numChannels; c += 1) {
        chSlices.push((channels[c] ?? new Int32Array(0)).subarray(offset, offset + n));
      }
    }

    for (let c = 0; c < numChannels; c += 1) {
      const slice = chSlices[c] ?? new Int32Array(0);
      const isSide =
        (stereoMode === "left-side" && c === 1) || (stereoMode === "mid-side" && c === 1);
      const subBps = isSide ? bitsPerSample + 1 : bitsPerSample;

      body.writeBits(0, 1); // zero pad bit
      if (mode === "constant") {
        body.writeBits(0, 6);
        body.writeBits(0, 1); // no wasted bits
        body.writeSigned(slice[0] ?? 0, subBps);
      } else if (mode === "verbatim" || n < 4) {
        body.writeBits(1, 6);
        body.writeBits(0, 1);
        for (let i = 0; i < n; i += 1) body.writeSigned(slice[i] ?? 0, subBps);
      } else if (mode === "fixed1") {
        // FIXED order 1: s[i] = s[i-1] + r[i]
        body.writeBits(8 + 1, 6);
        body.writeBits(0, 1);
        body.writeSigned(slice[0] ?? 0, subBps);
        // Residual: RICE2 (method 1), partition order 0, escaped raw bits so any signal fits.
        body.writeBits(1, 2);
        body.writeBits(0, 4);
        body.writeBits(31, 5); // escape
        const rawBits = Math.min(31, subBps + 1);
        body.writeBits(rawBits, 5);
        for (let i = 1; i < n; i += 1) {
          body.writeSigned((slice[i] ?? 0) - (slice[i - 1] ?? 0), rawBits);
        }
      } else {
        // LPC order 2 with simple predictor coefs [1, 0], shift 0: s[i] = s[i-1] + r[i]
        body.writeBits(32 + (2 - 1), 6);
        body.writeBits(0, 1);
        body.writeSigned(slice[0] ?? 0, subBps);
        body.writeSigned(slice[1] ?? 0, subBps);
        body.writeBits(11, 4); // precision = 12 bits
        body.writeSigned(0, 5); // shift = 0
        body.writeSigned(1, 12);
        body.writeSigned(0, 12);
        // Rice coding (method 0), partition order 0, param k = 12 (or escape for 24-bit).
        body.writeBits(0, 2);
        body.writeBits(0, 4);
        if (subBps <= 16) {
          const k = 12;
          body.writeBits(k, 4);
          for (let i = 2; i < n; i += 1) {
            const r = (slice[i] ?? 0) - (slice[i - 1] ?? 0);
            const u = r >= 0 ? r * 2 : -r * 2 - 1;
            body.writeUnary(u >>> k);
            body.writeBits(u & ((1 << k) - 1), k);
          }
        } else {
          body.writeBits(15, 4); // escape
          const rawBits = Math.min(31, subBps + 1);
          body.writeBits(rawBits, 5);
          for (let i = 2; i < n; i += 1) {
            body.writeSigned((slice[i] ?? 0) - (slice[i - 1] ?? 0), rawBits);
          }
        }
      }
    }

    const frameWithoutCrc = body.toUint8Array();
    const frameCrc = crc16(frameWithoutCrc);
    const frame = new Uint8Array(frameWithoutCrc.length + 2);
    frame.set(frameWithoutCrc, 0);
    frame[frameWithoutCrc.length] = (frameCrc >>> 8) & 0xff;
    frame[frameWithoutCrc.length + 1] = frameCrc & 0xff;
    frames.push(frame);
  }

  // STREAMINFO block (34 bytes).
  const si = new BitWriter();
  si.writeBits(blockSize, 16);
  si.writeBits(blockSize, 16);
  si.writeBits(0, 24);
  si.writeBits(0, 24);
  si.writeBits(sampleRateHz, 20);
  si.writeBits(numChannels - 1, 3);
  si.writeBits(bitsPerSample - 1, 5);
  // 36-bit totalSamples (split 4 + 32).
  si.writeBits(Math.floor(totalSamples / 0x100000000), 4);
  si.writeBits(totalSamples >>> 0, 32);
  for (let i = 0; i < 16; i += 1) si.writeBits(0, 8); // MD5
  const streamInfoBody = si.toUint8Array();

  const blocks: Uint8Array[] = [];
  const hasSeekTable = Boolean(options.includeSeekTable && frames.length > 0);
  const siHeader = Uint8Array.from([hasSeekTable ? 0x00 : 0x80, 0x00, 0x00, 34]);
  blocks.push(siHeader, streamInfoBody);

  if (hasSeekTable) {
    const seekBody = new Uint8Array(frames.length * 18);
    const sv = new DataView(seekBody.buffer);
    let streamOffset = 0n;
    for (let i = 0; i < frames.length; i += 1) {
      const sampleStart = BigInt(frameSampleStarts[i] ?? 0);
      const samplesInFrame = Math.min(blockSize, totalSamples - Number(sampleStart));
      sv.setBigUint64(i * 18, sampleStart, false);
      sv.setBigUint64(i * 18 + 8, streamOffset, false);
      sv.setUint16(i * 18 + 16, samplesInFrame, false);
      streamOffset += BigInt(frames[i]?.length ?? 0);
    }
    const len = seekBody.length;
    const seekHeader = Uint8Array.from([0x83, (len >>> 16) & 0xff, (len >>> 8) & 0xff, len & 0xff]);
    blocks.push(seekHeader, seekBody);
  }

  const magic = Uint8Array.from([0x66, 0x4c, 0x61, 0x43]);
  const totalLen =
    magic.length +
    blocks.reduce((sum, part) => sum + part.length, 0) +
    frames.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(totalLen);
  let cursor = 0;
  out.set(magic, cursor);
  cursor += magic.length;
  for (const part of blocks) {
    out.set(part, cursor);
    cursor += part.length;
  }
  for (const frame of frames) {
    out.set(frame, cursor);
    cursor += frame.length;
  }
  return out;
}

/** Creates a mock fetch handler serving `file` with RFC 9110 Range support and logging requests. */
function rangeFetch(
  file: Uint8Array,
  contentType: string,
  options: { supportRange?: boolean } = {},
): { fetchImpl: typeof fetch; ranges: Array<string | null> } {
  const supportRange = options.supportRange ?? true;
  const ranges: Array<string | null> = [];
  const fetchImpl: typeof fetch = async (_input, init) => {
    const headers = new Headers(init?.headers);
    const range = headers.get("range");
    ranges.push(range);
    if (supportRange && range) {
      const match = /^bytes=(\d+)-(\d*)$/.exec(range);
      if (match?.[1]) {
        const start = Number(match[1]);
        const end = match[2] ? Math.min(Number(match[2]), file.length - 1) : file.length - 1;
        const slice = file.subarray(start, end + 1);
        return new Response(Buffer.from(slice), {
          status: 206,
          headers: {
            "Content-Type": contentType,
            "Content-Range": `bytes ${start}-${end}/${file.length}`,
            "Content-Length": String(slice.length),
            "Accept-Ranges": "bytes",
          },
        });
      }
    }
    return new Response(Buffer.from(file), {
      status: 200,
      headers: {
        "Content-Type": contentType,
        "Content-Length": String(file.length),
      },
    });
  };
  return { fetchImpl, ranges };
}

/** Minimal AudioContext double that records the created AudioBuffer without browser audio. */
function fakeAudioContext() {
  return {
    createBuffer(numberOfChannels: number, length: number, sampleRate: number) {
      const data = Array.from({ length: numberOfChannels }, () => new Float32Array(length));
      return {
        numberOfChannels,
        length,
        sampleRate,
        duration: length / sampleRate,
        getChannelData(channel: number) {
          const ch = data[channel];
          if (!ch) throw new RangeError(`missing channel ${channel}`);
          return ch;
        },
        copyToChannel(source: Float32Array, channel: number) {
          const ch = data[channel];
          if (!ch) throw new RangeError(`missing channel ${channel}`);
          ch.set(source);
        },
      } as unknown as AudioBuffer;
    },
  } as unknown as BaseAudioContext;
}

describe("time expansion rate threshold and window calculation", () => {
  it("enables time expansion strictly above 96 kHz", () => {
    expect(TIME_EXPANSION_MIN_SAMPLE_RATE_HZ).toBe(96_000);
    expect(TIME_EXPANSION_FACTOR).toBe(10);
    expect(isUltrasonicRate(48_000)).toBe(false);
    expect(isUltrasonicRate(96_000)).toBe(false);
    expect(isUltrasonicRate(96_001)).toBe(true);
    expect(isUltrasonicRate(192_000)).toBe(true);
    expect(isUltrasonicRate(384_000)).toBe(true);
    expect(isUltrasonicRate(null)).toBe(false);
    expect(isUltrasonicRate(undefined)).toBe(false);
    expect(expandedSampleRate(384_000)).toBe(38_400);
    expect(expandedSampleRate(192_000)).toBe(19_200);
  });

  it("plays short clips whole and caps long recordings to at most 10 s around focus", () => {
    const shortClip = computeTimeExpansionWindow({
      totalDurationS: 3,
      sampleRateHz: 384_000,
    });
    expect(shortClip.windowed).toBe(false);
    expect(shortClip.startS).toBe(0);
    expect(shortClip.endS).toBe(3);
    expect(shortClip.realDurationS).toBe(3);
    expect(shortClip.expandedDurationS).toBe(30);

    const centered = computeTimeExpansionWindow({
      totalDurationS: 60,
      sampleRateHz: 384_000,
      focusS: 25,
    });
    expect(centered.windowed).toBe(true);
    expect(centered.startS).toBe(20);
    expect(centered.endS).toBe(30);
    expect(centered.realDurationS).toBe(TIME_EXPANSION_MAX_WINDOW_S);
    expect(centered.expandedDurationS).toBe(100);

    const clampedStart = computeTimeExpansionWindow({
      totalDurationS: 60,
      sampleRateHz: 384_000,
      focusS: 2,
    });
    expect(clampedStart.startS).toBe(0);
    expect(clampedStart.endS).toBe(10);

    const clampedEnd = computeTimeExpansionWindow({
      totalDurationS: 60,
      sampleRateHz: 384_000,
      focusS: 58,
    });
    expect(clampedEnd.startS).toBe(50);
    expect(clampedEnd.endS).toBe(60);
  });

  it("keeps total peak memory (2x Float32 + fetched slice) strictly below 60 MB", () => {
    const cases = [
      {
        label: "mono 384 kHz 16-bit",
        rate: 384_000,
        channels: 1,
        bytesPerSample: 2,
        expectFull10s: true,
      },
      {
        label: "stereo 384 kHz 16-bit",
        rate: 384_000,
        channels: 2,
        bytesPerSample: 2,
        expectFull10s: false,
      },
      {
        label: "stereo 384 kHz 32-bit",
        rate: 384_000,
        channels: 2,
        bytesPerSample: 4,
        expectFull10s: false,
      },
      {
        label: "mono 768 kHz 16-bit",
        rate: 768_000,
        channels: 1,
        bytesPerSample: 2,
        expectFull10s: false,
      },
      {
        label: "8-channel 384 kHz 16-bit",
        rate: 384_000,
        channels: 8,
        bytesPerSample: 2,
        expectFull10s: false,
      },
    ];
    for (const c of cases) {
      const win = computeTimeExpansionWindow({
        totalDurationS: 600,
        sampleRateHz: c.rate,
        channels: c.channels,
        focusS: 100,
      });
      if (c.expectFull10s) {
        expect(win.realDurationS, c.label).toBe(10);
      }
      const onePcmCopyBytes = win.frameCount * c.channels * 4;
      const sliceBytes = win.frameCount * c.channels * c.bytesPerSample;
      // Peak during copy into AudioBuffer: decoded Float32 + AudioBuffer + fetched byte slice.
      expect(2 * onePcmCopyBytes + sliceBytes, c.label).toBeLessThan(60_000_000);
    }
  });

  it("chooses recording focus from selected position first, then bat detection midpoint", () => {
    const recording = { duration_s: 60 } as Parameters<typeof recordingFocusSeconds>[0];
    const bird = {
      analyzer: "birdnet",
      offset_s: 5,
      started_at: "2026-12-05T17:38:49Z",
      ended_at: "2026-12-05T17:38:52Z",
    } as Parameters<typeof recordingFocusSeconds>[1][number];
    const bat = {
      analyzer: "bats",
      offset_s: 24,
      started_at: "2026-12-05T17:39:08Z",
      ended_at: "2026-12-05T17:39:10Z",
    } as Parameters<typeof recordingFocusSeconds>[1][number];

    expect(recordingFocusSeconds(recording, [bird, bat], 42)).toBe(42);
    expect(recordingFocusSeconds(recording, [bird, bat], null)).toBe(25);
    expect(recordingFocusSeconds(recording, [bird], null)).toBe(6.5);
    expect(recordingFocusSeconds(recording, [], null)).toBeNull();
  });

  it("plays a BirdNET bat in the 48 kHz stream like any other BirdNET detection, not ultrasonic (D5, R6)", async () => {
    // A BirdNET clip of Myotis myotis comes from the 48 kHz processed stream.
    const birdnetBatWav = encodeWav([Int32Array.from(new Int16Array(4800))], 48_000, {
      bitsPerSample: 16,
    });
    const { fetchImpl: fetchBirdnet } = rangeFetch(birdnetBatWav, "audio/wav");
    const birdnetHeader = await probeAudioHeader("/api/v1/detections/birdnet-bat/clip", {
      fetchImpl: fetchBirdnet,
    });
    expect(birdnetHeader?.sampleRate).toBe(48_000);
    expect(isUltrasonicRate(birdnetHeader?.sampleRate)).toBe(false);

    // By contrast, a clip from the bat worker at 384 kHz triggers 10x time expansion.
    const batsWorkerWav = encodeWav([Int32Array.from(new Int16Array(3840))], 384_000, {
      bitsPerSample: 16,
    });
    const { fetchImpl: fetchBats } = rangeFetch(batsWorkerWav, "audio/wav");
    const batsHeader = await probeAudioHeader("/api/v1/detections/bats-worker/clip", {
      fetchImpl: fetchBats,
    });
    expect(batsHeader?.sampleRate).toBe(384_000);
    expect(isUltrasonicRate(batsHeader?.sampleRate)).toBe(true);

    // Recording focus for time expansion follows analyzer === "bats", never a BirdNET bat.
    const recording = {
      duration_s: 60,
      sample_rate_hz: 48_000,
      raw: {
        available: true,
        sample_rate_hz: 48_000,
        size_bytes: 1000,
        audio_url: "/api/v1/recordings/r1/audio?stream=raw",
      },
      processed: {
        available: true,
        sample_rate_hz: 48_000,
        size_bytes: 1000,
        audio_url: "/api/v1/recordings/r1/audio?stream=processed",
      },
    } as Parameters<typeof audioOf>[0];
    expect(audioOf(recording)).toBe("/api/v1/recordings/r1/audio?stream=processed");
    expect(defaultBand(48_000)).toEqual({ minHz: 0, maxHz: 24_000 });
    expect(presetsFor(48_000).map((preset) => preset.id)).toEqual(["full"]);

    const birdnetBat = {
      id: "019ad5c0-0000-7000-8000-000000000201",
      species_id: "myotis-myotis",
      scientific_name: "Myotis myotis",
      common_name: "Greater Mouse-eared Bat",
      analyzer: "birdnet",
      offset_s: 5,
      started_at: "2026-12-05T17:38:49Z",
      ended_at: "2026-12-05T17:38:52Z",
    } as Parameters<typeof recordingFocusSeconds>[1][number];
    const batsWorkerDet = {
      id: "019ad5c0-0000-7000-8000-000000000202",
      species_id: "pipistrellus-pipistrellus",
      scientific_name: "Pipistrellus pipistrellus",
      common_name: "Common Pipistrelle",
      analyzer: "bats",
      offset_s: 30,
      started_at: "2026-12-05T17:39:14Z",
      ended_at: "2026-12-05T17:39:16Z",
    } as Parameters<typeof recordingFocusSeconds>[1][number];
    expect(recordingFocusSeconds(recording, [birdnetBat, batsWorkerDet], null)).toBe(31);
  });

  it("computes focus inside a long clip from clip_start_s and formats window seconds", () => {
    const det = {
      offset_s: 24,
      started_at: "2026-12-05T17:39:08Z",
      ended_at: "2026-12-05T17:39:10Z",
      details: { clip_start_s: 15 },
    } as Parameters<typeof detectionClipFocusSeconds>[0];
    expect(detectionClipFocusSeconds(det, 3)).toBeNull();
    expect(detectionClipFocusSeconds(det, 20)).toBe(10);
    expect(formatWindowSeconds(3, "en")).toBe("3");
    expect(formatWindowSeconds(30, "en")).toBe("30");
    expect(formatWindowSeconds(2.5, "en")).toBe("2.5");
    expect(formatWindowSeconds(2.5, "de")).toBe("2,5");
  });
});

describe("sample mapping without resampling (40 kHz -> 4 kHz, 3 kHz -> 300 Hz)", () => {
  it("maps 40 kHz to 4 kHz and 3 kHz to 300 Hz for 384 kHz WAV", async () => {
    const sourceRate = 384_000;
    const durationS = 0.05; // 50 ms real -> 500 ms expanded (19,200 samples)
    const frames = Math.round(sourceRate * durationS);
    const pcm = makeUltrasoundToneInt16(frames, sourceRate);
    const wav = encodeWav([Int32Array.from(pcm)], sourceRate, { bitsPerSample: 16, junkBytes: 13 });

    const header = parseWavHeader(wav);
    expect(header?.sampleRate).toBe(384_000);
    expect(header?.totalFrames).toBe(frames);

    const { fetchImpl } = rangeFetch(wav, "audio/wav");
    const decoded = await fetchAndDecodeWindow("/api/v1/detections/x/clip", { fetchImpl });
    const buffer = buildExpandedAudioBuffer(fakeAudioContext(), decoded);

    expect(buffer.sampleRate).toBe(38_400);
    expect(buffer.length).toBe(frames);
    expect(buffer.duration).toBeCloseTo(durationS * 10, 6);

    const samples = buffer.getChannelData(0);
    expect(toneDbfs(samples, buffer.sampleRate, 4_000)).toBeCloseTo(-8, 0.5);
    expect(toneDbfs(samples, buffer.sampleRate, 300)).toBeCloseTo(-14, 0.5);
    expect(toneDbfs(samples, buffer.sampleRate, 2_000)).toBeLessThan(-70);
    expect(toneDbfs(samples, buffer.sampleRate, 10_000)).toBeLessThan(-70);
  });

  it("maps 40 kHz to 4 kHz and 3 kHz to 300 Hz for 384 kHz FLAC without resampling", async () => {
    const sourceRate = 384_000;
    const durationS = 0.05;
    const frames = Math.round(sourceRate * durationS);
    const pcm = makeUltrasoundToneInt16(frames, sourceRate);
    const flac = encodeFlac([Int32Array.from(pcm)], sourceRate, {
      bitsPerSample: 16,
      blockSize: 1024,
      mode: "lpc2",
      includeSeekTable: true,
    });

    const header = parseFlacHeader(flac);
    expect(header?.sampleRate).toBe(384_000);
    expect(header?.totalSamples).toBe(frames);
    expect(parseAudioHeader(flac)?.format).toBe("flac");

    const { fetchImpl } = rangeFetch(flac, "audio/flac");
    const decoded = await fetchAndDecodeWindow("/api/v1/detections/x/clip", { fetchImpl });
    const buffer = buildExpandedAudioBuffer(fakeAudioContext(), decoded);

    expect(buffer.sampleRate).toBe(38_400);
    expect(buffer.length).toBe(frames);
    expect(buffer.duration).toBeCloseTo(durationS * 10, 6);

    const samples = buffer.getChannelData(0);
    expect(toneDbfs(samples, buffer.sampleRate, 4_000)).toBeCloseTo(-8, 0.5);
    expect(toneDbfs(samples, buffer.sampleRate, 300)).toBeCloseTo(-14, 0.5);
    expect(toneDbfs(samples, buffer.sampleRate, 2_000)).toBeLessThan(-70);
  });

  it("decodes 24-bit WAV, 32-bit float WAV, and all FLAC subframe modes", () => {
    const sample24 = Int32Array.from([0, 4_194_304, -4_194_304, 8_388_607, -8_388_608]);
    const wav24 = encodeWav([sample24], 384_000, { bitsPerSample: 24 });
    const h24 = parseWavHeader(wav24);
    expect(h24?.bitsPerSample).toBe(24);
    if (!h24) throw new Error("expected wav24 header");
    const pcm24 = decodeWavPcm(wav24.subarray(h24.dataOffset), h24, sample24.length);
    expect(pcm24[0]?.[1]).toBeCloseTo(0.5, 6);
    expect(pcm24[0]?.[2]).toBeCloseTo(-0.5, 6);

    const f32 = Float32Array.from([0, 0.25, -0.75, 1]);
    const wavF32 = encodeWav([f32], 192_000, { bitsPerSample: 32, isFloat: true });
    const hf = parseWavHeader(wavF32);
    expect(hf?.isFloat).toBe(true);
    if (!hf) throw new Error("expected wavF32 header");
    const pcmF32 = decodeWavPcm(wavF32.subarray(hf.dataOffset), hf, f32.length);
    expect(pcmF32[0]?.[2]).toBeCloseTo(-0.75, 6);

    const left = Int32Array.from({ length: 64 }, (_, i) => Math.round(Math.sin(i * 0.3) * 12000));
    const right = Int32Array.from({ length: 64 }, (_, i) => Math.round(Math.cos(i * 0.2) * 9000));
    for (const stereoMode of ["independent", "left-side", "mid-side"] as const) {
      for (const mode of ["verbatim", "fixed1", "lpc2"] as const) {
        const encoded = encodeFlac([left, right], 384_000, {
          bitsPerSample: 16,
          blockSize: 32,
          mode,
          stereoMode,
        });
        const header = parseFlacHeader(encoded);
        if (!header) throw new Error("expected flac header");
        const decoded = decodeFlacFrames(encoded.subarray(header.firstFrameOffset), header, {
          startFrame: 0,
          endFrame: 64,
        });
        expect(decoded.channels).toHaveLength(2);
        for (let i = 0; i < 64; i += 1) {
          expect(decoded.channels[0]?.[i]).toBeCloseTo((left[i] ?? 0) / 32768, 5);
          expect(decoded.channels[1]?.[i]).toBeCloseTo((right[i] ?? 0) / 32768, 5);
        }
      }
    }

    const constant = Int32Array.from({ length: 32 }, () => 16384);
    const encodedConst = encodeFlac([constant], 384_000, {
      bitsPerSample: 16,
      blockSize: 32,
      mode: "constant",
    });
    const constHeader = parseFlacHeader(encodedConst);
    if (!constHeader) throw new Error("expected constant flac header");
    const decodedConst = decodeFlacFrames(
      encodedConst.subarray(constHeader.firstFrameOffset),
      constHeader,
      { startFrame: 0, endFrame: 32 },
    );
    expect(decodedConst.channels[0]?.[15]).toBeCloseTo(0.5, 6);
  });
});

describe("Range requests for long WAV and FLAC recordings", () => {
  it("fetches only header + exact 10 s byte slice for a 60 s 384 kHz WAV", async () => {
    const sampleRate = 384_000;
    const totalSeconds = 60;
    const totalFrames = sampleRate * totalSeconds;
    const blockAlign = 2; // 16-bit mono
    const dataOffset = 44;
    const dataSize = totalFrames * blockAlign;
    const totalFileSize = dataOffset + dataSize;

    const headerBuf = encodeWav([new Int32Array(0)], sampleRate, { bitsPerSample: 16 });
    const hv = new DataView(headerBuf.buffer);
    hv.setUint32(4, totalFileSize - 8, true);
    hv.setUint32(40, dataSize, true);

    const wavHeader = parseWavHeader(headerBuf);
    if (!wavHeader) throw new Error("expected wav header");
    const range = wavByteRangeForFrames(wavHeader, sampleRate * 20, sampleRate * 30);
    expect(range.startByte).toBe(dataOffset + sampleRate * 20 * blockAlign);
    expect(range.endByte - range.startByte + 1).toBe(sampleRate * 10 * blockAlign);

    const requestedRanges: string[] = [];
    const fetchImpl: typeof fetch = async (_input, init) => {
      const hdr = new Headers(init?.headers).get("range") ?? "";
      requestedRanges.push(hdr);
      const match = /^bytes=(\d+)-(\d+)$/.exec(hdr);
      if (!match?.[1] || !match[2]) throw new Error(`unexpected range: ${hdr}`);
      const start = Number(match[1]);
      const end = Number(match[2]);
      if (start === 0) {
        const body = new Uint8Array(end - start + 1);
        body.set(headerBuf, 0);
        return new Response(body, {
          status: 206,
          headers: {
            "Content-Type": "audio/wav",
            "Content-Range": `bytes ${start}-${end}/${totalFileSize}`,
          },
        });
      }
      // Fill requested window with a 40 kHz sine wave at -8 dBFS.
      const framesInSlice = (end - start + 1) / blockAlign;
      const body = new Uint8Array(end - start + 1);
      const view = new DataView(body.buffer);
      const amp = 10 ** (-8 / 20);
      for (let i = 0; i < framesInSlice; i += 1) {
        const sample = Math.round(amp * Math.sin((2 * Math.PI * 40_000 * i) / sampleRate) * 32767);
        view.setInt16(i * 2, sample, true);
      }
      return new Response(body, {
        status: 206,
        headers: {
          "Content-Type": "audio/wav",
          "Content-Range": `bytes ${start}-${end}/${totalFileSize}`,
        },
      });
    };

    const decoded = await fetchAndDecodeWindow("/api/v1/recordings/r1/audio?stream=raw", {
      focusS: 25,
      fetchImpl,
    });
    expect(requestedRanges).toHaveLength(2);
    expect(requestedRanges[0]).toMatch(/^bytes=0-/);
    expect(requestedRanges[1]).toBe(`bytes=${range.startByte}-${range.endByte}`);
    expect(decoded.window.startS).toBe(20);
    expect(decoded.window.endS).toBe(30);
    expect(decoded.expandedSampleRateHz).toBe(38_400);
    expect(decoded.channels[0]?.length).toBe(sampleRate * 10);
    expect(
      toneDbfs(decoded.channels[0]?.subarray(0, 19_200) ?? new Float32Array(0), 38_400, 4_000),
    ).toBeCloseTo(-8, 0.5);
  });

  it("uses SEEKTABLE Range requests for FLAC and falls back without Range", async () => {
    const sampleRate = 100_000; // > 96 kHz; 12 s = 1,200,000 samples (small & fast in unit test)
    const totalFrames = 12 * sampleRate;
    // Put a 20 kHz tone only in seconds [6, 12) so we prove we decoded the right slice!
    const pcm = new Int32Array(totalFrames);
    const amp = 10 ** (-8 / 20);
    for (let i = 6 * sampleRate; i < totalFrames; i += 1) {
      pcm[i] = Math.round(amp * Math.sin((2 * Math.PI * 20_000 * i) / sampleRate) * 32767);
    }
    const flac = encodeFlac([pcm], sampleRate, {
      bitsPerSample: 16,
      blockSize: 4096,
      mode: "fixed1",
      includeSeekTable: true,
    });
    const header = parseFlacHeader(flac);
    if (!header) throw new Error("expected flac header");
    const planned = flacByteRangeForFrames(header, flac.length, 2 * sampleRate, 12 * sampleRate);
    expect(planned.startByte).toBeGreaterThan(header.firstFrameOffset);

    const { fetchImpl, ranges } = rangeFetch(flac, "audio/flac", { supportRange: true });
    const decoded = await fetchAndDecodeWindow("/api/v1/recordings/r2/audio?stream=raw", {
      focusS: 10,
      fetchImpl,
    });
    expect(ranges.length).toBeGreaterThanOrEqual(2);
    expect(decoded.window.startS).toBe(2);
    expect(decoded.window.endS).toBe(12);
    expect(decoded.expandedSampleRateHz).toBe(10_000);
    // Offset 5 s inside [2, 12) is real time 7 s, where the 20 kHz tone plays (-> 2 kHz).
    const tail = decoded.channels[0]?.subarray(5 * sampleRate, 5 * sampleRate + 10_000);
    expect(toneDbfs(tail ?? new Float32Array(0), 10_000, 2_000)).toBeCloseTo(-8, 0.5);

    // Server without Range support (200 OK) still decodes the exact 10 s window.
    const { fetchImpl: noRangeFetch } = rangeFetch(flac, "audio/flac", { supportRange: false });
    const fallbackDecoded = await fetchAndDecodeWindow("/api/v1/recordings/r2/audio?stream=raw", {
      focusS: 10,
      fetchImpl: noRangeFetch,
    });
    expect(fallbackDecoded.window.startS).toBe(2);
    expect(fallbackDecoded.window.endS).toBe(12);
    expect(fallbackDecoded.channels[0]?.length).toBe(10 * sampleRate);
  });

  it("probes WAV and FLAC headers from a small Range prefix", async () => {
    const flac = encodeFlac([new Int32Array(1024)], 384_000, { blockSize: 1024, mode: "constant" });
    const { fetchImpl, ranges } = rangeFetch(flac, "audio/flac");
    const probed = await probeAudioHeader("/api/v1/detections/d1/clip", { fetchImpl });
    expect(probed?.sampleRate).toBe(384_000);
    expect(probed?.format).toBe("flac");
    expect(ranges[0]).toBe("bytes=0-4095");
  });

  it("refuses oversized 200 OK fallback responses without reading the whole body (L1)", async () => {
    let bodyRead = false;
    const fetchImpl: typeof fetch = async () =>
      ({
        ok: true,
        status: 200,
        headers: new Headers({
          "Content-Type": "audio/wav",
          "Content-Length": String(500_000_000),
        }),
        body: {
          cancel: async () => {},
        },
        arrayBuffer: async () => {
          bodyRead = true;
          return new ArrayBuffer(0);
        },
      }) as unknown as Response;

    await expect(
      fetchAndDecodeWindow("/api/v1/recordings/huge/audio?stream=raw", { fetchImpl }),
    ).rejects.toThrow(/memory limit|Range/i);
    expect(bodyRead).toBe(false);

    // Also refuse an unbounded chunked 200 OK stream (no Content-Length) once it exceeds the cap.
    let chunksPulled = 0;
    let streamCancelled = false;
    const chunkedFetch: typeof fetch = async () =>
      ({
        ok: true,
        status: 200,
        headers: new Headers({ "Content-Type": "audio/wav" }),
        body: {
          getReader: () => ({
            read: async () => {
              chunksPulled += 1;
              return { done: false, value: new Uint8Array(4 * 1024 * 1024) };
            },
            cancel: async () => {
              streamCancelled = true;
            },
          }),
        },
      }) as unknown as Response;

    await expect(
      fetchAndDecodeWindow("/api/v1/recordings/chunked/audio?stream=raw", {
        fetchImpl: chunkedFetch,
      }),
    ).rejects.toThrow(/memory limit|Range/i);
    expect(streamCancelled).toBe(true);
    expect(chunksPulled).toBeLessThanOrEqual(6);
  });

  it("never returns silent leading zeros when a FLAC slice starts after startFrame (L2)", async () => {
    const sampleRate = 100_000;
    const blockSize = 1024;
    const totalFrames = blockSize * 8;
    // Constant non-zero signal (+0.5) so any silent zero padding at the head is unmistakable.
    const pcm = new Int32Array(totalFrames).fill(16384);
    const flac = encodeFlac([pcm], sampleRate, {
      bitsPerSample: 16,
      blockSize,
      mode: "constant",
      includeSeekTable: true,
    });
    const header = parseFlacHeader(flac);
    if (!header) throw new Error("expected flac header");

    // 1. Direct decode on a partial slice starting at frame 4 while asking for startFrame = 0.
    const fourthSeek = header.seekTable[4];
    if (!fourthSeek) throw new Error("expected 5th seekpoint");
    const lateSlice = flac.subarray(header.firstFrameOffset + fourthSeek.streamOffset);
    const partial = decodeFlacFrames(lateSlice, header, {
      startFrame: 0,
      endFrame: totalFrames,
      isPartialSlice: true,
    });
    expect(partial.firstDecodedFrame).toBe(4 * blockSize);
    expect(partial.channels[0]?.[0]).toBeCloseTo(0.5, 5);
    expect(partial.channels[0]?.length).toBe(4 * blockSize);

    // 2. fetchAndDecodeWindow when Range responses always start after window.startFrame:
    //    must either shift window.startFrame to the decoded start (no leading zeros) or throw.
    const lateOffset = header.firstFrameOffset + fourthSeek.streamOffset;
    const corruptFlac = new Uint8Array(flac);
    // Zero out frames 0..3 bytes after header so even stepping back cannot decode before frame 4.
    corruptFlac.fill(0, header.firstFrameOffset, lateOffset);
    const { fetchImpl } = rangeFetch(corruptFlac, "audio/flac", { supportRange: true });
    const decoded = await fetchAndDecodeWindow("/api/v1/recordings/late/audio?stream=raw", {
      focusS: 0,
      fetchImpl,
    });
    expect(decoded.window.startFrame).toBe(4 * blockSize);
    expect(decoded.channels[0]?.[0]).toBeCloseTo(0.5, 5);
  });
});

describe("time expansion message catalogues (en and de)", () => {
  const en = JSON.parse(
    readFileSync(new URL("../../../messages/en.json", import.meta.url), "utf8"),
  ) as Record<string, string>;
  const de = JSON.parse(
    readFileSync(new URL("../../../messages/de.json", import.meta.url), "utf8"),
  ) as Record<string, string>;

  const REQUIRED_KEYS = [
    "time_expansion_error",
    "time_expansion_heading",
    "time_expansion_label",
    "time_expansion_loading",
    "time_expansion_pause",
    "time_expansion_play",
    "time_expansion_position",
    "time_expansion_position_value",
    "time_expansion_stop",
    "time_expansion_window",
    "time_expansion_window_position",
    "time_expansion_window_slice",
  ];

  it("defines every time_expansion_* key in English and German with matching placeholders", () => {
    const placeholders = (text: string) => [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
    for (const key of REQUIRED_KEYS) {
      expect(en[key], `missing en.${key}`).toBeTruthy();
      expect(de[key], `missing de.${key}`).toBeTruthy();
      expect(placeholders(de[key] ?? "")).toEqual(placeholders(en[key] ?? ""));
    }
    expect(en.time_expansion_window).toBe("{real} s, played as {expanded} s");
    expect(de.time_expansion_window).toBe("{real} s, abgespielt als {expanded} s");
  });
});
