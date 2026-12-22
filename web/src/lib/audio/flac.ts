// Pure-TypeScript RFC 9639 FLAC metadata parser, Range seek planner, and
// lossless frame decoder for browser time expansion (zero resampling, zero
// external dependencies, works on HTTP and HTTPS in every browser).

export interface FlacSeekPoint {
  readonly sampleNumber: number;
  readonly streamOffset: number;
  readonly frameSamples: number;
}

export interface FlacHeader {
  readonly format: "flac";
  readonly sampleRate: number;
  readonly channels: number;
  readonly bitsPerSample: number;
  readonly totalSamples: number;
  readonly durationS: number;
  readonly minBlockSize: number;
  readonly maxBlockSize: number;
  readonly minFrameSize: number;
  readonly maxFrameSize: number;
  readonly seekTable: readonly FlacSeekPoint[];
  readonly firstFrameOffset: number;
  readonly metadataComplete: boolean;
  readonly nextMetadataOffset: number;
}

export interface DecodedFlacSlice {
  readonly channels: Float32Array[];
  readonly firstDecodedFrame: number | null;
  readonly lastDecodedFrame: number | null;
  readonly sampleRate: number;
}

const SAMPLE_RATE_TABLE: Readonly<Record<number, number>> = {
  1: 88_200,
  2: 176_400,
  3: 192_000,
  4: 8_000,
  5: 16_000,
  6: 22_050,
  7: 24_000,
  8: 32_000,
  9: 44_100,
  10: 48_000,
  11: 96_000,
};

const SAMPLE_SIZE_TABLE: Readonly<Record<number, number>> = {
  1: 8,
  2: 12,
  4: 16,
  5: 20,
  6: 24,
  7: 32,
};

// Precomputed CRC-8 (poly 0x07) and CRC-16 (poly 0x8005) lookup tables (RFC 9639 §9.1.8, §9.3).
const CRC8_TABLE = new Uint8Array(256);
for (let i = 0; i < 256; i += 1) {
  let c = i;
  for (let b = 0; b < 8; b += 1) {
    c = (c & 0x80) !== 0 ? ((c << 1) ^ 0x07) & 0xff : (c << 1) & 0xff;
  }
  CRC8_TABLE[i] = c;
}

const CRC16_TABLE = new Uint16Array(256);
for (let i = 0; i < 256; i += 1) {
  let c = i << 8;
  for (let b = 0; b < 8; b += 1) {
    c = (c & 0x8000) !== 0 ? ((c << 1) ^ 0x8005) & 0xffff : (c << 1) & 0xffff;
  }
  CRC16_TABLE[i] = c;
}

function computeCrc8(bytes: Uint8Array, start: number, end: number): number {
  let crc = 0;
  for (let i = start; i < end; i += 1) {
    crc = CRC8_TABLE[(crc ^ (bytes[i] ?? 0)) & 0xff] ?? 0;
  }
  return crc;
}

function computeCrc16(bytes: Uint8Array, start: number, end: number): number {
  let crc = 0;
  for (let i = start; i < end; i += 1) {
    crc = ((crc << 8) ^ (CRC16_TABLE[((crc >>> 8) ^ (bytes[i] ?? 0)) & 0xff] ?? 0)) & 0xffff;
  }
  return crc;
}

/** Exact-precision bit reader over a `Uint8Array` (safe up to 53-bit integers). */
class BitReader {
  readonly bytes: Uint8Array;
  bytePos: number;
  bitPos = 0;

  constructor(bytes: Uint8Array, startByte = 0) {
    this.bytes = bytes;
    this.bytePos = startByte;
  }

  get remainingBits(): number {
    return (this.bytes.length - this.bytePos) * 8 - this.bitPos;
  }

  readUnsigned(count: number): number {
    if (count === 0) return 0;
    if (count > this.remainingBits) {
      throw new Error("Unexpected end of FLAC bitstream.");
    }
    let result = 0;
    let left = count;
    while (left > 0) {
      const avail = 8 - this.bitPos;
      const take = Math.min(left, avail);
      const byte = this.bytes[this.bytePos] ?? 0;
      const shift = avail - take;
      const mask = (1 << take) - 1;
      const chunk = (byte >>> shift) & mask;
      result = result * (1 << take) + chunk;
      this.bitPos += take;
      if (this.bitPos === 8) {
        this.bitPos = 0;
        this.bytePos += 1;
      }
      left -= take;
    }
    return result;
  }

