<script lang="ts">
// The least confidence of a list as a slider in steps of 5 %
// (filters.ts, CONFIDENCE_STEP), from the station's floor to 95 %. The value
// stands beside it as words: *All* at the floor, else "85% and above". The
// native control: touch and keyboard work without anything added, and a
// screen reader reads the words, not the fraction.
//
// The list is read again when the slider is let go, 300 ms after the last
// step while it is held still, and 300 ms after the last key: not at every
// pixel, and not at every press of an arrow key.
import { formatConfidence } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { CONFIDENCE_MAX, CONFIDENCE_STEP, roundConfidence } from "./filters.ts";

/** How long the slider rests before the list is read again. */
const SETTLE_MS = 300;

let {
  value,
  floor,
  onchange,
  testid,
}: {
  /** The least confidence in force, or null for all detections. */
  value: number | null;
  /** Where the slider starts: nothing below it is stored. */
  floor: number;
  /** Called with the chosen least confidence, null for all. */
  onchange: (value: number | null) => void;
  testid?: string;
} = $props();

/** Where the thumb stands while it moves, before the list follows. */
let moving = $state<number | null>(null);
let timer: ReturnType<typeof setTimeout> | undefined;
/** A pointer holds the thumb: letting go settles at once. */
let held = false;

let shown = $derived(moving ?? value ?? floor);
let words = $derived(
  shown <= floor + 1e-9
    ? m.discover_confidence_all()
    : m.discover_confidence_min({ value: formatConfidence(shown, i18n.locale) }),
);

function chosen(raw: string): number | null {
  const next = roundConfidence(Number(raw));
  return next <= floor + 1e-9 ? null : next;
}

function settle(raw: string): void {
  held = false;
  clearTimeout(timer);
  timer = undefined;
  moving = null;
  const next = chosen(raw);
  if (next !== value) onchange(next);
}

function move(raw: string): void {
  moving = Math.max(roundConfidence(Number(raw)), floor);
  clearTimeout(timer);
  timer = setTimeout(() => settle(raw), SETTLE_MS);
}

// Leaving the page drops a step that has not settled.
$effect(() => () => clearTimeout(timer));
</script>

<label class="block min-w-0 text-sm">
  <span class="flex items-baseline justify-between gap-2">
    <span class="text-muted-foreground">{m.discover_confidence()}</span>
    <span class="num font-medium" data-testid={testid ? `${testid}-value` : undefined}>{words}</span>
  </span>
  <input
    type="range"
    class="mt-1 block h-11 w-full min-w-0 cursor-pointer accent-primary"
    min={floor}
    max={CONFIDENCE_MAX}
    step={CONFIDENCE_STEP}
    value={shown}
    aria-valuetext={words}
    oninput={(event) => move(event.currentTarget.value)}
    onpointerdown={() => (held = true)}
    onkeydown={() => (held = false)}
    onchange={(event) => {
      // A key's change waits for the last key; a pointer's is its release.
      if (held) settle(event.currentTarget.value);
    }}
    data-testid={testid}
  />
</label>
