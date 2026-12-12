// URL state and API mapping for the Station › Microphones connection filter
// (`GET /microphones?connection_state=...`).
import { oneOf, put } from "#lib/api/address.ts";
import type { Schemas } from "#lib/api/client.ts";
import type { Params } from "#lib/range/range.ts";

export const CONNECTION_FILTERS = ["all", "connected", "disconnected"] as const;
export type ConnectionFilter = (typeof CONNECTION_FILTERS)[number];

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
