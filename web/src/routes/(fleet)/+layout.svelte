<script lang="ts">
// The Console's shell (ADR-0047 §2.7): the frame of the pages a fleet server
// serves. Stage 1 has one page, so a header names the app and nothing more;
// none of the Station app's shell starts here. The root layout renders it
// only in front of a fleet server (mode.svelte.ts).
import { type Snippet, untrack } from "svelte";
import { auth } from "#lib/auth/session.svelte.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";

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
  <div class="min-h-dvh bg-background text-foreground">
    <header class="border-b">
      <div class="mx-auto flex h-14 max-w-6xl items-center gap-2 px-4">
        <a href="/stations" class="flex items-center gap-2 hover:opacity-80">
          <span class="text-base font-semibold">Silvasonic</span>
          <span class="text-base text-muted-foreground">{m.console_name()}</span>
        </a>
      </div>
    </header>
    <main class="mx-auto max-w-6xl px-4 py-6">
      {@render children()}
    </main>
  </div>
{/key}
