// Frequency band presets, validation, query mapping, and detection box
// projection for the recording spectrogram (`GET /recordings/{id}/spectrogram`).
// Pure functions so Vitest verifies every mapping and refusal rule directly.
import type { Schemas } from "#lib/api/client.ts";
import { stretchesOf } from "#lib/waveform/regions.ts";
import { BAT_TOP_HZ, topFrequency } from "./colour.ts";

/** Recordings above this sample rate carry ultrasound and offer an ultrasonic preset. */
export const ULTRASONIC_SAMPLE_RATE_HZ = 96_000;

/** Lower edge of the ultrasonic (bat) band, matching the API contract hint and BSG-BAT. */
export const ULTRASONIC_MIN_HZ = 9_000;

/** Top edge of the standard audible band (48 kHz Nyquist). */
export const AUDIBLE_TOP_HZ = 24_000;

/** Frequency range of a spectrogram image, in integer Hz (`0 <= minHz < maxHz <= nyquist`). */
export interface FrequencyBand {
  minHz: number;
  maxHz: number;
}

export type PresetId = "full" | "ultrasonic" | "audible";

export interface FrequencyPreset {
  id: PresetId;
  minHz: number;
  maxHz: number;
}

export type BandIssueCode =
  | "not_a_number"
  | "below_zero"
  | "above_nyquist"
  | "lower_not_below_upper";

export type BandValidation =
  | { ok: true; band: FrequencyBand }
  | { ok: false; field: "min" | "max" | "range"; code: BandIssueCode; maxKhz?: number };

/** A detection with explicit frequency bounds, projected onto the time (x) and frequency (y) plane. */
export interface DetectionBox {
  kind: "box";
  id: string;
  detection: Schemas["Detection"];
  leftPct: number;
  widthPct: number;
  topPct: number;
  heightPct: number;
  clippedTop: boolean;
  clippedBottom: boolean;
}

/** A detection without frequency bounds, drawn as a time-span marker at the top edge of the plot. */
export interface DetectionTimeMarker {
  kind: "marker";
  id: string;
  detection: Schemas["Detection"];
  leftPct: number;
  widthPct: number;
}

/** One detection overlay on the spectrogram: a frequency box when bounded, else a top-edge time marker. */
export type DetectionOverlay = DetectionBox | DetectionTimeMarker;

/** Integer Nyquist frequency of a stream (`rate // 2`, matching the Station API). */
export function nyquistOf(sampleRateHz: number): number {
  return Math.max(0, Math.floor(sampleRateHz / 2));
}

/** Default initial band for a stream: 0 Hz up to `topFrequency(sampleRateHz)`. */
export function defaultBand(sampleRateHz: number): FrequencyBand {
  const nyquist = nyquistOf(sampleRateHz);
  return { minHz: 0, maxHz: Math.min(nyquist, Math.floor(topFrequency(sampleRateHz))) };
}

/**
 * Sample-rate-aware frequency band presets:
 * - always Full band (`0` to Nyquist),
 * - for recordings above 96 kHz, also Ultrasonic (`9 kHz` to `min(Nyquist, 150 kHz)`)
 *   and Audible (`0` to `24 kHz`).
 */
export function presetsFor(sampleRateHz: number): FrequencyPreset[] {
  const nyquist = nyquistOf(sampleRateHz);
  if (nyquist <= 0) return [];
  const presets: FrequencyPreset[] = [{ id: "full", minHz: 0, maxHz: nyquist }];
  if (sampleRateHz > ULTRASONIC_SAMPLE_RATE_HZ) {
    presets.push({
      id: "ultrasonic",
      minHz: ULTRASONIC_MIN_HZ,
      maxHz: Math.min(nyquist, BAT_TOP_HZ),
    });
    presets.push({
      id: "audible",
      minHz: 0,
      maxHz: Math.min(nyquist, AUDIBLE_TOP_HZ),
    });
  }
  return presets;
}

/** Matching preset id for `band`, or null for a custom band. */
export function activePresetOf(
  band: FrequencyBand,
  presets: readonly FrequencyPreset[],
): PresetId | null {
  return (
    presets.find((preset) => preset.minHz === band.minHz && preset.maxHz === band.maxHz)?.id ?? null
  );
}

/** Formats Hz as a plain decimal kHz input value (dot decimal, no grouping). */
export function formatKhzInput(hz: number): string {
  const khz = hz / 1000;
  return Number.isInteger(khz) ? String(khz) : String(Number(khz.toFixed(3)));
}

const NUMBER_RE = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/;

/** Parses a kHz input string (accepting `.` or `,` decimal separator); null when unreadable. */
export function parseKhzText(text: string): number | null {
  const normalized = text.trim().replace(",", ".");
  if (!NUMBER_RE.test(normalized)) return null;
  const value = Number(normalized);
  return Number.isFinite(value) ? value : null;
}

/**
 * Validates lower and upper kHz text inputs against `[0, nyquistHz]`.
 * Refuses non-numbers, negatives, values above Nyquist, and `lower >= upper`.
 */