  readSigned(count: number): number {
    const raw = this.readUnsigned(count);
    const signBit = 2 ** (count - 1);
    return raw >= signBit ? raw - signBit * 2 : raw;
  }

  /** Counts zero bits until the terminating `1` bit. */
  readUnary(): number {
    let zeros = 0;
    while (this.bytePos < this.bytes.length) {
      const byte = this.bytes[this.bytePos] ?? 0;
      const avail = 8 - this.bitPos;
      const masked = byte & ((1 << avail) - 1);
      if (masked === 0) {
        zeros += avail;
        this.bitPos = 0;
        this.bytePos += 1;
        continue;
      }
      const leading = Math.clz32(masked) - (32 - avail);
      zeros += leading;
      this.bitPos += leading + 1;
      if (this.bitPos === 8) {
        this.bitPos = 0;
        this.bytePos += 1;
      }
      return zeros;
    }
    throw new Error("Unexpected end of FLAC unary code.");
  }

  /** Reads RFC 9639 UTF-8-like coded frame or sample number (1 to 7 bytes). */
  readUtf8Number(): number {
    const b0 = this.readUnsigned(8);
    if ((b0 & 0x80) === 0) return b0;
    let totalBytes = 0;
    if ((b0 & 0xe0) === 0xc0) totalBytes = 2;
    else if ((b0 & 0xf0) === 0xe0) totalBytes = 3;
    else if ((b0 & 0xf8) === 0xf0) totalBytes = 4;
    else if ((b0 & 0xfc) === 0xf8) totalBytes = 5;
    else if ((b0 & 0xfe) === 0xfc) totalBytes = 6;
    else if (b0 === 0xfe) totalBytes = 7;
    else throw new Error("Invalid UTF-8 coded number in FLAC frame header.");

    let value = totalBytes === 7 ? 0 : b0 & ((1 << (7 - totalBytes)) - 1);
    for (let i = 1; i < totalBytes; i += 1) {
      const next = this.readUnsigned(8);
      if ((next & 0xc0) !== 0x80) {
        throw new Error("Invalid continuation byte in FLAC frame header.");
      }
      value = value * 64 + (next & 0x3f);
    }
    return value;
  }

  alignToByte(): void {
    if (this.bitPos !== 0) {
      this.bitPos = 0;
      this.bytePos += 1;
    }
  }
}

/** Whether `bytes` begins with the `"fLaC"` magic signature. */
export function isFlacSignature(bytes: Uint8Array): boolean {
  return (
    bytes.length >= 4 &&
    bytes[0] === 0x66 &&
    bytes[1] === 0x4c &&
    bytes[2] === 0x61 &&
    bytes[3] === 0x43
  );
}

/**
 * Parses FLAC `STREAMINFO` (always the first metadata block, bytes 4..41) and
 * any subsequent metadata blocks present in `bytes` (including `SEEKTABLE`).
 * Returns `null` if `bytes` does not start with a complete `fLaC` + `STREAMINFO`.
 */
