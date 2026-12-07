// Where a species' picture comes from, and which pictures did not load.
//
// A species from /species names its picture (`image_url`). A detection names
// only its species, so a row of detections guesses the station's picture
// route of that species, /api/v1/species/{id}/image, which answers 404 while
// the station has no picture of it (ADR-0032; no field of the contract is
// needed).
//
// A picture that failed is shown as the placeholder for a while
// (FAILURE_MS), so a row mounted meanwhile (*Show more*, the next page, the
// Overview read again) does not ask again; then it is asked for again, since
// a station fetches its pictures in the background and a 502 or a timeout
// passes. A failure of a guessed address never hides a picture the contract
// names: the guess may only have come too early. A picture that loads clears
// its failure everywhere, guessed or named.
import { SvelteMap } from "svelte/reactivity";
import { API_BASE } from "#lib/api/client.ts";

/** How long a picture that failed stays the placeholder before it is asked for again. */
export const FAILURE_MS = 5 * 60_000;

/** The station's route to the picture of a species. */
export function speciesPictureUrl(speciesId: string): string {
  return `${API_BASE}/species/${encodeURIComponent(speciesId)}/image`;
}

/** Whether an address was named by the contract or guessed from a species' id. */
export type Source = "named" | "guessed";

/** The pictures that did not load, by source and address, with the timer that forgets each. */
const failed: Record<Source, SvelteMap<string, ReturnType<typeof setTimeout>>> = {
  named: new SvelteMap(),
  guessed: new SvelteMap(),
};

/** Notes that a picture did not load; every view of it shows the placeholder for a while. */
export function pictureFailed(url: string, source: Source = "named"): void {
  const failures = failed[source];
  clearTimeout(failures.get(url));
  failures.set(
    url,
    setTimeout(() => failures.delete(url), FAILURE_MS),
  );
}

/** Notes that a picture loaded: no view of it shows the placeholder any more. */
export function pictureLoaded(url: string): void {
  for (const failures of Object.values(failed)) {
    clearTimeout(failures.get(url));
    failures.delete(url);
  }
}

/**
 * The picture to show, or null for the placeholder. A named picture yields
 * only to its own failure; a guessed one to any failure of its address.
 */
export function pictureToShow(
  url: string | null | undefined,
  source: Source = "named",
): string | null {
  if (!url || failed.named.has(url)) return null;
  if (source === "guessed" && failed.guessed.has(url)) return null;
  return url;
}

/** Forgets every failed picture (tests; a page reload does the same). */
export function forgetFailedPictures(): void {
  for (const failures of Object.values(failed)) {
    for (const timer of failures.values()) clearTimeout(timer);
    failures.clear();
  }
}
