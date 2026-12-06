<script lang="ts">
// The root of the app: its styles and its language, and the one question
// asked before any page: does it face a station or a fleet server
// (mode.svelte.ts, ADR-0047 §2.7)? A station gets the Station app with its
// shell, (station)/+layout.svelte. A fleet server gets a note until the
// Console's pages exist; the station's shell does not start there, since a
// fleet server serves none of its reads. While the question waits for an
// answer longer than SLOW_START_MS, a quiet loading state stands in.
import "../app.css";
import LoaderCircle from "@lucide/svelte/icons/loader-circle";
import Server from "@lucide/svelte/icons/server";
import { onMount, type Snippet } from "svelte";
import EmptyState from "#lib/components/EmptyState.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { mode, SLOW_START_MS } from "#lib/shell/mode.svelte.ts";

let { children }: { children: Snippet } = $props();
let slow = $state(false);

onMount(() => {
  i18n.start();
  void mode.detect();
  const timer = setTimeout(() => (slow = true), SLOW_START_MS);
  return () => clearTimeout(timer);
});
</script>

{#if mode.current === "station"}
  {@render children()}
{:else if mode.current === "fleet"}
  {#key i18n.locale}
    <main class="mx-auto max-w-xl px-4 pt-16" data-testid="fleet-pending">
      <EmptyState
        kind="empty"
        icon={Server}
        title={m.fleet_pending_title()}
        text={m.fleet_pending_text()}
      />
    </main>
  {/key}
{:else if slow}
  {#key i18n.locale}
    <main
      class="flex min-h-[60vh] items-center justify-center gap-3 text-sm text-muted-foreground"
      aria-busy="true"
      data-testid="start-loading"
    >
      <LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />
      <p>{m.state_loading()}</p>
    </main>
  {/key}
{/if}
