<script lang="ts">
// Station › Diagnostics: who the station is, and how it is doing. Identity
// comes from `GET /station`; load, clock and services from
// `GET /station/status`. A service opens in the inspector.
import Facts from "#lib/components/Facts.svelte";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatBytes } from "#lib/format/bytes.ts";
import { formatDuration } from "#lib/format/duration.ts";
import { formatNumber, formatPercent } from "#lib/format/number.ts";
import { formatDate, formatDateTimeFull } from "#lib/format/time.ts";
import { i18n, LANGUAGE_NAMES } from "#lib/i18n/locale.svelte.ts";
import {
  componentMessage,
  componentStateLabel,
  missingMicrophoneLabel,
  reportedLabel,
  stationStateLabel,
} from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { isLocale } from "#lib/paraglide/runtime.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import AlertsCard from "#lib/station/AlertsCard.svelte";
import { componentName, componentTone } from "#lib/station/components.ts";
import LogsCard from "#lib/station/LogsCard.svelte";

const STATUS_UNAVAILABLE = {
  get title() {
    return m.status_unavailable_title();
  },
  get text() {
    return m.status_unavailable_text();
  },
};
</script>

<div class="grid gap-3.5 lg:grid-cols-2">
  <AlertsCard />
  <Panel title={m.identity_title()} follows="now">
    <QueryView state={station.identity.state} lines={6}>
      {#snippet children(data)}
        <div data-testid="station-identity">
          <Facts
            rows={[
              { term: m.identity_name(), value: data.name },
              { term: m.identity_id(), value: data.id, mono: true },
              {
                term: m.identity_location(),
                value: data.location
                  ? `${formatNumber(data.location.latitude, i18n.locale, 4)}, ${formatNumber(data.location.longitude, i18n.locale, 4)}`
                  : m.identity_location_unset(),
              },
              { term: m.identity_timezone(), value: data.timezone ?? m.identity_timezone_unset() },
              {
                term: m.identity_language(),
                value: isLocale(data.language) ? LANGUAGE_NAMES[data.language]() : data.language,
              },
              { term: m.identity_software(), value: data.software.version },
              { term: m.identity_api(), value: data.software.api_version },
              { term: m.identity_hardware(), value: data.hardware?.model },
              { term: m.identity_architecture(), value: data.hardware?.architecture },
              { term: m.identity_serial(), value: data.hardware?.serial_number, mono: true },
              {
                term: m.identity_created(),
                value: formatDate(new Date(data.created_at), i18n.locale, range.zone),
              },
            ]}
          />
        </div>
      {/snippet}
    </QueryView>
  </Panel>

  <Panel title={m.diagnostics_system()} follows="now">
    <QueryView state={station.status.state} lines={5} unavailable={STATUS_UNAVAILABLE}>
      {#snippet children(data, stale)}
        <Facts
          rows={[
            {
              term: m.diagnostics_state(),
              value: reportedLabel(stationStateLabel(data.state), stale !== null),
            },
            {
              term: m.status_microphones(),
              value: reportedLabel(
                (data.recording.missing_count ?? 0) > 0
                  ? data.recording.expected_count === 0 && data.recording.recording_count === 0
                    ? missingMicrophoneLabel(data.recording.missing_count ?? 1)
                    : `${m.status_recording_count({
                        recording: formatNumber(data.recording.recording_count, i18n.locale),
                        expected: formatNumber(data.recording.expected_count, i18n.locale),
                      })} · ${missingMicrophoneLabel(data.recording.missing_count ?? 1)}`
                  : m.status_recording_count({
                      recording: formatNumber(data.recording.recording_count, i18n.locale),
                      expected: formatNumber(data.recording.expected_count, i18n.locale),
                    }),
                stale !== null,
              ),
            },
            {
              term: m.status_last_segment(),
              value: data.recording.last_segment_at
                ? formatDateTimeFull(
                    new Date(data.recording.last_segment_at),
                    i18n.locale,
                    range.zone,
                  )
                : null,
            },
            {
              term: m.diagnostics_alerts(),
              value: m.diagnostics_alerts_counts({
                critical: formatNumber(data.alerts.critical_count, i18n.locale),
                warning: formatNumber(data.alerts.warning_count, i18n.locale),
              }),
            },
            {
              term: m.diagnostics_cpu(),
              value: formatPercent(data.resources.cpu_percent, i18n.locale),
            },
            {
              term: m.diagnostics_temperature(),
              value:
                data.resources.temperature_c === null || data.resources.temperature_c === undefined
                  ? null
                  : `${formatNumber(data.resources.temperature_c, i18n.locale, 1)} °C`,
            },
            {
              term: m.diagnostics_memory(),
              value: m.storage_used_of({
                used: formatBytes(data.resources.memory_used_bytes, i18n.locale),
                total: formatBytes(data.resources.memory_total_bytes, i18n.locale),
              }),
            },
            { term: m.diagnostics_uptime(), value: formatDuration(data.uptime_s, i18n.locale) },
            {
              term: m.diagnostics_time(),
              value: formatDateTimeFull(new Date(data.time), i18n.locale, range.zone),
            },
            {
              term: m.status_clock(),
              value:
                data.clock.synced === null
                  ? null
                  : reportedLabel(
                      data.clock.synced ? m.status_clock_synced() : m.status_clock_unsynced(),
                      stale !== null,
                    ),
            },
            {
              term: m.diagnostics_analysis_pending(),
              value: formatNumber(data.analysis.pending_count, i18n.locale),
            },
          ]}
        />
      {/snippet}
    </QueryView>
  </Panel>

  <Panel title={m.diagnostics_services()} follows="now" class="lg:col-span-2">
    <QueryView state={station.status.state} lines={4} unavailable={STATUS_UNAVAILABLE}>
      {#snippet children(data, stale)}
        {#if data.components.length === 0}
          <p class="text-sm text-muted-foreground">{m.diagnostics_services_none()}</p>
        {:else}
          <ul class="-mx-2 divide-y" data-testid="services">
            {#each data.components as component (component.id)}
              <li>
                <button
                  type="button"
                  class="flex min-h-12 w-full items-center gap-3 rounded-lg px-2 py-2 text-left hover:bg-muted aria-pressed:bg-primary-soft"
                  aria-pressed={selection.key === `component:${component.id}`}
                  onclick={() => selection.select({ kind: "component", component })}
                >
                  <StateDot
                    tone={stale ? "unknown" : componentTone(component.state, component.message)}
                  />
                  <span class="min-w-0 flex-1">
                    <span class="block truncate text-base">
                      {componentName(component, (id) => station.microphoneName(id))}
                    </span>
                    {#if component.message}
                      <span class="block text-sm text-muted-foreground [overflow-wrap:anywhere]">
                        {componentMessage(component.message)}
                      </span>
                    {/if}
                  </span>
                  <span class="shrink-0 text-sm">
                    {reportedLabel(componentStateLabel(component.state), stale !== null)}
                  </span>
                </button>
              </li>
            {/each}
          </ul>
        {/if}
      {/snippet}
    </QueryView>
  </Panel>

  <LogsCard />
</div>
