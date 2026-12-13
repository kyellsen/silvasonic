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

export interface RemoveError {
  message: string;
  detail: string | null;
}

/**
 * Maps a failed `DELETE /stations/{station_id}` result into a calm, specific
 * refusal message (branching strictly on `problem.code` and `problem.status`,
 * never parsing `problem.detail`). Returns null for a successful response.
 */
export function removeStationError(result: ApiResult<unknown>): RemoveError | null {
  if (result.kind === "ok") return null;
  if (result.kind === "unreachable") {
    return { message: m.fleet_unreachable(), detail: null };
  }
  const { problem } = result;
  const rawDetail = problem.detail?.trim() ?? "";
  const detail = rawDetail !== "" && rawDetail !== problem.title ? rawDetail : null;

  if (problem.code === "csrf_rejected") {
    return { message: m.fleet_error_csrf_rejected(), detail };
  }
  if (problem.code === "writes_disabled") {
    return { message: m.fc_remove_error_writes_disabled(), detail };
  }
  if (problem.code === "forbidden" || problem.status === 403) {
    return { message: m.fleet_error_forbidden(), detail };
  }
  if (problem.code === "not_found" || problem.status === 404) {
    return { message: m.fc_remove_error_not_found(), detail };
  }
  if (problem.code === "conflict" || problem.status === 409) {
    return { message: m.fc_remove_error_conflict(), detail };
  }
  return { message: fleetProblemText(problem), detail };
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
