// Removing a station from the fleet server (`DELETE /stations/{station_id}`,
// `x-required-role: admin`): access gating reusing the app's existing
// `canPerform("admin", ...)` rule, typed-name confirmation matching, refusal
// wording (`403`, `404`, `409`), and the one-shot confirmation banner for `/stations`.
import { type ApiResult, call, type Schemas } from "#lib/api/client.ts";
import { fleetApi } from "#lib/api/fleet.ts";
import { canPerform, isAuthActive } from "#lib/auth/roles.ts";
import { m } from "#lib/paraglide/messages.js";
import { fleetProblemText } from "./words.ts";

/**
 * Whether the current viewer may remove a station (`DELETE /stations/{station_id}`).
 * Reuses the app's existing `canPerform("admin", ...)` check without inventing a new
 * role rule, and requires a loaded session whenever authentication is active.
 */
export function canRemoveStation(
  session: Schemas["Session"] | null,
  info: Schemas["Info"] | null,
): boolean {
  return canPerform("admin", session, info) && (!isAuthActive(info) || session !== null);
}

/**
 * Whether the typed confirmation matches the station's name (case-sensitive,
 * tolerating accidental leading or trailing whitespace).
 */
export function matchesStationName(typed: string, stationName: string): boolean {
  const expected = stationName.trim();
  if (expected.length === 0) return false;
  return typed.trim() === expected;
}

/**
 * Maps a failed `DELETE /stations/{station_id}` result into the Console's
 * localized refusal wording (branching strictly on `problem.code` and
 * `problem.status`, falling back to `fleetProblemText`, and never exposing raw
 * server `problem.detail`). Returns null for a successful response.
 */
export function removeStationError(result: ApiResult<unknown>): string | null {
  if (result.kind === "ok") return null;
  if (result.kind === "unreachable") {
    return m.fu_fleet_unreachable_no_retry();
  }
  const { problem } = result;
  if (problem.code === "csrf_rejected") return m.fleet_error_csrf_rejected();
  if (problem.code === "writes_disabled") return m.fc_remove_error_writes_disabled();
  if (problem.code === "forbidden" || problem.status === 403) return m.fleet_error_forbidden();
  if (problem.code === "not_found" || problem.status === 404) return m.fc_remove_error_not_found();
  if (problem.code === "conflict" || problem.status === 409) return m.fc_remove_error_conflict();
  return fleetProblemText(problem);
}

/** Calls `DELETE /stations/{station_id}` through the Fleet API client. */
export function deleteFleetStation(
  stationId: string,
  client: Pick<typeof fleetApi, "DELETE"> = fleetApi,
): Promise<ApiResult<unknown>> {
  return call(
    client.DELETE("/stations/{station_id}", {
      params: { path: { station_id: stationId } },
    }),
  );
}

let pendingRemovedName: string | null = null;

/** Stores the removed station's name for one confirmation banner on `/stations`. */
export function recordRemovedStation(stationName: string): void {
  pendingRemovedName = stationName;
}

/** Reads and clears the pending removed-station notice, or returns null. */
export function consumeRemovedStation(): string | null {
  const name = pendingRemovedName;
  pendingRemovedName = null;
  return name;
}
