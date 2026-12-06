// The detections of a recording as stretches of its waveform. A detection
// says where it lies in its recording (`offset_s`) and when it ended; the
// stretch is clamped to the recording, so a detection whose window runs past
// the end of the file still shows where the file has it.
import type { Schemas } from "#lib/api/client.ts";

/** A detection as a stretch of the recording, in seconds from its start. */
export interface Stretch {
  id: string;
  start: number;
  end: number;
  detection: Schemas["Detection"];
}

/** The shortest stretch drawn, in seconds: a detection of no length is still seen. */
export const MIN_STRETCH_S = 0.05;

/** The detections of a recording as stretches of it, in order of their start. */
export function stretchesOf(
  detections: readonly Schemas["Detection"][],
  recording: Pick<Schemas["Recording"], "id" | "duration_s">,
): Stretch[] {
  const duration = recording.duration_s;
  if (!(duration > 0)) return [];
  return detections
    .filter((detection) => detection.recording_id === recording.id)
    .map((detection) => {
      const length = (Date.parse(detection.ended_at) - Date.parse(detection.started_at)) / 1000;
      const shortest = Math.min(MIN_STRETCH_S, duration);
      const start = Math.min(Math.max(0, detection.offset_s), duration - shortest);
      const end = Math.min(duration, start + Math.max(shortest, length || 0));
      return { id: detection.id, start, end, detection };
    })
    .sort((a, b) => a.start - b.start || a.end - b.end);
}

/** A colour of the design tokens with an opacity, as the canvas takes it (`#rrggbbaa`). */
export function withAlpha(hex: string, alpha: number): string {
  const byte = Math.round(Math.min(1, Math.max(0, alpha)) * 255);
  return `${hex.slice(0, 7)}${byte.toString(16).padStart(2, "0")}`;
}

/**
 * A stretch at least `shortest` seconds wide, so that a finger finds it:
 * widened around its middle and kept inside the recording.
 */
export function widened(stretch: Stretch, shortest: number, duration: number): Stretch {
  const width = Math.min(shortest, duration);
  if (stretch.end - stretch.start >= width) return stretch;
  const middle = (stretch.start + stretch.end) / 2;
  const start = Math.min(Math.max(0, middle - width / 2), duration - width);
  return { ...stretch, start, end: start + width };
}
