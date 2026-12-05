<script lang="ts">
// The animal species heard most in the range, as a bar list; sound classes
// are left out where the page is read (routes/+page.svelte). The names come from the
// API in the interface language (AGENTS.md §2). A species is a place: a row
// links to its page.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { speciesPath } from "#lib/shell/nav.ts";

let { species }: { species: QueryState<Schemas["SpeciesPage"]> } = $props();

/** How many species the list shows; the page holds all of the range's. */
const SHOWN = 6;

function count(entry: Schemas["Species"]): number {
  return entry.stats?.detection_count ?? 0;
}
</script>

<Panel title={m.overview_top_species()} follows="range">
  <QueryView state={species} lines={5}>
    {#snippet children(page)}
      {@const top = page.items.slice(0, SHOWN)}
      {@const most = Math.max(1, ...top.map(count))}
      {#if top.length === 0}
        <p class="text-sm text-muted-foreground">{m.overview_top_species_none()}</p>
      {:else}
        <ol class="space-y-3" data-testid="top-species">
          {#each top as entry (entry.id)}
            <li>
              <div class="flex items-baseline justify-between gap-3">
                <a
                  href={range.href(speciesPath(entry.id))}
                  class="min-w-0 truncate rounded-sm text-base hover:underline"
                >
                  {entry.common_name}
                  {#if entry.scientific_name !== entry.common_name}
                    <span class="text-sm text-muted-foreground italic">{entry.scientific_name}</span>
                  {/if}
                </a>
                <span class="num shrink-0 text-sm font-medium">
                  {formatNumber(count(entry), i18n.locale)}
                </span>
              </div>
              <div class="mt-1 h-1.5 overflow-hidden rounded-full bg-muted" aria-hidden="true">
                <div
                  class="h-full rounded-full bg-chart-1"
                  style:width="{(count(entry) / most) * 100}%"
                ></div>
              </div>
            </li>
          {/each}
        </ol>
      {/if}
    {/snippet}
  </QueryView>
</Panel>
