<script lang="ts">
// The spectrogram of a recording, from the station's intensity map
// (`GET /recordings/{id}/spectrogram`): of the raw stream, so ultrasound is in
// it, or of the standard format where only that file is left.
// The image carries levels as grey values; the colours are the token
// package's scale and the axes are drawn here (colour.ts). The user can narrow
// the displayed frequency band via sample-rate presets or free kHz bounds
// (band.ts); the axis labels, detection overlays and playback cursor follow
// the chosen band. The station draws one spectrogram at a time and answers
// `503` with `Retry-After` meanwhile: the component waits and asks again.
// While this recording plays, a line shows where, and a click moves there.
import { api, call, isUnavailable, type Schemas } from "#lib/api/client.ts";
import { sequentialColours } from "#lib/charts/echarts.ts";
import { buttonVariants } from "#lib/components/ui/button/index.ts";
import { formatNumber } from "#lib/format/number.ts";
import { i18n } from "#lib/i18n/locale.svelte.ts";
import { m } from "#lib/paraglide/messages.js";
import { player } from "#lib/shell/player.svelte.ts";
import { theme } from "#lib/theme/theme.svelte.ts";
import {
  activePresetOf,
  type BandValidation,
  bandQueryParams,
  defaultBand,
  type FrequencyBand,
  type FrequencyPreset,
  formatKhzInput,
  nyquistOf,
  type PresetId,
  presetsFor,
  projectDetectionOverlays,
  validateBandInput,
} from "./band.ts";
import { colourise, greyToDbfs, type Levels, levelsOf, ramp, ticks } from "./colour.ts";

let {
  recording,
  height = 200,
  detections = [],
  selected = null,
  onselect,
  highlightWindow = null,
}: {
  recording: Schemas["Recording"];
  /** The height of the image in CSS pixels. */
  height?: number;
  /** Detections of this recording, drawn as clipped overlays on the spectrogram. */
  detections?: readonly Schemas["Detection"][];
  /** Currently selected detection id, highlighted when visible in the band. */
  selected?: string | null;
  /** Optional click callback to select a position in seconds (e.g. time-expansion window). */
  onselect?: (seconds: number) => void;
  /** Optional active real-time window highlighted on the spectrogram. */
  highlightWindow?: { startS: number; endS: number } | null;
} = $props();

const uid = $props.id();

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
let nyquist = $derived(nyquistOf(sampleRate));
let presets = $derived(presetsFor(sampleRate));

let chosenBand = $state<FrequencyBand | null>(null);
let band = $derived(chosenBand ?? defaultBand(sampleRate));
let activePreset = $derived(activePresetOf(band, presets));

let minInput = $state("");
let maxInput = $state("");
let issue = $state<Exclude<BandValidation, { ok: true }> | null>(null);

// Reset user choice when switching to another recording.
$effect(() => {
  void recording.id;
  chosenBand = null;
});

// Keep the input fields synchronized whenever the active band changes.
$effect(() => {
  minInput = formatKhzInput(band.minHz);
  maxInput = formatKhzInput(band.maxHz);
  issue = null;
});

let rows = $derived(
  Math.min(800, Math.max(100, Math.round(height * (globalThis.devicePixelRatio ?? 1)))),
);

let overlays = $derived(projectDetectionOverlays(detections, recording, band));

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
  const minHz = band.minHz;
  const maxHz = band.maxHz;
  const freq = bandQueryParams({ minHz, maxHz }, nyquist);
  const query = {
    stream,
    width,
    height: rows,
    ...freq,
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
  if ((!playing && !onselect) || !host || !(recording.duration_s > 0)) return;
  const box = host.getBoundingClientRect();
  const share = Math.min(1, Math.max(0, (event.clientX - box.left) / box.width));
  const positionS = share * recording.duration_s;
  onselect?.(positionS);
  if (playing) {
    player.seekTo(positionS);
    if (player.paused) player.toggle();
  }
}

function khz(hz: number): string {
  return formatNumber(hz / 1000, i18n.locale, hz % 1000 === 0 ? 0 : 1);
}

function applyPreset(preset: FrequencyPreset): void {
  chosenBand = { minHz: preset.minHz, maxHz: preset.maxHz };
  minInput = formatKhzInput(preset.minHz);
  maxInput = formatKhzInput(preset.maxHz);
  issue = null;
}

