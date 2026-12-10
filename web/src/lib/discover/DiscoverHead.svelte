<script lang="ts">
// The head of every tab of Discover (web_interface_shell.md §8): the title,
// the group switch built from the station's heard categories (`/stats/categories`,
// without a window) and the tabs of the group. Sound classes stand apart from
// animal species; unvalidated groups carry a mark; on a phone the switch turns
// into a menu whenever its entries do not fit on one row, never scrolling the
// page sideways. A tab keeps the range and the group and leaves the other tabs'
// choices behind.
import ChevronDown from "@lucide/svelte/icons/chevron-down";
import PageHead from "#lib/components/PageHead.svelte";
import * as DropdownMenu from "#lib/components/ui/dropdown-menu/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { DISCOVER_TABS } from "#lib/shell/nav.ts";
import { viewport } from "#lib/shell/viewport.svelte.ts";
import { groupIcon } from "#lib/species/category-icon.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";
import { discoverCategories } from "./categories.svelte.ts";
import { type Group, groupLabel, groupOf, groupSwitchEntries, tabSearch } from "./filters.ts";
import GroupsFallbackNotice from "./GroupsFallbackNotice.svelte";

let {
  hrefOf,
}: {
  /** The address of the same tab with another group. */
  hrefOf: (group: Group) => string;
} = $props();

let group = $derived(groupOf(page.url.searchParams));
let search = $derived(tabSearch(page.url.searchParams));
let groups = $derived(
  groupSwitchEntries(discoverCategories.items, group, { fallback: discoverCategories.failed }),
);
let allEntries = $derived([...groups.species, ...groups.soundClasses]);
let currentEntry = $derived(allEntries.find((entry) => entry.group === group) ?? allEntries[0]);
let CurrentIcon = $derived(groupIcon(group));

let containerEl = $state<HTMLDivElement | null>(null);
let probeEl = $state<HTMLDivElement | null>(null);
let overflows = $state(false);
let menuOpen = $state(false);

// On a phone, measure whether every entry fits on one row and switch to a menu
// as soon as they exceed the container width so the page never scrolls sideways.
$effect(() => {
  if (viewport.wide || !containerEl || !probeEl) {
    overflows = false;
    return;
  }
  // Re-run whenever the entries or interface language change.
  void allEntries;
  void i18n.locale;
  const measure = (): void => {
    if (!containerEl || !probeEl || containerEl.clientWidth === 0) return;
    overflows = probeEl.offsetWidth > containerEl.clientWidth;
  };
  measure();
  if (typeof ResizeObserver === "undefined") return;
  const observer = new ResizeObserver(measure);
  observer.observe(containerEl);
  observer.observe(probeEl);
  return () => observer.disconnect();
});

let asMenu = $derived(!viewport.wide && overflows);

function selectFromMenu(value: string): void {
  menuOpen = false;
  const chosen = allEntries.find((entry) => entry.group === value);
  if (chosen) void goto(hrefOf(chosen.group));
}
</script>

<PageHead title={m.nav_discover()} />

