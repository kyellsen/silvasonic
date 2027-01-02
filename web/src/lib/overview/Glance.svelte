<script lang="ts">
// *At a glance*: the headline numbers of the range and the present state of
// recording, storage, upload and analysis. Live status and the upload state
// come from operations that may be absent on older stations; their tiles say so.
import { onMount } from "svelte";
import { api, call, type Schemas } from "#lib/api/client.ts";
import { Query, type QueryState } from "#lib/api/query.svelte.ts";
import { cleanupForecast } from "#lib/components/forecast.ts";
import QueryView from "#lib/components/QueryView.svelte";
import { newSpeciesHref } from "#lib/discover/grid.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  missingMicrophoneAction,
  missingMicrophoneLabel,
  reportedLabel,
  retentionLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { REFRESH_MS, station } from "#lib/shell/station.svelte.ts";
import { page } from "$app/state";
import { analysisTileText } from "./analysis.ts";
import Tile from "./Tile.svelte";
import {
  activeAnalysisAlerts,
  analysisTileState,
  recordingTileState,
  storageTileState,
  type TileState,
  uploadTileState,
} from "./tile-states.ts";
import { uploadTileText } from "./upload.ts";

let {
  summary,
  storage,
  analysisModules,
  analysisAlerts,
}: {
  /** The headline numbers; detections and species of animal species only. */
  summary: QueryState<Schemas["StatsSummary"]>;
  storage: QueryState<Schemas["Storage"]>;
  /** Optional override for unit tests; otherwise read from `GET /modules`. */
  analysisModules?: QueryState<Schemas["ModulePage"]>;
  /** Optional override for unit tests; otherwise read from `station.alerts`. */
  analysisAlerts?: QueryState<Schemas["AlertPage"]>;
} = $props();

const modules = new Query<Schemas["ModulePage"]>({ within: REFRESH_MS });

function refreshModules(): void {
  if (analysisModules === undefined && modules.state.kind !== "unavailable") {
    void modules.refresh((signal) => call(api.GET("/modules", { signal })));
  }
}

onMount(() => {
  refreshModules();
  const timer = setInterval(() => {
    if (document.visibilityState === "visible") refreshModules();
  }, REFRESH_MS);
  return () => {
    clearInterval(timer);
    modules.abort();
  };
});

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

let modulesState = $derived(analysisModules ?? modules.state);
let alertsState = $derived(analysisAlerts ?? station.alerts.state);
let speciesNewHref = $derived(newSpeciesHref(page.url.searchParams));

function recordingBadge(
  query: QueryState<Schemas["StationStatus"]>,
): { state: TileState; label: string } | undefined {
  if (query.kind === "loading") return undefined;
  const state = recordingTileState(query);
  if (query.kind === "ok" && query.stale) return { state, label: m.overview_state_stale() };
  if (
    query.kind === "ok" &&
    state === "warning" &&
    (query.data.recording.missing_count ?? 0) > 0 &&
    query.data.recording.recording_count >= query.data.recording.expected_count
  ) {
    return { state, label: missingMicrophoneLabel(query.data.recording.missing_count ?? 1) };
  }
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

function analysisBadge(
  statusQuery: QueryState<Schemas["StationStatus"]>,
  alertsQuery: QueryState<Schemas["AlertPage"]>,
  modulesQuery: QueryState<Schemas["ModulePage"]>,
): { state: TileState; label: string } | undefined {
  if (statusQuery.kind === "loading") return undefined;
  const state = analysisTileState(statusQuery, alertsQuery, modulesQuery);
  if (statusQuery.kind === "ok") {
    const view = analysisTileText(
      statusQuery.data,
      modulesQuery.kind === "ok" ? modulesQuery.data.items : null,
      {
        locale: i18n.locale,
        stale: statusQuery.stale !== undefined,
        state,
        alerts: activeAnalysisAlerts(alertsQuery),
      },
    );
    return { state, label: view.badge };
  }
  return { state, label: m.overview_state_unknown() };
}

let recordingStatus = $derived(recordingBadge(station.status.state));
let storageStatus = $derived(storageBadge(storage));
let uploadStatus = $derived(uploadBadge(station.sync.state));
let analysisStatus = $derived(analysisBadge(station.status.state, alertsState, modulesState));
</script>

<section aria-labelledby="glance-title">
  <h2 id="glance-title" class="mb-2 text-[1.0625rem] font-semibold sm:mb-3">{m.overview_glance()}</h2>
  <div class="space-y-2 sm:space-y-3.5">
    <div class="@container">
      <div class="grid grid-cols-2 gap-2 sm:gap-3.5 @[820px]:grid-cols-4">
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
              {@const missingCount = data.recording.missing_count ?? 0}
              {#if missingCount > 0 && data.recording.expected_count === 0 && data.recording.recording_count === 0}
                <p class={NOW_NUMBER} data-testid="tile-recording-missing">
                  {reportedLabel(missingMicrophoneLabel(missingCount), stale !== null)}
                </p>
                <div class={NOW_LINES}>
                  <p class={NOW_SUB} data-testid="tile-recording-label">
                    {missingMicrophoneAction(missingCount)}
                  </p>
                </div>
              {:else}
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
                  {#if missingCount > 0}
                    <p class={NOW_SUB} data-testid="tile-recording-missing">
                      {missingMicrophoneLabel(missingCount)} · {missingMicrophoneAction(missingCount)}
                    </p>
                  {/if}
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
              {/if}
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

        <Tile
          label={m.ov_analysis_title()}
          follows="now"
          href={range.href("/station/modules")}
          status={analysisStatus}
          testid="tile-analysis"
        >
          <QueryView
            state={station.status.state}
            lines={2}
            unavailable={{
              title: m.status_unavailable_title(),
              text: m.ov_analysis_unavailable_text(),
            }}
          >
            {#snippet children(data, stale)}
              {@const view = analysisTileText(
                data,
                modulesState.kind === "ok" ? modulesState.data.items : null,
                {
                  locale: i18n.locale,
                  stale: stale !== null,
                  state: analysisTileState(station.status.state, alertsState, modulesState),
                  alerts: activeAnalysisAlerts(alertsState),
                },
              )}
              <p class={NOW_NUMBER}>{view.value}</p>
              {#if view.detail || view.analyzers.length > 0}
                <div class={NOW_LINES}>
                  {#if view.detail}
                    <p class={NOW_SUB} data-testid="analysis-detail">{view.detail}</p>
                  {/if}
                  {#each view.analyzers as analyzer (analyzer.id)}
                    <p class={NOW_SUB} data-testid="analysis-analyzer" data-analyzer={analyzer.id}>
                      {analyzer.text}
                    </p>
                  {/each}
                </div>
              {/if}
            {/snippet}
          </QueryView>
        </Tile>
      </div>
    </div>

    <div class="grid grid-cols-2 gap-2 sm:gap-3.5 min-[1100px]:grid-cols-3">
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
            <a
              href={speciesNewHref}
              class="inline-flex min-w-11 items-center gap-1 self-start rounded-sm text-sm text-muted-foreground underline underline-offset-4 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
              aria-label={m.ov_new_species_link({
                count: formatNumber(data.new_species_count, i18n.locale),
              })}
              data-testid="new-species-link"
            >
              {m.overview_new_species()}: <span class="num">{formatNumber(data.new_species_count, i18n.locale)}</span>
            </a>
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
  </div>
</section>
