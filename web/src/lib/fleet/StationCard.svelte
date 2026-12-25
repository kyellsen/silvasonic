<script lang="ts">
// One station in the Console's list (console draft §4), in the order of
// weight: its state as the server judges it and the last contact, out of
// contact prominently; then whether each microphone records, from the last
// report; then its open alerts. Quieter facts follow. Times of day are told
// in the station's zone and name it, durations against `now`. Of a station
// out of contact, nothing is coloured as the present: its microphones show
// what it last reported, with hollow dots. So does every station while the
// list could not be read again (`past`): its state is the server's last word.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import Facts from "#lib/components/Facts.svelte";
import { cleanupForecast } from "#lib/components/forecast.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDateTime, formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import {
  recordingStateLabel,
  recordingTone,
  reportedLabel,
  stationStateLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { detectionsToday, formatClockSummary, stateTone, zoneOf } from "./stations.ts";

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

let report = $derived(station.report);
let silent = $derived(station.state === "silent");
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
let today = $derived(detectionsToday(station, now));
let stateId = $derived(`station-state-${station.id}`);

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
  data-state={station.state}
>
  <header class="relative flex items-start gap-3">
    <StateDot tone={past ? "unknown" : stateTone(station.state)} class="mt-2" />
    <div class="min-w-0 flex-1">
      <h2 class="min-w-0 text-base font-semibold">
        <a
          href="/stations/{station.id}"
          aria-describedby={stateId}
          class="block max-w-full rounded-sm hover:underline focus-visible:underline pointer-coarse:after:absolute pointer-coarse:after:inset-0 pointer-coarse:after:content-['']"
        >
          <span class="block truncate">{station.name}</span>
        </a>
      </h2>
      <p id={stateId} class="text-sm text-muted-foreground">
        {reportedLabel(stationStateLabel(station.state), past)}{#if station.last_report_at}{" · "}{m.fleet_last_contact()}: {formatRelative(
            new Date(station.last_report_at),
            now,
            i18n.locale,
          )}{/if}
      </p>
    </div>
    {#if station.alerts.critical_count > 0 || station.alerts.warning_count > 0}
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

  {#if silent && station.silent_since}
    <p
      class="rounded-lg bg-danger-soft px-3 py-2 text-sm font-medium text-danger-text"
      data-testid="fleet-station-silent"
    >
      {silentSince(station.silent_since)}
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
    {:else}
      <p class="mt-1 text-sm text-muted-foreground">{m.fleet_microphones_none()}</p>
    {/if}
  </section>

  <Facts
    rows={[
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
      { term: m.identity_software(), value: report?.station.software.version ?? null },
    ]}
  />
</article>
