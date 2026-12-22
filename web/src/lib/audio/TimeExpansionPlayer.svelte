<script lang="ts">
// Inline 10x time-expansion player for ultrasonic (> 96 kHz) clips and
// recordings: plays samples at one tenth of the file's rate via Web Audio
// without browser resampling, bounds long recordings to a <= 10 s window,
// enforces one sound at a time across the app, and stops when leaving the page.
import AudioWaveform from "@lucide/svelte/icons/audio-waveform";
import LoaderCircle from "@lucide/svelte/icons/loader-circle";
import Pause from "@lucide/svelte/icons/pause";
import Play from "@lucide/svelte/icons/play";
import X from "@lucide/svelte/icons/x";
import { untrack } from "svelte";
import { Button } from "#lib/components/ui/button/index.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { player } from "#lib/shell/player.svelte.ts";
import { beforeNavigate } from "$app/navigation";
import {
  computeTimeExpansionWindow,
  formatWindowSeconds,
  isUltrasonicRate,
} from "./time-expansion.ts";
import { TimeExpansionController } from "./time-expansion-player.svelte.ts";

let {
  url,
  sampleRateHz,
  totalDurationS,
  channels = 1,
  focusS = null,
  onFocusChange,
  testid = "time-expansion",
}: {
  url: string;
  sampleRateHz: number;
  totalDurationS: number;
  channels?: number;
  focusS?: number | null;
  onFocusChange?: (seconds: number) => void;
  testid?: string;
} = $props();

const uid = $props.id();
const controller = new TimeExpansionController();

let eligible = $derived(isUltrasonicRate(sampleRateHz) && totalDurationS > 0);
let previewWindow = $derived(
  computeTimeExpansionWindow({
    totalDurationS,
    sampleRateHz,
    channels,
    focusS,
  }),
);
let activeWindow = $derived(controller.window ?? previewWindow);

let windowText = $derived.by(() => {
  const real = formatWindowSeconds(activeWindow.realDurationS, i18n.locale);
  const expanded = formatWindowSeconds(activeWindow.expandedDurationS, i18n.locale);
  if (activeWindow.windowed) {
    return m.time_expansion_window_slice({
      real,
      expanded,
      start: formatWindowSeconds(activeWindow.startS, i18n.locale),
      end: formatWindowSeconds(activeWindow.endS, i18n.locale),
    });
  }
  return m.time_expansion_window({ real, expanded });
});

let positionValueText = $derived(
  m.time_expansion_position_value({
    current: formatWindowSeconds(controller.currentExpandedS, i18n.locale),
    total: formatWindowSeconds(activeWindow.expandedDurationS, i18n.locale),
  }),
);

// Stop time-expanded playback whenever the app's normal player starts.
$effect(() => {
  if (player.track !== null) {
    untrack(() => controller.stop());
  }
});

// Stop when the media URL changes or when the inspector unmounts.
$effect(() => {
  void url;
  return () => controller.stop();
});

// Stop when the user moves the 10 s window of a long recording.
let lastWindowKey = "";
$effect(() => {
  const key = `${url}|${previewWindow.startFrame}|${previewWindow.endFrame}`;
  if (lastWindowKey !== "" && lastWindowKey !== key) {
    untrack(() => controller.invalidateWindow());
  }
  lastWindowKey = key;
});

// Stop on navigating away or unloading the tab.
beforeNavigate(() => {
  controller.stop();
});

$effect(() => {
  const stopOnHide = () => controller.stop();
  window.addEventListener("pagehide", stopOnHide);
  return () => window.removeEventListener("pagehide", stopOnHide);
});

function togglePlay(): void {
  controller.toggle(url, { focusS, knownDurationS: totalDurationS });
}
</script>

{#if eligible}
  <div
    class="space-y-2 rounded-lg border bg-muted/30 p-3"
    role="group"
    aria-label={m.time_expansion_label()}
    data-testid={testid}
  >
    <div class="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 text-xs">
      <span class="inline-flex items-center gap-1 font-medium text-foreground">
        <AudioWaveform class="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
        {m.time_expansion_heading()}
      </span>
      <span class="num text-muted-foreground" data-testid="time-expansion-window">
        {windowText}
      </span>
    </div>

    <div class="flex items-center gap-2">
      <Button
        variant="outline"
        class="min-w-0 flex-1 whitespace-normal text-center"
        disabled={controller.phase === "loading"}
        aria-busy={controller.phase === "loading" ? "true" : undefined}
        onclick={togglePlay}
        data-testid="time-expansion-toggle"
      >
        {#if controller.phase === "loading"}
          <LoaderCircle
            class="animate-spin motion-reduce:animate-none"
            aria-hidden="true"
          />{m.time_expansion_loading()}
        {:else if controller.phase === "playing"}
          <Pause aria-hidden="true" />{m.time_expansion_pause()}
        {:else}
          <Play aria-hidden="true" />{m.time_expansion_play()}
        {/if}
      </Button>
      {#if controller.phase !== "idle"}
        <Button
          variant="ghost"
          size="icon"
          aria-label={m.time_expansion_stop()}
          onclick={() => controller.stop()}
          data-testid="time-expansion-stop"
        >
          <X aria-hidden="true" />
        </Button>
      {/if}
    </div>

    {#if controller.phase === "playing" || controller.phase === "paused"}
      <div class="space-y-0.5">
        <input
          type="range"
          class="block h-11 w-full accent-primary"
          min="0"
          max="1"
          step="0.01"
          value={controller.progress}
          aria-label={m.time_expansion_position()}
          aria-valuetext={positionValueText}
          oninput={(event) => controller.seek(Number(event.currentTarget.value))}
          data-testid="time-expansion-position"
        />
        <div class="num flex justify-between text-xs text-muted-foreground" aria-hidden="true">
          <span>{formatWindowSeconds(controller.currentExpandedS, i18n.locale)} s</span>
          <span>{formatWindowSeconds(activeWindow.expandedDurationS, i18n.locale)} s</span>
        </div>
      </div>
    {/if}

    {#if previewWindow.windowed && onFocusChange}
      {@const half = previewWindow.realDurationS / 2}
      {@const sliderMin = half}
      {@const sliderMax = Math.max(half, totalDurationS - half)}
      {@const sliderValue = Math.max(sliderMin, Math.min(sliderMax, focusS ?? half))}
      {@const sliceStart = formatWindowSeconds(previewWindow.startS, i18n.locale)}
      {@const sliceEnd = formatWindowSeconds(previewWindow.endS, i18n.locale)}
      {@const sliceLabel = `${sliceStart}–${sliceEnd} s`}
      <div class="space-y-0.5 pt-1">
        <label
          for="{uid}-window"
          class="flex items-baseline justify-between gap-2 text-xs text-muted-foreground"
        >
          <span>{m.time_expansion_window_position()}</span>
          <span class="num">{sliceLabel}</span>
        </label>
        <input
          id="{uid}-window"
          type="range"
          class="block h-11 w-full accent-primary"
          min={sliderMin}
          max={sliderMax}
          step="1"
          value={sliderValue}
          aria-valuetext={sliceLabel}
          oninput={(event) => onFocusChange(Number(event.currentTarget.value))}
          data-testid="time-expansion-window-slider"
        />
      </div>
    {/if}

    {#if controller.error}
      <p class="text-sm text-danger-text" role="alert" data-testid="time-expansion-error">
        {m.time_expansion_error()}
      </p>
    {/if}
  </div>
{/if}
