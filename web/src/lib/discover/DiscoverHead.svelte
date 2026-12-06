<script lang="ts">
// The head of every tab of Discover (web_interface_shell.md §8): the title,
// the group switch (All · Birds · Bats) and the tabs of the group. A tab
// keeps the range and the group and leaves the other tabs' choices behind.
import PageHead from "#lib/components/PageHead.svelte";
import { m } from "#lib/paraglide/messages.js";
import { DISCOVER_TABS } from "#lib/shell/nav.ts";
import { page } from "$app/state";
import { GROUPS, type Group, groupOf, tabSearch } from "./filters.ts";

let {
  hrefOf,
}: {
  /** The address of the same tab with another group. */
  hrefOf: (group: Group) => string;
} = $props();

const GROUP_LABELS: Record<Group, () => string> = {
  all: () => m.discover_group_all(),
  birds: () => m.discover_group_birds(),
  bats: () => m.discover_group_bats(),
};

let group = $derived(groupOf(page.url.searchParams));
let search = $derived(tabSearch(page.url.searchParams));
</script>

<PageHead title={m.nav_discover()} />

<nav
  aria-label={m.discover_group()}
  class="mb-3 flex gap-1 overflow-x-auto overflow-y-hidden shadow-[inset_0_-1px_0_var(--border)] [scrollbar-width:none]"
  data-testid="discover-groups"
>
  {#each GROUPS as each (each)}
    <a
      href={hrefOf(each)}
      aria-current={group === each ? "true" : undefined}
      class="flex min-h-11 items-center border-b-2 border-transparent px-3 text-base whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=true]:border-area aria-[current=true]:font-medium aria-[current=true]:text-foreground"
    >
      {GROUP_LABELS[each]()}
    </a>
  {/each}
</nav>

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
