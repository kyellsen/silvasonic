// The audio of a recording, stream by stream (`RecordingFile.available`):
// each stream is available on its own, and `audio_url` is null for one that
// is not. A recording plays the standard (processed) stream where it can,
// else the raw one; with neither it says why: deleted, or found missing.
import type { Schemas } from "#lib/api/client.ts";

/** The file to listen to: the processed stream where it is available, else the raw one, else null. */
export function audioOf(recording: Schemas["Recording"]): string | null {
  const processed = recording.processed?.available ? (recording.processed.audio_url ?? null) : null;
  return processed ?? (recording.raw.available ? (recording.raw.audio_url ?? null) : null);
}

/**
 * Why a recording has no audio to play: `missing` when the station found its
 * file gone or empty (`deletion_reason: missing`, or no stream available
 * though it was never deleted), `deleted` when retention or a person deleted
 * it, and null while a stream can be played.
 */
export function audioGone(recording: Schemas["Recording"]): "deleted" | "missing" | null {
  if (audioOf(recording) !== null) return null;
  if (recording.deletion_reason === "missing" || !recording.deleted_at) return "missing";
  return "deleted";
}