export function parseFlacHeader(bytes: Uint8Array): FlacHeader | null {
  if (!isFlacSignature(bytes) || bytes.length < 42) return null;

  const firstHeader = bytes[4] ?? 0;
  const firstIsLast = (firstHeader & 0x80) !== 0;
  const firstType = firstHeader & 0x7f;
  const firstLength = ((bytes[5] ?? 0) << 16) | ((bytes[6] ?? 0) << 8) | (bytes[7] ?? 0);
  if (firstType !== 0 || firstLength !== 34) return null;

  const si = new BitReader(bytes, 8);
  const minBlockSize = si.readUnsigned(16);
  const maxBlockSize = si.readUnsigned(16);
  const minFrameSize = si.readUnsigned(24);
  const maxFrameSize = si.readUnsigned(24);
  const sampleRate = si.readUnsigned(20);
  const channels = si.readUnsigned(3) + 1;
  const bitsPerSample = si.readUnsigned(5) + 1;
  const totalSamplesHi = si.readUnsigned(4);
  const totalSamplesLo = si.readUnsigned(32);
  const totalSamples = totalSamplesHi * 0x100000000 + totalSamplesLo;

  if (sampleRate < 1 || channels < 1 || bitsPerSample < 4) return null;

  const seekTable: FlacSeekPoint[] = [];
  let pos = 8 + firstLength;
  let isLast = firstIsLast;
  let metadataComplete = isLast;

  while (!isLast) {
    if (pos + 4 > bytes.length) {
      metadataComplete = false;
      break;
    }
    const hdr = bytes[pos] ?? 0;
    isLast = (hdr & 0x80) !== 0;
    const blockType = hdr & 0x7f;
    const blockLen =
      ((bytes[pos + 1] ?? 0) << 16) | ((bytes[pos + 2] ?? 0) << 8) | (bytes[pos + 3] ?? 0);
    const bodyStart = pos + 4;
    const bodyEnd = bodyStart + blockLen;
    if (bodyEnd > bytes.length) {
      metadataComplete = false;
      break;
    }
    if (blockType === 3 && blockLen >= 18) {
      const view = new DataView(bytes.buffer, bytes.byteOffset + bodyStart, blockLen);
      const count = Math.floor(blockLen / 18);
      for (let i = 0; i < count; i += 1) {
        const sampleNum = view.getBigUint64(i * 18, false);
        if (sampleNum === 0xffffffffffffffffn) continue; // placeholder seekpoint
        const offset = view.getBigUint64(i * 18 + 8, false);
        const frameSamples = view.getUint16(i * 18 + 16, false);
        seekTable.push({
          sampleNumber: Number(sampleNum),
          streamOffset: Number(offset),
          frameSamples,
        });
      }
    }
    pos = bodyEnd;
    if (isLast) metadataComplete = true;
  }

  return {
    format: "flac",
    sampleRate,
    channels,
    bitsPerSample,
    totalSamples,
    durationS: totalSamples > 0 ? totalSamples / sampleRate : 0,
    minBlockSize,
    maxBlockSize,
    minFrameSize,
    maxFrameSize,
    seekTable,
    firstFrameOffset: pos,
    metadataComplete,
    nextMetadataOffset: pos,
  };
}

/**
 * Computes an inclusive byte range `[startByte, endByte]` covering frames
 * `[startFrame, endFrame)`. Uses the FLAC `SEEKTABLE` when present, otherwise
 * a conservative proportional byte window around the estimated frame offset.
 */
export function flacByteRangeForFrames(
  header: FlacHeader,
  totalBytes: number,
  startFrame: number,
  endFrame: number,
): { startByte: number; endByte: number } {
  const audioStart = header.firstFrameOffset;
  const maxByte = Math.max(audioStart, totalBytes - 1);
  if (totalBytes <= audioStart) {
    return { startByte: audioStart, endByte: maxByte };
  }

  if (header.seekTable.length > 0) {
    let startOffset = 0;
    let endOffset = totalBytes - audioStart;
    for (const point of header.seekTable) {
      if (point.sampleNumber <= startFrame) {
        startOffset = point.streamOffset;
      }
      if (point.sampleNumber >= endFrame) {
        // Include an extra block margin after `endFrame` so its frame is whole.
        endOffset = point.streamOffset;
        break;
      }
    }
    const startByte = Math.min(maxByte, audioStart + startOffset);
    const extraMargin = Math.max(header.maxFrameSize * 2, 65_536);
    const endByte = Math.min(maxByte, audioStart + endOffset + extraMargin);
    return { startByte, endByte };
  }

  if (header.totalSamples > 0) {
    const audioBytes = Math.max(1, totalBytes - audioStart);
    const bytesPerSample = audioBytes / header.totalSamples;
    const estimatedStart = Math.floor(startFrame * bytesPerSample);
    const estimatedEnd = Math.ceil(endFrame * bytesPerSample);
    const windowBytes = Math.max(estimatedEnd - estimatedStart, 65_536);
    const pad = Math.max(262_144, Math.ceil(windowBytes * 0.2));
    const startByte = Math.max(
      audioStart,
      audioStart + estimatedStart - (startFrame > 0 ? pad : 0),
    );
    const endByte = Math.min(maxByte, audioStart + estimatedEnd + pad);
    return { startByte, endByte };
  }

  return { startByte: audioStart, endByte: maxByte };
}

