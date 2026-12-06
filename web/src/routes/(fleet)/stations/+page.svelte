<script lang="ts">
// Console › Stations: the everyday view of a fleet (console draft §4). The
// alerts open across all stations first, then every station that has
// reported, the one most in need first, each with its state, last contact,
// microphones and open alerts. Both are read again every half minute while
// the page is visible.
import { onMount } from "svelte";
import { call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import { Query } from "#lib/api/query.svelte.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StationCard from "#lib/fleet/StationCard.svelte";
import { byConcern, microphoneNameIn } from "#lib/fleet/stations.ts";
import { m } from "#lib/paraglide/messages.js";
import AlertList from "#lib/shell/AlertList.svelte";
import { REFRESH_MS } from "#lib/shell/station.svelte.ts";

/** Enough for every station of a stage-1 fleet on one page. */
const STATION_LIMIT = 100;

const stations = new Query<FleetSchemas["FleetStationPage"]>();
const alerts = new Query<FleetSchemas["FleetAlertPage"]>();
let now = $state(new Date());

function load(): void {
  now = new Date();
  // Each skipped while its last read is still on its way.
  void stations.refresh((signal) =>
    call(fleetApi.GET("/stations", { params: { query: { limit: STATION_LIMIT } }, signal })),
  );
  void alerts.refresh((signal) =>
    call(fleetApi.GET("/alerts", { params: { query: { state: ["active"] } }, signal })),
  );
}

onMount(() => {
  load();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") load();
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    stations.abort();
    alerts.abort();
  };
});

let known = $derived(stations.data?.items ?? []);

function stationName(alert: FleetSchemas["FleetAlert"]): string | null {
  return known.find((station) => station.id === alert.station_id)?.name ?? null;
}
</script>

<h1 class="mb-5 text-[1.75rem] leading-tight font-semibold">{m.fleet_stations_title()}</h1>

<div class="space-y-3.5">
  <Panel title={m.alerts_title()} follows="now">
    <QueryView state={alerts.state} lines={2}>
      {#snippet children(page)}
        {#if page.items.length === 0}
          <p class="text-sm text-muted-foreground" data-testid="alerts-none">
            {m.notifications_none()}
          </p>
        {:else}
          <AlertList
            alerts={page.items}
            {now}
            microphoneName={(id) => microphoneNameIn(known, id)}
            place={stationName}
          />
        {/if}
      {/snippet}
    </QueryView>
  </Panel>

  <QueryView state={stations.state} lines={4}>
    {#snippet children(page)}
      {#if page.items.length === 0}
        <EmptyState
          kind="empty"
          title={m.fleet_stations_none_title()}
          text={m.fleet_stations_none_text()}
        />
      {:else}
        <ul class="grid gap-3.5 md:grid-cols-2" data-testid="fleet-stations">
          {#each page.items.toSorted(byConcern) as station (station.id)}
            <li><StationCard {station} {now} /></li>
          {/each}
        </ul>
      {/if}
    {/snippet}
  </QueryView>
</div>
