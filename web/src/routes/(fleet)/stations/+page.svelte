<script lang="ts">
// Console › Stations: the everyday view of a fleet (console draft §4). Alert
// history across all stations first (active by default, switchable to all or
// resolved in `?alerts=`, paged with `Listing`), then every station that has
// reported, narrowable by `FleetStationState` in `?state=`, the one most in
// need first. The station list refreshes every half minute while visible and
// at once when the tab becomes visible again.
import { onMount, untrack } from "svelte";
import { call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import { Query } from "#lib/api/query.svelte.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { StationDirectory } from "#lib/fleet/directory.svelte.ts";
import FleetAlertsPanel from "#lib/fleet/FleetAlertsPanel.svelte";
import {
  STATION_STATE_FILTERS,
  type StationStateFilter,
  stationStateFilterLabel,
  stationStateFilterOf,
  stationStateParam,
  withStationStateFilter,
} from "#lib/fleet/filters.ts";
import { consumeRemovedStation } from "#lib/fleet/remove.ts";
import StationCard from "#lib/fleet/StationCard.svelte";
import { byConcern, microphoneNameIn } from "#lib/fleet/stations.ts";
import { fleetWords } from "#lib/fleet/words.ts";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { REFRESH_MS } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

/** Enough for every station of a stage-1 fleet on one page. */
const STATION_LIMIT = 100;

const stations = new Query<FleetSchemas["FleetStationPage"]>({ within: REFRESH_MS });
const directory = new StationDirectory();
let now = $state(new Date());
let removedStation = $state<string | null>(null);

const words = fleetWords();

let stateFilter = $derived(stationStateFilterOf(page.url.searchParams));
let stateOptions = $derived(
  STATION_STATE_FILTERS.map((value) => ({
    value,
    label: stationStateFilterLabel(value),
  })),
);

function fetchStations(filter: StationStateFilter, how: "load" | "refresh"): void {
  now = new Date();
  const state = stationStateParam(filter);
  const request = async (signal: AbortSignal) => {
    const result = await call(
      fleetApi.GET("/stations", { params: { query: { state, limit: STATION_LIMIT } }, signal }),
    );
    if (result.kind === "ok" && !signal.aborted) {
      directory.record(result.data.items, filter === "all");
    }
    return result;
  };
  void (how === "load" ? stations.load(request) : stations.refresh(request));
  if (filter !== "all") {
    void directory.ensure((signal) =>
      call(fleetApi.GET("/stations", { params: { query: { limit: STATION_LIMIT } }, signal })),
    );
  }
}

onMount(() => {
  removedStation = consumeRemovedStation();
  return () => directory.abort();
});

$effect(() => {
  const currentFilter = stateFilter;
  untrack(() => fetchStations(currentFilter, "load"));
  const reread = (): void => {
    if (document.visibilityState === "visible") fetchStations(currentFilter, "refresh");
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    stations.abort();
  };
});

function setStateFilter(value: string): void {
  const next = value as StationStateFilter;
  if (next === stateFilter) return;
  const search = withStationStateFilter(page.url.searchParams, next).toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

let known = $derived(stations.data?.items ?? []);
let allKnown = $derived(directory.all(known));
let showStateFilter = $derived(stateFilter !== "all" || known.length > 0);

function stationName(alert: FleetSchemas["FleetAlert"]): string | null {
  return directory.nameOf(alert.station_id, known);
}

function stationZone(alert: FleetSchemas["FleetAlert"]): string {
  return directory.zoneOf(alert.station_id, known);
}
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
    emptyTestId="alerts-none"
    cutTestId="fleet-alerts-cut"
    radioName="fleet-alerts-filter"
  />

  {#if showStateFilter}
    <div class="max-w-xs" data-testid="fleet-stations-filter">
      <SelectField
        label={m.fc_stations_filter_state()}
        value={stateFilter}
        options={stateOptions}
        onchange={setStateFilter}
        testid="filter-station-state"
      />
    </div>
  {/if}

  <QueryView state={stations.state} lines={4} {...words}>
    {#snippet children(page, stale)}
      {#if page.items.length === 0}
        {#if stateFilter === "all"}
          <EmptyState
            kind="empty"
            title={m.fleet_stations_none_title()}
            text={m.fleet_stations_none_text()}
          />
        {:else}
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
        {/if}
      {:else}
        <ul class="grid gap-3.5 md:grid-cols-2" data-testid="fleet-stations">
          {#each page.items.toSorted(byConcern) as station (station.id)}
            <li><StationCard {station} {now} past={stale !== null} /></li>
          {/each}
        </ul>
        {#if page.next_cursor !== null}
          <p class="text-sm text-muted-foreground" data-testid="fleet-stations-cut">
            {m.fleet_stations_cut({ count: formatNumber(page.items.length, i18n.locale) })}
          </p>
        {/if}
      {/if}
    {/snippet}
  </QueryView>
</div>