function decodeResiduals(
  reader: BitReader,
  blockSize: number,
  predictorOrder: number,
  out: Int32Array,
): void {
  const codingMethod = reader.readUnsigned(2);
  if (codingMethod !== 0 && codingMethod !== 1) {
    throw new Error(`Unsupported FLAC residual coding method: ${codingMethod}`);
  }
  const paramBits = codingMethod === 0 ? 4 : 5;
  const escapeCode = codingMethod === 0 ? 15 : 31;
  const partitionOrder = reader.readUnsigned(4);
  const numPartitions = 1 << partitionOrder;
  const partitionSize = blockSize >>> partitionOrder;
  if (partitionSize * numPartitions !== blockSize) {
    throw new Error("FLAC block size is not divisible by partition count.");
  }

  let sampleIdx = predictorOrder;
  for (let p = 0; p < numPartitions; p += 1) {
    const count = p === 0 ? partitionSize - predictorOrder : partitionSize;
    if (count < 0) throw new Error("Invalid FLAC residual partition size.");
    const param = reader.readUnsigned(paramBits);
    if (param === escapeCode) {
      const rawBits = reader.readUnsigned(5);
      if (rawBits === 0) {
        for (let i = 0; i < count; i += 1) {
          out[sampleIdx] = 0;
          sampleIdx += 1;
        }
      } else {
        for (let i = 0; i < count; i += 1) {
          out[sampleIdx] = reader.readSigned(rawBits);
          sampleIdx += 1;
        }
      }
    } else {
      const scale = 2 ** param;
      for (let i = 0; i < count; i += 1) {
        const q = reader.readUnary();
        const r = param > 0 ? reader.readUnsigned(param) : 0;
        const u = q * scale + r;
        out[sampleIdx] = u % 2 === 1 ? -((u + 1) / 2) : u / 2;
        sampleIdx += 1;
      }
    }
  }
}

