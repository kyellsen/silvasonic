// Numbers for a person, through Intl.NumberFormat in the active locale.

/** A value in the locale's notation, without a unit. */
export function formatNumber(value: number, locale: string, digits = 0): string {
  return new Intl.NumberFormat(locale, {
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  }).format(value);
}

/** A share given as 0 to 100, such as `64 %`. */
export function formatPercent(percent: number, locale: string, digits = 0): string {
  return new Intl.NumberFormat(locale, {
    style: "percent",
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  }).format(percent / 100);
}

/** A confidence given as 0 to 1, such as `87 %`. */
export function formatConfidence(confidence: number, locale: string): string {
  return formatPercent(confidence * 100, locale);
}
