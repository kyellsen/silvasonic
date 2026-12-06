<script lang="ts">
// The waveform of a recording with its detections as marked stretches
// (Wavesurfer.js v7 and its regions plugin, loaded with the first waveform).
// Wavesurfer reads the file once and draws it; it plays nothing. What sounds
// is the app's one player (lib/shell/player.svelte.ts): a click on the
// waveform plays the recording from there, or moves the playback while it
// plays, and the cursor follows the player. A click on a stretch picks its
// detection; a stretch is at least a fingertip wide. Whether the file is
// read at all, and at which rate it is decoded, is lib/waveform/plan.ts's.
// The page reads the file itself (read.ts) and hands it to Wavesurfer: a file
// of which nothing more arrives for a while, one that is gone (`410`), and
// one that cannot be drawn each end with their own sentence, and the first
// and the last can be read again.

import themes from "arbo-design/echarts.json";
import { untrack } from "svelte";
import type { Schemas } from "#lib/api/client.ts";
import { Button } from "#lib/components/ui/button/index.ts";
import { m } from "#lib/paraglide/messages.js";
import { player } from "#lib/shell/player.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import { WAVEFORM_STALL_MS } from "./plan.ts";
import { ReadError, readFile } from "./read.ts";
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

type Phase = "loading" | "ok" | "gone" | "stalled" | "failed";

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
/** Counts the reads asked for again: each one reads the file anew. */
let attempt = $state(0);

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

// Made once per file, and again when asked: the page reads it, Wavesurfer draws it.
$effect(() => {
  const element = host;
  const file = src;
  const duration = recording.duration_s;
  const rate = sampleRate;
  void attempt;
  // Read once: a new colour scheme recolours the waveform, it does not read the file again.
  const start = untrack(() => ({ ...colours, height }));
  if (!element) return;
  let made: WaveSurfer | null = null;
  let cancelled = false;
  // Ends the read when the page or the file changes.
  const reading = new AbortController();
  phase = "loading";
  void Promise.all([
    import("wavesurfer.js"),
    import("wavesurfer.js/dist/plugins/regions.esm.js"),
    readFile(file, reading.signal),
  ])
    .then(([{ default: Surfer }, { default: RegionsPlugin }, blob]) => {
      if (cancelled) return;
      const plugin = RegionsPlugin.create();
      // A silent element of its own that never fetches: the app's player plays.
      const media = document.createElement("audio");
      media.preload = "none";
      made = Surfer.create({
        container: element,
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
      });
      made.on("ready", () => {
        if (!cancelled) phase = "ok";
      });
      // A file read whole that does not decode.
      made.on("error", () => {
        if (!cancelled) phase = "failed";
      });
      made.on("interaction", (seconds) => onplay(seconds));
      plugin.on("region-clicked", (region, event) => {
        event.stopPropagation();
        const stretch = stretches.find((item) => item.id === region.id);
        if (stretch) onpick(stretch.detection);
      });
      surfer = made;
      regions = plugin;
      // Its failure arrives as the `error` event above.
      made.loadBlob(blob, undefined, duration).catch(() => {});
    })
    .catch((error: unknown) => {
      if (!cancelled) phase = error instanceof ReadError ? error.kind : "failed";
    });
  return () => {
    cancelled = true;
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

const PHASE_TEXT: Record<Exclude<Phase, "ok">, () => string> = {
  loading: () => m.state_loading(),
  gone: () => m.spectrogram_gone(),
  stalled: () => m.waveform_stalled({ seconds: WAVEFORM_STALL_MS / 1000 }),
  failed: () => m.waveform_failed(),
};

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
        class="absolute inset-0 flex flex-wrap items-center justify-center gap-x-3 gap-y-1 px-3 text-center text-sm text-muted-foreground"
        aria-busy={phase === "loading"}
      >
        <span>{PHASE_TEXT[phase]()}</span>
        {#if phase === "stalled" || phase === "failed"}
          <Button variant="outline" size="sm" onclick={() => attempt++}>{m.waveform_retry()}</Button>
        {/if}
      </p>
    {/if}
  </div>
  <figcaption class="text-xs text-muted-foreground">{m.waveform_hint()}</figcaption>
</figure>
