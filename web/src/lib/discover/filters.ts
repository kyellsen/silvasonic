// The filters of Discover (web_interface_shell.md §8): the animal group, a
// species, a microphone, a least confidence and the order. The address holds
// them beside the time range, so a link reproduces the list and both shells
// show the same one.
import { oneOf, put, uuidOf } from "#lib/api/address.ts";
import { ANIMAL_CATEGORIES } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { type Params, rangeSearch } from "#lib/range/range.ts";

/** The group switch: all detections, or those of one animal group. */
export const GROUPS = ["all", "birds", "bats"] as const;
export type Group = (typeof GROUPS)[number];

const GROUP_LABELS: Record<Group, () => string> = {
  all: () => m.discover_group_all(),
  birds: () => m.discover_group_birds(),
  bats: () => m.discover_group_bats(),
};

/** A group in the interface language. */
export function groupLabel(group: Group): string {
  return GROUP_LABELS[group]();
}

/** The species category of the contract (`SpeciesCategory`) a group stands for. */
export function categoryOf(group: Group): "bird" | "bat" | null {
  if (group === "birds") return "bird";
  if (group === "bats") return "bat";
  return null;
}

/**
 * The species categories a list or a count of species asks for: those of the
 * group, and for all of them the animal species, without the sound classes an
 * analyzer reports too (engines, speech; labels.ts).
 */
export function speciesCategories(group: Group): (typeof ANIMAL_CATEGORIES)[number][] {
  const category = categoryOf(group);
  return category ? [category] : [...ANIMAL_CATEGORIES];
}

/** The group an address names, from the parameter every tab of Discover shares. */
export function groupOf(params: Params): Group {
  return oneOf(GROUPS, params.get("group"), NO_FILTERS.group);
}

/**
 * The address parameters of another group: every other parameter kept but
 * the species, as a species belongs to one group.
 */
export function withGroup(params: Params, group: Group): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "group", group === NO_FILTERS.group ? null : group);
  next.delete("species");
  return next;
}

/** The search of a tab of Discover: the time range and the group, nothing of the tab left. */
export function tabSearch(params: Params): string {
  const next = new URLSearchParams(rangeSearch(params).slice(1));
  const group = groupOf(params);
  put(next, "group", group === NO_FILTERS.group ? null : group);
  const text = next.toString();
  return text === "" ? "" : `?${text}`;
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
/** The filters an address names; anything unreadable is no filter. */
export function parseFilters(params: Params): Filters {
  const species = params.get("species");
  const confidence = Number(params.get("confidence"));
  return {
    group: groupOf(params),
    species: species !== null && species.length <= 100 && SLUG.test(species) ? species : null,
    microphone: uuidOf(params.get("microphone")),
    confidence: (CONFIDENCE_STEPS as readonly number[]).includes(confidence) ? confidence : null,
    sort: oneOf(SORTS, params.get("sort"), NO_FILTERS.sort),
  };
}

/** The address parameters with the filters set and every other parameter kept. */
export function withFilters(params: Params, filters: Filters): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "group", filters.group === NO_FILTERS.group ? null : filters.group);
  put(next, "species", filters.species);
  put(next, "microphone", filters.microphone);
  put(next, "confidence", filters.confidence === null ? null : String(filters.confidence));
  put(next, "sort", filters.sort === NO_FILTERS.sort ? null : filters.sort);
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
