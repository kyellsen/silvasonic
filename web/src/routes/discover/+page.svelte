<script lang="ts">
// Discover (web_interface_shell.md §8): the detections of the time range as a
// list, narrowed by the animal group, a species, a microphone and a least
// confidence, in the chosen order. A row opens in the inspector, with its
// clip. The filters are in the address (lib/discover/filters.ts).
//
// The animal group is a species category. `GET /detections` has no filter
// for it, so the page reads the species of the group that were detected in
// the range (the list the species filter offers anyway) and asks for the
// detections of those.
import { untrack } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Listing } from "#lib/api/listing.svelte.ts";
import { Query } from "#lib/api/query.svelte.ts";
import DetectionRow from "#lib/components/DetectionRow.svelte";
import ListFooter from "#lib/components/ListFooter.svelte";
import PageHead from "#lib/components/PageHead.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import {
  CONFIDENCE_STEPS,
  categoryOf,
  type Filters,
  filtersKey,
  GROUPS,
  type Group,
  NO_FILTERS,
  narrows,
  parseFilters,
  SORT_PARAM,
  SORTS,
  type Sort,
  withFilters,
} from "#lib/discover/filters.ts";
import { formatConfidence } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

/** Detections per request; *Show more* reads the next ones. */
const PAGE_SIZE = 50;
/** The most species one request returns; a group with more is cut there. */
const SPECIES_LIMIT = 500;

interface Option {
  value: string;
  label: string;
}

const GROUP_LABELS: Record<Group, () => string> = {
  all: () => m.discover_group_all(),
  birds: () => m.discover_group_birds(),
  bats: () => m.discover_group_bats(),
};
const SORT_LABELS: Record<Sort, () => string> = {
  newest: () => m.list_sort_newest(),
  oldest: () => m.list_sort_oldest(),
  confidence: () => m.discover_sort_confidence(),
};

const species = new Query<Schemas["SpeciesPage"]>();
const listing = new Listing<Schemas["Detection"]>();
let runs = 0;
/** The range and group the species were read for. */
let speciesFor = "";

let filters = $derived(parseFilters(page.url.searchParams));
let key = $derived(filtersKey(filters));

async function load(): Promise<void> {
  const run = ++runs;
  const chosen = filters;
  const from = range.window.from.toISOString();
  const to = range.window.to.toISOString();
  const category = categoryOf(chosen.group);
  listing.busy = true;

  const wanted = `${from}/${to}/${chosen.group}`;
  if (wanted !== speciesFor) {
    await species.load(() =>
      call(
        api.GET("/species", {
          params: {
            query: {
              from,
              to,
              category: category ? [category] : undefined,
              sort: "name",
              limit: SPECIES_LIMIT,
            },
          },
        }),
      ),
    );
    if (run !== runs) return;
    speciesFor = species.state.kind === "ok" ? wanted : "";
  }

  let ids: string[] | undefined;
  if (chosen.species) {
    ids = [chosen.species];
  } else if (category) {
    if (species.state.kind !== "ok") {
      listing.show(species.state);
      return;
    }
    ids = species.state.data.items.map((item) => item.id);
    if (ids.length === 0) {
      // Nothing of the group was detected in the range: there is nothing to ask for.
      listing.show({ kind: "ok", data: { items: [], next: null } });
      return;
    }
  }

  await listing.load((cursor) =>
    call(
      api.GET("/detections", {
        params: {
          query: {
            from,
            to,
            species_id: ids,
            microphone_id: chosen.microphone ? [chosen.microphone] : undefined,
            min_confidence: chosen.confidence ?? undefined,
            sort: SORT_PARAM[chosen.sort],
            limit: PAGE_SIZE,
            cursor,
          },
        },
      }),
    ),
  );
}

// Reads again when the range or a filter changes. The clock alone does not
// reload the list: rows already read would move under the reader.
$effect(() => {
  void range.key;
  void key;
  untrack(() => void load());
});

function hrefOf(change: Partial<Filters>): string {
  const search = withFilters(page.url.searchParams, { ...filters, ...change }).toString();
  return `${page.url.pathname}${search === "" ? "" : `?${search}`}`;
}

