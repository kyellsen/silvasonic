// The filters of the recordings list on Timeline: a microphone, recording
// duration bucket, recording state (uploaded / deleted / unsynchronised clock),
// only recordings with detections, only those in which the bat analysis heard
// ultrasound (its activity trigger fired, whether or not it named a species),
// and the order. The address holds them beside the time range, as it does for
// Discover (lib/discover/filters.ts).
import { oneOf, put, uuidOf } from "#lib/api/address.ts";
import type { Params } from "#lib/range/range.ts";

export const SORTS = ["newest", "oldest"] as const;
export type Sort = (typeof SORTS)[number];

/** The `sort` of `GET /recordings` for each order. */
export const SORT_PARAM = {
  newest: "-started_at",
  oldest: "started_at",
} as const satisfies Record<Sort, string>;

export const DURATIONS = ["short", "standard", "long"] as const;
export type DurationFilter = (typeof DURATIONS)[number];

export const STATES = [
  "all",
  "uploaded",
  "not_uploaded",
  "deleted",
  "with_deleted",
  "unsynced",
] as const;
export type StateFilter = (typeof STATES)[number];

export interface Filters {
  /** A microphone id, or null for every microphone. */
  microphone: string | null;
  /** Duration bucket, or null for any duration. */
  duration: DurationFilter | null;
  /** Recording state mapped to GET /recordings query parameters. */
  state: StateFilter;
  /** Only recordings an analyzer found something in. */
  detections: boolean;
  /** Only recordings with ultrasonic activity (`activity=bats` of `GET /recordings`). */
  ultrasound: boolean;
  sort: Sort;
}

export const NO_FILTERS: Filters = {
  microphone: null,
  duration: null,
  state: "all",
  detections: false,
  ultrasound: false,
  sort: "newest",
};

/** The filters an address names; anything unreadable is no filter. */
export function parseFilters(params: Params): Filters {
  const rawDuration = params.get("duration");
  return {
    microphone: uuidOf(params.get("microphone")),
    duration:
      rawDuration !== null && (DURATIONS as readonly string[]).includes(rawDuration)
        ? (rawDuration as DurationFilter)
        : null,
    state: oneOf(STATES, params.get("state"), NO_FILTERS.state),
    detections: params.get("detections") === "1",
    ultrasound: params.get("activity") === "bats",
    sort: oneOf(SORTS, params.get("sort"), NO_FILTERS.sort),
  };
}

/** The address parameters with the filters set and every other parameter kept. */
export function withFilters(params: Params, filters: Filters): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "microphone", filters.microphone);
  put(next, "duration", filters.duration);
  put(next, "state", filters.state === NO_FILTERS.state ? null : filters.state);
  put(next, "detections", filters.detections ? "1" : null);
  put(next, "activity", filters.ultrasound ? "bats" : null);
  put(next, "sort", filters.sort === NO_FILTERS.sort ? null : filters.sort);
  return next;
}

/** Changes whenever any filter changes. */
export function filtersKey(filters: Filters): string {
  return [
    filters.microphone ?? "",
    filters.duration ?? "",
    filters.state,
    filters.detections ? "1" : "",
    filters.ultrasound ? "bats" : "",
    filters.sort,
  ].join("|");
}

/** Changes whenever a server-side query parameter for GET /recordings changes. */
export function requestFiltersKey(filters: Filters): string {
  return [
    filters.microphone ?? "",
    filters.state,
    filters.detections ? "1" : "",
    filters.ultrasound ? "bats" : "",
    filters.sort,
  ].join("|");
}

/** Maps a recording state filter to GET /recordings query parameters. */
export function stateQueryParams(state: StateFilter): {
  uploaded?: boolean;
  deleted?: "exclude" | "only" | "include";
  clock_synced?: boolean;
} {
  switch (state) {
    case "uploaded":
      return { uploaded: true };
    case "not_uploaded":
      return { uploaded: false };
    case "deleted":
      return { deleted: "only" };
    case "with_deleted":
      return { deleted: "include" };
    case "unsynced":
      return { clock_synced: false };
    default:
      return {};
  }
}

/** Whether a recording's duration (in seconds) matches the selected duration bucket. */
export function matchesDuration(durationSeconds: number, filter: DurationFilter | null): boolean {
  switch (filter) {
    case "short":
      return durationSeconds < 10;
    case "standard":
      return durationSeconds >= 10 && durationSeconds <= 30;
    case "long":
      return durationSeconds > 30;
    default:
      return true;
  }
}

/** Whether anything narrows the list; the order does not. */
export function narrows(filters: Filters): boolean {
  return (
    filters.microphone !== null ||
    filters.duration !== null ||
    filters.state !== "all" ||
    filters.detections ||
    filters.ultrasound
  );
}
