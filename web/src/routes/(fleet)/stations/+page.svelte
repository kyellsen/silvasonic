<script lang="ts">
// Console › Stations: the everyday view of a fleet (console draft §4). The
// alerts open across all stations first, then every station that has
// reported, the one most in need first, each with its state, last contact,
// microphones and open alerts. Both are read again every half minute while
// the page is visible, and at once when it becomes visible again, so that a
// tab left for hours never shows its old state as the present. One page of
// each is read; a note says when the server has more.
import { onMount } from "svelte";
import { call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import { Query } from "#lib/api/query.svelte.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StationCard from "#lib/fleet/StationCard.svelte";
import { byConcern, microphoneNameIn } from "#lib/fleet/stations.ts";
import { fleetWords } from "#lib/fleet/words.ts";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import AlertList from "#lib/shell/AlertList.svelte";
import { REFRESH_MS } from "#lib/shell/station.svelte.ts";

/** Enough for every station of a stage-1 fleet on one page. */
const STATION_LIMIT = 100;
/** Enough for every active alert of a stage-1 fleet on one page. */
const ALERT_LIMIT = 100;

const stations = new Query<FleetSchemas["FleetStationPage"]>({ within: REFRESH_MS });
const alerts = new Query<FleetSchemas["FleetAlertPage"]>({ within: REFRESH_MS });
let now = $state(new Date());

function load(): void {
  now = new Date();
  // Each skipped while its last read is still on its way.
  void stations.refresh((signal) =>
    call(fleetApi.GET("/stations", { params: { query: { limit: STATION_LIMIT } }, signal })),
  );
  void alerts.refresh((signal) =>
    call(
      fleetApi.GET("/alerts", {
        params: { query: { state: ["active"], limit: ALERT_LIMIT } },
        signal,
      }),
    ),
  );
}

function reread(): void {
  if (document.visibilityState === "visible") load();
}

onMount(() => {
  load();
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    stations.abort();
    alerts.abort();
  };
});

let known = $derived(stations.data?.items ?? []);
const words = fleetWords();

function stationName(alert: FleetSchemas["FleetAlert"]): string | null {
  return known.find((station) => station.id === alert.station_id)?.name ?? null;
}
</script>

<h1 class="mb-5 text-[1.75rem] leading-tight font-semibold">{m.fleet_stations_title()}</h1>

<div class="space-y-3.5">
  <Panel title={m.alerts_title()} follows="now">
    <QueryView state={alerts.state} lines={2} {...words}>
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
          {#if page.next_cursor !== null}
            <p class="mt-2 text-sm text-muted-foreground" data-testid="fleet-alerts-cut">
              {m.fleet_alerts_cut({ count: formatNumber(page.items.length, i18n.locale) })}
            </p>
          {/if}
        {/if}
      {/snippet}
    </QueryView>
  </Panel>

  <QueryView state={stations.state} lines={4} {...words}>
    {#snippet children(page, stale)}
      {#if page.items.length === 0}
        <EmptyState
          kind="empty"
          title={m.fleet_stations_none_title()}
          text={m.fleet_stations_none_text()}
        />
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
