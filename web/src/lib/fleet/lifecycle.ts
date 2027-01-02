// Advancing a station's lifecycle (`PATCH /stations/{station_id}`):
// admin gating reusing `canRemoveStation` (`canPerform("admin", ...)`),
// non-blocking delivery advisories for bench stations, API call, and refusal
// wording reusing `removeStationError` / `fleetProblemText`.
import { type ApiResult, call, type Schemas } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import { m } from "#lib/paraglide/messages.js";
import { canRemoveStation, removeStationError } from "./remove.ts";
import { missingMicrophonesCount } from "./stations.ts";

type FleetStation = FleetSchemas["FleetStation"];
export type LifecycleTarget = FleetSchemas["StationLifecycleUpdate"]["lifecycle"];

export type DeliveryWarning =
  | { kind: "never_reported" }
  | { kind: "microphone_missing"; count: number }
  | { kind: "microphones_not_recording"; recording: number; expected: number }
  | { kind: "none_recording" }
  | { kind: "microphones_unknown" }
  | { kind: "open_critical_alert"; count: number };

/** Whether the current viewer may mark a `prepared` station as delivered. */
export function canDeliverStation(
  station: Pick<FleetStation, "lifecycle">,
  session: Schemas["Session"] | null,
  info: Schemas["Info"] | null,
): boolean {
  return station.lifecycle === "prepared" && canRemoveStation(session, info);
}

/** Whether the current viewer may retire a station (any non-retired lifecycle, admin only). */
export function canRetireStation(
  station: Pick<FleetStation, "lifecycle">,
  session: Schemas["Session"] | null,
  info: Schemas["Info"] | null,
): boolean {
  return station.lifecycle !== "retired" && canRemoveStation(session, info);
}

/**
 * Checks what speaks against marking a bench station as delivered, without
 * forbidding the action: never reported, not all expected microphones
 * recording, or an open critical alert.
 */
export function deliveryWarnings(station: FleetStation): DeliveryWarning[] {
  const warnings: DeliveryWarning[] = [];
  if (station.first_report_at === null || station.report === null) {
    warnings.push({ kind: "never_reported" });
  } else {
    const missing = missingMicrophonesCount(station);
    if (missing > 0) {
      warnings.push({ kind: "microphone_missing", count: missing });
    }
    const rec = station.report.status?.recording;
    if (rec) {
      const hasMissingField =
        typeof rec.missing_count === "number" && Number.isFinite(rec.missing_count);
      if (!hasMissingField) {
        if (rec.recording_count < rec.expected_count) {
          warnings.push({
            kind: "microphones_not_recording",
            recording: rec.recording_count,
            expected: rec.expected_count,
          });
        }
      } else {
        const enrolledTotal = station.report.microphones
          ? station.report.microphones.filter(
              (mic) => mic.enrollment_state === "enrolled" && mic.enabled,
            ).length
          : 0;
        const effectiveExpected = Math.max(rec.expected_count, enrolledTotal);
        if (rec.recording_count < effectiveExpected) {
          warnings.push({
            kind: "microphones_not_recording",
            recording: rec.recording_count,
            expected: effectiveExpected,
          });
        } else if (rec.recording_count === 0 && effectiveExpected === 0 && missing === 0) {
          const listsNoMicrophones =
            Array.isArray(station.report.microphones) && station.report.microphones.length === 0;
          if (!listsNoMicrophones) {
            warnings.push({ kind: "none_recording" });
          }
        }
      }
    } else if (station.report.microphones) {
      const expected = station.report.microphones.filter(
        (mic) => mic.enrollment_state === "enrolled" && mic.enabled,
      );
      const recording = expected.filter((mic) => mic.recording.state === "recording").length;
      if (recording < expected.length) {
        warnings.push({
          kind: "microphones_not_recording",
          recording,
          expected: expected.length,
        });
      }
    } else if (missing === 0) {
      warnings.push({ kind: "microphones_unknown" });
    }
  }
  if (station.alerts.critical_count > 0) {
    warnings.push({ kind: "open_critical_alert", count: station.alerts.critical_count });
  }
  return warnings;
}

/** Localized wording for one delivery advisory. */
export function deliveryWarningText(warning: DeliveryWarning): string {
  switch (warning.kind) {
    case "never_reported":
      return m.fc_deliver_warn_never_reported();
    case "microphone_missing":
      return warning.count === 1
        ? m.fc_deliver_warn_microphone_missing_one()
        : m.fc_deliver_warn_microphone_missing({ count: warning.count });
    case "microphones_not_recording":
      return m.fc_deliver_warn_microphones({
        recording: warning.recording,
        expected: warning.expected,
      });
    case "none_recording":
      return m.fc_deliver_warn_none_recording();
    case "microphones_unknown":
      return m.fc_deliver_warn_microphones_unknown();
    case "open_critical_alert":
      return warning.count === 1
        ? m.fc_deliver_warn_critical_alerts_one()
        : m.fc_deliver_warn_critical_alerts({ count: warning.count });
  }
}

/**
 * Notice shown on `/stations/<id>` while `station.report` is null, distinguishing
 * a retired station (whose reports are refused for good) from one waiting for its
 * first report. Returns null once a report exists.
 */
export function unreportedDetailNotice(
  station: Pick<FleetStation, "lifecycle" | "report">,
): string | null {
  if (station.report !== null) return null;
  return station.lifecycle === "retired"
    ? m.fc_detail_retired_unreported_text()
    : m.fc_detail_not_reported_text();
}

/** Whether a station may receive new station tokens in the Console (`retired` is forbidden). */
export function canCreateStationToken(station: Pick<FleetStation, "lifecycle">): boolean {
  return station.lifecycle !== "retired";
}

/**
 * Maps a failed `PATCH /stations/{station_id}` result into the Console's
 * localized refusal wording, handling lifecycle-specific 409 codes and
 * delegating 403, 404, `writes_disabled`, unreachable, and fallback wording
 * to `removeStationError` / `fleetProblemText`.
 */
export function lifecycleActionError(
  result: ApiResult<unknown>,
  target: LifecycleTarget,
): string | null {
  if (result.kind === "ok") return null;
  if (result.kind === "problem") {
    const { problem } = result;
    if (problem.code === "station_recently_reported") {
      return m.fc_deliver_error_recently_reported();
    }
    if (problem.code === "station_retired") {
      return m.fc_lifecycle_error_retired();
    }
    if (
      problem.code === "invalid_transition" ||
      problem.code === "conflict" ||
      problem.status === 409
    ) {
      return target === "delivered" ? m.fc_deliver_error_conflict() : m.fc_retire_error_conflict();
    }
  }
  return removeStationError(result);
}

/** Calls `PATCH /stations/{station_id}` to set `delivered` or `retired`. */
export function updateFleetStationLifecycle(
  stationId: string,
  lifecycle: LifecycleTarget,
  client: Pick<typeof fleetApi, "PATCH"> = fleetApi,
): Promise<ApiResult<FleetStation>> {
  return call(
    client.PATCH("/stations/{station_id}", {
      params: { path: { station_id: stationId } },
      body: { lifecycle },
    }),
  );
}
