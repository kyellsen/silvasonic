<script lang="ts">
// The tab bar of the phone shell (web_interface_shell.md §7): the menu's
// counterpart. Today, Discover, Live (when `live_audio` is offered), Station, More.
import { auth } from "#lib/auth/session.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { page } from "$app/state";
import { holds, MORE_ENTRIES, TABS, visible } from "./nav.ts";
import { station } from "./station.svelte.ts";

let tabs = $derived(visible(TABS, (capability) => station.has(capability), auth.role));

/** *More* is active on its own page and on every page it lists. */
function active(path: string, pathname: string): boolean {
  if (path !== "/more") return tabs.some((tab) => tab.path === path && holds(tab, pathname));
  return pathname === "/more" || MORE_ENTRIES.some((entry) => holds(entry, pathname));
}
</script>

<nav
  aria-label={m.shell_menu()}
  class="z-20 flex h-[calc(var(--shell-tabs)+env(safe-area-inset-bottom))] shrink-0 items-stretch border-t bg-card pb-[env(safe-area-inset-bottom)]"
  data-testid="tab-bar"
>
  {#each tabs as tab (tab.id)}
    {@const current = active(tab.path, page.url.pathname)}
    <a
      href={range.href(tab.path)}
      aria-current={current ? "page" : undefined}
      class="flex min-w-0 flex-1 flex-col items-center justify-center gap-0.5 text-[0.6875rem] text-muted-foreground aria-[current=page]:font-medium aria-[current=page]:text-area-text"
    >
      <span
        class="flex h-7 w-12 items-center justify-center rounded-full {current
          ? 'bg-area-soft'
          : ''}"
      >
        <tab.icon class="size-5" aria-hidden="true" />
      </span>
      <span class="max-w-full truncate px-1">{tab.label()}</span>
    </a>
  {/each}
</nav>
