<script lang="ts">
// One station in the Console's list (console draft §4, ADR-0057 §2.7):
// - Field (`reporting`, omitted, or unknown future lifecycle): state as the
//   server judges it, last contact, silence banner, microphones, and quiet facts.
// - Bench (`prepared`): registered age, not-reported notice before the first
//   report, or last contact, microphone count, clock, version and slot after;
//   never carries the alarm colour for silence.
// - On the way (`delivered`): name, group, last seen on the bench, and a note
//   that alarms begin with the first report from the field.
// - Retired (`retired`): name, group, last contact; quiet, no colours of a
//   present state, and never `ok`.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import Facts from "#lib/components/Facts.svelte";
import { cleanupForecast } from "#lib/components/forecast.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDateTime, formatRelative } from "#lib/format/time.ts";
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
import { groupOf } from "./filters.ts";
import {
  degradedReasonLabels,
  detectionsToday,
  formatBenchFacts,
  formatClockSummary,
  formatSlotSummary,
  isBenchIdle,
  isUnknownLifecycle,
  missingMicrophonesCount,
  softwareVersionOf,
  stationCardDataState,
  stationCardTone,
  stationNamesOf,
  zoneOf,
} from "./stations.ts";

let {
  station,
  now,
  past = false,
}: {
  station: FleetSchemas["FleetStation"];
  now: Date;
  /** Whether the list is only what the server last said (`Query.stale`). */
  past?: boolean;
} = $props();

let lifecycle = $derived(station.lifecycle);
let isBench = $derived(lifecycle === "prepared");
let benchIdle = $derived(isBenchIdle(station, now));
let isDelivered = $derived(lifecycle === "delivered");
let isRetired = $derived(lifecycle === "retired");
let unknownLifecycle = $derived(isUnknownLifecycle(lifecycle));

let names = $derived(stationNamesOf(station));
let group = $derived(groupOf(station));
let report = $derived(station.report);
let silent = $derived(!isBench && !isDelivered && !isRetired && station.state === "silent");
let recording = $derived(report?.status?.recording ?? null);
let forecast = $derived.by(() => {
  const storage = report?.storage;
  if (storage?.retention_level !== "normal") return null;
  const days = storage.days_until_cleanup;
  return days === null || days === undefined
    ? null
    : cleanupForecast(days, storage.thresholds.warning_percent, i18n.locale);
});
let pending = $derived(report?.status?.sync?.pending_count ?? null);
let zone = $derived(zoneOf(station));
let clockText = $derived(formatClockSummary(station, i18n.locale));
let benchFacts = $derived(formatBenchFacts(station, now, i18n.locale, past));
let slotText = $derived(formatSlotSummary(station));
let softwareVersion = $derived(softwareVersionOf(station));
let today = $derived(detectionsToday(station, now));
let stateId = $derived(`station-state-${station.id}`);

let dotTone = $derived(stationCardTone(station, now, past));
let cardDataState = $derived(stationCardDataState(station));
let missingCount = $derived(missingMicrophonesCount(station));
let degradedReasons = $derived(degradedReasonLabels(station));
let historicalReasons = $derived(silent || past || (isBench && benchIdle));

/** What the last report said, as such while the station is out of contact or the list is old. */
function reported(text: string): string {
  return reportedLabel(text, silent || past);
}

function silentSince(since: string): string {
  const time = formatDateTime(new Date(since), i18n.locale, zone ?? "UTC");
  return zone === null ? m.fleet_silent_since_utc({ time }) : m.fleet_silent_since({ time, zone });
}
</script>

<article
  class="@container flex flex-col gap-3 rounded-xl bg-card p-4 text-card-foreground ring-1 ring-foreground/10"
  data-testid="fleet-station"
  data-state={cardDataState}
  data-lifecycle={lifecycle ?? "reporting"}
