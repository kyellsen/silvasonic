<script lang="ts">
// Console › Stations: the everyday view of a fleet (console draft §4, ADR-0057
// §2.7). Alert history across all stations first (active by default, switchable
// in `?alerts=`), then the stations list defaulting to stations in the field
// (`reporting`, plus any unknown future lifecycle), with four lifecycle views
// (`?lifecycle=`, absent for field), bench/delivered counts, field-only state
// filter (`?state=`), and client-side group filter (`?group=`). Every station
// read follows `next_cursor` up to `MAX_STATION_PAGES`, refreshed at most once
// per 30 s and view.
import { onMount, untrack } from "svelte";
import { type ApiResult, call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import { Query } from "#lib/api/query.svelte.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { alertNotSentNote } from "#lib/fleet/alerts.ts";
import { StationDirectory } from "#lib/fleet/directory.svelte.ts";
import FleetAlertsPanel from "#lib/fleet/FleetAlertsPanel.svelte";
import {
  filterByGroup,
  groupFilterOf,
  groupOptionsOf,
  lifecycleViewOf,
  STATION_LIFECYCLE_VIEWS,
  STATION_STATE_FILTERS,
  type StationLifecycleView,
  type StationStateFilter,
  stationStateFilterLabel,
  stationStateFilterOf,
  stationStateParam,
  withGroupFilter,
  withLifecycleView,
  withStationStateFilter,
} from "#lib/fleet/filters.ts";
import { consumeRemovedStation } from "#lib/fleet/remove.ts";
import StationCard from "#lib/fleet/StationCard.svelte";
import {
  byConcern,
  byDisplayName,
  byPreparedAge,
  fetchStationPages,
  fieldEmptyKind,
  heldItemsOf,
  isFieldLifecycle,
  type LifecycleCounts,
  microphoneNameIn,
  nextLifecycleCounts,
  STATION_PAGE_LIMIT,
  type StationListSnapshot,
  stationsCutText,
  viewQueryState,
} from "#lib/fleet/stations.ts";
import { fleetWords } from "#lib/fleet/words.ts";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { stationLifecycleLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { REFRESH_MS } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

const stations = new Query<StationListSnapshot>({ within: REFRESH_MS });
const directory = new StationDirectory();
let now = $state(new Date());
let removedStation = $state<string | null>(null);
let counts = $state<LifecycleCounts>({ prepared: null, delivered: null });
let countsController: AbortController | null = null;
let countsRun = 0;
let stationsRun = 0;

const words = fleetWords();

let lifecycleView = $derived(lifecycleViewOf(page.url.searchParams));
let stateFilter = $derived(
  lifecycleView === "reporting" ? stationStateFilterOf(page.url.searchParams) : "all",
);
let groupFilter = $derived(groupFilterOf(page.url.searchParams));

let stateOptions = $derived(
  STATION_STATE_FILTERS.map((value) => ({
    value,
    label: stationStateFilterLabel(value),
  })),
);

function abortCounts(): void {
  countsRun += 1;
  countsController?.abort();
  countsController = null;
}

function fetchPages(
  query: {
    state?: FleetSchemas["FleetStationState"][];
    lifecycle?: FleetSchemas["StationLifecycle"][];
  },
  signal: AbortSignal,
) {
  return fetchStationPages(
    (cursor, pageSignal) =>
      call(
        fleetApi.GET("/stations", {
          params: { query: { ...query, limit: STATION_PAGE_LIMIT, cursor } },
          signal: pageSignal,
        }),
      ),
    signal,
  );
}

async function fetchSupplementaryCounts(
  view: StationLifecycleView,
  filter: StationStateFilter,
  run: number,
  signal: AbortSignal,
): Promise<void> {
  const needsDirectoryEnsure = view !== "reporting" || filter !== "all";
  if (view === "prepared") {
    const result = await fetchPages({ lifecycle: ["delivered"] }, signal);
    const superseded = run !== countsRun;
    if (!superseded && result.kind === "ok") {
      const left = directory.recordLifecycles(
        ["delivered"],
        result.data.items,
        result.data.next_cursor === null,
      );
      if (left && needsDirectoryEnsure) void directory.ensure((s) => fetchPages({}, s));
    }
    counts = nextLifecycleCounts(counts, "delivered", result, superseded);
    return;
  }
  if (view === "delivered") {
    const result = await fetchPages({ lifecycle: ["prepared"] }, signal);
    const superseded = run !== countsRun;
    if (!superseded && result.kind === "ok") {
      const left = directory.recordLifecycles(
        ["prepared"],
        result.data.items,
        result.data.next_cursor === null,
      );
      if (left && needsDirectoryEnsure) void directory.ensure((s) => fetchPages({}, s));
    }
    counts = nextLifecycleCounts(counts, "prepared", result, superseded);
    return;
  }
  const result = await fetchPages({ lifecycle: ["prepared", "delivered"] }, signal);
  const superseded = run !== countsRun;
  if (!superseded && result.kind === "ok") {
    const left = directory.recordLifecycles(
      ["prepared", "delivered"],
      result.data.items,
      result.data.next_cursor === null,
    );
    if (left && needsDirectoryEnsure) void directory.ensure((s) => fetchPages({}, s));
  }
  counts = nextLifecycleCounts(counts, "both", result, superseded);
}

function startSupplementaryCounts(
  view: StationLifecycleView,
  filter: StationStateFilter,
  how: "load" | "refresh",
): void {
  if (how === "refresh" && countsController !== null) return;
  abortCounts();
  const run = countsRun;
  const controller = new AbortController();
  countsController = controller;
  const timeout = setTimeout(() => controller.abort(), REFRESH_MS);
  void fetchSupplementaryCounts(view, filter, run, controller.signal).finally(() => {
    clearTimeout(timeout);
    if (countsController === controller) countsController = null;
  });
}

function fetchStations(
  view: StationLifecycleView,
  filter: StationStateFilter,
  how: "load" | "refresh",
): void {
  now = new Date();
  const state = view === "reporting" ? stationStateParam(filter) : undefined;
  const lifecycle =
    view === "reporting" ? undefined : ([view] as FleetSchemas["StationLifecycle"][]);

  if (how === "load" || !stations.pending) {
    const myStationsRun = ++stationsRun;
    const request = async (signal: AbortSignal): Promise<ApiResult<StationListSnapshot>> => {
      const result = await fetchPages({ state, lifecycle }, signal);
      const superseded = myStationsRun !== stationsRun;
      if (!superseded) {
        if (result.kind === "ok") {
          if (view === "prepared" || view === "delivered") {
            const left = directory.recordLifecycles(
              [view],
              result.data.items,
              result.data.next_cursor === null,
            );
            if (left) void directory.ensure((s) => fetchPages({}, s));
          } else {
            directory.record(result.data.items, view === "reporting" && filter === "all");
          }
        }
        if (view === "prepared" || view === "delivered") {
          counts = nextLifecycleCounts(counts, view, result, false);
        }
      }
      if (result.kind !== "ok") return result;
      return {
        kind: "ok",
        data: { view, state: filter, page: result.data },
        response: result.response,
      };
    };
    void (how === "load" ? stations.load(request) : stations.refresh(request));
  }

  startSupplementaryCounts(view, filter, how);

  if (view !== "reporting" || filter !== "all") {
    void directory.ensure((signal) => fetchPages({}, signal));
  }
}

onMount(() => {
  removedStation = consumeRemovedStation();
  return () => {
    stationsRun += 1;
    abortCounts();
    directory.abort();
  };
});

$effect(() => {
  const currentView = lifecycleView;
  const currentFilter = stateFilter;
  untrack(() => fetchStations(currentView, currentFilter, "load"));
  const reread = (): void => {
    if (document.visibilityState === "visible")
      fetchStations(currentView, currentFilter, "refresh");
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    stationsRun += 1;
    stations.abort();
    abortCounts();
  };
});

function navigateWith(params: URLSearchParams): void {
  const search = params.toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

function setLifecycleView(next: StationLifecycleView): void {
  if (next === lifecycleView) return;
  navigateWith(withLifecycleView(page.url.searchParams, next));
}

function setStateFilter(value: string): void {
  const next = value as StationStateFilter;
  if (next === stateFilter) return;
  navigateWith(withStationStateFilter(page.url.searchParams, next));
}

function setGroupFilter(value: string): void {
  const next = value === "" ? null : value;
  if (next === groupFilter) return;
  navigateWith(withGroupFilter(page.url.searchParams, next));
}

function inView(station: FleetSchemas["FleetStation"]): boolean {
  return lifecycleView === "reporting"
    ? isFieldLifecycle(station.lifecycle)
    : station.lifecycle === lifecycleView;
}

let activeState = $derived(viewQueryState(stations.state, lifecycleView, stateFilter));
let rawItems = $derived(activeState.kind === "ok" ? activeState.data.items : []);
let viewItems = $derived(rawItems.filter(inView));
let filteredItems = $derived(filterByGroup(viewItems, groupFilter));
let sortedItems = $derived.by(() => {
  if (lifecycleView === "prepared") return filteredItems.toSorted(byPreparedAge);
  if (lifecycleView === "delivered" || lifecycleView === "retired") {
    return filteredItems.toSorted(byDisplayName);
  }
  return filteredItems.toSorted(byConcern);
});

let allKnown = $derived(directory.all(rawItems));
// The controls outlive a read: removing a select while it has the focus would
// throw a keyboard user back to the top of the page.
let showStateFilter = $derived(
  lifecycleView === "reporting" &&
    (stateFilter !== "all" || activeState.kind !== "ok" || viewItems.length > 0),
);
let groupOptions = $derived(
  groupOptionsOf(heldItemsOf(stations.state, lifecycleView).filter(inView), groupFilter),
);

function countFor(option: StationLifecycleView): number | null {
  if (option === "prepared") return counts.prepared;
  if (option === "delivered") return counts.delivered;
  return null;
}

function stationName(alert: FleetSchemas["FleetAlert"]): string | null {
  return directory.nameOf(alert.station_id, rawItems);
}

function stationZone(alert: FleetSchemas["FleetAlert"]): string {
  return directory.zoneOf(alert.station_id, rawItems);
}

function alertUnsent(alert: FleetSchemas["FleetAlert"]): string | null {
  return alertNotSentNote(directory.lifecycleOf(alert.station_id, rawItems));
}

let emptyCopy = $derived.by(() => {
  switch (lifecycleView) {
    case "prepared":
      return {
        title: m.fc_stations_none_prepared_title(),
        text: m.fc_stations_none_prepared_text(),
      };
    case "delivered":
      return {
        title: m.fc_stations_none_delivered_title(),
        text: m.fc_stations_none_delivered_text(),
      };
    case "retired":
      return {
        title: m.fc_stations_none_retired_title(),
        text: m.fc_stations_none_retired_text(),
      };
    default:
      return fieldEmptyKind(rawItems, counts) === "none_in_field"
        ? {
            title: m.fc_stations_none_field_title(),
            text: m.fc_stations_none_field_text(),
          }
        : {
            title: m.fleet_stations_none_title(),
            text: m.fleet_stations_none_text(),
          };
  }
});
</script>

<h1 class="mb-5 text-[1.75rem] leading-tight font-semibold">{m.fleet_stations_title()}</h1>

<div class="space-y-3.5">
  {#if removedStation}
    <p
      class="rounded-lg bg-muted px-3.5 py-2.5 text-sm text-foreground"
      role="status"
      data-testid="fleet-removed-notice"
    >
      {m.fc_station_removed({ station: removedStation })}
    </p>
  {/if}

  <FleetAlertsPanel
    title={m.alerts_title()}
    {now}
    microphoneName={(id) => microphoneNameIn(allKnown, id)}
    place={stationName}
    href={(alert) => `/stations/${alert.station_id}`}
    zoneFor={stationZone}
    notSent={alertUnsent}
    emptyTestId="alerts-none"
    cutTestId="fleet-alerts-cut"
    radioName="fleet-alerts-filter"
  />

  <div class="flex flex-wrap items-end justify-between gap-3">
    <fieldset class="min-w-0 max-w-full">
      <legend class="sr-only">{m.fc_stations_lifecycle_label()}</legend>
      <div
        class="inline-flex max-w-full flex-wrap gap-1 rounded-lg bg-muted p-1"
        data-testid="fleet-lifecycle-filter"
      >
        {#each STATION_LIFECYCLE_VIEWS as option (option)}
          {@const count = countFor(option)}
          <label
            class="flex min-h-11 min-w-11 cursor-pointer items-center justify-center gap-1.5 rounded-md px-3 text-sm whitespace-nowrap text-muted-foreground has-checked:bg-card has-checked:font-medium has-checked:text-foreground has-checked:shadow-sm has-focus-visible:outline-(length:--arbo-focus-width) has-focus-visible:outline-ring"
          >
            <input
              type="radio"
              name="fleet-lifecycle-filter"
              class="sr-only"
              value={option}
              checked={lifecycleView === option}
              onchange={() => setLifecycleView(option)}
            />
            <span>{stationLifecycleLabel(option)}</span>
            {#if count !== null}
              <span
                class="num rounded-full bg-background px-1.5 py-0.5 text-xs text-foreground ring-1 ring-foreground/10"
                data-testid="fleet-lifecycle-count-{option}"
              >
                {formatNumber(count, i18n.locale)}
              </span>
            {/if}
          </label>
        {/each}
      </div>
    </fieldset>

    {#if showStateFilter || groupOptions !== null}
      <div class="flex w-full flex-wrap gap-3 sm:w-auto" data-testid="fleet-stations-filter">
        {#if showStateFilter}
          <div class="min-w-44 flex-1 sm:flex-initial">
            <SelectField
              label={m.fc_stations_filter_state()}
              value={stateFilter}
              options={stateOptions}
              onchange={setStateFilter}
              testid="filter-station-state"
            />
          </div>
        {/if}
        {#if groupOptions !== null}
          <div class="min-w-44 flex-1 sm:flex-initial">
            <SelectField
              label={m.fc_stations_group_label()}
              value={groupFilter ?? ""}
              none={m.fc_stations_group_all()}
              options={groupOptions}
              onchange={setGroupFilter}
              testid="filter-station-group"
            />
          </div>
        {/if}
      </div>
    {/if}
  </div>

  <QueryView state={activeState} lines={4} {...words}>
    {#snippet children(stationPage, stale)}
      {#if sortedItems.length === 0}
        {#if groupFilter !== null}
          <div
            class="rounded-xl bg-card p-5 text-sm text-muted-foreground ring-1 ring-foreground/10"
            data-testid="fleet-stations-none-group"
          >
            <p>{m.fc_stations_none_group()}</p>
            <div class="mt-3">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onclick={() => setGroupFilter("")}
                data-testid="fleet-stations-clear-group"
              >
                {m.fc_stations_clear_group()}
              </Button>
            </div>
          </div>
        {:else if lifecycleView === "reporting" && stateFilter !== "all"}
          <div
            class="rounded-xl bg-card p-5 text-sm text-muted-foreground ring-1 ring-foreground/10"
            data-testid="fleet-stations-none-filtered"
          >
            <p>{m.fc_stations_none_filtered()}</p>
            <div class="mt-3">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onclick={() => setStateFilter("all")}
                data-testid="fleet-stations-clear-filter"
              >
                {m.fc_stations_show_all()}
              </Button>
            </div>
          </div>
        {:else}
          <EmptyState kind="empty" title={emptyCopy.title} text={emptyCopy.text} />
        {/if}
      {:else}
        <ul class="grid gap-3.5 md:grid-cols-2" data-testid="fleet-stations">
          {#each sortedItems as station (station.id)}
            <li><StationCard {station} {now} past={stale !== null} /></li>
          {/each}
        </ul>
      {/if}
      {#if stationPage.next_cursor !== null}
        <p class="mt-3 text-sm text-muted-foreground" data-testid="fleet-stations-cut">
          {stationsCutText(sortedItems.length, stationPage.items.length, i18n.locale)}
        </p>
      {/if}
    {/snippet}
  </QueryView>
</div>
