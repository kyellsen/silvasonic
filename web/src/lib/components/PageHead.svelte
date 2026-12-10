<script lang="ts">
// The title of a page. On a phone the time range sits under it as a chip that
// opens the same choices as a sheet (web_interface_shell.md §5); a page
// without a time axis shows *Now* there.
import Calendar from "@lucide/svelte/icons/calendar";
import ChevronDown from "@lucide/svelte/icons/chevron-down";
import Clock from "@lucide/svelte/icons/clock";
import type { Snippet } from "svelte";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { rangeLabel } from "#lib/range/label.ts";
import { range } from "#lib/range/range.svelte.ts";
import { entryOf } from "#lib/shell/nav.ts";
import { overlays } from "#lib/shell/overlays.svelte.ts";
import { viewport } from "#lib/shell/viewport.svelte.ts";
import { page } from "$app/state";

let {
  title,
  italic = false,
  children,
}: { title: string; italic?: boolean; children?: Snippet } = $props();

let timeAxis = $derived(entryOf(page.url.pathname)?.timeAxis ?? false);
let label = $derived(rangeLabel(range.choice, range.now, i18n.locale, range.zone));
</script>

<div class="mb-5 space-y-2">
  <h1 class="text-[1.75rem] leading-tight font-semibold" class:italic>{title}</h1>
  {@render children?.()}
  {#if !viewport.wide}
    {#if timeAxis}
      <button
        type="button"
        class="inline-flex min-h-11 items-center gap-2 rounded-full border border-input bg-card px-4 text-base"
        aria-label={`${m.range_title()}: ${label}`}
        onclick={() => (overlays.range = true)}
        data-testid="range-chip"
      >
        <Calendar class="size-4" aria-hidden="true" />
        <span class="num">{label}</span>
        <ChevronDown class="size-4 text-muted-foreground" aria-hidden="true" />
      </button>
    {:else}
      <span
        class="inline-flex min-h-9 items-center gap-2 rounded-full bg-muted px-3 text-sm text-muted-foreground"
        data-testid="range-now"
      >
        <Clock class="size-4" aria-hidden="true" />{m.range_now()}
      </span>
    {/if}
  {/if}
</div>
