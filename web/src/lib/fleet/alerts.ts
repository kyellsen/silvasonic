// Fleet alert history helpers (fleet-openapi.yaml, `GET /alerts`, `FleetAlert`):
// URL state for `?alerts=`, mapping to the API's `state` query parameter,
// resolution labels (`params.resolution`), duration, dropped-report count, and
// row tone so active alerts stay prominent while resolved ones read as history.
import { oneOf, put } from "#lib/api/address.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import { formatNumber } from "#lib/format/number.ts";
import type { Tone } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import type { Params } from "#lib/range/range.ts";
import { alertDetail } from "#lib/shell/alerts.ts";

type FleetAlert = FleetSchemas["FleetAlert"];

/** Page size asked of `GET /alerts` on each request, matching the app's other lists. */
export const ALERT_PAGE_LIMIT = 50;

/** Alert filter choices shown in the Console; `"active"` stays the default view. */
export const FLEET_ALERT_FILTERS = ["active", "all", "resolved"] as const;
export type FleetAlertFilter = (typeof FLEET_ALERT_FILTERS)[number];

/** Reads the alert filter from URL params; anything unknown falls back to `"active"`. */
export function alertFilterOf(params: Params): FleetAlertFilter {
  return oneOf(FLEET_ALERT_FILTERS, params.get("alerts"), "active");
}

/** Writes the alert filter into URL params (omitting the default `"active"`), keeping all other params. */
export function withAlertFilter(params: Params, filter: FleetAlertFilter): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "alerts", filter === "active" ? null : filter);
  return next;
}

/** Maps the UI choice to `listFleetAlerts`'s `state` query parameter (omitted for all alerts). */
export function alertStateParam(
  filter: FleetAlertFilter,
): FleetSchemas["AlertState"][] | undefined {
  switch (filter) {
    case "active":
      return ["active"];
    case "resolved":
      return ["resolved"];
    case "all":
      return undefined;
  }
}

/** Localized label for a fleet alert filter option. */
export function fleetAlertFilterLabel(filter: FleetAlertFilter): string {
  switch (filter) {
    case "active":
      return m.fc_alerts_filter_active();
    case "all":
      return m.fc_alerts_filter_all();
    case "resolved":
      return m.fc_alerts_filter_resolved();
  }
}

/**
 * Whether the fleet alerts panel should keep polling (every 30 s and on tab
 * return): active alerts poll while on page 1; resolved and all-alerts history
 * views poll only until an initial read succeeds, so an unreachable server
 * recovers automatically while loaded history never jumps under the reader.
 */
export function shouldPollAlerts(
  filter: FleetAlertFilter,
  stateKind: QueryState<unknown>["kind"],
  paged: boolean,
): boolean {
  if (paged || stateKind === "unavailable") return false;
  if (filter === "active") return true;
  return stateKind !== "ok";
}

/** Whether a fleet alert has resolved. */
export function isAlertResolved(alert: FleetAlert): boolean {
  return (
    alert.state === "resolved" ||
    (typeof alert.resolved_at === "string" && alert.resolved_at.trim() !== "")
  );
}

/** Dot tone for a fleet alert: severity colour while active, neutral once resolved. */
export function alertTone(alert: FleetAlert): Tone {
  if (isAlertResolved(alert)) return "neutral";
  if (alert.severity === "critical") return "danger";
  if (alert.severity === "warning") return "warning";
  return "neutral";
}

const ALERT_RESOLUTIONS: Record<string, () => string> = {
  reported: () => m.fc_alert_resolution_reported(),
  recording: () => m.fc_alert_resolution_recording(),
  not_expected: () => m.fc_alert_resolution_not_expected(),
  cleared: () => m.fc_alert_resolution_cleared(),
  retired: () => m.fc_alert_resolution_retired(),
};

/**
 * Plain-language label for `params.resolution` on a resolved fleet alert.
 * Unknown non-empty strings pass through as open-enum values; missing values return null.
 */
export function alertResolutionLabel(resolution: unknown): string | null {
  if (typeof resolution !== "string") return null;
  const trimmed = resolution.trim();
  if (trimmed === "") return null;
  return ALERT_RESOLUTIONS[trimmed]?.() ?? trimmed;
}

/**
 * Duration of a resolved alert in seconds, taken strictly from the server's
 * `params.duration_s` (which excludes any resolve hold). Returns null whenever
 * the server omits it (e.g. `not_expected`, where duration cannot be measured).
 */
export function alertDurationSeconds(alert: FleetAlert): number | null {
  const fromParams = alert.params.duration_s;
  if (typeof fromParams === "number" && Number.isFinite(fromParams) && fromParams >= 0) {
    return Math.round(fromParams);
  }
  return null;
}

/**
 * Count of reports dropped during a resolved silence (`params.dropped_count`),
 * or null when absent or zero.
 */
export function alertDroppedCount(alert: FleetAlert): number | null {
  const value = alert.params.dropped_count;
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return null;
  return Math.round(value);
}

/** Localized phrase for a positive count of dropped reports on a resolved alert. */
export function formatAlertDroppedReports(count: number, locale: string): string {
  if (count === 1) return m.fc_alert_dropped_reports_one();
  return m.fc_alert_dropped_reports({ count: formatNumber(count, locale) });
}

/**
 * Localized notice when an alert belongs to a station whose alerts are shown
 * in the Console but not sent out (`prepared` on the bench, `delivered` on the
 * way; ADR-0057 §2.7). Null for field, retired, or unknown lifecycles.
 */
export function alertNotSentNote(lifecycle: string | null | undefined): string | null {
  if (lifecycle === "prepared") return m.fc_alert_not_sent_bench();
  if (lifecycle === "delivered") return m.fc_alert_not_sent_delivered();
  return null;
}

/**
 * Detail text for a fleet alert row. Omits the active "last report X ago" line
 * on resolved `station.silent` alerts (whose start and end times are shown instead)
 * while delegating every other alert to the shared `alertDetail`.
 */
export function fleetAlertDetail(
  alert: FleetAlert,
  microphoneName: (id: string) => string | null,
  locale: string,
  now: Date = new Date(),
): string | null {
  if (alert.code === "station.silent" && isAlertResolved(alert)) return null;
  return alertDetail(alert, microphoneName, locale, now);
}
