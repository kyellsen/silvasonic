<script lang="ts">
// Discover › Species: the species of the group heard in the time range, as
// cards with picture, names, detections and the last time heard. A card
// leads to the species' page. The order and a search by name are in the
// address (lib/discover/grid.ts) beside the range and the group.
//
// A few hundred species stay usable on a phone: the cards come 48 at a time
// with *Show more*, the search narrows them on the station (`q`), and a
// picture is read only once its card comes near the screen.
//
// "All" means the animal species: sound classes such as engines or speech
// are no species and stay in the list of detections (filters.ts).
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import AnalyzerFilter from "#lib/discover/AnalyzerFilter.svelte";
import { discoverCategories } from "#lib/discover/categories.svelte.ts";
import DiscoverHead from "#lib/discover/DiscoverHead.svelte";
import {
  analyzerOf,
  analyzerParam,
  categoryValidation,
  type Group,
  groupOf,
  isUnvalidated,
  speciesCategories,
  withAnalyzer,
  withGroup,
} from "#lib/discover/filters.ts";
import {
  collectNewSpeciesPage,
  type GridChoice,
  isNewInPeriod,
  ORDER_PARAM,
  ORDERS,
  type Order,
  oncePerSpecies,
  parseGrid,
  SEARCH_MAX,
  sortNewSpecies,
  withGrid,
} from "#lib/discover/grid.ts";
import SpeciesCard from "#lib/discover/SpeciesCard.svelte";
import UnvalidatedNotice from "#lib/discover/UnvalidatedNotice.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { speciesPath } from "#lib/shell/nav.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

/** Cards per request: a whole number of rows at two, three, four and six across. */
const PAGE_SIZE = 48;
/** How long typing rests before the search is asked for. */
const SEARCH_PAUSE_MS = 300;

const ORDER_LABELS: Record<Order, () => string> = {
  count: () => m.discover_order_count(),
  recent: () => m.discover_order_recent(),
  first: () => m.ov_order_first(),
  name: () => m.discover_order_name(),
};

const listing = new Listing<Schemas["Species"]>();

let group = $derived(groupOf(page.url.searchParams));
let chosenAnalyzer = $derived(analyzerOf(page.url.searchParams));
let categories = $derived(speciesCategories(group, discoverCategories.items));
let categoriesKey = $derived(categories.join(","));
let unvalidated = $derived(
  isUnvalidated(categoryValidation(discoverCategories.items, group === "all" ? null : group)),
);
let choice = $derived(parseGrid(page.url.searchParams));
let requestOrder = $derived<Order>(choice.newOnly ? "first" : choice.order);
let key = $derived(
  `${group}|${categoriesKey}|${chosenAnalyzer ?? ""}|${choice.newOnly ? "1" : "0"}|${requestOrder}|${choice.search}`,
);

function load(): void {
  const window = range.window;
  const from = window.from.toISOString();
  const to = window.to.toISOString();
  const category = categories;
  const analyzer = analyzerParam(chosenAnalyzer);
  const { order, search, newOnly } = choice;
  const q = search === "" ? undefined : search;
  if (newOnly) {
    // Omitting from/to makes `-first_detected_at` order strictly by
    // `first_ever_detected_at` descending on the Station API, so paging stops
    // at the first species older than the chosen period.
    void listing.load((cursor, signal) =>
      collectNewSpeciesPage(
        (pageCursor, pageSignal) =>
          call(
            api.GET("/species", {
              params: {
                query: {
                  category,
                  analyzer,
                  q,
                  sort: ORDER_PARAM.first,
                  limit: PAGE_SIZE,
                  cursor: pageCursor,
                },
              },
              signal: pageSignal,
            }),
          ),
        window,
        { cursor, signal },
      ),
    );
    return;
  }
  void listing.load((cursor, signal) =>
    call(
      api.GET("/species", {
        params: {
          query: {
            from,
            to,
            category,
            analyzer,
            q,
            sort: ORDER_PARAM[order],
            limit: PAGE_SIZE,
            cursor,
          },
        },
        signal,
      }),
    ),
  );
}

// Reads again when the range, the group, the order or the search changes;
// the clock alone does not, so that the cards do not move under the reader.
$effect(() => {
  void range.key;
  void key;
  untrack(load);
});

// Leaving the page calls off the list's request still under way.
$effect(() => () => listing.abort());

