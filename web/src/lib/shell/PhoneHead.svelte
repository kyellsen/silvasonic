<script lang="ts">
// The head of the phone shell (web_interface_shell.md §7): back, the page's
// title, search and notifications. Theme and language have their home in
// Settings there (§6).
import ChevronLeft from "@lucide/svelte/icons/chevron-left";
import Search from "@lucide/svelte/icons/search";
import { auth } from "#lib/auth/session.svelte.ts";
import StateDot from "#lib/components/StateDot.svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { page } from "$app/state";
import Notifications from "./Notifications.svelte";
import { entryOf, TABS, visible } from "./nav.ts";
import { overlays } from "./overlays.svelte.ts";
import { station } from "./station.svelte.ts";
import { dotLabel, dotTone } from "./status.ts";

let entry = $derived(entryOf(page.url.pathname));
/** A page that is no tab goes back to *More*, which lists it. */
let isTab = $derived(
  visible(TABS, (capability) => station.has(capability), auth.role).some(
    (tab) => tab.path === entry?.path,
  ),
);
let name = $derived(station.identity.data?.name ?? m.shell_station());
</script>

<header
  class="z-20 flex h-13 shrink-0 items-center gap-1 border-b bg-card px-2 pt-[env(safe-area-inset-top)]"
  data-testid="phone-head"
>
  {#if !isTab}
    <Button variant="ghost" href={range.href("/more")} class="px-2">
      <ChevronLeft aria-hidden="true" />{m.nav_more()}
    </Button>
  {/if}
  <a
    href={range.href("/station")}
    class="flex min-h-11 min-w-0 flex-1 items-center gap-2 px-2"
    aria-label={`${m.shell_station()}: ${name}, ${dotLabel(station.dot)}`}
  >
    <StateDot tone={dotTone(station.dot)} />
    <span class="truncate text-base font-semibold">{name}</span>
  </a>
  <Button
    variant="ghost"
    size="icon"
    aria-label={m.search_title()}
    onclick={() => (overlays.palette = true)}
  >
    <Search aria-hidden="true" />
  </Button>
  <Notifications />
</header>
