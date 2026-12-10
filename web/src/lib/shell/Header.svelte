<script lang="ts">
// The header of the wide shell (web_interface_shell.md §2): where the user
// is, and the tools that serve every page. It carries no status pills; the
// station's dot says whether it records, and its menu says the rest.
import AudioLines from "@lucide/svelte/icons/audio-lines";
import Moon from "@lucide/svelte/icons/moon";
import Search from "@lucide/svelte/icons/search";
import Sun from "@lucide/svelte/icons/sun";
import PanelIcon from "#lib/components/PanelIcon.svelte";
import { Button, buttonVariants } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { range } from "#lib/range/range.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import AccountMenu from "./AccountMenu.svelte";
import LanguageMenu from "./LanguageMenu.svelte";
import Notifications from "./Notifications.svelte";
import { overlays } from "./overlays.svelte.ts";
import { panels } from "./panels.svelte.ts";
import RangeControl from "./RangeControl.svelte";
import StationMenu from "./StationMenu.svelte";
</script>

<header
  class="z-20 flex h-(--shell-header) shrink-0 items-center gap-2 border-b bg-card px-3.5"
  data-testid="header"
>
  <Button
    variant="ghost"
    size="icon"
    aria-label={panels.menuOpen ? m.shell_menu_collapse() : m.shell_menu_expand()}
    aria-expanded={panels.menuOpen}
    aria-controls="menu"
    onclick={() => panels.toggleMenu()}
  >
    <PanelIcon side="left" filled={panels.menuOpen} />
  </Button>
  <a
    href={range.href("/")}
    class="flex items-center gap-2 rounded-lg pr-1"
    aria-label={m.shell_home()}
  >
    <span class="flex size-9 items-center justify-center rounded-lg bg-area-soft text-area-text">
      <AudioLines class="size-5" aria-hidden="true" />
    </span>
    <span class="text-base font-semibold max-[900px]:hidden">Silvasonic</span>
  </a>
  <StationMenu />
  <div class="flex-1"></div>
  <button
    type="button"
    class={buttonVariants({
      variant: "outline",
      class: "justify-start gap-2 px-3 text-muted-foreground min-[1280px]:w-60",
    })}
    aria-label={m.search_title()}
    aria-keyshortcuts="Control+K"
    onclick={() => (overlays.palette = true)}
  >
    <Search aria-hidden="true" />
    <span class="min-w-0 truncate max-[1279px]:hidden">{m.search_button()}</span>
    <kbd class="ml-auto shrink-0 font-sans text-xs max-[1279px]:hidden">{m.search_shortcut()}</kbd>
  </button>
  <RangeControl />
  <Notifications />
  <LanguageMenu />
  <AccountMenu />
  <Button
    variant="ghost"
    size="icon"
    aria-label={theme.scheme === "dark" ? m.theme_to_light() : m.theme_to_dark()}
    onclick={() => theme.toggle()}
    data-testid="theme-toggle"
  >
    {#if theme.scheme === "dark"}<Sun aria-hidden="true" />{:else}<Moon aria-hidden="true" />{/if}
  </Button>
  <Button
    variant="ghost"
    size="icon"
    aria-label={panels.inspectorOpen ? m.shell_inspector_hide() : m.shell_inspector_show()}
    aria-expanded={panels.inspectorOpen}
    aria-controls="inspector"
    onclick={() => panels.toggleInspector()}
  >
    <PanelIcon side="right" filled={panels.inspectorOpen} />
  </Button>
</header>
