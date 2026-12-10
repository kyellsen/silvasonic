<script lang="ts">
// One number of *At a glance*: a label, the chip that says what it follows,
// the value and a line under it. A tile that has a page of its own links there.
import type { Snippet } from "svelte";
import Chip from "#lib/components/Chip.svelte";

let {
  label,
  follows,
  href,
  wide = follows === "now",
  children,
  testid,
}: {
  label: string;
  follows: "range" | "now";
  href?: string;
  /** Takes the whole row on a phone. */
  wide?: boolean;
  children: Snippet;
  testid: string;
} = $props();

// Two tiles share a phone's width. A tile about now holds a state in words,
// or the empty state of something the station does not report yet, and takes
// the whole row there, as does the odd tile left over.
let frame = $derived(
  `flex min-h-32 min-w-0 flex-col gap-2 rounded-xl bg-card p-4 text-card-foreground ring-1 ring-foreground/10 ${
    wide ? "max-sm:col-span-2 max-sm:min-h-0" : ""
  } ${follows === "now" ? "max-sm:gap-1 max-sm:px-3.5 max-sm:py-2.5" : ""}`,
);
</script>

{#snippet body()}
  <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
    <h3 class="mr-auto text-sm font-medium text-muted-foreground">{label}</h3>
    <Chip {follows} />
  </div>
  {@render children()}
{/snippet}

{#if href}
  <a {href} class="{frame} hover:ring-foreground/25" data-testid={testid}>{@render body()}</a>
{:else}
  <div class={frame} data-testid={testid}>{@render body()}</div>
{/if}
