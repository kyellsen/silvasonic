// The Wi-Fi country (ADR-0048 §2.6): the codes to choose from, their names in
// the language of the interface, and the country the station's time zone
// proposes. The table of time zones and countries is `countries-and-timezones`
// (IANA's data); only the Network page loads it, as a chunk of its own.
import type * as CountriesAndTimezones from "countries-and-timezones";

export type Countries = typeof CountriesAndTimezones;

/** Loads the table; the page calls it once it opens. */
export function loadCountries(): Promise<Countries> {
  return import("countries-and-timezones");
}

/** A country's name in `locale`, or its code where the browser knows none. */
export function countryName(code: string, locale: string): string {
  try {
    return new Intl.DisplayNames([locale], { type: "region" }).of(code) ?? code;
  } catch {
    return code;
  }
}

/** Every country of the table as an option, by name in `locale`. */
export function countryOptions(
  countries: Countries,
  locale: string,
): { value: string; label: string }[] {
  const names = new Intl.DisplayNames([locale], { type: "region" });
  const collator = new Intl.Collator(locale);
  return Object.keys(countries.getAllCountries())
    .map((code) => ({ value: code, label: names.of(code) ?? code }))
    .sort((a, b) => collator.compare(a.label, b.label));
}

/**
 * The country to propose for the station's time zone, or null when there is
 * nothing to propose: no zone, a zone of no country (`UTC`), or a country
 * already set that the zone spans (Europe/Zurich covers CH, DE and LI). The
 * station never sets it by itself, and neither does the page.
 */
export function countryProposal(
  countries: Countries,
  zone: string | null,
  current: string | null,
): string | null {
  if (zone === null) return null;
  const main = countries.getCountryForTimezone(zone);
  if (main === null) return null;
  if (current !== null && countries.getCountriesForTimezone(zone).some((c) => c.id === current)) {
    return null;
  }
  return main.id;
}
