<script lang="ts">
// What a card follows (web_interface_shell.md §5): the time range, or *Now*.
import Calendar from "@lucide/svelte/icons/calendar";
import Clock from "@lucide/svelte/icons/clock";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { rangeLabel } from "#lib/range/label.ts";
import { range } from "#lib/range/range.svelte.ts";

let { follows }: { follows: "range" | "now" } = $props();
</script>

<span
  class="inline-flex shrink-0 items-center gap-1 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
  data-follows={follows}
>
  {#if follows === "now"}
    <Clock class="size-3" aria-hidden="true" />{m.range_now()}
  {:else}
    <Calendar class="size-3" aria-hidden="true" />{rangeLabel(
      range.choice,
      range.now,
      i18n.locale,
      range.zone,
    )}
  {/if}
</span>
