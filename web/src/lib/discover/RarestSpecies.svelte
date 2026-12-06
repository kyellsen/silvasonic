<script lang="ts">
// The species heard least in the range, fewest first (`GET /species` with
// `sort=detection_count`): the rare guests beside the most heard. A row
// links to the species' page.
import type { Schemas } from "#lib/api/client.ts";
import type { QueryState } from "#lib/api/query.svelte.ts";
import Panel from "#lib/components/Panel.svelte";
import QueryView from "#lib/components/QueryView.svelte";
import { formatNumber } from "#lib/format/number.ts";
import { formatDateTime } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { speciesPath } from "#lib/shell/nav.ts";

let { species }: { species: QueryState<Schemas["SpeciesPage"]> } = $props();
</script>

<Panel title={m.discover_rarest()} follows="range">
  <QueryView state={species} lines={5}>
    {#snippet children(page)}
      {#if page.items.length === 0}
        <p class="text-sm text-muted-foreground">{m.overview_top_species_none()}</p>
      {:else}
        <ol class="-mx-2 divide-y" data-testid="rarest-species">
          {#each page.items as entry (entry.id)}
            <li>
              <a
                href={range.href(speciesPath(entry.id))}
                class="flex min-h-11 items-baseline gap-3 rounded-md px-2 py-1.5 hover:bg-muted"
              >
                <span class="min-w-0 flex-1">
                  <span class="block truncate text-base">{entry.common_name}</span>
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
