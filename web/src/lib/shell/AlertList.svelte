<script lang="ts">
// Active alerts as a list, for the bell and for Station › Diagnostics: the
// app's words for each code (labels.ts, alerts.ts), what it concerns, since
// when, and a link to the page of its cause where there is one.
import type { Schemas } from "#lib/api/client.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { alertTitle } from "#lib/labels.ts";
import { range } from "#lib/range/range.svelte.ts";
import { alertDetail, alertPath, alertRemedy } from "./alerts.ts";
import { station } from "./station.svelte.ts";

let {
  alerts,
  onfollow,
}: {
  alerts: Schemas["Alert"][];
  /** Called when a link to a cause is followed, so that a popover can close. */
  onfollow?: () => void;
} = $props();
</script>

<ul class="-mx-2 text-sm" data-testid="alerts">
  {#each alerts as alert (alert.id)}
    {@const path = alertPath(alert.code)}
    {@const detail = alertDetail(alert, (id) => station.microphoneName(id), i18n.locale, range.now)}
    {@const remedy = alertRemedy(alert.code)}
    {#snippet body()}
      <StateDot tone={alert.severity === "critical" ? "danger" : "warning"} class="mt-1.5" />
      <span class="min-w-0">
        <span class="block font-medium">{alertTitle(alert.code)}</span>
        <span class="block text-xs text-muted-foreground">
          {#if detail}{detail}{" · "}{/if}{formatRelative(
            new Date(alert.raised_at),
            range.now,
            i18n.locale,
          )}
        </span>
        {#if remedy}<span class="block text-xs text-muted-foreground">{remedy}</span>{/if}
      </span>
    {/snippet}
    <li>
      {#if path}
        <a
          href={range.href(path)}
          class="flex min-h-11 items-start gap-2.5 rounded-md px-2 py-1.5 hover:bg-muted"
          onclick={() => onfollow?.()}
        >
          {@render body()}
        </a>
      {:else}
        <div class="flex min-h-11 items-start gap-2.5 px-2 py-1.5">{@render body()}</div>
      {/if}
    </li>
  {/each}
</ul>