export function validateBandInput(
  minText: string,
  maxText: string,
  nyquistHz: number,
): BandValidation {
  const minKhz = parseKhzText(minText);
  if (minKhz === null) return { ok: false, field: "min", code: "not_a_number" };
  const maxKhz = parseKhzText(maxText);
  if (maxKhz === null) return { ok: false, field: "max", code: "not_a_number" };

  const minHz = Math.round(minKhz * 1000);
  const maxHz = Math.round(maxKhz * 1000);

  if (minHz < 0) return { ok: false, field: "min", code: "below_zero" };
  if (maxHz < 0) return { ok: false, field: "max", code: "below_zero" };
  if (maxHz > nyquistHz) {
    return { ok: false, field: "max", code: "above_nyquist", maxKhz: nyquistHz / 1000 };
  }
  if (minHz > nyquistHz) {
    return { ok: false, field: "min", code: "above_nyquist", maxKhz: nyquistHz / 1000 };
  }
  if (minHz >= maxHz) {
    return { ok: false, field: "range", code: "lower_not_below_upper" };
  }
  return { ok: true, band: { minHz, maxHz } };
}

/**
 * Query parameters for `GET /recordings/{id}/spectrogram`.
 * Omits `min_frequency_hz` at 0 Hz and `max_frequency_hz` at Nyquist (API defaults).
 */
export function bandQueryParams(
  band: FrequencyBand,
  nyquistHz: number,
): { min_frequency_hz?: number; max_frequency_hz?: number } {
  return {
    min_frequency_hz: band.minHz > 0 ? band.minHz : undefined,
    max_frequency_hz: band.maxHz < nyquistHz ? band.maxHz : undefined,
  };
}

/** Linear vertical fraction from the top edge (0 at `band.maxHz`, 1 at `band.minHz`). */
export function frequencyToYFraction(freqHz: number, band: FrequencyBand): number {
  return (band.maxHz - freqHz) / (band.maxHz - band.minHz);
}

function readNumber(record: Record<string, unknown> | undefined, key: string): number | null {
  const value = record?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/**
 * Explicit frequency span of a detection in Hz from `detection.details`
 * (`min_frequency_hz`/`max_frequency_hz` or `low_freq_hz`/`high_freq_hz`),
 * or null when the detection carries no per-detection frequency bounds.
 */
export function detectionFrequencyBand(
  detection: Pick<Schemas["Detection"], "details">,
): FrequencyBand | null {
  const details = detection.details;
  const pairs: readonly [string, string][] = [
    ["min_frequency_hz", "max_frequency_hz"],
    ["low_freq_hz", "high_freq_hz"],
  ];
  for (const [lowKey, highKey] of pairs) {
    const low = readNumber(details, lowKey);
    const high = readNumber(details, highKey);
    if (low !== null && high !== null && low >= 0 && high > low) {
      return { minHz: low, maxHz: high };
    }
  }
  return null;
}

/**
 * Projects detections onto the spectrogram's `[0..duration_s] x [band.minHz..band.maxHz]`
 * plane. Detections with explicit frequency bounds become boxes (clipped to `[0%, 100%]`
 * or omitted when completely outside `band`). Detections without frequency bounds become
 * time-span markers at the top edge of the plot, never claiming a frequency extent the
 * analyzer did not report.
 */
export function projectDetectionOverlays(
  detections: readonly Schemas["Detection"][],
  recording: Pick<Schemas["Recording"], "id" | "duration_s">,
  band: FrequencyBand,
): DetectionOverlay[] {
  const duration = recording.duration_s;
  if (!(duration > 0) || !(band.maxHz > band.minHz)) return [];

  const overlays: DetectionOverlay[] = [];
  for (const stretch of stretchesOf(detections, recording)) {
    const leftPct = (stretch.start / duration) * 100;
    const widthPct = ((stretch.end - stretch.start) / duration) * 100;
    const freq = detectionFrequencyBand(stretch.detection);
    if (freq === null) {
      overlays.push({
        kind: "marker",
        id: stretch.id,
        detection: stretch.detection,
        leftPct,
        widthPct,
      });
      continue;
    }
    if (freq.maxHz <= band.minHz || freq.minHz >= band.maxHz) continue;

    const clippedLow = Math.max(freq.minHz, band.minHz);
    const clippedHigh = Math.min(freq.maxHz, band.maxHz);
    const topFraction = frequencyToYFraction(clippedHigh, band);
    const bottomFraction = frequencyToYFraction(clippedLow, band);
    const heightFraction = bottomFraction - topFraction;
    if (!(heightFraction > 0)) continue;

    overlays.push({
      kind: "box",
      id: stretch.id,
      detection: stretch.detection,
      leftPct,
      widthPct,
      topPct: topFraction * 100,
      heightPct: heightFraction * 100,
      clippedTop: freq.maxHz > band.maxHz,
      clippedBottom: freq.minHz < band.minHz,
    });
  }
  return overlays;
}
