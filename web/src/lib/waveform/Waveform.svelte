<script lang="ts">
// The waveform of a recording with its detections as marked stretches
// (Wavesurfer.js v7 and its regions plugin, loaded with the first waveform).
// Wavesurfer reads the file once and draws it; it plays nothing. What sounds
// is the app's one player (lib/shell/player.svelte.ts): a click on the
// waveform plays the recording from there, or moves the playback while it
// plays, and the cursor follows the player. A click on a stretch picks its
// detection; a stretch is at least a fingertip wide. Whether the file is
// read at all, and at which rate it is decoded, is lib/waveform/plan.ts's.
// A file that does not arrive in time, or no longer exists (`410`), ends the
// waveform with a sentence that says so.

import themes from "arbo-design/echarts.json";
import { untrack } from "svelte";
import type { Schemas } from "#lib/api/client.ts";
import { m } from "#lib/paraglide/messages.js";
import { player } from "#lib/shell/player.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import { WAVEFORM_TIMEOUT_MS } from "./plan.ts";
import { type Stretch, widened, withAlpha } from "./regions.ts";

let {
  recording,
  src,
  sampleRate,
  stretches,
  selected = null,
  height = 96,
  onplay,
  onpick,
}: {
  recording: Schemas["Recording"];
  /** The file drawn and played: the one the player is given. */
  src: string;
  /** The rate the file is decoded at, in Hz (plan.ts). */
  sampleRate: number;
  stretches: readonly Stretch[];
  /** The detection picked, drawn stronger. */
  selected?: string | null;
  height?: number;
  /** Play the recording from a place, in seconds. */
  onplay: (from: number) => void;
  onpick: (detection: Schemas["Detection"]) => void;
} = $props();

type Phase = "loading" | "ok" | "gone" | "failed";

/** The narrowest stretch drawn, in CSS pixels: a point detection is still tapped. */
const MIN_STRETCH_PX = 8;

type WaveSurfer = import("wavesurfer.js").default;
type Regions = import("wavesurfer.js/dist/plugins/regions.esm.js").default;

let host = $state<HTMLDivElement | null>(null);
let phase = $state<Phase>("loading");
let surfer = $state.raw<WaveSurfer | null>(null);
let regions = $state.raw<Regions | null>(null);
/** The drawn width in CSS pixels, for the narrowest stretch. */
let width = $state(0);

let playing = $derived(player.track?.src === src);
let colours = $derived.by(() => {
  const tokens = themes[theme.scheme];
  return {
    wave: tokens.categoryAxis.axisLine.lineStyle.color,
    progress: tokens.color[0] ?? tokens.textStyle.color,
    cursor: tokens.textStyle.color,
    mark: tokens.color[1] ?? tokens.textStyle.color,
  };
});

// Made once per file: Wavesurfer reads it and draws it.
$effect(() => {
  const element = host;
  const file = src;
  const duration = recording.duration_s;
  const rate = sampleRate;
  // Read once: a new colour scheme recolours the waveform, it does not read the file again.
  const start = untrack(() => ({ ...colours, height }));
  if (!element) return;
  let made: WaveSurfer | null = null;
  let cancelled = false;
  // Wavesurfer reads the file with this signal: a time limit, and the end of the page.
  const reading = new AbortController();
  const limit = setTimeout(() => reading.abort(), WAVEFORM_TIMEOUT_MS);
  phase = "loading";
  void Promise.all([
    import("wavesurfer.js"),
    import("wavesurfer.js/dist/plugins/regions.esm.js"),
  ]).then(([{ default: Surfer }, { default: RegionsPlugin }]) => {
    if (cancelled) return;
    const plugin = RegionsPlugin.create();
    // A silent element of its own that never fetches: the app's player plays.
    const media = document.createElement("audio");
    media.preload = "none";
    made = Surfer.create({
      container: element,
      url: file,
      duration,
      media,
      height: start.height,
      sampleRate: rate,
      normalize: true,
      interact: true,
      dragToSeek: false,
      cursorWidth: 1,
      waveColor: start.wave,
      progressColor: start.progress,
      cursorColor: start.cursor,
      plugins: [plugin],
      fetchParams: { signal: reading.signal },
    });
    made.on("ready", () => {
      clearTimeout(limit);
      if (!cancelled) phase = "ok";
    });
    made.on("error", (error) => {
      clearTimeout(limit);
      // Wavesurfer names the answer's status in its message: "Failed to fetch …: 410 (Gone)".
      if (!cancelled) phase = /:\s*410\b/.test(String(error?.message ?? error)) ? "gone" : "failed";
    });
    made.on("interaction", (seconds) => onplay(seconds));
    plugin.on("region-clicked", (region, event) => {
      event.stopPropagation();
      const stretch = stretches.find((item) => item.id === region.id);
      if (stretch) onpick(stretch.detection);
    });
    surfer = made;
    regions = plugin;
  });
  return () => {
    cancelled = true;
    clearTimeout(limit);
    reading.abort();
    made?.destroy();
    surfer = null;
    regions = null;
  };
});

// The colours follow the colour scheme.
$effect(() => {
  surfer?.setOptions({
    waveColor: colours.wave,
    progressColor: colours.progress,
    cursorColor: colours.cursor,
  });
});

// The detections, drawn again when they or the pick change.
$effect(() => {
  const plugin = regions;
  if (!plugin || phase !== "ok") return;
  const duration = recording.duration_s;
  const shortest = width > 0 ? (MIN_STRETCH_PX / width) * duration : 0;
  plugin.clearRegions();
  for (const stretch of stretches.map((item) => widened(item, shortest, duration))) {
    plugin.addRegion({
      id: stretch.id,
      start: stretch.start,
      end: stretch.end,
      color: withAlpha(colours.mark, stretch.id === selected ? 0.45 : 0.2),
      drag: false,
      resize: false,
    });
  }
});

// The cursor follows the player while it plays this file, and rests at the start otherwise.
$effect(() => {
  const at = playing ? player.progress * recording.duration_s : 0;
  if (surfer && phase === "ok") surfer.setTime(at);
});
</script>

<figure class="space-y-1" data-testid="waveform" data-state={phase}>
  <div class="relative overflow-hidden rounded-md border bg-card" style:min-height="{height + 2}px">
    <div
      bind:this={host}
      bind:clientWidth={width}
      class:invisible={phase !== "ok"}
      class:cursor-pointer={phase === "ok"}
      role="img"
      aria-label={m.waveform_label()}
    ></div>
    {#if phase !== "ok"}
      <p
        class="absolute inset-0 flex items-center justify-center px-3 text-center text-sm text-muted-foreground"
        aria-busy={phase === "loading"}
      >
        {phase === "loading"
          ? m.state_loading()
          : phase === "gone"
            ? m.spectrogram_gone()
            : m.waveform_failed()}
      </p>
    {/if}
  </div>
  <figcaption class="text-xs text-muted-foreground">{m.waveform_hint()}</figcaption>
</figure>
