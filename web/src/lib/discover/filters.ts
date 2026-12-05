// The filters of Discover (web_interface_shell.md §8): the animal group, a
// species, a microphone, a least confidence and the order. The address holds
// them beside the time range, so a link reproduces the list and both shells
// show the same one.
import type { Params } from "#lib/range/range.ts";

/** The group switch: all detections, or those of one animal group. */
export const GROUPS = ["all", "birds", "bats"] as const;
export type Group = (typeof GROUPS)[number];

/** The species category of the contract (`SpeciesCategory`) a group stands for. */
export function categoryOf(group: Group): "bird" | "bat" | null {
  if (group === "birds") return "bird";
  if (group === "bats") return "bat";
  return null;
}

/** The least confidences on offer; none means every detection. */
export const CONFIDENCE_STEPS = [0.5, 0.7, 0.9] as const;

export const SORTS = ["newest", "oldest", "confidence"] as const;
export type Sort = (typeof SORTS)[number];

/** The `sort` of `GET /detections` for each order. */
export const SORT_PARAM = {
  newest: "-started_at",
  oldest: "started_at",
  confidence: "-confidence",
} as const satisfies Record<Sort, string>;

export interface Filters {
  group: Group;
  /** A species id (the contract's `Slug`), or null for every species of the group. */
  species: string | null;
  /** A microphone id, or null for every microphone. */
  microphone: string | null;
  /** The least confidence, 0 to 1, or null for every detection. */
  confidence: number | null;
  sort: Sort;
}

export const NO_FILTERS: Filters = {
  group: "all",
  species: null,
  microphone: null,
  confidence: null,
  sort: "newest",
};

const SLUG = /^[a-z0-9]+(?:[-_][a-z0-9]+)*$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function oneOf<T extends string>(values: readonly T[], value: string | null, otherwise: T): T {
  return (values as readonly string[]).includes(value ?? "") ? (value as T) : otherwise;
}

/** The filters an address names; anything unreadable is no filter. */
export function parseFilters(params: Params): Filters {
  const species = params.get("species");
  const microphone = params.get("microphone");
  const confidence = Number(params.get("confidence"));
  return {
    group: oneOf(GROUPS, params.get("group"), NO_FILTERS.group),
    species: species !== null && species.length <= 100 && SLUG.test(species) ? species : null,
    microphone: microphone !== null && UUID.test(microphone) ? microphone : null,
    confidence: (CONFIDENCE_STEPS as readonly number[]).includes(confidence) ? confidence : null,
    sort: oneOf(SORTS, params.get("sort"), NO_FILTERS.sort),
  };
}

/** The address parameters with the filters set and every other parameter kept. */
export function withFilters(params: Params, filters: Filters): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  const put = (name: string, value: string | null): void => {
    if (value === null) next.delete(name);
    else next.set(name, value);
  };
  put("group", filters.group === NO_FILTERS.group ? null : filters.group);
  put("species", filters.species);
  put("microphone", filters.microphone);
  put("confidence", filters.confidence === null ? null : String(filters.confidence));
  put("sort", filters.sort === NO_FILTERS.sort ? null : filters.sort);
  return next;
}

/** Changes exactly when the filters do. */
export function filtersKey(filters: Filters): string {
  return [
    filters.group,
    filters.species ?? "",
    filters.microphone ?? "",
    filters.confidence ?? "",
    filters.sort,
  ].join("|");
}

/** Whether anything narrows the list; the order does not. */
export function narrows(filters: Filters): boolean {
  return (
    filters.group !== NO_FILTERS.group ||
    filters.species !== null ||
    filters.microphone !== null ||
    filters.confidence !== null
  );
}
