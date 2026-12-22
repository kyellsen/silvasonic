// Pure-TypeScript RIFF/WAVE header parser and PCM decoder for lossless
// browser time expansion (zero resampling, zero dependencies).

export interface WavHeader {
  readonly format: "wav";
  readonly sampleRate: number;
  readonly channels: number;
  readonly bitsPerSample: number;
  readonly blockAlign: number;
  readonly isFloat: boolean;
  readonly dataOffset: number;
  readonly dataSize: number;
  readonly totalFrames: number;
  readonly durationS: number;
}

const FORMAT_PCM = 1;
const FORMAT_IEEE_FLOAT = 3;
const FORMAT_EXTENSIBLE = 65534;

function ascii4(bytes: Uint8Array, offset: number): string {
  return String.fromCharCode(
    bytes[offset] ?? 0,
    bytes[offset + 1] ?? 0,
    bytes[offset + 2] ?? 0,
    bytes[offset + 3] ?? 0,
  );
}

/** Whether `bytes` begins with a RIFF/WAVE signature. */
export function isWavSignature(bytes: Uint8Array): boolean {
  return bytes.length >= 12 && ascii4(bytes, 0) === "RIFF" && ascii4(bytes, 8) === "WAVE";
}

/**
 * If a probed WAV prefix ended before both `fmt ` and `data` headers were seen,
 * returns the minimum prefix byte count needed to reach the next chunk header,
 * or `null` when the prefix already has enough data (or is not WAV).
 */
export function wavHeaderNeedsMoreBytes(bytes: Uint8Array): number | null {
  if (!isWavSignature(bytes)) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let pos = 12;
  let hasFmt = false;
  while (pos + 8 <= bytes.length) {
    const id = ascii4(bytes, pos);
    const size = view.getUint32(pos + 4, true);
    const bodyStart = pos + 8;
    const paddedNext = bodyStart + size + (size % 2);
    if (id === "fmt ") {
      if (bodyStart + size > bytes.length) return bodyStart + size + 16;
      hasFmt = true;
    } else if (id === "data") {
      return hasFmt ? null : bodyStart + 16;
    }
    if (paddedNext > bytes.length) {
      return paddedNext + 64;
    }
    pos = paddedNext;
  }
  return bytes.length + 4096;
}

/**
 * Parses a RIFF/WAVE header from `bytes`, walking past non-audio metadata
 * chunks (`JUNK`, `LIST`, `fact`, `bext`, etc.). Returns `null` if `bytes`
 * is not a WAV file or does not yet contain both `fmt ` and `data` headers.
 */
export function parseWavHeader(bytes: Uint8Array): WavHeader | null {
  if (!isWavSignature(bytes)) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

  let sampleRate = 0;
  let channels = 0;
  let bitsPerSample = 0;
  let blockAlign = 0;
  let isFloat = false;
  let hasFmt = false;
  let dataOffset = -1;
  let dataSize = 0;

  let pos = 12;
  while (pos + 8 <= bytes.length) {
    const id = ascii4(bytes, pos);
    const size = view.getUint32(pos + 4, true);
    const bodyStart = pos + 8;

    if (id === "fmt ") {
      if (bodyStart + 16 > bytes.length) return null;
      const audioFormat = view.getUint16(bodyStart, true);
      channels = view.getUint16(bodyStart + 2, true);
      sampleRate = view.getUint32(bodyStart + 4, true);
      blockAlign = view.getUint16(bodyStart + 12, true);
      bitsPerSample = view.getUint16(bodyStart + 14, true);

      let effectiveFormat = audioFormat;
      if (audioFormat === FORMAT_EXTENSIBLE) {
        if (size < 40 || bodyStart + 40 > bytes.length) {
          throw new Error("Truncated WAVE_FORMAT_EXTENSIBLE header.");
        }
        effectiveFormat = view.getUint16(bodyStart + 24, true);
      }

      if (effectiveFormat === FORMAT_PCM) {
        isFloat = false;
        if (
          bitsPerSample !== 8 &&
          bitsPerSample !== 16 &&
          bitsPerSample !== 24 &&
          bitsPerSample !== 32
        ) {
          throw new Error(`Unsupported WAV PCM bit depth: ${bitsPerSample}`);
        }
      } else if (effectiveFormat === FORMAT_IEEE_FLOAT) {
        isFloat = true;
        if (bitsPerSample !== 32 && bitsPerSample !== 64) {
          throw new Error(`Unsupported WAV float bit depth: ${bitsPerSample}`);
        }
      } else {
        throw new Error(`Unsupported WAV format code: ${effectiveFormat}`);
      }

      if (channels < 1 || sampleRate < 1 || blockAlign < 1) {
        throw new Error("Invalid WAV format parameters.");
      }
      hasFmt = true;
    } else if (id === "data") {
      dataOffset = bodyStart;
      dataSize = size;
      if (hasFmt) break;
    }

    const next = bodyStart + size + (size % 2);
    if (next <= pos) break;
    pos = next;
  }

  if (!hasFmt || dataOffset < 0) return null;
  const totalFrames = Math.floor(dataSize / blockAlign);
  const durationS = totalFrames / sampleRate;
  return {
    format: "wav",
    sampleRate,
    channels,
    bitsPerSample,
    blockAlign,
    isFloat,
    dataOffset,
    dataSize,
    totalFrames,
    durationS,
  };
}

