<script lang="ts">
// The newest detections of the range. A row is a thing: it opens in the
// inspector (web_interface_shell.md §4) by click, Enter or Space.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatConfidence } from "#lib/format/number.ts";
import { formatDateTime, formatTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";

let { detections }: { detections: QueryState<Schemas["DetectionPage"]> } = $props();

/** Within a day the time is enough; a longer range needs the date. */
let withDate = $derived(range.window.to.getTime() - range.window.from.getTime() > 24 * 3_600_000);

function when(detection: Schemas["Detection"]): string {
  const started = new Date(detection.started_at);
  return withDate
    ? formatDateTime(started, i18n.locale, range.zone)
    : formatTime(started, i18n.locale, range.zone);
}
</script>

<Panel title={m.overview_latest()} follows="range">
  <QueryView state={detections} lines={5}>
    {#snippet children(page)}
      {#if page.items.length === 0}
        <p class="text-sm text-muted-foreground">{m.overview_latest_none()}</p>
      {:else}
        <ul class="-mx-2 divide-y" data-testid="latest-detections">
          {#each page.items as detection (detection.id)}
            {@const selected = selection.key === `detection:${detection.id}`}
            <li>
              <button
                type="button"
                class="flex min-h-14 w-full items-center gap-3 rounded-lg px-2 py-2 text-left hover:bg-muted aria-pressed:bg-primary-soft"
                aria-pressed={selected}
                onclick={() => selection.select({ kind: "detection", detection })}
              >
                <span class="min-w-0 flex-1">
                  <span class="block truncate text-base font-medium">{detection.common_name}</span>
                  <span class="num block truncate text-sm text-muted-foreground">
                    {when(detection)}{#if station.microphoneName(detection.microphone_id)}
                      {" · "}{station.microphoneName(detection.microphone_id)}{/if}
                  </span>
                </span>
                <span class="flex w-24 shrink-0 items-center gap-2" aria-hidden="true">
                  <span class="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
                    <span
                      class="block h-full rounded-full bg-primary"
                      style:width="{detection.confidence * 100}%"
                    ></span>
                  </span>
                </span>
                <span class="num w-11 shrink-0 text-right text-sm">
                  <span class="sr-only">{m.detection_confidence()}: </span>{formatConfidence(
                    detection.confidence,
                    i18n.locale,
                  )}
                </span>
              </button>
            </li>
          {/each}
        </ul>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
