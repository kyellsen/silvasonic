<script lang="ts">
// Console › Station detail (ADR-0047 §2.7, Phase 6): full status (including
// software version and dropped reports), microphones, storage, detection
// timeline, paginated alert history, station tokens, and admin station removal.
import { untrack } from "svelte";
import { call } from "#lib/api/client.ts";
import { type FleetSchemas, fleetApi } from "#lib/api/fleet.ts";
import { Query, type QueryState } from "#lib/api/query.svelte.ts";
import { auth } from "#lib/auth/session.svelte.ts";
import Chart from "#lib/charts/Chart.svelte";
import type { ChartOption } from "#lib/charts/echarts.ts";
import EmptyState from "#lib/components/EmptyState.svelte";
import Facts from "#lib/components/Facts.svelte";
import { cleanupForecast } from "#lib/components/forecast.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SelectField from "#lib/components/SelectField.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import StorageCard from "#lib/components/StorageCard.svelte";
import FleetAlertsPanel from "#lib/fleet/FleetAlertsPanel.svelte";
import { consoleHead } from "#lib/fleet/head.svelte.ts";
import RemoveStationPanel from "#lib/fleet/RemoveStationPanel.svelte";
import { canRemoveStation } from "#lib/fleet/remove.ts";
import {
  detectionsToday,
  droppedReportsCount,
  droppedReportsTone,
  formatClockSummary,
  microphoneNameIn,
  softwareVersionOf,
  stateTone,
  zoneOf,
} from "#lib/fleet/stations.ts";
import TokensPanel from "#lib/fleet/TokensPanel.svelte";
import {
  FLEET_TIMELINE_BUCKETS,
  type FleetTimelineBucket,
  shouldShowBucketPicker,
  timelineBucketLabel,
  timelineBucketOf,
  withTimelineBucket,
} from "#lib/fleet/timeline.ts";
import { fetchAllStationTokens, TOKEN_PAGE_LIMIT } from "#lib/fleet/tokens.ts";
import { fleetWords } from "#lib/fleet/words.ts";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDateTime, formatDay, formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  recordingStateLabel,
  recordingTone,
  reportedLabel,
  stationStateLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { station as appStation, REFRESH_MS } from "#lib/shell/station.svelte.ts";
import { viewport } from "#lib/shell/viewport.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

let stationId = $derived(page.params.station_id ?? "");
let bucket = $derived(timelineBucketOf(page.url.searchParams));
let canRemove = $derived(canRemoveStation(auth.session, appStation.info.data));
let bucketOptions = $derived(
  FLEET_TIMELINE_BUCKETS.map((value) => ({ value, label: timelineBucketLabel(value) })),
);

const stationQuery = new Query<FleetSchemas["FleetStation"]>({ within: REFRESH_MS });
const timelineQuery = new Query<FleetSchemas["DetectionTimeline"]>({ within: REFRESH_MS });
const tokensQuery = new Query<FleetSchemas["StationTokenPage"]>({ within: REFRESH_MS });

let now = $state(new Date());
let stationNotFound = $state(false);
const words = fleetWords();

function loadTokens(id: string, how: "refresh" | "load" = "refresh"): void {
  if (!id) return;
  const request = (signal: AbortSignal) =>
    fetchAllStationTokens(
      (cursor, pageSignal) =>
        call(
          fleetApi.GET("/station-tokens", {
            params: { query: { limit: TOKEN_PAGE_LIMIT, cursor } },
            signal: pageSignal,
          }),
        ),
      signal,
    );
  void (how === "load" ? tokensQuery.load(request) : tokensQuery.refresh(request));
}

function load(id: string, currentBucket: FleetTimelineBucket): void {
  if (!id) return;
  now = new Date();
  void stationQuery.refresh(async (signal) => {
    const result = await call(
      fleetApi.GET("/stations/{station_id}", { params: { path: { station_id: id } }, signal }),
    );
    if (!signal.aborted && id === stationId) {
      stationNotFound =
        result.kind === "problem" &&
        result.problem.status === 404 &&
        result.problem.code !== "module_unavailable";
    }
    return result;
  });
  void timelineQuery.refresh((signal) =>
    call(
      fleetApi.GET("/stations/{station_id}/stats/detections/timeline", {
        params: { path: { station_id: id }, query: { bucket: currentBucket } },
        signal,
      }),
    ),
  );
  loadTokens(id);
}

