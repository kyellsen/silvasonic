<script lang="ts">
// Groups heard over the days shown in a station's daily timeline (R5, D5, D6):
// detections summed per group (never species), animals first, sound classes
// and human voices visually and semantically apart from them, unvalidated
// marks matching the Station app, and plain notices when groups are unreported
// or reported only from a given date.
import { formatNumber } from "#lib/format/number.ts";
import { formatDay } from "#lib/format/time.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { groupDisplayName, groupIcon } from "#lib/species/groups.ts";
import { summarizeTimelineCategories, type TimelineItem } from "./categories.ts";

let {
  items,
  zone,
  muted = false,
}: {
  items: readonly TimelineItem[];
  zone: string;
  muted?: boolean;
} = $props();

let summary = $derived(summarizeTimelineCategories(items));
let badgeClass = $derived(
  muted
    ? "rounded-full bg-muted px-1.5 py-0.5 text-xs font-medium text-muted-foreground"
    : "rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text",
);
</script>

{#if summary.coverage.kind === "none"}
  <p class="mt-3 text-sm text-muted-foreground" data-testid="fleet-groups-unreported">
    {m.fc_groups_unreported()}
  </p>
{:else}
  <section
    class="mt-4 border-t pt-3"
    aria-labelledby="fleet-groups-heading"
    data-testid="fleet-groups-heard"
  >
    <h3 id="fleet-groups-heading" class="text-sm font-medium text-foreground">
      {m.fc_groups_title()}
    </h3>

    {#if summary.coverage.kind === "since"}
      <p class="mt-1 text-xs text-muted-foreground" data-testid="fleet-groups-since">
        {m.fc_groups_since({
          date: formatDay(new Date(summary.coverage.sinceStart), i18n.locale, zone),
        })}
      </p>
    {:else if summary.coverage.kind === "until"}
      <p class="mt-1 text-xs text-muted-foreground" data-testid="fleet-groups-until">
        {m.fc_groups_until({
          date: formatDay(new Date(summary.coverage.untilStart), i18n.locale, zone),
          counted: formatNumber(summary.coverage.countedDays, i18n.locale),
          total: formatNumber(summary.coverage.totalDays, i18n.locale),
        })}
      </p>
    {:else if summary.coverage.kind === "gaps"}
      <p class="mt-1 text-xs text-muted-foreground" data-testid="fleet-groups-gaps">
        {m.fc_groups_gaps({
          counted: formatNumber(summary.coverage.countedDays, i18n.locale),
          total: formatNumber(summary.coverage.totalDays, i18n.locale),
        })}
      </p>
    {/if}

    {#if summary.animals.length === 0 && summary.soundClasses.length === 0}
      <p class="mt-2 text-sm text-muted-foreground" data-testid="fleet-groups-empty">
        {m.fc_groups_none_heard()}
      </p>
    {:else}
      {#if summary.animals.length > 0}
        <ul class="mt-2 divide-y text-sm" data-testid="fleet-groups-animals">
          {#each summary.animals as entry (entry.category)}
            {@const Icon = groupIcon(entry.category)}
            <li
              class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-2"
              data-group={entry.category}
            >
              <span class="flex min-w-0 flex-wrap items-center gap-2">
                <Icon class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                <span class="break-words font-medium text-foreground">
                  {groupDisplayName(entry.category)}
                </span>
                {#if entry.unvalidated}
                  <span class={badgeClass} data-testid="group-unvalidated">
                    {m.discover_group_unvalidated()}
                  </span>
                {/if}
              </span>
              <span class="num shrink-0 text-muted-foreground">
                {m.fleet_timeline_detections({
                  count: formatNumber(entry.detectionCount, i18n.locale),
                })}
              </span>
            </li>
          {/each}
        </ul>
      {/if}

      {#if summary.soundClasses.length > 0}
        <div
          class={summary.animals.length > 0 ? "mt-3 border-t border-dashed pt-2.5" : "mt-2"}
          data-testid="fleet-groups-sound-classes"
        >
          <h4 class="text-xs font-medium tracking-wide text-muted-foreground uppercase">
            {m.discover_group_sound_classes()}
          </h4>
          <ul class="mt-1 divide-y text-sm">
            {#each summary.soundClasses as entry (entry.category)}
              {@const Icon = groupIcon(entry.category)}
              <li
                class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 py-2"
                data-group={entry.category}
              >
                <span class="flex min-w-0 flex-wrap items-center gap-2">
                  <Icon class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <span class="break-words font-medium text-foreground">
                    {groupDisplayName(entry.category)}
                  </span>
                  {#if entry.unvalidated}
                    <span class={badgeClass} data-testid="group-unvalidated">
                      {m.discover_group_unvalidated()}
                    </span>
                  {/if}
                </span>
                <span class="num shrink-0 text-muted-foreground">
                  {m.fleet_timeline_detections({
                    count: formatNumber(entry.detectionCount, i18n.locale),
                  })}
                </span>
              </li>
            {/each}
          </ul>
        </div>
      {/if}
    {/if}
  </section>
{/if}