function decodeSubframe(
  reader: BitReader,
  blockSize: number,
  bitsPerSample: number,
  out: Int32Array,
): void {
  const pad = reader.readUnsigned(1);
  if (pad !== 0) throw new Error("Invalid FLAC subframe padding bit.");
  const typeCode = reader.readUnsigned(6);
  let wastedBits = 0;
  if (reader.readUnsigned(1) === 1) {
    wastedBits = reader.readUnary() + 1;
  }
  const bps = bitsPerSample - wastedBits;
  if (bps < 1) throw new Error("Invalid FLAC subframe bit depth.");

  if (typeCode === 0) {
    // CONSTANT
    const value = reader.readSigned(bps);
    out.fill(value, 0, blockSize);
  } else if (typeCode === 1) {
    // VERBATIM
    for (let i = 0; i < blockSize; i += 1) {
      out[i] = reader.readSigned(bps);
    }
  } else if (typeCode >= 8 && typeCode <= 12) {
    // FIXED predictor (orders 0..4)
    const order = typeCode - 8;
    if (order > blockSize) throw new Error("FLAC FIXED order exceeds block size.");
    for (let i = 0; i < order; i += 1) {
      out[i] = reader.readSigned(bps);
    }
    decodeResiduals(reader, blockSize, order, out);
    if (order === 1) {
      for (let i = 1; i < blockSize; i += 1) {
        out[i] = (out[i] ?? 0) + (out[i - 1] ?? 0);
      }
    } else if (order === 2) {
      for (let i = 2; i < blockSize; i += 1) {
        out[i] = (out[i] ?? 0) + 2 * (out[i - 1] ?? 0) - (out[i - 2] ?? 0);
      }
    } else if (order === 3) {
      for (let i = 3; i < blockSize; i += 1) {
        out[i] = (out[i] ?? 0) + 3 * (out[i - 1] ?? 0) - 3 * (out[i - 2] ?? 0) + (out[i - 3] ?? 0);
      }
    } else if (order === 4) {
      for (let i = 4; i < blockSize; i += 1) {
        out[i] =
          (out[i] ?? 0) +
          4 * (out[i - 1] ?? 0) -
          6 * (out[i - 2] ?? 0) +
          4 * (out[i - 3] ?? 0) -
          (out[i - 4] ?? 0);
      }
    }
  } else if (typeCode >= 32) {
    // LPC predictor (orders 1..32)
    const order = (typeCode & 31) + 1;
    if (order > blockSize) throw new Error("FLAC LPC order exceeds block size.");
    for (let i = 0; i < order; i += 1) {
      out[i] = reader.readSigned(bps);
    }
    const precision = reader.readUnsigned(4) + 1;
    if (precision === 16) throw new Error("Reserved FLAC LPC coefficient precision.");
    const shift = reader.readSigned(5);
    const coefs = new Int32Array(order);
    for (let i = 0; i < order; i += 1) {
      coefs[i] = reader.readSigned(precision);
    }
    decodeResiduals(reader, blockSize, order, out);
    if (bps <= 24) {
      const divisor = shift >= 0 ? 2 ** shift : 1;
      const multiplier = shift < 0 ? 2 ** -shift : 1;
      for (let i = order; i < blockSize; i += 1) {
        let sum = 0;
        for (let j = 0; j < order; j += 1) {
          sum += (coefs[j] ?? 0) * (out[i - j - 1] ?? 0);
        }
        const predicted = shift >= 0 ? Math.floor(sum / divisor) : sum * multiplier;
        out[i] = (out[i] ?? 0) + predicted;
      }
    } else {
      const shiftBig = BigInt(shift);
      for (let i = order; i < blockSize; i += 1) {
        let sum = 0n;
        for (let j = 0; j < order; j += 1) {
          sum += BigInt(coefs[j] ?? 0) * BigInt(out[i - j - 1] ?? 0);
        }
        const predicted = shift >= 0 ? Number(sum >> shiftBig) : Number(sum << -shiftBig);
        out[i] = (out[i] ?? 0) + predicted;
      }
    }
  } else {
    throw new Error(`Reserved FLAC subframe type: ${typeCode}`);
  }

  if (wastedBits > 0) {
    const scale = 2 ** wastedBits;
    for (let i = 0; i < blockSize; i += 1) {
      out[i] = (out[i] ?? 0) * scale;
    }
  }
}

interface DecodedFrame {
  readonly nextOffset: number;
  readonly blockSize: number;
  readonly startSample: number;
  readonly sampleRate: number;
  readonly bitsPerSample: number;
  readonly channels: Int32Array[];
}

