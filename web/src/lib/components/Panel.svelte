<script lang="ts">
// A card of a page: a title, the chip that says what it follows, and the
// content. Built on shadcn-svelte's card.
import type { Snippet } from "svelte";
import * as Card from "#lib/components/ui/card/index.ts";
import Chip from "./Chip.svelte";

let {
  title,
  follows,
  children,
  action,
  class: className,
}: {
  title: string;
  follows?: "range" | "now";
  children: Snippet;
  /** A link or button beside the chip. */
  action?: Snippet;
  class?: string;
} = $props();
</script>

<Card.Root class={className}>
  <Card.Header>
    <div class="flex flex-wrap items-center gap-2">
      <Card.Title class="mr-auto"><h2>{title}</h2></Card.Title>
      {#if follows}<Chip {follows} />{/if}
      {@render action?.()}
    </div>
  </Card.Header>
  <Card.Content>
    {@render children()}
  </Card.Content>
</Card.Root>
