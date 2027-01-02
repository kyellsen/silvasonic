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
 * - warning when fewer record than expected or any expected microphone is missing,
 * - ok when all expected microphones record and none is missing,
 * - neutral when no microphone is expected, none is missing and none records,
 * - unknown when live status is missing, failing or stale.
 */
export function recordingTileState(query: QueryState<Schemas["StationStatus"]>): TileState {
  if (query.kind !== "ok" || query.stale) return "unknown";
  const { recording_count, expected_count, missing_count = 0 } = query.data.recording;
  if (expected_count <= 0) {
    if (missing_count > 0) return "warning";
    return recording_count > 0 ? "ok" : "neutral";
  }
  if (recording_count <= 0) return "critical";
  if (recording_count < expected_count || missing_count > 0) return "warning";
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

/** Active alerts whose code belongs to analysis (`analysis.*`), when fresh. */
export function activeAnalysisAlerts(query?: QueryState<Schemas["AlertPage"]>): Schemas["Alert"][] {
  if (query?.kind !== "ok" || query.stale) return [];
  return query.data.items.filter(
    (alert) => alert.state === "active" && alert.code.startsWith("analysis."),
  );
}

function isModuleOff(module: Schemas["Module"]): boolean {
  return (
    !module.enabled ||
    !module.available ||
    module.state === "disabled" ||
    module.state === "unavailable"
  );
}

/**
 * Analysis tile state from what the API already reports about analysis
 * (`StationStatus.components` with `kind === "analysis"`, active `analysis.*`
 * alerts from `GET /alerts`, and optionally `GET /modules` when `components`
 * lists no analyzer) — never inventing a `pending_count` threshold:
 * - critical when any analysis component is `failed` or an active `analysis.*`
 *   alert has severity `critical`,
 * - warning when any active `analysis.*` alert has severity `warning`
 *   (`analysis.lagging`, `analysis.stalled`, `analysis.failing`, …) or an
 *   analysis component is `starting`,
 * - unknown when `status` is non-ok or stale, or an analysis component reports
 *   `unknown` or an unrecognized open-enum state,
 * - neutral when every analysis component (or module) is switched off,
 * - ok when at least one analysis component is `running` or `idle` with none
 *   of the problems above.
 */
export function analysisTileState(
  statusQuery: QueryState<Schemas["StationStatus"]>,
  alertsQuery?: QueryState<Schemas["AlertPage"]>,
  modulesQuery?: QueryState<Schemas["ModulePage"]>,
): TileState {
  if (statusQuery.kind !== "ok" || statusQuery.stale) return "unknown";
  const components = statusQuery.data.components.filter(
    (component) => component.kind === "analysis",
  );
  const alerts = activeAnalysisAlerts(alertsQuery);

  if (
    components.some((component) => component.state === "failed") ||
    alerts.some((alert) => alert.severity === "critical")
  ) {
    return "critical";
  }
  if (
    alerts.some((alert) => alert.severity === "warning") ||
    components.some((component) => component.state === "starting")
  ) {
    return "warning";
  }
  if (
    components.some(
      (component) =>
        component.state !== "running" &&
        component.state !== "idle" &&
        component.state !== "stopped",
    )
  ) {
    return "unknown";
  }
  if (components.length > 0) {
    return components.every((component) => component.state === "stopped") ? "neutral" : "ok";
  }
  if (modulesQuery?.kind === "ok" && !modulesQuery.stale) {
    const modules = modulesQuery.data.items.filter((module) => module.category === "analysis");
    if (modules.some((module) => module.enabled && module.state === "failed")) return "critical";
    if (modules.some((module) => module.enabled && module.state === "starting")) return "warning";
    if (
      modules.some(
        (module) => module.enabled && (module.state === "running" || module.state === "idle"),
      )
    ) {
      return "ok";
    }
    if (modules.length > 0 && modules.every(isModuleOff)) return "neutral";
    if (modules.length === 0 && statusQuery.data.analysis.pending_count === 0) return "neutral";
    return "unknown";
  }
  return "unknown";
}
