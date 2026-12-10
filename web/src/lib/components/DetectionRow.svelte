<script lang="ts">
// A detection as a row of a list: the species' picture, what was heard, when,
// at which microphone, and how sure the analyzer is. A row is a thing: it
// opens in the inspector (web_interface_shell.md §4) by click, Enter or Space.
// The picture comes from the station's route of the species (a detection
// names no picture); its author and licence are on the species' page, two
// steps away: the row opens the inspector, its *Species* button the page.
import { untrack } from "svelte";
import type { Schemas } from "#lib/api/client.ts";
import SpeciesPicture from "#lib/components/SpeciesPicture.svelte";
import { formatConfidence } from "#lib/format/number.ts";
import { formatDateTime, formatTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import ReviewBadge from "#lib/review/ReviewBadge.svelte";
import { cachedSpeciesName, resolveSpeciesName } from "#lib/review/updates.svelte.ts";
import { selection } from "#lib/shell/selection.svelte.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { needsCategoryForItalic, speciesDisplayName } from "#lib/species/name.ts";
import { speciesPictureUrl } from "#lib/species/picture.svelte.ts";

let {
  detection,
  scientific = false,
  picture = true,
  soundClass = undefined,
}: {
  detection: Schemas["Detection"];
  /**
   * Shows the scientific name beside the common one where there is room. A
   * sound class that is no species (an engine, speech, fire) has no Latin name.
   */
  scientific?: boolean;
  /** Shows the species' picture; off where every row is of one species. */
  picture?: boolean;
  /** Known classification when the caller's list already filters to sound classes (`true`) or animal species (`false`). */
  soundClass?: boolean;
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
let name = $derived(
  speciesDisplayName({
    ...detection,
    category: cachedSpeciesName(detection.species_id, i18n.locale)?.category,
    soundClass,
  }),
);

// When the caller has not established whether this row is a sound class or an
// animal species and the row could italicize it (a one-name label or a
// secondary scientific name), look up the species' category once.
$effect(() => {
  if (soundClass !== undefined) return;
  if (!scientific && !needsCategoryForItalic(detection)) return;
  const id = detection.species_id;
  const locale = i18n.locale;
  const controller = new AbortController();
  untrack(() => {
    if (cachedSpeciesName(id, locale)?.category !== undefined) return;
    void resolveSpeciesName(id, locale, controller.signal);
  });
  return () => controller.abort();
});
</script>

<button
  type="button"
  class="flex min-h-14 w-full items-center gap-3 rounded-lg px-2 py-2 text-left hover:bg-muted aria-pressed:bg-primary-soft"
  aria-pressed={selected}
  data-detection={detection.id}
  onclick={() => selection.select({ kind: "detection", detection })}
>
  {#if picture}
    <SpeciesPicture
      url={speciesPictureUrl(detection.species_id)}
      source="guessed"
      name={detection.common_name}
      width={44}
      height={44}
      class="size-11 rounded-md"
      sign="size-5"
    />
  {/if}
  <span class="min-w-0 flex-1">
    <span class="block truncate text-base font-medium">
      <span class:italic={name.scientificOnly}>{name.primary}</span>{#if scientific && name.secondary}
        <span class="ml-1.5 text-sm font-normal text-muted-foreground italic max-sm:hidden">
          {name.secondary}
        </span>
      {/if}
    </span>
    <span class="num flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-sm text-muted-foreground">
      <span class="truncate">{when}{#if microphone}{" · "}{microphone}{/if}</span>
      <ReviewBadge review={detection.review} />
    </span>
  </span>
  <!-- On a phone the name needs the room beside the picture; the number says it. -->
  <span class="flex w-24 shrink-0 items-center gap-2 max-sm:hidden" aria-hidden="true">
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
