// Paged detection loader for the recording inspector's spectrogram overlay.
// Reads every page of a recording's detections up to `INSPECTOR_MAX_DETECTIONS`
// so dense recordings (e.g. ultrasonic bat passes) show more than the first
// page while keeping inspector memory and request count bounded.
import type { ApiResult, Schemas } from "#lib/api/client.ts";

/** Maximum detections read for one recording in the inspector. */
export const INSPECTOR_MAX_DETECTIONS = 1000;

/** Page size per `/detections` request (API maximum is 500). */
export const INSPECTOR_DETECTION_PAGE_SIZE = 500;

export interface RecordingDetections {
  recordingId: string;
  items: Schemas["Detection"][];
  /** True when the recording has more detections beyond `INSPECTOR_MAX_DETECTIONS`. */
  truncated: boolean;
}

export type FetchDetectionsPage = (
  cursor: string | undefined,
  limit: number,
  signal: AbortSignal,
) => Promise<ApiResult<Schemas["DetectionPage"]>>;

/**
 * Reads every page of a recording's detections up to `maxItems` (default 1000).
 * Reports `truncated: true` when a `next_cursor` remains after reaching the cap
 * or when a page returns more items than fit within `maxItems`.
 */
export async function fetchRecordingDetections(
  recordingId: string,
  fetchPage: FetchDetectionsPage,
  signal: AbortSignal,
  {
    maxItems = INSPECTOR_MAX_DETECTIONS,
    pageSize = INSPECTOR_DETECTION_PAGE_SIZE,
  }: { maxItems?: number; pageSize?: number } = {},
): Promise<ApiResult<RecordingDetections>> {
  const items: Schemas["Detection"][] = [];
  const seenCursors = new Set<string>();
  let cursor: string | undefined;
  let lastResponse: Response | null = null;

  while (items.length < maxItems) {
    if (signal.aborted) return { kind: "unreachable" };
    const limit = Math.min(pageSize, maxItems - items.length);
    const result = await fetchPage(cursor, limit, signal);
    if (result.kind !== "ok") return result;
    lastResponse = result.response;

    const remaining = maxItems - items.length;
    const pageItems = result.data.items;
    if (pageItems.length > remaining) {
      items.push(...pageItems.slice(0, remaining));
      return {
        kind: "ok",
        data: { recordingId, items, truncated: true },
        response: lastResponse,
      };
    }
    items.push(...pageItems);

    const next = result.data.next_cursor;
    if (next === null) {
      return {
        kind: "ok",
        data: { recordingId, items, truncated: false },
        response: lastResponse,
      };
    }
    if (items.length >= maxItems || pageItems.length === 0 || seenCursors.has(next)) {
      return {
        kind: "ok",
        data: { recordingId, items, truncated: true },
        response: lastResponse,
      };
    }
    seenCursors.add(next);
    cursor = next;
  }

  return {
    kind: "ok",
    data: { recordingId, items, truncated: false },
    response: lastResponse as Response,
  };
}
