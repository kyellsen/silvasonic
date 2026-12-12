// The download of detections (`GET /detections/export`): a plain link with the
// same filter parameters as the host page's `GET /detections` list, so the file
// holds the detections the list shows, oldest first, whatever its order. On
// Discover at `all` it asks for the animal species categories only, matching
// the list; sound classes are exported under their own entry. On a species or
// recording page it carries that page's preset filter. The browser saves the
// file as it arrives; the page holds none of it.
import { API_BASE, type Schemas } from "#lib/api/client.ts";
import type { paths } from "#lib/api/schema.d.ts";
import type { TimeWindow } from "#lib/range/range.ts";
import { analyzerParam, type Filters, reviewStateParam, speciesCategories } from "./filters.ts";

export const EXPORT_FORMATS = ["csv", "ndjson"] as const;
export type ExportFormat = (typeof EXPORT_FORMATS)[number];

/** The query of `GET /detections/export`, as the contract types it. */
export type ExportQuery = paths["/detections/export"]["get"]["parameters"]["query"];

/** Filter parameters shared by `GET /detections` and `GET /detections/export`. */
export type ExportScope = Omit<ExportQuery, "format" | "lang">;

/** Filter query of Discover's detection list for `window` and `filters`. */
export function discoverListFilter(
  filters: Filters,
  window: TimeWindow,
  categories?: readonly Schemas["CategoryStats"][],
): ExportScope {
  return {
    from: window.from.toISOString(),
    to: window.to.toISOString(),
    category: speciesCategories(filters.group, categories),
    analyzer: analyzerParam(filters.analyzer),
    species_id: filters.species ? [filters.species] : undefined,
    microphone_id: filters.microphone ? [filters.microphone] : undefined,
    min_confidence: filters.confidence ?? undefined,
    review_state: reviewStateParam(filters.review),
  };
}

/** Filter query of a species page's detection list for `speciesId` in `window`, optionally narrowed to one analyzer. */
export function speciesListFilter(
  speciesId: string,
  window: TimeWindow,
  analyzer: Schemas["Analyzer"] | null = null,
): ExportScope {
  const scope: ExportScope = {
    from: window.from.toISOString(),
    to: window.to.toISOString(),
    species_id: [speciesId],
  };
  const analyzers = analyzerParam(analyzer);
  if (analyzers) scope.analyzer = analyzers;
  return scope;
}

/** Filter query of a recording page's detection list for `recordingId`. */
export function recordingListFilter(recordingId: string): ExportScope {
  return {
    recording_id: recordingId,
  };
}

/**
 * The export's query for any page's detection list `scope`, with names in
 * `lang`, the app's language: a link cannot set the `Accept-Language` the
 * client sends, and the browser's may differ.
 */
export function exportQueryFor(
  format: ExportFormat,
  scope: ExportScope,
  lang: string,
): ExportQuery {
  return {
    format,
    lang,
    ...scope,
  };
}

/**
 * The export's query for Discover's list of `window` narrowed by `filters`,
 * with names in `lang`.
 */
export function exportQuery(
  format: ExportFormat,
  filters: Filters,
  window: TimeWindow,
  lang: string,
  categories?: readonly Schemas["CategoryStats"][],
): ExportQuery {
  return exportQueryFor(format, discoverListFilter(filters, window, categories), lang);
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
