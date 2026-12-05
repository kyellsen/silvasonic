<script lang="ts">
// The choices of the time range (web_interface_shell.md §5): the presets and
// a range of its own with a start and an end. The header shows it in a
// popover, the phone shell as a sheet.
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { presetLongLabel } from "#lib/range/label.ts";
import { range } from "#lib/range/range.svelte.ts";
import { PRESETS } from "#lib/range/range.ts";
import ZoneNote from "#lib/range/ZoneNote.svelte";
import { formatWall, parseWall, wallTime } from "#lib/range/zone.ts";

let { ondone }: { ondone: () => void } = $props();

let from = $state(formatWall(wallTime(range.window.from, range.zone)));
let to = $state(formatWall(wallTime(range.window.to, range.zone)));
let invalid = $state(false);

function apply(event: SubmitEvent): void {
  event.preventDefault();
  const start = parseWall(from);
  const end = parseWall(to);
  if (!start || !end || formatWall(end) <= formatWall(start)) {
    invalid = true;
    return;
  }
  invalid = false;
  range.set({ kind: "custom", from: start, to: end });
  ondone();
}
</script>

<div class="space-y-3" data-testid="range-panel">
  <div role="radiogroup" aria-label={m.range_title()} class="grid gap-1">
    {#each PRESETS as preset (preset)}
      {@const checked = range.choice.kind === "preset" && range.choice.preset === preset}
      <button
        type="button"
        role="radio"
        aria-checked={checked}
        class="flex min-h-11 items-center rounded-md px-3 text-left text-base hover:bg-muted aria-checked:bg-primary-soft aria-checked:font-medium aria-checked:text-primary-text"
        onclick={() => {
          range.set({ kind: "preset", preset });
          ondone();
        }}
      >
        {presetLongLabel(preset, range.now, range.zone)}
      </button>
    {/each}
  </div>
  <form class="space-y-2 border-t pt-3" onsubmit={apply}>
    <p class="text-sm font-medium">{m.range_custom()}</p>
    <label class="block text-sm">
      <span class="text-muted-foreground">{m.range_from()}</span>
      <input
        type="datetime-local"
        step="3600"
        bind:value={from}
        class="mt-1 block h-11 w-full rounded-md border border-input bg-background px-3"
      />
    </label>
    <label class="block text-sm">
      <span class="text-muted-foreground">{m.range_to()}</span>
      <input
        type="datetime-local"
        step="3600"
        bind:value={to}
        class="mt-1 block h-11 w-full rounded-md border border-input bg-background px-3"
      />
    </label>
    {#if invalid}<p class="text-sm text-danger-text" role="alert">{m.range_invalid()}</p>{/if}
    <p class="text-xs text-muted-foreground">{m.range_hours_note()}</p>
    <ZoneNote />
    <Button type="submit" class="w-full">{m.range_apply()}</Button>
  </form>
</div>
