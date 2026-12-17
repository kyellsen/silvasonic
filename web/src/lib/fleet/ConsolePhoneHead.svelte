<script lang="ts">
// The Console's phone head below the wide-shell width (web_interface_shell.md
// §7, §10): back link where a page has a parent, page title, and one-tap
// language menu and theme button (the Console has no Settings page).
import ChevronLeft from "@lucide/svelte/icons/chevron-left";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import LanguageMenu from "#lib/shell/LanguageMenu.svelte";
import LogoTile from "#lib/shell/LogoTile.svelte";
import ThemeToggle from "#lib/shell/ThemeToggle.svelte";
import { page } from "$app/state";
import { consoleHead } from "./head.svelte.ts";
import { consoleHeadFor } from "./head.ts";

let head = $derived(
  consoleHeadFor(page.route.id, consoleHead.detailTitle, m.fleet_stations_title()),
);
</script>

<header
  class="z-20 flex h-13 shrink-0 items-center gap-1 border-b bg-card px-2 pt-[env(safe-area-inset-top)]"
  data-testid="phone-head"
>
  {#if head.parentHref}
    <Button variant="ghost" size="icon" href={head.parentHref} data-testid="fleet-back">
      <ChevronLeft aria-hidden="true" />
      <span class="sr-only">{m.fleet_back_to_stations()}</span>
    </Button>
  {:else}
    <LogoTile />
  {/if}
  <span
    class="min-w-0 flex-1 truncate px-1 text-base font-semibold"
    data-testid="phone-head-title"
  >
    {head.title}
  </span>
  <LanguageMenu />
  <ThemeToggle />
</header>
