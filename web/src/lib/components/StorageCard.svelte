<script lang="ts">
// How full a station's disk is: the share used against the thresholds at
// which clean-up starts to delete, the retention level, and what fills it.
// Every figure has one base, the space the services can write
// (`used_bytes + free_bytes`, as `df` counts it): `used_percent` and the
// thresholds are shares of it, so the filesystem's size with root's reserve
// (`total_bytes`) is not shown.
// It reads no station state: the storage report and whether an archive is
// set come in as props.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatPercent } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { retentionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";

let {
  state: storage,
  archived,
  muted = false,
}: {
  state: QueryState<Schemas["Storage"]>;
  /** Whether an archive is set, so that the storage holds what it still owes. */
  archived: boolean;
  /** Mutes alarm colours and live badge for historical (retired/delivered) station views. */
  muted?: boolean;
} = $props();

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

<Panel title={m.storage_usage()} follows={muted ? undefined : "now"}>
  <QueryView state={storage} lines={5}>
    {#snippet children(data)}
      <div data-testid="storage-usage">
        <p class="num text-[1.75rem] leading-none font-semibold">
          {formatPercent(data.used_percent, i18n.locale)}
        </p>
        <p class="num mt-1 text-sm text-muted-foreground">
          {m.storage_used_of({
            used: formatBytes(data.used_bytes, i18n.locale),
            total: formatBytes(data.used_bytes + data.free_bytes, i18n.locale),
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
            class="h-full rounded-full {muted
              ? 'bg-muted-foreground'
              : (BAR[data.retention_level] ?? 'bg-primary')}"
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
          {#each thresholds(data) as threshold, index (threshold.name)}{#if index > 0}{" · "}{/if}<span
              class="whitespace-nowrap"
              >{threshold.name} {formatPercent(threshold.percent, i18n.locale)}</span
            >{/each}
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
