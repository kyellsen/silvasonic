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
import { retentionLabel, syncStateLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { cleanupForecast } from "#lib/station/forecast.ts";
import Tile from "./Tile.svelte";

let {
  summary,
  species,
  storage,
}: {
  summary: QueryState<Schemas["StatsSummary"]>;
  /** The animal species of the range, sound classes left out. */
  species: QueryState<Schemas["SpeciesPage"]>;
  storage: QueryState<Schemas["Storage"]>;
} = $props();

/** The species counted: all on the page, and `+` where the station has more. */
function speciesCount(page: Schemas["SpeciesPage"]): string {
  const count = formatNumber(page.items.length, i18n.locale);
  return page.next_cursor ? `${count}+` : count;
}

/** Species heard for the first time ever within the range. */
function newSpecies(page: Schemas["SpeciesPage"]): number {
  const { from, to } = range.window;
  return page.items.filter((entry) => {
    const first = entry.stats?.first_ever_detected_at;
    if (!first) return false;
    const time = new Date(first);
    return time >= from && time < to;
  }).length;
}

const NUMBER = "num text-[1.75rem] leading-none font-semibold";
const SUB = "text-sm text-muted-foreground";

/** What the database says while no live status comes: the microphones switched on. */
let switchedOn = $derived(
  station.microphones.data?.items.filter(
    (microphone) => microphone.enabled && microphone.enrollment_state === "enrolled",
  ).length ?? null,
);
</script>

<section aria-labelledby="glance-title">
  <h2 id="glance-title" class="mb-3 text-[1.0625rem] font-semibold">{m.overview_glance()}</h2>
  <div class="grid grid-cols-2 gap-3.5 min-[1100px]:grid-cols-3">
    <Tile label={m.overview_detections()} follows="range" testid="tile-detections">
      <QueryView state={summary} lines={2}>
        {#snippet children(data)}
          <p class={NUMBER}>{formatNumber(data.detection_count, i18n.locale)}</p>
          {#if species.kind === "ok"}
            <p class={SUB}>
              {m.overview_species()}: <span class="num">{speciesCount(species.data)}</span>
            </p>
          {/if}
        {/snippet}
      </QueryView>
    </Tile>

    <Tile label={m.overview_species()} follows="range" testid="tile-species">
      <QueryView state={species} lines={2}>
        {#snippet children(data)}
          <p class={NUMBER}>{speciesCount(data)}</p>
          <p class={SUB}>
            {m.overview_new_species()}: <span class="num">{formatNumber(newSpecies(data), i18n.locale)}</span>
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
        {#snippet children(data)}
          <p class={NUMBER}>
            {m.count_of({
              count: String(data.recording.recording_count),
              total: String(data.recording.expected_count),
            })}
          </p>
          <p class={SUB}>{m.status_microphones()}</p>
          {#if data.recording.last_segment_at}
            <p class={SUB}>
              {m.status_last_segment()}: {formatRelative(
                new Date(data.recording.last_segment_at),
                range.now,
                i18n.locale,
              )}
            </p>
          {/if}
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
          <p class={NUMBER}>{formatPercent(data.used_percent, i18n.locale)}</p>
          <p class={SUB}>
            {m.storage_free({ size: formatBytes(data.free_bytes, i18n.locale) })}
          </p>
          <p class={SUB}>
            {#if data.retention_level !== "normal"}
              {m.storage_cleanup_running({ level: retentionLabel(data.retention_level) })}
            {:else if data.days_until_cleanup !== null && data.days_until_cleanup !== undefined}
              {cleanupForecast(data.days_until_cleanup, data.thresholds.warning_percent, i18n.locale)}
            {:else}
              {m.storage_forecast_unknown_short()}
            {/if}
          </p>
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
        {#snippet children(data)}
          {#if data.pending_count !== null}
            <p class={NUMBER}>{formatNumber(data.pending_count, i18n.locale)}</p>
            <p class={SUB}>{m.sync_pending()} · {syncStateLabel(data.state)}</p>
          {:else}
            <!-- No archive is set up, so nothing waits for one (`target_state`). -->
            <p class={NUMBER}>{syncStateLabel(data.state)}</p>
          {/if}
          {#if data.last_success_at}
            <p class={SUB}>
              {m.sync_last_success()}: {formatRelative(
                new Date(data.last_success_at),
                range.now,
                i18n.locale,
              )}
            </p>
          {/if}
        {/snippet}
      </QueryView>
    </Tile>
  </div>
</section>
