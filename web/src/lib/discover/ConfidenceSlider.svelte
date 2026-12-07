<script lang="ts">
// The least confidence of a list as a slider in steps of 5 %
// (filters.ts, CONFIDENCE_STEP), from the station's floor to 95 %. The value
// stands beside it as words: *All* at the left end, else "85% and above".
// The native control: touch and keyboard work without anything added, and a
// screen reader reads the words (`aria-valuetext`), not the fraction.
//
// The left end is the floor, or one step below a value the address names
// beneath it: a link from before the analyzers' threshold was raised keeps
// its value. When the list is read again: slider.svelte.ts.
import { formatConfidence } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { CONFIDENCE_MAX, CONFIDENCE_STEP, confidenceStart } from "./filters.ts";
import { SettlingSlider } from "./slider.svelte.ts";

let {
  value,
  floor,
  onchange,
  testid,
}: {
  /** The least confidence in force, or null for all detections. */
  value: number | null;
  /** Where the slider starts unless the value lies below it. */
  floor: number;
  /** Called with the chosen least confidence, null for all. */
  onchange: (value: number | null) => void;
  testid?: string;
} = $props();

let min = $derived(confidenceStart(floor, value));
const slider = new SettlingSlider({
  value: () => value,
  min: () => min,
  onchange: (next) => onchange(next),
});

let shown = $derived(slider.position);
let words = $derived(
  shown <= min + 1e-9
    ? m.discover_confidence_all()
    : m.discover_confidence_min({ value: formatConfidence(shown, i18n.locale) }),
);

// The page's value: the thumb waits for it, and a change of its own drops a
// step that has not settled.
$effect(() => slider.follow(value));
// Leaving the page drops a step that has not settled.
$effect(() => () => slider.stop());
</script>

<label class="block min-w-0 text-sm">
  <span class="flex flex-wrap items-baseline justify-between gap-x-2">
    <span class="text-muted-foreground">{m.discover_confidence()}</span>
    <!-- Read through aria-valuetext; here it would be read again as the name. -->
    <span
      class="num font-medium"
      aria-hidden="true"
      data-testid={testid ? `${testid}-value` : undefined}>{words}</span
    >
  </span>
  <input
    type="range"
    class="mt-1 block h-11 w-full min-w-0 cursor-pointer accent-primary"
    {min}
    max={CONFIDENCE_MAX}
    step={CONFIDENCE_STEP}
    value={shown}
    aria-valuetext={words}
    oninput={(event) => slider.input(Number(event.currentTarget.value))}
    onpointerdown={() => slider.hold()}
    onpointerup={(event) => slider.release(Number(event.currentTarget.value))}
    onpointercancel={(event) => slider.release(Number(event.currentTarget.value))}
    onchange={(event) => slider.release(Number(event.currentTarget.value))}
    data-testid={testid}
  />
</label>
