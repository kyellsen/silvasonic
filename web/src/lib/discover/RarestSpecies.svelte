<script lang="ts">
// The species heard least in the range, fewest first (`GET /species` with
// `sort=detection_count`): the rare guests beside the most heard. Only those
// the most heard do not list already, so that a range with few species (a new
// station, the bats) does not show the same species twice in reverse. A row,
// its picture included, links to the species' page, which names the
// picture's author and licence.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SpeciesPicture from "#lib/components/SpeciesPicture.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { speciesPath } from "#lib/shell/nav.ts";
import { speciesDisplayName } from "#lib/species/name.ts";
import { beyondTop } from "./stats.ts";

let {
  species,
  top,
  analyzer = null,
}: {
  species: QueryState<Schemas["SpeciesPage"]>;
  /** The most heard species, read beside this list. */
  top: QueryState<Schemas["SpeciesPage"]>;
  analyzer?: Schemas["Analyzer"] | null;
} = $props();

function speciesHref(id: string): string {
  const base = range.href(speciesPath(id));
  if (!analyzer) return base;
  return `${base}${base.includes("?") ? "&" : "?"}analyzer=${encodeURIComponent(analyzer)}`;
}

// Waits for the most heard as well: shown before them, the list would shrink
// a moment later.
let shown = $derived(species.kind === "ok" && top.kind === "loading" ? top : species);
let topItems = $derived(top.kind === "ok" ? top.data.items : []);
</script>

<Panel title={m.discover_rarest()} follows="range">
  <QueryView state={shown} lines={5}>
    {#snippet children(page)}
      {@const rare = beyondTop(page.items, topItems)}
      {#if page.items.length === 0}
        <p class="text-sm text-muted-foreground">{m.overview_top_species_none()}</p>
      {:else if rare.length === 0}
        <p class="text-sm text-muted-foreground" data-testid="rarest-species-none">{m.discover_rarest_all_top()}</p>
      {:else}
        <ol class="-mx-2 divide-y" data-testid="rarest-species">
          {#each rare as entry (entry.id)}
            {@const name = speciesDisplayName(entry)}
            <li>
              <a
                href={speciesHref(entry.id)}
                class="flex min-h-11 items-center gap-3 rounded-md px-2 py-1.5 hover:bg-muted"
              >
                <SpeciesPicture
                  url={entry.image_url}
                  name={entry.common_name}
                  category={entry.category}
                  width={44}
                  height={44}
                  class="size-11 rounded-md"
                  sign="size-5"
                />
                <span class="min-w-0 flex-1">
                  <span class="block truncate text-base" class:italic={name.scientificOnly}>
                    {name.primary}
                  </span>
                  {#if entry.stats?.last_detected_at}
                    <span class="block text-xs text-muted-foreground">
                      {m.species_last()}: {formatDateTime(
                        new Date(entry.stats.last_detected_at),
                        i18n.locale,
                        range.zone,
                      )}
                    </span>
                  {/if}
                </span>
                <span class="num shrink-0 text-sm font-medium">
                  {formatNumber(entry.stats?.detection_count ?? 0, i18n.locale)}
                </span>
              </a>
            </li>
          {/each}
        </ol>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
