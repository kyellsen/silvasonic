// The status dot of a station: from its live status alone, so that the
// Station app's header and the Console's list of stations judge alike.
import type { Schemas } from "#lib/api/client.ts";

/**
 * The status dot of the header (web_interface_shell.md §2). `unknown`: the
 * station does not report live status; `stale`: it reported, but could not be
 * read again, so its last state is not claimed for the present.
 */
export type Dot = "ok" | "degraded" | "error" | "unknown" | "stale";

/** Whether any capture component reports a known microphone as disconnected. */
export function hasDisconnectedCapture(status: Schemas["StationStatus"] | null): boolean {
  return (
    status?.components?.some(
      (component) =>
        component.kind === "capture" && component.message === "microphone_not_connected",
    ) ?? false
  );
}

/**
 * The dot for a live status: green while every expected microphone records,
 * none is missing and the clock is synchronised; amber when a microphone is
 * missing (with none expected yet and no known microphone disconnected), fewer
 * record than expected, or the clock is not synchronised; red when no
 * microphone is recording (including 0 of 0 when no microphone is missing or
 * when a known microphone was disconnected while another is missing).
 */
export function dotOf(status: Schemas["StationStatus"] | null): Dot {
  if (!status) return "unknown";
  const { recording_count, expected_count, missing_count } = status.recording;
  const missing = missing_count ?? 0;
  const solelyMissing = expected_count === 0 && missing > 0 && !hasDisconnectedCapture(status);
  if (recording_count === 0 && !solelyMissing) {
    return "error";
  }
  if (recording_count < expected_count || missing > 0 || status.clock.synced === false) {
    return "degraded";
  }
  return "ok";
}
