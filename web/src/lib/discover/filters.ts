// The filters of Discover (web_interface_shell.md §8): the group (animal
// species or sound class), a species, a microphone, a least confidence and the
// order. The address holds them beside the time range, so a link reproduces
// the list and both shells show the same one.
import { oneOf, put, uuidOf } from "#lib/api/address.ts";
import type { Schemas } from "#lib/api/client.ts";
import {
  ANIMAL_CATEGORIES,
  CONTRACT_CATEGORIES,
  isAnalyzer,
  isSpeciesCategory,
  speciesGroupLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { type Params, rangeSearch } from "#lib/range/range.ts";

/** The group switch: all animal species, or one category of the contract. */
export type Group = "all" | Schemas["SpeciesCategory"];

/** Earlier plural URL values that stay valid and map to the contract's category. */
const LEGACY_GROUPS: Record<string, Schemas["SpeciesCategory"]> = {
  birds: "bird",
  bats: "bat",
};

const ANIMAL_SET = new Set<string>(ANIMAL_CATEGORIES);

/** A group in the interface language. */
export function groupLabel(group: Group): string {
  return group === "all" ? m.discover_group_all() : speciesGroupLabel(group);
}

/** The species category of the contract (`SpeciesCategory`) a group stands for, or null for `all`. */
export function categoryOf(group: Group): Schemas["SpeciesCategory"] | null {
  return group === "all" ? null : group;
}

/**
 * The categories whose `record_type` is `species`: the contract's animal
 * categories, adjusted by the station's `/stats/categories` answer when
 * present (leaving out any category the answer marks `sound_class` and adding
 * any open-enum category the answer marks `species`).
 */
export function animalCategories(
  categories?: readonly Schemas["CategoryStats"][],
): Schemas["SpeciesCategory"][] {
  if (!categories || categories.length === 0) return [...ANIMAL_CATEGORIES];
  const soundClasses = new Set<string>(
    categories.filter((item) => item.record_type === "sound_class").map((item) => item.category),
  );
  const result: Schemas["SpeciesCategory"][] = ANIMAL_CATEGORIES.filter(
    (category) => !soundClasses.has(category),
  );
  for (const item of categories) {
    if (item.record_type === "species" && !result.includes(item.category)) {
      result.push(item.category);
    }
  }
  return result;
}

/**
 * The species categories a list, a count or an export asks for: for one
 * category that category alone; for `all`, every category whose `record_type`
 * is `species`, so sound classes and human voices never appear among animals.
 */
export function speciesCategories(
  group: Group,
  categories?: readonly Schemas["CategoryStats"][],
): Schemas["SpeciesCategory"][] {
  const category = categoryOf(group);
  return category ? [category] : animalCategories(categories);
}

/** Whether a category's validation level is neither `benchmarked` nor `validated`. */
export function isUnvalidated(validation: string | null | undefined): boolean {
  return (
    validation !== null &&
    validation !== undefined &&
    validation !== "benchmarked" &&
    validation !== "validated"
  );
}

/** Validation level reported for `category` in `/stats/categories`, or null when absent. */
export function categoryValidation(
  categories: readonly Schemas["CategoryStats"][],
  category: string | null,
): Schemas["CategoryValidation"] | null {
  if (category === null) return null;
  return categories.find((item) => item.category === category)?.validation ?? null;
}

/** Whether `category` is a sound-class category rather than biological species. */
export function isSoundClassCategory(
  category: string,
  categories?: readonly Schemas["CategoryStats"][],
): boolean {
  const found = categories?.find((item) => item.category === category);
  if (found) return found.record_type === "sound_class";
  return !ANIMAL_SET.has(category);
}

/**
 * When an address names a species at `group=all` (for instance an older link
 * `/discover?species=engine`) and that class belongs to a known sound-class
 * category, returns that category so Discover opens it under its own group
 * instead of an empty animal list.
 */
export function soundClassRedirectGroup(
  group: Group,
  speciesCategory: string | null | undefined,
  categories?: readonly Schemas["CategoryStats"][],
): Schemas["SpeciesCategory"] | null {
  if (group !== "all" || !speciesCategory || !isSpeciesCategory(speciesCategory)) return null;
  return isSoundClassCategory(speciesCategory, categories) ? speciesCategory : null;
}

export interface GroupEntry {
  group: Group;
  kind: "all" | Schemas["SpeciesRecordType"];
  validation: Schemas["CategoryValidation"] | null;
  /** True when the category's validation is neither `benchmarked` nor `validated`. */
  unvalidated: boolean;
  /** True when absent from `/stats/categories` and kept only because the address names it. */
  absent: boolean;
}

export interface GroupSwitch {
  /** `all`, then every `record_type: "species"` category in the answer's order. */
  species: GroupEntry[];
  /** Every `record_type: "sound_class"` category in the answer's order, set apart from species. */
  soundClasses: GroupEntry[];
}

/**
 * Builds the group switch from the station's `/stats/categories` answer:
 * `all`, then `species` categories in answer order, then `sound_class`
 * categories set apart. A category not in the answer is omitted unless the
 * address currently names it, in which case it is shown and selected. When the
 * station could not report its categories (`fallback: true`, e.g. 422 mixed
 * models or 500), every contract category is offered without validation marks
 * so the switch never loses usable groups.
 */
export function groupSwitchEntries(
  categories: readonly Schemas["CategoryStats"][],
  selected: Group,
  { fallback = false }: { fallback?: boolean } = {},
): GroupSwitch {
  const species: GroupEntry[] = [
    { group: "all", kind: "all", validation: null, unvalidated: false, absent: false },
  ];
  const soundClasses: GroupEntry[] = [];
  if (fallback && categories.length === 0) {
    for (const category of CONTRACT_CATEGORIES) {
      const kind: Schemas["SpeciesRecordType"] = ANIMAL_SET.has(category)
        ? "species"
        : "sound_class";
      const entry: GroupEntry = {
        group: category,
        kind,
        validation: null,
        unvalidated: false,
        absent: false,
      };
      if (kind === "sound_class") soundClasses.push(entry);
      else species.push(entry);
    }
    return { species, soundClasses };
  }
  const seen = new Set<string>();

  for (const item of categories) {
    if (!isSpeciesCategory(item.category) || seen.has(item.category)) continue;
    seen.add(item.category);
    const entry: GroupEntry = {
      group: item.category,
      kind: item.record_type,
      validation: item.validation,
      unvalidated: isUnvalidated(item.validation),
      absent: false,
    };
    if (item.record_type === "sound_class") soundClasses.push(entry);
    else species.push(entry);
  }

  if (selected !== "all" && !seen.has(selected)) {
    const kind: Schemas["SpeciesRecordType"] = ANIMAL_SET.has(selected) ? "species" : "sound_class";
    const entry: GroupEntry = {
      group: selected,
      kind,
      validation: null,
      unvalidated: false,
      absent: true,
    };
    if (kind === "sound_class") soundClasses.push(entry);
    else species.push(entry);
  }

  return { species, soundClasses };
}

/** The group an address names, from the parameter every tab of Discover shares. */
export function groupOf(params: Params): Group {
  const raw = params.get("group");
  if (raw === null || raw === "all") return NO_FILTERS.group;
  if (Object.hasOwn(LEGACY_GROUPS, raw)) {
    return LEGACY_GROUPS[raw] as Schemas["SpeciesCategory"];
  }
  return isSpeciesCategory(raw) ? raw : NO_FILTERS.group;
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

/** The search of a tab of Discover: the time range, the group, and any chosen analyzer. */
export function tabSearch(params: Params): string {
  const next = new URLSearchParams(rangeSearch(params).slice(1));
  const group = groupOf(params);
  put(next, "group", group === NO_FILTERS.group ? null : group);
  put(next, "analyzer", analyzerOf(params));
  const text = next.toString();
  return text === "" ? "" : `?${text}`;
}

/** The analyzer an address names (`?analyzer=birdnet`), or null for all analyzers. */
export function analyzerOf(params: Params): Schemas["Analyzer"] | null {
  const raw = params.get("analyzer");
  if (raw === null || raw === "" || raw === "all") return null;
  return raw.length <= 100 && SLUG.test(raw) ? (raw as Schemas["Analyzer"]) : null;
}

/** The address parameters with the chosen analyzer set (or removed for all) and every other parameter kept. */
export function withAnalyzer(
  params: Params,
  analyzer: Schemas["Analyzer"] | null,
): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "analyzer", analyzer);
  return next;
}

