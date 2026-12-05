<script lang="ts">
// Station › Storage and Sync: how full the disk is, against the thresholds at
// which retention starts to delete, what fills it, and the forecast. The
// upload state comes from `GET /sync`, which the station does not offer yet.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query } from "#lib/api/query.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDays } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDate, formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { retentionLabel, syncStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";

const storage = new Query<Schemas["Storage"]>();

function load(): void {
  void storage.load(() => call(api.GET("/storage")));
}

onMount(() => {
  load();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") load();
  }, REFRESH_MS);
  return () => clearInterval(timer);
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
              {m.storage_cleanup_in({
                percent: formatPercent(data.thresholds.warning_percent, i18n.locale),
                days: formatDays(data.days_until_cleanup, i18n.locale),
              })}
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

  <Panel title={m.sync_title()} follows="now" class="lg:col-span-2">
    <QueryView
      state={station.sync.state}
      lines={3}
      unavailable={{ title: m.sync_unavailable_title(), text: m.sync_unavailable_text() }}
    >
      {#snippet children(data)}
        <Facts
          rows={[
            { term: m.sync_state(), value: syncStateLabel(data.state) },
            {
              term: m.sync_pending(),
              // Without an archive nothing waits for one: the row is left out.
              value:
                data.pending_count === null ? null : formatNumber(data.pending_count, i18n.locale),
            },
            {
              term: m.sync_pending_size(),
              value:
                data.pending_bytes === null || data.pending_bytes === undefined
                  ? null
                  : formatBytes(data.pending_bytes, i18n.locale),
            },
            {
              term: m.sync_last_success(),
              value: data.last_success_at
                ? formatDateTime(new Date(data.last_success_at), i18n.locale, range.zone)
                : null,
            },
            { term: m.sync_last_error(), value: data.last_error?.message },
          ]}
        />
      {/snippet}
    </QueryView>
  </Panel>
</div>
