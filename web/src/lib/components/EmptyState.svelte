<script lang="ts">
// A state a person can read where a card has nothing to show: the station
// does not report something yet, or there is nothing in the range.
import CircleDashed from "@lucide/svelte/icons/circle-dashed";
import type { Component } from "svelte";

let {
  title,
  text,
  icon: Icon = CircleDashed,
  kind,
}: { title: string; text?: string; icon?: Component; kind: "unavailable" | "empty" } = $props();
</script>

<div
  class="flex items-start gap-3 rounded-lg border border-dashed border-input px-3 py-3 text-sm"
  data-state={kind}
>
  <Icon class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
  <div class="min-w-0">
    <p class="font-medium">{title}</p>
    {#if text}<p class="text-muted-foreground">{text}</p>{/if}
  </div>
</div>
