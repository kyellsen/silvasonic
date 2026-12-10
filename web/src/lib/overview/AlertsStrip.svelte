<script lang="ts">
// Inline strip of open alerts above the Overview's operational tiles: at most
// three, most severe first then newest, with a link to all of them on
// Station › Diagnostics. Hidden completely when no alert is open.
import type { Schemas } from "#lib/api/client.ts";
import type { Stale } from "#lib/api/query.svelte.ts";
import StaleLine from "#lib/components/StaleLine.svelte";
import StateDot from "#lib/components/StateDot.svelte";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { alertTitle } from "#lib/labels.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { alertDetail } from "#lib/shell/alerts.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { stationAlertHref } from "#lib/shell/station-alerts.ts";
import { highestAlertSeverity, topOpenAlerts } from "./alerts.ts";

let { alerts, stale = null }: { alerts: readonly Schemas["Alert"][]; stale?: Stale | null } =
  $props();

const STRIP_SURFACE: Record<"critical" | "warning" | "info", string> = {
  critical: "bg-danger-soft/50 ring-destructive/50",
  warning: "bg-warning-soft/50 ring-warning/60",
  info: "bg-card ring-foreground/10",
};

let shown = $derived(topOpenAlerts(alerts));
let stripSeverity = $derived(highestAlertSeverity(alerts) ?? "info");

function dotTone(severity: Schemas["Alert"]["severity"]): "danger" | "warning" | "neutral" {
  if (severity === "critical") return "danger";
  if (severity === "warning") return "warning";
  return "neutral";
}

function severityLabel(severity: Schemas["Alert"]["severity"]): string {
  if (severity === "critical") return m.overview_alert_severity_critical();
  if (severity === "warning") return m.overview_alert_severity_warning();
  return m.overview_alert_severity_info();
}
</script>

{#if shown.length > 0}
  <section
    aria-labelledby="overview-alerts-title"
    data-testid="overview-alerts"
    data-severity={stripSeverity}
    class="rounded-xl px-3 py-2.5 ring-1 sm:p-4 {STRIP_SURFACE[stripSeverity]}"
  >
    <div class="mb-1 flex items-center justify-between gap-2 sm:mb-2">
      <h2
        id="overview-alerts-title"
        class="flex min-w-0 items-center gap-2 text-sm font-semibold sm:text-base"
      >
        <StateDot tone={dotTone(stripSeverity)} />
        <span class="truncate">{m.alerts_title()}</span>
      </h2>
      <a
        href={range.href("/station/diagnostics")}
        class="shrink-0 rounded-md px-1.5 py-0.5 text-xs font-medium underline-offset-4 hover:underline sm:text-sm"
        data-testid="overview-alerts-all"
      >
        {m.overview_alerts_all({ count: String(alerts.length) })}
      </a>
    </div>
    {#if stale}
      <StaleLine {stale} />
    {/if}
    <ul class="-mx-1.5 divide-y divide-foreground/10 text-sm" data-testid="overview-alerts-list">
      {#each shown as alert (alert.id)}
        {@const path = stationAlertHref(alert)}
        {@const detail = alertDetail(
          alert,
          (id) => station.microphoneName(id),
          i18n.locale,
          range.now,
        )}
        {@const relative = formatRelative(new Date(alert.raised_at), range.now, i18n.locale)}
        {#snippet row()}
          <StateDot tone={dotTone(alert.severity)} class="mt-1.5" />
          <span class="min-w-0 flex-1">
            <span class="block truncate text-sm leading-snug font-medium">
              <span class="sr-only">{severityLabel(alert.severity)}: </span>{alertTitle(alert.code)}
            </span>
            <span class="block truncate text-xs leading-snug text-muted-foreground">
              {#if detail}{detail}{" · "}{/if}{relative}
            </span>
          </span>
        {/snippet}
        <li>
          {#if path}
            <a
              href={path}
              class="flex items-start gap-2 rounded-md px-1.5 py-1 hover:bg-card/70 sm:py-1.5"
            >
              {@render row()}
            </a>
          {:else}
            <div class="flex items-start gap-2 px-1.5 py-1 sm:py-1.5">{@render row()}</div>
          {/if}
        </li>
      {/each}
    </ul>
  </section>
{/if}
