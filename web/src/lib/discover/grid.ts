// The species tab of Discover: the species heard in the range as cards, in
// an order, optionally narrowed by a search or to species first detected ever
// in this period — all in the address beside the range and the group
// (filters.ts), so a link reproduces the grid.
import { oneOf, put } from "#lib/api/address.ts";
import type { ApiResult, Schemas } from "#lib/api/client.ts";
import { type Params, rangeSearch, type TimeWindow } from "#lib/range/range.ts";
import { analyzerOf } from "./filters.ts";

export const ORDERS = ["count", "recent", "first", "name"] as const;
export type Order = (typeof ORDERS)[number];

/** The `sort` of `GET /species` for each order. */
export const ORDER_PARAM = {
  count: "-detection_count",
  recent: "-last_detected_at",
  first: "-first_detected_at",
  name: "name",
} as const satisfies Record<Order, string>;

/** The search the API takes at most (`q` of `GET /species`). */
export const SEARCH_MAX = 100;

/** Safety cap on automatic pages walked while scanning the newest-first head of new species. */
export const MAX_NEW_SPECIES_PAGES = 20;

export interface GridChoice {
  order: Order;
  /** Part of a common or scientific name, or empty for every species. */
  search: string;
  /** Only species whose first-ever detection lies inside the chosen period. */
  newOnly: boolean;
}

export const NO_CHOICE: GridChoice = { order: "count", search: "", newOnly: false };

/** The order, search and new-only filter an address names; anything unreadable is the default. */
export function parseGrid(params: Params): GridChoice {
  return {
    order: oneOf(ORDERS, params.get("order"), NO_CHOICE.order),
    search: (params.get("q") ?? "").trim().slice(0, SEARCH_MAX),
    newOnly: params.get("new") === "1",
  };
}

/** The address parameters with the choice set and every other parameter kept. */
export function withGrid(params: Params, choice: GridChoice): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "order", choice.order === NO_CHOICE.order ? null : choice.order);
  const search = choice.search.trim().slice(0, SEARCH_MAX);
  put(next, "q", search === "" ? null : search);
  put(next, "new", choice.newOnly ? "1" : null);
  return next;
}

/**
 * Link to Discover › Species showing species first detected in the active
 * period (and analyzer, if one is chosen), newest first.
 */
export function newSpeciesHref(params: Params): string {
  const base = new URLSearchParams(rangeSearch(params).slice(1));
  put(base, "analyzer", analyzerOf(params));
  const next = withGrid(base, { order: "first", search: "", newOnly: true });
  const search = next.toString();
  return `/discover/species${search === "" ? "" : `?${search}`}`;
}

function parseTimestamp(value: string | null | undefined): number | null {
  if (!value) return null;
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? null : ms;
}

/** Whether a species' first-ever detection lies inside the half-open period `[from, to)`. */
export function isNewInPeriod(
  species: Pick<Schemas["Species"], "stats">,
  window: Pick<TimeWindow, "from" | "to">,
): boolean {
  const firstEver = parseTimestamp(species.stats?.first_ever_detected_at);
  if (firstEver === null) return false;
  return firstEver >= window.from.getTime() && firstEver < window.to.getTime();
}

/**
 * The cards in the order they came, each species once. The list is ordered by
 * counts that can change between two pages, so *Show more* can bring back a
 * species already shown; the first card stays, the repeat is left out.
 */
export function oncePerSpecies<T extends { id: string }>(items: readonly T[]): T[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    if (seen.has(item.id)) return false;
    seen.add(item.id);
    return true;
  });
}

export type SpeciesPageAsk = (
  cursor: string | undefined,
  signal: AbortSignal,
) => Promise<ApiResult<{ items: Schemas["Species"][]; next_cursor: string | null }>>;

/**
 * Pages `GET /species` ordered by `-first_detected_at` without a window (so the
 * station orders strictly by `first_ever_detected_at` descending) and collects
 * every species whose `first_ever_detected_at` falls in `[window.from, window.to)`.
 *
 * Species first detected at or after `window.to` (only on a past custom range)
 * are skipped; the first species with `first_ever_detected_at < window.from`
 * (or absent) ends paging immediately without requesting further pages.
 */
export async function collectNewSpeciesPage(
  fetchPage: SpeciesPageAsk,
  window: Pick<TimeWindow, "from" | "to">,
  {
    cursor,
    signal,
    maxPages = MAX_NEW_SPECIES_PAGES,
  }: {
    cursor?: string;
    signal: AbortSignal;
    maxPages?: number;
  },
): Promise<ApiResult<{ items: Schemas["Species"][]; next_cursor: string | null }>> {
  const fromMs = window.from.getTime();
  const toMs = window.to.getTime();
  const collected: Schemas["Species"][] = [];
  let nextCursor = cursor;
  let lastResponse: Response | null = null;

  for (let page = 0; page < maxPages; page += 1) {
    const result = await fetchPage(nextCursor, signal);
    if (result.kind !== "ok") return result;
    lastResponse = result.response;

    let stopped = false;
    for (const item of result.data.items) {
      const firstEver = parseTimestamp(item.stats?.first_ever_detected_at);
      if (firstEver === null || firstEver < fromMs) {
        stopped = true;
        break;
      }
      if (firstEver >= toMs) continue;
      collected.push(item);
    }

    if (stopped || result.data.next_cursor === null || result.data.items.length === 0) {
      return {
        kind: "ok",
        data: { items: oncePerSpecies(collected), next_cursor: null },
        response: lastResponse,
      };
    }
    nextCursor = result.data.next_cursor;
  }

  return {
    kind: "ok",
    data: { items: oncePerSpecies(collected), next_cursor: nextCursor ?? null },
    response: lastResponse ?? new Response(),
  };
}

/**
 * Orders an already collected new-species list when the chosen order is not
 * `first` (the `-first_detected_at` order the API already returned).
 */
export function sortNewSpecies(
  items: readonly Schemas["Species"][],
  order: Order,
  locale: string,
): Schemas["Species"][] {
  if (order === "first") return [...items];
  const sorted = [...items];
  if (order === "count") {
    sorted.sort(
      (a, b) =>
        (b.stats?.detection_count ?? 0) - (a.stats?.detection_count ?? 0) ||
        a.id.localeCompare(b.id),
    );
  } else if (order === "recent") {
    sorted.sort((a, b) => {
      const aMs = parseTimestamp(a.stats?.last_detected_at) ?? -1;
      const bMs = parseTimestamp(b.stats?.last_detected_at) ?? -1;
      return bMs - aMs || a.id.localeCompare(b.id);
    });
  } else {
    sorted.sort(
      (a, b) => a.common_name.localeCompare(b.common_name, locale) || a.id.localeCompare(b.id),
    );
  }
  return sorted;
}
