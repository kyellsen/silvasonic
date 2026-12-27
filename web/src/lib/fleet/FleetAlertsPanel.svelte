<script lang="ts">
// Paginated fleet alerts panel shared between the stations list and a station's
// detail page (`GET /alerts`). Keeps active alerts as the default view, stores
// the chosen state filter in `?alerts=`, pages with `Listing` + `ListFooter`,
// polls every 30 s while viewing page 1 of active alerts, and retries history
// views (`all`, `resolved`) until an initial read succeeds so outages recover
// automatically without moving loaded rows under the reader.
import { untrack } from "svelte";
import { call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import ListFooter from "#lib/components/ListFooter.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { REFRESH_MS } from "#lib/shell/station.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";
import {
  ALERT_PAGE_LIMIT,
  alertFilterOf,
  alertStateParam,
  FLEET_ALERT_FILTERS,
  type FleetAlertFilter,
  fleetAlertFilterLabel,
  shouldPollAlerts,
  withAlertFilter,
} from "./alerts.ts";
import { FleetAlertListing } from "./alerts-listing.svelte.ts";
import FleetAlertList from "./FleetAlertList.svelte";
import { fleetWords } from "./words.ts";

type FleetAlert = FleetSchemas["FleetAlert"];

let {
  title,
  stationId = null,
  now,
  microphoneName,
  zoneFor,
  place,
  href,
  notSent,
  live = true,
  containerTestId,
  emptyTestId = "alerts-none",
  cutTestId,
  radioName = "fleet-alerts-filter",
}: {
  title: string;
  /** Restrict alerts to one station when set. */
  stationId?: string | null;
  now: Date;
  microphoneName: (id: string) => string | null;
  zoneFor: (alert: FleetAlert) => string;
  place?: (alert: FleetAlert) => string | null;
  href?: (alert: FleetAlert) => string | null;
  notSent?: (alert: FleetAlert) => string | null;
  /** False on retired stations so the panel drops its live "Now" badge. */
  live?: boolean;
  containerTestId?: string;
  emptyTestId?: string;
  cutTestId?: string;
  radioName?: string;
} = $props();

const listing = new FleetAlertListing({ within: REFRESH_MS });

let filter = $derived(alertFilterOf(page.url.searchParams));
let targetStation = $derived(stationId);
let polling = $derived(shouldPollAlerts(filter, listing.state.kind, listing.paged));
let words = $derived(fleetWords({ polling }));

function loadAlerts(activeFilter: FleetAlertFilter, targetStation: string | null): void {
  const state = alertStateParam(activeFilter);
  const station_id = targetStation ? [targetStation] : undefined;
  void listing.load((cursor, signal) =>
    call(
      fleetApi.GET("/alerts", {
        params: {
          query: {
            state,
            station_id,
            limit: ALERT_PAGE_LIMIT,
            cursor,
          },
        },
        signal,
      }),
    ),
  );
}

$effect(() => {
  const activeFilter = filter;
  const activeStation = targetStation;
  untrack(() => loadAlerts(activeFilter, activeStation));

  const reread = (): void => {
    if (
      document.visibilityState === "visible" &&
      shouldPollAlerts(activeFilter, listing.state.kind, listing.paged)
    ) {
      void listing.refresh();
    }
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    listing.abort();
  };
});

function choose(next: FleetAlertFilter): void {
  if (next === filter) return;
  const search = withAlertFilter(page.url.searchParams, next).toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

let emptyMessage = $derived.by(() => {
  switch (filter) {
    case "active":
      return m.notifications_none();
    case "resolved":
      return m.fc_alerts_none_resolved();
    case "all":
      return m.fc_alerts_none_all();
  }
});
</script>

<Panel {title} follows={live && filter === "active" && !listing.paged ? "now" : undefined}>
  <div data-testid={containerTestId}>
    <fieldset class="mb-3">
      <legend class="sr-only">{m.fc_alerts_filter_label()}</legend>
      <div
        class="inline-flex max-w-full flex-wrap gap-1 rounded-lg bg-muted p-1"
        data-testid="fleet-alerts-filter"
      >
        {#each FLEET_ALERT_FILTERS as option (option)}
          <label
            class="flex min-h-11 min-w-11 cursor-pointer items-center justify-center rounded-md px-3 text-sm whitespace-nowrap text-muted-foreground has-checked:bg-card has-checked:font-medium has-checked:text-foreground has-checked:shadow-sm has-focus-visible:outline-(length:--arbo-focus-width) has-focus-visible:outline-ring"
          >
            <input
              type="radio"
              name={radioName}
              class="sr-only"
              value={option}
              checked={filter === option}
              onchange={() => choose(option)}
            />
            {fleetAlertFilterLabel(option)}
          </label>
        {/each}
      </div>
    </fieldset>

    <QueryView state={listing.state} lines={2} {...words}>
      {#snippet children(shown, stale)}
        {#if shown.items.length === 0}
          <p class="text-sm text-muted-foreground" data-testid={emptyTestId}>
            {emptyMessage}
          </p>
        {:else}
          <FleetAlertList
            alerts={shown.items}
            {now}
            {microphoneName}
            {zoneFor}
            {place}
            {href}
            {notSent}
            busy={listing.busy}
            past={stale !== null}
          />
          {#if filter === "active" && shown.next !== null && cutTestId}
            <p class="mt-2 text-sm text-muted-foreground" data-testid={cutTestId}>
              {m.fleet_alerts_cut({ count: formatNumber(shown.items.length, i18n.locale) })}
            </p>
          {/if}
          <ListFooter {listing} {shown} failed={m.fc_alerts_more_failed()} />
        {/if}
      {/snippet}
    </QueryView>
  </div>
</Panel>
