// Byte counts for a person: decimal units, as file managers show them; the
// number goes through Intl.NumberFormat in the active locale.

const UNITS = ["B", "kB", "MB", "GB", "TB"] as const;

/** A byte count such as `12.4 MB`, with a no-break space before the unit. */
export function formatBytes(bytes: number, locale: string): string {
  let value = Math.max(0, bytes);
  let unit = 0;
  while (value >= 1000 && unit < UNITS.length - 1) {
    value /= 1000;
    unit += 1;
  }
  const digits = unit === 0 || value >= 100 ? 0 : 1;
  const number = new Intl.NumberFormat(locale, {
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  }).format(value);
  return `${number}\u00a0${UNITS[unit]}`;
}
