// URL state and API mapping for narrowing the Console's stations list by
// `FleetStationState` (`GET /stations?state=...`).
import { oneOf, put } from "#lib/api/address.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { stationStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import type { Params } from "#lib/range/range.ts";

/** Valid `FleetStationState` choices in order of concern, matching `byConcern`. */
export const FLEET_STATION_STATES = [
  "silent",
  "error",
  "degraded",
  "ok",
] as const satisfies readonly FleetSchemas["FleetStationState"][];

/** All choices of the station state filter, `"all"` first. */
export const STATION_STATE_FILTERS = ["all", ...FLEET_STATION_STATES] as const;
export type StationStateFilter = (typeof STATION_STATE_FILTERS)[number];

/** Reads the station state filter from URL params; anything unknown is `"all"`. */
export function stationStateFilterOf(params: Params): StationStateFilter {
  return oneOf(STATION_STATE_FILTERS, params.get("state"), "all");
}

/** Writes the station state filter into URL params (omitting `"all"`), keeping all other params. */
export function withStationStateFilter(
  params: Params,
  filter: StationStateFilter,
): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "state", filter === "all" ? null : filter);
  return next;
}

/** Maps the UI choice to `listStations`'s `state` query parameter, or undefined for all stations. */
export function stationStateParam(
  filter: StationStateFilter,
): FleetSchemas["FleetStationState"][] | undefined {
  return filter === "all" ? undefined : [filter];
}

/** Localized label for a station state filter option. */
export function stationStateFilterLabel(filter: StationStateFilter): string {
  return filter === "all" ? m.fc_stations_filter_all() : stationStateLabel(filter);
}
