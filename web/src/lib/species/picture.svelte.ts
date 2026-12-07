// Where a species' picture comes from, and which pictures did not load.
//
// A species from /species names its picture (`image_url`). A detection names
// only its species, so a row of detections asks the station's picture route of
// that species, /api/v1/species/{id}/image, which answers 404 while the station
// has no picture of it (ADR-0032; no field of the contract is needed). A
// picture that failed once is not asked for again while the page lives: a list
// of forty detections of one species without a picture then costs one request,
// and every row of it shows the placeholder at once.
import { SvelteSet } from "svelte/reactivity";
import { API_BASE } from "#lib/api/client.ts";

/** The station's route to the picture of a species. */
export function speciesPictureUrl(speciesId: string): string {
  return `${API_BASE}/species/${encodeURIComponent(speciesId)}/image`;
}

/** The pictures that did not load on this page: missing, refused or broken. */
const failed = new SvelteSet<string>();

/** Notes that a picture did not load; every view of it shows the placeholder. */
export function pictureFailed(url: string): void {
  failed.add(url);
}

/** The picture to show, or null for the placeholder. */
export function pictureToShow(url: string | null | undefined): string | null {
  if (!url || failed.has(url)) return null;
  return url;
}

/** Forgets the failed pictures (tests; a page reload does the same). */
export function forgetFailedPictures(): void {
  failed.clear();
}
