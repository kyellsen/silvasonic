<script lang="ts">
// The animal species heard most in the range, as a bar list; sound classes
// are left out where the page is read (routes/+page.svelte). The names come from the
// API in the interface language (AGENTS.md §2). A species is a place: the
// whole row, its picture included, links to its page, where the picture's
// author and licence are named.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import SpeciesPicture from "#lib/components/SpeciesPicture.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { speciesPath } from "#lib/shell/nav.ts";
import { speciesDisplayName } from "#lib/species/name.ts";

let {
  species,
  analyzer = null,
}: {
  species: QueryState<Schemas["SpeciesPage"]>;
  analyzer?: Schemas["Analyzer"] | null;
} = $props();

function count(entry: Schemas["Species"]): number {
  return entry.stats?.detection_count ?? 0;
}

function speciesHref(id: string): string {
  const base = range.href(speciesPath(id));
  if (!analyzer) return base;
  return `${base}${base.includes("?") ? "&" : "?"}analyzer=${encodeURIComponent(analyzer)}`;
}
</script>

<Panel title={m.overview_top_species()} follows="range">
  <QueryView state={species} lines={5}>
    {#snippet children(page)}
      {@const most = Math.max(1, ...page.items.map(count))}
      {#if page.items.length === 0}
        <p class="text-sm text-muted-foreground">{m.overview_top_species_none()}</p>
      {:else}
        <ol class="space-y-3" data-testid="top-species">
          {#each page.items as entry (entry.id)}
            {@const name = speciesDisplayName(entry)}
            <li class="group relative flex items-center gap-3">
              <SpeciesPicture
                url={entry.image_url}
                name={entry.common_name}
                category={entry.category}
                width={56}
                height={56}
                class="size-14 rounded-lg"
                sign="size-6"
              />
              <div class="min-w-0 flex-1">
                <div class="flex items-baseline justify-between gap-3">
                  <!-- The link covers the row, picture and bar included. -->
                  <a
                    href={speciesHref(entry.id)}
                    class="min-w-0 truncate rounded-sm text-base outline-none group-hover:underline after:absolute after:inset-0 after:rounded-lg after:content-[''] focus-visible:after:ring-2 focus-visible:after:ring-ring"
                  >
                    <span class:italic={name.scientificOnly}>{name.primary}</span>
                    {#if name.secondary}
                      <span class="text-sm text-muted-foreground italic">{name.secondary}</span>
                    {/if}
                  </a>
                  <span class="num shrink-0 text-sm font-medium">
                    {formatNumber(count(entry), i18n.locale)}
                  </span>
                </div>
                <div class="mt-1.5 h-1.5 overflow-hidden rounded-full bg-muted" aria-hidden="true">
                  <div
                    class="h-full rounded-full bg-chart-1"
                    style:width="{(count(entry) / most) * 100}%"
                  ></div>
                </div>
              </div>
            </li>
          {/each}
        </ol>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
