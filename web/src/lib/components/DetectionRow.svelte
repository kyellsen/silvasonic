<script lang="ts">
// A detection as a row of a list: what was heard, when, at which microphone,
// and how sure the analyzer is. A row is a thing: it opens in the inspector
// (web_interface_shell.md §4) by click, Enter or Space.
import type { Schemas } from "#lib/api/client.ts";
import { formatConfidence } from "#lib/format/number.ts";
import { formatDateTime, formatTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";

let {
  detection,
  scientific = false,
}: {
  detection: Schemas["Detection"];
  /**
   * Shows the scientific name beside the common one where there is room. A
   * sound class that is no species (an engine, speech) has one name for both.
   */
  scientific?: boolean;
} = $props();

/** Within a day the time is enough; a longer range needs the date. */
let withDate = $derived(range.window.to.getTime() - range.window.from.getTime() > 24 * 3_600_000);
let started = $derived(new Date(detection.started_at));
let when = $derived(
  withDate
    ? formatDateTime(started, i18n.locale, range.zone)
    : formatTime(started, i18n.locale, range.zone),
);
let microphone = $derived(station.microphoneName(detection.microphone_id));
let selected = $derived(selection.key === `detection:${detection.id}`);
</script>

<button
  type="button"
  class="flex min-h-14 w-full items-center gap-3 rounded-lg px-2 py-2 text-left hover:bg-muted aria-pressed:bg-primary-soft"
  aria-pressed={selected}
  data-detection={detection.id}
  onclick={() => selection.select({ kind: "detection", detection })}
>
  <span class="min-w-0 flex-1">
    <span class="block truncate text-base font-medium">
      {detection.common_name}{#if scientific && detection.scientific_name !== detection.common_name}
        <span class="ml-1.5 text-sm font-normal text-muted-foreground italic max-sm:hidden">
          {detection.scientific_name}
        </span>
      {/if}
    </span>
    <span class="num block truncate text-sm text-muted-foreground">
      {when}{#if microphone}{" · "}{microphone}{/if}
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