$effect(() => {
  const id = stationId;
  const currentBucket = bucket;
  if (!id) return;
  stationNotFound = false;
  untrack(() => load(id, currentBucket));
  const reread = (): void => {
    if (document.visibilityState === "visible") load(id, currentBucket);
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    stationQuery.abort();
    timelineQuery.abort();
    tokensQuery.abort();
  };
});

function setBucket(value: string): void {
  const search = withTimelineBucket(page.url.searchParams, value).toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

let currentStation = $derived(stationQuery.data);
let zone = $derived(currentStation ? (zoneOf(currentStation) ?? "UTC") : "UTC");

$effect(() => {
  consoleHead.detailTitle = currentStation?.name ?? null;
  return () => {
    consoleHead.detailTitle = null;
  };
});

function timelineOption(
  items: FleetSchemas["DetectionTimeline"]["items"],
  tz: string,
): ChartOption {
  return {
    animation: false,
    grid: { left: 4, right: 8, top: 12, bottom: 4, containLabel: true },
    tooltip: { trigger: "item" },
    xAxis: {
      type: "category",
      data: items.map((item) => formatDay(new Date(item.start), i18n.locale, tz)),
      axisTick: { alignWithLabel: true },
    },
    yAxis: { type: "value", minInterval: 1 },
    series: [
      {
        type: "bar",
        name: m.overview_detections(),
        data: items.map((item) => item.detection_count),
        barMaxWidth: 28,
        emphasis: { focus: "self" },
      },
    ],
  };
}

function storageState(storage: FleetSchemas["Storage"]): QueryState<FleetSchemas["Storage"]> {
  return { kind: "ok", data: storage };
}
</script>

<svelte:head>
  <title>
    {i18n.locale &&
      `${currentStation ? currentStation.name : m.fleet_stations_title()} · Silvasonic ${m.console_name()}`}
  </title>
</svelte:head>

{#if viewport.wide}
  <div class="mb-4">
    <a
      href="/stations"
      class="inline-flex min-h-11 items-center gap-1.5 rounded-md text-sm text-muted-foreground hover:text-foreground"
      data-testid="fleet-back"
    >
      ← {m.fleet_back_to_stations()}
    </a>
  </div>
{/if}

{#if stationNotFound && stationQuery.state.kind === "unavailable"}
  <EmptyState
    kind="empty"
    title={m.fleet_station_not_found_title()}
    text={m.fleet_station_not_found_text()}
  />
{:else}
  <QueryView state={stationQuery.state} lines={6} {...words}>
    {#snippet children(station, stale)}
      {@const report = station.report}
      {@const silent = station.state === "silent"}
      {@const past = stale !== null}
      {@const knownStationZone = zoneOf(station)}
      {@const clockText = formatClockSummary(station, i18n.locale)}
      {@const today = detectionsToday(station, now)}
      {@const dropped = droppedReportsCount(station)}
      {@const droppedTone = droppedReportsTone(dropped, past)}
      {@const forecast =
        report?.storage?.retention_level === "normal" &&
        report.storage.days_until_cleanup !== null &&
        report.storage.days_until_cleanup !== undefined
          ? cleanupForecast(
              report.storage.days_until_cleanup,
              report.storage.thresholds.warning_percent,
              i18n.locale,
            )
          : null}
      {@const resources = report?.status?.resources ?? null}

      <div class="space-y-4" data-testid="fleet-station-detail" data-state={station.state}>
        <header class="flex items-start gap-3">
          <StateDot tone={past ? "unknown" : stateTone(station.state)} class="mt-2.5" />
          <div class="min-w-0 flex-1">
            <h1 class="truncate text-[1.75rem] leading-tight font-semibold">{station.name}</h1>
            <p class="text-sm text-muted-foreground">
              {reportedLabel(stationStateLabel(station.state), past)}{#if station.last_report_at}{" · "}{m.fleet_last_contact()}:
                {formatRelative(new Date(station.last_report_at), now, i18n.locale)}{/if}
            </p>
          </div>
          {#if station.alerts.critical_count > 0 || station.alerts.warning_count > 0}
            <div
              class="flex shrink-0 flex-col items-end gap-1 text-xs"
              data-testid="fleet-detail-alert-badges"
            >
              {#if station.alerts.critical_count > 0}
                <span class="num rounded-full bg-danger-soft px-2 py-0.5 text-danger-text">
                  {m.fleet_alerts_critical({ count: station.alerts.critical_count })}
                </span>
              {/if}
              {#if station.alerts.warning_count > 0}
                <span class="num rounded-full bg-warning-soft px-2 py-0.5 text-warning-text">
                  {m.fleet_alerts_warning({ count: station.alerts.warning_count })}
                </span>
              {/if}
            </div>
          {/if}
        </header>

        {#if silent && station.silent_since}
          <p
            class="rounded-lg bg-danger-soft px-3 py-2 text-sm font-medium text-danger-text"
            data-testid="fleet-detail-silent"
          >
            {knownStationZone === null
              ? m.fleet_silent_since_utc({
                  time: formatDateTime(new Date(station.silent_since), i18n.locale, "UTC"),
                })
              : m.fleet_silent_since({
                  time: formatDateTime(
                    new Date(station.silent_since),
                    i18n.locale,
                    knownStationZone,
                  ),
                  zone: knownStationZone,
                })}
          </p>
        {/if}

        <div class="grid gap-4 lg:grid-cols-2">
          <Panel title={m.fleet_station_status_title()} follows="now">
            <div data-testid="fleet-detail-status">
              <Facts
                rows={[
                  {
                    term: m.fleet_last_contact(),
                    value: station.last_report_at
                      ? formatDateTime(new Date(station.last_report_at), i18n.locale, zone)
                      : null,
                  },
                  {
                    term: m.fleet_first_contact(),
                    value: station.first_report_at
                      ? formatDateTime(new Date(station.first_report_at), i18n.locale, zone)
                      : null,
                  },
                  { term: m.fleet_clock(), value: clockText },
                  {
                    term: m.fleet_detections_today(),
                    value: today
                      ? m.fleet_detections_today_count({
                          detections: formatNumber(today.detections, i18n.locale),
                          species: formatNumber(today.species, i18n.locale),
                        })
                      : null,
                  },
                  {
                    term: m.diagnostics_uptime(),
                    value:
                      report?.status?.uptime_s !== undefined && report?.status?.uptime_s !== null
                        ? formatDuration(report.status.uptime_s, i18n.locale)
                        : null,
                  },
                  {
                    term: m.status_upload(),
                    value:
                      report?.status?.sync?.pending_count !== undefined &&
                      report?.status?.sync?.pending_count !== null
                        ? m.status_upload_pending({ count: report.status.sync.pending_count })
                        : null,
                  },
                  {
                    term: m.diagnostics_cpu(),
                    value:
                      resources?.cpu_percent !== undefined && resources?.cpu_percent !== null
                        ? formatPercent(resources.cpu_percent, i18n.locale)
                        : null,
                  },
                  {
                    term: m.diagnostics_memory(),
                    value:
                      resources?.memory_used_bytes !== undefined &&
                      resources?.memory_used_bytes !== null &&
                      resources?.memory_total_bytes !== undefined &&
                      resources?.memory_total_bytes !== null
                        ? `${formatBytes(resources.memory_used_bytes, i18n.locale)} / ${formatBytes(resources.memory_total_bytes, i18n.locale)}`
                        : null,
                  },
                  {
                    term: m.diagnostics_temperature(),
                    value:
                      resources?.temperature_c !== undefined && resources?.temperature_c !== null
                        ? `${formatNumber(resources.temperature_c, i18n.locale, 1)} °C`
                        : null,
                  },
                  { term: m.identity_software(), value: softwareVersionOf(station) },
                  { term: m.identity_hardware(), value: report?.station.hardware?.model ?? null },
                  { term: m.identity_timezone(), value: report?.station.timezone ?? null },
                ]}
              />
              <dl class="border-t text-sm">
                <div
                  class="flex items-baseline justify-between gap-4 py-2"
                  data-testid="fleet-detail-dropped"
                  data-tone={droppedTone ?? "none"}
                >
                  <dt class="shrink-0 text-muted-foreground">{m.fc_dropped_reports()}</dt>
                  <dd class="num min-w-0 text-right">
                    {#if droppedTone}
                      <span
                        class="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium {past
                          ? 'bg-muted text-muted-foreground'
                          : 'bg-warning-soft text-warning-text'}"
                      >
                        <StateDot tone={droppedTone} />
                        {formatNumber(dropped, i18n.locale)}
                      </span>
                    {:else}
                      {formatNumber(dropped, i18n.locale)}
                    {/if}
                  </dd>
                </div>
              </dl>
              {#if dropped > 0}
                <p class="text-xs text-muted-foreground">{m.fc_dropped_reports_hint()}</p>
              {/if}
            </div>
          </Panel>

          <Panel title={m.status_microphones()} follows="now">
            <div data-testid="fleet-detail-microphones">
              {#if report?.microphones && report.microphones.length > 0}
                <ul class="divide-y text-sm">
                  {#each report.microphones as microphone (microphone.id)}
                    {@const activity = microphone.recording}
                    <li class="flex flex-wrap items-center gap-2 py-2.5">
                      <StateDot
                        tone={silent || past || activity.state === "unknown"
                          ? "unknown"
                          : recordingTone(activity)}
                      />
                      <div class="min-w-0 flex-1">
                        <p class="truncate font-medium">{microphone.name}</p>
                        {#if microphone.model}
                          <p class="truncate text-xs text-muted-foreground">{microphone.model}</p>
                        {/if}
                      </div>
                      <span class="shrink-0 text-muted-foreground">
                        {reportedLabel(recordingStateLabel(activity.state), silent || past)}{#if activity.last_segment_at}{" · "}{formatRelative(
                            new Date(activity.last_segment_at),
                            now,
                            i18n.locale,
                          )}{/if}
                      </span>
                    </li>
                  {/each}
                </ul>
              {:else if !report || report.microphones === null}
                <p class="text-sm text-muted-foreground">{m.fleet_microphones_unreported()}</p>
              {:else}
                <p class="text-sm text-muted-foreground">{m.fleet_microphones_none()}</p>
              {/if}
            </div>
          </Panel>
        </div>

        <div class="grid gap-4 lg:grid-cols-2">
          <div data-testid="fleet-detail-storage">
            {#if report?.storage}
              <StorageCard
                state={storageState(report.storage)}
                archived={report.storage.held_for_archive_bytes > 0}
              />
              {#if forecast}
                <p class="mt-2 px-1 text-sm text-muted-foreground">
                  {m.storage_forecast()}: {forecast}
                </p>
              {/if}
            {:else}
              <Panel title={m.storage_usage()} follows="now">
                <p class="text-sm text-muted-foreground">{m.fleet_storage_unreported()}</p>
              </Panel>
            {/if}
          </div>

          <Panel title={m.fleet_timeline_title()} follows="now">
            <div data-testid="fleet-detail-timeline">
              {#if shouldShowBucketPicker()}
                <div class="mb-3 max-w-xs">
                  <SelectField
                    label={m.fc_timeline_bucket_label()}
                    value={bucket}
                    options={bucketOptions}
                    onchange={setBucket}
                    testid="filter-timeline-bucket"
                  />
                </div>
              {/if}
              <QueryView state={timelineQuery.state} lines={4} {...words}>
                {#snippet children(timeline)}
                  {#if timeline.items.length === 0}
                    <p class="text-sm text-muted-foreground">{m.fleet_timeline_none()}</p>
                  {:else}
                    <Chart
                      option={timelineOption(timeline.items, zone)}
                      label={m.fleet_timeline_title()}
                      height={200}
                    />
                    <ul class="mt-3 divide-y text-sm" data-testid="fleet-timeline-days">
                      {#each timeline.items.toReversed() as day (day.start)}
                        <li class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-0.5 py-1.5">
                          <span class="text-muted-foreground">
                            {formatDay(new Date(day.start), i18n.locale, zone)}
                          </span>
                          <span class="num">
                            {m.fleet_timeline_detections({
                              count: formatNumber(day.detection_count, i18n.locale),
                            })} · {m.fleet_timeline_species({
                              count: formatNumber(day.species_count, i18n.locale),
                            })}
                          </span>
                        </li>
                      {/each}
                    </ul>
                  {/if}
                {/snippet}
              </QueryView>
            </div>
          </Panel>
        </div>

        <FleetAlertsPanel
          title={m.fleet_station_alerts_title()}
          stationId={station.id}
          {now}
          microphoneName={(id) => microphoneNameIn([station], id)}
          zoneFor={() => zone}
          containerTestId="fleet-detail-alerts"
          emptyTestId="fleet-detail-alerts-none"
          radioName="fleet-station-alerts-filter"
        />

        <TokensPanel
          stationId={station.id}
          stationName={station.name}
          tokens={tokensQuery.state}
          {now}
          onchange={() => loadTokens(station.id, "load")}
        />

        {#if canRemove}
          <RemoveStationPanel stationId={station.id} stationName={station.name} />
        {/if}
      </div>
    {/snippet}
  </QueryView>
{/if}
