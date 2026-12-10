// The download of Discover's detections (`GET /detections/export`): a plain
// link with the time range and the filters of the list, so the file holds the
// detections the list shows, oldest first, whatever its order. At `all` it
// asks for the animal species categories only, matching the list; sound classes
// are exported under their own entry. The browser saves the file as it arrives;
// the page holds none of it.
import { API_BASE, type Schemas } from "#lib/api/client.ts";
import type { paths } from "#lib/api/schema.d.ts";
import type { TimeWindow } from "#lib/range/range.ts";
import { type Filters, reviewStateParam, speciesCategories } from "./filters.ts";

export const EXPORT_FORMATS = ["csv", "ndjson"] as const;
export type ExportFormat = (typeof EXPORT_FORMATS)[number];

/** The query of `GET /detections/export`, as the contract types it. */
export type ExportQuery = paths["/detections/export"]["get"]["parameters"]["query"];

/**
 * The export's query for the list of `window` narrowed by `filters`, with
 * names in `lang`, the app's language: a link cannot set the
 * `Accept-Language` the client sends, and the browser's may differ.
 */
export function exportQuery(
  format: ExportFormat,
  filters: Filters,
  window: TimeWindow,
  lang: string,
  categories?: readonly Schemas["CategoryStats"][],
): ExportQuery {
  return {
    format,
    lang,
    from: window.from.toISOString(),
    to: window.to.toISOString(),
    category: speciesCategories(filters.group, categories),
    species_id: filters.species ? [filters.species] : undefined,
    microphone_id: filters.microphone ? [filters.microphone] : undefined,
    min_confidence: filters.confidence ?? undefined,
    review_state: reviewStateParam(filters.review),
  };
}

/**
 * The address of the file. A list is one parameter with commas, as the
 * contract writes it (`style: form, explode: false`) and the client sends it.
 */
export function exportHref(query: ExportQuery): string {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(query)) {
    if (value === undefined) continue;
    params.set(name, Array.isArray(value) ? value.join(",") : String(value));
  }
  return `${API_BASE}/detections/export?${params.toString()}`;
}
