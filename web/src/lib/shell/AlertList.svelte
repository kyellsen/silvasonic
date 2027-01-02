<script lang="ts" generics="A extends Schemas['Alert']">
// Active alerts as a list, for the bell and for Station › Diagnostics: the
// app's words for each code (labels.ts, alerts.ts), what it concerns, since
// when, and a link to the page of its cause where there is one. It reads no
// station state: the present, the names of microphones and the links come in
// as props, so that a list of one station's alerts and one of a fleet's look
// alike.
import type { Schemas } from "#lib/api/client.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { formatRelative } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { alertTitle } from "#lib/labels.ts";
import { alertDetail, alertRemedy } from "./alerts.ts";

let {
  alerts,
  now,
  microphoneName,
  href,
  place,
  onfollow,
}: {
  alerts: A[];
  /** The present, against which "since when" is told. */
  now: Date;
  /** A microphone's name for an alert about it, or null while unknown. */
  microphoneName: (id: string) => string | null;
  /** The page of an alert's cause, or null where none shows it. */
  href?: (alert: A) => string | null;
  /** Where an alert comes from, before its detail: a fleet's station. */
  place?: (alert: A) => string | null;
  /** Called when a link to a cause is followed, so that a popover can close. */
  onfollow?: () => void;
} = $props();
</script>

<ul class="-mx-2 text-sm" data-testid="alerts">
  {#each alerts as alert (alert.id)}
    {@const path = href?.(alert) ?? null}
    {@const detail = [place?.(alert), alertDetail(alert, microphoneName, i18n.locale, now)]
      .filter(Boolean)
      .join(" · ")}
    {@const remedy = alertRemedy(alert.code, alert.params)}
    {#snippet body()}
      <StateDot tone={alert.severity === "critical" ? "danger" : "warning"} class="mt-1.5" />
      <span class="min-w-0">
        <span class="block font-medium">{alertTitle(alert.code)}</span>
        <span class="block text-xs text-muted-foreground">
          {#if detail}{detail}{" · "}{/if}{formatRelative(
            new Date(alert.raised_at),
            now,
            i18n.locale,
          )}
        </span>
        {#if remedy}<span class="block text-xs text-muted-foreground">{remedy}</span>{/if}
      </span>
    {/snippet}
    <li>
      {#if path}
        <a
          href={path}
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
