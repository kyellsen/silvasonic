<script lang="ts">
// The spectrogram of a recording, from the station's intensity map
// (`GET /recordings/{id}/spectrogram`): of the raw stream, so ultrasound is in
// it, or of the standard format where only that file is left.
// The image carries levels as grey values; the colours are the token
// package's scale and the axes are drawn here (colour.ts). The station draws
// one spectrogram at a time and answers `503` with `Retry-After` meanwhile:
// the component waits and asks again. While this recording plays, a line
// shows where, and a click moves there.
import { api, call, isUnavailable, type Schemas } from "#lib/api/client.ts";
import { sequentialColours } from "#lib/charts/echarts.ts";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { player } from "#lib/shell/player.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import {
  colourise,
  greyToDbfs,
  type Levels,
  levelsOf,
  ramp,
  ticks,
  topFrequency,
} from "./colour.ts";

let {
  recording,
  height = 200,
}: {
  recording: Schemas["Recording"];
  /** The height of the image in CSS pixels. */
  height?: number;
} = $props();

/** How often a busy station is asked again before the component gives up. */
const MAX_TRIES = 6;

type Phase = "loading" | "busy" | "ok" | "gone" | "unavailable" | "failed";

let host = $state<HTMLDivElement | null>(null);
let canvas = $state<HTMLCanvasElement | null>(null);
/** The width of the image asked for, in device pixels; 0 until the host is measured. */
let columns = $state(0);
let phase = $state<Phase>("loading");
let grey = $state.raw<ImageData | null>(null);
let levels = $state<Levels | null>(null);

let stream = $derived<"raw" | "processed">(recording.raw.available ? "raw" : "processed");
let sampleRate = $derived(
  (stream === "raw" ? recording.raw : recording.processed)?.sample_rate_hz ??
    recording.sample_rate_hz,
);
let nyquist = $derived(sampleRate / 2);
let top = $derived(topFrequency(sampleRate));
let rows = $derived(
  Math.min(800, Math.max(100, Math.round(height * (globalThis.devicePixelRatio ?? 1)))),
);

// The image is asked for at the width it is shown at, in steps, so that a
// panel dragged a little wider does not read it again.
$effect(() => {
  if (!host) return;
  const measure = (): void => {
    const pixels = (host?.clientWidth ?? 0) * (globalThis.devicePixelRatio ?? 1);
    if (pixels > 0) columns = Math.min(2000, Math.max(300, Math.ceil(pixels / 100) * 100));
  };
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(host);
  return () => observer.disconnect();
});

async function decode(blob: Blob): Promise<ImageData | null> {
  const bitmap = await createImageBitmap(blob);
  const scratch = document.createElement("canvas");
  scratch.width = bitmap.width;
  scratch.height = bitmap.height;
  const context = scratch.getContext("2d", { willReadFrequently: true });
  if (!context) return null;
  context.drawImage(bitmap, 0, 0);
  bitmap.close();
  return context.getImageData(0, 0, scratch.width, scratch.height);
}

$effect(() => {
  const id = recording.id;
  const width = columns;
  const query = {
    stream,
    width,
    height: rows,
    // Absent, the image ends at the stream's Nyquist frequency.
    max_frequency_hz: top < nyquist ? top : undefined,
  };
  if (width === 0) return;
  let cancelled = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  phase = "loading";
  grey = null;

  async function read(attempt: number): Promise<void> {
    const result = await call(
      api.GET("/recordings/{recording_id}/spectrogram", {
        params: { path: { recording_id: id }, query },
        parseAs: "blob",
      }),
    );
    if (cancelled) return;
    if (result.kind === "ok") {
      const image = await decode(result.data).catch(() => null);
      if (cancelled) return;
      grey = image;
      phase = image ? "ok" : "failed";
      return;
    }
    if (result.kind === "unreachable") {
      phase = "failed";
      return;
    }
    const { status } = result.problem;
    if (status === 503 && attempt < MAX_TRIES) {
      phase = "busy";
      const wait = Number(result.response.headers.get("Retry-After")) || 2;
      timer = setTimeout(() => void read(attempt + 1), Math.min(10, Math.max(1, wait)) * 1000);
      return;
    }
    if (status === 410) phase = "gone";
    else if (isUnavailable(result.problem)) phase = "unavailable";
    else phase = "failed";
  }

  void read(1);
  return () => {
    cancelled = true;
    clearTimeout(timer);
  };
});

