<script lang="ts">
// The menu of the wide shell (web_interface_shell.md §3, §8): navigation and
// nothing else. Open, it shows groups with icon and label; closed, a rail
// with the icon above a small label. The area colour marks the active entry.

import { auth } from "#lib/auth/session.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { page } from "$app/state";
import { holds, NAV_GROUPS, visible } from "./nav.ts";
import { panels } from "./panels.svelte.ts";
import { station } from "./station.svelte.ts";

let open = $derived(panels.menuOpen);
let version = $derived(station.info.data?.software_version ?? null);
</script>

<nav
  id="menu"
  aria-label={m.shell_menu()}
  class="flex shrink-0 flex-col overflow-y-auto border-r bg-card {open
    ? 'w-(--shell-menu) p-3'
    : 'w-(--shell-rail) px-1.5 py-3'}"
  data-state={open ? "open" : "rail"}
  data-testid="menu"
>
  {#each NAV_GROUPS as group (group.label())}
    <p
      class="text-muted-foreground {open
        ? 'px-3 pt-3 pb-1 text-xs font-medium'
        : 'pt-3 pb-1 text-center text-[0.625rem]'}"
    >
      {group.label()}
    </p>
    <ul class="space-y-0.5">
      {#each visible(group.entries, (capability) => station.has(capability), auth.role) as entry (entry.id)}
        {@const active = holds(entry, page.url.pathname)}
        <li>
          <a
            href={range.href(entry.path)}
            aria-current={active ? "page" : undefined}
            class="flex rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground aria-[current=page]:bg-area-soft aria-[current=page]:font-medium aria-[current=page]:text-area-text {open
              ? 'min-h-11 items-center gap-3 px-3 text-base'
              : 'min-h-14 flex-col items-center justify-center gap-1 px-1 text-[0.6875rem]'}"
          >
            <entry.icon class="size-5 shrink-0" aria-hidden="true" />
            <!-- A long label, such as German "Einstellungen", breaks at a syllable
                 in the rail rather than losing its end (html lang follows the locale). -->
            <span class={open ? "" : "max-w-full text-center leading-tight hyphens-auto"}
              >{entry.label()}</span
            >
          </a>
        </li>
      {/each}
    </ul>
  {/each}
  {#if open && version}
    <p class="mt-auto px-3 pt-6 text-xs text-muted-foreground">
      Silvasonic <span class="num">{version}</span> ·
      <a class="underline underline-offset-2" href={range.href("/info")}>{m.nav_info()}</a>
    </p>
  {/if}
</nav>
