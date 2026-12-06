<script lang="ts">
// The root of the app: its styles and its language, and the one question
// asked before any page: does it face a station or a fleet server
// (mode.svelte.ts, ADR-0047 §2.7)? A station gets the Station app with its
// shell, (station)/+layout.svelte. A fleet server gets a note until the
// Console's pages exist; the station's shell does not start there, since a
// fleet server serves none of its reads.
import "../app.css";
import Server from "@lucide/svelte/icons/server";
import { onMount, type Snippet } from "svelte";
import EmptyState from "#lib/components/EmptyState.svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { mode } from "#lib/shell/mode.svelte.ts";

let { children }: { children: Snippet } = $props();

onMount(() => {
  i18n.start();
  void mode.detect();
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
{/if}
