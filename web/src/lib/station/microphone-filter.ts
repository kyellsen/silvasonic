// URL state and API mapping for the Station › Microphones connection and
// enrollment filters (`GET /microphones?connection_state=...&enrollment_state=...`).
import { oneOf, put } from "#lib/api/address.ts";
import type { Schemas } from "#lib/api/client.ts";
import type { Params } from "#lib/range/range.ts";

export const CONNECTION_FILTERS = ["all", "connected", "disconnected"] as const;
export type ConnectionFilter = (typeof CONNECTION_FILTERS)[number];

export const ENROLLMENT_FILTERS = ["all", "pending", "enrolled", "ignored"] as const;
export type EnrollmentFilter = (typeof ENROLLMENT_FILTERS)[number];

/** Reads the connection filter from URL params; anything unknown is `"all"`. */
export function connectionFilterOf(params: Params): ConnectionFilter {
  return oneOf(CONNECTION_FILTERS, params.get("connection"), "all");
}

/** Writes the connection filter into URL params (omitting `"all"`), keeping all other params. */
export function withConnectionFilter(params: Params, filter: ConnectionFilter): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "connection", filter === "all" ? null : filter);
  return next;
}

/** Maps the UI choice to the API's `connection_state` query parameter, or undefined for all. */
export function connectionStateParam(
  filter: ConnectionFilter,
): Schemas["ConnectionState"] | undefined {
  return filter === "all" ? undefined : filter;
}

/**
 * Shows the connection filter when the station knows more than one microphone,
 * or while a non-default URL filter is active so the user can always clear it.
 */
export function shouldShowConnectionFilter(totalCount: number, active: ConnectionFilter): boolean {
  return totalCount > 1 || active !== "all";
}

/** Reads the enrollment filter from URL params; anything unknown is `"all"`. */
export function enrollmentFilterOf(params: Params): EnrollmentFilter {
  return oneOf(ENROLLMENT_FILTERS, params.get("enrollment"), "all");
}

/** Writes the enrollment filter into URL params (omitting `"all"`), keeping all other params. */
export function withEnrollmentFilter(params: Params, filter: EnrollmentFilter): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "enrollment", filter === "all" ? null : filter);
  return next;
}

/** Maps the UI choice to the API's `enrollment_state` query parameter, or undefined for all. */
export function enrollmentStateParam(
  filter: EnrollmentFilter,
): Schemas["EnrollmentState"] | undefined {
  return filter === "all" ? undefined : filter;
}

/**
 * Shows the enrollment filter only when at least one known microphone is not
 * enrolled (`pending` or `ignored`), or while a non-default URL filter is
 * active so the user can always clear it.
 */
export function shouldShowEnrollmentFilter(
  microphones: readonly Pick<Schemas["Microphone"], "enrollment_state">[],
  active: EnrollmentFilter,
): boolean {
  return active !== "all" || microphones.some((mic) => mic.enrollment_state !== "enrolled");
}
