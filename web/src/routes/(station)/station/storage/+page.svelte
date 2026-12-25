<script lang="ts">
// Station › Storage and Sync: how full the disk is, against the thresholds at
// which clean-up starts to delete, what fills it, and the forecast; the upload
// to the archive with its attempts; and what clean-up has deleted.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import { cleanupForecast } from "#lib/components/forecast.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StorageCard from "#lib/components/StorageCard.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDate } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { retentionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";
import DeletedCard from "#lib/station/DeletedCard.svelte";
import SyncCard from "#lib/station/SyncCard.svelte";
import UploadsCard from "#lib/station/UploadsCard.svelte";

const storage = new Query<Schemas["Storage"]>({ within: REFRESH_MS });

function load(): void {
  // Skipped while the last read is still on its way.
  void storage.refresh((signal) => call(api.GET("/storage", { signal })));
}

onMount(() => {
  load();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") load();
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    storage.abort();
  };
});

/** Whether an archive is set, so that the storage holds what it still owes. */
let archived = $derived(
  station.sync.state.kind === "ok" && station.sync.state.data.target_state === "set",
);
</script>

<div class="grid gap-3.5 lg:grid-cols-2">
  <StorageCard state={storage.state} {archived} />

  <Panel title={m.storage_forecast()} follows="now">
    <QueryView state={storage.state} lines={4}>
      {#snippet children(data)}
        <div data-testid="storage-forecast">
          <p class="text-base font-medium">
            {#if data.retention_level !== "normal"}
              {m.storage_cleanup_running({ level: retentionLabel(data.retention_level) })}
            {:else if data.days_until_cleanup !== null && data.days_until_cleanup !== undefined}
              {cleanupForecast(data.days_until_cleanup, data.thresholds.warning_percent, i18n.locale)}
            {:else}
              {m.storage_forecast_unknown()}
            {/if}
          </p>
          <div class="mt-3">
            <Facts
              rows={[
                {
                  term: m.storage_growth(),
                  value:
                    data.growth_bytes_per_day === null || data.growth_bytes_per_day === undefined
                      ? null
                      : m.per_day({ amount: formatBytes(data.growth_bytes_per_day, i18n.locale) }),
                },
                {
                  term: m.storage_oldest(),
                  value: data.oldest_recording_at
                    ? formatDate(new Date(data.oldest_recording_at), i18n.locale, range.zone)
                    : null,
                },
              ]}
            />
          </div>
        </div>
      {/snippet}
    </QueryView>
  </Panel>

  <SyncCard />
  <!-- A station that does not report its upload state has no attempts to list either. -->
  {#if station.sync.state.kind === "ok"}<UploadsCard />{/if}
  <DeletedCard />
</div>
