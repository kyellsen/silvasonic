// Per-category aggregation and single-day breakdown for the Fleet Console's
// station timeline (milestone v0.16.0 Phase 1 — D5, D6, R5).
//
// - Species of several days are never added up (D6): the period summary sums
//   `detection_count` only; `species_count` stands only beside a single day.
// - Animals (`record_type: "species"`) are always kept apart from sound classes
//   and human voices (`record_type: "sound_class"`).
// - Unknown open-enum categories stay preserved in alphabetical order after
//   the known contract categories (D5).
import type { FleetSchemas } from "#lib/api/fleet.ts";
import { CONTRACT_CATEGORIES } from "#lib/labels.ts";
import { isCategoryUnvalidated } from "#lib/species/groups.ts";

export type TimelineItem = FleetSchemas["DetectionTimeline"]["items"][number];
export type TimelineCategoryItem = NonNullable<TimelineItem["categories"]>[number];
export type RecordType = TimelineCategoryItem["record_type"];

/** One group's summed detections across the days shown (never species count, D6). */
export interface GroupTotal {
  category: string;
  recordType: RecordType;
  detectionCount: number;
  unvalidated: boolean;
}

/** One group's detections and distinct species/classes on a single day. */
export interface DayGroupCount {
  category: string;
  recordType: RecordType;
  detectionCount: number;
  speciesCount: number;
  unvalidated: boolean;
}

/** One day's groups, animals kept apart from sound classes. */
export interface DayGroups {
  animals: DayGroupCount[];
  soundClasses: DayGroupCount[];
}

export type TimelineGroupsCoverage =
  | { kind: "none" }
  | { kind: "all" }
  | { kind: "partial"; sinceStart: string };

/** Period summary over all days shown in a station's daily timeline. */
export interface TimelineGroupsSummary {
  coverage: TimelineGroupsCoverage;
  animals: GroupTotal[];
  soundClasses: GroupTotal[];
}

const CATEGORY_RANK: Record<string, number> = Object.fromEntries(
  CONTRACT_CATEGORIES.map((category, index) => [category, index]),
);
const UNKNOWN_RANK = CONTRACT_CATEGORIES.length;

function compareCategories(a: string, b: string): number {
  const rankA = CATEGORY_RANK[a] ?? UNKNOWN_RANK;
  const rankB = CATEGORY_RANK[b] ?? UNKNOWN_RANK;
  if (rankA !== rankB) return rankA - rankB;
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * Splits a single day's `categories` into animals and sound classes in contract
 * order, keeping both detections and distinct species/classes. Returns `null`
 * when `categories` is absent (not counted per group).
 */
export function dayGroupsOf(
  categories: readonly TimelineCategoryItem[] | undefined,
): DayGroups | null {
  if (categories === undefined) return null;
  const animals: DayGroupCount[] = [];
  const soundClasses: DayGroupCount[] = [];
  for (const entry of categories) {
    const row: DayGroupCount = {
      category: entry.category,
      recordType: entry.record_type,
      detectionCount: entry.detection_count,
      speciesCount: entry.species_count,
      unvalidated: isCategoryUnvalidated(entry.category),
    };
    if (entry.record_type === "sound_class") soundClasses.push(row);
    else animals.push(row);
  }
  animals.sort((a, b) => compareCategories(a.category, b.category));
  soundClasses.sort((a, b) => compareCategories(a.category, b.category));
  return { animals, soundClasses };
}

/**
 * Summarizes per-category detections over `items` (D5, D6, R5):
 * - `"none"` when no day carries `categories`;
 * - `"all"` when every day carries `categories` (even if every list is `[]`);
 * - `"partial"` when some days lack `categories`, naming the earliest day that
 *   carries them (`sinceStart`).
 */
export function summarizeTimelineCategories(items: readonly TimelineItem[]): TimelineGroupsSummary {
  let withGroups = 0;
  let withoutGroups = 0;
  let earliestStart: string | null = null;
  let earliestMs = Number.POSITIVE_INFINITY;

  const totals = new Map<string, { recordType: RecordType; detectionCount: number }>();

  for (const item of items) {
    if (item.categories === undefined) {
      withoutGroups += 1;
      continue;
    }
    withGroups += 1;
    const ms = Date.parse(item.start);
    if (earliestStart === null || (!Number.isNaN(ms) && ms < earliestMs)) {
      earliestStart = item.start;
      earliestMs = Number.isNaN(ms) ? earliestMs : ms;
    }
    for (const entry of item.categories) {
      const existing = totals.get(entry.category);
      if (existing) {
        existing.detectionCount += entry.detection_count;
      } else {
        totals.set(entry.category, {
          recordType: entry.record_type,
          detectionCount: entry.detection_count,
        });
      }
    }
  }

  if (withGroups === 0) {
    return { coverage: { kind: "none" }, animals: [], soundClasses: [] };
  }

  const animals: GroupTotal[] = [];
  const soundClasses: GroupTotal[] = [];
  for (const [category, info] of totals) {
    if (info.detectionCount <= 0) continue;
    const row: GroupTotal = {
      category,
      recordType: info.recordType,
      detectionCount: info.detectionCount,
      unvalidated: isCategoryUnvalidated(category),
    };
    if (info.recordType === "sound_class") soundClasses.push(row);
    else animals.push(row);
  }
  animals.sort((a, b) => compareCategories(a.category, b.category));
  soundClasses.sort((a, b) => compareCategories(a.category, b.category));

  const coverage: TimelineGroupsCoverage =
    withoutGroups === 0
      ? { kind: "all" }
      : { kind: "partial", sinceStart: earliestStart ?? items[0]?.start ?? "" };

  return { coverage, animals, soundClasses };
}
