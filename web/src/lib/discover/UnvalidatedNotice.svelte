<script lang="ts">
// One-sentence hint shown above an unvalidated group's list, its statistics,
// and on the page of one of its species: no accuracy is published for this
// group, so treat a detection as a hint.
import TriangleAlert from "@lucide/svelte/icons/triangle-exclamation-point";
import { m } from "#lib/paraglide/messages.js";

let { show }: { show: boolean } = $props();
</script>

{#if show}
  <p
    class="mb-4 flex items-start gap-2 rounded-lg bg-warning-soft px-3.5 py-2.5 text-sm text-warning-text"
    data-testid="unvalidated-notice"
  >
    <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
    <span>{m.discover_group_unvalidated_note()}</span>
  </p>
{/if}
