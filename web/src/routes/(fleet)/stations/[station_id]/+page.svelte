<script lang="ts">
// Console › Station detail (ADR-0047 §2.7, ADR-0057 §2.7): lifecycle, group,
// registration and board-change facts, full status/microphones/storage/daily
// detections when a report exists (omitted without empty panels before the
// first report), paginated alert history with bench-unsent notes, station
// tokens (locked on retired stations), and admin deliver/retire/remove actions.
import { tick, untrack } from "svelte";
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
import { alertNotSentNote } from "#lib/fleet/alerts.ts";
import DeliverStationPanel from "#lib/fleet/DeliverStationPanel.svelte";
import FleetAlertsPanel from "#lib/fleet/FleetAlertsPanel.svelte";
import FleetTimelineDays from "#lib/fleet/FleetTimelineDays.svelte";
import FleetTimelineGroups from "#lib/fleet/FleetTimelineGroups.svelte";
import { groupOf } from "#lib/fleet/filters.ts";
import { consoleHead } from "#lib/fleet/head.svelte.ts";
import {
  canCreateStationToken,
  canDeliverStation,
  canRetireStation,
  unreportedDetailNotice,
} from "#lib/fleet/lifecycle.ts";
import RemoveStationPanel from "#lib/fleet/RemoveStationPanel.svelte";
import { canRemoveStation } from "#lib/fleet/remove.ts";
import {
  degradedReasonLabels,
  detectionsToday,
  droppedReportsCount,
  droppedReportsTone,
  formatClockSummary,
  formatSlotSummary,
  isBenchIdle,
  isHistoricalDetail,
  microphoneNameIn,
  missingMicrophonesCount,
  softwareVersionOf,
  stationCardDataState,
  stationCardTone,
  stationNamesOf,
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
import { formatDateTime, formatDateTimeFull, formatDay, formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  missingMicrophoneAction,
  missingMicrophoneLabel,
  recordingStateLabel,
  recordingTone,
  reportedLabel,
  stationLifecycleLabel,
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
let deliveredNotice = $state<string | null>(null);
let retiredNotice = $state<string | null>(null);
let deliveredBanner = $state<HTMLElement | null>(null);
let retiredBanner = $state<HTMLElement | null>(null);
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

function loadTimeline(id: string, currentBucket: FleetTimelineBucket): void {
  if (!id) return;
  void timelineQuery.refresh((signal) =>
    call(
      fleetApi.GET("/stations/{station_id}/stats/detections/timeline", {
        params: { path: { station_id: id }, query: { bucket: currentBucket } },
        signal,
      }),
    ),
  );
}

function loadStation(id: string): void {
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
  loadTokens(id);
}

$effect(() => {
  const id = stationId;
  if (!id) return;
  stationNotFound = false;
  deliveredNotice = null;
  retiredNotice = null;
  untrack(() => loadStation(id));
  const reread = (): void => {
    if (document.visibilityState === "visible") loadStation(id);
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    stationQuery.abort();
    tokensQuery.abort();
  };
});

let currentStation = $derived(stationQuery.data);
let hasReport = $derived(currentStation !== null && currentStation.report !== null);

$effect(() => {
  const id = stationId;
  const currentBucket = bucket;
  const active = hasReport;
  if (!id || !active) {
    timelineQuery.abort();
    return;
  }
  untrack(() => loadTimeline(id, currentBucket));
  const reread = (): void => {
    if (document.visibilityState === "visible") loadTimeline(id, currentBucket);
  };
  const timer = setInterval(reread, REFRESH_MS);
  document.addEventListener("visibilitychange", reread);
  return () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", reread);
    timelineQuery.abort();
  };
});

function setBucket(value: string): void {
  const search = withTimelineBucket(page.url.searchParams, value).toString();
  void goto(`${page.url.pathname}${search === "" ? "" : `?${search}`}`, { reset: false });
}

let zone = $derived(currentStation ? (zoneOf(currentStation) ?? "UTC") : "UTC");
let currentNames = $derived(currentStation ? stationNamesOf(currentStation) : null);

$effect(() => {
  consoleHead.detailTitle = currentNames?.primary ?? null;
  return () => {
    consoleHead.detailTitle = null;
  };
});

async function handleDelivered(updated: FleetSchemas["FleetStation"]): Promise<void> {
  stationQuery.abort();
  stationQuery.patch(() => updated);
  deliveredNotice = stationNamesOf(updated).primary;
  retiredNotice = null;
  await tick();
  window.scrollTo({ top: 0, behavior: "instant" });
  deliveredBanner?.focus({ preventScroll: true });
}

async function handleRetired(updated: FleetSchemas["FleetStation"]): Promise<void> {
  // The name just typed to confirm: a retired bench station is headed by its
  // reported name again, which may be the default of many devices.
  const confirmedName = currentNames?.primary ?? stationNamesOf(updated).primary;
  stationQuery.abort();
  stationQuery.patch(() => updated);
  retiredNotice = confirmedName;
  deliveredNotice = null;
  loadTokens(updated.id, "load");
  await tick();
  window.scrollTo({ top: 0, behavior: "instant" });
  retiredBanner?.focus({ preventScroll: true });
}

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
      `${currentNames ? currentNames.primary : m.fleet_stations_title()} · Silvasonic ${m.console_name()}`}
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
      {@const lifecycle = station.lifecycle}
      {@const isBench = lifecycle === "prepared"}
      {@const benchIdle = isBenchIdle(station, now)}
      {@const isDelivered = lifecycle === "delivered"}
      {@const isRetired = lifecycle === "retired"}
      {@const silent = !isBench && !isDelivered && !isRetired && station.state === "silent"}
      {@const past = stale !== null}
      {@const historical = isHistoricalDetail(station, now, past)}
      {@const inactiveLifecycle = isRetired || isDelivered}
      {@const unreportedNotice = unreportedDetailNotice(station)}
      {@const names = stationNamesOf(station)}
      {@const group = groupOf(station)}
      {@const knownStationZone = zoneOf(station)}
      {@const clockText = formatClockSummary(station, i18n.locale)}
      {@const slotText = formatSlotSummary(station)}
      {@const today = detectionsToday(station, now)}
      {@const dropped = droppedReportsCount(station)}
      {@const droppedTone = droppedReportsTone(dropped, historical)}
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
      {@const headerTone = stationCardTone(station, now, past)}
      {@const showAlertsPanel =
        report !== null ||
        station.first_report_at !== null ||
        station.alerts.critical_count > 0 ||
        station.alerts.warning_count > 0}
      {@const canDeliver = canDeliverStation(station, auth.session, appStation.info.data)}
      {@const canRetire = canRetireStation(station, auth.session, appStation.info.data)}
      {@const lifecycleLabel = lifecycle ? stationLifecycleLabel(lifecycle) : null}
      {@const missingCount = missingMicrophonesCount(station)}
      {@const degradedReasons = degradedReasonLabels(station)}

      <div
        class="space-y-4"
        data-testid="fleet-station-detail"
        data-state={stationCardDataState(station)}
        data-lifecycle={lifecycle ?? "reporting"}
      >
        {#if deliveredNotice}
          <div
            bind:this={deliveredBanner}
            tabindex="-1"
            class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-muted px-3.5 py-2.5 text-sm text-foreground focus-visible:outline-(length:--arbo-focus-width) focus-visible:outline-ring"
            role="status"
            data-testid="fleet-delivered-notice"
          >
            <p>{m.fc_deliver_success({ station: deliveredNotice })}</p>
            <a
              href="/stations?lifecycle=prepared"
              class="inline-flex min-h-11 items-center font-medium underline underline-offset-2"
              data-testid="fleet-back-to-bench"
            >
              {m.fc_deliver_back_to_bench()}
            </a>
          </div>
        {/if}

        {#if retiredNotice}
          <p
            bind:this={retiredBanner}
            tabindex="-1"
            class="rounded-lg bg-muted px-3.5 py-2.5 text-sm text-foreground focus-visible:outline-(length:--arbo-focus-width) focus-visible:outline-ring"
            role="status"
            data-testid="fleet-retired-notice"
          >
            {m.fc_station_retired_notice({ station: retiredNotice })}
          </p>
        {/if}

        <header class="flex items-start gap-3">
          <StateDot tone={headerTone} class="mt-2.5" />
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <h1 class="truncate text-[1.75rem] leading-tight font-semibold">{names.primary}</h1>
              {#if lifecycleLabel}
                <span
                  class="rounded-full bg-muted px-2.5 py-0.5 text-xs font-medium text-foreground"
                  data-testid="fleet-detail-lifecycle"
                >
                  {lifecycleLabel}
                </span>
              {/if}
            </div>
            {#if names.secondary}
              <p
                class="text-sm text-muted-foreground"
                data-testid="fleet-detail-secondary-name"
              >
                {names.secondaryKind === "reported"
                  ? m.fc_name_reported_as({ name: names.secondary })
                  : m.fc_name_registered_as({ name: names.secondary })}
              </p>
            {/if}
            <p class="text-sm text-muted-foreground">
              {#if isRetired}
                {stationLifecycleLabel("retired")} · {station.last_report_at
                  ? `${m.fleet_last_contact()}: ${formatRelative(new Date(station.last_report_at), now, i18n.locale)}`
                  : m.fc_stations_retired_never_reported()}
              {:else if isDelivered}
                {station.last_report_at
                  ? m.fc_delivered_last_bench({
                      time: formatRelative(new Date(station.last_report_at), now, i18n.locale),
                    })
                  : m.fc_delivered_never_reported()}
              {:else if isBench && report === null}
                {m.fc_bench_not_reported()}{#if station.prepared_at}{" · "}{m.fc_bench_registered_ago({
                    age: formatRelative(new Date(station.prepared_at), now, i18n.locale),
                  })}{/if}
              {:else}
                {isBench && station.state === "silent"
                  ? stationLifecycleLabel("prepared")
                  : reportedLabel(stationStateLabel(station.state), past || benchIdle)}{#if station.last_report_at}{" · "}{m.fleet_last_contact()}:
                  {formatRelative(new Date(station.last_report_at), now, i18n.locale)}{/if}
              {/if}
            </p>
          </div>
          {#if !isRetired && !isDelivered && (station.alerts.critical_count > 0 || station.alerts.warning_count > 0)}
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

        {#if isDelivered}
          <p
            class="rounded-lg bg-muted px-3.5 py-2.5 text-sm text-foreground"
            data-testid="fleet-detail-delivered-note"
          >
            {m.fc_delivered_alarms_note()}
          </p>
        {:else if !isRetired && !silent && degradedReasons.length > 0}
          <p
            class="rounded-lg px-3.5 py-2.5 text-sm font-medium {historical
              ? 'bg-muted text-muted-foreground'
              : 'bg-warning-soft text-warning-text'}"
            data-testid="fleet-detail-degraded-reasons"
          >
            {degradedReasons.join(" · ")}
          </p>
        {/if}

        <div class="grid gap-4 {report !== null ? 'lg:grid-cols-2' : ''}">
          <Panel
            title={m.fleet_station_status_title()}
            follows={report !== null && !inactiveLifecycle ? "now" : undefined}
          >
            <div data-testid="fleet-detail-status">
              {#if unreportedNotice}
                <p class="mb-3 text-sm text-muted-foreground" data-testid="fleet-detail-unreported">
                  {unreportedNotice}
                </p>
              {/if}
              <Facts
                rows={[
                  { term: m.fc_station_lifecycle(), value: lifecycleLabel },
                  {
                    term: m.fc_degraded_reasons(),
                    value: degradedReasons.length > 0 ? degradedReasons.join(" · ") : null,
                  },
                  { term: m.fc_station_group(), value: group },
                  { term: m.fc_registered_name(), value: station.registered_name ?? null },
                  {
                    term: m.fc_registered_at(),
                    value: station.prepared_at
                      ? formatDateTimeFull(new Date(station.prepared_at), i18n.locale, zone)
                      : null,
                  },
                  {
                    term: m.fc_board_previous_serial(),
                    value: station.previous_board_serial ?? null,
                    mono: true,
                  },
                  {
                    term: m.fc_board_changed_at(),
                    value: station.board_serial_changed_at
                      ? formatDateTimeFull(
                          new Date(station.board_serial_changed_at),
                          i18n.locale,
                          zone,
                        )
                      : null,
                  },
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
                  { term: m.fc_slot(), value: slotText },
                  { term: m.identity_hardware(), value: report?.station.hardware?.model ?? null },
                  { term: m.identity_timezone(), value: report?.station.timezone ?? null },
                ]}
              />
              {#if report !== null}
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
                          class="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium {historical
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
              {/if}
            </div>
          </Panel>

          {#if report !== null}
            <Panel title={m.status_microphones()} follows={inactiveLifecycle ? undefined : "now"}>
              <div data-testid="fleet-detail-microphones">
                {#if missingCount > 0}
                  <div
                    class="rounded-lg px-3.5 py-2.5 text-sm {report.microphones &&
                    report.microphones.length > 0
                      ? 'mb-3'
                      : ''} {historical
                      ? 'bg-muted text-muted-foreground'
                      : 'bg-warning-soft text-warning-text'}"
                    data-testid="fleet-detail-microphone-missing"
                  >
                    <p class="font-medium">{missingMicrophoneLabel(missingCount)}</p>
                    <p class="mt-0.5">{missingMicrophoneAction(missingCount)}</p>
                  </div>
                {/if}
                {#if report.microphones && report.microphones.length > 0}
                  <ul class="divide-y text-sm">
                    {#each report.microphones as microphone (microphone.id)}
                      {@const activity = microphone.recording}
                      <li class="flex flex-wrap items-center gap-2 py-2.5">
                        <StateDot
                          tone={historical || activity.state === "unknown"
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
                          {reportedLabel(
                            recordingStateLabel(activity.state),
                            historical,
                          )}{#if activity.last_segment_at}{" · "}{formatRelative(
                              new Date(activity.last_segment_at),
                              now,
                              i18n.locale,
                            )}{/if}
                        </span>
                      </li>
                    {/each}
                  </ul>
                {:else if report.microphones === null}
                  <p class="text-sm text-muted-foreground">{m.fleet_microphones_unreported()}</p>
                {:else if missingCount === 0}
                  <p class="text-sm text-muted-foreground">{m.fleet_microphones_none()}</p>
                {/if}
              </div>
            </Panel>
          {/if}
        </div>

        {#if report !== null}
          <div class="grid gap-4 lg:grid-cols-2">
            <div data-testid="fleet-detail-storage">
              {#if report.storage}
                <StorageCard
                  state={storageState(report.storage)}
                  archived={report.storage.held_for_archive_bytes > 0}
                  muted={inactiveLifecycle}
                />
                {#if forecast && !inactiveLifecycle}
                  <p class="mt-2 px-1 text-sm text-muted-foreground">
                    {m.storage_forecast()}: {forecast}
                  </p>
                {/if}
              {:else}
                <Panel title={m.storage_usage()} follows={inactiveLifecycle ? undefined : "now"}>
                  <p class="text-sm text-muted-foreground">{m.fleet_storage_unreported()}</p>
                </Panel>
              {/if}
            </div>

            <Panel title={m.fleet_timeline_title()} follows={inactiveLifecycle ? undefined : "now"}>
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
                      <FleetTimelineGroups
                        items={timeline.items}
                        {zone}
                        muted={inactiveLifecycle}
                      />
                      <FleetTimelineDays
                        items={timeline.items}
                        {zone}
                        muted={inactiveLifecycle}
                      />
                    {/if}
                  {/snippet}
                </QueryView>
              </div>
            </Panel>
          </div>
        {/if}

        {#if showAlertsPanel}
          <FleetAlertsPanel
            title={m.fleet_station_alerts_title()}
            stationId={station.id}
            {now}
            microphoneName={(id) => microphoneNameIn([station], id)}
            zoneFor={() => zone}
            notSent={() => alertNotSentNote(station.lifecycle)}
            live={!isRetired}
            containerTestId="fleet-detail-alerts"
            emptyTestId="fleet-detail-alerts-none"
            radioName="fleet-station-alerts-filter"
          />
        {/if}

        <TokensPanel
          stationId={station.id}
          stationName={names.primary}
          tokens={tokensQuery.state}
          {now}
          retired={!canCreateStationToken(station)}
          onchange={() => loadTokens(station.id, "load")}
        />

        {#if canDeliver}
          <DeliverStationPanel {station} ondelivered={handleDelivered} />
        {/if}

        {#if canRetire}
          <RemoveStationPanel
            stationId={station.id}
            stationName={names.primary}
            mode="retire"
            onretired={handleRetired}
          />
        {/if}

        {#if canRemove}
          <RemoveStationPanel stationId={station.id} stationName={names.primary} mode="remove" />
        {/if}
      </div>
    {/snippet}
  </QueryView>
{/if}
