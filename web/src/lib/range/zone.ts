// Wall-clock arithmetic in an IANA time zone, on `Intl` alone. The statistics
// of the station are counted per UTC hour (detection_rollups), so a day or a
// preset must be turned into whole hours in the zone the charts are read in.
// Pure, so vitest tests it with fixed instants.

/** A local time as a clock in the zone shows it, to the hour. */
export interface Wall {
  year: number;
  /** 1 to 12. */
  month: number;
  day: number;
  hour: number;
}

const formatters = new Map<string, Intl.DateTimeFormat>();

function formatter(zone: string): Intl.DateTimeFormat {
  let found = formatters.get(zone);
  if (!found) {
    found = new Intl.DateTimeFormat("en-US", {
      timeZone: zone,
      hourCycle: "h23",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
    formatters.set(zone, found);
  }
  return found;
}

function parts(instant: Date, zone: string): Record<string, number> {
  const out: Record<string, number> = {};
  for (const part of formatter(zone).formatToParts(instant)) {
    if (part.type !== "literal") out[part.type] = Number(part.value);
  }
  return out;
}

/** What a clock in the zone shows at an instant. */
export function wallTime(instant: Date, zone: string): Wall {
  const p = parts(instant, zone);
  return { year: p.year ?? 0, month: p.month ?? 1, day: p.day ?? 1, hour: p.hour ?? 0 };
}

/** The zone's offset from UTC at an instant, in milliseconds (east is positive). */
export function offsetMs(instant: Date, zone: string): number {
  const p = parts(instant, zone);
  const asUtc = Date.UTC(
    p.year ?? 0,
    (p.month ?? 1) - 1,
    p.day ?? 1,
    p.hour ?? 0,
    p.minute ?? 0,
    p.second ?? 0,
  );
  return asUtc - Math.floor(instant.getTime() / 1000) * 1000;
}

/**
 * The instant at which a clock in the zone shows the wall time. A day or hour
 * out of range rolls over (day 0 is the last day of the month before). A time
 * a clock change skips resolves to the instant after the change.
 */
export function zonedTime(wall: Wall, zone: string): Date {
  const guess = Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour);
  const first = guess - offsetMs(new Date(guess), zone);
  return new Date(guess - offsetMs(new Date(first), zone));
}

/** The start of the local day that holds an instant. */
export function startOfDay(instant: Date, zone: string): Date {
  return zonedTime({ ...wallTime(instant, zone), hour: 0 }, zone);
}

/** The start of the local day `days` after the one that holds an instant. */
export function startOfDayAfter(instant: Date, days: number, zone: string): Date {
  const wall = wallTime(instant, zone);
  return zonedTime({ ...wall, day: wall.day + days, hour: 0 }, zone);
}

/** The next whole hour at or after an instant. Every zone the statistics accept is whole hours from UTC. */
export function ceilHour(instant: Date): Date {
  const hour = 3_600_000;
  return new Date(Math.ceil(instant.getTime() / hour) * hour);
}

/** A wall time as `YYYY-MM-DDTHH:00`, the notation of a `datetime-local` field. */
export function formatWall(wall: Wall): string {
  const two = (value: number): string => String(value).padStart(2, "0");
  return `${String(wall.year).padStart(4, "0")}-${two(wall.month)}-${two(wall.day)}T${two(wall.hour)}:00`;
}

const WALL = /^(\d{4})-(\d{2})-(\d{2})T(\d{2})(?::\d{2}(?::\d{2})?)?$/;

/** Reads `YYYY-MM-DDTHH`, with or without minutes and seconds, which are dropped; null for anything else. */
export function parseWall(text: string | null | undefined): Wall | null {
  const match = WALL.exec(text ?? "");
  if (!match) return null;
  const [year, month, day, hour] = match.slice(1).map(Number) as [number, number, number, number];
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23) return null;
  return { year, month, day, hour };
}