function set(change: Partial<Filters>): void {
  // Scroll position and focus stay where they are: the page is the same.
  void goto(hrefOf(change), { reset: false });
}

/** The options of a filter, with the chosen value even where the list lacks it. */
function withChosen(options: Option[], chosen: string | null): Option[] {
  if (chosen === null || options.some((option) => option.value === chosen)) return options;
  return [{ value: chosen, label: chosen }, ...options];
}

let speciesOptions = $derived(
  withChosen(
    (species.data?.items ?? []).map((item) => ({ value: item.id, label: item.common_name })),
    filters.species,
  ),
);
let microphoneOptions = $derived(
  withChosen(
    (station.microphones.data?.items ?? []).map((item) => ({ value: item.id, label: item.name })),
    filters.microphone,
  ),
);
let confidenceOptions = $derived(
  CONFIDENCE_STEPS.map((step) => ({
    value: String(step),
    label: m.discover_confidence_min({ value: formatConfidence(step, i18n.locale) }),
  })),
);
let sortOptions = $derived(SORTS.map((sort) => ({ value: sort, label: SORT_LABELS[sort]() })));
</script>

<PageHead title={m.nav_discover()} />

<nav
  aria-label={m.discover_group()}
  class="mb-4 flex gap-1 overflow-x-auto overflow-y-hidden shadow-[inset_0_-1px_0_var(--border)] [scrollbar-width:none]"
  data-testid="discover-groups"
>
  {#each GROUPS as group (group)}
    <!-- A species belongs to one group, so another group starts without one. -->
    <a
      href={hrefOf({ group, species: null })}
      aria-current={filters.group === group ? "true" : undefined}
      class="flex min-h-11 items-center border-b-2 border-transparent px-3 text-base whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=true]:border-area aria-[current=true]:font-medium aria-[current=true]:text-foreground"
    >
      {GROUP_LABELS[group]()}
    </a>
  {/each}
</nav>

<form
  aria-label={m.discover_filters()}
  class="mb-5 grid grid-cols-2 items-end gap-3 lg:grid-cols-4"
  onsubmit={(event) => event.preventDefault()}
  data-testid="discover-filters"
>
  <SelectField
    label={m.discover_species()}
    value={filters.species ?? ""}
    none={m.discover_species_all()}
    options={speciesOptions}
    onchange={(value) => set({ species: value === "" ? null : value })}
    testid="filter-species"
  />
  <SelectField
    label={m.detection_microphone()}
    value={filters.microphone ?? ""}
    none={m.discover_microphone_all()}
    options={microphoneOptions}
    onchange={(value) => set({ microphone: value === "" ? null : value })}
    testid="filter-microphone"
  />
  <SelectField
    label={m.discover_confidence()}
    value={filters.confidence === null ? "" : String(filters.confidence)}
    none={m.discover_confidence_any()}
    options={confidenceOptions}
    onchange={(value) => set({ confidence: value === "" ? null : Number(value) })}
    testid="filter-confidence"
  />
  <SelectField
    label={m.list_sort()}
    value={filters.sort}
    options={sortOptions}
    onchange={(value) => set({ sort: value as Sort })}
    testid="filter-sort"
  />
</form>

<Panel title={m.discover_detections()} follows="range">
  {#snippet action()}
    {#if narrows(filters)}
      <Button variant="outline" size="sm" href={hrefOf({ ...NO_FILTERS, sort: filters.sort })}>
        {m.discover_reset()}
      </Button>
    {/if}
  {/snippet}
  <QueryView state={listing.state} lines={8}>
    {#snippet children(shown)}
      {#if shown.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="discover-none">
          {narrows(filters) ? m.discover_none_filtered() : m.overview_latest_none()}
        </p>
      {:else}
        <ul
          class="-mx-2 divide-y transition-opacity aria-busy:opacity-60"
          aria-busy={listing.busy}
          data-testid="discover-detections"
        >
          {#each shown.items as detection (detection.id)}
            <li><DetectionRow {detection} scientific /></li>
          {/each}
        </ul>
        <ListFooter {listing} {shown} failed={m.discover_more_failed()} />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
