// Operational state of each *Now* tile on the Overview: one pure mapping per
// tile from its API query state, never inventing client-side thresholds.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import type { Tone } from "#lib/labels.ts";

/** Visual state of an operational tile on the Overview. */
export type TileState = "ok" | "warning" | "critical" | "unknown" | "neutral";

/** Maps a tile state to the tone of `StateDot`. */
export function tileStateTone(state: TileState): Tone | "unknown" {
  switch (state) {
    case "ok":
      return "success";
    case "warning":
      return "warning";
    case "critical":
      return "danger";
    case "neutral":
      return "neutral";
    case "unknown":
      return "unknown";
  }
}

/**
 * Recording tile state from `GET /station/status`:
 * - critical when microphones are expected and none records,
 * - warning when fewer record than expected,
 * - ok when all expected microphones record,
 * - neutral when no microphone is expected and none records,
 * - unknown when live status is missing, failing or stale.
 */
export function recordingTileState(query: QueryState<Schemas["StationStatus"]>): TileState {
  if (query.kind !== "ok" || query.stale) return "unknown";
  const { recording_count, expected_count } = query.data.recording;
  if (expected_count <= 0) return recording_count > 0 ? "ok" : "neutral";
  if (recording_count <= 0) return "critical";
  if (recording_count < expected_count) return "warning";
  return "ok";
}

/**
 * Storage tile state from `GET /storage`'s `retention_level`:
 * - normal -> ok,
 * - warning -> warning,
 * - critical / emergency -> critical,
 * - unknown open-enum values and non-ok or stale queries -> unknown.
 */
export function storageTileState(query: QueryState<Schemas["Storage"]>): TileState {
  if (query.kind !== "ok" || query.stale) return "unknown";
  switch (query.data.retention_level) {
    case "normal":
      return "ok";
    case "warning":
      return "warning";
    case "critical":
    case "emergency":
      return "critical";
    default:
      return "unknown";
  }
}

/**
 * Upload tile state from `GET /sync`:
 * - failing -> critical,
 * - uploading -> ok,
 * - idle with empty queue (`pending_count === 0` and `target_state === "set"`) -> ok,
 * - idle with waiting files (no API backlog severity), waiting_for_window,
 *   disabled, unconfigured, or idle with `target_state` off/no_target -> neutral,
 * - idle with missing/invalid count on a set target, unknown open-enum states,
 *   and non-ok or stale queries -> unknown.
 */
export function uploadTileState(query: QueryState<Schemas["SyncStatus"]>): TileState {
  if (query.kind !== "ok" || query.stale) return "unknown";
  const { state, pending_count, target_state } = query.data;
  switch (state) {
    case "failing":
      return "critical";
    case "uploading":
      return "ok";
    case "idle":
      if (target_state === "set" && pending_count === 0) return "ok";
      if (pending_count !== null && pending_count > 0) return "neutral";
      if (target_state === "off" || target_state === "no_target") return "neutral";
      return "unknown";
    case "disabled":
    case "unconfigured":
    case "waiting_for_window":
      return "neutral";
    default:
      return "unknown";
  }
}