<div class="relative mb-3 w-full" bind:this={containerEl}>
  {#if !viewport.wide}
    <!-- Zero-height clipped wrapper so the off-flow probe never widens the page
         or clips focus outlines on the visible switch below. -->
    <div aria-hidden="true" class="pointer-events-none relative h-0 w-full overflow-hidden">
      <div
        bind:this={probeEl}
        class="invisible absolute top-0 left-0 flex w-max items-center gap-1"
      >
        {#each groups.species as entry (entry.group)}
          {@const Icon = groupIcon(entry.group)}
          <span class="inline-flex min-h-11 min-w-11 items-center gap-1.5 px-3 text-base whitespace-nowrap">
            <Icon class="size-4 shrink-0" />
            <span>{groupLabel(entry.group)}</span>
            {#if entry.unvalidated}
              <span class="rounded-full px-1.5 py-0.5 text-xs font-medium">
                {m.discover_group_unvalidated()}
              </span>
            {/if}
          </span>
        {/each}
        {#if groups.soundClasses.length > 0}
          <span class="mx-1.5 h-5 w-px shrink-0"></span>
          {#each groups.soundClasses as entry (entry.group)}
            {@const Icon = groupIcon(entry.group)}
            <span class="inline-flex min-h-11 min-w-11 items-center gap-1.5 px-3 text-base whitespace-nowrap">
              <Icon class="size-4 shrink-0" />
              <span>{groupLabel(entry.group)}</span>
              {#if entry.unvalidated}
                <span class="rounded-full px-1.5 py-0.5 text-xs font-medium">
                  {m.discover_group_unvalidated()}
                </span>
              {/if}
            </span>
          {/each}
        {/if}
      </div>
    </div>
  {/if}

  {#if asMenu}
    <nav aria-label={m.discover_group()} data-testid="discover-groups" data-mode="menu">
      <DropdownMenu.Root bind:open={menuOpen}>
        <DropdownMenu.Trigger
          class="flex min-h-11 w-full max-w-full items-center gap-2 rounded-lg border border-input bg-card px-3 text-base text-foreground hover:bg-muted"
          data-testid="discover-groups-trigger"
        >
          <span class="sr-only">{m.discover_group()}: </span>
          <CurrentIcon class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span class="min-w-0 flex-1 truncate text-left font-medium">{groupLabel(group)}</span>
          {#if currentEntry?.unvalidated}
            <span
              class="shrink-0 rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
              data-testid="group-unvalidated"
            >
              {m.discover_group_unvalidated()}
            </span>
          {/if}
          <ChevronDown class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        </DropdownMenu.Trigger>
        <DropdownMenu.Content align="start" data-testid="discover-groups-menu">
          <DropdownMenu.RadioGroup value={group} onValueChange={selectFromMenu}>
            <DropdownMenu.Group data-testid="discover-groups-species">
              {#each groups.species as entry (entry.group)}
                {@const Icon = groupIcon(entry.group)}
                <DropdownMenu.RadioItem
                  value={entry.group}
                  closeOnSelect={true}
                  data-group={entry.group}
                >
                  <Icon class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <span class="min-w-0 flex-1 truncate">{groupLabel(entry.group)}</span>
                  {#if entry.unvalidated}
                    <span
                      class="shrink-0 rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
                      data-testid="group-unvalidated"
                    >
                      {m.discover_group_unvalidated()}
                    </span>
                  {/if}
                </DropdownMenu.RadioItem>
              {/each}
            </DropdownMenu.Group>
            {#if groups.soundClasses.length > 0}
              <DropdownMenu.Separator data-testid="discover-groups-separator" />
              <DropdownMenu.Group data-testid="discover-groups-sound-classes">
                <DropdownMenu.GroupHeading class="px-3 py-1.5">
                  {m.discover_group_sound_classes()}
                </DropdownMenu.GroupHeading>
                {#each groups.soundClasses as entry (entry.group)}
                  {@const Icon = groupIcon(entry.group)}
                  <DropdownMenu.RadioItem
                    value={entry.group}
                    closeOnSelect={true}
                    data-group={entry.group}
                  >
                    <Icon class="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                    <span class="min-w-0 flex-1 truncate">{groupLabel(entry.group)}</span>
                    {#if entry.unvalidated}
                      <span
                        class="shrink-0 rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
                        data-testid="group-unvalidated"
                      >
                        {m.discover_group_unvalidated()}
                      </span>
                    {/if}
                  </DropdownMenu.RadioItem>
                {/each}
              </DropdownMenu.Group>
            {/if}
          </DropdownMenu.RadioGroup>
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    </nav>
  {:else}
    <nav
      aria-label={m.discover_group()}
      class="flex flex-wrap items-center gap-x-1 gap-y-1 shadow-[inset_0_-1px_0_var(--border)]"
      data-testid="discover-groups"
      data-mode="bar"
    >
      <div class="flex flex-wrap items-center gap-1" data-testid="discover-groups-species">
        {#each groups.species as entry (entry.group)}
          {@const Icon = groupIcon(entry.group)}
          <a
            href={hrefOf(entry.group)}
            aria-current={group === entry.group ? "true" : undefined}
            data-group={entry.group}
            class="flex min-h-11 min-w-11 items-center gap-1.5 border-b-2 border-transparent px-3 text-base whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=true]:border-area aria-[current=true]:font-medium aria-[current=true]:text-foreground"
          >
            <Icon class="size-4 shrink-0" aria-hidden="true" />
            <span>{groupLabel(entry.group)}</span>
            {#if entry.unvalidated}
              <span
                class="rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
                data-testid="group-unvalidated"
              >
                {m.discover_group_unvalidated()}
              </span>
            {/if}
          </a>
        {/each}
      </div>
      {#if groups.soundClasses.length > 0}
        <span
          role="separator"
          aria-orientation="vertical"
          class="mx-1.5 h-5 w-px shrink-0 bg-border"
          data-testid="discover-groups-separator"
        ></span>
        <div
          role="group"
          class="flex flex-wrap items-center gap-1"
          data-testid="discover-groups-sound-classes"
          aria-label={m.discover_group_sound_classes()}
        >
          {#each groups.soundClasses as entry (entry.group)}
            {@const Icon = groupIcon(entry.group)}
            <a
              href={hrefOf(entry.group)}
              aria-current={group === entry.group ? "true" : undefined}
              data-group={entry.group}
              class="flex min-h-11 min-w-11 items-center gap-1.5 border-b-2 border-transparent px-3 text-base whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=true]:border-area aria-[current=true]:font-medium aria-[current=true]:text-foreground"
            >
              <Icon class="size-4 shrink-0" aria-hidden="true" />
              <span>{groupLabel(entry.group)}</span>
              {#if entry.unvalidated}
                <span
                  class="rounded-full bg-warning-soft px-1.5 py-0.5 text-xs font-medium text-warning-text"
                  data-testid="group-unvalidated"
                >
                  {m.discover_group_unvalidated()}
                </span>
              {/if}
            </a>
          {/each}
        </div>
      {/if}
    </nav>
  {/if}
</div>

<GroupsFallbackNotice />

<nav
  aria-label={m.discover_views()}
  class="mb-4 flex w-fit max-w-full gap-1 overflow-x-auto rounded-lg bg-muted p-0.5 [scrollbar-width:none]"
  data-testid="discover-tabs"
>
  {#each DISCOVER_TABS as tab (tab.path)}
    <a
      href={`${tab.path}${search}`}
      aria-current={page.url.pathname === tab.path ? "page" : undefined}
      class="flex min-h-11 items-center rounded-md px-3.5 text-sm whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=page]:bg-card aria-[current=page]:font-medium aria-[current=page]:text-foreground aria-[current=page]:shadow-sm"
    >
      {tab.label()}
    </a>
  {/each}
</nav>