/** Computes the exact inclusive HTTP `Range` byte bounds for frames `[startFrame, endFrame)`. */
export function wavByteRangeForFrames(
  header: WavHeader,
  startFrame: number,
  endFrame: number,
): { startByte: number; endByte: number } {
  const clampedStart = Math.max(0, Math.min(header.totalFrames, Math.floor(startFrame)));
  const clampedEnd = Math.max(clampedStart, Math.min(header.totalFrames, Math.ceil(endFrame)));
  const startByte = header.dataOffset + clampedStart * header.blockAlign;
  const endByte = Math.max(startByte, header.dataOffset + clampedEnd * header.blockAlign - 1);
  return { startByte, endByte };
}

/**
 * Decodes raw WAV sample bytes (starting at frame 0 of `bytes`) into per-channel
 * `Float32Array` buffers in `[-1, 1]` without any resampling.
 */
export function decodeWavPcm(
  bytes: Uint8Array,
  header: WavHeader,
  maxFrames?: number,
): Float32Array[] {
  const availableFrames = Math.floor(bytes.byteLength / header.blockAlign);
  const frameCount =
    maxFrames === undefined ? availableFrames : Math.min(availableFrames, Math.max(0, maxFrames));
  const out = Array.from({ length: header.channels }, () => new Float32Array(frameCount));
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const bytesPerSample = header.bitsPerSample / 8;

  for (let frame = 0; frame < frameCount; frame += 1) {
    const frameOffset = frame * header.blockAlign;
    for (let ch = 0; ch < header.channels; ch += 1) {
      const pos = frameOffset + ch * bytesPerSample;
      let sample = 0;
      if (header.isFloat) {
        sample =
          header.bitsPerSample === 64 ? view.getFloat64(pos, true) : view.getFloat32(pos, true);
      } else if (header.bitsPerSample === 8) {
        sample = ((bytes[pos] ?? 128) - 128) / 128;
      } else if (header.bitsPerSample === 16) {
        sample = view.getInt16(pos, true) / 32768;
      } else if (header.bitsPerSample === 24) {
        const b0 = bytes[pos] ?? 0;
        const b1 = bytes[pos + 1] ?? 0;
        const b2 = bytes[pos + 2] ?? 0;
        const raw = b0 | (b1 << 8) | (b2 << 16);
        const signed = (raw & 0x800000) !== 0 ? raw | ~0xffffff : raw;
        sample = signed / 8388608;
      } else {
        sample = view.getInt32(pos, true) / 2147483648;
      }
      const target = out[ch];
      if (target) target[frame] = sample;
    }
  }
  return out;
}
