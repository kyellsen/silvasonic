// When the clean-up of the station's storage begins, in words. A forecast
// years ahead is not worth a count of days: past a year it says so.
import { formatDays } from "#lib/format/duration.ts";
import { formatPercent } from "#lib/format/number.ts";
import { m } from "#lib/paraglide/messages.js";

/** Beyond this many days the forecast says "more than a year". */
export const FORECAST_LIMIT_DAYS = 365;

export function cleanupForecast(days: number, warningPercent: number, locale: string): string {
  const percent = formatPercent(warningPercent, locale);
  if (days > FORECAST_LIMIT_DAYS) return m.storage_cleanup_after_year({ percent });
  return m.storage_cleanup_in({ percent, days: formatDays(days, locale) });
}
