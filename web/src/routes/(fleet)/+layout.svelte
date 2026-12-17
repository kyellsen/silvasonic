<script lang="ts">
// The Console's shell (ADR-0047 §2.7, web_interface_shell.md §10): the wide
// header and phone head around the pages a fleet server serves, using the
// Station app's own logo tile, language menu, theme button and content width.
// None of the Station app's station-scoped chrome starts here. The root layout
// renders this layout only in front of a fleet server (mode.svelte.ts).
import { type Snippet, untrack } from "svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import ConsoleHeader from "#lib/fleet/ConsoleHeader.svelte";
import ConsolePhoneHead from "#lib/fleet/ConsolePhoneHead.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { viewport } from "#lib/shell/viewport.svelte.ts";

let { children }: { children: Snippet } = $props();

// Resolve the signed-in session once when a fleet server advertises ADR-0034 auth.
$effect(() => {
  if (auth.active && auth.status === "unknown") {
    untrack(() => {
      void auth.check();
    });
  }
});
</script>

<svelte:head>
  <title>{i18n.locale && `${m.fleet_stations_title()} · Silvasonic ${m.console_name()}`}</title>
</svelte:head>

{#key i18n.locale}
  <div
    class="flex min-h-dvh flex-col bg-background text-foreground"
    data-area="silvasonic-station"
    data-shell={viewport.wide ? "wide" : "phone"}
  >
    <a
      href="#main"
      class="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:rounded-md focus:bg-background focus:px-4 focus:py-3"
    >
      {m.shell_skip_to_content()}
    </a>
    {#if viewport.wide}<ConsoleHeader />{:else}<ConsolePhoneHead />{/if}
    <main id="main" class="min-w-0 flex-1" tabindex="-1">
      <div
        class="mx-auto w-full max-w-[1280px] px-4 pt-4 pb-16 md:px-[22px] md:pt-5 xl:px-7 xl:pt-6"
        data-testid="console-content"
      >
        {@render children()}
      </div>
    </main>
  </div>
{/key}
