// The status dot of a station: from its live status alone, so that the
// Station app's header and the Console's list of stations judge alike.
import type { Schemas } from "#lib/api/client.ts";

/**
 * The status dot of the header (web_interface_shell.md §2). `unknown`: the
 * station does not report live status; `stale`: it reported, but could not be
 * read again, so its last state is not claimed for the present.
 */
export type Dot = "ok" | "degraded" | "error" | "unknown" | "stale";

/**
 * The dot for a live status: green while every expected microphone records,
 * none is missing and the clock is synchronised; amber when a microphone is
 * missing, fewer record than expected, or the clock is not synchronised; red
 * when expected microphones do not record (or an older station without
 * `missing_count` expects none and records nothing).
 */
export function dotOf(status: Schemas["StationStatus"] | null): Dot {
  if (!status) return "unknown";
  const { recording_count, expected_count, missing_count } = status.recording;
  if (recording_count === 0 && (expected_count > 0 || missing_count === undefined)) {
    return "error";
  }
  if (
    recording_count < expected_count ||
    (missing_count ?? 0) > 0 ||
    status.clock.synced === false ||
    (expected_count === 0 && recording_count === 0)
  ) {
    return "degraded";
  }
  return "ok";
}