function applyBand(event: SubmitEvent): void {
  event.preventDefault();
  const result = validateBandInput(minInput, maxInput, nyquist);
  if (!result.ok) {
    issue = result;
    return;
  }
  issue = null;
  if (result.band.minHz !== band.minHz || result.band.maxHz !== band.maxHz) {
    chosenBand = result.band;
  } else {
    minInput = formatKhzInput(result.band.minHz);
    maxInput = formatKhzInput(result.band.maxHz);
  }
}

function presetLabel(id: PresetId): string {
  switch (id) {
    case "full":
      return m.spectrogram_band_preset_full();
    case "ultrasonic":
      return m.spectrogram_band_preset_ultrasonic();
    case "audible":
      return m.spectrogram_band_preset_audible();
  }
}

function issueText(problem: Exclude<BandValidation, { ok: true }>): string {
  switch (problem.code) {
    case "not_a_number":
      return m.spectrogram_band_error_number();
    case "below_zero":
      return m.spectrogram_band_error_below_zero();
    case "above_nyquist":
      return m.spectrogram_band_error_above_nyquist({
        max: formatNumber(
          problem.maxKhz ?? nyquist / 1000,
          i18n.locale,
          nyquist % 1000 === 0 ? 0 : 1,
        ),
      });
    case "lower_not_below_upper":
      return m.spectrogram_band_error_order();
  }
}

let minInvalid = $derived(issue !== null && (issue.field === "min" || issue.field === "range"));
let maxInvalid = $derived(issue !== null && (issue.field === "max" || issue.field === "range"));
let showBandControls = $derived(nyquist > 0 && phase !== "gone" && phase !== "unavailable");

const PHASE_TEXT: Record<Exclude<Phase, "ok">, () => string> = {
  loading: () => m.state_loading(),
  busy: () => m.spectrogram_busy(),
  gone: () => m.spectrogram_gone(),
  unavailable: () => m.spectrogram_unavailable(),
  failed: () => m.spectrogram_failed(),
};
</script>