function hrefOf(chosen: Group): string {
  return addressOf(withGroup(page.url.searchParams, chosen));
}

function addressOf(params: URLSearchParams): string {
  const search = params.toString();
  return `${page.url.pathname}${search === "" ? "" : `?${search}`}`;
}

function speciesHref(id: string): string {
  const base = range.href(speciesPath(id));
  if (chosenAnalyzer === null) return base;
  const [pathname, search = ""] = base.split("?");
  const next = withAnalyzer(new URLSearchParams(search), chosenAnalyzer).toString();
  return `${pathname}${next === "" ? "" : `?${next}`}`;
}

function set(change: Partial<GridChoice>, replace = false): void {
  const params = withGrid(page.url.searchParams, { ...choice, ...change });
  // The page stays the same: scroll position and focus stay where they are.
  void goto(addressOf(params), { replace, reset: false });
}

// The search field: what is typed, and the address once typing rests. Typing
// replaces the address rather than adding a step to the history per letter.
let typed = $state(untrack(() => choice.search));
let pause: ReturnType<typeof setTimeout> | null = null;

$effect(() => {
  // Back and forward change the search under the field: follow it.
  const search = choice.search;
  untrack(() => {
    if (pause === null && typed.trim() !== search) typed = search;
  });
});

function oninput(): void {
  if (pause !== null) clearTimeout(pause);
  pause = setTimeout(() => {
    pause = null;
    set({ search: typed }, true);
  }, SEARCH_PAUSE_MS);
}

$effect(() => () => {
  if (pause !== null) clearTimeout(pause);
});

let orderOptions = $derived(
  ORDERS.map((order) => ({ value: order, label: ORDER_LABELS[order]() })),
);
</script>

<DiscoverHead {hrefOf} />

<AnalyzerFilter class="mb-4" />

<form
  aria-label={m.discover_filters()}
  class="mb-5 grid grid-cols-2 items-end gap-3 lg:grid-cols-4"
  onsubmit={(event) => event.preventDefault()}
  role="search"
  data-testid="species-filters"
>
  <label class="col-span-2 block min-w-0 text-sm">
    <span class="text-muted-foreground">{m.discover_species_search()}</span>
    <input
      type="search"
      class="mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-3 text-base"
      placeholder={m.discover_species_search_hint()}
      maxlength={SEARCH_MAX}
      autocomplete="off"
      bind:value={typed}
      {oninput}
      data-testid="species-search"
    />
  </label>
  <div class="col-span-2 min-w-0">
    <SelectField
      label={m.list_sort()}
      value={choice.order}
      options={orderOptions}
      onchange={(value) => set({ order: value as Order })}
      testid="species-order"
    />
  </div>
  <label class="col-span-2 flex min-h-11 items-center gap-2.5 text-base">
    <input
      type="checkbox"
      class="size-5 accent-primary"
      checked={choice.newOnly}
      onchange={(event) => set({ newOnly: event.currentTarget.checked })}
      data-testid="species-new-only"
    />
    {m.ov_species_new_only()}
  </label>
</form>

<UnvalidatedNotice show={unvalidated} />

<Panel title={m.discover_species_title()} follows="range">
  <QueryView state={listing.state} lines={8}>
    {#snippet children(answer)}
      {@const deduped = oncePerSpecies(answer.items)}
      {@const items = choice.newOnly ? sortNewSpecies(deduped, choice.order, i18n.locale) : deduped}
      {@const shown = { ...answer, items }}
      <!-- Counts can change between two pages: a species comes once (grid.ts). -->
      {#if shown.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="species-none">
          {#if choice.newOnly}
            {choice.search === "" ? m.ov_species_none_new() : m.ov_species_none_new_search()}
          {:else}
            {choice.search === "" ? m.overview_top_species_none() : m.discover_species_none_search()}
          {/if}
        </p>
      {:else}
        <ul
          class="grid grid-cols-2 gap-3 transition-opacity aria-busy:opacity-60 sm:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-6"
          aria-busy={listing.busy}
          data-testid="species-grid"
        >
          {#each shown.items as species (species.id)}
            <li>
              <SpeciesCard
                {species}
                href={speciesHref(species.id)}
                isNew={isNewInPeriod(species, range.window)}
              />
            </li>
          {/each}
        </ul>
        <ListFooter {listing} {shown} failed={m.discover_species_more_failed()} />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
