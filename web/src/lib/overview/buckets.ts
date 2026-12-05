// The buckets of the detection timeline and the grid of the heat map, in the
// zone the charts are read in. The API leaves out a bucket or a cell without
// detections; a chart needs every one, so that an empty hour is a gap in the
// bars and not a missing label. Pure, so vitest tests it.
import type { Bucket, TimeWindow } from "#lib/range/range.ts";
import { startOfDayAfter, wallTime, zonedTime } from "#lib/range/zone.ts";

const HOUR = 3_600_000;

/** The local days a window touches, each by its start. */
export function dayStarts(window: TimeWindow, zone: string): Date[] {
  const days: Date[] = [];
  for (let n = 0; ; n += 1) {
    const day = startOfDayAfter(window.from, n, zone);
    if (day.getTime() >= window.to.getTime()) break;
    days.push(day);
  }
  return days;
}

/** The Monday that starts the ISO week of a local day, as the API buckets weeks. */
function weekStart(day: Date, zone: string): Date {
  const wall = wallTime(day, zone);
  const weekday = new Date(Date.UTC(wall.year, wall.month - 1, wall.day)).getUTCDay();
  return startOfDayAfter(day, -((weekday + 6) % 7), zone);
}

/** The start of every bucket a window touches, in order. */
export function bucketStarts(window: TimeWindow, bucket: Bucket, zone: string): Date[] {
  if (bucket === "hour") {
    const starts: Date[] = [];
    for (let at = window.from.getTime(); at < window.to.getTime(); at += HOUR) {
      starts.push(new Date(at));
    }
    return starts;
  }
  const days = dayStarts(window, zone);
  if (bucket === "day") return days;
  const weeks = new Map<number, Date>();
  for (const day of days) {
    const start = weekStart(day, zone);
    weeks.set(start.getTime(), start);
  }
  return [...weeks.values()];
}

export interface TimelineBar {
  /** The time the bar covers; the last bar of a window ends with the window. */
  window: TimeWindow;
  detectionCount: number;
  speciesCount: number;
}

/** One bar per bucket of the window, with zero for a bucket the API left out. */
export function timelineBars(
  items: readonly { start: string; detection_count: number; species_count: number }[],
  window: TimeWindow,
  bucket: Bucket,
  zone: string,
): TimelineBar[] {
  const counts = new Map(items.map((item) => [new Date(item.start).getTime(), item]));
  const starts = bucketStarts(window, bucket, zone);
  return starts.map((start, index) => {
    const item = counts.get(start.getTime());
    return {
      window: { from: start, to: starts[index + 1] ?? window.to },
      detectionCount: item?.detection_count ?? 0,
      speciesCount: item?.species_count ?? 0,
    };
  });
}

export interface HeatCell {
  /** Position on the horizontal and the vertical axis. */
  x: number;
  y: number;
  /** The hour the cell stands for. */
  window: TimeWindow;
  detectionCount: number;
}

export interface HeatGrid {
  /**
   * Up to two days are a strip: hours across, days down. Longer ranges turn
   * it: days across, hours down, so a month or a season fits a card's width.
   */
  orientation: "hours-across" | "days-across";
  /** The local days of the window, each by its start. */
  days: Date[];
  /** Every cell, row by row; the keyboard moves through them in this order. */
  cells: HeatCell[];
  /** Cells per row. */
  columns: number;
  /** The largest count, at least 1. */
  max: number;
}

function dateKey(day: Date, zone: string): string {
  const wall = wallTime(day, zone);
  const two = (value: number): string => String(value).padStart(2, "0");
  return `${wall.year}-${two(wall.month)}-${two(wall.day)}`;
}

/** The grid of local date by hour of day for a window, with zero for a cell the API left out. */
export function heatGrid(
  items: readonly { date: string; hour: number; detection_count: number }[],
  window: TimeWindow,
  zone: string,
): HeatGrid {
  const counts = new Map(items.map((item) => [`${item.date}T${item.hour}`, item.detection_count]));
  const days = dayStarts(window, zone);
  const orientation = days.length <= 2 ? "hours-across" : "days-across";
  const cell = (dayIndex: number, hour: number): HeatCell => {
    const day = days[dayIndex] as Date;
    const wall = wallTime(day, zone);
    const from = zonedTime({ ...wall, hour }, zone);
    return {
      x: orientation === "hours-across" ? hour : dayIndex,
      y: orientation === "hours-across" ? dayIndex : hour,
      window: { from, to: new Date(from.getTime() + HOUR) },
      detectionCount: counts.get(`${dateKey(day, zone)}T${hour}`) ?? 0,
    };
  };
  const cells: HeatCell[] = [];
  if (orientation === "hours-across") {
    for (let d = 0; d < days.length; d += 1) for (let h = 0; h < 24; h += 1) cells.push(cell(d, h));
  } else {
    for (let h = 0; h < 24; h += 1) for (let d = 0; d < days.length; d += 1) cells.push(cell(d, h));
  }
  return {
    orientation,
    days,
    cells,
    columns: orientation === "hours-across" ? 24 : days.length,
    max: Math.max(1, ...cells.map((entry) => entry.detectionCount)),
  };
}

/** How much of a window was recorded, over all microphones. */
export interface Coverage {
  recordedS: number;
  expectedS: number;
  gapCount: number;
}

/** Sums the buckets of `GET /stats/recordings/coverage`. */
export function sumCoverage(
  items: readonly { recorded_s: number; expected_s: number; gap_count: number }[],
): Coverage {
  let recordedS = 0;
  let expectedS = 0;
  let gapCount = 0;
  for (const item of items) {
    recordedS += item.recorded_s;
    expectedS += item.expected_s;
    gapCount += item.gap_count;
  }
  return { recordedS, expectedS, gapCount };
}