>
  <header class="relative flex items-start gap-3">
    <StateDot tone={dotTone} class="mt-2" />
    <div class="min-w-0 flex-1">
      <div class="flex flex-wrap items-center gap-2">
        <h2 class="min-w-0 text-base font-semibold">
          <a
            href="/stations/{station.id}"
            aria-describedby={stateId}
            class="block max-w-full rounded-sm hover:underline focus-visible:underline pointer-coarse:after:absolute pointer-coarse:after:inset-0 pointer-coarse:after:content-['']"
          >
            <span class="block truncate">{names.primary}</span>
          </a>
        </h2>
        {#if unknownLifecycle && lifecycle}
          <span
            class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
            data-testid="fleet-station-lifecycle"
          >
            {stationLifecycleLabel(lifecycle)}
          </span>
        {/if}
      </div>
      {#if names.secondary}
        <p class="truncate text-xs text-muted-foreground" data-testid="fleet-station-secondary-name">
          {names.secondaryKind === "reported"
            ? m.fc_name_reported_as({ name: names.secondary })
            : m.fc_name_registered_as({ name: names.secondary })}
        </p>
      {/if}
      <p id={stateId} class="text-sm text-muted-foreground">
        {#if isRetired}
          {stationLifecycleLabel("retired")} · {station.last_report_at
            ? `${m.fleet_last_contact()}: ${formatRelative(new Date(station.last_report_at), now, i18n.locale)}`
            : m.fc_stations_retired_never_reported()}
        {:else if isDelivered}
          {stationLifecycleLabel("delivered")} · {station.last_report_at
            ? m.fc_delivered_last_bench({
                time: formatRelative(new Date(station.last_report_at), now, i18n.locale),
              })
            : m.fc_delivered_never_reported()}
        {:else if isBench}
          {#if report === null}
            {m.fc_bench_not_reported()}{#if station.prepared_at}{" · "}{m.fc_bench_registered_ago({
                age: formatRelative(new Date(station.prepared_at), now, i18n.locale),
              })}{/if}
          {:else}
            {station.state === "silent"
              ? stationLifecycleLabel("prepared")
              : reportedLabel(stationStateLabel(station.state), past || benchIdle)}{#if station.last_report_at}{" · "}{m.fleet_last_contact()}: {formatRelative(
                new Date(station.last_report_at),
                now,
                i18n.locale,
              )}{/if}{#if station.prepared_at}{" · "}{m.fc_bench_registered_ago({
                age: formatRelative(new Date(station.prepared_at), now, i18n.locale),
              })}{/if}
          {/if}
        {:else}
          {reportedLabel(stationStateLabel(station.state), past)}{#if station.last_report_at}{" · "}{m.fleet_last_contact()}: {formatRelative(
              new Date(station.last_report_at),
              now,
              i18n.locale,
            )}{/if}
        {/if}
      </p>
    </div>
    {#if !isRetired && !isDelivered && (station.alerts.critical_count > 0 || station.alerts.warning_count > 0)}
      <div class="flex shrink-0 flex-col items-end gap-1 text-xs" data-testid="fleet-station-alerts">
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

  {#if isRetired}
    {#if group}
      <Facts rows={[{ term: m.fc_station_group(), value: group }]} />
    {/if}
  {:else if isDelivered}
    <p class="text-sm text-muted-foreground" data-testid="fleet-delivered-alarms-note">
      {m.fc_delivered_alarms_note()}
    </p>
    {#if group}
      <Facts rows={[{ term: m.fc_station_group(), value: group }]} />
    {/if}
  {:else if isBench}
    {#if degradedReasons.length > 0}
      <p
        class="rounded-lg px-3 py-2 text-sm font-medium {historicalReasons
          ? 'bg-muted text-muted-foreground'
          : 'bg-warning-soft text-warning-text'}"
        data-testid="fleet-station-degraded-reasons"
      >
        {degradedReasons.join(" · ")}
      </p>
    {/if}
    {#if report !== null}
      <Facts
        rows={[
          { term: m.fc_station_group(), value: group },
          { term: m.status_microphones(), value: benchFacts.recording },
          { term: m.fleet_clock(), value: benchFacts.clock },
          { term: m.identity_software(), value: softwareVersion },
          { term: m.fc_slot(), value: slotText },
        ]}
      />
    {:else if group}
      <Facts rows={[{ term: m.fc_station_group(), value: group }]} />
    {/if}
  {:else}
    {#if silent && station.silent_since}
      <p
        class="rounded-lg bg-danger-soft px-3 py-2 text-sm font-medium text-danger-text"
        data-testid="fleet-station-silent"
      >
        {silentSince(station.silent_since)}
      </p>
    {:else if degradedReasons.length > 0}
      <p
        class="rounded-lg px-3 py-2 text-sm font-medium {historicalReasons
          ? 'bg-muted text-muted-foreground'
          : 'bg-warning-soft text-warning-text'}"
        data-testid="fleet-station-degraded-reasons"
      >
        {degradedReasons.join(" · ")}
      </p>
    {/if}

    <section>
      <p class="flex items-baseline gap-2 text-sm">
        <span class="font-medium">{m.status_microphones()}</span>
        {#if recording}
          <span class="num ml-auto text-muted-foreground" data-testid="fleet-station-recording">
            {reported(
              m.status_recording_count({
                recording: recording.recording_count,
                expected: recording.expected_count,
              }),
            )}
          </span>
        {/if}
      </p>
      {#if report?.microphones && report.microphones.length > 0}
        <ul class="mt-1 divide-y text-sm" data-testid="fleet-station-microphones">
          {#each report.microphones as microphone (microphone.id)}
            {@const activity = microphone.recording}
            <li class="flex flex-wrap items-center gap-x-2 gap-y-0.5 py-1.5">
              <span
                class="flex min-w-[calc(60%+1.25rem)] flex-1 items-center gap-2 pointer-fine:@[32rem]:min-w-0"
              >
                <StateDot
                  tone={silent || past || activity.state === "unknown"
                    ? "unknown"
                    : recordingTone(activity)}
                />
                <span class="min-w-0 truncate">{microphone.name}</span>
              </span>
              <span class="ml-auto max-w-full text-muted-foreground pointer-fine:@[32rem]:shrink-0">
                {reported(recordingStateLabel(activity.state))}{#if activity.last_segment_at}{" · "}{formatRelative(
                    new Date(activity.last_segment_at),
                    now,
                    i18n.locale,
                  )}{/if}
              </span>
            </li>
          {/each}
        </ul>
      {:else if !report || report.microphones === null}
        <p class="mt-1 text-sm text-muted-foreground">{m.fleet_microphones_unreported()}</p>
      {:else if missingCount > 0}
        <p class="mt-1 text-sm text-muted-foreground" data-testid="fleet-station-microphone-missing">
          {missingMicrophoneLabel(missingCount)} · {missingMicrophoneAction(missingCount)}
        </p>
      {:else}
        <p class="mt-1 text-sm text-muted-foreground">{m.fleet_microphones_none()}</p>
      {/if}
    </section>

    <Facts
      rows={[
        { term: m.fc_station_group(), value: group },
        {
          term: m.storage_usage(),
          value: report?.storage ? formatPercent(report.storage.used_percent, i18n.locale) : null,
        },
        { term: m.storage_forecast(), value: forecast },
        {
          term: m.status_upload(),
          value: pending === null ? null : m.status_upload_pending({ count: pending }),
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
        { term: m.identity_software(), value: softwareVersion },
      ]}
    />
  {/if}
</article>
