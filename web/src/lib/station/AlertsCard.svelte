<script lang="ts">
// Station › Diagnostics: what needs attention now (`GET /alerts`, active
// ones), worded by the app, each leading to the page of its cause. Read
// again with the station's live status.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import AlertList from "#lib/shell/AlertList.svelte";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";
import { stationAlertHref } from "#lib/shell/station-alerts.ts";

const alerts = new Query<Schemas["AlertPage"]>({ within: REFRESH_MS });

function load(): void {
  if (alerts.state.kind === "unavailable") return;
  // Skipped while the last read is still on its way.
  void alerts.refresh((signal) =>
    call(api.GET("/alerts", { params: { query: { state: ["active"] } }, signal })),
  );
}

onMount(() => {
  load();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") load();
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    alerts.abort();
  };
});
</script>

<Panel title={m.alerts_title()} follows="now" class="lg:col-span-2">
  <QueryView
    state={alerts.state}
    lines={2}
    unavailable={{ title: m.alerts_unavailable_title(), text: m.alerts_unavailable_text() }}
  >
    {#snippet children(page)}
      {#if page.items.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="alerts-none">
          {m.notifications_none()}
        </p>
      {:else}
        <AlertList
          alerts={page.items}
          now={range.now}
          microphoneName={(id) => station.microphoneName(id)}
          href={stationAlertHref}
        />
      {/if}
    {/snippet}
  </QueryView>
</Panel>
