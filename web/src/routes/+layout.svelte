<script lang="ts">
// The root of the app: its styles and its language, and the one question
// asked before any page: does it face a station or a fleet server
// (mode.svelte.ts, ADR-0047 §2.7)? A station gets the Station app with its
// shell, (station)/+layout.svelte; a fleet server gets the Console,
// (fleet)/+layout.svelte. An address of the other app leads to the home of
// the one the server serves, so neither shell starts against the wrong
// server: a fleet server serves none of the station's reads, a station none
// of the fleet's. While the question waits for an answer longer than
// SLOW_START_MS, a quiet loading state stands in.
import "../app.css";
import LoaderCircle from "@lucide/svelte/icons/loader-circle";
import { onMount, type Snippet } from "svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { HOME, mode, modeOfRoute, SLOW_START_MS } from "#lib/shell/mode.svelte.ts";
import { goto } from "$app/navigation";
import { page } from "$app/state";

let { children }: { children: Snippet } = $props();
let slow = $state(false);

/** Whether the address belongs to the app the server serves. */
let fits = $derived(mode.current !== null && modeOfRoute(page.route.id) === mode.current);

onMount(() => {
  i18n.start();
  void mode.detect();
  const timer = setTimeout(() => (slow = true), SLOW_START_MS);
  return () => clearTimeout(timer);
});

$effect(() => {
  if (mode.current !== null && !fits) void goto(HOME[mode.current], { replaceState: true });
});
</script>

{#if fits}
  {@render children()}
{:else if mode.current === null && slow}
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
