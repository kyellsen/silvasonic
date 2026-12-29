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
import { formatNumber } from "#lib/format/number.ts";
import { CONTRACT_CATEGORIES } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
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
  | { kind: "since"; sinceStart: string }
  | { kind: "until"; untilStart: string; countedDays: number; totalDays: number }
  | { kind: "gaps"; countedDays: number; totalDays: number };

/** Period summary over all days shown in a station's daily timeline. */
export interface TimelineGroupsSummary {
  coverage: TimelineGroupsCoverage;
  animals: GroupTotal[];
  soundClasses: GroupTotal[];
}

const CATEGORY_RANK = new Map<string, number>(
  CONTRACT_CATEGORIES.map((category, index) => [category, index]),
);
const UNKNOWN_RANK = CONTRACT_CATEGORIES.length;

function compareCategories(a: string, b: string): number {
  const rankA = CATEGORY_RANK.get(a) ?? UNKNOWN_RANK;
  const rankB = CATEGORY_RANK.get(b) ?? UNKNOWN_RANK;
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

/** Formats a count of detections with singular/plural wording. */
export function formatDetectionCount(count: number, locale: string): string {
  if (count === 1) return m.fleet_timeline_detections_one();
  return m.fleet_timeline_detections({ count: formatNumber(count, locale) });
}

/** Formats a single day's species count with singular/plural wording. */
export function formatSpeciesCount(count: number, locale: string): string {
  if (count === 1) return m.fleet_timeline_species_one();
  return m.fleet_timeline_species({ count: formatNumber(count, locale) });
}

/** Formats a single day's sound-class count with singular/plural wording. */
export function formatClassCount(count: number, locale: string): string {
  if (count === 1) return m.fc_groups_classes_one();
  return m.fc_groups_classes({ count: formatNumber(count, locale) });
}

/**
 * Summarizes per-category detections over `items` (D5, D6, R5):
 * - `"none"` when no day carries `categories`;
 * - `"all"` when every day carries `categories` (even if every list is `[]`);
 * - `"since"` only when every day from the first counted day onward carries
 *   `categories` (normal upgrade);
 * - `"until"` when only a leading prefix of days carries `categories`
 *   (downgrade);
 * - `"gaps"` when uncounted days lie between counted days or neither suffix
 *   nor prefix is contiguous.
 */
export function summarizeTimelineCategories(items: readonly TimelineItem[]): TimelineGroupsSummary {
  const ordered = [...items].sort((a, b) => {
    const msA = Date.parse(a.start);
    const msB = Date.parse(b.start);
    if (!Number.isNaN(msA) && !Number.isNaN(msB) && msA !== msB) return msA - msB;
    return a.start < b.start ? -1 : a.start > b.start ? 1 : 0;
  });

  let withGroups = 0;
  let firstWith = -1;
  let lastWith = -1;
  let firstWithStart = "";
  let lastWithStart = "";

  const totals = new Map<string, { recordType: RecordType; detectionCount: number }>();

  for (let i = 0; i < ordered.length; i += 1) {
    const item = ordered[i];
    if (!item || item.categories === undefined) continue;
    if (firstWith === -1) {
      firstWith = i;
      firstWithStart = item.start;
    }
    lastWith = i;
    lastWithStart = item.start;
    withGroups += 1;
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

  const totalDays = ordered.length;
  let coverage: TimelineGroupsCoverage;
  if (withGroups === totalDays) {
    coverage = { kind: "all" };
  } else if (lastWith === totalDays - 1 && withGroups === totalDays - firstWith) {
    coverage = { kind: "since", sinceStart: firstWithStart };
  } else if (firstWith === 0 && withGroups === lastWith + 1) {
    coverage = {
      kind: "until",
      untilStart: lastWithStart,
      countedDays: withGroups,
      totalDays,
    };
  } else {
    coverage = { kind: "gaps", countedDays: withGroups, totalDays };
  }

  return { coverage, animals, soundClasses };
}