function tryDecodeFrame(
  bytes: Uint8Array,
  startOffset: number,
  header: FlacHeader,
  fallbackSampleIndex: number,
  buffers: Int32Array[],
): DecodedFrame | null {
  if (startOffset + 6 > bytes.length) return null;
  if (bytes[startOffset] !== 0xff || ((bytes[startOffset + 1] ?? 0) & 0xfc) !== 0xf8) {
    return null;
  }

  const reader = new BitReader(bytes, startOffset);
  try {
    const sync = reader.readUnsigned(14);
    const reserved0 = reader.readUnsigned(1);
    const variableBlockSize = reader.readUnsigned(1);
    if (sync !== 0x3ffe || reserved0 !== 0) return null;

    const blockSizeCode = reader.readUnsigned(4);
    const sampleRateCode = reader.readUnsigned(4);
    const channelAssignment = reader.readUnsigned(4);
    const sampleSizeCode = reader.readUnsigned(3);
    const reserved1 = reader.readUnsigned(1);
    if (reserved1 !== 0 || blockSizeCode === 0 || sampleRateCode === 15 || sampleSizeCode === 3) {
      return null;
    }

    const numChannels = channelAssignment <= 7 ? channelAssignment + 1 : 2;
    if (channelAssignment > 10 || numChannels !== header.channels) return null;

    const bitsPerSample =
      sampleSizeCode === 0 ? header.bitsPerSample : (SAMPLE_SIZE_TABLE[sampleSizeCode] ?? 0);
    if (bitsPerSample === 0 || bitsPerSample !== header.bitsPerSample) return null;

    const codedNumber = reader.readUtf8Number();

    let blockSize = 0;
    if (blockSizeCode === 1) blockSize = 192;
    else if (blockSizeCode >= 2 && blockSizeCode <= 5) blockSize = 576 << (blockSizeCode - 2);
    else if (blockSizeCode === 6) blockSize = reader.readUnsigned(8) + 1;
    else if (blockSizeCode === 7) blockSize = reader.readUnsigned(16) + 1;
    else blockSize = 256 << (blockSizeCode - 8);
    if (blockSize < 1 || (header.maxBlockSize > 0 && blockSize > header.maxBlockSize)) {
      return null;
    }

    let sampleRate = 0;
    if (sampleRateCode === 0) sampleRate = header.sampleRate;
    else if (sampleRateCode <= 11) sampleRate = SAMPLE_RATE_TABLE[sampleRateCode] ?? 0;
    else if (sampleRateCode === 12) sampleRate = reader.readUnsigned(8) * 1000;
    else if (sampleRateCode === 13) sampleRate = reader.readUnsigned(16);
    else sampleRate = reader.readUnsigned(16) * 10;
    if (sampleRate !== header.sampleRate) return null;

    const headerEndOffset = reader.bytePos;
    const expectedCrc8 = reader.readUnsigned(8);
    if (computeCrc8(bytes, startOffset, headerEndOffset) !== expectedCrc8) return null;

    // Ensure reusable channel buffers are large enough.
    for (let c = 0; c < numChannels; c += 1) {
      const existing = buffers[c];
      if (!existing || existing.length < blockSize) {
        buffers[c] = new Int32Array(blockSize);
      }
    }

    for (let c = 0; c < numChannels; c += 1) {
      const isSide =
        (channelAssignment === 8 && c === 1) ||
        (channelAssignment === 9 && c === 0) ||
        (channelAssignment === 10 && c === 1);
      const subBps = isSide ? bitsPerSample + 1 : bitsPerSample;
      const target = buffers[c];
      if (!target) return null;
      decodeSubframe(reader, blockSize, subBps, target);
    }

    reader.alignToByte();
    const frameBodyEnd = reader.bytePos;
    const expectedCrc16 = reader.readUnsigned(16);
    if (computeCrc16(bytes, startOffset, frameBodyEnd) !== expectedCrc16) return null;

    // Undo stereo decorrelation (RFC 9639 §9.1.3).
    if (channelAssignment === 8) {
      // left-side: right = left - side
      const left = buffers[0];
      const side = buffers[1];
      if (left && side) {
        for (let i = 0; i < blockSize; i += 1) {
          side[i] = (left[i] ?? 0) - (side[i] ?? 0);
        }
      }
    } else if (channelAssignment === 9) {
      // right-side: left = right + side
      const side = buffers[0];
      const right = buffers[1];
      if (side && right) {
        for (let i = 0; i < blockSize; i += 1) {
          side[i] = (side[i] ?? 0) + (right[i] ?? 0);
        }
      }
    } else if (channelAssignment === 10) {
      // mid-side
      const mid = buffers[0];
      const side = buffers[1];
      if (mid && side) {
        for (let i = 0; i < blockSize; i += 1) {
          const s = side[i] ?? 0;
          const m = (mid[i] ?? 0) * 2 + (s & 1);
          mid[i] = Math.floor((m + s) / 2);
          side[i] = Math.floor((m - s) / 2);
        }
      }
    }

    let startSample = fallbackSampleIndex;
    if (variableBlockSize === 1) {
      startSample = codedNumber;
    } else if (header.minBlockSize > 0 && header.minBlockSize === header.maxBlockSize) {
      startSample = codedNumber * header.minBlockSize;
    }

    return {
      nextOffset: reader.bytePos,
      blockSize,
      startSample,
      sampleRate,
      bitsPerSample,
      channels: buffers,
    };
  } catch {
    return null;
  }
}

/**
 * Decodes FLAC frames from `bytes` (starting at frame data or mid-stream after a
 * `Range` seek) and copies only the requested `[startFrame, endFrame)` slice
 * into `Float32Array` channels normalized to `[-1, 1]`.
 */
