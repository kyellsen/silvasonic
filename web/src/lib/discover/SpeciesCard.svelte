<script lang="ts">
// One species of the grid: its picture, its names, how often and when it was
// last heard in the range. The whole card leads to the species' page (a
// species is a place, web_interface_shell.md §4). A species without a
// picture, or one the station cannot serve, shows the sign of its group
// instead of a broken image (SpeciesPicture). The picture's author and
// licence stay one tap away, as everywhere a picture is shown large.
import Copyright from "@lucide/svelte/icons/copyright";
import type { Schemas } from "#lib/api/client.ts";
import SpeciesPicture from "#lib/components/SpeciesPicture.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { speciesDisplayName } from "#lib/species/name.ts";
import { pictureToShow } from "#lib/species/picture.svelte.ts";

let {
  species,
  href,
  isNew = false,
}: {
  species: Schemas["Species"];
  href: string;
  /** Whether the species' first-ever detection falls inside the chosen period. */
  isNew?: boolean;
} = $props();

/** The credit shows only while the picture does. */
let picture = $derived(pictureToShow(species.image_url));
let last = $derived(species.stats?.last_detected_at ?? null);
let name = $derived(speciesDisplayName(species));
</script>

<article
  class="relative flex h-full flex-col overflow-hidden rounded-xl bg-card text-card-foreground ring-1 ring-foreground/10 hover:ring-foreground/25 has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring"
  data-testid="species-card"
>
  <SpeciesPicture
    url={species.image_url}
    name={species.common_name}
    category={species.category}
    width={400}
    height={300}
    class="aspect-[4/3] w-full"
  />

  <div class="flex flex-1 flex-col gap-0.5 p-3">
    <div class="flex items-start justify-between gap-2">
      <h3 class="min-w-0 line-clamp-2 text-base leading-snug font-medium">
        <!-- The link covers the card; the picture credit sits above it. The
             card's ring shows when the link has the keyboard's focus. -->
        <a
          {href}
          class="rounded-sm outline-none after:absolute after:inset-0 after:content-['']"
          class:italic={name.scientificOnly}
        >
          {name.primary}
        </a>
      </h3>
      {#if isNew}
        <span
          class="mt-0.5 shrink-0 rounded-full bg-area-soft px-2 py-0.5 text-xs font-medium text-area-text"
          data-testid="species-new-badge"
        >
          {m.ov_species_new_badge()}
        </span>
      {/if}
    </div>
    {#if name.secondary}
      <p class="truncate text-sm text-muted-foreground italic">{name.secondary}</p>
    {/if}
    <p class="mt-auto pt-2 text-sm">
      {m.overview_detections()}:
      <span class="num font-medium">{formatNumber(species.stats?.detection_count ?? 0, i18n.locale)}</span>
    </p>
    {#if last}
      <p class="text-xs text-muted-foreground">
        {m.species_last()}: {formatDateTime(new Date(last), i18n.locale, range.zone)}
      </p>
    {/if}
  </div>

  {#if picture && species.image_attribution}
    <details class="pointer-events-none absolute inset-x-1 top-1 z-10 flex flex-col items-end">
      <summary
        class="group/credit pointer-events-auto flex size-11 cursor-pointer list-none items-center justify-center rounded-full outline-none [&::-webkit-details-marker]:hidden"
        aria-label={m.species_image_credit()}
        title={m.species_image_credit()}
      >
        <!-- Its own ring: the card's ring marks the link, this one the credit. -->
        <span
          class="flex size-7 items-center justify-center rounded-full bg-background/85 text-foreground shadow-sm group-focus-visible/credit:ring-2 group-focus-visible/credit:ring-ring"
        >
          <Copyright class="size-4" aria-hidden="true" />
        </span>
      </summary>
      <p class="pointer-events-auto mt-0.5 w-full min-w-0 rounded-md bg-background/95 p-2 text-xs [overflow-wrap:anywhere] text-foreground shadow-md">
        {m.species_image_by({ attribution: species.image_attribution })}
      </p>
    </details>
  {/if}
</article>
