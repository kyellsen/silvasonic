<script lang="ts">
// Station (web_interface_shell.md §8): its sub-pages as tabs under the title.
// Every one of them shows the present state.
import type { Snippet } from "svelte";
import PageHead from "#lib/components/PageHead.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { STATION_TABS } from "#lib/shell/nav.ts";
import { station } from "#lib/shell/station.svelte.ts";
import { page } from "$app/state";

let { children }: { children: Snippet } = $props();

let identity = $derived(station.identity.data);
</script>

<PageHead title={m.nav_station()}>
  {#if identity}
    <p class="text-muted-foreground" data-testid="station-identity-line">
      {identity.name}{#if identity.hardware?.model}{" · "}{identity.hardware.model}{/if}
      {" · "}<span class="num">{identity.software.version}</span>
    </p>
  {/if}
</PageHead>

<nav aria-label={m.nav_station()} class="mb-5 flex gap-1 overflow-x-auto overflow-y-hidden shadow-[inset_0_-1px_0_var(--border)] [scrollbar-width:none]">
  {#each STATION_TABS as tab (tab.path)}
    <a
      href={range.href(tab.path)}
      aria-current={page.url.pathname === tab.path ? "page" : undefined}
      class="flex min-h-11 items-center border-b-2 border-transparent px-3 text-base whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=page]:border-area aria-[current=page]:font-medium aria-[current=page]:text-foreground"
    >
      {tab.label()}
    </a>
  {/each}
</nav>

{@render children()}
