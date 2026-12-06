// Instants for a person, in the active locale and the zone the charts are
// read in. Everything goes through Intl; no pattern is assembled by hand.

/** The zone of the device the page is read on. */
export const DEVICE_ZONE = Intl.DateTimeFormat().resolvedOptions().timeZone;

/** Whether two instants fall on the same day in a zone. */
export function sameDay(a: Date, b: Date, zone: string): boolean {
  const day = (instant: Date) => format(instant, "en-CA", zone, { dateStyle: "short" });
  return day(a) === day(b);
}

function format(instant: Date, locale: string, zone: string, options: Intl.DateTimeFormatOptions) {
  return new Intl.DateTimeFormat(locale, { timeZone: zone, ...options }).format(instant);
}

/** `14:20`. */
export function formatTime(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, { hour: "2-digit", minute: "2-digit" });
}

/** `14:20:07`, where a row is a few seconds long. */
export function formatTimeExact(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

/** `5 Dec 2026`. */
export function formatDate(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, { day: "numeric", month: "short", year: "numeric" });
}

/** `Sat, 5 Dec`. */
export function formatDay(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, { weekday: "short", day: "numeric", month: "short" });
}

/** `5/12` or `5.12.`, where a chart has little room under a day. */
export function formatDayNumeric(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, { day: "numeric", month: "numeric" });
}

/** A zone the browser can reckon in, or null: one it does not know would make `Intl` throw. */
export function knownZone(zone: string | null | undefined): string | null {
  if (!zone) return null;
  try {
    new Intl.DateTimeFormat("en", { timeZone: zone });
    return zone;
  } catch {
    return null;
  }
}

/** `5 Dec, 14:20`. */
export function formatDateTime(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** `5 Dec, 14:20:07`. */
export function formatDateTimeExact(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** `5 Dec 2026, 14:20:07`, for the details of one thing. */
export function formatDateTimeFull(instant: Date, locale: string, zone: string): string {
  return format(instant, locale, zone, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

const STEPS = [
  ["second", 60],
  ["minute", 60],
  ["hour", 24],
  ["day", 30],
  ["month", 12],
  ["year", Number.POSITIVE_INFINITY],
] as const;

/** How long ago (or ahead) an instant is, such as `2 min. ago`. */
export function formatRelative(instant: Date, now: Date, locale: string): string {
  const relative = new Intl.RelativeTimeFormat(locale, { numeric: "auto", style: "short" });
  let value = (instant.getTime() - now.getTime()) / 1000;
  for (const [unit, size] of STEPS) {
    if (Math.abs(value) < size) return relative.format(Math.round(value), unit);
    value /= size;
  }
  return relative.format(Math.round(value), "year");
}

/** A window such as `1 Dec, 06:00 – 3 Dec, 18:00`. */
export function formatWindow(from: Date, to: Date, locale: string, zone: string): string {
  return new Intl.DateTimeFormat(locale, {
    timeZone: zone,
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  }).formatRange(from, to);
}
