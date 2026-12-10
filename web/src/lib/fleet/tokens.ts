// Follows the paginated `GET /station-tokens` listing to its end so a
// station's token panel never misses a token or says "no tokens" while later
// pages remain (the fleet contract has no `station_id` filter yet).
import type { ApiResult } from "#lib/api/client.ts";
import type { FleetSchemas } from "#lib/api/fleet.ts";

/** Page size asked of `GET /station-tokens` on each request. */
export const TOKEN_PAGE_LIMIT = 100;

export type TokenPageFetcher = (
  cursor: string | undefined,
  signal: AbortSignal,
) => Promise<ApiResult<FleetSchemas["StationTokenPage"]>>;

/**
 * Reads every page of `GET /station-tokens` until `next_cursor` is null.
 * Deduplicates tokens by `id` across pages, guards against repeated cursors,
 * and returns any non-ok page result as-is so an incomplete listing is never
 * shown as empty.
 */
export async function fetchAllStationTokens(
  fetchPage: TokenPageFetcher,
  signal: AbortSignal,
): Promise<ApiResult<FleetSchemas["StationTokenPage"]>> {
  const seenIds = new Set<string>();
  const seenCursors = new Set<string>();
  const items: FleetSchemas["StationToken"][] = [];
  let cursor: string | undefined;

  while (true) {
    if (signal.aborted) return { kind: "unreachable" };
    const result = await fetchPage(cursor, signal);
    if (result.kind !== "ok") return result;
    for (const token of result.data.items) {
      if (!seenIds.has(token.id)) {
        seenIds.add(token.id);
        items.push(token);
      }
    }
    const next = result.data.next_cursor;
    if (!next || seenCursors.has(next)) {
      return {
        kind: "ok",
        data: { items, next_cursor: null },
        response: result.response,
      };
    }
    seenCursors.add(next);
    cursor = next;
  }
}
