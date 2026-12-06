<script lang="ts">
// Station › Storage and Sync: how full the disk is, against the thresholds at
// which clean-up starts to delete, what fills it, and the forecast; the upload
// to the archive with its attempts; and what clean-up has deleted.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatPercent } from "#lib/format/number.ts";
import { formatDate } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { retentionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";
import DeletedCard from "#lib/station/DeletedCard.svelte";
import { cleanupForecast } from "#lib/station/forecast.ts";
import SyncCard from "#lib/station/SyncCard.svelte";
import UploadsCard from "#lib/station/UploadsCard.svelte";

const storage = new Query<Schemas["Storage"]>();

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

const BAR: Record<string, string> = {
  normal: "bg-primary",
  warning: "bg-warning",
  critical: "bg-destructive",
  emergency: "bg-destructive",
};

function thresholds(data: Schemas["Storage"]): { name: string; percent: number }[] {
  return [
    { name: retentionLabel("warning"), percent: data.thresholds.warning_percent },
    { name: retentionLabel("critical"), percent: data.thresholds.critical_percent },
    { name: retentionLabel("emergency"), percent: data.thresholds.emergency_percent },
  ];
}

/** Whether an archive is set, so that the storage holds what it still owes. */
let archived = $derived(
  station.sync.state.kind === "ok" && station.sync.state.data.target_state === "set",
);

function bytes(value: number | undefined): string | null {
  return value === undefined ? null : formatBytes(value, i18n.locale);
}
</script>

<div class="grid gap-3.5 lg:grid-cols-2">
  <Panel title={m.storage_usage()} follows="now">
    <QueryView state={storage.state} lines={5}>
      {#snippet children(data)}
        <div data-testid="storage-usage">
          <p class="num text-[1.75rem] leading-none font-semibold">
            {formatPercent(data.used_percent, i18n.locale)}
          </p>
          <p class="num mt-1 text-sm text-muted-foreground">
            {m.storage_used_of({
              used: formatBytes(data.used_bytes, i18n.locale),
              total: formatBytes(data.total_bytes, i18n.locale),
            })} · {m.storage_free({ size: formatBytes(data.free_bytes, i18n.locale) })}
          </p>
          <div
            class="relative mt-4 h-3 rounded-full bg-muted"
            role="meter"
            aria-label={m.storage_usage()}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(data.used_percent)}
          >
            <div
              class="h-full rounded-full {BAR[data.retention_level] ?? 'bg-primary'}"
              style:width="{Math.min(100, data.used_percent)}%"
            ></div>
            {#each thresholds(data) as threshold (threshold.name)}
              <span
                class="absolute -top-1 h-5 w-0.5 bg-foreground"
                style:left="{threshold.percent}%"
                aria-hidden="true"
              ></span>
            {/each}
          </div>
          <p class="num mt-2 text-sm text-muted-foreground">
            {m.storage_thresholds()}:
            {thresholds(data)
              .map((t) => `${t.name} ${formatPercent(t.percent, i18n.locale)}`)
              .join(" · ")}
          </p>
          <p class="mt-3 text-base">
            {m.storage_retention()}: <span class="font-medium">{retentionLabel(data.retention_level)}</span>
          </p>
          <div class="mt-3">
            <Facts
              rows={[
                { term: m.storage_raw(), value: bytes(data.breakdown.recordings_raw_bytes) },
                {
                  term: m.storage_processed(),
                  value: bytes(data.breakdown.recordings_processed_bytes),
                },
                { term: m.storage_clips(), value: bytes(data.breakdown.clips_bytes) },
                { term: m.storage_other(), value: bytes(data.breakdown.other_bytes) },
                {
                  // What the archive still owes; retention frees it only at
                  // `emergency`. Without an archive the station sends 0.
                  term: m.storage_held_for_archive(),
                  value: archived ? bytes(data.held_for_archive_bytes) : null,
                },
              ]}
            />
          </div>
        </div>
      {/snippet}
    </QueryView>
  </Panel>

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
