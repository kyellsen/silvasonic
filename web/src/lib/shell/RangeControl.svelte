<script lang="ts">
// The time range in the header (web_interface_shell.md §5): one range for all
// pages, always in the same place. From 1200 px the presets are segments and
// a calendar button opens a range of its own; below, one button opens both.
// A page without a time axis shows *Now* in the same place.
import Calendar from "@lucide/svelte/icons/calendar";
import ChevronDown from "@lucide/svelte/icons/chevron-down";
import Clock from "@lucide/svelte/icons/clock";
import X from "@lucide/svelte/icons/x";
import { Popover } from "bits-ui";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { presetLabel, rangeLabel } from "#lib/range/label.ts";
import { range } from "#lib/range/range.svelte.ts";
import { PRESETS } from "#lib/range/range.ts";
import { page } from "$app/state";
import { entryOf } from "./nav.ts";
import RangePanel from "./RangePanel.svelte";

let open = $state(false);
let timeAxis = $derived(entryOf(page.url.pathname)?.timeAxis ?? false);
let custom = $derived(range.choice.kind === "custom");
let label = $derived(rangeLabel(range.choice, range.now, i18n.locale, range.zone));
</script>

{#if !timeAxis}
  <span
    class="inline-flex h-11 items-center gap-2 rounded-lg bg-muted px-3 text-sm text-muted-foreground"
    data-testid="range-now"
  >
    <Clock class="size-4" aria-hidden="true" />{m.range_now()}
  </span>
{:else}
  <div class="flex items-center gap-1" data-testid="range-control">
    {#if !custom}
      <div
        role="radiogroup"
        aria-label={m.range_title()}
        class="hidden h-11 items-center rounded-lg bg-muted p-1 min-[1200px]:flex"
      >
        {#each PRESETS as preset (preset)}
          {@const checked = range.choice.kind === "preset" && range.choice.preset === preset}
          <button
            type="button"
            role="radio"
            aria-checked={checked}
            class="h-9 rounded-md px-3 text-sm whitespace-nowrap text-muted-foreground hover:text-foreground aria-checked:bg-card aria-checked:font-medium aria-checked:text-foreground aria-checked:shadow-sm"
            onclick={() => range.set({ kind: "preset", preset })}
          >
            {presetLabel(preset)}
          </button>
        {/each}
      </div>
    {/if}
    <Popover.Root bind:open>
      <Popover.Trigger
        class={buttonVariants({ variant: "outline", class: "px-3" })}
        aria-label={`${m.range_title()}: ${label}`}
      >
        <Calendar aria-hidden="true" />
        <span class={custom ? "num" : "min-[1200px]:hidden"}>{label}</span>
        <ChevronDown class={custom ? "" : "min-[1200px]:hidden"} aria-hidden="true" />
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="end"
          sideOffset={6}
          class="z-50 w-80 rounded-lg bg-popover p-3 text-popover-foreground shadow-md ring-1 ring-foreground/10"
        >
          <RangePanel ondone={() => (open = false)} />
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
    {#if custom}
      <button
        type="button"
        class={buttonVariants({ variant: "ghost", size: "icon" })}
        aria-label={m.range_reset({ preset: presetLabel(range.lastPreset) })}
        onclick={() => range.set({ kind: "preset", preset: range.lastPreset })}
      >
        <X aria-hidden="true" />
      </button>
    {/if}
  </div>
{/if}