/** The `analyzer` query parameter for analyzer-aware endpoints, or undefined for all. */
export function analyzerParam(
  analyzer: Schemas["Analyzer"] | null,
): Schemas["Analyzer"][] | undefined {
  return analyzer === null ? undefined : [analyzer];
}

/**
 * The analyzers this station offers: from `GET /modules` (`category: "analysis"`,
 * `available: true`) when read, else the known analyzers in `GET /info`'s `capabilities`.
 */
export function availableAnalyzers(
  modules: readonly Schemas["Module"][] | null | undefined,
  capabilities: readonly string[] | null | undefined,
): Schemas["Analyzer"][] {
  const seen = new Set<string>();
  const result: Schemas["Analyzer"][] = [];
  if (modules) {
    for (const mod of modules) {
      if (mod.category === "analysis" && mod.available && !seen.has(mod.id)) {
        seen.add(mod.id);
        result.push(mod.id as Schemas["Analyzer"]);
      }
    }
    return result;
  }
  for (const cap of capabilities ?? []) {
    if (isAnalyzer(cap) && !seen.has(cap)) {
      seen.add(cap);
      result.push(cap);
    }
  }
  return result;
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
 * detections may lie beneath it. When an analyzer is chosen, only that
 * analyzer's setting counts; otherwise `bird` uses BirdNET's setting and
 * `bat` (which both BirdNET+ V3.0 and the bat worker report), `all` and every
 * other group use the lower of the configured analyzers. Without settings, 0.
 * Rounded down to a step, so the slider's steps stay whole.
 */
export function confidenceFloor(
  settings: Schemas["Settings"] | null,
  group: Group,
  analyzer: Schemas["Analyzer"] | null = null,
): number {
  const birds = settings?.birdnet?.min_confidence;
  const bats = settings?.bats?.min_confidence;
  let kept: (number | undefined)[];
  if (analyzer === "birdnet") {
    kept = [birds];
  } else if (analyzer === "bats") {
    kept = [bats];
  } else if (group === "bird") {
    kept = [birds];
  } else {
    kept = [birds, bats];
  }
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
  /** An analyzer id (`birdnet`, `bats`), or null for every analyzer. */
  analyzer: Schemas["Analyzer"] | null;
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
  analyzer: null,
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
    analyzer: analyzerOf(params),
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
  put(next, "analyzer", filters.analyzer);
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
    filters.analyzer ?? "",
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
    filters.analyzer !== null ||
    filters.species !== null ||
    filters.microphone !== null ||
    filters.confidence !== null ||
    (filters.review !== NO_FILTERS.review && filters.review !== "all")
  );
}