// Colours the grey image; again when the colour scheme changes.
$effect(() => {
  const image = grey;
  const table = ramp(sequentialColours(theme.scheme));
  if (!image || !canvas) return;
  const found = levelsOf(image.data);
  const coloured = new ImageData(new Uint8ClampedArray(image.data), image.width, image.height);
  colourise(coloured.data, table, found);
  canvas.width = image.width;
  canvas.height = image.height;
  canvas.getContext("2d")?.putImageData(coloured, 0, 0);
  levels = found;
});

let playing = $derived(player.track?.recording?.id === recording.id);

// In seconds, as the waveform does: a click before the file's length is known
// still counts, and a paused playback goes on from there.
function seek(event: MouseEvent): void {
  if (!playing || !host || !(recording.duration_s > 0)) return;
  const box = host.getBoundingClientRect();
  const share = Math.min(1, Math.max(0, (event.clientX - box.left) / box.width));
  player.seekTo(share * recording.duration_s);
  if (player.paused) player.toggle();
}

function khz(hz: number): string {
  return formatNumber(hz / 1000, i18n.locale, hz % 1000 === 0 ? 0 : 1);
}

const PHASE_TEXT: Record<Exclude<Phase, "ok">, () => string> = {
  loading: () => m.state_loading(),
  busy: () => m.spectrogram_busy(),
  gone: () => m.spectrogram_gone(),
  unavailable: () => m.spectrogram_unavailable(),
  failed: () => m.spectrogram_failed(),
};
</script>

<figure class="space-y-1" data-testid="spectrogram" data-state={phase}>
  <div class="flex gap-1.5">
    <div
      class="num flex w-8 shrink-0 flex-col justify-between text-right text-[0.65rem] leading-none text-muted-foreground"
      style:height="{height}px"
      aria-hidden="true"
    >
      {#each ticks(0, top, 4).reverse() as hz, index (index)}<span>{khz(hz)}</span>{/each}
    </div>
    <!-- The click moves the playback; the player bar's position slider is its keyboard way. -->
    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
    <div
      bind:this={host}
      class="relative min-w-0 flex-1 overflow-hidden rounded-md border bg-card"
      class:cursor-pointer={playing}
      style:height="{height}px"
      onclick={seek}
    >
      <div class="size-full" class:invisible={phase !== "ok"} role="img" aria-label={m.spectrogram_label()}>
        <canvas bind:this={canvas} class="block size-full"></canvas>
      </div>
      {#if playing && phase === "ok"}
        <div
          class="pointer-events-none absolute inset-y-0 w-px bg-foreground"
          style:left="{player.progress * 100}%"
          data-testid="spectrogram-cursor"
        ></div>
      {/if}
      {#if phase !== "ok"}
        <p
          class="absolute inset-0 flex items-center justify-center px-3 text-center text-sm text-muted-foreground"
          aria-busy={phase === "loading" || phase === "busy"}
        >
          {PHASE_TEXT[phase]()}
        </p>
      {/if}
    </div>
  </div>
  <div
    class="num ml-[2.375rem] flex justify-between text-[0.65rem] leading-none text-muted-foreground"
    aria-hidden="true"
  >
    <span>kHz</span>
    <!-- By place, not by value: a recording of no length has the same tick three times. -->
    {#each ticks(0, recording.duration_s, 3).slice(1) as seconds, index (index)}
      <span>{formatNumber(seconds, i18n.locale, 0)} s</span>
    {/each}
  </div>
  {#if phase === "ok" && levels}
    <figcaption class="text-xs text-muted-foreground">
      {m.spectrogram_levels({
        low: formatNumber(greyToDbfs(levels.low), i18n.locale),
        high: formatNumber(greyToDbfs(levels.high), i18n.locale),
      })}
    </figcaption>
  {/if}
</figure>