export function decodeFlacFrames(
  bytes: Uint8Array,
  header: FlacHeader,
  options: { startFrame?: number; endFrame?: number; isPartialSlice?: boolean } = {},
): DecodedFlacSlice {
  const startFrame = Math.max(0, Math.floor(options.startFrame ?? 0));
  const targetEnd = Math.max(
    startFrame,
    Math.ceil(options.endFrame ?? (header.totalSamples > 0 ? header.totalSamples : startFrame)),
  );
  const requestedLen = Math.max(0, targetEnd - startFrame);
  const scale = 1 / 2 ** (header.bitsPerSample - 1);

  const scratch = Array.from(
    { length: header.channels },
    () => new Int32Array(header.maxBlockSize || 4096),
  );
  const out =
    requestedLen > 0
      ? Array.from({ length: header.channels }, () => new Float32Array(requestedLen))
      : null;
  const dynamicChunks: Float32Array[][] = Array.from({ length: header.channels }, () => []);

  let offset = 0;
  let runningSample = 0;
  let firstDecodedFrame: number | null = null;
  let lastDecodedFrame: number | null = null;

  while (offset + 6 <= bytes.length) {
    if (bytes[offset] !== 0xff || ((bytes[offset + 1] ?? 0) & 0xfc) !== 0xf8) {
      offset += 1;
      continue;
    }

    const frame = tryDecodeFrame(bytes, offset, header, runningSample, scratch);
    if (!frame) {
      offset += 1;
      continue;
    }

    offset = frame.nextOffset;
    const frameStart = frame.startSample;
    const frameEnd = frameStart + frame.blockSize;
    runningSample = frameEnd;

    if (firstDecodedFrame === null) firstDecodedFrame = frameStart;
    lastDecodedFrame = frameEnd;

    if (out) {
      if (frameEnd <= startFrame) continue;
      if (frameStart >= targetEnd) break;
      const copyStart = Math.max(frameStart, startFrame);
      const copyEnd = Math.min(frameEnd, targetEnd);
      const srcOffset = copyStart - frameStart;
      const dstOffset = copyStart - startFrame;
      const count = copyEnd - copyStart;
      for (let c = 0; c < header.channels; c += 1) {
        const src = frame.channels[c];
        const dst = out[c];
        if (!src || !dst) continue;
        for (let i = 0; i < count; i += 1) {
          dst[dstOffset + i] = (src[srcOffset + i] ?? 0) * scale;
        }
      }
      if (frameEnd >= targetEnd) break;
    } else {
      for (let c = 0; c < header.channels; c += 1) {
        const src = frame.channels[c];
        if (!src) continue;
        const chunk = new Float32Array(frame.blockSize);
        for (let i = 0; i < frame.blockSize; i += 1) {
          chunk[i] = (src[i] ?? 0) * scale;
        }
        dynamicChunks[c]?.push(chunk);
      }
    }
  }

  if (out) {
    // Trim both leading and trailing unpopulated regions so a late mid-stream
    // sync or early EOF never emits silent zeros as audio.
    if (firstDecodedFrame === null || lastDecodedFrame === null) {
      return {
        channels: out.map(() => new Float32Array(0)),
        firstDecodedFrame,
        lastDecodedFrame,
        sampleRate: header.sampleRate,
      };
    }
    const actualStart = Math.max(startFrame, firstDecodedFrame);
    const actualEnd = Math.min(targetEnd, lastDecodedFrame);
    if (actualEnd <= actualStart) {
      return {
        channels: out.map(() => new Float32Array(0)),
        firstDecodedFrame,
        lastDecodedFrame,
        sampleRate: header.sampleRate,
      };
    }
    const leadTrim = actualStart - startFrame;
    const endOffset = actualEnd - startFrame;
    const channels =
      leadTrim === 0 && endOffset === requestedLen
        ? out
        : out.map((ch) => ch.subarray(leadTrim, endOffset));
    return {
      channels,
      firstDecodedFrame,
      lastDecodedFrame,
      sampleRate: header.sampleRate,
    };
  }

  const channels = dynamicChunks.map((chunks) => {
    const total = chunks.reduce((sum, part) => sum + part.length, 0);
    const merged = new Float32Array(total);
    let pos = 0;
    for (const part of chunks) {
      merged.set(part, pos);
      pos += part.length;
    }
    return merged;
  });
  return {
    channels,
    firstDecodedFrame,
    lastDecodedFrame,
    sampleRate: header.sampleRate,
  };
}
