// The one time range of all pages (web_interface_shell.md §5), as the address
// carries it: `?range=7d` for a preset, `?from=2026-12-01T06:00&to=…` for a
// range of its own, nothing for the default. A link therefore reproduces the
// view. Pure, so vitest tests it; `range.svelte.ts` binds it to the router.
import {
  ceilHour,
  formatWall,
  parseWall,
  startOfDayAfter,
  type Wall,
  wallTime,
  zonedTime,
} from "./zone.ts";

export const PRESETS = ["today", "24h", "7d", "30d", "season"] as const;
export type Preset = (typeof PRESETS)[number];

/** What an address without a range means. */
export const DEFAULT_PRESET: Preset = "today";

/** The month the season of a year starts in (1 March, as the click prototype has it). */
export const SEASON_START_MONTH = 3;

export type RangeChoice =
  | { kind: "preset"; preset: Preset }
  /** Local wall times in the zone the charts are read in, `from` inclusive, `to` exclusive. */
  | { kind: "custom"; from: Wall; to: Wall };

/** A range as the API takes it: `from` inclusive, `to` exclusive, both on a whole hour. */
export interface TimeWindow {
  from: Date;
  to: Date;
}

/** The address parameters as the router hands them out: read-only. */
export interface Params {
  get(name: string): string | null;
  toString(): string;
}

function isPreset(value: string | null): value is Preset {
  return (PRESETS as readonly string[]).includes(value ?? "");
}

function wallOrder(wall: Wall): number {
  return Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour);
}

/** The range an address names; anything unreadable or empty is the default preset. */
export function parseRange(params: Params): RangeChoice {
  const from = parseWall(params.get("from"));
  const to = parseWall(params.get("to"));
  if (from && to && wallOrder(to) > wallOrder(from)) return { kind: "custom", from, to };
  const preset = params.get("range");
  return { kind: "preset", preset: isPreset(preset) ? preset : DEFAULT_PRESET };
}

/** The address parameters with the range set and every other parameter kept. */
export function withRange(params: Params, choice: RangeChoice): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  next.delete("range");
  next.delete("from");
  next.delete("to");
  if (choice.kind === "custom") {
    next.set("from", formatWall(choice.from));
    next.set("to", formatWall(choice.to));
  } else if (choice.preset !== DEFAULT_PRESET) {
    next.set("range", choice.preset);
  }
  return next;
}

/** The query string (with `?`, or empty) that carries only the range, for links between pages. */
export function rangeSearch(params: Params): string {
  const text = withRange(new URLSearchParams(), parseRange(params)).toString();
  return text === "" ? "" : `?${text}`;
}

/**
 * The hours a choice covers at `now` in a zone. Presets end with the running
 * day or hour, so the newest detections are inside:
 *
 * - `today`: the local day of `now`.
 * - `24h`: the 24 whole hours that end with the running hour.
 * - `7d`, `30d`: that many local days, the last one today.
 * - `season`: from 1 March (of last year before March) to the end of today.
 */
export function resolveRange(choice: RangeChoice, now: Date, zone: string): TimeWindow {
  if (choice.kind === "custom") {
    return { from: zonedTime(choice.from, zone), to: zonedTime(choice.to, zone) };
  }
  const tomorrow = startOfDayAfter(now, 1, zone);
  switch (choice.preset) {
    case "today":
      return { from: startOfDayAfter(now, 0, zone), to: tomorrow };
    case "24h": {
      const to = ceilHour(now);
      return { from: new Date(to.getTime() - 24 * 3_600_000), to };
    }
    case "7d":
      return { from: startOfDayAfter(now, -6, zone), to: tomorrow };
    case "30d":
      return { from: startOfDayAfter(now, -29, zone), to: tomorrow };
    case "season": {
      const wall = wallTime(now, zone);
      const year = wall.month >= SEASON_START_MONTH ? wall.year : wall.year - 1;
      return {
        from: zonedTime({ year, month: SEASON_START_MONTH, day: 1, hour: 0 }, zone),
        to: tomorrow,
      };
    }
  }
}

/** The year whose season a `season` range at `now` covers. */
export function seasonYear(now: Date, zone: string): number {
  const wall = wallTime(now, zone);
  return wall.month >= SEASON_START_MONTH ? wall.year : wall.year - 1;
}

export type Bucket = "hour" | "day" | "week";

/** The bucket a timeline draws a window in: hours up to two days, days up to a quarter, weeks beyond. */
export function bucketOf(window: TimeWindow): Bucket {
  const hours = (window.to.getTime() - window.from.getTime()) / 3_600_000;
  if (hours <= 48) return "hour";
  if (hours <= 24 * 92) return "day";
  return "week";
}

/** The window as the wall times of a zone, for the fields of a range of its own. */
export function windowWalls(window: TimeWindow, zone: string): { from: Wall; to: Wall } {
  return { from: wallTime(window.from, zone), to: wallTime(window.to, zone) };
}
