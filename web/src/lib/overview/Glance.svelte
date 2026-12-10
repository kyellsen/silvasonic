<script lang="ts">
// *At a glance*: the headline numbers of the range and the present state of
// recording, storage and upload. Live status and the upload state come from
// operations the station does not offer yet; their tiles say so.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { reportedLabel, retentionLabel, syncStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { cleanupForecast } from "#lib/station/forecast.ts";
import Tile from "./Tile.svelte";

let {
  summary,
  storage,
}: {
  /** The headline numbers; detections and species of animal species only. */
  summary: QueryState<Schemas["StatsSummary"]>;
  storage: QueryState<Schemas["Storage"]>;
} = $props();

const NUMBER = "num text-[1.75rem] leading-none font-semibold";
const NOW_NUMBER =
  "num text-[1.375rem] leading-tight font-semibold sm:text-[1.75rem] sm:leading-none";
const SUB = "text-sm text-muted-foreground";
const NOW_SUB = "text-xs leading-snug text-muted-foreground sm:text-sm";
const NOW_LINES = "flex flex-wrap items-baseline gap-x-2 gap-y-0.5 sm:block sm:space-y-1";

/** What the database says while no live status comes: the microphones switched on. */
let switchedOn = $derived(
  station.microphones.data?.items.filter(
    (microphone) => microphone.enabled && microphone.enrollment_state === "enrolled",
  ).length ?? null,
);
</script>

<section aria-labelledby="glance-title">
  <h2 id="glance-title" class="mb-2 text-[1.0625rem] font-semibold sm:mb-3">{m.overview_glance()}</h2>
  <div class="grid grid-cols-2 gap-2 sm:gap-3.5 min-[1100px]:grid-cols-3">
    <Tile
      label={m.status_recording()}
      follows="now"
      href={range.href("/station")}
      testid="tile-recording"
    >
      <QueryView
        state={station.status.state}
        lines={2}
        unavailable={{
          title: m.status_unavailable_title(),
          text:
            switchedOn === null
              ? m.status_unavailable_text()
              : m.status_unavailable_switched({ count: String(switchedOn) }),
        }}
      >
        {#snippet children(data, stale)}
          <p class={NOW_NUMBER}>
            {m.count_of({
              count: String(data.recording.recording_count),
              total: String(data.recording.expected_count),
            })}
          </p>
          <div class={NOW_LINES}>
            <p class={NOW_SUB} data-testid="tile-recording-label">
              {reportedLabel(m.status_microphones(), stale !== null)}
            </p>
            {#if data.recording.last_segment_at}
              <p class={NOW_SUB}>
                {m.status_last_segment()}: {formatRelative(
                  new Date(data.recording.last_segment_at),
                  range.now,
                  i18n.locale,
                )}
              </p>
            {/if}
          </div>
        {/snippet}
      </QueryView>
    </Tile>

    <Tile
      label={m.storage_title()}
      follows="now"
      href={range.href("/station/storage")}
      testid="tile-storage"
    >
      <QueryView state={storage} lines={2}>
        {#snippet children(data)}
          <p class={NOW_NUMBER}>{formatPercent(data.used_percent, i18n.locale)}</p>
          <div class={NOW_LINES}>
            <p class={NOW_SUB}>
              {m.storage_free({ size: formatBytes(data.free_bytes, i18n.locale) })}
            </p>
            <p class={NOW_SUB}>
              {#if data.retention_level !== "normal"}
                {m.storage_cleanup_running({ level: retentionLabel(data.retention_level) })}
              {:else if data.days_until_cleanup !== null && data.days_until_cleanup !== undefined}
                {cleanupForecast(data.days_until_cleanup, data.thresholds.warning_percent, i18n.locale)}
              {:else}
                {m.storage_forecast_unknown_short()}
              {/if}
            </p>
          </div>
        {/snippet}
      </QueryView>
    </Tile>

    <Tile
      label={m.status_upload()}
      follows="now"
      href={range.href("/station/storage")}
      testid="tile-upload"
    >
      <QueryView
        state={station.sync.state}
        lines={2}
        unavailable={{ title: m.sync_unavailable_title(), text: m.sync_unavailable_text() }}
      >
        {#snippet children(data, stale)}
          {#if data.pending_count !== null}
            <p class={NOW_NUMBER}>{formatNumber(data.pending_count, i18n.locale)}</p>
            <div class={NOW_LINES}>
              <p class={NOW_SUB}>
                {reportedLabel(`${m.sync_pending()} · ${syncStateLabel(data.state)}`, stale !== null)}
              </p>
              {#if data.last_success_at}
                <p class={NOW_SUB}>
                  {m.sync_last_success()}: {formatRelative(
                    new Date(data.last_success_at),
                    range.now,
                    i18n.locale,
                  )}
                </p>
              {/if}
            </div>
          {:else}
            <!-- No archive is set up, so nothing waits for one (`target_state`). -->
            <p class={NOW_NUMBER}>{syncStateLabel(data.state)}</p>
            <div class={NOW_LINES}>
              {#if stale}<p class={NOW_SUB}>{reportedLabel(m.status_upload(), true)}</p>{/if}
              {#if data.last_success_at}
                <p class={NOW_SUB}>
                  {m.sync_last_success()}: {formatRelative(
                    new Date(data.last_success_at),
                    range.now,
                    i18n.locale,
                  )}
                </p>
              {/if}
            </div>
          {/if}
        {/snippet}
      </QueryView>
    </Tile>

    <Tile label={m.overview_detections()} follows="range" testid="tile-detections">
      <QueryView state={summary} lines={2}>
        {#snippet children(data)}
          <p class={NUMBER}>{formatNumber(data.detection_count, i18n.locale)}</p>
          <p class={SUB}>
            {m.overview_species()}: <span class="num">{formatNumber(data.species_count, i18n.locale)}</span>
          </p>
        {/snippet}
      </QueryView>
    </Tile>

    <Tile label={m.overview_species()} follows="range" testid="tile-species">
      <QueryView state={summary} lines={2}>
        {#snippet children(data)}
          <p class={NUMBER}>{formatNumber(data.species_count, i18n.locale)}</p>
          <p class={SUB}>
            {m.overview_new_species()}: <span class="num">{formatNumber(data.new_species_count, i18n.locale)}</span>
          </p>
        {/snippet}
      </QueryView>
    </Tile>

    <Tile label={m.overview_recorded()} follows="range" wide testid="tile-recorded">
      <QueryView state={summary} lines={2}>
        {#snippet children(data)}
          <p class={NUMBER}>{formatDuration(data.recorded_duration_s, i18n.locale)}</p>
          <p class={SUB}>
            {m.overview_recordings()}: <span class="num">{formatNumber(data.recording_count, i18n.locale)}</span>
          </p>
        {/snippet}
      </QueryView>
    </Tile>
  </div>
</section>
