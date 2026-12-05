// The filters of the recordings list on Timeline: a microphone, only
// recordings with detections, only those in which the bat analysis heard
// ultrasound (its activity trigger fired, whether or not it named a species),
// and the order. The address holds them beside
// the time range, as it does for Discover (lib/discover/filters.ts).
import { oneOf, put, uuidOf } from "#lib/api/address.ts";
import type { Params } from "#lib/range/range.ts";

export const SORTS = ["newest", "oldest"] as const;
export type Sort = (typeof SORTS)[number];

/** The `sort` of `GET /recordings` for each order. */
export const SORT_PARAM = {
  newest: "-started_at",
  oldest: "started_at",
} as const satisfies Record<Sort, string>;

export interface Filters {
  /** A microphone id, or null for every microphone. */
  microphone: string | null;
  /** Only recordings an analyzer found something in. */
  detections: boolean;
  /** Only recordings with ultrasonic activity (`activity=bats` of `GET /recordings`). */
  ultrasound: boolean;
  sort: Sort;
}

export const NO_FILTERS: Filters = {
  microphone: null,
  detections: false,
  ultrasound: false,
  sort: "newest",
};

/** The filters an address names; anything unreadable is no filter. */
export function parseFilters(params: Params): Filters {
  return {
    microphone: uuidOf(params.get("microphone")),
    detections: params.get("detections") === "1",
    ultrasound: params.get("activity") === "bats",
    sort: oneOf(SORTS, params.get("sort"), NO_FILTERS.sort),
  };
}

/** The address parameters with the filters set and every other parameter kept. */
export function withFilters(params: Params, filters: Filters): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "microphone", filters.microphone);
  put(next, "detections", filters.detections ? "1" : null);
  put(next, "activity", filters.ultrasound ? "bats" : null);
  put(next, "sort", filters.sort === NO_FILTERS.sort ? null : filters.sort);
  return next;
}

/** Changes exactly when the filters do. */
export function filtersKey(filters: Filters): string {
  return [
    filters.microphone ?? "",
    filters.detections ? "1" : "",
    filters.ultrasound ? "bats" : "",
    filters.sort,
  ].join("|");
}

/** Whether anything narrows the list; the order does not. */
export function narrows(filters: Filters): boolean {
  return filters.microphone !== null || filters.detections || filters.ultrasound;
}
