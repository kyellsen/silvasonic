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
let tabs = $state<HTMLElement>();
let tabWidth = $state(0);
let canScrollLeft = $state(false);
let canScrollRight = $state(false);

function updateScrollCues(): void {
  if (!tabs) {
    canScrollLeft = false;
    canScrollRight = false;
    return;
  }
  canScrollLeft = tabs.scrollLeft > 1;
  canScrollRight = tabs.scrollLeft + tabs.clientWidth < tabs.scrollWidth - 1;
}

// On a phone the tabs are wider than the screen: scroll the row, and only
// the row, so the current tab is in view (Modules is the last one), leaving
// room for the edge fade when more tabs lie beyond it. Again once the web
// fonts are in: they widen the tabs.
function reveal(): void {
  const current = tabs?.querySelector<HTMLElement>('[aria-current="page"]');
  if (!tabs || !current) {
    updateScrollCues();
    return;
  }
  const tabsRect = tabs.getBoundingClientRect();
  const currentRect = current.getBoundingClientRect();
  const left = currentRect.left - tabsRect.left + tabs.scrollLeft;
  const right = left + currentRect.width;
  const margin = 32;
  const maxScroll = Math.max(0, tabs.scrollWidth - tabs.clientWidth);
  const leftPad = left > 1 ? margin : 0;
  const rightPad = right < tabs.scrollWidth - 1 ? margin : 0;
  if (left < tabs.scrollLeft + leftPad) {
    tabs.scrollLeft = Math.max(0, left - leftPad);
  } else if (right > tabs.scrollLeft + tabs.clientWidth - rightPad) {
    tabs.scrollLeft = Math.min(maxScroll, right - tabs.clientWidth + rightPad);
  }
  updateScrollCues();
}

$effect(() => {
  void page.url.pathname;
  void tabWidth;
  reveal();
  void document.fonts?.ready.then(reveal);
});
</script>

<PageHead title={m.nav_station()}>
  {#if identity}
    <p class="text-muted-foreground" data-testid="station-identity-line">
      {identity.name}{#if identity.hardware?.model}{" · "}{identity.hardware.model}{/if}
      {" · "}<span class="num">{identity.software.version}</span>
    </p>
  {/if}
</PageHead>

<div class="relative mb-5">
  {#if canScrollLeft}
    <span
      aria-hidden="true"
      data-scroll-cue="visible"
      class="pointer-events-none absolute top-0 bottom-px left-0 z-10 w-8 bg-gradient-to-r from-background to-transparent"
    ></span>
  {/if}
  {#if canScrollRight}
    <span
      aria-hidden="true"
      data-scroll-cue="visible"
      class="pointer-events-none absolute top-0 right-0 bottom-px z-10 w-8 bg-gradient-to-l from-background to-transparent"
    ></span>
  {/if}
  <nav
    bind:this={tabs}
    bind:clientWidth={tabWidth}
    onscroll={updateScrollCues}
    aria-label={m.nav_station()}
    class="flex gap-1 overflow-x-auto overflow-y-hidden shadow-[inset_0_-1px_0_var(--border)] [scrollbar-width:none]"
  >
    {#each STATION_TABS as tab (tab.path)}
      <a
        href={range.href(tab.path)}
        aria-current={page.url.pathname === tab.path ? "page" : undefined}
        class="flex min-h-11 shrink-0 items-center border-b-2 border-transparent px-3 text-base whitespace-nowrap text-muted-foreground hover:text-foreground aria-[current=page]:border-area aria-[current=page]:font-medium aria-[current=page]:text-foreground"
      >
        {tab.label()}
      </a>
    {/each}
  </nav>
</div>

{@render children()}
