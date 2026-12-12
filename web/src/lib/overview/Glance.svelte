<script lang="ts">
// *At a glance*: the headline numbers of the range and the present state of
// recording, storage and upload. Live status and the upload state come from
// operations the station does not offer yet; their tiles say so.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import QueryView from "#lib/components/QueryView.svelte";
import { total } from "#lib/discover/stats.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { analyzerLabel, reportedLabel, retentionLabel } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { cleanupForecast } from "#lib/station/forecast.ts";
import Tile from "./Tile.svelte";
import {
  recordingTileState,
  storageTileState,
  type TileState,
  uploadTileState,
} from "./tile-states.ts";
import { uploadTileText } from "./upload.ts";

let {
  summary,
  storage,
  analyzer = null,
  timeline,
}: {
  /** The headline numbers; detections and species of animal species only. */
  summary: QueryState<Schemas["StatsSummary"]>;
  storage: QueryState<Schemas["Storage"]>;
  /** Chosen analyzer when narrowed; null for all analyzers. */
  analyzer?: Schemas["Analyzer"] | null;
  /** Filtered detection timeline used for the exact detection count when narrowed by analyzer. */
  timeline?: QueryState<Schemas["DetectionTimeline"]>;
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

function recordingBadge(
  query: QueryState<Schemas["StationStatus"]>,
): { state: TileState; label: string } | undefined {
  if (query.kind === "loading") return undefined;
  const state = recordingTileState(query);
  if (query.kind === "ok" && query.stale) return { state, label: m.overview_state_stale() };
  switch (state) {
    case "ok":
      return { state, label: m.overview_state_ok() };
    case "warning":
      return { state, label: m.overview_state_warning() };
    case "critical":
      return { state, label: m.overview_recording_stopped() };
    case "neutral":
      return { state, label: m.overview_recording_none_expected() };
    case "unknown":
      return { state, label: m.overview_state_unknown() };
  }
}

function storageBadge(
  query: QueryState<Schemas["Storage"]>,
): { state: TileState; label: string } | undefined {
  if (query.kind === "loading") return undefined;
  const state = storageTileState(query);
  if (query.kind === "ok" && !query.stale) {
    return { state, label: retentionLabel(query.data.retention_level) };
  }
  return {
    state,
    label:
      query.kind === "ok" && query.stale ? m.overview_state_stale() : m.overview_state_unknown(),
  };
}

function uploadBadge(
  query: QueryState<Schemas["SyncStatus"]>,
): { state: TileState; label: string } | undefined {
  if (query.kind === "loading") return undefined;
  const state = uploadTileState(query);
  if (query.kind === "ok") {
    const view = uploadTileText(query.data, {
      locale: i18n.locale,
      now: range.now,
      stale: query.stale !== undefined,
    });
    return { state, label: view.badge };
  }
  return { state, label: m.overview_state_unknown() };
}

let recordingStatus = $derived(recordingBadge(station.status.state));
let storageStatus = $derived(storageBadge(storage));
let uploadStatus = $derived(uploadBadge(station.sync.state));
</script>

<section aria-labelledby="glance-title">
  <h2 id="glance-title" class="mb-2 text-[1.0625rem] font-semibold sm:mb-3">{m.overview_glance()}</h2>
  <div class="grid grid-cols-2 gap-2 sm:gap-3.5 min-[1100px]:grid-cols-3">
    <Tile
      label={m.status_recording()}
      follows="now"
      href={range.href("/station")}
      status={recordingStatus}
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
      status={storageStatus}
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
      status={uploadStatus}
      testid="tile-upload"
    >
      <QueryView
        state={station.sync.state}
        lines={2}
        unavailable={{ title: m.sync_unavailable_title(), text: m.sync_unavailable_text() }}
      >
        {#snippet children(data, stale)}
          {@const view = uploadTileText(data, {
            locale: i18n.locale,
            now: range.now,
            stale: stale !== null,
          })}
          <p class={NOW_NUMBER}>{view.value}</p>
          {#if view.detail || view.lastSuccess}
            <div class={NOW_LINES}>
              {#if view.detail}<p class={NOW_SUB}>{view.detail}</p>{/if}
              {#if view.lastSuccess}<p class={NOW_SUB}>{view.lastSuccess}</p>{/if}
            </div>
          {/if}
        {/snippet}
      </QueryView>
    </Tile>

    <Tile label={m.overview_detections()} follows="range" testid="tile-detections">
      {#if analyzer !== null && timeline}
        <QueryView state={timeline} lines={2}>
          {#snippet children(data)}
            <p class={NUMBER}>{formatNumber(total(data.items), i18n.locale)}</p>
            <p class={SUB}>{analyzerLabel(analyzer)}</p>
          {/snippet}
        </QueryView>
      {:else}
        <QueryView state={summary} lines={2}>
          {#snippet children(data)}
            <p class={NUMBER}>{formatNumber(data.detection_count, i18n.locale)}</p>
            <p class={SUB}>
              {m.overview_species()}: <span class="num">{formatNumber(data.species_count, i18n.locale)}</span>
            </p>
          {/snippet}
        </QueryView>
      {/if}
    </Tile>

    <Tile label={m.overview_species()} follows="range" testid="tile-species">
      {#if analyzer !== null}
        <p class={SUB} data-testid="tile-species-analyzer-note">
          {m.discover_analyzer_species_note()}
        </p>
      {:else}
        <QueryView state={summary} lines={2}>
          {#snippet children(data)}
            <p class={NUMBER}>{formatNumber(data.species_count, i18n.locale)}</p>
            <p class={SUB}>
              {m.overview_new_species()}: <span class="num">{formatNumber(data.new_species_count, i18n.locale)}</span>
            </p>
          {/snippet}
        </QueryView>
      {/if}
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
