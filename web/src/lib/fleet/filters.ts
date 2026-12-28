// URL state and API mapping for narrowing the Console's stations list by
// lifecycle (`?lifecycle=`, absent for the field view), `FleetStationState`
// (`?state=`, field view only), and client-side group (`?group=`).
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

/** The four lifecycle views of `/stations`, with the everyday field view first. */
export const STATION_LIFECYCLE_VIEWS = [
  "reporting",
  "prepared",
  "delivered",
  "retired",
] as const satisfies readonly FleetSchemas["StationLifecycle"][];
export type StationLifecycleView = (typeof STATION_LIFECYCLE_VIEWS)[number];

/**
 * Sentinel value in `?group=` for stations without a group. Contains an
 * underscore so it can never collide with a valid server group (`^[a-z0-9-]{1,40}$`).
 */
export const UNGROUPED_GROUP = "_none";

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

/** Reads the lifecycle view from URL params; absent or unknown defaults to `"reporting"` (field). */
export function lifecycleViewOf(params: Params): StationLifecycleView {
  return oneOf(STATION_LIFECYCLE_VIEWS, params.get("lifecycle"), "reporting");
}

/**
 * Writes the lifecycle view into URL params (omitting `"reporting"` for the
 * field view), clears `state` and `group` on view switch, and keeps other
 * params such as `alerts`.
 */
export function withLifecycleView(params: Params, view: StationLifecycleView): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "lifecycle", view === "reporting" ? null : view);
  put(next, "state", null);
  put(next, "group", null);
  return next;
}

/** Normalized group label of a station, or null when ungrouped. */
export function groupOf(station: { group?: string | null }): string | null {
  const raw = station.group?.trim();
  return raw ? raw : null;
}

/** Reads the group filter from URL params; absent or empty is null (all groups). */
export function groupFilterOf(params: Params): string | null {
  const raw = params.get("group")?.trim();
  return raw ? raw : null;
}

/** Writes the group filter into URL params (omitting null/empty), keeping all other params. */
export function withGroupFilter(params: Params, group: string | null): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  const normalized = group?.trim() || null;
  put(next, "group", normalized);
  return next;
}

/**
 * Select options for the group filter of the shown stations, or null when
 * fewer than two distinct group buckets exist and no group filter is active.
 */
export function groupOptionsOf(
  stations: readonly { group?: string | null }[],
  active: string | null,
): { value: string; label: string }[] | null {
  const named = new Set<string>();
  let hasUngrouped = false;
  for (const station of stations) {
    const group = groupOf(station);
    if (group === null) hasUngrouped = true;
    else named.add(group);
  }
  const bucketCount = named.size + (hasUngrouped ? 1 : 0);
  if (bucketCount < 2 && active === null) return null;

  if (active !== null && active !== UNGROUPED_GROUP) named.add(active);
  const options = [...named]
    .toSorted((a, b) => a.localeCompare(b))
    .map((value) => ({ value, label: value }));
  if (hasUngrouped || active === UNGROUPED_GROUP) {
    options.push({ value: UNGROUPED_GROUP, label: m.fc_stations_group_none() });
  }
  return options;
}

/** Filters loaded stations by a chosen group or `UNGROUPED_GROUP`; null keeps all. */
export function filterByGroup<T extends { group?: string | null }>(
  stations: readonly T[],
  group: string | null,
): T[] {
  if (group === null) return [...stations];
  if (group === UNGROUPED_GROUP) return stations.filter((station) => groupOf(station) === null);
  return stations.filter((station) => groupOf(station) === group);
}
