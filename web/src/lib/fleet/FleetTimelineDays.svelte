<script lang="ts">
// Daily detection list on the Fleet Console station page (R5, R6, D6):
// days that carry per-category counts open via an accessible disclosure button
// (>= 44 px tall for coarse pointers, Enter/Space keyboard toggle, aria-expanded
// and aria-controls) to show each group's detections and distinct species/classes,
// keeping animals apart from sound classes. Days without categories stay plain rows.
import ChevronDown from "@lucide/svelte/icons/chevron-down";
import { SvelteSet } from "svelte/reactivity";
import { formatNumber } from "#lib/format/number.ts";
import { formatDay } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { groupDisplayName, groupIcon } from "#lib/species/groups.ts";
import { dayGroupsOf, type TimelineItem } from "./categories.ts";

let {
  items,
  zone,
}: {
  items: readonly TimelineItem[];
  zone: string;
} = $props();

const expanded = new SvelteSet<string>();

function toggle(start: string): void {
  if (expanded.has(start)) expanded.delete(start);
  else expanded.add(start);
}

function panelIdFor(start: string): string {
  return `fleet-day-groups-${start.replace(/[^a-zA-Z0-9_-]/g, "-")}`;
}
</script>

<ul class="mt-3 divide-y text-sm" data-testid="fleet-timeline-days">
  {#each items.toReversed() as day (day.start)}
    {@const groups = dayGroupsOf(day.categories)}
    {@const dateText = formatDay(new Date(day.start), i18n.locale, zone)}
    {@const isOpen = expanded.has(day.start)}
    {@const panelId = panelIdFor(day.start)}
    <li data-testid="fleet-timeline-day">
      {#if groups !== null}
        <button
          type="button"
          class="flex min-h-11 w-full flex-wrap items-center justify-between gap-x-4 gap-y-0.5 rounded-md py-2 text-left hover:bg-muted/50 focus-visible:outline-(length:--arbo-focus-width) focus-visible:outline-ring"
          aria-expanded={isOpen}
          aria-controls={panelId}
          data-testid="fleet-day-toggle"
          onclick={() => toggle(day.start)}
        >
          <span class="inline-flex min-w-0 items-center gap-1.5 text-muted-foreground">
            <ChevronDown
              class="size-4 shrink-0 transition-transform {isOpen ? 'rotate-180' : ''}"
              aria-hidden="true"
            />
            <span>{dateText}</span>
          </span>
          <span class="num text-foreground">
            {m.fleet_timeline_detections({
              count: formatNumber(day.detection_count, i18n.locale),
            })} · {m.fleet_timeline_species({
              count: formatNumber(day.species_count, i18n.locale),
            })}
          </span>
        </button>

        {#if isOpen}
          <div id={panelId} class="pb-3 pl-5" data-testid="fleet-day-groups">
            {#if groups.animals.length === 0 && groups.soundClasses.length === 0}
              <p class="py-1 text-xs text-muted-foreground">{m.fc_groups_day_empty()}</p>
            {:else}
              {#if groups.animals.length > 0}
                <ul class="divide-y text-xs" data-testid="fleet-day-animals">
                  {#each groups.animals as entry (entry.category)}
                    {@const Icon = groupIcon(entry.category)}
                    <li
                      class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-1.5"
                      data-group={entry.category}
                    >
                      <span class="flex min-w-0 flex-wrap items-center gap-1.5">
                        <Icon class="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                        <span class="break-words font-medium text-foreground">
                          {groupDisplayName(entry.category)}
                        </span>
                        {#if entry.unvalidated}
                          <span
                            class="rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
                            data-testid="group-unvalidated"
                          >
                            {m.discover_group_unvalidated()}
                          </span>
                        {/if}
                      </span>
                      <span class="num shrink-0 text-muted-foreground">
                        {m.fleet_timeline_detections({
                          count: formatNumber(entry.detectionCount, i18n.locale),
                        })} · {m.fleet_timeline_species({
                          count: formatNumber(entry.speciesCount, i18n.locale),
                        })}
                      </span>
                    </li>
                  {/each}
                </ul>
              {/if}

              {#if groups.soundClasses.length > 0}
                <div
                  class={groups.animals.length > 0 ? "mt-2 border-t border-dashed pt-2" : ""}
                  data-testid="fleet-day-sound-classes"
                >
                  <p class="text-xs font-medium text-muted-foreground">
                    {m.discover_group_sound_classes()}
                  </p>
                  <ul class="mt-1 divide-y text-xs">
                    {#each groups.soundClasses as entry (entry.category)}
                      {@const Icon = groupIcon(entry.category)}
                      <li
                        class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-1.5"
                        data-group={entry.category}
                      >
                        <span class="flex min-w-0 flex-wrap items-center gap-1.5">
                          <Icon
                            class="size-3.5 shrink-0 text-muted-foreground"
                            aria-hidden="true"
                          />
                          <span class="break-words font-medium text-foreground">
                            {groupDisplayName(entry.category)}
                          </span>
                          {#if entry.unvalidated}
                            <span
                              class="rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
                              data-testid="group-unvalidated"
                            >
                              {m.discover_group_unvalidated()}
                            </span>
                          {/if}
                        </span>
                        <span class="num shrink-0 text-muted-foreground">
                          {m.fleet_timeline_detections({
                            count: formatNumber(entry.detectionCount, i18n.locale),
                          })} · {m.fc_groups_classes({
                            count: formatNumber(entry.speciesCount, i18n.locale),
                          })}
                        </span>
                      </li>
                    {/each}
                  </ul>
                </div>
              {/if}
            {/if}
          </div>
        {/if}
      {:else}
        <div class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-0.5 py-2">
          <span class="text-muted-foreground">{dateText}</span>
          <span class="num">
            {m.fleet_timeline_detections({
              count: formatNumber(day.detection_count, i18n.locale),
            })} · {m.fleet_timeline_species({
              count: formatNumber(day.species_count, i18n.locale),
            })}
          </span>
        </div>
      {/if}
    </li>
  {/each}
</ul>
