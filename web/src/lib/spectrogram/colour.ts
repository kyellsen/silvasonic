// The colours of a spectrogram. The station sends an intensity map
// (`GET /recordings/{id}/spectrogram`): an 8-bit grey value per cell that
// stands for a level, 0 for −120 dBFS or quieter and 255 for 0 dBFS. The app
// colours it with the colour scale of the design tokens and says which
// levels the ends of the scale stand for.

/** The level in dBFS a grey value stands for (the contract's mapping, inverted). */
export function greyToDbfs(grey: number): number {
  return (grey / 255) * 120 - 120;
}

function channels(hex: string): [number, number, number] {
  const value = Number.parseInt(hex.replace("#", ""), 16);
  return [(value >> 16) & 255, (value >> 8) & 255, value & 255];
}

/**
 * A colour scale as 256 RGBA entries, lowest value first. The scale fades in
 * over its first eighth, so that what is at or below the low end shows the
 * card behind it.
 */
export function ramp(colours: readonly string[]): Uint8ClampedArray {
  const stops = colours.map(channels);
  const table = new Uint8ClampedArray(256 * 4);
  const last = stops.length - 1;
  for (let index = 0; index < 256; index += 1) {
    const at = (index / 255) * last;
    const from = stops[Math.floor(at)] ?? [0, 0, 0];
    const to = stops[Math.min(last, Math.floor(at) + 1)] ?? from;
    const share = at - Math.floor(at);
    for (let channel = 0; channel < 3; channel += 1) {
      table[index * 4 + channel] =
        (from[channel] ?? 0) + ((to[channel] ?? 0) - (from[channel] ?? 0)) * share;
    }
    table[index * 4 + 3] = Math.min(255, index * 8);
  }
  return table;
}

/** The grey values the ends of the colour scale stand for. */
export interface Levels {
  low: number;
  high: number;
}

/** The least spread of the scale, in grey values (about 10 dB): a silent image stays flat. */
const MIN_SPREAD = 21;

/**
 * The levels of an image that give its content the whole scale: the median
 * (the noise floor fills most of a spectrogram) to the loudest thousandth.
 * `pixels` is RGBA as a canvas hands it out; the red channel is the grey value.
 */
export function levelsOf(pixels: Uint8ClampedArray): Levels {
  const histogram = new Uint32Array(256);
  const count = pixels.length / 4;
  for (let offset = 0; offset < pixels.length; offset += 4) {
    histogram[pixels[offset] ?? 0] = (histogram[pixels[offset] ?? 0] ?? 0) + 1;
  }
  const at = (share: number): number => {
    let seen = 0;
    for (let grey = 0; grey < 256; grey += 1) {
      seen += histogram[grey] ?? 0;
      if (seen >= share * count) return grey;
    }
    return 255;
  };
  const low = at(0.5);
  const high = Math.max(at(0.999), Math.min(255, low + MIN_SPREAD));
  return { low, high };
}

/** Replaces the grey values of an RGBA image by the colours of a scale, in place. */
export function colourise(
  pixels: Uint8ClampedArray,
  table: Uint8ClampedArray,
  levels: Levels,
): void {
  const spread = Math.max(1, levels.high - levels.low);
  for (let offset = 0; offset < pixels.length; offset += 4) {
    const share = ((pixels[offset] ?? 0) - levels.low) / spread;
    const index = Math.round(Math.min(1, Math.max(0, share)) * 255) * 4;
    pixels[offset] = table[index] ?? 0;
    pixels[offset + 1] = table[index + 1] ?? 0;
    pixels[offset + 2] = table[index + 2] ?? 0;
    pixels[offset + 3] = table[index + 3] ?? 0;
  }
}

/** The top frequency a bat spectrogram needs (the contract's hint), in Hz. */
export const BAT_TOP_HZ = 150_000;

/**
 * The top edge of the image for a stream: its Nyquist frequency, cut at the
 * top of the bat range for a microphone that records far above it.
 */
export function topFrequency(sampleRateHz: number): number {
  return Math.min(sampleRateHz / 2, BAT_TOP_HZ);
}

/** Evenly spaced ticks from `min` to `max`, both included. */
export function ticks(min: number, max: number, count: number): number[] {
  return Array.from({ length: count }, (_, index) => min + ((max - min) * index) / (count - 1));
}
