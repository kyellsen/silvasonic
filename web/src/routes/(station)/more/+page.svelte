<script lang="ts">
// More, the last tab of the phone shell (web_interface_shell.md §7): every
// place of the menu that is no tab.
import ChevronRight from "@lucide/svelte/icons/chevron-right";
import { auth } from "#lib/auth/session.svelte.ts";
import PageHead from "#lib/components/PageHead.svelte";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { MORE_ENTRIES, visible } from "#lib/shell/nav.ts";
import { station } from "#lib/shell/station.svelte.ts";
</script>

<PageHead title={m.nav_more()} />

<ul class="max-w-xl divide-y overflow-hidden rounded-xl bg-card ring-1 ring-foreground/10">
  {#each visible(MORE_ENTRIES, (capability) => station.has(capability), auth.role) as entry (entry.id)}
    <li>
      <a href={range.href(entry.path)} class="flex min-h-14 items-center gap-3 px-4 text-base hover:bg-muted">
        <entry.icon class="size-5 text-muted-foreground" aria-hidden="true" />
        <span class="flex-1">{entry.label()}</span>
        <ChevronRight class="size-4 text-muted-foreground" aria-hidden="true" />
      </a>
    </li>
  {/each}
</ul>
