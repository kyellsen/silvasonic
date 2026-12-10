// The filters of Discover (web_interface_shell.md §8): the animal group, a
// species, a microphone, a least confidence and the order. The address holds
// them beside the time range, so a link reproduces the list and both shells
// show the same one.
import { oneOf, put, uuidOf } from "#lib/api/address.ts";
import type { Schemas } from "#lib/api/client.ts";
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

/**
 * The least confidence moves in steps of 5 %: an analyzer's confidence is no
 * calibrated measure, and on a phone nobody hits 83 % on purpose. The address
 * holds it as a fraction (`confidence=0.85`), as it held the former steps 0.5,
 * 0.7 and 0.9, whose links still work.
 */
export const CONFIDENCE_STEP = 0.05;
/** The highest least confidence on offer: above it hardly anything is left. */
export const CONFIDENCE_MAX = 0.95;

const STEPS_PER_ONE = Math.round(1 / CONFIDENCE_STEP);

/** A confidence on the slider's steps, between 0 and the highest on offer. */
export function roundConfidence(value: number): number {
  const steps = Math.round(value * STEPS_PER_ONE);
  return Math.min(Math.max(steps, 0), Math.round(CONFIDENCE_MAX * STEPS_PER_ONE)) / STEPS_PER_ONE;
}

/** A least confidence an address names: a step above 0 and up to the highest, else none. */
function confidenceOf(text: string | null): number | null {
  if (text === null || text.trim() === "") return null;
  const value = Number(text);
  if (!Number.isFinite(value) || value <= 0 || value > CONFIDENCE_MAX + 1e-9) return null;
  const rounded = roundConfidence(value);
  return Math.abs(rounded - value) < 1e-9 ? rounded : null;
}

/**
 * The station's floor: the least confidence its analyzers keep today
 * (settings `birdnet` and `bats`, `min_confidence`), where the slider starts.
 * Nothing new is stored below it, but a threshold can be raised, so older
 * detections may lie beneath it. For all groups the lower of the two; without
 * settings, 0. Rounded down to a step, so the slider's steps stay whole.
 */
export function confidenceFloor(settings: Schemas["Settings"] | null, group: Group): number {
  const birds = settings?.birdnet?.min_confidence;
  const bats = settings?.bats?.min_confidence;
  const kept = group === "birds" ? [birds] : group === "bats" ? [bats] : [birds, bats];
  const known = kept.filter((value): value is number => typeof value === "number");
  if (known.length === 0) return 0;
  const lowest = Math.min(...known);
  const steps = Math.floor(lowest * STEPS_PER_ONE + 1e-9);
  return Math.min(Math.max(steps, 0) / STEPS_PER_ONE, CONFIDENCE_MAX);
}

/**
 * The slider's left end, which stands for all detections: the floor, or one
 * step below a chosen value at or under it, so that value stays in force and
 * can be shown.
 */
export function confidenceStart(floor: number, chosen: number | null): number {
  if (chosen === null || chosen > floor + 1e-9) return floor;
  return roundConfidence(chosen - CONFIDENCE_STEP);
}

export const SORTS = ["newest", "oldest", "confidence"] as const;
export type Sort = (typeof SORTS)[number];

/**
 * Review filter of Discover:
 * - `active` (default, omitted from URL): hides rejected (`unreviewed,confirmed`)
 * - `all`: every detection regardless of review state
 * - `unreviewed` | `confirmed` | `rejected`: only that state
 */
export const REVIEW_FILTERS = ["active", "all", "unreviewed", "confirmed", "rejected"] as const;
export type ReviewFilter = (typeof REVIEW_FILTERS)[number];

/** The `review_state` query parameter for `/detections` and `/detections/export`. */
export function reviewStateParam(filter: ReviewFilter): Schemas["ReviewState"][] | undefined {
  switch (filter) {
    case "active":
      return ["unreviewed", "confirmed"];
    case "all":
      return undefined;
    case "unreviewed":
      return ["unreviewed"];
    case "confirmed":
      return ["confirmed"];
    case "rejected":
      return ["rejected"];
  }
}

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
  /** Which review states are shown; `active` hides rejected by default. */
  review: ReviewFilter;
  sort: Sort;
}

export const NO_FILTERS: Filters = {
  group: "all",
  species: null,
  microphone: null,
  confidence: null,
  review: "active",
  sort: "newest",
};

const SLUG = /^[a-z0-9]+(?:[-_][a-z0-9]+)*$/;
/** The filters an address names; anything unreadable is no filter. */
export function parseFilters(params: Params): Filters {
  const species = params.get("species");
  return {
    group: groupOf(params),
    species: species !== null && species.length <= 100 && SLUG.test(species) ? species : null,
    microphone: uuidOf(params.get("microphone")),
    confidence: confidenceOf(params.get("confidence")),
    review: oneOf(REVIEW_FILTERS, params.get("review"), NO_FILTERS.review),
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
  put(next, "review", filters.review === NO_FILTERS.review ? null : filters.review);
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
    filters.review,
    filters.sort,
  ].join("|");
}

/** Whether anything narrows the list beyond the default view; order and `all` do not. */
export function narrows(filters: Filters): boolean {
  return (
    filters.group !== NO_FILTERS.group ||
    filters.species !== null ||
    filters.microphone !== null ||
    filters.confidence !== null ||
    (filters.review !== NO_FILTERS.review && filters.review !== "all")
  );
}
