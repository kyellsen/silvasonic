<script lang="ts">
// Minimum-confidence slider for statistics pages (`ConfidenceSlider`'s control
// and settling behaviour adapted to whole tenths 0.1..0.9, because `/stats/*`
// counts per tenth of confidence and refuses other values with 422).
import { formatConfidence } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { SettlingSlider } from "./slider.svelte.ts";
import {
  roundStatsConfidence,
  STATS_CONFIDENCE_MAX,
  STATS_CONFIDENCE_STEP,
  statsConfidenceStart,
} from "./stats-filter.ts";

let {
  value,
  floor,
  onchange,
  testid,
}: {
  /** The least confidence in force (whole tenth 0.1..0.9), or null for all detections. */
  value: number | null;
  /** Where the slider starts (whole tenth) unless `value` lies at or below it. */
  floor: number;
  /** Called with the chosen least confidence, or null for all. */
  onchange: (value: number | null) => void;
  testid?: string;
} = $props();

let min = $derived(statsConfidenceStart(floor, value));
const slider = new SettlingSlider({
  value: () => value,
  min: () => min,
  onchange: (next) => onchange(next === null ? null : roundStatsConfidence(next)),
});

let shown = $derived(slider.position);
let words = $derived(
  shown <= min + 1e-9
    ? m.discover_confidence_all()
    : m.discover_confidence_min({ value: formatConfidence(shown, i18n.locale) }),
);

$effect(() => slider.follow(value));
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
    max={STATS_CONFIDENCE_MAX}
    step={STATS_CONFIDENCE_STEP}
    value={shown}
    aria-valuetext={words}
    oninput={(event) => slider.input(roundStatsConfidence(Number(event.currentTarget.value)))}
    onpointerdown={() => slider.hold()}
    onpointerup={(event) => slider.release(roundStatsConfidence(Number(event.currentTarget.value)))}
    onpointercancel={(event) =>
      slider.release(roundStatsConfidence(Number(event.currentTarget.value)))}
    onchange={(event) => slider.release(roundStatsConfidence(Number(event.currentTarget.value)))}
    data-testid={testid}
  />
</label>
