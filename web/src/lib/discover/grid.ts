// The species tab of Discover: the species heard in the range as cards, in
// an order and narrowed by a search, both in the address beside the range
// and the group (filters.ts), so a link reproduces the grid.
import { oneOf, put } from "#lib/api/address.ts";
import type { Params } from "#lib/range/range.ts";

export const ORDERS = ["count", "recent", "name"] as const;
export type Order = (typeof ORDERS)[number];

/** The `sort` of `GET /species` for each order. */
export const ORDER_PARAM = {
  count: "-detection_count",
  recent: "-last_detected_at",
  name: "name",
} as const satisfies Record<Order, string>;

/** The search the API takes at most (`q` of `GET /species`). */
export const SEARCH_MAX = 100;

export interface GridChoice {
  order: Order;
  /** Part of a common or scientific name, or empty for every species. */
  search: string;
}

export const NO_CHOICE: GridChoice = { order: "count", search: "" };

/** The order and search an address names; anything unreadable is the default. */
export function parseGrid(params: Params): GridChoice {
  return {
    order: oneOf(ORDERS, params.get("order"), NO_CHOICE.order),
    search: (params.get("q") ?? "").trim().slice(0, SEARCH_MAX),
  };
}

/** The address parameters with the choice set and every other parameter kept. */
export function withGrid(params: Params, choice: GridChoice): URLSearchParams {
  const next = new URLSearchParams(params.toString());
  put(next, "order", choice.order === NO_CHOICE.order ? null : choice.order);
  const search = choice.search.trim().slice(0, SEARCH_MAX);
  put(next, "q", search === "" ? null : search);
  return next;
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
