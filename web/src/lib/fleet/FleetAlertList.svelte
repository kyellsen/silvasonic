<script lang="ts">
// Fleet alerts as a list (active and resolved): each row shows its state dot,
// title, optional station/detail line, start time, and — when resolved — end
// time, duration, plain-language resolution label, and any dropped reports.
import type { FleetSchemas } from "#lib/api/fleet.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { formatDuration } from "#lib/format/duration.ts";
import { formatDateTime, formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { alertTitle } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { alertRemedy } from "#lib/shell/alerts.ts";
import {
  alertDroppedCount,
  alertDurationSeconds,
  alertResolutionLabel,
  alertTone,
  fleetAlertDetail,
  formatAlertDroppedReports,
  isAlertResolved,
} from "./alerts.ts";

type FleetAlert = FleetSchemas["FleetAlert"];

let {
  alerts,
  now,
  microphoneName,
  zoneFor,
  place,
  href,
  notSent,
  busy = false,
  past = false,
}: {
  alerts: FleetAlert[];
  /** Present instant for relative timestamps on active alerts. */
  now: Date;
  /** Microphone name lookup for `recording.stalled` alerts. */
  microphoneName: (id: string) => string | null;
  /** IANA time zone (or `"UTC"`) in which to format each alert's timestamps. */
  zoneFor: (alert: FleetAlert) => string;
  /** Station name shown before alert details on fleet-wide lists. */
  place?: (alert: FleetAlert) => string | null;
  /** Optional target link for an alert row (e.g. its station page). */
  href?: (alert: FleetAlert) => string | null;
  /** Optional note when the alert belongs to a bench/delivered station and is not sent out. */
  notSent?: (alert: FleetAlert) => string | null;
  /** Whether a reload for a new filter is in flight. */
  busy?: boolean;
  /** Whether the list is stale data kept after a failed refresh. */
  past?: boolean;
} = $props();
</script>

<ul
  class="-mx-2 divide-y text-sm transition-opacity aria-busy:opacity-60"
  aria-busy={busy}
  data-testid="alerts"
>
  {#each alerts as alert (alert.id)}
    {@const resolved = isAlertResolved(alert)}
    {@const path = href?.(alert) ?? null}
    {@const zone = zoneFor(alert)}
    {@const detail = [place?.(alert), fleetAlertDetail(alert, microphoneName, i18n.locale, now)]
      .filter(Boolean)
      .join(" · ")}
    {@const resolution = resolved ? alertResolutionLabel(alert.params.resolution) : null}
    {@const durationS = resolved ? alertDurationSeconds(alert) : null}
    {@const dropped = resolved ? alertDroppedCount(alert) : null}
    {@const remedy = resolved ? null : alertRemedy(alert.code, alert.params)}
    {@const unsentNote = notSent?.(alert) ?? null}
    {#snippet body()}
      <StateDot tone={past && !resolved ? "unknown" : alertTone(alert)} class="mt-1.5" />
      <span class="min-w-0 flex-1 space-y-0.5">
        <span class="flex flex-wrap items-center gap-x-2 gap-y-0.5">
          <span class="font-medium">{alertTitle(alert.code)}</span>
          {#if unsentNote}
            <span
              class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
              data-testid="fleet-alert-not-sent"
            >
              {unsentNote}
            </span>
          {/if}
          {#if resolved}
            <span
              class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
              data-testid="fleet-alert-state"
            >
              {m.fc_alert_state_resolved()}
            </span>
          {/if}
          {#if resolution}
            <span
              class="rounded-full bg-muted px-2 py-0.5 text-xs text-foreground"
              data-testid="fleet-alert-resolution"
            >
              {resolution}
            </span>
          {/if}
        </span>
        {#if detail}
          <span class="block text-xs text-muted-foreground">{detail}</span>
        {/if}
        <span class="block text-xs text-muted-foreground" data-testid="fleet-alert-times">
          {#if resolved}
            {m.fc_alert_began({
              time: formatDateTime(new Date(alert.raised_at), i18n.locale, zone),
            })}{#if alert.resolved_at}{" · "}{m.fc_alert_ended({
                time: formatDateTime(new Date(alert.resolved_at), i18n.locale, zone),
              })}{/if}{#if durationS !== null}{" ("}{formatDuration(
                durationS,
                i18n.locale,
              )}{")"}{/if}{#if dropped !== null}{" · "}{formatAlertDroppedReports(
                dropped,
                i18n.locale,
              )}{/if}
          {:else}
            {m.fc_alert_began({
              time: formatDateTime(new Date(alert.raised_at), i18n.locale, zone),
            })}{" · "}{formatRelative(new Date(alert.raised_at), now, i18n.locale)}
          {/if}
        </span>
        {#if remedy}<span class="block text-xs text-muted-foreground">{remedy}</span>{/if}
      </span>
    {/snippet}
    <li data-testid="fleet-alert" data-alert-state={resolved ? "resolved" : alert.state}>
      {#if path}
        <a
          href={path}
          class="flex min-h-11 items-start gap-2.5 rounded-md px-2 py-2 hover:bg-muted"
        >
          {@render body()}
        </a>
      {:else}
        <div class="flex min-h-11 items-start gap-2.5 px-2 py-2">{@render body()}</div>
      {/if}
    </li>
  {/each}
</ul>
