// Whether a recording's waveform is drawn, and from what. Wavesurfer reads
// the whole file before it draws, so a file above a size is not read: the
// spectrogram, which the station draws, shows it instead. A recording of no
// length has nothing to draw. The file is decoded at its own rate up to
// 96 kHz, the most both browsers take for an AudioContext; ultrasound above
// that, and above the standard format's 24 kHz, shows only in the spectrogram.
import type { Schemas } from "#lib/api/client.ts";

/** The largest file the page reads to draw a waveform: a few minutes of the standard format. */
export const WAVEFORM_MAX_BYTES = 16_000_000;

/**
 * How long the waveform waits while nothing of its file arrives before it
 * gives up: a slow line that keeps delivering finishes (read.ts).
 */
export const WAVEFORM_STALL_MS = 30_000;

/** The highest decoding rate both browsers take for an AudioContext. */
export const MAX_DECODE_RATE = 96_000;

export type Plan =
  | { kind: "draw"; rate: number; ultrasound: boolean }
  | { kind: "skip"; reason: "too_large" | "no_length" };

/** How the waveform of a recording heard from `src` is drawn, or why it is not. */
export function waveformPlan(recording: Schemas["Recording"], src: string): Plan {
  if (!(recording.duration_s > 0)) return { kind: "skip", reason: "no_length" };
  const file = recording.processed?.audio_url === src ? recording.processed : recording.raw;
  if (file.size_bytes > WAVEFORM_MAX_BYTES) return { kind: "skip", reason: "too_large" };
  const rate = Math.min(MAX_DECODE_RATE, file.sample_rate_hz);
  // What lies above half the drawn rate is not in the waveform.
  return { kind: "draw", rate, ultrasound: recording.raw.sample_rate_hz > rate };
}
