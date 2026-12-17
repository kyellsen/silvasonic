<script lang="ts">
// The Console's wide-shell header (web_interface_shell.md §2, §10): logo tile
// and app name leading to the stations list, plus the Station app's own
// language menu and theme button. Station-only controls (menu/inspector
// toggles, station menu, search, time range, notifications) do not appear.
import { m } from "#lib/paraglide/messages.js";
import LanguageMenu from "#lib/shell/LanguageMenu.svelte";
import LogoTile from "#lib/shell/LogoTile.svelte";
import ThemeToggle from "#lib/shell/ThemeToggle.svelte";
</script>

<header
  class="z-20 flex h-(--shell-header) shrink-0 items-center gap-2 border-b bg-card px-3.5"
  data-testid="header"
>
  <a
    href="/stations"
    class="flex min-h-11 items-center gap-2 rounded-lg pr-1 hover:opacity-80"
    aria-label={m.fleet_shell_home()}
    data-testid="console-home"
  >
    <LogoTile />
    <span class="text-base font-semibold">Silvasonic</span>
    <span class="text-base text-muted-foreground">{m.console_name()}</span>
  </a>
  <div class="flex-1"></div>
  <LanguageMenu />
  <ThemeToggle />
</header>