<figure class="space-y-2" data-testid="spectrogram" data-state={phase}>
  <div class="space-y-1">
    <div class="flex gap-1.5">
      <div
        class="num flex w-8 shrink-0 flex-col justify-between text-right text-[0.65rem] leading-none text-muted-foreground"
        style:height="{height}px"
        aria-hidden="true"
        data-testid="spectrogram-freq-axis"
      >
        {#each ticks(band.minHz, band.maxHz, 4).reverse() as hz, index (index)}<span>{khz(hz)}</span>{/each}
      </div>
      <!-- The click moves the playback; the player bar's position slider is its keyboard way. -->
      <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
      <div
        bind:this={host}
        class="relative min-w-0 flex-1 overflow-hidden rounded-md border bg-card"
        class:cursor-pointer={playing || Boolean(onselect)}
        style:height="{height}px"
        onclick={seek}
      >
        <div
          class="size-full"
          class:invisible={phase !== "ok"}
          role="img"
          aria-label={m.spectrogram_label()}
        >
          <canvas bind:this={canvas} class="block size-full"></canvas>
        </div>
        {#if phase === "ok" && overlays.length > 0}
          <div class="pointer-events-none absolute inset-0" aria-hidden="true">
            {#each overlays as overlay (overlay.id)}
              {#if overlay.kind === "box"}
                <div
                  class="absolute border {selected === overlay.id
                    ? 'border-primary bg-primary/20'
                    : 'border-area/80 bg-area/10'}"
                  style:left="{overlay.leftPct}%"
                  style:width="{overlay.widthPct}%"
                  style:top="{overlay.topPct}%"
                  style:height="{overlay.heightPct}%"
                  style:border-top-style={overlay.clippedTop ? "dashed" : "solid"}
                  style:border-bottom-style={overlay.clippedBottom ? "dashed" : "solid"}
                  data-testid="spectrogram-detection"
                  data-shape="box"
                  data-detection-id={overlay.id}
                  data-selected={selected === overlay.id ? "true" : undefined}
                  data-clipped-top={overlay.clippedTop ? "true" : undefined}
                  data-clipped-bottom={overlay.clippedBottom ? "true" : undefined}
                ></div>
              {:else}
                <div
                  class="absolute top-0 h-1.5 min-w-0.5 rounded-b-xs {selected === overlay.id
                    ? 'bg-primary'
                    : 'bg-area/85'}"
                  style:left="{overlay.leftPct}%"
                  style:width="{overlay.widthPct}%"
                  data-testid="spectrogram-detection"
                  data-shape="marker"
                  data-detection-id={overlay.id}
                  data-selected={selected === overlay.id ? "true" : undefined}
                ></div>
              {/if}
            {/each}
          </div>
        {/if}
        {#if highlightWindow && phase === "ok" && recording.duration_s > 0}
          {@const leftPct = Math.max(
            0,
            Math.min(100, (highlightWindow.startS / recording.duration_s) * 100),
          )}
          {@const rightPct = Math.max(
            leftPct,
            Math.min(100, (highlightWindow.endS / recording.duration_s) * 100),
          )}
          <div
            class="pointer-events-none absolute inset-y-0 border-x border-primary/70 bg-primary/10"
            style:left="{leftPct}%"
            style:width="{rightPct - leftPct}%"
            aria-hidden="true"
            data-testid="spectrogram-window"
          ></div>
        {/if}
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
  </div>
  {#if phase === "ok" && levels}
    <figcaption class="text-xs text-muted-foreground">
      {m.spectrogram_levels({
        low: formatNumber(greyToDbfs(levels.low), i18n.locale),
        high: formatNumber(greyToDbfs(levels.high), i18n.locale),
      })}
    </figcaption>
  {/if}
  {#if showBandControls}
    <div class="space-y-2 pt-1" data-testid="spectrogram-band-controls">
      <div
        role="group"
        aria-label={m.spectrogram_band_presets()}
        class="flex flex-wrap gap-1.5"
        data-testid="spectrogram-presets"
      >
        {#each presets as preset (preset.id)}
          <button
            type="button"
            aria-pressed={activePreset === preset.id}
            class={buttonVariants({
              variant: activePreset === preset.id ? "secondary" : "outline",
              size: "sm",
            })}
            onclick={() => applyPreset(preset)}
            data-testid="spectrogram-preset-{preset.id}"
          >
            {presetLabel(preset.id)}
          </button>
        {/each}
      </div>
      <form
        novalidate
        onsubmit={applyBand}
        aria-label={m.spectrogram_band_label()}
        class="space-y-1.5"
        data-testid="spectrogram-band-form"
      >
        <div class="flex flex-wrap items-end gap-2">
          <label for="{uid}-min" class="block min-w-[5.5rem] flex-1 text-xs">
            <span class="text-muted-foreground">{m.spectrogram_band_from()}</span>
            <input
              id="{uid}-min"
              type="text"
              inputmode="decimal"
              autocomplete="off"
              value={minInput}
              oninput={(event) => {
                minInput = event.currentTarget.value;
                issue = null;
              }}
              aria-invalid={minInvalid ? "true" : undefined}
              aria-describedby={issue ? `${uid}-error` : undefined}
              class="mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-2.5 text-sm aria-invalid:border-danger-text"
              data-testid="spectrogram-min-freq"
            />
          </label>
          <label for="{uid}-max" class="block min-w-[5.5rem] flex-1 text-xs">
            <span class="text-muted-foreground">{m.spectrogram_band_to()}</span>
            <input
              id="{uid}-max"
              type="text"
              inputmode="decimal"
              autocomplete="off"
              value={maxInput}
              oninput={(event) => {
                maxInput = event.currentTarget.value;
                issue = null;
              }}
              aria-invalid={maxInvalid ? "true" : undefined}
              aria-describedby={issue ? `${uid}-error` : undefined}
              class="mt-1 block h-11 w-full min-w-0 rounded-md border border-input bg-background px-2.5 text-sm aria-invalid:border-danger-text"
              data-testid="spectrogram-max-freq"
            />
          </label>
          <button
            type="submit"
            class={buttonVariants({ variant: "outline", size: "default", class: "shrink-0" })}
            data-testid="spectrogram-band-apply"
          >
            {m.spectrogram_band_apply()}
          </button>
        </div>
        {#if issue}
          <p
            id="{uid}-error"
            role="alert"
            class="text-xs text-danger-text"
            data-testid="spectrogram-band-error"
          >
            {issueText(issue)}
          </p>
        {/if}
      </form>
    </div>
  {/if}
</figure>
