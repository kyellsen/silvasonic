// Durations for a person: the two largest units that are not zero, in the
// locale's short notation (`3 h 12 min`, `2 d 4 h`).

const UNITS = [
  ["day", 86_400],
  ["hour", 3_600],
  ["minute", 60],
  ["second", 1],
] as const;

function unit(value: number, name: string, locale: string): string {
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: name,
    unitDisplay: "short",
    maximumFractionDigits: 0,
  }).format(value);
}

/** A duration in seconds as its two largest units; zero is `0 s`. */
export function formatDuration(seconds: number, locale: string): string {
  let rest = Math.max(0, Math.round(seconds));
  const out: string[] = [];
  for (const [name, size] of UNITS) {
    const count = Math.floor(rest / size);
    rest -= count * size;
    if (count > 0 || (out.length === 0 && name === "second")) out.push(unit(count, name, locale));
    if (out.length === 2) break;
  }
  return out.join(" ");
}

/** A number of days such as `13 days`, with one decimal below ten. */
export function formatDays(days: number, locale: string): string {
  return new Intl.NumberFormat(locale, {
    style: "unit",
    unit: "day",
    unitDisplay: "long",
    maximumFractionDigits: days < 10 ? 1 : 0,
  }).format(days);
}

/** A sample rate such as `384 kHz`; the unit symbol is the same in every language. */
export function formatSampleRate(hz: number, locale: string): string {
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(hz / 1000);
  return `${number}\u00a0kHz`;
}
